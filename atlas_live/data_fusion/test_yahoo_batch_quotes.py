"""Consulta por lote de Yahoo (`get_quotes_batch`): una consulta por cada 200
símbolos, mismos campos y misma lógica de sesión que `get_quotes`. Sin red."""

import pytest

import yfinance.data as yfd
from atlas.data.providers.base import ProviderError, RateLimitError
from atlas_live.data_fusion import yahoo_finance_live_provider as ylp
from yfinance.exceptions import YFRateLimitError


def _info(sym, price=10.0, prev=9.0, state="REGULAR", post=None):
    return {"symbol": sym, "marketState": state, "regularMarketPrice": price,
            "regularMarketPreviousClose": prev, "regularMarketTime": 1796418051,
            "postMarketPrice": post, "postMarketTime": 1796429712 if post else None,
            "longName": f"{sym} Inc."}


class _FakeData:
    calls = []
    behavior = "ok"

    def get_raw_json(self, url, params=None, **kw):
        syms = params["symbols"].split(",")
        _FakeData.calls.append(syms)
        if _FakeData.behavior == "rate":
            raise YFRateLimitError()
        if _FakeData.behavior == "boom":
            raise RuntimeError("red caida")
        return {"quoteResponse": {"result": [_info(s) for s in syms if s != "NODATA"]}}


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    _FakeData.calls = []
    _FakeData.behavior = "ok"
    monkeypatch.setattr(yfd, "YfData", _FakeData)


def test_una_consulta_por_cada_200_simbolos():
    syms = [f"S{i}" for i in range(450)]
    quotes = ylp.YahooFinanceLiveProvider().get_quotes_batch(syms)
    assert [len(c) for c in _FakeData.calls] == [200, 200, 50]
    assert len(quotes) == 450


def test_de_noche_pide_y_guarda_el_precio_nocturno(monkeypatch):
    pedidos = []
    info = {**_info("AAA"), "overnightMarketPrice": 3.19, "overnightMarketChangePercent": -24.8, "overnightMarketTime": 1798427953}

    def _get(self, url, params=None, **kw):
        pedidos.append(params)
        return {"quoteResponse": {"result": [info]}}

    monkeypatch.setattr(_FakeData, "get_raw_json", _get)
    monkeypatch.setattr(ylp, "overnight_quotes", {})
    p = ylp.YahooFinanceLiveProvider()
    normal = p.get_quotes_batch(["AAA"])[0]
    assert "overnightPrice" not in pedidos[0] and ylp.overnight_quotes == {}
    noche = p.get_quotes_batch(["AAA"], overnight=True)[0]
    assert pedidos[1]["overnightPrice"] == "true"
    assert ylp.overnight_quotes == {"AAA": (3.19, -24.8, 1798427953)}
    assert (noche.last_price, noche.change_percent) == (normal.last_price, normal.change_percent)  # Mercado no cambia


def test_simbolo_sin_datos_se_omite():
    quotes = ylp.YahooFinanceLiveProvider().get_quotes_batch(["AAA", "NODATA", "BBB"])
    assert [q.symbol for q in quotes] == ["AAA", "BBB"]


def test_usa_la_misma_logica_de_sesion_que_get_quotes(monkeypatch):
    p = ylp.YahooFinanceLiveProvider()
    info = _info("AAA", price=100.0, prev=90.0, state="POST", post=102.0)
    esperado = p._quote_from_info("AAA", info)
    monkeypatch.setattr(_FakeData, "get_raw_json", lambda self, url, params=None, **kw: {"quoteResponse": {"result": [info]}})
    q = p.get_quotes_batch(["AAA"])[0]
    assert (q.last_price, q.price_type, round(q.change_percent, 4)) == (102.0, "afterhours", round(esperado.change_percent, 4))
    assert q.last_price == esperado.last_price


def test_rate_limit_se_relanza_como_ratelimiterror():
    _FakeData.behavior = "rate"
    with pytest.raises(RateLimitError):
        ylp.YahooFinanceLiveProvider().get_quotes_batch(["AAA"])


def test_otro_fallo_es_providererror():
    _FakeData.behavior = "boom"
    with pytest.raises(ProviderError):
        ylp.YahooFinanceLiveProvider().get_quotes_batch(["AAA"])
