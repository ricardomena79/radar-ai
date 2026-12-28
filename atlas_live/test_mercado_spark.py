"""Gráfico del día de Mercado (`_fetch_spark` / `_attach_spark`). Sin red."""

import pytest

import atlas_live.market_view as mv
import yfinance.data as yfd


@pytest.fixture(autouse=True)
def _limpio():
    mv._spark_cache.clear()
    mv._live_ticks.clear()
    mv._reset_yahoo_shared_state()
    yield
    mv._spark_cache.clear()
    mv._live_ticks.clear()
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


def test_sin_intradia_ni_puntos_en_vivo_conserva_el_grafico(monkeypatch):
    monkeypatch.setattr(mv, "_fetch_spark", lambda syms: {})
    rows = [{"symbol": "AAA", "price": 5.0, "data_status": "STALE", "sparkline": [4.0, 5.0]}]
    mv._attach_spark(rows)
    assert rows[0]["sparkline"] == [4.0, 5.0]


def test_cada_cambio_de_precio_agrega_un_punto_y_repetidos_no(monkeypatch):
    monkeypatch.setattr(mv, "_fetch_spark", lambda syms: {"AAA": [9.0, 9.5]})
    for precio in (10.0, 10.0, 10.2, 10.1):
        rows = [_row("AAA", precio)]
        mv._attach_spark(rows)
    assert rows[0]["sparkline"] == [9.0, 9.5, 10.0, 10.2, 10.1]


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


# --- carril rapido ---------------------------------------------------------

class _Q:
    def __init__(self, symbol, price, pct, age_s=2):
        from datetime import datetime, timedelta, timezone
        self.symbol, self.last_price, self.change_percent = symbol, price, pct
        self.timestamp = datetime.now(timezone.utc) - timedelta(seconds=age_s)


def _snapshot_con(rows, mercado2=None):
    with mv._state_lock:
        mv._snapshot["rows"] = rows
        mv._snapshot["rows_mercado2"] = mercado2 or []
        mv._snapshot["rows_micro"] = []


def test_carril_rapido_actualiza_precio_cambio_y_grafico(monkeypatch):
    calls = []

    class _P:
        def get_quotes_batch(self, syms, overnight=False):
            calls.append(list(syms))
            return [_Q("AAA", 11.0, 10.0), _Q("BBB", 5.0, -2.0, age_s=999)]

    monkeypatch.setattr(mv, "YahooFinanceLiveProvider", _P)
    mv._spark_cache["AAA"] = (__import__("time").monotonic(), [9.0, 9.8])
    _snapshot_con([
        {"symbol": "AAA", "price": 10.0, "change_pct": 0.0, "change_abs": 0.0, "data_status": "STALE", "sparkline": []},
        {"symbol": "BBB", "price": 5.1, "change_pct": 1.0, "change_abs": 0.05, "data_status": "STALE", "sparkline": []},
        {"symbol": "CCC", "price": None, "change_pct": None, "data_status": "SIN_DATO", "sparkline": []},
    ])
    assert mv._fast_refresh_once() == 1
    assert calls == [["AAA", "BBB"]]            # una sola consulta, sin las filas sin precio
    a, b = mv._snapshot["rows"][0], mv._snapshot["rows"][1]
    assert (a["price"], a["change_pct"], a["data_status"]) == (11.0, 10.0, "FRESCO")
    assert a["change_abs"] == 1.0
    assert a["sparkline"] == [9.0, 9.8, 11.0]
    assert (b["price"], b["data_status"]) == (5.1, "STALE")   # dato viejo de Yahoo: no se toca
    assert "AAA" in mv._yahoo_quote_cache                       # el ciclo completo reutiliza este precio


def test_carril_rapido_no_inventa_cambio_si_el_cierre_anterior_no_es_confiable(monkeypatch):
    class _P:
        def get_quotes_batch(self, syms, overnight=False):
            return [_Q("AAA", 11.0, 50.0)]

    monkeypatch.setattr(mv, "YahooFinanceLiveProvider", _P)
    _snapshot_con([{"symbol": "AAA", "price": 10.0, "change_pct": None, "change_abs": None, "data_status": "FRESCO", "sparkline": []}])
    mv._fast_refresh_once()
    r = mv._snapshot["rows"][0]
    assert r["price"] == 11.0 and r["change_pct"] is None


def test_carril_rapido_respeta_la_pausa_y_activa_la_pausa_si_hay_rate_limit(monkeypatch):
    from atlas.data.providers.base import RateLimitError
    calls = []

    class _P:
        def get_quotes_batch(self, syms, overnight=False):
            calls.append(syms)
            raise RateLimitError("429")

    monkeypatch.setattr(mv, "YahooFinanceLiveProvider", _P)
    _snapshot_con([{"symbol": "AAA", "price": 10.0, "change_pct": 1.0, "data_status": "FRESCO", "sparkline": []}])
    assert mv._fast_refresh_once() == 0 and mv._yahoo_blocked()
    assert mv._fast_refresh_once() == 0
    assert len(calls) == 1                                       # en pausa no vuelve a consultar


def test_carril_rapido_tambien_actualiza_mercado2(monkeypatch):
    class _P:
        def get_quotes_batch(self, syms, overnight=False):
            return [_Q("AAA", 11.0, 10.0), _Q("ZZZ", 2.0, 2300.0)]

    monkeypatch.setattr(mv, "YahooFinanceLiveProvider", _P)
    _snapshot_con(
        [{"symbol": "AAA", "price": 10.0, "change_pct": 0.0, "data_status": "STALE", "sparkline": []}],
        [{"symbol": "ZZZ", "price": 1.9, "change_pct": 2200.0, "data_status": "STALE", "sparkline": []}],
    )
    assert mv._fast_refresh_once() == 2
    assert mv._snapshot["rows_mercado2"][0]["price"] == 2.0
