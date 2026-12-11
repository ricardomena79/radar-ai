"""Subida continua: las que suben sin parar desde que abrió el premarket."""

import atlas_live.market_view as mv
from atlas_live import stable_risers as sr
from atlas_live.test_market_view import _FakeQuote, _patch

T0 = 1_796_900_000


def _serie(precios, paso=300):
    return [(T0 + i * paso, p) for i, p in enumerate(precios)]


def _lineal(inicio, fin, n=24):
    return [inicio + (fin - inicio) * i / (n - 1) for i in range(n)]


def test_subida_pareja_pasa_y_puntua_alto():
    m = sr.analyze(_serie(_lineal(1.00, 1.20)))
    assert m["desde_pre_pct"] == 20.0
    assert m["continuidad_pct"] == 100
    assert m["ultima_hora_pct"] > 0
    assert m["caida_max_pct"] == 0
    assert sr.passes(m)
    assert sr.score(m) > 0.5


def test_subida_con_pico_y_caida_no_pasa():
    # sube fuerte, se devuelve casi todo y termina un poco arriba: no es estable
    precios = _lineal(1.0, 1.5, 12) + _lineal(1.5, 1.08, 12)
    m = sr.analyze(_serie(precios))
    assert m["desde_pre_pct"] > 3
    assert not sr.passes(m)


def test_subida_con_dientes_de_sierra_pierde_contra_la_pareja():
    pareja = sr.analyze(_serie(_lineal(1.0, 1.15)))
    precios = [1.0, 1.1, 1.02, 1.12, 1.04, 1.13, 1.05, 1.14, 1.06, 1.15, 1.07, 1.16,
               1.08, 1.15, 1.09, 1.16, 1.1, 1.17, 1.11, 1.16, 1.12, 1.17, 1.13, 1.15]
    sierra = sr.analyze(_serie(precios))
    assert sr.score(pareja) > (sr.score(sierra) if sr.passes(sierra) else 0)


def test_baja_y_microsubida_y_pocos_datos_no_pasan():
    assert not sr.passes(sr.analyze(_serie(_lineal(1.2, 1.0))))      # baja
    assert not sr.passes(sr.analyze(_serie(_lineal(1.00, 1.01))))    # +1%: no es "buena ganancia"
    assert sr.analyze(_serie(_lineal(1.0, 1.2, n=5))) is None        # menos de MIN_BARS velas


def test_iliquida_con_casi_todas_las_velas_planas_no_pasa():
    precios = [1.0] * 20 + [1.2] * 4
    m = sr.analyze(_serie(precios))
    assert m is None or not sr.passes(m)


def test_rank_ordena_y_limita_a_top_n():
    candidatos = [{"symbol": f"S{i}", "name": f"S{i}", "price": 1.0, "change_pct": 5.0} for i in range(15)]
    series = {f"S{i}": _serie(_lineal(1.0, 1.0 + 0.03 * (i + 1))) for i in range(15)}
    rows, cumplen = sr.rank(candidatos, series, top_n=10)
    assert cumplen == 15 and len(rows) == 10
    assert [r["rank"] for r in rows] == list(range(1, 11))
    assert rows[0]["symbol"] == "S14"  # a igual estabilidad, mayor ganancia puntua mas
    assert all("puntaje" in r and "continuidad_pct" in r and not any(k.startswith("_") for k in r) for r in rows)


def test_ciclo_de_mercado_publica_rows_estables(monkeypatch):
    mv._last_known_by_symbol.clear()
    mv._reset_yahoo_shared_state()
    monkeypatch.setattr(mv, "_fetch_spark", lambda symbols: {})  # nunca red real en tests
    monkeypatch.setattr(mv.perdedoras, "load_list", lambda: {"fecha": None, "fuente": None, "simbolos": []})
    quotes = {
        "ESTA": _FakeQuote("ESTA", 1.20, 20.0, previous_close=1.0),
        "PICO": _FakeQuote("PICO", 1.08, 8.0, previous_close=1.0),
    }
    _patch(monkeypatch, list(quotes), quotes)
    series = {
        "ESTA": _serie(_lineal(1.0, 1.2)),
        "PICO": _serie(_lineal(1.0, 1.5, 12) + _lineal(1.5, 1.08, 12)),
    }
    monkeypatch.setattr(sr, "fetch_series", lambda syms: {s: series[s] for s in syms if s in series})
    mv.run_market_cycle_once()
    snap = mv.get_market_snapshot()
    assert [r["symbol"] for r in snap["rows_estables"]] == ["ESTA"]
    assert snap["estables_candidatas"] == 2 and snap["estables_cumplen"] == 1
    assert snap["rows_estables"][0]["desde_pre_pct"] == 20.0


def test_caida_maxima_absoluta_descarta_aunque_la_subida_sea_enorme():
    # +500% pero con una caida de ~25% a mitad de camino: no es "estable"
    precios = _lineal(1.0, 4.0, 12) + _lineal(4.0, 3.0, 4) + _lineal(3.0, 6.0, 8)
    m = sr.analyze(_serie(precios))
    assert m["desde_pre_pct"] > 400 and m["caida_max_pct"] > 15
    assert not sr.passes(m)


def test_que_ya_dejo_de_subir_en_la_ultima_hora_no_pasa():
    # sube 2 horas seguidas y la ultima hora se queda plana/baja un poco: la subida ya no es continua
    precios = _lineal(1.0, 1.3, 24) + _lineal(1.3, 1.29, 13)[1:]
    m = sr.analyze(_serie(precios))
    assert m["desde_pre_pct"] > 25 and m["ultima_hora_pct"] < 0
    assert not sr.passes(m)


def test_subida_con_muchos_bloques_a_la_baja_no_es_continua():
    # sube en total, pero la mitad de los bloques de 15 min bajan
    precios = []
    p = 1.0
    for i in range(12):
        precios += [p, p, p]
        p = p * (1.04 if i % 2 == 0 else 0.99)
    m = sr.analyze(_serie(precios + [p]))
    assert m is None or m["continuidad_pct"] < 60 or not sr.passes(m)
