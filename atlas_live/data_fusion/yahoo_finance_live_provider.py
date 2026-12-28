"""YahooFinanceLiveProvider -- primer proveedor real del Data Fusion Engine.

REGLA DE ARQUITECTURA (declarada oficialmente, 2026-08-02, ver
DATA_FUSION_ENGINE_PROPUESTA.md, sección "REGLA DE ARQUITECTURA", y
DECISION_LOG.md): esta clase es el **único punto autorizado** para
construir un `Quote` en vivo dentro de `atlas_live` -- Single Source of
Truth para el precio. Ningún módulo nuevo debe llamar a `yfinance`
directamente ni instanciar `YahooFinanceProvider` (la clase base) por su
cuenta para obtener datos de mercado en vivo. Toda funcionalidad nueva
debe obtener su `Quote` exclusivamente vía
`DataCollector(YahooFinanceLiveProvider())`.

Excepciones ya existentes, anteriores a esta regla, documentadas como
deuda técnica (no resueltas acá, ver DECISION_LOG.md para el detalle
completo de cada una):
  - Hallazgo A: `atlas_live/memory/live_integration.py::_grade_pending()`
    usa un fetch independiente con `YahooFinanceProvider` (base, sin
    sesión) -- decisión explícita del usuario de no tocar Prediction
    Journal durante la corrección de precio.
  - Hallazgo B: los 5 motores de `/atlas` Core tienen un fallback
    dormido a `YahooFinanceProvider()` -- Core está congelado, no se
    toca en esta etapa.
  - Hallazgo C: `atlas/data/collectors/investigator.py` es código
    huérfano, nunca importado, no participa del flujo en vivo.
  - Hallazgo D: `atlas_live/backtest/` es un pipeline de backtesting
    independiente, no forma parte del flujo de precios en producción.

Causa raíz confirmada en vivo el 2026-08-02 (`yf.Ticker(symbol).info`,
mismo entorno): Yahoo Finance sí expone `preMarketPrice`, `postMarketPrice`
y `marketState` -- `YahooFinanceProvider._quote_from_info()`
(`/atlas` Core, congelado) nunca los lee, solo `regularMarketPrice`/
`currentPrice`. Por eso Atlas mostraba siempre el precio de sesión
regular sin importar la sesión de mercado real, lo que generaba la
confusión al compararlo con TradingView (que sí distingue sesión).

Esta clase **no modifica `/atlas` Core** -- hereda de `YahooFinanceProvider`
y sobrescribe únicamente `_quote_from_info()`, reutilizando el cálculo
existente (`super()._quote_from_info()`) para todo lo que no cambia
(volumen, sector, relative_volume, market_cap, etc.) y reemplazando solo
los campos de precio con la selección consciente de la sesión. Como
`get_quote()`/`get_quotes()` de la clase base ya llaman a
`self._quote_from_info(...)` de forma polimórfica, ambos quedan
corregidos automáticamente sin tener que sobrescribirlos.

Ver DATA_FUSION_ENGINE_PROPUESTA.md (raíz del repo) para el diseño
completo aprobado.
"""

import dataclasses
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from yfinance.exceptions import YFRateLimitError

from atlas.data.models.quote import Quote
from atlas.data.providers.base import ProviderError, QuoteNotFoundError, RateLimitError
from atlas.data.providers.yahoo_finance import YahooFinanceProvider

SOURCE_NAME = "yahoo_finance"

# Endpoint de cotización por LOTE de Yahoo: hasta ~200 símbolos en una sola
# consulta, con los mismos campos que `.info` (regularMarketPrice,
# preMarketPrice, postMarketPrice, marketState, ...). Ver `get_quotes_batch`.
BATCH_QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"

# Sesión nocturna (2026-12-28, verificado en vivo): Yahoo solo entrega
# `overnightMarketPrice` si se pide `overnightPrice=true`, pero esa respuesta ya NO
# trae `postMarketPrice`: por eso es una consulta aparte y nunca reemplaza a la
# normal (mezclarlas cambió el precio de Mercado: ENLV 0,30 -> 1,395). Tampoco va
# en `Quote.price_overnight`, que cambia lo que elige el resolver de todas las
# vistas: hoy solo lo usan Mercado de noche y el Radar de ascenso.
# símbolo de Yahoo -> (precio, cambio % vs. último cierre regular, epoch)
overnight_quotes: Dict[str, Tuple[float, float, int]] = {}


OVERNIGHT_PARAMS = {
    "overnightPrice": "true",
    "fields": "overnightMarketPrice,overnightMarketChangePercent,overnightMarketTime",
}


def _consultar_lote(data: Any, chunk: List[str], **extra: str) -> Dict[str, Dict[str, Any]]:
    """Una consulta al endpoint de lote. Un rate-limit sale como
    `RateLimitError`; cualquier otro fallo, como `ProviderError`."""
    try:
        payload = data.get_raw_json(BATCH_QUOTE_URL, params={"symbols": ",".join(chunk), "formatted": "false", **extra})
    except YFRateLimitError as exc:
        raise RateLimitError(f"Yahoo Finance devolvió rate-limit en la consulta por lote: {exc}") from exc
    except Exception as exc:
        if "Too Many Requests" in str(exc) or "429" in str(exc):
            raise RateLimitError(f"Yahoo Finance devolvió rate-limit en la consulta por lote: {exc}") from exc
        raise ProviderError(f"Fallo en la consulta por lote de Yahoo Finance: {exc}") from exc
    return {
        (r.get("symbol") or "").upper(): r
        for r in ((payload or {}).get("quoteResponse") or {}).get("result") or []
    }


def actualizar_overnight(symbols: List[str]) -> None:
    """Trae a `overnight_quotes` el último precio nocturno de `symbols`. Los que
    no operaron de noche no traen dato y se omiten."""
    from yfinance.data import YfData

    data = YfData()
    for i in range(0, len(symbols), BATCH_MAX_SYMBOLS):
        for symbol, info in _consultar_lote(data, symbols[i:i + BATCH_MAX_SYMBOLS], **OVERNIGHT_PARAMS).items():
            precio, pct, epoch = (info.get(f"overnightMarket{c}") for c in ("Price", "ChangePercent", "Time"))
            if precio and pct is not None and epoch:
                overnight_quotes[symbol] = (precio, pct, epoch)
BATCH_MAX_SYMBOLS = 200

# Fallback documentado (requisito Nº3): si el estado de mercado no mapea
# a uno conocido, se trata como sesión regular -- nunca se inventa un
# premarket/afterhours que Yahoo no reportó explícitamente.
MARKET_STATE_TO_PRICE_TYPE: Dict[str, str] = {
    "PRE": "premarket",
    "PREPRE": "premarket",
    "REGULAR": "regular",
    "POST": "afterhours",
    "POSTPOST": "afterhours",
    "CLOSED": "regular",
}


def _select_session_price(info: Dict[str, Any], market_state: Optional[str]) -> Tuple[str, Optional[float], Optional[int]]:
    """Devuelve (price_type, precio, epoch) según `marketState`.

    Fallback documentado: si el tipo de precio esperado para la sesión
    detectada no viene con valor (ej. sesión PRE pero `preMarketPrice`
    ausente), se cae al precio de sesión regular y `price_type` pasa a
    "regular" -- la etiqueta siempre describe honestamente el dato que
    efectivamente se está usando, nunca la sesión que se esperaba."""
    regular_price = info.get("regularMarketPrice") or info.get("currentPrice")
    regular_time = info.get("regularMarketTime")

    normalized = MARKET_STATE_TO_PRICE_TYPE.get(market_state or "", "regular")

    if normalized == "premarket":
        premarket_price = info.get("preMarketPrice")
        if premarket_price is not None:
            return "premarket", premarket_price, info.get("preMarketTime")

    if normalized == "afterhours":
        afterhours_price = info.get("postMarketPrice")
        if afterhours_price is not None:
            return "afterhours", afterhours_price, info.get("postMarketTime")

    return "regular", regular_price, regular_time


def _change_baseline(info: Dict[str, Any], price_type: str, previous_close: Optional[float]) -> Optional[float]:
    """Precio base contra el que se mide el cambio % de la sesión usada.

    - `regular`: cierre del día anterior (`regularMarketPreviousClose`), sin
      cambios respecto al comportamiento histórico.
    - `premarket` / `afterhours`: el ÚLTIMO CIERRE REGULAR, que fuera de la
      sesión regular Yahoo expone como `regularMarketPrice`. Mientras no es
      sesión regular, `regularMarketPreviousClose` es el cierre de DOS
      sesiones atrás; usarlo inflaba (o distorsionaba) el cambio %. Misma
      base que usan los campos `preMarketChangePercent` /
      `postMarketChangePercent` del propio Yahoo.

    Si `regularMarketPrice` falta, se cae a `previous_close` (comportamiento
    anterior) -- nunca se inventa una base."""
    if price_type in ("premarket", "afterhours"):
        last_regular_close = info.get("regularMarketPrice") or info.get("currentPrice")
        if last_regular_close:
            return last_regular_close
    return previous_close


class YahooFinanceLiveProvider(YahooFinanceProvider):
    """Mismo proveedor de Core, con selección de precio consciente de la
    sesión de mercado (Regular/Premarket/After-hours) -- ver docstring
    del módulo. Se adapta automáticamente en cada consulta (requisito
    Nº8): no cachea `marketState` entre ciclos, cada llamada relee el
    estado actual de Yahoo."""

    def _quote_from_info(self, symbol: str, info: Dict[str, Any]) -> Quote:
        base = super()._quote_from_info(symbol, info)

        market_state = info.get("marketState")
        price_type, selected_price, epoch = _select_session_price(info, market_state)

        # STALE_SESSION_FALLBACK (Fase 8, 2026-08-18, caso real PTEN): si se
        # esperaba premarket/after-hours (según `market_state`) y no había
        # ese precio, `_select_session_price` ya cayó a "regular" -- acá se
        # marca esa caída explícitamente. Nunca `True` cuando `market_state`
        # ya es REGULAR/CLOSED: ahí "regular" es la sesión correcta, no un
        # fallback.
        expected_price_type = MARKET_STATE_TO_PRICE_TYPE.get(market_state or "", "regular")
        stale_session_fallback = expected_price_type != "regular" and price_type == "regular"

        # `change_percent` = precio actual (el de la sesión real) vs. el
        # último cierre regular. Base correcta según sesión: ver
        # `_change_baseline` (caso real AZN 2026-10-15: en premarket el
        # cambio salía +6.98% en vez de +2.86% por usar el cierre de dos
        # sesiones atrás).
        baseline = _change_baseline(info, price_type, base.previous_close)
        if selected_price is not None and baseline:
            change_percent = ((selected_price - baseline) / baseline) * 100
        else:
            change_percent = base.change_percent

        if epoch:
            as_of = datetime.fromtimestamp(epoch, tz=timezone.utc)
        else:
            as_of = base.timestamp

        return dataclasses.replace(
            base,
            last_price=selected_price if selected_price is not None else base.last_price,
            change_percent=change_percent,
            timestamp=as_of,
            source=SOURCE_NAME,
            price_type=price_type,
            market_state=market_state,
            price_regular=info.get("regularMarketPrice") or info.get("currentPrice"),
            price_premarket=info.get("preMarketPrice"),
            price_afterhours=info.get("postMarketPrice"),
            stale_session_fallback=stale_session_fallback,
        )

    def get_quotes_batch(self, symbols: List[str]) -> List[Quote]:
        """Cotizaciones de varios símbolos con UNA consulta cada
        `BATCH_MAX_SYMBOLS` (endpoint de lote de Yahoo), en vez de una consulta
        pesada por símbolo como `get_quotes()`. Cada resultado pasa por el
        mismo `_quote_from_info()`, así que la selección de sesión y el cambio
        % son idénticos. Un símbolo sin datos se omite; un rate-limit se
        relanza como `RateLimitError`."""
        from yfinance.data import YfData

        quotes: List[Quote] = []
        data = YfData()
        for i in range(0, len(symbols), BATCH_MAX_SYMBOLS):
            chunk = symbols[i:i + BATCH_MAX_SYMBOLS]
            by_symbol = _consultar_lote(data, chunk)
            for sym in chunk:
                info = by_symbol.get(sym.upper())
                if not info:
                    continue
                try:
                    quotes.append(self._quote_from_info(sym, info))
                except QuoteNotFoundError:
                    continue
        return quotes
