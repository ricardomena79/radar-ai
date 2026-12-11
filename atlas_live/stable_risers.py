"""Estables: las acciones que SUBEN de forma más pareja desde que abrió el premarket.

Pedido explícito (2026-12-10): "10 acciones que sean las más estables en su alza
desde que abra el pre, para seguirlas y ver su evolución".

Es una herramienta de seguimiento, no una recomendación de compra: ordena por una
medida objetiva de qué tan limpia fue la subida, y deja a la vista cada número.

Para cada acción se toman los cierres de 5 minutos del día (premarket incluido) y se
mide:
  - `desde_pre_pct`   subida desde el primer precio del día hasta el último.
  - `estabilidad_pct` R² de la recta precio-tiempo (100 = subida perfectamente pareja).
  - `caida_max_pct`   mayor caída desde un máximo previo (peak-to-trough).
  - `velas_alza_pct`  de las velas que cambiaron de precio, cuántas subieron.
  - `retroceso_pct`   cuánto está hoy por debajo de su máximo del día.

Pasa el filtro solo si sube de verdad (>= MIN_GAIN_PCT), con tendencia clara
(R² >= MIN_R2), sin caídas grandes frente a lo que ganó (MAX_DD_RATIO) ni en términos
absolutos (MAX_DD_ABS_PCT) y sin estar colapsando (MAX_PULLBACK_RATIO). Puntaje = R² × ln(1 + subida) × (1 − caída/subida):
premia la subida pareja Y de buen tamaño, no la microsubida perfecta.
"""

import math
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from atlas_live.data_fusion import yahoo_shared_pause


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


TOP_N = int(_env_float("ATLAS_ESTABLES_TOP_N", 10))
POOL_SIZE = int(_env_float("ATLAS_ESTABLES_POOL", 250))        # candidatas: las que más suben hoy
MIN_BARS = int(_env_float("ATLAS_ESTABLES_MIN_BARS", 10))      # velas de 5 min mínimas (~50 min de datos)
MIN_ACTIVE_RATIO = _env_float("ATLAS_ESTABLES_MIN_ACTIVE", 0.25)  # velas con cambio de precio (liquidez)
MIN_GAIN_PCT = _env_float("ATLAS_ESTABLES_MIN_GAIN_PCT", 3.0)
MIN_R2 = _env_float("ATLAS_ESTABLES_MIN_R2", 0.5)
MAX_DD_RATIO = _env_float("ATLAS_ESTABLES_MAX_DD_RATIO", 0.35)
MAX_DD_ABS_PCT = _env_float("ATLAS_ESTABLES_MAX_DD_ABS_PCT", 15.0)  # tope absoluto: una caida de 25% no es "estable"
MAX_PULLBACK_RATIO = _env_float("ATLAS_ESTABLES_MAX_PULLBACK_RATIO", 0.4)
SERIES_TTL_SECONDS = _env_float("ATLAS_ESTABLES_TTL_SECONDS", 90.0)
SERIES_BATCH = 20
SERIES_URL = "https://query1.finance.yahoo.com/v7/finance/spark"

Series = List[Tuple[int, float]]  # (epoch segundos, cierre)

_lock = threading.Lock()
_series_cache: Dict[str, Tuple[float, Series]] = {}


def reset_cache() -> None:
    with _lock:
        _series_cache.clear()


def _parse_item(item: Dict[str, Any]) -> Series:
    for resp in item.get("response") or []:
        stamps = resp.get("timestamp") or []
        closes = ((resp.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        out = [(int(t), float(c)) for t, c in zip(stamps, closes) if t is not None and c is not None and c > 0]
        if out:
            return out
    return []


def fetch_series(symbols: List[str]) -> Dict[str, Series]:
    """Velas de 5 min del día (con pre/post) de `symbols`, con caché de
    `SERIES_TTL_SECONDS`. Nunca lanza; un rate-limit activa la pausa compartida
    de Yahoo y se devuelve lo que haya en caché."""
    now = time.monotonic()
    result: Dict[str, Series] = {}
    missing: List[str] = []
    with _lock:
        for sym in symbols:
            hit = _series_cache.get(sym)
            if hit is not None:
                result[sym] = hit[1]
                if now - hit[0] >= SERIES_TTL_SECONDS:
                    missing.append(sym)
            else:
                missing.append(sym)
    if not missing or yahoo_shared_pause.is_paused():
        return result
    from yfinance.data import YfData

    data = YfData()
    for i in range(0, len(missing), SERIES_BATCH):
        chunk = missing[i:i + SERIES_BATCH]
        by_query = {s.replace(".", "-"): s for s in chunk}
        try:
            payload = data.get_raw_json(SERIES_URL, params={
                "symbols": ",".join(by_query), "range": "1d", "interval": "5m", "includePrePost": "true",
            })
        except Exception as exc:
            if yahoo_shared_pause.looks_like_rate_limit(exc):
                yahoo_shared_pause.trigger()
                break
            continue
        fetched_at = time.monotonic()
        for item in ((payload or {}).get("spark") or {}).get("result") or []:
            original = by_query.get(item.get("symbol"))
            series = _parse_item(item)
            if original and series:
                with _lock:
                    _series_cache[original] = (fetched_at, series)
                result[original] = series
    return result


def analyze(series: Series) -> Optional[Dict[str, Any]]:
    """Métricas de estabilidad de la subida, o `None` si no hay datos suficientes."""
    if len(series) < MIN_BARS:
        return None
    times = [t for t, _ in series]
    prices = [p for _, p in series]
    first, last = prices[0], prices[-1]
    if first <= 0:
        return None
    gain_pct = (last / first - 1) * 100

    moves = [b - a for a, b in zip(prices, prices[1:])]
    changed = [m for m in moves if m != 0]
    active_ratio = len(changed) / len(moves) if moves else 0.0
    ups = sum(1 for m in changed if m > 0)
    up_share = ups / len(changed) if changed else 0.0

    # R² de la recta precio ~ tiempo (en minutos desde la primera vela).
    xs = [(t - times[0]) / 60.0 for t in times]
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(prices) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    syy = sum((y - mean_y) ** 2 for y in prices)
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, prices))
    if sxx == 0 or syy == 0:
        return None
    slope = sxy / sxx
    r2 = (sxy * sxy) / (sxx * syy)

    peak = prices[0]
    max_dd = 0.0
    for p in prices:
        peak = max(peak, p)
        max_dd = max(max_dd, (peak - p) / peak * 100)
    day_high = max(prices)
    pullback = (day_high - last) / day_high * 100

    return {
        "desde_pre_pct": round(gain_pct, 2),
        "estabilidad_pct": round(r2 * 100, 1),
        "caida_max_pct": round(max_dd, 2),
        "velas_alza_pct": round(up_share * 100, 1),
        "retroceso_pct": round(pullback, 2),
        "velas": n,
        "primer_precio": first,
        "maximo": day_high,
        "_slope": slope,
        "_active": active_ratio,
    }


def passes(m: Dict[str, Any]) -> bool:
    gain = m["desde_pre_pct"]
    if m["_slope"] <= 0 or gain < MIN_GAIN_PCT or m["_active"] < MIN_ACTIVE_RATIO:
        return False
    if m["estabilidad_pct"] / 100 < MIN_R2:
        return False
    if m["caida_max_pct"] > MAX_DD_RATIO * gain or m["caida_max_pct"] > MAX_DD_ABS_PCT:
        return False
    if m["retroceso_pct"] > MAX_PULLBACK_RATIO * gain:
        return False
    return True


def score(m: Dict[str, Any]) -> float:
    gain = m["desde_pre_pct"]
    dd_ratio = min(1.0, m["caida_max_pct"] / gain) if gain > 0 else 1.0
    return round((m["estabilidad_pct"] / 100) * math.log(1 + gain) * (1 - dd_ratio), 4)


def rank(candidates: List[Dict[str, Any]], series_by_symbol: Dict[str, Series],
         top_n: int = TOP_N) -> Tuple[List[Dict[str, Any]], int]:
    """`candidates`: filas de Mercado (dicts con symbol/name/price/...). Devuelve
    (hasta `top_n` filas con sus métricas, cuántas cumplieron el filtro)."""
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for row in candidates:
        series = series_by_symbol.get(row["symbol"])
        if not series:
            continue
        m = analyze(series)
        if m is None or not passes(m):
            continue
        out = dict(row)
        out.update({k: v for k, v in m.items() if not k.startswith("_")})
        out["puntaje"] = score(m)
        scored.append((out["puntaje"], out))
    scored.sort(key=lambda x: -x[0])
    rows = [r for _, r in scored[:top_n]]
    for i, r in enumerate(rows, start=1):
        r["rank"] = i
    return rows, len(scored)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
