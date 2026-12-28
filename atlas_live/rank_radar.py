"""Radar de ascenso: qué acciones están ganando o perdiendo posiciones AHORA.

Pedido explícito (2026-12-27): "que Atlas no solamente te muestre quién está
subiendo, sino quién está ganando posiciones dentro del ranking en tiempo real".

Es una capa de seguimiento: NO cambia el ranking de Mercado ni participa en
ninguna decisión de Atlas. Usa el mismo criterio (cambio % del día, de mayor a
menor) sobre las primeras `POOL_SIZE` del último ciclo de Mercado, refresca sus
precios cada `SAMPLE_SECONDS` y guarda una foto de las posiciones para
compararla con la de hace 30 s, 60 s y 10 min.

Reglas de honestidad:
  - Sin una foto cercana al instante buscado, el movimiento es `None` ("sin
    historial todavía"), nunca 0.
  - Si Yahoo falla o está en pausa no se guarda foto: repetir la anterior haría
    pasar por "estable" algo que no se midió.
  - Una acción que no estaba entre las `POOL_SIZE` se marca `nueva_60s`; lo que
    subió es un MÍNIMO (`mov_60s_minimo`), porque su posición exacta no se conoce.
  - Al cambiar de sesión la historia se borra: cambia el cierre de referencia y
    las posiciones de antes y después no son comparables. Tampoco se mide con la
    lista de la sesión anterior: se espera la primera de la nueva.
  - De noche la lista es la de las que más se mueven en la sesión nocturna
    (contra el último cierre regular), no la de Mercado, que a esa hora sigue
    mostrando el cambio del día ya cerrado.

Ganar puestos no basta: abajo del ranking las acciones están muy juntas y una
variación mínima mueve muchos puestos. Por eso las señales exigen además que el
PRECIO haya subido. Los umbrales son un punto de partida razonado, sin calibrar
todavía con sesiones reales. Es una herramienta de seguimiento, no una
recomendación de compra.
"""

import math
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


ENABLED = os.environ.get("ATLAS_RADAR_ASCENSO_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on", "si", "sí")
SAMPLE_SECONDS = _env_float("ATLAS_RADAR_ASCENSO_SAMPLE_SECONDS", 5.0)
POOL_SIZE = int(_env_float("ATLAS_RADAR_ASCENSO_POOL", 200))
FUERTE_POS_30S = int(_env_float("ATLAS_RADAR_ASCENSO_FUERTE_POS", 5))      # "5 posiciones en 30 segundos"
MIN_PRECIO_60S_PCT = _env_float("ATLAS_RADAR_ASCENSO_MIN_PRECIO_PCT", 0.5)
EARLY_FUERA_DEL_TOP = int(_env_float("ATLAS_RADAR_ASCENSO_EARLY_TOP", 10))  # "todavía no está arriba"
EARLY_POS_60S = int(_env_float("ATLAS_RADAR_ASCENSO_EARLY_POS", 5))
EARLY_PRECIO_60S_PCT = _env_float("ATLAS_RADAR_ASCENSO_EARLY_PRECIO_PCT", 1.0)
LARGO_SECONDS = 600.0

Sample = Tuple[float, Dict[str, Tuple[int, float]]]  # (reloj monotónico, símbolo -> (posición, precio))

_lock = threading.Lock()
_pool: List[Dict[str, Any]] = []
_history: Deque[Sample] = deque()
_session: Optional[str] = None
_pool_session: Optional[str] = None  # sesión de la lista; `None` = no declarada
_snapshot: Dict[str, Any] = {}


def _empty_snapshot() -> Dict[str, Any]:
    return {
        "activo": False, "session": None, "generated_at": None, "historial_s": 0,
        "sample_seconds": SAMPLE_SECONDS, "pool_size": POOL_SIZE, "fuera_del_top": EARLY_FUERA_DEL_TOP, "rows": [],
    }


def reset() -> None:
    global _session, _pool_session
    with _lock:
        _pool_session = None
        _pool.clear()
        _history.clear()
        _session = None
        _snapshot.clear()
        _snapshot.update(_empty_snapshot())


reset()


def set_pool(rows: List[Dict[str, Any]], session: Optional[str] = None) -> None:
    """Las primeras del último ciclo de Mercado, ya ordenadas. Copia lo justo:
    nunca toca las filas de Mercado."""
    nuevo = [
        {"symbol": r["symbol"], "name": r.get("name") or r["symbol"], "price": r["price"], "change_pct": r["change_pct"]}
        for r in rows if r.get("price") and r.get("change_pct") is not None
    ][:POOL_SIZE]
    global _pool_session
    with _lock:
        _pool[:] = nuevo
        _pool_session = session


def pool_symbols() -> List[str]:
    with _lock:
        return [r["symbol"] for r in _pool]


def _sample_at(history: List[Sample], now: float, seconds: float) -> Optional[Dict[str, Tuple[int, float]]]:
    """La foto más cercana a hace `seconds`; `None` si ninguna cae cerca."""
    tolerancia = max(1.5 * SAMPLE_SECONDS, seconds * 0.05)
    best = min(history, key=lambda s: abs(now - s[0] - seconds), default=None)
    if best is None or abs(now - best[0] - seconds) > tolerancia:
        return None
    return best[1]


def _build_row(base: Dict[str, Any], rank: int, ref30, ref60, ref600) -> Dict[str, Any]:
    sym, price = base["symbol"], base["price"]

    def mov(ref) -> Optional[int]:
        return ref[sym][0] - rank if ref is not None and sym in ref else None

    def precio(ref) -> Optional[float]:
        return round((price / ref[sym][1] - 1) * 100, 2) if ref is not None and sym in ref and ref[sym][1] else None

    m30, m60, m600 = mov(ref30), mov(ref60), mov(ref600)
    p30, p60 = precio(ref30), precio(ref60)
    # Solo es "nueva" si la foto de hace 60 s estaba completa: con menos de
    # POOL_SIZE acciones, faltar en ella no dice en qué puesto estaba.
    nueva = ref60 is not None and sym not in ref60 and len(ref60) >= POOL_SIZE
    minimo = max(0, POOL_SIZE + 1 - rank) if nueva else None

    acelera = None if m30 is None or m60 is None else m30 > 0 and m30 > m60 - m30
    fuerte = bool(m30 is not None and m30 >= FUERTE_POS_30S and (p30 or 0) > 0
                  and (p60 is None or p60 >= MIN_PRECIO_60S_PCT))
    if fuerte:
        ritmo = "fuerte"
    elif m60 is None:
        ritmo = "nueva" if nueva else None
    elif m60 > 0:
        ritmo = "subiendo"
    elif m60 < 0:
        ritmo = "bajando"
    else:
        ritmo = "lento" if (m600 or 0) >= FUERTE_POS_30S else "estable"

    early = rank > EARLY_FUERA_DEL_TOP and (
        (m60 is not None and m60 >= EARLY_POS_60S and (m30 or 0) > 0 and (p60 or 0) >= EARLY_PRECIO_60S_PCT)
        or (nueva and minimo >= POOL_SIZE // 4)
    )
    # Fracción del camino hacia el puesto 1: pasar del 15 al 7 pesa más que del
    # 200 al 180, donde los puestos están pegados.
    antes = ref60[sym][0] if m60 is not None else (POOL_SIZE + 1 if nueva else None)
    impulso = round(math.log(antes / rank), 4) if antes else None
    return {
        **base, "rank": rank,
        "mov_30s": m30, "mov_60s": m60, "mov_10m": m600,
        "precio_30s_pct": p30, "precio_60s_pct": p60,
        "nueva_60s": nueva, "mov_60s_minimo": minimo,
        "acelera": acelera, "ritmo": ritmo, "early": bool(early), "impulso": impulso,
        "sube_rapido": bool((m60 or 0) > 0 and (p60 or 0) >= MIN_PRECIO_60S_PCT) or nueva,
    }


def tick(session: Optional[str], active: bool, fetch: Callable[[List[str]], Optional[Dict[str, Tuple[float, float]]]],
         now: Optional[float] = None) -> bool:
    """Una medición. `fetch(símbolos)` devuelve `{símbolo: (precio, cambio %)}`
    solo con datos frescos, o `None` si la consulta falló. Devuelve si guardó
    una foto."""
    global _session
    with _lock:
        if session != _session:
            _history.clear()
            _session = session
            _snapshot.update(session=session, rows=[], historial_s=0, generated_at=None)
        _snapshot["activo"] = bool(active)
        symbols = [r["symbol"] for r in _pool] if _pool_session in (None, session) else []
    if not active or not symbols:
        return False
    quotes = fetch(symbols)
    if not quotes:
        return False
    now = time.monotonic() if now is None else now
    with _lock:
        for r in _pool:
            q = quotes.get(r["symbol"])
            if q:
                r["price"], r["change_pct"] = q
        ordered = sorted((dict(r) for r in _pool), key=lambda r: -r["change_pct"])
        while _history and now - _history[0][0] > LARGO_SECONDS * 1.1:
            _history.popleft()
        history = list(_history)
        ref30, ref60, ref600 = (_sample_at(history, now, s) for s in (30.0, 60.0, LARGO_SECONDS))
        rows = [_build_row(r, i, ref30, ref60, ref600) for i, r in enumerate(ordered, start=1)]
        _history.append((now, {r["symbol"]: (r["rank"], r["price"]) for r in rows}))
        _snapshot.update(rows=rows, generated_at=datetime.now(timezone.utc).isoformat(),
                         historial_s=round(now - _history[0][0]))
    return True


def get_snapshot() -> Dict[str, Any]:
    with _lock:
        return dict(_snapshot)
