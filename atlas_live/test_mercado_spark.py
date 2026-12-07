"""Gráfico del día de Mercado (`_fetch_spark` / `_attach_spark`). Sin red."""

import pytest

import atlas_live.market_view as mv
import yfinance.data as yfd


@pytest.fixture(autouse=True)
def _limpio():
    mv._spark_cache.clear()
    mv._reset_yahoo_shared_state()
    yield
    mv._spark_cache.clear()
    mv._reset_yahoo_shared_state()


def _row(sym, price=10.0, status="FRESCO"):
    return {"symbol": sym, "price": price, "data_status": status, "sparkline": []}


def test_downsample_mantiene_extremos_y_largo():
    vals = list(range(190))
    out = mv._downsample(vals, 40)
    assert len(out) == 40 and out[0] == 0 and out[-1] == 189
    assert mv._downsample([1, 2, 3], 40) == [1, 2, 3]


def test_attach_pone_grafico_y_termina_en_el_precio_actual(monkeypatch):
    monkeypatch.setattr(mv, "_fetch_spark", lambda syms: {"AAA": [9.0, 9.5, 9.8]})
    rows = [_row("AAA", 10.0)]
    mv._attach_spark(rows)
    assert rows[0]["sparkline"] == [9.0, 9.5, 9.8, 10.0]


def test_dato_viejo_no_agrega_el_precio_al_final(monkeypatch):
    monkeypatch.setattr(mv, "_fetch_spark", lambda syms: {"AAA": [9.0, 9.5]})
    rows = [_row("AAA", 10.0, status="STALE")]
    mv._attach_spark(rows)
    assert rows[0]["sparkline"] == [9.0, 9.5]


def test_cache_evita_volver_a_pedir_dentro_del_ttl(monkeypatch):
    llamadas = []
    monkeypatch.setattr(mv, "_fetch_spark", lambda syms: llamadas.append(list(syms)) or {s: [1.0, 2.0] for s in syms})
    mv._attach_spark([_row("AAA"), _row("BBB")])
    mv._attach_spark([_row("AAA"), _row("BBB"), _row("CCC")])
    assert llamadas == [["AAA", "BBB"], ["CCC"]]


def test_sin_intradia_conserva_el_grafico_en_vivo(monkeypatch):
    monkeypatch.setattr(mv, "_fetch_spark", lambda syms: {})
    rows = [{"symbol": "AAA", "price": 5.0, "data_status": "FRESCO", "sparkline": [4.0, 5.0]}]
    mv._attach_spark(rows)
    assert rows[0]["sparkline"] == [4.0, 5.0]


def test_fetch_spark_parsea_lotes_de_20_y_mapea_puntos(monkeypatch):
    llamadas = []

    class _Data:
        def get_raw_json(self, url, params=None, **kw):
            syms = params["symbols"].split(",")
            llamadas.append(syms)
            return {"spark": {"result": [
                {"symbol": s, "response": [{"indicators": {"quote": [{"close": [1.0, None, 2.0, 3.0]}]}}]}
                for s in syms
            ]}}

    monkeypatch.setattr(yfd, "YfData", _Data)
    syms = [f"S{i}" for i in range(25)] + ["BRK.B"]
    out = mv._fetch_spark(syms)
    assert [len(c) for c in llamadas] == [20, 6]
    assert "BRK-B" in llamadas[1]          # Yahoo usa guion para la clase
    assert out["BRK.B"] == [1.0, 2.0, 3.0]  # se devuelve con el símbolo original, sin nulos


def test_rate_limit_activa_la_pausa_compartida(monkeypatch):
    class _Data:
        def get_raw_json(self, url, params=None, **kw):
            raise RuntimeError("Too Many Requests. Rate limited.")

    monkeypatch.setattr(yfd, "YfData", _Data)
    assert mv._fetch_spark(["AAA"]) == {}
    assert mv._yahoo_blocked()
    assert mv._fetch_spark(["AAA"]) == {}  # en pausa no sale a la red
