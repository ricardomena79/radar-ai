"""Pruebas del Radar de ascenso (sin red, con reloj simulado)."""

import pytest

from atlas_live import market_view as mv
from atlas_live import rank_radar as rr


@pytest.fixture(autouse=True)
def _limpio():
    rr.reset()
    yield
    rr.reset()


def _pool(n=30):
    """S1 la primera (+300%), S2 (+290%)... precio 1.0 todas."""
    rr.set_pool([{"symbol": f"S{i}", "name": f"S{i}", "price": 1.0, "change_pct": 310.0 - 10 * i} for i in range(1, n + 1)])


def _correr(pasos, cambios=None, desde=0, session="regular"):
    """Una medición cada 5 s; `cambios(t)` -> {símbolo: (precio, %)}."""
    for i in range(pasos):
        t = 1000.0 + desde + i * 5
        rr.tick(session, True, lambda syms: {"S1": (1.0, 300.0), **(cambios(t - 1000) if cambios else {})}, now=t)


def _fila(sym):
    return next(r for r in rr.get_snapshot()["rows"] if r["symbol"] == sym)


def test_sin_historial_el_movimiento_es_none_y_no_cero():
    _pool()
    _correr(3)
    r = _fila("S15")
    assert (r["mov_30s"], r["mov_60s"], r["mov_10m"], r["acelera"], r["ritmo"]) == (None, None, None, None, None)
    _correr(13, desde=15)
    r = _fila("S15")
    assert (r["mov_30s"], r["mov_60s"], r["mov_10m"], r["ritmo"]) == (0, 0, None, "estable")


def test_del_puesto_15_al_7_muestra_8_y_marca_fuerte():
    _pool()
    _correr(14)
    _correr(2, lambda t: {"S15": (1.4, 245.0)}, desde=70)
    r = _fila("S15")
    assert (r["rank"], r["mov_30s"], r["mov_60s"]) == (7, 8, 8)
    assert r["precio_60s_pct"] == 40.0
    assert r["ritmo"] == "fuerte" and r["acelera"] is True and r["sube_rapido"]
    assert not r["early"]                       # ya está entre las 10 primeras
    assert _fila("S7")["mov_60s"] == -1 and _fila("S7")["ritmo"] == "bajando"


def test_early_momentum_detecta_a_la_que_avanza_fuera_del_top():
    _pool()
    _correr(14)
    _correr(2, lambda t: {"S25": (1.3, 145.0)}, desde=70)
    r = _fila("S25")
    assert r["rank"] == 17 and r["mov_60s"] == 8 and r["early"]


def test_ganar_puestos_sin_que_suba_el_precio_no_es_senal():
    _pool()
    _correr(14)
    _correr(2, lambda t: {f"S{i}": (0.5, 1.0) for i in range(5, 15)}, desde=70)  # caen 10; S20 no hizo nada
    r = _fila("S20")
    assert r["mov_60s"] == 10
    assert r["ritmo"] == "subiendo" and not r["early"] and not r["sube_rapido"]


def test_subida_lenta_no_es_aceleracion():
    _pool()
    _correr(1)
    _correr(120, lambda t: {"S15": (1.4, 245.0)}, desde=5)  # subió hace 10 min y ahí quedó
    r = _fila("S15")
    assert (r["mov_30s"], r["mov_60s"], r["mov_10m"], r["ritmo"]) == (0, 0, 8, "lento")


def test_si_frena_ya_no_acelera():
    _pool()
    _correr(8)
    _correr(6, lambda t: {"S15": (1.4, 245.0)}, desde=40)
    _correr(3, lambda t: {"S15": (1.4, 245.0)}, desde=70)
    r = _fila("S15")
    assert r["mov_60s"] == 8 and r["mov_30s"] == 0 and r["acelera"] is False


def test_consulta_fallida_no_guarda_foto():
    _pool()
    assert rr.tick("regular", True, lambda s: {"S1": (1.0, 300.0)}, now=1000.0)
    assert not rr.tick("regular", True, lambda s: None, now=1005.0)
    assert not rr.tick("regular", True, lambda s: {}, now=1010.0)
    assert len(rr._history) == 1


def test_hueco_en_los_datos_deja_el_movimiento_sin_calcular():
    _pool()
    _correr(3)
    _correr(1, desde=200)
    assert _fila("S15")["mov_60s"] is None


def test_cambio_de_sesion_borra_la_historia_y_cerrado_no_consulta():
    _pool()
    _correr(20, session="premarket")
    assert _fila("S15")["mov_60s"] == 0
    _correr(1, desde=100, session="regular")
    assert _fila("S15")["mov_60s"] is None
    llamadas = []
    assert not rr.tick("closed", False, lambda s: llamadas.append(s), now=2000.0)
    snap = rr.get_snapshot()
    assert not llamadas and snap["activo"] is False and snap["rows"] == []


def test_nueva_informa_un_minimo(monkeypatch):
    monkeypatch.setattr(rr, "POOL_SIZE", 30)
    _pool()
    _correr(14)
    rows = [dict(r) for r in rr._pool if r["symbol"] != "S30"]
    rr.set_pool(sorted(rows + [{"symbol": "NEW", "name": "NEW", "price": 2.0, "change_pct": 195.0}], key=lambda r: -r["change_pct"]))
    _correr(1, desde=70)
    r = _fila("NEW")
    assert r["rank"] == 12 and r["nueva_30s"] and r["mov_30s"] is None and r["mov_30s_minimo"] == 19
    assert r["ritmo"] == "nueva" and r["early"]


def test_nueva_exige_que_la_foto_anterior_estuviera_completa():
    _pool(29)   # muy por debajo de POOL_SIZE: faltar en la foto no dice nada
    _correr(14)
    rr.set_pool([{"symbol": "NEW", "price": 2.0, "change_pct": 999.0}] + [dict(r) for r in rr._pool])
    _correr(1, desde=70)
    r = _fila("NEW")
    assert not r["nueva_30s"] and r["ritmo"] is None and not r["early"]


def test_no_toca_las_filas_de_mercado():
    fila = {"symbol": "AAA", "name": "A", "price": 1.0, "change_pct": 5.0, "rank": 1}
    rr.set_pool([fila])
    rr.tick("regular", True, lambda s: {"AAA": (2.0, 100.0)}, now=1.0)
    assert fila == {"symbol": "AAA", "name": "A", "price": 1.0, "change_pct": 5.0, "rank": 1}


# --- consulta de precios (market_view._radar_fetch) --------------------------

class _Q:
    def __init__(self, symbol, price, pct, age_s=2):
        from datetime import datetime, timedelta, timezone
        self.symbol, self.last_price, self.change_percent = symbol, price, pct
        self.timestamp = datetime.now(timezone.utc) - timedelta(seconds=age_s)


@pytest.fixture
def _yahoo():
    mv._reset_yahoo_shared_state()
    yield
    mv._reset_yahoo_shared_state()


def test_fetch_reutiliza_el_carril_rapido_y_descarta_datos_viejos(monkeypatch, _yahoo):
    import time
    calls = []

    class _P:
        def get_quotes_batch(self, syms):
            calls.append(list(syms))
            return [_Q("BRK-B", 5.0, 3.0), _Q("OLD", 1.0, 1.0, age_s=9999)]

    monkeypatch.setattr(mv, "YahooFinanceLiveProvider", _P)
    monkeypatch.setattr(mv.market_hours, "get_session", lambda *a: "regular")
    mv._yahoo_quote_cache["AAA"] = (time.monotonic(), _Q("AAA", 2.0, 9.0))
    assert mv._radar_fetch(["AAA", "BRK.B", "OLD"]) == {"AAA": (2.0, 9.0), "BRK.B": (5.0, 3.0)}
    assert calls == [["BRK-B", "OLD"]]


def test_fetch_respeta_la_pausa_de_yahoo(monkeypatch, _yahoo):
    from atlas.data.providers.base import RateLimitError
    calls = []

    class _P:
        def get_quotes_batch(self, syms):
            calls.append(syms)
            raise RateLimitError("429")

    monkeypatch.setattr(mv, "YahooFinanceLiveProvider", _P)
    monkeypatch.setattr(mv, "actualizar_overnight", lambda syms: _P().get_quotes_batch(syms))
    for sesion in ("regular", "overnight"):
        mv._reset_yahoo_shared_state()
        calls.clear()
        monkeypatch.setattr(mv.market_hours, "get_session", lambda *a, s=sesion: s)
        assert mv._radar_fetch(["AAA"]) is None and mv._yahoo_blocked()
        assert mv._radar_fetch(["AAA"]) is None and len(calls) == 1


def test_de_noche_el_radar_no_toca_la_cache_normal(monkeypatch, _yahoo):
    import time
    pedidos = []
    monkeypatch.setattr(mv.market_hours, "get_session", lambda *a: "overnight")
    monkeypatch.setattr(mv, "overnight_quotes", {})

    def _act(syms):
        pedidos.append(syms)
        mv.overnight_quotes["BRK-B"] = (9.0, 3.0, time.time())
    monkeypatch.setattr(mv, "actualizar_overnight", _act)
    assert mv._radar_fetch(["BRK.B", "NADA"]) == {"BRK.B": (9.0, 3.0)}
    assert pedidos == [["BRK-B", "NADA"]] and mv._yahoo_quote_cache == {}


def test_de_noche_sigue_solo_las_que_operaron_esta_noche(monkeypatch, _yahoo):
    from datetime import datetime, timezone
    ahora = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)  # 01:00 de Nueva York
    esta, anterior = ahora.timestamp() - 60, ahora.timestamp() - 86400
    monkeypatch.setattr(mv, "overnight_quotes", {
        "AAA": (2.0, 5.0, esta), "BRK-B": (9.0, 30.0, esta), "VIEJA": (1.0, 90.0, anterior), "ROTA": (1.0, 9999.0, esta)})
    noche = mv._overnight_vigentes(["AAA", "BRK.B", "VIEJA", "NADA"], ahora)
    assert {s: q[:2] for s, q in noche.items()} == {"AAA": (2.0, 5.0), "BRK.B": (9.0, 30.0)}


def test_una_recien_llegada_deja_de_ser_nueva_a_los_30_s():
    base = {"symbol": "NEW", "price": 2.0}
    foto = {f"S{i}": (i, 1.0) for i in range(1, rr.POOL_SIZE + 1)}
    assert rr._build_row(base, 61, foto, None, None)["early"]
    r = rr._build_row(base, 61, {**foto, "NEW": (43, 2.0)}, foto, None)  # caso AMOD: ya retrocede
    assert r["ritmo"] == "bajando" and not r["early"] and not r["sube_rapido"]


def test_no_mide_con_la_lista_de_la_sesion_anterior():
    fila = {"symbol": "AAA", "name": "AAA", "price": 1.0, "change_pct": 5.0}
    rr.set_pool([fila], "afterhours")
    assert not rr.tick("overnight", True, lambda s: {"AAA": (1.0, 5.0)}, now=0.0)
    rr.set_pool([fila], "overnight")
    assert rr.tick("overnight", True, lambda s: {"AAA": (1.0, 5.0)}, now=5.0)


def test_endpoint_solo_lee_el_snapshot():
    from atlas_live import server
    _pool()
    _correr(1)
    data = server.app.test_client().get("/api/radar-ascenso").get_json()
    assert data["activo"] and len(data["rows"]) == 30 and data["rows"][0]["symbol"] == "S1"
