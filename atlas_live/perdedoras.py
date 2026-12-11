"""Perdedoras: lista que el usuario envía cada día (Racional, "Top perdedoras").

Pedido explícito (2026-12-11): "hazme un ranking con estas. Se llaman perdedoras.
Todos los días te voy a enviar el listado y tú las cambias."

La lista vive en `atlas/data/universe/perdedoras.json` y se reemplaza a mano cada
día. Cada entrada trae el símbolo de Racional (`symbol`), el símbolo en Yahoo
(`yahoo`, distinto en warrants como DSX.WS -> DSX-WT) y el % que mostraba Racional
(`ref_pct`, solo como referencia). Los precios y cambios salen de Yahoo, igual que
el resto de Mercado; el ranking va del que más cae al que menos.
"""

import json
import os
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "atlas", "data", "universe", "perdedoras.json")


def load_list(path: str = PATH) -> Dict[str, Any]:
    """`{"fecha", "fuente", "simbolos": [...]}`; si el archivo falta o está mal,
    una lista vacía (nunca lanza)."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        items = [
            i for i in (data.get("simbolos") or [])
            if isinstance(i, dict) and i.get("symbol")
        ]
        return {"fecha": data.get("fecha"), "fuente": data.get("fuente"), "simbolos": items}
    except Exception:
        return {"fecha": None, "fuente": None, "simbolos": []}


def build_rows(items: List[Dict[str, Any]], quotes: Dict[str, Any], now_utc: datetime,
               es_fresco: Callable[[Any, datetime], bool],
               to_day_quote: Callable[[Any], Any],
               ext_pct: Callable[[Any], Optional[float]]) -> List[Dict[str, Any]]:
    """Una fila por símbolo de la lista (con o sin dato), ordenada de la mayor
    caída a la menor; sin dato al final."""
    rows: List[Dict[str, Any]] = []
    for it in items:
        ysym = it.get("yahoo") or it["symbol"].replace(".", "-")
        q = quotes.get(ysym)
        row: Dict[str, Any] = {
            "symbol": ysym,
            "display_symbol": it["symbol"],
            "name": it.get("name") or it["symbol"],
            "ref_pct": it.get("ref_pct"),
            "price": None, "change_abs": None, "change_pct": None,
            "price_is_stale": None, "data_age_seconds": None, "sparkline": [],
            "data_status": "SIN_DATO", "source": "sin_dato", "ext_change_pct": None,
        }
        if q is not None and q.last_price is not None:
            dq = to_day_quote(q)
            ts = dq.timestamp if dq.timestamp.tzinfo else dq.timestamp.replace(tzinfo=now_utc.tzinfo)
            fresco = es_fresco(dq, now_utc)
            pct = dq.change_percent
            base = dq.last_price / (1 + pct / 100) if pct is not None and pct > -100 else None
            row.update({
                "price": dq.last_price,
                "change_pct": pct,
                "change_abs": round(dq.last_price - base, 4) if base else None,
                "price_is_stale": not fresco,
                "data_age_seconds": round((now_utc - ts).total_seconds(), 1),
                "data_status": "FRESCO" if fresco else "STALE",
                "source": "yahoo",
                "ext_change_pct": ext_pct(dq),
            })
        rows.append(row)
    rows.sort(key=lambda r: (r["change_pct"] is None, r["change_pct"] if r["change_pct"] is not None else 0.0))
    for i, r in enumerate(rows, start=1):
        r["rank"] = i
    return rows
