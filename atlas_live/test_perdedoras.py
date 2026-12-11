"""Perdedoras: lista diaria de Racional con datos de Atlas en vivo. Sin red."""

import json
from datetime import datetime, timezone

import atlas_live.market_view as mv
from atlas_live import perdedoras
from atlas_live.test_market_view import _FakeQuote, _patch

ITEMS = [
    {"symbol": "AAA", "yahoo": "AAA", "name": "Alfa", "ref_pct": -50.0},
    {"symbol": "BBB.WS", "yahoo": "BBB-WT", "name": "Beta (warrant)", "ref_pct": -70.0},
    {"symbol": "CCC", "yahoo": "CCC", "name": "Gama", "ref_pct": -60.0},
]


def test_lista_real_del_repo_es_valida_y_trae_los_simbolos_de_racional():
    lista = perdedoras.load_list()
    simbolos = [i["symbol"] for i in lista["simbolos"]]
    assert lista["fecha"] and simbolos[:2] == ["FAMI", "DSX.WS"]
    assert all(i.get("yahoo") and i.get("name") for i in lista["simbolos"])
    assert {i["symbol"]: i["yahoo"] for i in lista["simbolos"]}["DSX.WS"] == "DSX-WT"


def test_archivo_faltante_o_roto_da_lista_vacia(tmp_path):
    assert perdedoras.load_list(str(tmp_path / "no_existe.json"))["simbolos"] == []
    malo = tmp_path / "malo.json"
    malo.write_text("{no es json", encoding="utf-8")
    assert perdedoras.load_list(str(malo))["simbolos"] == []
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"fecha": "2026-12-10", "simbolos": [{"symbol": "X"}, {"nada": 1}]}), encoding="utf-8")
    assert [i["symbol"] for i in perdedoras.load_list(str(ok))["simbolos"]] == ["X"]


def _q(sym, price, pct):
    q = _FakeQuote(sym, price, pct, previous_close=price / (1 + pct / 100))
    q.timestamp = datetime.now(timezone.utc)
    return q


def test_build_rows_ordena_de_la_mayor_caida_a_la_menor_y_deja_sin_dato_al_final():
    ahora = datetime.now(timezone.utc)
    quotes = {"AAA": _q("AAA", 1.0, -10.0), "BBB-WT": _q("BBB-WT", 0.05, -74.0)}  # CCC sin dato
    rows = perdedoras.build_rows(ITEMS, quotes, ahora, lambda q, n: True, lambda q: q, lambda q: None)
    assert [r["display_symbol"] for r in rows] == ["BBB.WS", "AAA", "CCC"]
    assert [r["rank"] for r in rows] == [1, 2, 3]
    assert rows[0]["symbol"] == "BBB-WT" and rows[0]["ref_pct"] == -70.0
    assert rows[2]["data_status"] == "SIN_DATO" and rows[2]["price"] is None


def test_ciclo_de_mercado_publica_rows_perdedoras(monkeypatch):
    mv._last_known_by_symbol.clear()
    mv._reset_yahoo_shared_state()
    monkeypatch.setattr(mv, "_fetch_spark", lambda symbols: {})
    monkeypatch.setattr(mv.stable_risers, "fetch_series", lambda symbols: {})
    monkeypatch.setattr(mv.perdedoras, "load_list", lambda: {"fecha": "2026-12-10", "fuente": "t", "simbolos": ITEMS})
    quotes = {"AAA": _q("AAA", 1.0, -10.0), "BBB-WT": _q("BBB-WT", 0.05, -74.0), "CCC": _q("CCC", 2.0, -20.0)}
    monkeypatch.setattr(mv, "_fetch_yahoo_chunk", lambda syms: {s: quotes[s] for s in syms if s in quotes})
    _patch(monkeypatch, ["ZZZ"], {})
    mv.run_market_cycle_once()
    snap = mv.get_market_snapshot()
    assert [r["display_symbol"] for r in snap["rows_perdedoras"]] == ["BBB.WS", "CCC", "AAA"]
    assert snap["perdedoras_fecha"] == "2026-12-10"
    assert snap["rows_perdedoras"][0]["change_pct"] == -74.0
