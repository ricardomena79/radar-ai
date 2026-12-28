"""Vista de Mercado -- ranking en vivo del universo negociable de Racional
(2026-08-29, autorizado explícitamente; ampliado a EQUITY+ETF+ETN el
2026-08-30, mismo criterio de autorización explícita).

Módulo COMPLETAMENTE AISLADO: solo lee precios vía Tradier y los presenta
ordenados por variación del día -- nunca participa en ninguna decisión de
Atlas. No importa ni es importado por `atlas_decision_core.py`,
`current_top_opportunity.py`, `top_opportunity_stability.py`,
`priority_classifier.py`, `decision_engine.py`, `scan_worker.py`,
`radar_worker.py`, ni ningún módulo de `atlas_live/memory/` o
`atlas_live/learning/`. Hilo de fondo propio, independiente de los ya
existentes.

Universo: `atlas.data.universe.load_universe()` -- TODOS los instrumentos
del snapshot de Racional (2.577 reales: 1.646 EQUITY + 929 ETF + 2 ETN,
contados directamente del loader), nunca solo EQUITY. Sin filtro de tipo
nuevo -- se toma el universo completo tal cual lo expone `Universe`, sin
tocar ese módulo. No hay cripto en este loader (Racional lo maneja aparte),
así que la exclusión de cripto pedida ya queda satisfecha por los datos
mismos, sin ningún filtro adicional.

Paralelización (pedido explícito, autorizado): los chunks de 250 símbolos
(mismo `TRADIER_CHUNK_SIZE` que ya usa `TradierProvider.get_quotes()`) se
piden en paralelo vía `ThreadPoolExecutor` -- ENCAPSULADO acá. Nunca
modifica `TradierProvider.get_quotes()`/`fetch_universe_quotes()`, que
siguen secuenciales para `radar_worker`/`catalyst_worker`, sin ningún
cambio de comportamiento para esos sistemas. Un chunk que falla no
descarta los demás -- el snapshot se sirve con lo que sí llegó, y el
conteo de fallos queda expuesto para diagnóstico.

Cadencia auto-ajustada (mismo mecanismo que `radar_worker._next_interval()`,
replicado acá de forma independiente -- sin importar ese módulo, aislamiento
total): margen de seguridad 3x sobre la duración REAL del último ciclo, con
piso/techo configurables. Nunca una cifra fija sin medir -- el primer ciclo
real determina el ritmo, igual que ya se hace en `radar_worker`.
"""

import dataclasses
import os
import threading
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from atlas.data.providers.base import RateLimitError
from atlas.data.providers.tradier_provider import TRADIER_CHUNK_SIZE, TradierProvider
from atlas.data.providers.tradier_symbol_map import normalize
from atlas.data.universe import load_universe
from atlas_live import perdedoras, rank_radar, stable_risers
from atlas_live.data_fusion import finnhub_shared_budget, yahoo_shared_pause
from atlas_live.data_fusion.finnhub_provider import FinnhubProvider
from atlas_live.data_fusion.multi_source_resolver import (
    es_fresco_independiente,
    es_tradier_fresco,
    resolver_mejor_precio,
)
from atlas_live.data_fusion.universe_quotes import build_tradier_provider
from atlas_live.data_fusion.yahoo_finance_live_provider import YahooFinanceLiveProvider, actualizar_overnight, overnight_quotes
from atlas_live.memory import market_hours


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


MARKET_VIEW_ENABLED = _env_bool("ATLAS_MARKET_VIEW_ENABLED", True)
# Piso/techo/margen: mismo criterio y mismos nombres de concepto que
# `radar_worker.py` (SWEEP_FLOOR_SECONDS/CEILING/SAFETY_MARGIN), pero
# variables y valores propios -- nunca se importa ni se comparte estado
# con ese módulo.
CYCLE_FLOOR_SECONDS = _env_float("ATLAS_MARKET_VIEW_FLOOR_SECONDS", 10.0)
CYCLE_CEILING_SECONDS = _env_float("ATLAS_MARKET_VIEW_CEILING_SECONDS", 90.0)
CYCLE_SAFETY_MARGIN = _env_float("ATLAS_MARKET_VIEW_SAFETY_MARGIN", 3.0)
IDLE_RECHECK_SECONDS = _env_float("ATLAS_MARKET_VIEW_IDLE_RECHECK_SECONDS", 90.0)
MAX_WORKERS = int(_env_float("ATLAS_MARKET_VIEW_MAX_WORKERS", 8))
SPARKLINE_MAX_POINTS = int(_env_float("ATLAS_MARKET_VIEW_SPARKLINE_POINTS", 60))
# Mercado muestra únicamente el TOP N por movimiento (pedido explícito
# 2026-08-31) -- corte de PRESENTACIÓN sobre el ranking ya ordenado
# FRESCO>STALE>SIN_DATO + change_pct DESC, nunca un filtro nuevo de qué
# se calcula (el universo completo se sigue resolviendo, cacheando y
# auditando tal cual).
MERCADO_TOP_N = int(_env_float("ATLAS_MERCADO_TOP_N", 100))
# Mercado 2 (2026-12-07, pedido explícito): las que suben más que este umbral
# salen del ranking principal y se muestran aparte, para no perderlas de vista.
# Casi siempre son cierres anteriores sin ajustar por un reverse split en
# Yahoo (ej. PBK: cierre 0,08 vs precio 1,93 => +2.240%), no movimientos reales.
MERCADO2_UMBRAL_PCT = _env_float("ATLAS_MERCADO2_UMBRAL_PCT", 500.0)
# Mercado Micro (2026-12-07, pedido explícito "un mercado de microcap de 1us
# hacia abajo"): ranking aparte con las que cuestan <= este precio. No saca
# nada del ranking principal; sale del mismo ciclo, sin consultas extra.
MERCADO_MICRO_PRECIO_MAX = _env_float("ATLAS_MERCADO_MICRO_PRECIO_MAX", 1.0)

# Plausibilidad de previous_close (2026-09-22, autorizado explícitamente --
# caso real VWAV: Tradier devolvió prevclose=$0,31 en vez de ~$6,20,
# produciendo cambio_pct=+1.825% absurdo). previous_close es el cierre del
# día ANTERIOR -- un valor fijo que, dentro del mismo día, nunca debería
# cambiar de un ciclo a otro. Tolerancia generosa (nunca 0%, para no
# marcar como sospechoso el redondeo normal de punto flotante entre
# ciclos) pero muy por debajo de cualquier movimiento real posible de un
# valor que se supone constante.
PREVCLOSE_IMPLAUSIBLE_TOLERANCE_PCT = _env_float("ATLAS_MERCADO_PREVCLOSE_TOLERANCE_PCT", 2.0)
# Un cierre anterior "distinto" que se MANTIENE estable este tiempo deja de
# ser un glitch de un ciclo y pasa a ser el nuevo valor real (2026-12-10, caso
# real YSXT +409% sin %: Yahoo corrige su cierre de referencia poco después
# de la apertura y el valor viejo quedaba cacheado, descartando al nuevo para
# siempre). Un glitch real (VWAV) cambia de un ciclo a otro y no lo cumple.
PREVCLOSE_ACCEPT_AFTER_SECONDS = _env_float("ATLAS_MERCADO_PREVCLOSE_ACCEPT_SECONDS", 120.0)

# Multi-fuente (2026-08-31, autorizado explícitamente): Tradier sigue
# siendo la fuente principal para el universo completo -- Yahoo/Finnhub
# SOLO se consultan para los símbolos que Tradier devolvió stale/sin dato
# este ciclo, nunca para las 2.577 acciones. Paralelización propia
# (ThreadPoolExecutor, igual patrón que Tradier), encapsulada acá, sin
# tocar `fetch_universe_quotes()`/`radar_worker.py`/`scan_worker.py`.
MULTI_SOURCE_ENABLED = _env_bool("ATLAS_MERCADO_MULTI_SOURCE_ENABLED", True)
# Tope de seguridad opcional (0 = sin tope, pedido explícito: "no
# optimizar prematuramente" -- se deja el knob listo para calibrar con
# la medición real, sin necesitar un cambio de código después).
FALLBACK_MAX_SYMBOLS_PER_CYCLE = int(_env_float("ATLAS_MERCADO_FALLBACK_MAX_SYMBOLS", 0))

# Circuit breaker + batching real (2026-09-01, autorizado explícitamente
# tras medir 421s/2.577 llamadas Yahoo/1.687 errores con `mercado cerrado`
# -- ver informe previo). `YahooFinanceProvider.get_quotes()` YA EXISTE
# (atlas/data/providers/yahoo_finance.py, reutilizado por
# `YahooFinanceLiveProvider` sin cambios) y comparte UNA sesión HTTP
# (`yf.Tickers`) por lote en vez de una sesión nueva por símbolo -- se
# reutiliza tal cual, nunca se reimplementa. Los lotes se envían de a
# poco (`YAHOO_BATCH_WORKERS` a la vez, nunca los 2.577 de una sola vez):
# el circuit breaker puede frenar ANTES de encolar el resto.
# 2026-12-07: con la consulta por lote (`get_quotes_batch`, una consulta
# HTTP por lote en vez de una por símbolo) el lote puede ser grande sin
# castigar a Yahoo; 2.773 símbolos son ~14 consultas por ciclo.
YAHOO_BATCH_SIZE = int(_env_float("ATLAS_MERCADO_YAHOO_BATCH_SIZE", 200))
YAHOO_BATCH_WORKERS = int(_env_float("ATLAS_MERCADO_YAHOO_BATCH_WORKERS", 4))
# Finnhub (free tier) no tiene endpoint de lote real (ver
# `FinnhubProvider.get_quotes()`, ya documentado) -- mismo circuit
# breaker, unidad = 1 símbolo en vez de un chunk.
FINNHUB_BATCH_WORKERS = int(_env_float("ATLAS_MERCADO_FINNHUB_BATCH_WORKERS", 4))
# Circuit breaker compartido entre Yahoo/Finnhub (mismo criterio: ambos
# son fallback de mejor esfuerzo). Un `RateLimitError` explícito abre el
# circuito de inmediato, sin esperar la muestra mínima -- cualquier otra
# excepción cuenta para la tasa de error, que abre el circuito recién
# tras `CIRCUIT_MIN_SAMPLE` intentos reales (nunca por 1-2 fallos
# aislados, ej. tickers delisted/OTC que Yahoo simplemente no reconoce).
CIRCUIT_MIN_SAMPLE = int(_env_float("ATLAS_MERCADO_CIRCUIT_MIN_SAMPLE", 20))
CIRCUIT_ERROR_RATE = _env_float("ATLAS_MERCADO_CIRCUIT_ERROR_RATE", 0.85)
# Timeout duro por ronda de espera (2026-08-31, fix real -- confirmado en
# producción durante premarket real: un ciclo quedó colgado >14 minutos
# porque `wait()` en `_fetch_with_circuit_breaker()` no tenía límite --
# el timeout interno de Yahoo (`NETWORK_TIMEOUT_SECONDS=15s` por símbolo,
# en `atlas/data/providers/yahoo_finance.py`) no garantiza que la espera
# externa termine si algo se cuelga por debajo de ese mecanismo. Mismo
# valor que `CYCLE_CEILING_SECONDS` -- ya es el límite ya aceptado en
# este archivo para "cuánto puede tardar Mercado como máximo".
CIRCUIT_UNIT_TIMEOUT_SECONDS = _env_float("ATLAS_MERCADO_CIRCUIT_UNIT_TIMEOUT_SECONDS", 90.0)

_lock = threading.Lock()
_stop = threading.Event()
_thread: Optional[threading.Thread] = None

_state_lock = threading.Lock()
_snapshot: Dict[str, Any] = {
    "generated_at": None,
    "cycle_duration_s": None,
    "session_at_generation": None,
    "rows": [],
    "rows_mercado2": [],
    "mercado2_umbral_pct": MERCADO2_UMBRAL_PCT,
    "rows_micro": [],
    "rows_estables": [],
    "rows_perdedoras": [],
    "perdedoras_fecha": None,
    "estables_candidatas": 0,
    "estables_cumplen": 0,
    "sin_pct_n": 0,
    "sin_pct_muestra": [],
    "micro_precio_max": MERCADO_MICRO_PRECIO_MAX,
    "total_universe": 0,
    "resueltos": 0,
    "frescos": 0,
    "stale_cache": 0,
    "sin_datos": 0,
    "chunks_total": 0,
    "chunks_error": 0,
    # Auditoría multi-fuente (2026-08-31) -- para poder confirmar si el
    # fallback realmente se activa y cuánto cuesta, mañana con datos reales.
    "tradier_fresh": 0,
    "tradier_stale": 0,
    "yahoo_checked": 0,
    "yahoo_attempted": 0,
    "yahoo_fresh": 0,
    "yahoo_success": 0,
    "yahoo_errors": 0,
    "yahoo_aborted": 0,
    "finnhub_checked": 0,
    "finnhub_attempted": 0,
    "finnhub_fresh": 0,
    "finnhub_success": 0,
    "finnhub_errors": 0,
    "finnhub_aborted": 0,
    "finnhub_budget_rejected": 0,
    "cache_used": 0,
    "sin_dato_final": 0,
    "cycles_total": 0,
    "cycles_ok": 0,
    "cycles_error": 0,
    "ultimo_error": None,
}

_sparkline_lock = threading.Lock()
_sparkline_by_symbol: Dict[str, Deque[float]] = {}

# Último dato conocido por símbolo -- sobrevive entre ciclos, aislado acá
# (nunca en TradierProvider/fetch_universe_quotes/universe.py). Un batch
# roto nunca borra esto: solo se actualiza cuando llega un dato fresco.
_last_known_lock = threading.Lock()
_last_known_by_symbol: Dict[str, Dict[str, Any]] = {}

# El ranking en vivo corre en premarket/regular/afterhours/overnight --
# misma fuente de verdad que el resto de Atlas (`market_hours.get_session()`),
# nunca un horario propio. Fuera de esas 4 sesiones (cerrado, fin de
# semana real) no se consulta ningún proveedor. Overnight (2026-09-01,
# autorizado explícitamente) es distinto de las otras 3: durante esa
# sesión `_run_cycle_body()` salta Tradier por completo y usa Yahoo como
# única fuente primaria -- ver el bloque `is_overnight` más abajo.
ACTIVE_SESSIONS = ("premarket", "regular", "afterhours", "overnight")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _next_interval(last_duration: Optional[float]) -> float:
    """Auto-ajuste de cadencia -- mismo criterio ya probado en
    `radar_worker._next_interval()`: margen de seguridad sobre la
    duración REAL del último ciclo, nunca una cifra inventada."""
    if not last_duration:
        return CYCLE_FLOOR_SECONDS
    target = CYCLE_SAFETY_MARGIN * last_duration
    return max(CYCLE_FLOOR_SECONDS, min(CYCLE_CEILING_SECONDS, target))


def _is_active_session(session: Optional[str]) -> bool:
    """Premarket/regular/afterhours -- nunca depende de 'regular' a solas.
    'closed' (incluye fin de semana) es la única sesión que detiene las
    consultas a Tradier."""
    return session in ACTIVE_SESSIONS


def _fetch_chunk(tradier_provider: TradierProvider, chunk_query_symbols: List[str]):
    """Un chunk = una llamada batch real a Tradier (<=250 símbolos, mismo
    `TRADIER_CHUNK_SIZE` que el resto del proyecto). `get_quotes()` con
    <=250 símbolos hace exactamente 1 request HTTP -- nunca re-chunkea
    acá, la paralelización vive exclusivamente en `_run_cycle_body()`."""
    return tradier_provider.get_quotes(chunk_query_symbols)


def _build_finnhub_provider() -> Optional[FinnhubProvider]:
    """Mismo patrón exacto que `build_tradier_provider()` -- `None`
    (degradación segura) si no hay `FINNHUB_API_KEY` configurada. Nunca
    imprime ni loguea la key."""
    key = os.environ.get("FINNHUB_API_KEY")
    if not key:
        return None
    try:
        return FinnhubProvider(key)
    except Exception:
        return None


class BudgetRejectedError(Exception):
    """AJUSTE 2 (2026-09-14, autorizado explícitamente): señal interna --
    nunca sale de este archivo -- para distinguir un rechazo del
    presupuesto compartido de Finnhub (`finnhub_shared_budget.try_acquire()`
    devolvió `False`, la request real NUNCA se disparó) de un error real
    del proveedor. `_fetch_one_finnhub_unit()` la lanza en vez de devolver
    `{}` en silencio; `_fetch_with_circuit_breaker()` la captura en una
    rama propia que SOLO incrementa `stats['budget_rejected']` -- nunca
    `stats['errors']`, nunca abre el circuito, nunca se confunde con un
    fallo real de Finnhub. Yahoo nunca la lanza (no consulta el
    presupuesto), así que su camino queda exactamente igual que antes."""


def _empty_circuit_stats() -> Dict[str, int]:
    return {"attempted": 0, "success": 0, "errors": 0, "aborted": 0, "budget_rejected": 0}


def _fetch_with_circuit_breaker(
    units: List[Any],
    fetch_one: Callable[[Any], Dict[str, Any]],
    unit_len: Callable[[Any], int],
    max_workers: int,
    min_sample: int,
    error_rate_threshold: float,
) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Motor genérico de fallback con circuit breaker -- reutilizado por
    Yahoo (unidad = un chunk de símbolos, sesión HTTP compartida) y
    Finnhub (unidad = 1 símbolo, sin lote real en el free tier).

    Las unidades se encolan de a `max_workers` por vez -- NUNCA todas de
    una -- para que el circuit breaker pueda frenar antes de intentar el
    resto. Un `RateLimitError` explícito abre el circuito de inmediato
    (el proveedor ya está diciendo "parame"); cualquier otra tasa de
    error solo abre el circuito después de `min_sample` intentos reales
    (nunca por un puñado de símbolos delisted/OTC que el proveedor no
    reconoce -- eso es ruido normal, no una señal de saturación). Lo que
    queda sin siquiera intentarse se cuenta como `aborted`, nunca como
    `errors` -- la distinción importa para el informe (punto 4 del
    pedido: "no quiero que Yahoo pueda mantener bloqueado Mercado")."""
    stats = _empty_circuit_stats()
    result: Dict[str, Any] = {}
    if not units:
        return result, stats

    circuit_open = False
    next_idx = 0

    # NUNCA `with ThreadPoolExecutor(...) as executor:` acá -- su
    # `__exit__` llama `shutdown(wait=True)`, que BLOQUEARÍA esta función
    # hasta que todo hilo lanzado termine de verdad, incluidos los que el
    # timeout de abajo ya dio por colgados. Shutdown manual con
    # `wait=False` en el `finally` (2026-08-31, mismo fix del timeout).
    executor = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(units))))
    try:
        pending: Dict[Any, Any] = {}

        def _submit_next() -> None:
            nonlocal next_idx
            if next_idx < len(units):
                unit = units[next_idx]
                next_idx += 1
                pending[executor.submit(fetch_one, unit)] = unit

        for _ in range(min(max_workers, len(units))):
            _submit_next()

        while pending:
            done, _ = wait(list(pending.keys()), timeout=CIRCUIT_UNIT_TIMEOUT_SECONDS, return_when=FIRST_COMPLETED)
            if not done:
                # TIMEOUT real (2026-08-31, fix -- caso real confirmado en
                # producción: un ciclo quedó colgado >14 minutos acá,
                # esperando indefinidamente). Ninguna de las unidades
                # pendientes respondió dentro de `CIRCUIT_UNIT_TIMEOUT_SECONDS`
                # -- se tratan TODAS como colgadas: se cuentan como error,
                # se abre el circuito, y el ciclo deja de esperarlas. El
                # hilo real puede seguir corriendo de fondo (Python no
                # puede cancelar un future en curso), pero el ciclo nunca
                # vuelve a bloquearse por él.
                for future in list(pending.keys()):
                    unit = pending.pop(future)
                    n = unit_len(unit)
                    stats["attempted"] += n
                    stats["errors"] += n
                circuit_open = True
                continue
            for future in done:
                unit = pending.pop(future)
                n = unit_len(unit)
                try:
                    by_symbol = future.result()
                    stats["attempted"] += n
                    result.update(by_symbol)
                    got = len(by_symbol)
                    stats["success"] += got
                    stats["errors"] += max(0, n - got)
                except BudgetRejectedError:
                    # AJUSTE 2: un rechazo del presupuesto compartido
                    # nunca intentó la red -- no cuenta como intento real
                    # ni como error real, nunca abre el circuito. Se
                    # registra aparte para poder auditarlo sin
                    # contaminar la métrica de salud real de Finnhub.
                    stats["budget_rejected"] += n
                except RateLimitError:
                    stats["attempted"] += n
                    stats["errors"] += n
                    circuit_open = True
                except Exception:
                    stats["attempted"] += n
                    stats["errors"] += n

                if not circuit_open and stats["attempted"] >= min_sample:
                    if stats["errors"] / stats["attempted"] >= error_rate_threshold:
                        circuit_open = True

                if not circuit_open:
                    _submit_next()
    finally:
        # wait=False -- nunca bloquear esta función esperando a que un
        # hilo ya dado por colgado (arriba) termine de verdad. Python no
        # puede cancelar un thread en curso; el proceso tampoco necesita
        # esperarlo -- el executor se libera solo cuando (si) termina.
        executor.shutdown(wait=False)

    if circuit_open:
        stats["aborted"] = sum(unit_len(u) for u in units[next_idx:])
    return result, stats


# Caché y pausa COMPARTIDAS por todas las vistas (Mercado, ETFs Normales,
# Microcap, Volumen, Horario extendido): todas llaman a `_fetch_yahoo_chunk`.
# En overnight Yahoo es la única fuente y cada vista le pedía el universo
# completo por su cuenta, y aun bloqueado seguían reintentando -- con lo que
# Yahoo respondía "Too Many Requests" y nada se actualizaba de noche. Ahora
# (1) un símbolo pedido por varias vistas se consulta una sola vez por TTL, y
# (2) tras un rate-limit todas las vistas dejan de consultar Yahoo durante
# una pausa, para que el bloqueo se levante.
YAHOO_QUOTE_TTL_SECONDS = _env_float("ATLAS_YAHOO_QUOTE_TTL_SECONDS", 90.0)
YAHOO_NIGHT_TTL_SECONDS = _env_float("ATLAS_YAHOO_NIGHT_TTL_SECONDS", 900.0)
_yahoo_cache_lock = threading.Lock()
_yahoo_quote_cache: Dict[str, Tuple[float, Any]] = {}


def _yahoo_blocked() -> bool:
    return yahoo_shared_pause.is_paused()


def _reset_yahoo_shared_state() -> None:
    with _yahoo_cache_lock:
        _yahoo_quote_cache.clear()
    yahoo_shared_pause.reset()


# Gráfico del día por fila (2026-12-07, pedido explícito: "debe ir con el
# gráfico moviéndose según el valor que tenga"). En vez de armarlo punto por
# punto desde que arranca el servidor (que dejaba el gráfico vacío tras cada
# reinicio y toda la noche), se pide a Yahoo el intradía de 5 minutos del día
# (premarket y after-hours incluidos) de las filas que se muestran, 20
# símbolos por consulta, cacheado `SPARK_TTL_SECONDS`. El último punto es el
# precio actual, así el final del gráfico sigue el valor en vivo.
SPARK_ENABLED = _env_bool("ATLAS_MERCADO_SPARK_ENABLED", True)
SPARK_TTL_SECONDS = _env_float("ATLAS_MERCADO_SPARK_TTL_SECONDS", 120.0)
SPARK_POINTS = int(_env_float("ATLAS_MERCADO_SPARK_POINTS", 40))
SPARK_BATCH = 20
SPARK_HISTORY_POINTS = int(_env_float("ATLAS_MERCADO_SPARK_HISTORY_POINTS", 30))
LIVE_TICKS_MAX = int(_env_float("ATLAS_MERCADO_LIVE_TICKS", 40))
_live_ticks_lock = threading.Lock()
_live_ticks: Dict[str, Deque[float]] = {}
SPARK_URL = "https://query1.finance.yahoo.com/v7/finance/spark"
_spark_lock = threading.Lock()
_spark_cache: Dict[str, Tuple[float, List[float]]] = {}


def _downsample(values: List[float], n: int) -> List[float]:
    if len(values) <= n:
        return values
    step = (len(values) - 1) / (n - 1)
    return [values[round(i * step)] for i in range(n)]


def _fetch_spark(symbols: List[str]) -> Dict[str, List[float]]:
    """Intradía del día (5 min, con pre/post) de `symbols`, en lotes de
    `SPARK_BATCH`. Devuelve solo los símbolos con puntos; nunca lanza. Un
    rate-limit activa la misma pausa compartida de Yahoo."""
    if not symbols or yahoo_shared_pause.is_paused():
        return {}
    from yfinance.data import YfData

    data = YfData()
    out: Dict[str, List[float]] = {}
    for i in range(0, len(symbols), SPARK_BATCH):
        chunk = symbols[i:i + SPARK_BATCH]
        by_query = {s.replace(".", "-"): s for s in chunk}
        try:
            payload = data.get_raw_json(SPARK_URL, params={
                "symbols": ",".join(by_query), "range": "1d", "interval": "5m", "includePrePost": "true",
            })
        except Exception as exc:
            if yahoo_shared_pause.looks_like_rate_limit(exc):
                yahoo_shared_pause.trigger()
                break
            continue
        for item in ((payload or {}).get("spark") or {}).get("result") or []:
            original = by_query.get(item.get("symbol"))
            for resp in item.get("response") or []:
                closes = ((resp.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
                points = [round(float(c), 4) for c in closes if c is not None]
                if original and len(points) >= 2:
                    out[original] = _downsample(points, SPARK_POINTS)
    return out


def _record_tick(symbol: str, price: float) -> None:
    """Agrega un punto al tramo en vivo del gráfico, solo si el precio cambió."""
    with _live_ticks_lock:
        dq = _live_ticks.setdefault(symbol, deque(maxlen=LIVE_TICKS_MAX))
        if not dq or dq[-1] != price:
            dq.append(price)


def _compose_sparkline(symbol: str) -> Optional[List[float]]:
    """Gráfico de la fila: el día en tramos de 5 minutos como contexto y, a
    continuación, cada cambio de precio en vivo (un punto por cambio), para
    que la punta se mueva con el valor."""
    with _spark_lock:
        hit = _spark_cache.get(symbol)
    history = list(hit[1]) if hit else []
    with _live_ticks_lock:
        ticks = list(_live_ticks.get(symbol, []))
    points = (_downsample(history, SPARK_HISTORY_POINTS) + ticks) if ticks else history
    return points if len(points) >= 2 else None


def _attach_spark(rows: List[Dict[str, Any]]) -> None:
    """Pone el gráfico en las filas mostradas (intradía cacheado + puntos en
    vivo). Si no hay ni intradía ni puntos en vivo, la fila conserva el
    gráfico que ya traía."""
    if not SPARK_ENABLED or not rows:
        return
    now = time.monotonic()
    with _spark_lock:
        missing = [r["symbol"] for r in rows
                   if r.get("price") is not None
                   and (r["symbol"] not in _spark_cache or now - _spark_cache[r["symbol"]][0] >= SPARK_TTL_SECONDS)]
    if missing:
        fetched = _fetch_spark(missing)
        with _spark_lock:
            for sym in missing:
                if sym in fetched:
                    _spark_cache[sym] = (now, fetched[sym])
    for r in rows:
        if r.get("price") is not None and r.get("data_status") == "FRESCO":
            _record_tick(r["symbol"], r["price"])
        points = _compose_sparkline(r["symbol"])
        if points:
            r["sparkline"] = points


# Carril rápido (2026-12-07, pedido explícito: "quiero que el gráfico se
# mueva instantáneamente con el valor"). El ciclo completo reutiliza cada
# cotización de Yahoo hasta 90 s para no castigar a Yahoo con ~11.000
# símbolos; este hilo aparte pide cada `FAST_SECONDS` solo las filas que se
# muestran (una consulta por lote) y actualiza precio, cambio % y gráfico de
# esas filas en el snapshot. Solo en premarket, regular y after-hours
# (de noche las filas las refresca el Radar: `_refrescar_filas_noche`).
FAST_ENABLED = _env_bool("ATLAS_MERCADO_FAST_ENABLED", True)
FAST_SECONDS = _env_float("ATLAS_MERCADO_FAST_SECONDS", 3.0)
FAST_SESSIONS = ("premarket", "regular", "afterhours")
RADAR_SESSIONS = FAST_SESSIONS + ("overnight",)  # la noche sí se mueve: ver `_overnight_vigentes`
_fast_thread: Optional[threading.Thread] = None
_radar_thread: Optional[threading.Thread] = None


# Cambio del día fuera de la sesión regular (2026-12-09, pedido explícito:
# "que muestre lo mismo que Racional"). Después del cierre Racional y el
# ranking `regularMarketChangePercent` de Yahoo muestran lo que subió el día
# COMPLETO (cierre de hoy vs. cierre de ayer). Atlas medía solo el horario
# extendido (vs. el cierre de hoy) y, para las que no tuvieron operaciones
# extendidas, el cambio del día: dos medidas mezcladas en un mismo ranking.
EXT_DAY_SESSIONS = ("afterhours", "overnight", "closed")


def _con_cambio_del_dia(quote: Any, session: Optional[str]) -> Any:
    """Fuera de la sesión regular, devuelve la cotización con `change_percent`
    = cambio del último día regular (cierre de hoy vs. cierre de ayer). El
    precio (`last_price`) no se toca. Sin los dos datos, la devuelve igual."""
    if session not in EXT_DAY_SESSIONS or quote is None:
        return quote
    regular = getattr(quote, "price_regular", None)
    previous = getattr(quote, "previous_close", None)
    if not regular or not previous:
        return quote
    cambios = {"change_percent": (regular - previous) / previous * 100}
    # De madrugada (hasta las 04:00 de Nueva York) Yahoo marca PREPRE y el
    # proveedor cae al precio regular aunque haya precio extendido de la tarde:
    # se usa ese último precio extendido, que es el que muestra Racional.
    post = getattr(quote, "price_afterhours", None)
    if post and getattr(quote, "last_price", None) == regular:
        cambios["last_price"] = post
    try:
        return dataclasses.replace(quote, **cambios)
    except Exception:
        return quote


def _ext_change_pct(quote: Any, session: Optional[str]) -> Optional[float]:
    """Cambio del horario extendido (precio actual vs. cierre regular de hoy),
    solo para mostrarlo aparte; `None` si no aplica."""
    if session not in EXT_DAY_SESSIONS or quote is None:
        return None
    regular = getattr(quote, "price_regular", None)
    last = getattr(quote, "last_price", None)
    if not regular or last is None or last == regular:
        return None
    return round((last - regular) / regular * 100, 2)


def _shown_rows() -> List[Dict[str, Any]]:
    """Filas visibles en todas las secciones de Mercado (llamar con el lock)."""
    return (
        (_snapshot.get("rows") or [])
        + (_snapshot.get("rows_mercado2") or [])
        + (_snapshot.get("rows_micro") or [])
        + (_snapshot.get("rows_estables") or [])
        + (_snapshot.get("rows_perdedoras") or [])
    )


def _fast_refresh_once() -> int:
    """Refresca las filas mostradas con una consulta a Yahoo. Devuelve cuántas
    filas recibieron un precio fresco. Nunca lanza."""
    if yahoo_shared_pause.is_paused():
        return 0
    with _state_lock:
        shown = _shown_rows()
        symbols = list(dict.fromkeys(r["symbol"].replace(".", "-") for r in shown if r.get("price") is not None))
    if not symbols:
        return 0
    try:
        quotes = YahooFinanceLiveProvider().get_quotes_batch(symbols)
    except RateLimitError:
        yahoo_shared_pause.trigger()
        return 0
    except Exception:
        return 0
    sesion = market_hours.get_session()
    quotes = [_con_cambio_del_dia(q, sesion) for q in quotes]
    now_utc = datetime.now(timezone.utc)
    fetched_at = time.monotonic()
    with _yahoo_cache_lock:
        for q in quotes:
            _yahoo_quote_cache[q.symbol] = (fetched_at, q)
    by_symbol = {q.symbol: q for q in quotes}
    updated = 0
    with _state_lock:
        for r in _shown_rows():
            q = by_symbol.get(r["symbol"].replace(".", "-"))
            if q is None or q.last_price is None or not es_fresco_independiente(q, now_utc):
                continue
            price = q.last_price
            r["price"] = price
            r["ext_change_pct"] = _ext_change_pct(q, sesion)
            if r.get("change_pct") is not None and q.change_percent is not None:
                r["change_pct"] = q.change_percent
                base = price / (1 + q.change_percent / 100) if q.change_percent > -100 else None
                r["change_abs"] = round(price - base, 4) if base else r.get("change_abs")
            ts = q.timestamp if q.timestamp.tzinfo else q.timestamp.replace(tzinfo=timezone.utc)
            r["data_age_seconds"] = round((now_utc - ts).total_seconds(), 1)
            r["data_status"] = "FRESCO"
            r["price_is_stale"] = False
            _record_tick(r["symbol"], price)
            points = _compose_sparkline(r["symbol"])
            if points:
                r["sparkline"] = points
            updated += 1
        if updated:
            _snapshot["fast_updated_at"] = _now_iso()
    return updated


def _fast_loop() -> None:
    while not _stop.is_set():
        try:
            session = market_hours.get_session()
        except Exception:
            session = None
        if FAST_ENABLED and session in FAST_SESSIONS:
            try:
                _fast_refresh_once()
            except Exception:
                pass
        if _stop.wait(FAST_SECONDS):
            break


MAX_OVERNIGHT_FRESCO_S = 180.0  # mismo criterio de frescura que el resto de las sesiones


OVERNIGHT_SCAN_SECONDS = _env_float("ATLAS_MERCADO_OVERNIGHT_SCAN_SECONDS", 90.0)
_overnight_scan_at: Optional[float] = None


def _barrer_overnight(symbols: List[str]) -> None:
    """Precio nocturno del universo, a lo sumo cada `OVERNIGHT_SCAN_SECONDS`.
    Nunca lanza: si falla queda lo último conocido, con su antigüedad real."""
    global _overnight_scan_at
    now = time.monotonic()
    if yahoo_shared_pause.is_paused() or (_overnight_scan_at is not None and now - _overnight_scan_at < OVERNIGHT_SCAN_SECONDS):
        return
    _overnight_scan_at = now
    ysyms = [s.replace(".", "-") for s in symbols]

    def _lote(chunk: List[str]) -> None:
        if yahoo_shared_pause.is_paused():
            return
        try:
            actualizar_overnight(chunk)
        except RateLimitError:
            yahoo_shared_pause.trigger()
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=YAHOO_BATCH_WORKERS) as executor:
        list(executor.map(_lote, [ysyms[i:i + 200] for i in range(0, len(ysyms), 200)]))


def _overnight_vigentes(symbols: List[str], now: Optional[datetime] = None) -> Dict[str, Tuple[float, float, int]]:
    """`{símbolo: (precio, cambio %, epoch)}` de las que YA operaron en esta noche. Un
    precio de una noche anterior nunca cuenta."""
    et = (now or datetime.now(timezone.utc)).astimezone(market_hours.EASTERN)
    inicio = et.replace(hour=20, minute=0, second=0, microsecond=0)
    if et < inicio:
        inicio -= timedelta(days=1)
    desde = inicio.timestamp()
    out: Dict[str, Tuple[float, float, int]] = {}
    for s in symbols:
        q = overnight_quotes.get(s.replace(".", "-"))
        if q is not None and q[2] >= desde:
            out[s] = q
    return out


def _con_precio_nocturno(row: Dict[str, Any], quote: Tuple[float, float, int], now_epoch: float) -> Dict[str, Any]:
    """Campos de la fila medidos en la sesión nocturna, contra el último cierre
    regular. El cambio del día queda en `cambio_dia_pct`."""
    precio, pct, epoch = quote
    edad = max(0.0, round(now_epoch - epoch, 1))
    vencido = edad > MAX_OVERNIGHT_FRESCO_S
    return {
        "price": precio, "change_pct": pct,
        "change_abs": round(precio - precio / (1 + pct / 100), 4) if pct > -100 else None,
        "price_is_stale": vencido, "data_status": "STALE" if vencido else "FRESCO", "data_age_seconds": edad,
        "source": "yahoo", "session_dato": "OVERNIGHT", "overnight_disponible": True, "ext_change_pct": None,
        "cambio_dia_pct": row.get("cambio_dia_pct", row.get("change_pct")),
    }


def _ranking_nocturno(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Ranking de la noche (2026-12-28, pedido explícito): mismo criterio de
    siempre (cambio %, de mayor a menor) sobre las que ya operaron esta noche;
    después, en su orden, las que todavía no. Copias: `rows` no se toca."""
    noche = _overnight_vigentes([r["symbol"] for r in rows])
    ahora = time.time()
    movidas = [{**r, **_con_precio_nocturno(r, noche[r["symbol"]], ahora)} for r in rows if r["symbol"] in noche]
    movidas.sort(key=lambda r: -r["change_pct"])
    return movidas + [r for r in rows if r["symbol"] not in noche]


def _refrescar_filas_noche() -> None:
    """Lleva a las filas visibles los precios nocturnos que el Radar acaba de
    traer, sin consultas extra. El orden lo rehace el ciclo."""
    ahora = time.time()
    with _state_lock:
        filas = [
            r for k in ("rows", "rows_mercado2", "rows_micro") for r in (_snapshot.get(k) or [])
            if r.get("overnight_disponible")
        ]
        noche = _overnight_vigentes([r["symbol"] for r in filas])
        for r in filas:
            q = noche.get(r["symbol"])
            if q is None:
                continue
            r.update(_con_precio_nocturno(r, q, ahora))
            _record_tick(r["symbol"], q[0])
            points = _compose_sparkline(r["symbol"])
            if points:
                r["sparkline"] = points


def _radar_fetch(symbols: List[str]) -> Optional[Dict[str, Tuple[float, float]]]:
    """Precio y cambio % frescos para el Radar de ascenso. Reutiliza lo que el
    carril rápido acaba de traer y consulta a Yahoo solo por el resto. `None` si
    la consulta falló o Yahoo está en pausa: ese instante no se mide."""
    if yahoo_shared_pause.is_paused():
        return None
    if market_hours.get_session() == "overnight":
        try:
            actualizar_overnight([s.replace(".", "-") for s in symbols])
        except RateLimitError:
            yahoo_shared_pause.trigger()
            return None
        except Exception:
            return None
        return {s: q[:2] for s, q in _overnight_vigentes(symbols).items()}
    by_query = {s.replace(".", "-"): s for s in symbols}
    now = time.monotonic()
    quotes: Dict[str, Any] = {}
    with _yahoo_cache_lock:
        for ysym in by_query:
            hit = _yahoo_quote_cache.get(ysym)
            if hit is not None and now - hit[0] < rank_radar.SAMPLE_SECONDS:
                quotes[ysym] = hit[1]
    missing = [y for y in by_query if y not in quotes]
    if missing:
        try:
            nuevos = YahooFinanceLiveProvider().get_quotes_batch(missing)
        except RateLimitError:
            yahoo_shared_pause.trigger()
            return None
        except Exception:
            return None
        fetched_at = time.monotonic()
        with _yahoo_cache_lock:
            for q in nuevos:
                _yahoo_quote_cache[q.symbol] = (fetched_at, q)
        quotes.update({q.symbol: q for q in nuevos})
    session = market_hours.get_session()
    now_utc = datetime.now(timezone.utc)
    out: Dict[str, Tuple[float, float]] = {}
    for ysym, quote in quotes.items():
        q = _con_cambio_del_dia(quote, session)
        if ysym in by_query and q.last_price and q.change_percent is not None and es_fresco_independiente(q, now_utc):
            out[by_query[ysym]] = (q.last_price, q.change_percent)
    return out


def _radar_loop() -> None:
    while not _stop.is_set():
        started = time.monotonic()
        try:
            session = market_hours.get_session()
            rank_radar.tick(session, session in RADAR_SESSIONS, _radar_fetch)
            if session == "overnight":
                _refrescar_filas_noche()
        except Exception:
            pass
        if _stop.wait(max(0.5, rank_radar.SAMPLE_SECONDS - (time.monotonic() - started))):
            break


def _fetch_yahoo_chunk(symbols: List[str]) -> Dict[str, Any]:
    """Un chunk = UNA sesión HTTP compartida (`yf.Tickers`, ya
    implementado en `YahooFinanceProvider.get_quotes()`, heredado sin
    cambios por `YahooFinanceLiveProvider`) -- nunca una sesión nueva por
    símbolo. Si Yahoo devuelve rate-limit, `get_quotes()` ya lo convierte
    en `RateLimitError` y lo relanza de inmediato (comportamiento
    preexistente, reutilizado tal cual) -- se propaga para que el
    circuit breaker del ciclo lo cuente y frene el resto de los chunks.

    Antes de consultar la red reutiliza lo ya pedido hace menos de
    `YAHOO_QUOTE_TTL_SECONDS` (por cualquier vista) y, si Yahoo está en
    pausa por rate-limit, no sale a la red: devuelve lo que haya en caché o
    relanza `RateLimitError`."""
    now = time.monotonic()
    # De noche estos datos (cierre y after-hours) ya no cambian; lo que se mueve
    # viene de `_barrer_overnight`. Así las dos consultas juntas no cargan más.
    ttl = YAHOO_NIGHT_TTL_SECONDS if market_hours.get_session() == "overnight" else YAHOO_QUOTE_TTL_SECONDS
    result: Dict[str, Any] = {}
    missing: List[str] = []
    with _yahoo_cache_lock:
        for sym in symbols:
            hit = _yahoo_quote_cache.get(sym)
            if hit is not None and now - hit[0] < ttl:
                result[sym] = hit[1]
            else:
                missing.append(sym)
    if not missing:
        return result
    if _yahoo_blocked():
        if result:
            return result
        raise RateLimitError("Yahoo en pausa tras un rate-limit reciente -- no se consulta la red")

    provider = YahooFinanceLiveProvider()
    try:
        quotes = provider.get_quotes_batch(missing)
    except RateLimitError:
        yahoo_shared_pause.trigger()
        if result:
            return result
        raise
    fetched_at = time.monotonic()
    with _yahoo_cache_lock:
        for q in quotes:
            _yahoo_quote_cache[q.symbol] = (fetched_at, q)
    result.update({q.symbol: q for q in quotes})
    return result


def _fetch_yahoo_batch(symbols: List[str]) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Fallback SOLO para los símbolos ya identificados como stale en
    Tradier este ciclo (nunca para el universo completo, y nunca -- bajo
    ninguna circunstancia -- con la sesión cerrada, ver `_run_cycle_body`).
    Se agrupa en lotes de `YAHOO_BATCH_SIZE` (sesión HTTP compartida por
    lote, en vez de una sesión nueva por símbolo) y se envían de a
    `YAHOO_BATCH_WORKERS` a la vez -- el circuit breaker puede frenar
    antes de agotar la lista completa."""
    if not symbols:
        return {}, _empty_circuit_stats()
    chunks = [symbols[i:i + YAHOO_BATCH_SIZE] for i in range(0, len(symbols), YAHOO_BATCH_SIZE)]
    return _fetch_with_circuit_breaker(
        chunks, _fetch_yahoo_chunk, len, YAHOO_BATCH_WORKERS, CIRCUIT_MIN_SAMPLE, CIRCUIT_ERROR_RATE,
    )


def _fetch_one_finnhub_unit(provider: FinnhubProvider, symbol: str) -> Dict[str, Any]:
    """2026-09-14 (autorizado explícitamente, presupuesto compartido de
    Finnhub): antes de la request real, consulta el presupuesto
    compartido -- market_view es el consumidor de MENOR prioridad de los
    3 (ver `finnhub_shared_budget.py`). Sin cupo -> AJUSTE 2 (mismo día):
    lanza `BudgetRejectedError` en vez de devolver `{}` en silencio, para
    que `_fetch_with_circuit_breaker()` pueda distinguirlo de un error
    real de Finnhub -- la red nunca se toca en ese caso. Un error real
    del proveedor (`get_quote()` falla) sigue devolviendo `{}` tal cual
    ya hacía -- comportamiento intacto, `_fetch_with_circuit_breaker()`
    ya lo cuenta como error real vía `max(0, n - got)`."""
    if not finnhub_shared_budget.try_acquire("market_view"):
        raise BudgetRejectedError(symbol)
    try:
        return {symbol: provider.get_quote(symbol)}
    except Exception:
        return {}


def _fetch_finnhub_batch(symbols: List[str], provider: Optional[FinnhubProvider]) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Fallback de último nivel -- SOLO para símbolos que ni Tradier ni
    Yahoo pudieron resolver frescos este ciclo. `provider=None` (sin
    `FINNHUB_API_KEY`) devuelve vacío de inmediato, sin intentar red --
    "mejor esfuerzo", nunca bloquea Mercado esperando Finnhub. Mismo
    circuit breaker que Yahoo (unidad = 1 símbolo -- Finnhub no tiene
    lote real en el free tier, ya documentado en `finnhub_provider.py`)."""
    if not symbols or provider is None:
        return {}, _empty_circuit_stats()
    return _fetch_with_circuit_breaker(
        symbols, lambda s: _fetch_one_finnhub_unit(provider, s), lambda _s: 1,
        FINNHUB_BATCH_WORKERS, CIRCUIT_MIN_SAMPLE, CIRCUIT_ERROR_RATE,
    )


def _run_cycle_body(symbols_override: Optional[List[str]] = None) -> float:
    t0 = time.time()

    # Sesión calculada AL PRINCIPIO (2026-09-01, overnight, autorizado
    # explícitamente) -- antes se calculaba recién después de consultar
    # Tradier; ahora decide de entrada si Tradier siquiera se consulta
    # este ciclo. "overnight" (20:00-04:00 ET, ver market_hours.py) es la
    # única sesión activa donde Tradier se salta por completo.
    try:
        session_now = market_hours.get_session()
    except Exception:
        session_now = None
    is_overnight = session_now == "overnight"
    try:
        prevclose_key = (market_hours.market_date(), session_now)
    except Exception:
        prevclose_key = (None, session_now)

    # Universo COMPLETO de Racional (EQUITY+ETF+ETN, 2.577 reales) -- sin
    # filtro nuevo, sin agregar ni quitar ningún símbolo. `load_universe()`
    # ya es la fuente completa de `Universe`, no se toca ese módulo.
    # `symbols_override` (opcional, nunca usado por el hilo de fondo) es
    # solo para pruebas/diagnóstico reales de alcance acotado -- corre el
    # ciclo real completo (Tradier+fallback) sobre un subconjunto chico,
    # sin tocar el comportamiento por defecto (`None` = universo completo).
    instruments = list(load_universe().values())
    if symbols_override:
        override_set = set(symbols_override)
        instruments = [a for a in instruments if a.symbol in override_set]
    originals = [a.symbol for a in instruments]
    name_by_original = {a.symbol: a.name for a in instruments}

    # Normalización -- MISMA función pura ya usada por
    # `atlas_live/data_fusion/universe_quotes.py`, sin modificarla.
    # Uno-a-muchos a propósito (ej. "PBR.A"/"PBRA" -> mismo query_symbol
    # real de Tradier) -- mismo criterio ya validado en ese módulo. Se
    # calcula SIEMPRE, incluso en overnight: el fallback multi-fuente y el
    # resolver de más abajo la necesitan sin importar si Tradier participó
    # este ciclo.
    normalized: Dict[str, str] = {}
    query_to_originals: Dict[str, List[str]] = {}
    for sym in originals:
        n = normalize(sym)
        normalized[sym] = n.query_symbol
        query_to_originals.setdefault(n.query_symbol, []).append(sym)

    quotes_by_query: Dict[str, Any] = {}
    chunks: List[List[str]] = []
    chunk_errors = 0

    if not is_overnight:
        tradier_provider = build_tradier_provider()
        if tradier_provider is None:
            raise RuntimeError("TRADIER_API_TOKEN no configurado -- Mercado no puede operar sin Tradier")

        query_symbols = list(query_to_originals.keys())
        chunks = [
            query_symbols[i:i + TRADIER_CHUNK_SIZE]
            for i in range(0, len(query_symbols), TRADIER_CHUNK_SIZE)
        ]

        # Paralelización -- el único cambio real frente al patrón secuencial
        # ya usado en `fetch_universe_quotes()`. Un chunk roto no descarta
        # los demás: se captura por-future, se cuenta, se sigue.
        with ThreadPoolExecutor(max_workers=max(1, min(MAX_WORKERS, len(chunks) or 1))) as executor:
            futures = {executor.submit(_fetch_chunk, tradier_provider, chunk): chunk for chunk in chunks}
            for future in as_completed(futures):
                try:
                    quotes = future.result()
                    for q in quotes:
                        quotes_by_query[q.symbol] = q
                except Exception:
                    chunk_errors += 1
    # else: overnight -- Tradier se salta por completo, a propósito (pedido
    # explícito: "no quiero llamadas innecesarias a Tradier" durante esta
    # sesión). Ni siquiera hace falta un TRADIER_API_TOKEN configurado
    # para que Mercado siga funcionando overnight. `quotes_by_query` queda
    # vacío -> TODO el universo entra al fallback de Yahoo/Finnhub más
    # abajo, sin ningún cambio en esa lógica (ya maneja
    # `quotes_by_query.get(...) -> None` con gracia).

    now_utc = datetime.now(timezone.utc)

    # --- Multi-fuente (2026-08-31, autorizado explícitamente) ---------------
    # Tradier ya resolvió arriba (quotes_by_query). Acá se identifican los
    # símbolos cuyo dato de Tradier NO es fresco este ciclo (ausente o
    # `price_is_stale=True`) -- SOLO esos pasan a Yahoo, y solo los que
    # Yahoo tampoco pudo refrescar pasan a Finnhub. Nunca se consulta
    # Yahoo/Finnhub para el universo completo.
    tradier_stale_originals: List[str] = []
    tradier_fresh_count = 0
    tradier_stale_count = 0
    for original, query_symbol in normalized.items():
        q = quotes_by_query.get(query_symbol)
        if es_tradier_fresco(q):
            tradier_fresh_count += 1
        else:
            tradier_stale_count += 1
            tradier_stale_originals.append(original)

    fallback_candidates = tradier_stale_originals
    if FALLBACK_MAX_SYMBOLS_PER_CYCLE and len(fallback_candidates) > FALLBACK_MAX_SYMBOLS_PER_CYCLE:
        fallback_candidates = fallback_candidates[:FALLBACK_MAX_SYMBOLS_PER_CYCLE]

    yahoo_by_original: Dict[str, Any] = {}
    yahoo_stats = _empty_circuit_stats()
    finnhub_by_original: Dict[str, Any] = {}
    finnhub_stats = _empty_circuit_stats()

    # CERRADO -- el fallback NUNCA se activa, sin importar cuántos
    # símbolos de Tradier estén stale (2026-09-01, autorizado
    # explícitamente tras medir 2.577 llamadas Yahoo/421s con el mercado
    # cerrado). Defensa en profundidad: `_loop()` ya evita llamar a
    # `run_market_cycle_once()` fuera de sesión activa, pero este guard
    # protege igual una invocación directa/admin/diagnóstico -- Mercado
    # nunca genera una tormenta de requests solo porque el mercado está
    # cerrado, sin importar quién dispare el ciclo.
    fallback_allowed = MULTI_SOURCE_ENABLED and _is_active_session(session_now) and bool(fallback_candidates)

    if fallback_allowed:
        yahoo_by_original, yahoo_stats = _fetch_yahoo_batch(fallback_candidates)

        still_stale = [
            o for o in fallback_candidates
            if not es_fresco_independiente(yahoo_by_original.get(o), now_utc)
        ]
        if still_stale:
            finnhub_provider = _build_finnhub_provider()
            finnhub_by_original, finnhub_stats = _fetch_finnhub_batch(still_stale, finnhub_provider)

    yahoo_fresh_count = sum(1 for o in fallback_candidates if es_fresco_independiente(yahoo_by_original.get(o), now_utc))
    finnhub_fresh_count = sum(1 for o in finnhub_by_original if es_fresco_independiente(finnhub_by_original.get(o), now_utc))

    # El universo COMPLETO (2.577) SIEMPRE se representa -- un instrumento
    # nunca desaparece del ranking solo porque su batch de Tradier falló
    # este ciclo. `resolver_mejor_precio()` decide, por símbolo, cuál de
    # las 3 fuentes (o el cache) es el mejor dato disponible -- FRESCO >
    # STALE, nunca al revés, nunca se inventa un precio (Caso E).
    rows: List[Dict[str, Any]] = []
    cache_used_count = 0
    sin_dato_count = 0
    for original, query_symbol in normalized.items():
        tradier_q = quotes_by_query.get(query_symbol)
        yahoo_q = yahoo_by_original.get(original)
        finnhub_q = finnhub_by_original.get(original)
        with _last_known_lock:
            cached = _last_known_by_symbol.get(original)

        resuelto = resolver_mejor_precio(original, tradier_q, yahoo_q, finnhub_q, now_utc, cached=cached)

        # Fuera de la sesión regular el cambio mostrado es el del DÍA (como
        # Racional y el ranking de Yahoo) y no depende de cuándo fue la última
        # operación extendida: se usa el dato de Yahoo aunque esté "vencido"
        # para el criterio de 180 s (el cambio del día ya está cerrado) y solo
        # el precio/estado reflejan la frescura real.
        if (session_now in EXT_DAY_SESSIONS and yahoo_q is not None
                and resuelto.source in ("yahoo", "cache", "sin_dato", "finnhub")):
            yq = _con_cambio_del_dia(yahoo_q, session_now)
            if yq is not yahoo_q and yq.last_price is not None:
                fresco = es_fresco_independiente(yq, now_utc)
                resuelto = dataclasses.replace(
                    resuelto, price=yq.last_price, previous_close=yq.previous_close,
                    change_pct=yq.change_percent, source="yahoo", timestamp=yq.timestamp,
                    is_stale=not fresco, price_basis="yahoo_fresh" if fresco else "yahoo_stale",
                )

        # (2026-12-11, caso real YSXT +100,9%: sin operaciones por ~6 min, su dato
        # de Yahoo superaba los 180 s y el resolver devolvía la COPIA de un ciclo
        # anterior, que el ranking manda al grupo de "cache" y la sacaba del top.)
        # Un dato de Yahoo, aunque esté "vencido", nunca es más viejo que esa
        # copia (que salió de Yahoo antes): se usa y se marca STALE.
        if (session_now not in EXT_DAY_SESSIONS and yahoo_q is not None
                and yahoo_q.last_price is not None
                and resuelto.source in ("cache", "sin_dato")):
            resuelto = dataclasses.replace(
                resuelto, price=yahoo_q.last_price, previous_close=yahoo_q.previous_close,
                change_pct=yahoo_q.change_percent, source="yahoo", timestamp=yahoo_q.timestamp,
                is_stale=True, price_basis="yahoo_stale",
            )

        if resuelto.source == "sin_dato":
            sin_dato_count += 1
            rows.append({
                "symbol": original,
                "name": name_by_original.get(original, original),
                "price": None,
                "change_abs": None,
                "change_pct": None,
                "price_is_stale": None,
                "data_age_seconds": None,
                "sparkline": [],
                "data_status": "SIN_DATO",
                "source": "sin_dato",
            })
            continue

        if resuelto.source == "cache":
            cache_used_count += 1

        # Plausibilidad de `previous_close` (2026-09-22, caso real VWAV --
        # Tradier devolvió prevclose=$0,31 en vez de ~$6,20, produciendo un
        # "+1.825%" absurdo, coherente con su propio last/prevclose pero
        # roto en el origen). `previous_close` es el cierre del día
        # ANTERIOR -- un valor fijo que, dentro del mismo día, NUNCA debería
        # cambiar de un ciclo a otro. Si el nuevo valor difiere del último
        # `previous_close` genuinamente fresco que Mercado ya tenía
        # cacheado para este símbolo por más de `PREVCLOSE_IMPLAUSIBLE_TOLERANCE_PCT`,
        # se trata como no confiable -- nunca se inventa un % corregido,
        # se muestra "sin dato" (change_abs/change_pct en None), igual
        # criterio que el resto del proyecto ("nunca inventar, declarar
        # explícitamente"). El precio (`price`) NO se toca -- viene de
        # `last`/bid-ask, una fuente independiente del `prevclose` roto.
        # Solo se compara contra un `previous_close` del MISMO día y la MISMA
        # sesión (2026-12-08, casos reales AUID +148% y MYND +67% sin %):
        # entre días, y al pasar de premarket a regular, Yahoo cambia de
        # cierre de referencia legítimamente; comparar contra el de antes
        # dejaba la acción sin % el resto del día (el cache nunca se pisaba).
        prevclose_confiable = True
        candidato = None
        if (resuelto.previous_close is not None and cached and cached.get("previous_close")
                and cached.get("prevclose_key") == prevclose_key):
            prev_cached = cached["previous_close"]
            diff_pct = abs(resuelto.previous_close - prev_cached) / prev_cached * 100
            if diff_pct > PREVCLOSE_IMPLAUSIBLE_TOLERANCE_PCT:
                prevclose_confiable = False
                cand = cached.get("prevclose_candidate")
                if cand and abs(resuelto.previous_close - cand[0]) / cand[0] * 100 <= PREVCLOSE_IMPLAUSIBLE_TOLERANCE_PCT:
                    candidato = cand
                    if time.monotonic() - cand[1] >= PREVCLOSE_ACCEPT_AFTER_SECONDS:
                        prevclose_confiable = True  # estable el tiempo suficiente: es el valor real
                        candidato = None
                else:
                    candidato = (resuelto.previous_close, time.monotonic())

        change_abs = (
            round(resuelto.price - resuelto.previous_close, 4)
            if resuelto.price is not None and resuelto.previous_close is not None and prevclose_confiable else None
        )
        change_pct_final = resuelto.change_pct if prevclose_confiable else None
        data_age_seconds = None
        if resuelto.timestamp is not None:
            ts = resuelto.timestamp if resuelto.timestamp.tzinfo else resuelto.timestamp.replace(tzinfo=timezone.utc)
            data_age_seconds = round((now_utc - ts).total_seconds(), 1)

        # El sparkline solo acumula puntos genuinamente frescos (nunca
        # duplica el mismo precio de cache/stale en cada ciclo).
        if resuelto.is_stale:
            with _sparkline_lock:
                sparkline = list(_sparkline_by_symbol.get(original, []))
        else:
            with _sparkline_lock:
                dq = _sparkline_by_symbol.setdefault(original, deque(maxlen=SPARKLINE_MAX_POINTS))
                if resuelto.price is not None:
                    dq.append(resuelto.price)
                sparkline = list(dq)
            # Cache de último dato conocido -- SOLO se actualiza con un
            # resultado genuinamente fresco (nunca con "cache"/"sin_dato"),
            # para que no se retroalimente a sí mismo con datos viejos.
            # `previous_close` cacheado NUNCA se pisa con un valor marcado
            # no confiable -- así el próximo ciclo sigue comparando contra
            # el último `prevclose` bueno conocido, en vez de quedar
            # "envenenado" por el dato roto de este ciclo.
            with _last_known_lock:
                _last_known_by_symbol[original] = {
                    "price": resuelto.price,
                    "previous_close": resuelto.previous_close if prevclose_confiable else (cached or {}).get("previous_close"),
                    "prevclose_key": prevclose_key,
                    "prevclose_candidate": candidato,
                    "change_pct": change_pct_final,
                    "price_basis": resuelto.price_basis,
                    "source": resuelto.source,
                    "cached_at": now_utc,
                }

        rows.append({
            "symbol": original,
            "name": name_by_original.get(original, original),
            "price": resuelto.price,
            "change_abs": change_abs,
            "change_pct": change_pct_final,
            "price_is_stale": resuelto.is_stale,
            "data_age_seconds": data_age_seconds,
            "sparkline": sparkline,
            "data_status": "STALE" if resuelto.is_stale else "FRESCO",
            "source": resuelto.source,
            "session_dato": resuelto.session,
            "overnight_disponible": resuelto.overnight_disponible,
            "prevclose_confiable": prevclose_confiable,
            "ext_change_pct": _ext_change_pct(_con_cambio_del_dia(yahoo_q, session_now), session_now),
        })

    # Diagnóstico: acciones con precio pero sin % (cierre anterior no confiable
    # o ausente) -- quedan al fondo del ranking, así que conviene poder verlas.
    sin_pct = [r["symbol"] for r in rows if r["price"] is not None and r["change_pct"] is None]
    sin_pct_n = len(sin_pct)
    sin_pct_muestra = sin_pct[:30]

    # Ranking -- siempre descendente. Prioridad FRESCO > STALE > SIN_DATO
    # (puntos 1-2); dentro de FRESCO/STALE, `change_pct` descendente con
    # los `None` al final de su propio grupo (punto 3-4); SIN_DATO siempre
    # último (punto 5).
    # (2026-12-10, caso real YSXT +409%: Racional/Yahoo la muestran primera, pero
    # Atlas la mandaba al fondo por no haber operado en los últimos 3 min.) El
    # cambio del día viene de Yahoo y no caduca porque el último trade sea de
    # hace unos minutos: FRESCO y STALE se ordenan juntos por cambio; solo van
    # después los datos que realmente son viejos (caché de ciclos anteriores) y
    # al final los SIN_DATO. La frescura se sigue viendo en cada fila.
    # Una acción que no opera hace días (ej. ASPCR, INACR) conserva el % de su
    # última sesión en Yahoo: no es un "mover de hoy". Se considera de la
    # jornada actual a la que operó en el último día de mercado visto (el día,
    # en Nueva York, de las operaciones más recientes del universo).
    def _dia_ny(r):
        edad = r.get("data_age_seconds")
        if edad is None:
            return None
        try:
            return market_hours.market_date(now_utc - timedelta(seconds=edad))
        except Exception:
            return None

    dias = Counter(d for d in (_dia_ny(r) for r in rows) if d)
    dia_ref = max((d for d, n in dias.items() if n >= 20), default=None)

    def _bucket(r):
        if r["data_status"] == "SIN_DATO":
            return 3
        if r.get("source") == "cache":
            return 2
        dia = _dia_ny(r)
        if dia_ref and dia and dia < dia_ref:
            return 1  # no operó en la última jornada
        return 0

    rows.sort(key=lambda r: (
        _bucket(r),
        r["change_pct"] is None,
        -(r["change_pct"] or 0.0),
    ))

    rows_dia = rows  # "Subida continua" se mide siempre sobre el día
    if is_overnight:
        _barrer_overnight(originals)
        rows = _ranking_nocturno(rows)

    # Conteos de auditoría -- SIEMPRE sobre el universo COMPLETO (nunca
    # solo el top mostrado), para que el diagnóstico de salud del
    # pipeline (cuántos frescos/stale/sin_dato de los 2.577) siga siendo
    # honesto sin importar cuántas filas se terminen mostrando.
    frescos = sum(1 for r in rows if r["data_status"] == "FRESCO")
    stale_cache = sum(1 for r in rows if r["data_status"] == "STALE")
    sin_datos = sum(1 for r in rows if r["data_status"] == "SIN_DATO")

    # Mercado muestra únicamente el TOP (pedido explícito 2026-08-31,
    # "simplificar Mercado a lo que realmente necesitamos") -- el orden ya
    # es exclusivamente FRESCO>STALE>SIN_DATO + change_pct DESC (arriba),
    # nunca volumen/predicción/score. El corte es solo de PRESENTACIÓN:
    # no cambia el fallback, el resolver, ni los conteos de auditoría.
    rows_mercado2 = [r for r in rows if r["change_pct"] is not None and r["change_pct"] > MERCADO2_UMBRAL_PCT]
    rows = [r for r in rows if not (r["change_pct"] is not None and r["change_pct"] > MERCADO2_UMBRAL_PCT)]
    # Radar de ascenso (2026-12-27, pedido explícito): recibe las primeras del
    # ranking ya ordenado para seguir sus posiciones; no lo modifica.
    try:
        if session_now == "overnight":
            candidatas = [r for r in rows[:rank_radar.POOL_SIZE] if r.get("overnight_disponible")]
        else:
            candidatas = [r for r in rows[:rank_radar.POOL_SIZE] if _bucket(r) == 0]
        rank_radar.set_pool(candidatas, session_now)
    except Exception:
        pass  # es solo seguimiento: nunca puede tumbar el ciclo de Mercado
    # Estables (2026-12-10, pedido explícito): las 10 que suben más parejo desde
    # que abrió el premarket. Se eligen entre las que más suben hoy y operaron en
    # la última jornada; ver `stable_risers`.
    rows_estables: List[Dict[str, Any]] = []
    estables_candidatas = 0
    estables_cumplen = 0
    try:
        pool = [
            r for r in rows_dia
            if r["price"] is not None and 0 < (r["change_pct"] or 0) <= MERCADO2_UMBRAL_PCT and _bucket(r) == 0
        ][:stable_risers.POOL_SIZE]
        estables_candidatas = len(pool)
        series = stable_risers.fetch_series([r["symbol"] for r in pool])
        rows_estables, estables_cumplen = stable_risers.rank(pool, series)
    except Exception:
        pass  # Estables es solo presentación: nunca puede tumbar el ciclo de Mercado

    # Perdedoras (2026-12-11, pedido explícito): lista diaria del usuario, con su
    # propia consulta a Yahoo (incluye warrants/rights que no están en el universo).
    rows_perdedoras: List[Dict[str, Any]] = []
    perdedoras_fecha = None
    try:
        lista = perdedoras.load_list()
        perdedoras_fecha = lista["fecha"]
        if lista["simbolos"]:
            ysyms = [i.get("yahoo") or i["symbol"].replace(".", "-") for i in lista["simbolos"]]
            quotes_p = _fetch_yahoo_chunk(ysyms)
            rows_perdedoras = perdedoras.build_rows(
                lista["simbolos"], quotes_p, now_utc, es_fresco_independiente,
                lambda q: _con_cambio_del_dia(q, session_now),
                lambda q: _ext_change_pct(q, session_now),
            )
    except Exception:
        pass  # la lista es solo presentación: nunca puede tumbar el ciclo de Mercado

    micro_orig = [
        r for r in rows
        if r["price"] is not None and r["price"] <= MERCADO_MICRO_PRECIO_MAX
    ][:MERCADO_TOP_N]
    rows = rows[:MERCADO_TOP_N]
    try:
        en_principal = {id(r) for r in rows}
        _attach_spark(rows + rows_mercado2 + [r for r in micro_orig if id(r) not in en_principal] + rows_estables + rows_perdedoras)
    except Exception:
        pass  # el gráfico es solo presentación: nunca puede tumbar el ciclo de Mercado
    # Copias: una acción puede estar en Mercado y en Micro con un rank distinto.
    rows_micro = [dict(r) for r in micro_orig]
    for lista in (rows, rows_mercado2, rows_micro):
        for i, r in enumerate(lista, start=1):
            r["rank"] = i

    duration = round(time.time() - t0, 2)
    with _state_lock:
        _snapshot["generated_at"] = _now_iso()
        _snapshot["cycle_duration_s"] = duration
        _snapshot["session_at_generation"] = session_now
        _snapshot["rows"] = rows
        _snapshot["rows_mercado2"] = rows_mercado2
        _snapshot["rows_micro"] = rows_micro
        _snapshot["rows_estables"] = rows_estables
        _snapshot["rows_perdedoras"] = rows_perdedoras
        _snapshot["perdedoras_fecha"] = perdedoras_fecha
        _snapshot["estables_candidatas"] = estables_candidatas
        _snapshot["estables_cumplen"] = estables_cumplen
        _snapshot["sin_pct_n"] = sin_pct_n
        _snapshot["sin_pct_muestra"] = sin_pct_muestra
        _snapshot["total_universe"] = len(originals)
        _snapshot["resueltos"] = frescos + stale_cache
        _snapshot["frescos"] = frescos
        _snapshot["stale_cache"] = stale_cache
        _snapshot["sin_datos"] = sin_datos
        _snapshot["chunks_total"] = len(chunks)
        _snapshot["chunks_error"] = chunk_errors
        _snapshot["tradier_fresh"] = tradier_fresh_count
        _snapshot["tradier_stale"] = tradier_stale_count
        _snapshot["yahoo_checked"] = yahoo_stats["attempted"]
        _snapshot["yahoo_attempted"] = yahoo_stats["attempted"]
        _snapshot["yahoo_fresh"] = yahoo_fresh_count
        _snapshot["yahoo_success"] = yahoo_stats["success"]
        _snapshot["yahoo_errors"] = yahoo_stats["errors"]
        _snapshot["yahoo_aborted"] = yahoo_stats["aborted"]
        _snapshot["finnhub_checked"] = finnhub_stats["attempted"]
        _snapshot["finnhub_attempted"] = finnhub_stats["attempted"]
        _snapshot["finnhub_fresh"] = finnhub_fresh_count
        _snapshot["finnhub_success"] = finnhub_stats["success"]
        _snapshot["finnhub_errors"] = finnhub_stats["errors"]
        _snapshot["finnhub_aborted"] = finnhub_stats["aborted"]
        _snapshot["finnhub_budget_rejected"] = finnhub_stats["budget_rejected"]
        _snapshot["cache_used"] = cache_used_count
        _snapshot["sin_dato_final"] = sin_dato_count
        _snapshot["ultimo_error"] = None
        _snapshot["cycles_total"] += 1
        _snapshot["cycles_ok"] += 1
    return duration


def run_market_cycle_once(symbols_override: Optional[List[str]] = None) -> Optional[float]:
    """Corre UN ciclo completo (no reentrante, mismo criterio que
    `radar_worker.run_sweep_once()`). Devuelve la duración en segundos, o
    `None` si no corrió (lock ocupado, sin token, o cualquier excepción --
    nunca propaga hacia el llamador). `symbols_override` es solo para
    pruebas/diagnóstico de alcance acotado -- el hilo de fondo (`_loop()`)
    nunca lo pasa."""
    if not _lock.acquire(blocking=False):
        return None
    try:
        return _run_cycle_body(symbols_override=symbols_override)
    except Exception as exc:
        with _state_lock:
            _snapshot["ultimo_error"] = f"{type(exc).__name__}: {exc}"
            _snapshot["cycles_total"] += 1
            _snapshot["cycles_error"] += 1
        return None
    finally:
        _lock.release()


def _loop() -> None:
    while not _stop.is_set():
        try:
            session = market_hours.get_session()
        except Exception:
            session = None
        if _is_active_session(session):
            duration = run_market_cycle_once()
            interval = _next_interval(duration)
        else:
            # Cerrado (incluye fin de semana): no consulta Tradier, solo
            # revisa cada rato si ya abrió -- el snapshot servido queda con
            # su antigüedad real, nunca se finge un dato nuevo.
            interval = IDLE_RECHECK_SECONDS
        if _stop.wait(interval):
            break


def start_market_view() -> None:
    """Arranca el hilo una sola vez por proceso. No hace nada si está
    deshabilitado por entorno (`ATLAS_MARKET_VIEW_ENABLED=false`)."""
    global _thread
    if not MARKET_VIEW_ENABLED:
        return
    if _thread is not None:
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True, name="market_view")
    _thread.start()
    global _fast_thread
    if FAST_ENABLED and _fast_thread is None:
        _fast_thread = threading.Thread(target=_fast_loop, daemon=True, name="market_view_fast")
        _fast_thread.start()
    global _radar_thread
    if rank_radar.ENABLED and _radar_thread is None:
        _radar_thread = threading.Thread(target=_radar_loop, daemon=True, name="rank_radar")
        _radar_thread.start()


def request_stop() -> None:
    _stop.set()


def get_market_snapshot() -> Dict[str, Any]:
    """Solo lectura -- copia superficial del snapshot cacheado. Nunca
    dispara una consulta nueva a Tradier; el endpoint público lee
    exactamente esto, tantas veces por segundo como pida el frontend, sin
    costo adicional."""
    with _state_lock:
        return dict(_snapshot)
