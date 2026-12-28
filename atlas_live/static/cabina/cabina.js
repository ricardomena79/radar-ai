/* Cabina 2.0 (2026-09-05, rediseño autorizado explícitamente).
 *
 * Reemplaza la interfaz/navegación anterior (18 vistas) por una sola
 * pantalla: Oportunidades como bloque protagonista (con Aprendizaje/
 * Aciertos en su encabezado) + 2 paneles secundarios (Universo, Mercado).
 * Ningún endpoint backend cambió -- esta reescritura es puramente de
 * presentación. El ranking/scoring de Oportunidades NO se modificó: se
 * reutiliza exactamente el mismo criterio de agrupación que ya usaba la
 * interfaz anterior (bucket por `estado_final`, luego detección más
 * reciente primero) -- ver `FINAL_STATE_ORDER`. La lógica de Mercado
 * (fetch/render/sparkline) es una copia literal de la versión anterior,
 * sin cambios de datos ni de cálculo -- solo se acortó el intervalo de
 * polling (ver `MERCADO_POLL_MS`).
 */

/* ---------------- helpers de formato (mínimos, sin dependencias) ---------------- */

function fmtNum(v, decimals = 1) {
  if (v == null || Number.isNaN(v)) return "--";
  return Number(v).toFixed(decimals);
}

function fmtPct(v, decimals = 1) {
  if (v == null || Number.isNaN(v)) return "--";
  const sign = v > 0 ? "+" : "";
  return `${sign}${Number(v).toFixed(decimals)}%`;
}

function fmtAge(seconds) {
  if (seconds == null) return "--";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.round(minutes / 60)} h`;
}

/* "Estado general" de Inicio (2026-09-07) -- tarjetas chicas alimentadas
 * por los mismos fetch ya existentes (Universo/Mercado/Oportunidades),
 * nunca una consulta nueva: cada render ya-existente llama a esta función
 * con su propio dato apenas lo recibe. */
let _inicioEstado = {};
function _actualizarEstadoGeneralInicio(partial) {
  Object.assign(_inicioEstado, partial);
  const el = document.getElementById("inicio-estado-general");
  if (!el) return;
  const e = _inicioEstado;
  el.innerHTML = `
    <div class="stat-card"><div class="sc-icon">🌎</div><div class="sc-label">Universo Atlas</div><div class="sc-value">${e.universoAtlas ?? "--"}</div><div class="sc-sub">operativo</div></div>
    <div class="stat-card"><div class="sc-icon">🤝</div><div class="sc-label">Racional conocido</div><div class="sc-value">${e.racionalConocido ?? "--"}</div><div class="sc-sub">catálogo parcial</div></div>
    <div class="stat-card"><div class="sc-icon">📈</div><div class="sc-label">Mercado</div><div class="sc-value">${e.mercadoEstado ?? "--"}</div><div class="sc-sub">${e.mercadoSub ?? ""}</div></div>
    <div class="stat-card"><div class="sc-icon">🎯</div><div class="sc-label">Oportunidades</div><div class="sc-value">${e.oportunidadesCount ?? "--"}</div><div class="sc-sub">accionables ahora</div></div>`;
}

/* ============================================================
 * OPORTUNIDADES -- bloque principal
 * Fuente: GET /api/radar-oportunidades (sin cambios de backend).
 * ============================================================ */

// Mismo orden ya usado por la interfaz anterior
// (atlas_live/radar/priority_classifier.py) -- no es un ranking nuevo,
// solo se reutiliza para decidir qué mostrar primero dentro de las 4-6
// tarjetas visibles.
const FINAL_STATE_ORDER = ["OPORTUNIDAD_PRIORITARIA", "VIGILAR", "PREPARACION", "NO_TOCAR"];
const MAX_OPORTUNIDADES_VISIBLES = 6;

/* Vigencia de la señal (2026-09-08, autorizado explícitamente) -- capa
 * PURAMENTE de presentación, calculada en el navegador sobre campos que
 * el backend YA envía (`stage_observed_at`/`detected_at`). NUNCA toca
 * `estado_final`/`priority_classifier.py` -- una oportunidad "antigua"
 * sigue siendo exactamente la misma candidata, con el mismo bucket, solo
 * se le agrega una etiqueta y se reordena DENTRO de su propio bucket.
 * 90 min = umbral inicial, declarado explícitamente como calibrable con
 * datos reales (mismo criterio que el resto de los umbrales del
 * proyecto), no una constante definitiva. */
const VIGENCIA_UMBRAL_MINUTOS = 90;

// Minutos desde la última RECONFIRMACIÓN de la señal -- `stage_observed_at`
// (se reescribe solo cuando la etapa cambió, ver alert_stage_log) si
// existe; si la candidata nunca cambió de etapa desde que se detectó,
// cae a `detected_at`. Nunca se persiste, se recalcula en cada render.
function _minutosSinConfirmar(o) {
  const ts = o.stage_observed_at || o.detected_at;
  if (!ts) return null;
  const then = new Date(ts).getTime();
  if (Number.isNaN(then)) return null;
  return (Date.now() - then) / 60000;
}

function _esAntigua(o) {
  const m = _minutosSinConfirmar(o);
  return m != null && m > VIGENCIA_UMBRAL_MINUTOS;
}

// Motivos por los que el volumen premarket (NUNCA "RVOL" -- no usa
// average_volume, ver candidate_gates.py::PM_VALIDATION_STATES) puede no
// tener un percentil válido todavía -- se muestra el motivo real, nunca
// se inventa un número.
const PM_STATE_LABELS = {
  NOT_PREMARKET: "fuera de premarket",
  INSUFFICIENT_UNIVERSE: "universo insuficiente",
  INSUFFICIENT_HISTORY: "sin historial suficiente",
  INSUFFICIENT_VOLUME: "volumen insuficiente",
  NO_DATA: "sin datos",
};

// Hito 6 (2026-09-14, PLAN Radar/Finnhub): título explícito para no
// interpretar "RVOL bajo" como "sin interés" cuando el volumen premarket
// (comparado contra el UNIVERSO de hoy, no contra el promedio histórico
// del símbolo) muestra actividad real -- caso real SOXS/SKDD.
const PM_VOLUMEN_TITLE =
  "Vol. premarket -- percentil del dollar_volume acumulado HOY contra TODO el universo escaneado en este barrido. NO es RVOL (no usa average_volume/relative_volume) -- puede ser alto aunque RVOL esté cerca de 0 en premarket temprano.";

function _pmVolumenHtml(o) {
  const state = o.premarket_volume_percentile_state;
  if (state === "VALID" && o.premarket_volume_percentile != null) {
    return `<div class="vol-pm" title="${PM_VOLUMEN_TITLE}">Vol. premarket: percentil ${fmtNum(o.premarket_volume_percentile, 0)}</div>`;
  }
  const label = PM_STATE_LABELS[state] || (state ? state.toLowerCase() : "sin dato");
  return `<div class="vol-pm dim" title="${PM_VOLUMEN_TITLE}">Vol. premarket: ${label}</div>`;
}

let _oportunidades = [];

// Gracia de 1 ciclo (2026-09-23, autorizado explícitamente -- fix del
// "parpadeo" del panel Oportunidades, capa 3/3 -- puramente de
// PRESENTACIÓN en el frontend, complementaria a la histéresis ya agregada
// en el backend (`radar_worker.py`: merge de cotizaciones en vez de
// reemplazo total; `server.py`: histéresis de `estado_final` por datos de
// precio). Aun con esas dos capas, un ciclo de polling (`OPORTUNIDADES_POLL_MS`,
// 30s) puede no coincidir exactamente con un barrido real del radar --
// esta es la última red de seguridad, puramente visual: NUNCA inventa un
// precio ni cambia `estado_final`, solo sostiene en pantalla la ÚLTIMA
// tarjeta accionable conocida un ciclo extra antes de sacarla del DOM,
// marcada con un badge "revalidando" y atenuada (ver cabina.css,
// `.opp-revalidando`/`.badge-revalidando`).
//
// Mapa ticker -> {o: última oportunidad accionable conocida, misses:
// cuántos fetch consecutivos seguidos faltó}. Se reconstruye en cada
// llamada a `_ordenarOportunidades()` -- nunca persistido, mismo criterio
// que el resto del estado en memoria de esta pantalla.
const _oportunidadesGraciaPorTicker = new Map();

async function fetchOportunidades() {
  try {
    const res = await fetch("/api/radar-oportunidades");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    _oportunidades = data.oportunidades || [];
  } catch (err) {
    console.error("fetchOportunidades:", err);
  }
  renderOportunidades();
}

function _ordenarOportunidades(oportunidades) {
  // Bloque PRINCIPAL (2026-09-26, autorizado explícitamente tras revisión
  // con evidencia real de 3.5 semanas de producción): SOLO
  // OPORTUNIDAD_PRIORITARIA -- es la única categoría con ventaja
  // estadística real demostrada (21,1% de acierto a +10%, IC 95%
  // 17,9-24,8%, n=525, medido día por día sobre 15 sesiones reales).
  // VIGILAR medido en la MISMA revisión: 1,5% de acierto (IC 0,9-2,3%,
  // n=1.212) -- prácticamente ruido, mezclarlo acá diluía la única señal
  // real detrás de docenas de candidatas sin valor. VIGILAR se mueve a su
  // propia sección secundaria, ver `_ordenarVigilar()`/`renderOportunidades()`
  // más abajo -- nunca se descarta el dato, solo se deja de presentar
  // como si fuera equivalente a una oportunidad real.
  //
  // Corrección (2026-09-11, autorizada explícitamente tras auditoría de
  // producción con evidencia real -- caso ATEC: OPORTUNIDAD_PRIORITARIA,
  // precio fresco, +18.84%, pero `minutos_desde_deteccion=657.5` la
  // excluía del bloque principal pese a seguir siendo accionable):
  // la EXCLUSIÓN por antigüedad de `detected_at` (introducida el
  // 2026-09-09, caso GPRO) se retira -- el backend ya es la única fuente
  // de verdad de "sigue siendo accionable" (`estado_final`) y "los datos
  // actuales son válidos" (`estado_validacion!=OK` ya fuerza
  // `estado_final=NO_TOCAR` en el propio backend, ver `server.py`, así
  // que una candidata con `estado_final` accionable YA implica datos
  // frescos, sin necesidad de un chequeo de edad aparte acá). Ninguna
  // oportunidad accionable real vuelve a desaparecer solo por haber sido
  // detectada hace tiempo. `VIGENCIA_UMBRAL_MINUTOS`/`_esAntigua()` NO se
  // tocan -- siguen usándose más abajo, sin cambios, únicamente para el
  // badge/orden de presentación (nunca para excluir), basados en
  // `stage_observed_at` (reconfirmación real), no en `detected_at`.
  const accionablesFrescas = oportunidades.filter(
    (o) => o.estado_final === "OPORTUNIDAD_PRIORITARIA"
  );

  // Gracia de 1 ciclo (ver comentario de `_oportunidadesGraciaPorTicker`
  // arriba). `tickersFrescos`: lo que este fetch SÍ trae como accionable
  // ahora mismo -- esas nunca necesitan gracia, se muestran tal cual.
  const tickersFrescos = new Set(accionablesFrescas.map((o) => o.ticker));
  const accionables = [...accionablesFrescas];
  for (const [ticker, entry] of _oportunidadesGraciaPorTicker) {
    if (tickersFrescos.has(ticker)) continue;
    if (entry.misses < 1) {
      // Primera vez que falta -- se sostiene un ciclo más, marcada.
      accionables.push({ ...entry.o, _revalidando: true });
    }
    // `entry.misses >= 1` (2da vez consecutiva que falta): se deja caer,
    // no se agrega -- recién ahí desaparece de verdad.
  }

  // Mapa para el PRÓXIMO ciclo: lo fresco de HOY resetea a 0 misses (dato
  // real); lo que se sostuvo con gracia este ciclo suma 1 miss (si ya
  // tenía 1, no se vuelve a agregar -- queda fuera para siempre, hasta
  // que reaparezca fresco).
  const proximoMapa = new Map();
  for (const o of accionablesFrescas) {
    proximoMapa.set(o.ticker, { o, misses: 0 });
  }
  for (const [ticker, entry] of _oportunidadesGraciaPorTicker) {
    if (tickersFrescos.has(ticker) || entry.misses >= 1) continue;
    proximoMapa.set(ticker, { o: entry.o, misses: entry.misses + 1 });
  }
  _oportunidadesGraciaPorTicker.clear();
  for (const [ticker, entry] of proximoMapa) _oportunidadesGraciaPorTicker.set(ticker, entry);

  return [...accionables].sort((a, b) => {
    const diff = FINAL_STATE_ORDER.indexOf(a.estado_final) - FINAL_STATE_ORDER.indexOf(b.estado_final);
    if (diff !== 0) return diff;
    // Tie-break de PRESENTACIÓN (2026-09-08, autorizado explícitamente,
    // Opción B+C) -- nunca cambia el bucket (`estado_final`, arriba, sin
    // tocar) ni el ranking del backend: dentro del MISMO bucket, las
    // señales "antiguas" (sin reconfirmación de etapa hace más de
    // VIGENCIA_UMBRAL_MINUTOS) bajan al final -- las vigentes conservan
    // el orden por detección más reciente que ya existía.
    const antiguaDiff = Number(_esAntigua(a)) - Number(_esAntigua(b));
    if (antiguaDiff !== 0) return antiguaDiff;
    // Hito 7 (2026-09-14, PLAN Radar/Finnhub) -- tie-break incremental,
    // puramente de presentación: `prioridad_score` (server.py, entre
    // bucket/antigüedad y detected_at) NUNCA cambia el bucket ni excluye
    // nada, solo reordena dentro del mismo grupo -- caso de validación:
    // ACVA (ya explotado, forward return real ~0.87%) queda por debajo de
    // una candidata temprana genuina aunque ambos compartan bucket.
    const prioridadDiff = (b.prioridad_score || 0) - (a.prioridad_score || 0);
    if (prioridadDiff !== 0) return prioridadDiff;
    return (b.detected_at || "").localeCompare(a.detected_at || "");
  });
}

// Sección SECUNDARIA (2026-09-26, autorizado explícitamente) -- VIGILAR:
// medido con evidencia real, 1,5% de acierto (IC 95% 0,9-2,3%, n=1.212) --
// prácticamente sin ventaja estadística. Se sigue exponiendo (nunca se
// descarta el dato), pero SEPARADA del bloque principal y sin la gracia
// de 1 ciclo (esa protección es para no perder de vista la única señal
// con valor real -- acá no hace falta el mismo cuidado). Orden simple,
// mismo criterio de `prioridad_score`/`detected_at` que el bloque
// principal, sin mezclar antigüedad/gracia.
function _ordenarVigilar(oportunidades) {
  return oportunidades
    .filter((o) => o.estado_final === "VIGILAR")
    .sort((a, b) => {
      const prioridadDiff = (b.prioridad_score || 0) - (a.prioridad_score || 0);
      if (prioridadDiff !== 0) return prioridadDiff;
      return (b.detected_at || "").localeCompare(a.detected_at || "");
    });
}

function _probUmbralesHtml(o) {
  // Probabilidad MEDIDA (casos pasados reales de esta misma condición) de
  // llegar a cada umbral en algún momento del día -- ver
  // `threshold_probability.py`. Con muestra chica se atenúa y se avisa.
  const g = o.probabilidad_umbrales;
  if (!g || !g.umbrales) return "";
  const robusta = g.validation_state === "VALIDACION_ROBUSTA";
  const filas = Object.values(g.umbrales).map(u =>
    `<span class="prob-chip" title="${u.aciertos} de ${g.n} casos · intervalo ${fmtNum(u.ci_inferior)}%–${fmtNum(u.ci_superior)}%">
       <b>+${fmtNum(u.umbral_pct, 0)}%</b> ${fmtNum(u.pct)}%</span>`
  ).join("");
  const nota = robusta
    ? `${g.n} casos pasados de esta condición`
    : `muestra chica (${g.n} casos) -- tomar con cautela`;
  return `<div class="prob-block${robusta ? "" : " prob-chica"}">
            <div class="proj-label">Chance de llegar a</div>
            <div class="prob-chips">${filas}</div>
            <div class="proj-note">en algún momento del día · ${nota}</div>
          </div>`;
}

function _proyeccionHtml(o) {
  // Fuente ÚNICA y canónica de la proyección: la predicción CONGELADA
  // (la misma que audita Precisión de Magnitud) -- nunca se mezcla con
  // `evidencia_historica` (recalculada en vivo) en esta pantalla.
  const pred = o.prediccion_magnitud_congelada;
  if (pred && typeof pred.predicted_pct === "number") {
    // Aviso de cohorte amplia (2026-09-08, autorizado explícitamente):
    // `bucket` ya viaja en el JSON -- "poblacion_total" significa que la
    // predicción cayó al fallback más ancho (solo direction+timing, sin
    // volatilidad/rango) de historical_scoring.py, nunca una condición
    // específica de este ticker. No cambia `predicted_pct`/`muestra_n`,
    // solo aclara qué representan.
    const esAmplia = pred.bucket === "poblacion_total";
    const notaAmplia = esAmplia
      ? `<div class="proj-note proj-note-amplia">Evidencia general del mercado -- no específica de ${o.ticker}</div>`
      : "";
    return `<div class="proj-label">Proyección Atlas</div>
            <div class="proj-val">+${fmtNum(pred.predicted_pct)}%</div>
            <div class="proj-note">${pred.muestra_n ? `mediana de ${pred.muestra_n} casos similares` : "evidencia histórica"}</div>
            ${notaAmplia}
            ${_probUmbralesHtml(o)}`;
  }
  return `<div class="proj-label">Proyección Atlas</div>
          <div class="proj-val proj-sin-dato">Sin evidencia suficiente</div>
          <div class="proj-note">Atlas todavía no tiene un grupo comparable para esta condición</div>
          ${_probUmbralesHtml(o)}`;
}

function _porQueHtml(o) {
  const razones = [];
  if (o.gates_fired && o.gates_fired.length) {
    razones.push(o.gates_fired[0].reason || o.gates_fired[0].name);
  }
  if (o.dinero_entra_sector && o.sector) {
    razones.push(`sector ${o.sector} con flujo de dinero activo`);
  }
  if (!razones.length && o.motivo_estado_final) razones.push(o.motivo_estado_final);
  return razones.length ? razones.join(" · ") : "Sin detalle adicional disponible.";
}

// Badge de cabecera por estado_final -- solo los 2 estados que esta
// pantalla realmente muestra (bloque principal=OPORTUNIDAD_PRIORITARIA,
// sección secundaria=VIGILAR, ver `_ordenarOportunidades()`/`_ordenarVigilar()`),
// con PREPARACION/NO_TOCAR cubiertos por si algún caller futuro los pasa.
const ESTADO_BADGE = {
  OPORTUNIDAD_PRIORITARIA: { label: "Oportunidad prioritaria", cls: "estado-oportunidad" },
  VIGILAR: { label: "Vigilar", cls: "estado-vigilar" },
  PREPARACION: { label: "Preparación", cls: "estado-preparacion" },
  NO_TOCAR: { label: "No tocar", cls: "estado-no-tocar" },
};

// Tarjeta (2026-09-29, autorizado explícitamente -- el usuario pidió este
// formato en lugar de la fila compacta anterior): separa con claridad 2
// números que antes se mezclaban en un único "chg" -- `change_pct_at_detection`
// (CONGELADO, el % que tenía la acción en el momento exacto de la
// detección, nunca cambia después) de `change_pct_actual` (VIVO, se
// recalcula en cada fetch con el precio más reciente). Ningún dato nuevo:
// ambos campos ya viajaban en el JSON, solo no se mostraban juntos.
function _renderOportunidadesEn(el, top) {
  if (!el) return;
  if (!top.length) {
    el.innerHTML = `<div class="empty-state">Atlas no tiene oportunidades accionables en este momento.</div>`;
    return;
  }

  el.innerHTML = top.map((o, i) => {
    const chg = o.change_pct_actual;
    const chgClass = chg > 0 ? "up" : chg < 0 ? "down" : "";
    const chgDet = o.change_pct_at_detection;
    const chgDetClass = chgDet > 0 ? "up" : chgDet < 0 ? "down" : "";
    const rvol = o.relative_volume_hoy ?? o.relative_volume_at_detection;
    const rank1 = i === 0 ? " rank-1" : i === 1 ? " rank-2" : "";
    const detectadaHace = o.minutos_desde_deteccion != null ? `hace ${Math.round(o.minutos_desde_deteccion)} min` : "";
    const badge = ESTADO_BADGE[o.estado_final] || { label: o.estado_final || "--", cls: "estado-no-tocar" };

    // Vigencia (2026-09-08, autorizado explícitamente): NUNCA saca a la
    // candidata de la lista ni de su bucket -- solo agrega este badge.
    const minsSinConfirmar = _minutosSinConfirmar(o);
    const antigua = _esAntigua(o);
    const badgeAntigua = antigua
      ? `<div class="badge-antigua" title="Sin reconfirmación de etapa reciente">⏱ Sin confirmación hace ${Math.round(minsSinConfirmar)} min</div>`
      : "";

    // Gracia de 1 ciclo (2026-09-23) -- ver `_oportunidadesGraciaPorTicker`
    // en `_ordenarOportunidades()`. Puramente visual: la tarjeta es la
    // ÚLTIMA data real conocida, mostrada un ciclo extra mientras Atlas
    // revalida el dato más reciente.
    const revalidando = !!o._revalidando;
    const badgeRevalidando = revalidando
      ? `<div class="badge-revalidando" title="Atlas no confirmó esta candidata en el último barrido todavía -- se sigue mostrando con el último dato real conocido">↻ Revalidando</div>`
      : "";

    // Hito 8 (2026-09-14, PLAN Radar/Finnhub) -- preferir executable_price
    // (precio confiable/comprable) cuando existe; si es null (BID_ONLY/
    // STALE_REGULAR_CLOSE), se sigue mostrando el precio de SEÑAL
    // (price_actual, nunca oculto) con un badge explícito -- Fix 1
    // (BID_ONLY_MAX_PLAUSIBLE_CHANGE_PCT, recalibrado a 15.0 el 2026-09-26)
    // no se toca acá, sigue siendo el que decide si un bid-only llega a
    // mostrarse acá.
    const precioMostrado = o.executable_price != null ? o.executable_price : o.price_actual;
    const soloSenal = o.executable_price == null && o.price_actual != null;
    const badgeSoloSenal = soloSenal
      ? `<div class="badge-antigua" title="${o.bid_only_reason || "Precio de señal, no confirmado como ejecutable"}">Solo señal -- no ejecutable</div>`
      : "";

    return `
    <div class="opp-card${rank1}${antigua ? " opp-antigua" : ""}${revalidando ? " opp-revalidando" : ""}">
      <div class="opp-card-head">
        <div class="opp-card-head-left">
          <div class="rank-badge">${i + 1}</div>
          <div>
            <div class="ticker">${o.ticker}</div>
            <div class="meta">Precio actual: ${precioMostrado != null ? "$" + fmtNum(precioMostrado, 2) : "--"} · ${detectadaHace}${o.racional_available ? " · Racional" : ""}</div>
          </div>
        </div>
        <div class="opp-badge-estado ${badge.cls}">${badge.label}</div>
      </div>
      ${badgeAntigua || badgeRevalidando || badgeSoloSenal ? `<div class="opp-card-flags">${badgeAntigua}${badgeRevalidando}${badgeSoloSenal}</div>` : ""}

      <div class="opp-card-body">
        <div class="opp-card-section">
          <div class="opp-card-label">Cuándo la detectó</div>
          <div class="opp-card-row"><span>Hora</span><span>${fmtTimeSimple(o.detected_at)}${o.session ? " (" + o.session + ")" : ""}</span></div>
          <div class="opp-card-row"><span>Precio al detectar</span><span>${o.price_at_detection != null ? "$" + fmtNum(o.price_at_detection, 2) : "--"}</span></div>
          <div class="opp-card-row"><span>Cambio detectado</span><span class="${chgDetClass}">${fmtPct(chgDet)}</span></div>
        </div>

        <div class="opp-card-section">
          <div class="opp-card-label">Qué está pasando ahora</div>
          <div class="opp-card-row"><span>Cambio desde detección</span><span class="${chgClass}">${fmtPct(chg)}</span></div>
          <div class="opp-card-row"><span>Dirección</span><span>${o.direction || "--"}</span></div>
          <div class="opp-card-row"><span>Etapa</span><span>${o.stage || "--"}</span></div>
          <div class="opp-card-row"><span title="${PM_VOLUMEN_TITLE}">RVOL</span><span>${rvol != null ? fmtNum(rvol) + "x" : "--"}</span></div>
        </div>
      </div>

      <div class="opp-card-motivo ${chgClass === "down" ? "motivo-alerta" : ""}">${_porQueHtml(o)}</div>
      <div class="opp-card-evidencia">${_proyeccionHtml(o)}${_pmVolumenHtml(o)}</div>
    </div>`;
  }).join("");
}

const MAX_OPORTUNIDADES_INICIO = 3;

// Un solo cálculo (`_ordenarOportunidades`, sin cambios) alimenta DOS
// vistas -- Oportunidades (hasta 6) e Inicio (hasta 3, preview) -- desde
// el mismo fetch, nunca una consulta nueva por vista.
function renderOportunidades() {
  const accionables = _ordenarOportunidades(_oportunidades);
  const top = accionables.slice(0, MAX_OPORTUNIDADES_VISIBLES);
  _renderOportunidadesEn(document.getElementById("opp-list"), top);
  _renderOportunidadesEn(document.getElementById("inicio-opp-preview"), top.slice(0, MAX_OPORTUNIDADES_INICIO));
  _actualizarEstadoGeneralInicio({ oportunidadesCount: accionables.length });

  // Sección secundaria VIGILAR (2026-09-26) -- ver `_ordenarVigilar()`.
  const vigilar = _ordenarVigilar(_oportunidades);
  const vigilarSummary = document.getElementById("opp-vigilar-summary");
  if (vigilarSummary) vigilarSummary.textContent = `En observación -- sin confirmar, no operar (${vigilar.length})`;
  _renderOportunidadesEn(document.getElementById("opp-vigilar-list"), vigilar.slice(0, 20));
}

/* ============================================================
 * APRENDIZAJE -- chips dentro del encabezado de Oportunidades.
 * Fuente: GET /api/learning-maturity (sin cambios de backend),
 * campos hoy.precision / hoy.aciertos -- nunca recalculados acá.
 * ============================================================ */

async function fetchAprendizaje() {
  try {
    const res = await fetch("/api/learning-maturity");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    renderAprendizaje(data);
  } catch (err) {
    console.error("fetchAprendizaje:", err);
  }
}

function renderAprendizaje(data) {
  const hoy = (data && data.hoy) || {};
  const pctEl = document.getElementById("inicio-chip-aprendizaje");
  const pctSubEl = document.getElementById("inicio-chip-aprendizaje-sub");
  const aciertosEl = document.getElementById("inicio-chip-aciertos");
  const aciertosSubEl = document.getElementById("inicio-chip-aciertos-sub");
  if (!pctEl || !aciertosEl) return;

  pctEl.textContent = hoy.precision != null ? `${fmtNum(hoy.precision)}%` : "--";
  pctSubEl.textContent = hoy.evaluables != null ? `${hoy.evaluables} evaluados hoy` : "sin datos hoy";

  aciertosEl.textContent = hoy.aciertos != null ? hoy.aciertos : "--";
  aciertosSubEl.textContent = hoy.fallos != null ? `${hoy.fallos} fallos` : "";
}

/* ============================================================
 * UNIVERSO -- panel secundario.
 * Fuente: GET /api/universo-resumen (nuevo, aditivo, solo lectura --
 * ver atlas_live/server.py::api_universo_resumen()).
 * ============================================================ */

async function fetchUniverso() {
  try {
    const res = await fetch("/api/universo-resumen");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    renderUniverso(data);
  } catch (err) {
    console.error("fetchUniverso:", err);
  }
}

function renderUniverso(data) {
  const statsEl = document.getElementById("uni-stats");
  const volEl = document.getElementById("uni-volumen");
  if (!statsEl || !volEl) return;

  // 3 conteos deliberadamente separados (2026-09-07, corrección de
  // presentación autorizada explícitamente) -- "disponibles_racional" es
  // la INTERSECCIÓN entre el universo operativo y el catálogo Racional
  // conocido, nunca el tamaño de Racional en sí. Ver docstring de
  // /api/universo-resumen (server.py) para la fuente exacta de cada dato.
  statsEl.innerHTML = `
    <div class="uni-stat">
      <div class="n">${data.universo_total ?? "--"}</div>
      <div class="l">Universo Atlas operativo</div>
      <div class="uni-stat-note">lo que el radar realmente escanea</div>
    </div>
    <div class="uni-stat rac">
      <div class="n">${data.racional_catalogo_total ?? "--"}</div>
      <div class="l">Catálogo Racional conocido<span class="uni-badge-parcial">PARCIAL</span></div>
      <div class="uni-stat-note">${data.racional_declarado_app || "Racional declara un catálogo mayor en su App -- Atlas todavía no lo tiene completo"}</div>
    </div>
    <div class="uni-stat">
      <div class="n">${data.disponibles_racional ?? "--"}</div>
      <div class="l">Coincidencias Atlas ↔ Racional</div>
      <div class="uni-stat-note">del universo operativo Atlas, cuántos están también en el catálogo Racional conocido -- NO es la cantidad de acciones de Racional</div>
    </div>`;

  _actualizarEstadoGeneralInicio({ universoAtlas: data.universo_total, racionalConocido: data.racional_catalogo_total });

  const top = data.top_volumen || [];
  if (!top.length) {
    volEl.innerHTML = `<div class="empty-state small">Sin datos de volumen todavía (el radar no barrió nada aún).</div>`;
    return;
  }
  const maxVol = Math.max(...top.map((r) => r.volume || 0)) || 1;
  volEl.innerHTML = top.map((r) => `
    <div class="uni-row">
      <span class="t">${r.ticker}</span>
      <div class="bar"><span style="width:${Math.round((r.volume / maxVol) * 100)}%"></span></div>
      <span class="vv">${r.volume != null ? Number(r.volume).toLocaleString("es") : "--"}${r.racional_available ? " · Rac." : ""}</span>
    </div>`).join("");
}

/* ============================================================
 * MERCADO -- panel secundario. Copia literal de la lógica anterior
 * (fetch/render/sparkline/edad) -- CERO cambios de datos ni de cálculo,
 * solo el intervalo de polling se acorta (ver nota junto a
 * MERCADO_POLL_MS). Fuente: GET /api/mercado (snapshot ya cacheado por
 * market_view.py -- este fetch nunca dispara una consulta nueva a
 * Tradier, sin importar la frecuencia).
 * ============================================================ */

// Antes: 3000ms. La velocidad REAL de los datos la fija el ciclo de
// fondo de market_view.py (auto-ajustado, piso 10s / techo 90s / margen
// de seguridad 3x sobre la duración real del último ciclo) -- bajar el
// polling del navegador no adelanta ese ciclo, solo reduce la demora
// entre "el snapshot ya está listo" y "se ve en pantalla". Como
// `/api/mercado` está documentado como de costo cero por request (solo
// lee el snapshot cacheado, nunca contacta a Tradier), acortar el
// polling acá es seguro y no genera carga ni ciclos concurrentes nuevos.
// Bajar el piso/margen del ciclo de fondo en sí queda fuera de este
// cambio -- requiere medir duraciones reales de un día de mercado activo
// antes de tocar `market_view.py` (ver informe de la sesión).
const MERCADO_POLL_MS = 1500;
let _mercado = { generated_at: null, cycle_duration_s: null, rows: [] };
let _mercadoSearch = "";

async function fetchMercado() {
  try {
    const res = await fetch("/api/mercado");
    _mercado = await res.json();
  } catch (e) {
    // Sin cambios de estado ante un fallo de red puntual -- se sigue
    // mostrando el último snapshot conocido, con su antigüedad real.
  }
  renderMercado();
  renderMercado2();
  renderMercadoMicro();
  renderEstables();
  renderPerdedoras();
}

function _mercadoAgeLabel(generatedAtIso) {
  if (!generatedAtIso) return "Sin datos todavía";
  const ageSeconds = Math.max(0, Math.round((Date.now() - new Date(generatedAtIso).getTime()) / 1000));
  if (ageSeconds < 60) return `Actualizado hace ${ageSeconds}s`;
  const minutes = Math.round(ageSeconds / 60);
  if (minutes < 60) return `Actualizado hace ${minutes} min`;
  const hours = Math.round(minutes / 60);
  return `Actualizado hace ${hours} h`;
}

function _mercadoAgeShort(ageSeconds) {
  if (ageSeconds == null) return "?";
  if (ageSeconds < 60) return `${Math.round(ageSeconds)}s`;
  const minutes = Math.round(ageSeconds / 60);
  if (minutes < 60) return `${minutes}min`;
  const hours = Math.round(minutes / 60);
  return `${hours}h`;
}

function _sparklineSvg(points, isUp) {
  if (!points || points.length < 2) {
    return `<svg class="mercado-spark" viewBox="0 0 100 30"><line x1="0" y1="15" x2="100" y2="15" stroke="var(--border)" stroke-width="1"/></svg>`;
  }
  const min = Math.min(...points);
  const max = Math.max(...points);
  const span = max - min || 1;
  const coords = points.map((p, i) => {
    const x = (i / (points.length - 1)) * 100;
    const y = 28 - ((p - min) / span) * 26;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  const color = isUp ? "var(--green)" : "var(--red)";
  return `<svg class="mercado-spark" viewBox="0 0 100 30"><polyline points="${coords}" fill="none" stroke="${color}" stroke-width="2"/></svg>`;
}

function _mercadoInitials(symbol) {
  return (symbol || "?").slice(0, 2).toUpperCase();
}

function renderMercado() {
  const listEl = document.getElementById("mercado-list");
  const metaEl = document.getElementById("mercado-meta");
  const dotEl = document.getElementById("mkt-status-dot");
  const textEl = document.getElementById("mkt-status-text");
  if (!listEl || !metaEl) return;

  const rows = _mercado.rows || [];

  if (dotEl && textEl) {
    const hayDatos = rows.length > 0;
    dotEl.className = "dot" + (hayDatos ? "" : " dot-off");
    textEl.textContent = hayDatos ? _mercadoAgeLabel(_mercado.generated_at) : "Mercado sin datos";
    _actualizarEstadoGeneralInicio({
      mercadoEstado: hayDatos ? "Con datos" : "Sin datos",
      mercadoSub: hayDatos ? _mercadoAgeLabel(_mercado.generated_at) : "esperando ciclo",
    });
  }

  metaEl.textContent = _mercado.total_universe
    ? `${_mercado.total_universe} instrumentos · ${_mercadoAgeLabel(_mercado.generated_at)}`
    : "sin cambios de lógica -- solo más rápido";
  const movimientos = _radarMovimientos();
  if (rows.length) {
    if (_mercado.session_at_generation === "overnight") metaEl.textContent += " · subidas de esta noche, contra el último cierre";
    if (movimientos) metaEl.textContent += " · ↑↓ posiciones en 30 s";
    else if (_radar && !_radar.activo) metaEl.textContent += " · flechas en pausa hasta el premarket";
  }

  if (!rows.length) {
    listEl.innerHTML = `<div class="empty-state small">${_mercado.ultimo_error ? "Error: " + _mercado.ultimo_error : "Esperando el primer ciclo de Mercado..."}</div>`;
    return;
  }

  const q = _mercadoSearch.trim().toUpperCase();
  const filtered = q
    ? rows.filter((r) => r.symbol.toUpperCase().includes(q) || (r.name || "").toUpperCase().includes(q))
    : rows;

  if (!filtered.length) {
    listEl.innerHTML = `<div class="empty-state small">Sin resultados para "${_mercadoSearch}".</div>`;
    return;
  }

  listEl.innerHTML = _mercadoRowsHtml(filtered, movimientos);
}

/* De noche el % es el de la sesión nocturna: se aclara cuánto hizo la acción en
 * el último día, o que esta noche todavía no operó. */
function _mercadoNocheTxt(r) {
  if (r.overnight_disponible) return r.cambio_dia_pct == null ? "" : ` · último día ${r.cambio_dia_pct > 0 ? "+" : ""}${r.cambio_dia_pct.toFixed(2)}%`;
  if (_mercado.session_at_generation === "overnight" && r.session_dato) return " · sin operaciones esta noche";
  return "";
}

/* `movimientos` (solo el ranking principal): símbolo -> fila del Radar de
 * ascenso. Agrega la flecha y el destello verde; nunca cambia el orden. */
function _mercadoRowsHtml(rows, movimientos = null) {
  return rows.map((r) => {
    const isUp = (r.change_pct ?? 0) >= 0;
    const priceText = r.price != null ? r.price.toFixed(2) : "--";
    let pctClass = "";
    if (r.change_pct > 0) pctClass = "mercado-up";
    else if (r.change_pct < 0) pctClass = "mercado-down";
    const changePctText = r.change_pct == null
      ? "s/d"
      : `<span class="${pctClass}">${r.change_pct > 0 ? "+" : ""}${r.change_pct.toFixed(2)}%</span>`;

    let extIcon = '<span class="mercado-ext" title="Dato fresco de este ciclo">🟢</span>';
    if (r.data_status === "STALE") {
      extIcon = `<span class="mercado-ext mercado-stale" title="Último dato conocido (${_mercadoAgeShort(r.data_age_seconds)})">⏱</span>`;
    } else if (r.data_status === "SIN_DATO") {
      extIcon = '<span class="mercado-ext mercado-sindato" title="Sin dato todavía">—</span>';
    } else if (r.price_is_stale) {
      extIcon = '<span class="mercado-ext mercado-stale" title="Precio vencido -- fuera de sesión">⏱</span>';
    }

    return `
      <div class="mercado-row${movimientos ? " mercado-con-mov" : ""}${movimientos ? _radarFlashAttrs(r.symbol) : '"'} data-symbol="${r.symbol}">
        <div class="mercado-logo">${_mercadoInitials(r.symbol)}</div>
        <div class="mercado-id">
          <div class="mercado-name">${r.name || r.symbol}</div>
          <div class="mercado-ticker">${r.display_symbol || r.symbol}${r.ext_change_pct != null ? ` · ext ${r.ext_change_pct > 0 ? "+" : ""}${r.ext_change_pct.toFixed(2)}%` : ""}${r.ref_pct != null ? ` · lista ${r.ref_pct.toFixed(2)}%` : ""}${_mercadoNocheTxt(r)}</div>
        </div>
        <div class="mercado-price">${priceText}</div>
        <div class="mercado-change-pct">${changePctText}</div>
        ${movimientos ? `<div class="radar-num" title="Posiciones ganadas o perdidas en 30 segundos">${_radarMov(movimientos.get(r.symbol)?.mov_30s)}</div>` : ""}
        ${extIcon}
        ${_sparklineSvg(r.sparkline, isUp)}
      </div>`;
  }).join("");
}

/* Mercado 2 (2026-12-07): las que suben más que el umbral (default +500%)
 * salen del ranking principal y se muestran acá, con la misma vista. Vienen en
 * la misma respuesta de /api/mercado (`rows_mercado2`), sin consultas extra. */
let _mercado2Search = "";

function renderMercado2() {
  const listEl = document.getElementById("mercado2-list");
  const metaEl = document.getElementById("mercado2-meta");
  if (!listEl || !metaEl) return;
  const rows = _mercado.rows_mercado2 || [];
  const umbral = _mercado.mercado2_umbral_pct != null ? _mercado.mercado2_umbral_pct : 500;
  metaEl.textContent = `${rows.length} con cambio sobre +${umbral}% · ${_mercadoAgeLabel(_mercado.generated_at)}`;
  if (!rows.length) {
    listEl.innerHTML = `<div class="empty-state small">Ninguna acción supera +${umbral}% ahora.</div>`;
    return;
  }
  const q = _mercado2Search.trim().toUpperCase();
  const filtered = q
    ? rows.filter((r) => r.symbol.toUpperCase().includes(q) || (r.name || "").toUpperCase().includes(q))
    : rows;
  listEl.innerHTML = filtered.length
    ? _mercadoRowsHtml(filtered)
    : `<div class="empty-state small">Sin resultados para "${_mercado2Search}".</div>`;
}

/* Mercado ≤ $1 (2026-12-07, pedido explícito): ranking de las que cuestan
 * hasta el precio máximo (default US$1). Viene en la misma respuesta de
 * /api/mercado (`rows_micro`), sin consultas extra. */
let _mercadoMicroSearch = "";

function renderMercadoMicro() {
  const listEl = document.getElementById("mercado-micro-list");
  const metaEl = document.getElementById("mercado-micro-meta");
  if (!listEl || !metaEl) return;
  const rows = _mercado.rows_micro || [];
  const max = _mercado.micro_precio_max != null ? _mercado.micro_precio_max : 1;
  metaEl.textContent = `${rows.length} acciones de US$${max} o menos · ${_mercadoAgeLabel(_mercado.generated_at)}`;
  if (!rows.length) {
    listEl.innerHTML = `<div class="empty-state small">Ninguna acción de US$${max} o menos con datos ahora.</div>`;
    return;
  }
  const q = _mercadoMicroSearch.trim().toUpperCase();
  const filtered = q
    ? rows.filter((r) => r.symbol.toUpperCase().includes(q) || (r.name || "").toUpperCase().includes(q))
    : rows;
  listEl.innerHTML = filtered.length
    ? _mercadoRowsHtml(filtered)
    : `<div class="empty-state small">Sin resultados para "${_mercadoMicroSearch}".</div>`;
}

/* Estables (2026-12-10, pedido explícito): las que suben más parejo desde el
 * premarket. Vienen en la misma respuesta de /api/mercado (`rows_estables`). */
function renderEstables() {
  const listEl = document.getElementById("estables-list");
  const metaEl = document.getElementById("estables-meta");
  if (!listEl || !metaEl) return;
  const rows = _mercado.rows_estables || [];
  metaEl.textContent = `${rows.length} de ${_mercado.estables_cumplen || 0} que cumplen los criterios · ${_mercado.estables_candidatas || 0} revisadas · ${_mercadoAgeLabel(_mercado.generated_at)}`;
  if (!rows.length) {
    listEl.innerHTML = `<div class="empty-state small">Todavía ninguna cumple: hace falta cerca de una hora de datos desde el premarket y una subida continua de al menos 3%.</div>`;
    return;
  }
  listEl.innerHTML = rows.map((r) => {
    const isUp = (r.change_pct ?? 0) >= 0;
    const priceText = r.price != null ? r.price.toFixed(r.price < 1 ? 4 : 2) : "--";
    const pct = (v) => `${v > 0 ? "+" : ""}${v.toFixed(2)}%`;
    const detalle = `Continuidad ${r.continuidad_pct.toFixed(0)}% · última hora ${pct(r.ultima_hora_pct)} · ` +
      `caída máx. ${r.caida_max_pct.toFixed(1)}% · ${r.retroceso_pct.toFixed(1)}% bajo su máximo`;
    return `
      <div class="mercado-row" data-symbol="${r.symbol}">
        <div class="mercado-logo">${r.rank}</div>
        <div class="mercado-id">
          <div class="mercado-name">${r.name || r.symbol}</div>
          <div class="mercado-ticker">${r.symbol} · ${detalle}</div>
        </div>
        <div class="mercado-price">${priceText}</div>
        <div class="mercado-change-pct"><span class="mercado-up" title="Subida desde el primer precio del día (premarket)">${pct(r.desde_pre_pct)}</span></div>
        ${_sparklineSvg(r.sparkline, isUp)}
      </div>`;
  }).join("");
}

/* Perdedoras (2026-12-11, pedido explícito): lista diaria de Racional, con datos
 * de Atlas en vivo (`rows_perdedoras` de /api/mercado). */
function renderPerdedoras() {
  const listEl = document.getElementById("perdedoras-list");
  const metaEl = document.getElementById("perdedoras-meta");
  if (!listEl || !metaEl) return;
  const rows = _mercado.rows_perdedoras || [];
  const fecha = _mercado.perdedoras_fecha ? ` · lista del ${_mercado.perdedoras_fecha}` : "";
  metaEl.textContent = `${rows.length} acciones${fecha} · ${_mercadoAgeLabel(_mercado.generated_at)}`;
  listEl.innerHTML = rows.length
    ? _mercadoRowsHtml(rows)
    : `<div class="empty-state small">${_mercado.generated_at ? "No hay una lista cargada." : "Esperando el primer ciclo de Mercado..."}</div>`;
}

/* Radar de ascenso (2026-12-27, pedido explícito): posiciones ganadas o
 * perdidas en 30 s, 60 s y 10 min, ya calculadas por el backend
 * (/api/radar-ascenso). Solo consulta con el Radar o Mercado abiertos: Mercado
 * muestra las mismas flechas y el mismo destello en su lista. */
const RADAR_POLL_MS = 2000;
const RADAR_FLASH_MS = 2500;
const RADAR_VENCE_MS = 60000;    // una medición más vieja ya no describe "los últimos 30 s"
let _radar = null;
let _radarLeido = 0;             // cuándo llegó la última lectura
let _radarFiltro = "todas";
let _radarFuertes = null;        // las que ya estaban en "fuerte" en la lectura anterior
const _radarFlash = new Map();   // símbolo -> cuándo empezó a iluminarse

async function fetchRadar() {
  const abierta = (id) => document.getElementById(id).classList.contains("active");
  if (document.hidden || !(abierta("view-radar-ascenso") || abierta("view-mercado"))) return;
  try {
    const res = await fetch("/api/radar-ascenso");
    if (!res.ok) throw new Error(res.status);
    _radar = await res.json();
  } catch (err) {
    document.getElementById("radar-meta").textContent = "Sin conexión con Atlas: lo que se ve puede estar atrasado";
    return;
  }
  // Tras una pausa (otra sección, pestaña oculta) no hay con qué comparar: sin
  // esto se iluminarían de golpe todas las que ya venían acelerando.
  if (Date.now() - _radarLeido > 5 * RADAR_POLL_MS) _radarFuertes = null;
  _radarLeido = Date.now();
  const fuertes = new Set(_radar.rows.filter((r) => r.ritmo === "fuerte").map((r) => r.symbol));
  fuertes.forEach((s) => { if (_radarFuertes && !_radarFuertes.has(s)) _radarFlash.set(s, Date.now()); });
  _radarFuertes = fuertes;
  if (abierta("view-radar-ascenso")) renderRadar();
  else renderMercado();
}

/* Movimientos vigentes por símbolo, o `null` si el Radar está en pausa o su
 * última medición es vieja: mejor sin flechas que con flechas atrasadas. */
function _radarMovimientos() {
  if (!_radar || !_radar.activo || !_radar.rows.length) return null;
  if (Date.now() - new Date(_radar.generated_at).getTime() > RADAR_VENCE_MS) return null;
  return new Map(_radar.rows.map((r) => [r.symbol, r]));
}

/* Cierra el atributo class y, si la fila está iluminada, retoma la animación
 * donde iba (la lista se redibuja entera en cada lectura). */
function _radarFlashAttrs(symbol) {
  const transcurrido = Date.now() - (_radarFlash.get(symbol) ?? -Infinity);
  return transcurrido < RADAR_FLASH_MS ? ` radar-flash" style="animation-delay:-${transcurrido}ms"` : '"';
}

function _radarMov(n) {
  if (n == null) return '<span class="radar-igual" title="Todavía no hay historial para comparar">—</span>';
  if (n > 0) return `<span class="mercado-up">↑ ${n}</span>`;
  if (n < 0) return `<span class="mercado-down">↓ ${-n}</span>`;
  return '<span class="radar-igual">= 0</span>';
}

const RADAR_RITMO = {
  fuerte: "Aceleración fuerte", subiendo: "Subiendo", lento: "Sube lento",
  bajando: "Perdiendo posiciones", estable: "Estable", nueva: "Nueva en la lista",
};

function _radarRowsHtml(rows) {
  const signo = (v) => `${v > 0 ? "+" : ""}${v.toFixed(2)}%`;
  const cabecera = `
    <div class="radar-row radar-head">
      <div>#</div><div>Ticker</div><div>Precio</div><div>Subida</div><div>Mov. rank<small>60 s</small></div><div>Aceleración<small>30 s</small></div>
    </div>`;
  return cabecera + rows.map((r) => {
    const diez = r.mov_10m ? ` · ${r.mov_10m > 0 ? "↑" : "↓"}${Math.abs(r.mov_10m)} en 10 min` : "";
    const acel = r.nueva_30s
      ? `<span class="mercado-up">↑ ${r.mov_30s_minimo}+</span>`
      : `${_radarMov(r.mov_30s)}${r.acelera && r.sube_rapido ? " 🔥" : ""}`;
    return `
      <div class="radar-row${_radarFlashAttrs(r.symbol)} data-symbol="${r.symbol}">
        <div class="radar-pos">${r.rank}</div>
        <div class="mercado-id">
          <div class="mercado-name">${r.symbol}</div>
          <div class="mercado-ticker radar-detalle" title="${r.name}">${RADAR_RITMO[r.ritmo] || "Midiendo..."}${diez}</div>
        </div>
        <div class="mercado-price">${r.price.toFixed(r.price < 1 ? 4 : 2)}</div>
        <div class="mercado-change-pct"><span class="${r.change_pct >= 0 ? "mercado-up" : "mercado-down"}">${signo(r.change_pct)}</span></div>
        <div class="radar-num">${_radarMov(r.mov_60s)}</div>
        <div class="radar-num">${acel}<small>${r.precio_30s_pct != null ? `precio ${signo(r.precio_30s_pct)}` : ""}</small></div>
      </div>`;
  }).join("");
}

function renderRadar() {
  if (!_radar) return;
  const vacio = (t) => `<div class="empty-state small">${t}</div>`;
  const rows = _radar.rows;
  const sesiones = { closed: "mercado cerrado" };
  let estado;
  if (!_radar.activo) estado = `En pausa: ${sesiones[_radar.session] || "esperando la sesión"}. Funciona en premarket, horario regular, after-hours y sesión nocturna.`;
  else if (!rows.length) estado = "Esperando el primer ciclo de Mercado...";
  else {
    const min = _radar.historial_s < 60 ? ` · juntando historial (${_radar.historial_s} de 60 s)` : "";
    const after = _radar.session === "afterhours" ? " · en after-hours el ranking usa el cambio del día ya cerrado, así que casi no se mueve" : "";
    const lista = _radar.session === "overnight" ? "que más suben esta noche (contra el último cierre)" : "primeras del ranking";
    estado = `${rows.length} ${lista} · ${_mercadoAgeLabel(_radar.generated_at)}${min}${after}`;
  }
  document.getElementById("radar-meta").textContent = estado;
  document.getElementById("radar-early-sub").textContent = `fuera de las ${_radar.fuera_del_top} primeras, pero avanzando con fuerza`;

  const early = rows.filter((r) => r.early).sort((a, b) => b.impulso - a.impulso).slice(0, 10);
  document.getElementById("radar-early").innerHTML = early.length ? _radarRowsHtml(early)
    : vacio(_radar.activo && _radar.historial_s >= 30 ? "Ninguna acción cumple ahora." : "Necesita 30 segundos de datos con el mercado activo.");

  let lista = rows, sinFilas = estado;
  if (_radarFiltro === "subiendo") {
    lista = rows.filter((r) => r.sube_rapido).sort((a, b) => b.impulso - a.impulso);
    if (rows.length) sinFilas = "Ninguna acción está ganando posiciones con el precio al alza en los últimos 30 segundos.";
  } else if (_radarFiltro === "perdiendo") {
    lista = rows.filter((r) => r.mov_30s < 0).sort((a, b) => a.impulso - b.impulso);
    if (rows.length) sinFilas = "Ninguna acción perdió posiciones en los últimos 30 segundos.";
  }
  document.getElementById("radar-list").innerHTML = lista.length ? _radarRowsHtml(lista) : vacio(sinFilas);
}

function initRadarAscenso() {
  document.querySelectorAll(".radar-filtro").forEach((btn) => {
    btn.addEventListener("click", () => {
      _radarFiltro = btn.dataset.radarFiltro;
      document.querySelectorAll(".radar-filtro").forEach((b) => {
        b.classList.toggle("active", b === btn);
        b.setAttribute("aria-pressed", b === btn);
      });
      renderRadar();
    });
  });
  fetchRadar();
}

function startMercadoPolling() {
  fetchMercado();
  setInterval(fetchMercado, MERCADO_POLL_MS);
  fetchRadar();
  setInterval(fetchRadar, RADAR_POLL_MS);
  const searchInput = document.getElementById("mercado-search");
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      _mercadoSearch = searchInput.value;
      renderMercado();
    });
  }
}

/* ============================================================
 * ETFs NORMALES (2026-09-20, autorizado explícitamente) -- mismo tipo de
 * ranking/presentación que Mercado (reutiliza _sparklineSvg/_mercadoAgeLabel/
 * _mercadoAgeShort/_mercadoInitials tal cual, sin duplicarlos), pero fuente
 * y estado propios: GET /api/etfs-normales (snapshot cacheado por
 * atlas_live/etf_normal_view.py, universo independiente de Mercado -- nunca
 * el mismo fetch, nunca el mismo hilo backend).
 * ============================================================ */

const ETFS_NORMALES_POLL_MS = 1500;
let _etfsNormales = { generated_at: null, cycle_duration_s: null, rows: [] };
let _etfsNormalesSearch = "";

async function fetchEtfsNormales() {
  try {
    const res = await fetch("/api/etfs-normales");
    _etfsNormales = await res.json();
  } catch (e) {
    // Sin cambios de estado ante un fallo de red puntual -- mismo criterio
    // que fetchMercado().
  }
  renderEtfsNormales();
}

function renderEtfsNormales() {
  const listEl = document.getElementById("etfs-normales-list");
  const metaEl = document.getElementById("etfs-normales-meta");
  if (!listEl || !metaEl) return;

  const rows = _etfsNormales.rows || [];

  metaEl.textContent = _etfsNormales.total_universe
    ? `${_etfsNormales.total_universe} ETFs normales · ${_mercadoAgeLabel(_etfsNormales.generated_at)}`
    : "sin apalancados/inversos -- universo independiente de Mercado";

  if (!rows.length) {
    listEl.innerHTML = `<div class="empty-state small">${_etfsNormales.ultimo_error ? "Error: " + _etfsNormales.ultimo_error : "Esperando el primer ciclo..."}</div>`;
    return;
  }

  const q = _etfsNormalesSearch.trim().toUpperCase();
  const filtered = q
    ? rows.filter((r) => r.symbol.toUpperCase().includes(q) || (r.name || "").toUpperCase().includes(q))
    : rows;

  if (!filtered.length) {
    listEl.innerHTML = `<div class="empty-state small">Sin resultados para "${_etfsNormalesSearch}".</div>`;
    return;
  }

  listEl.innerHTML = filtered.map((r) => {
    const isUp = (r.change_pct ?? 0) >= 0;
    const priceText = r.price != null ? r.price.toFixed(2) : "--";
    let pctClass = "";
    if (r.change_pct > 0) pctClass = "mercado-up";
    else if (r.change_pct < 0) pctClass = "mercado-down";
    const changePctText = r.change_pct == null
      ? "s/d"
      : `<span class="${pctClass}">${r.change_pct > 0 ? "+" : ""}${r.change_pct.toFixed(2)}%</span>`;

    let extIcon = '<span class="mercado-ext" title="Dato fresco de este ciclo">🟢</span>';
    if (r.data_status === "STALE") {
      extIcon = `<span class="mercado-ext mercado-stale" title="Último dato conocido (${_mercadoAgeShort(r.data_age_seconds)})">⏱</span>`;
    } else if (r.data_status === "SIN_DATO") {
      extIcon = '<span class="mercado-ext mercado-sindato" title="Sin dato todavía">—</span>';
    } else if (r.price_is_stale) {
      extIcon = '<span class="mercado-ext mercado-stale" title="Precio vencido -- fuera de sesión">⏱</span>';
    }

    return `
      <div class="mercado-row" data-symbol="${r.symbol}">
        <div class="mercado-logo">${_mercadoInitials(r.symbol)}</div>
        <div class="mercado-id">
          <div class="mercado-name">${r.name || r.symbol}</div>
          <div class="mercado-ticker">${r.symbol}</div>
        </div>
        <div class="mercado-price">${priceText}</div>
        <div class="mercado-change-pct">${changePctText}</div>
        ${extIcon}
        ${_sparklineSvg(r.sparkline, isUp)}
      </div>`;
  }).join("");
}

function startEtfsNormalesPolling() {
  fetchEtfsNormales();
  setInterval(fetchEtfsNormales, ETFS_NORMALES_POLL_MS);
  const searchInput = document.getElementById("etfs-normales-search");
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      _etfsNormalesSearch = searchInput.value;
      renderEtfsNormales();
    });
  }
}

/* ============================================================
 * MICROCAP (2026-09-23, autorizado explícitamente) -- mismo tipo de
 * ranking/presentación que Mercado (reutiliza _sparklineSvg/_mercadoAgeLabel/
 * _mercadoAgeShort/_mercadoInitials tal cual), pero fuente y estado
 * propios: GET /api/microcap (snapshot cacheado por
 * atlas_live/microcap_view.py, universo independiente de Mercado y de
 * ETFs Normales -- solo acciones de Racional bajo $5 USD).
 * ============================================================ */

const MICROCAP_POLL_MS = 1500;
let _microcap = { generated_at: null, cycle_duration_s: null, rows: [] };
let _microcapSearch = "";

async function fetchMicrocap() {
  try {
    const res = await fetch("/api/microcap");
    _microcap = await res.json();
  } catch (e) {
    // Sin cambios de estado ante un fallo de red puntual -- mismo criterio
    // que fetchMercado().
  }
  renderMicrocap();
}

function renderMicrocap() {
  const listEl = document.getElementById("microcap-list");
  const metaEl = document.getElementById("microcap-meta");
  if (!listEl || !metaEl) return;

  const rows = _microcap.rows || [];

  metaEl.textContent = _microcap.total_bajo_umbral != null
    ? `${_microcap.total_bajo_umbral} acciones bajo $5 (de ${_microcap.total_universe} escaneadas) · ${_mercadoAgeLabel(_microcap.generated_at)}`
    : "universo independiente de Mercado";

  if (!rows.length) {
    listEl.innerHTML = `<div class="empty-state small">${_microcap.ultimo_error ? "Error: " + _microcap.ultimo_error : "Esperando el primer ciclo..."}</div>`;
    return;
  }

  const q = _microcapSearch.trim().toUpperCase();
  const filtered = q
    ? rows.filter((r) => r.symbol.toUpperCase().includes(q) || (r.name || "").toUpperCase().includes(q))
    : rows;

  if (!filtered.length) {
    listEl.innerHTML = `<div class="empty-state small">Sin resultados para "${_microcapSearch}".</div>`;
    return;
  }

  listEl.innerHTML = filtered.map((r) => {
    const isUp = (r.change_pct ?? 0) >= 0;
    const priceText = r.price != null ? r.price.toFixed(2) : "--";
    let pctClass = "";
    if (r.change_pct > 0) pctClass = "mercado-up";
    else if (r.change_pct < 0) pctClass = "mercado-down";
    const changePctText = r.change_pct == null
      ? "s/d"
      : `<span class="${pctClass}">${r.change_pct > 0 ? "+" : ""}${r.change_pct.toFixed(2)}%</span>`;

    let extIcon = '<span class="mercado-ext" title="Dato fresco de este ciclo">🟢</span>';
    if (r.data_status === "STALE") {
      extIcon = `<span class="mercado-ext mercado-stale" title="Último dato conocido (${_mercadoAgeShort(r.data_age_seconds)})">⏱</span>`;
    } else if (r.price_is_stale) {
      extIcon = '<span class="mercado-ext mercado-stale" title="Precio vencido -- fuera de sesión">⏱</span>';
    }

    return `
      <div class="mercado-row" data-symbol="${r.symbol}">
        <div class="mercado-logo">${_mercadoInitials(r.symbol)}</div>
        <div class="mercado-id">
          <div class="mercado-name">${r.name || r.symbol}</div>
          <div class="mercado-ticker">${r.symbol}</div>
        </div>
        <div class="mercado-price">${priceText}</div>
        <div class="mercado-change-pct">${changePctText}</div>
        ${extIcon}
        ${_sparklineSvg(r.sparkline, isUp)}
      </div>`;
  }).join("");
}

function startMicrocapPolling() {
  fetchMicrocap();
  setInterval(fetchMicrocap, MICROCAP_POLL_MS);
  const searchInput = document.getElementById("microcap-search");
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      _microcapSearch = searchInput.value;
      renderMicrocap();
    });
  }
}

/* ============================================================
 * HORARIO EXTENDIDO (2026-10-10, autorizado explícitamente) -- instrumentos
 * de Racional habilitados para operar fuera del horario regular. Mismo tipo
 * de lista que Mercado/Microcap (reutiliza _sparklineSvg/_mercadoAgeLabel/
 * _mercadoAgeShort/_mercadoInitials), fuente propia: GET /api/horario-extendido
 * (snapshot cacheado por atlas_live/extended_hours_view.py). Solo funciona
 * entre el cierre y la apertura: durante la sesión regular el backend
 * informa `activa=false` y acá se muestra un aviso en vez de la lista.
 * ============================================================ */

const HORARIO_EXTENDIDO_POLL_MS = 3000;
let _horarioExtendido = { generated_at: null, rows: [], activa: null };
let _horarioExtendidoSearch = "";

async function fetchHorarioExtendido() {
  try {
    const res = await fetch("/api/horario-extendido");
    _horarioExtendido = await res.json();
  } catch (e) {
    // Sin cambios de estado ante un fallo de red puntual.
  }
  renderHorarioExtendido();
}

function renderHorarioExtendido() {
  const listEl = document.getElementById("horario-extendido-list");
  const metaEl = document.getElementById("horario-extendido-meta");
  const searchEl = document.getElementById("horario-extendido-search");
  if (!listEl || !metaEl) return;

  const d = _horarioExtendido;
  const rows = d.rows || [];

  if (d.activa === false) {
    if (searchEl) searchEl.style.display = "none";
    metaEl.textContent = "disponible después del cierre y antes de la apertura";
    listEl.innerHTML = `<div class="empty-state small">El mercado está en sesión regular. Esta sección funciona
      después del cierre (16:00 hora de Nueva York) y antes de la apertura (9:30).</div>`;
    return;
  }
  if (searchEl) searchEl.style.display = "";

  const cerrado = d.session_actual === "closed";
  metaEl.textContent = d.generated_at
    ? `${d.frescos} con precio fresco de ${d.total_universe} habilitadas · ${_mercadoAgeLabel(d.generated_at)}${cerrado ? " · mercado cerrado, último dato" : ""}`
    : "disponible después del cierre y antes de la apertura";

  if (!rows.length) {
    listEl.innerHTML = `<div class="empty-state small">${d.ultimo_error ? "Error: " + d.ultimo_error : "Esperando el primer ciclo..."}</div>`;
    return;
  }

  const q = _horarioExtendidoSearch.trim().toUpperCase();
  const filtered = q
    ? rows.filter((r) => r.symbol.toUpperCase().includes(q) || (r.name || "").toUpperCase().includes(q))
    : rows;
  if (!filtered.length) {
    listEl.innerHTML = `<div class="empty-state small">Sin resultados para "${_horarioExtendidoSearch}".</div>`;
    return;
  }

  listEl.innerHTML = filtered.map((r) => {
    const isUp = (r.change_pct ?? 0) >= 0;
    const priceText = r.price != null ? r.price.toFixed(2) : "--";
    let pctClass = "";
    if (r.change_pct > 0) pctClass = "mercado-up";
    else if (r.change_pct < 0) pctClass = "mercado-down";
    const changePctText = r.change_pct == null
      ? "s/d"
      : `<span class="${pctClass}">${r.change_pct > 0 ? "+" : ""}${r.change_pct.toFixed(2)}%</span>`;

    let extIcon = '<span class="mercado-ext" title="Dato fresco de este ciclo">🟢</span>';
    if (r.data_status === "STALE") {
      extIcon = `<span class="mercado-ext mercado-stale" title="Último dato conocido (${_mercadoAgeShort(r.data_age_seconds)})">⏱</span>`;
    } else if (r.price_is_stale) {
      extIcon = '<span class="mercado-ext mercado-stale" title="Precio vencido -- fuera de sesión">⏱</span>';
    }
    const etf = r.tipo === "ETF" ? ' <span class="ext-tag">ETF</span>' : "";

    return `
      <div class="mercado-row" data-symbol="${r.symbol}">
        <div class="mercado-logo">${_mercadoInitials(r.symbol)}</div>
        <div class="mercado-id">
          <div class="mercado-name">${r.name || r.symbol}${etf}</div>
          <div class="mercado-ticker">${r.symbol}</div>
        </div>
        <div class="mercado-price">${priceText}</div>
        <div class="mercado-change-pct">${changePctText}</div>
        ${extIcon}
        ${_sparklineSvg(r.sparkline, isUp)}
      </div>`;
  }).join("");
}

function startHorarioExtendidoPolling() {
  fetchHorarioExtendido();
  setInterval(fetchHorarioExtendido, HORARIO_EXTENDIDO_POLL_MS);
  const searchInput = document.getElementById("horario-extendido-search");
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      _horarioExtendidoSearch = searchInput.value;
      renderHorarioExtendido();
    });
  }
}

/* ============================================================
 * VOLUMEN (2026-09-24, autorizado explícitamente) -- mismo tipo de
 * ranking/presentación que Mercado (reutiliza _sparklineSvg/_mercadoAgeLabel/
 * _mercadoAgeShort/_mercadoInitials tal cual), pero ordenado por RVOL
 * (volumen de hoy / promedio) en vez de % de cambio. Fuente y estado
 * propios: GET /api/volumen (snapshot cacheado por
 * atlas_live/volumen_view.py, universo independiente de Mercado --
 * todo Racional).
 * ============================================================ */

const VOLUMEN_POLL_MS = 1500;
let _volumen = { generated_at: null, cycle_duration_s: null, rows: [] };
let _volumenSearch = "";

async function fetchVolumen() {
  try {
    const res = await fetch("/api/volumen");
    _volumen = await res.json();
  } catch (e) {
    // Sin cambios de estado ante un fallo de red puntual -- mismo criterio
    // que fetchMercado().
  }
  renderVolumen();
}

function _fmtVolumen(n) {
  return n != null ? Number(n).toLocaleString("es-CL") : "--";
}

function renderVolumen() {
  const listEl = document.getElementById("volumen-list");
  const metaEl = document.getElementById("volumen-meta");
  if (!listEl || !metaEl) return;

  const rows = _volumen.rows || [];

  metaEl.textContent = _volumen.total_universe != null
    ? `Top ${rows.length} por RVOL (de ${_volumen.total_universe} escaneados) · ${_mercadoAgeLabel(_volumen.generated_at)}`
    : "universo independiente de Mercado";

  if (!rows.length) {
    listEl.innerHTML = `<div class="empty-state small">${_volumen.ultimo_error ? "Error: " + _volumen.ultimo_error : "Esperando el primer ciclo..."}</div>`;
    return;
  }

  const q = _volumenSearch.trim().toUpperCase();
  const filtered = q
    ? rows.filter((r) => r.symbol.toUpperCase().includes(q) || (r.name || "").toUpperCase().includes(q))
    : rows;

  if (!filtered.length) {
    listEl.innerHTML = `<div class="empty-state small">Sin resultados para "${_volumenSearch}".</div>`;
    return;
  }

  listEl.innerHTML = filtered.map((r) => {
    const isUp = (r.change_pct ?? 0) >= 0;
    const priceText = r.price != null ? r.price.toFixed(2) : "--";
    let pctClass = "";
    if (r.change_pct > 0) pctClass = "mercado-up";
    else if (r.change_pct < 0) pctClass = "mercado-down";
    const changePctText = r.change_pct == null
      ? "s/d"
      : `<span class="${pctClass}">${r.change_pct > 0 ? "+" : ""}${r.change_pct.toFixed(2)}%</span>`;

    let extIcon = '<span class="mercado-ext" title="Dato fresco de este ciclo">🟢</span>';
    if (r.data_status === "STALE") {
      extIcon = `<span class="mercado-ext mercado-stale" title="Último dato conocido (${_mercadoAgeShort(r.data_age_seconds)})">⏱</span>`;
    } else if (r.price_is_stale) {
      extIcon = '<span class="mercado-ext mercado-stale" title="Precio vencido -- fuera de sesión">⏱</span>';
    }

    const rvolText = r.relative_volume != null ? `${fmtNum(r.relative_volume, 2)}x` : "--";

    return `
      <div class="mercado-row volumen-row" data-symbol="${r.symbol}">
        <div class="mercado-logo">${_mercadoInitials(r.symbol)}</div>
        <div class="mercado-id">
          <div class="mercado-name">${r.name || r.symbol}</div>
          <div class="mercado-ticker">${r.symbol}</div>
        </div>
        <div class="mercado-price">
          ${priceText}
          <div class="volumen-stats" title="Volumen de hoy vs. promedio de sesión regular completa">Vol. hoy ${_fmtVolumen(r.volume)} · prom. ${_fmtVolumen(r.average_volume)} · RVOL ${rvolText}</div>
        </div>
        <div class="mercado-change-pct">${changePctText}</div>
        ${extIcon}
        ${_sparklineSvg(r.sparkline, isUp)}
      </div>`;
  }).join("");
}

function startVolumenPolling() {
  fetchVolumen();
  setInterval(fetchVolumen, VOLUMEN_POLL_MS);
  const searchInput = document.getElementById("volumen-search");
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      _volumenSearch = searchInput.value;
      renderVolumen();
    });
  }
}

/* ============================================================
 * UNIVERSO YAHOO -- sector independiente de Universo Racional.
 * Capa 1 (identidad, ~6.600+): GET /api/universo-yahoo, se carga UNA sola
 * vez al abrir la Cabina; la búsqueda por ticker/nombre filtra 100% en el
 * navegador, sin ninguna consulta nueva mientras se tipea.
 * Capa 2 (detalle real de Yahoo): GET /api/universo-yahoo/<symbol>, SOLO
 * al hacer clic explícito en un resultado -- nunca automático, nunca en
 * lote. Nunca muestra ni compara disponibilidad en Racional (a propósito).
 * ============================================================ */

let _universoYahoo = [];
const YAHOO_MAX_RESULTADOS = 50;

async function fetchUniversoYahoo() {
  const metaEl = document.getElementById("yahoo-universo-meta");
  try {
    const res = await fetch("/api/universo-yahoo");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    _universoYahoo = data.instrumentos || [];
    if (metaEl) metaEl.textContent = `${data.total ?? _universoYahoo.length} instrumentos cargados`;
  } catch (err) {
    console.error("fetchUniversoYahoo:", err);
    if (metaEl) metaEl.textContent = "No se pudo cargar el universo";
  }
  renderUniversoYahooResultados(document.getElementById("yahoo-search")?.value || "");
}

function _filtrarUniversoYahoo(query) {
  const q = query.trim().toUpperCase();
  if (!q) return [];
  return _universoYahoo
    .filter((r) => r.symbol.toUpperCase().includes(q) || (r.name || "").toUpperCase().includes(q))
    .slice(0, YAHOO_MAX_RESULTADOS);
}

function renderUniversoYahooResultados(query) {
  const el = document.getElementById("yahoo-results");
  if (!el) return;
  if (!query.trim()) {
    el.innerHTML = `<div class="empty-state small">Escribí un ticker o nombre para buscar entre ${_universoYahoo.length} instrumentos.</div>`;
    return;
  }
  const matches = _filtrarUniversoYahoo(query);
  if (!matches.length) {
    el.innerHTML = `<div class="empty-state small">Sin resultados para "${query}".</div>`;
    return;
  }
  el.innerHTML = matches.map((r) => `
    <div class="yahoo-row" data-symbol="${r.symbol}">
      <span class="yahoo-row-symbol">${r.symbol}</span>
      <span class="yahoo-row-name">${r.name || ""}</span>
      <span class="yahoo-row-exchange">${r.exchange || ""}</span>
      <span class="yahoo-row-type">${r.type || ""}</span>
    </div>`).join("");
  el.querySelectorAll(".yahoo-row").forEach((row) => {
    row.addEventListener("click", () => fetchUniversoYahooDetalle(row.dataset.symbol));
  });
}

async function fetchUniversoYahooDetalle(symbol) {
  const el = document.getElementById("yahoo-detail");
  if (!el) return;
  el.innerHTML = `<div class="empty-state small">Consultando Yahoo para ${symbol}...</div>`;
  try {
    const res = await fetch(`/api/universo-yahoo/${encodeURIComponent(symbol)}`);
    if (res.status === 404) {
      el.innerHTML = `<div class="empty-state small">Sin datos de Yahoo para ${symbol}.</div>`;
      return;
    }
    if (!res.ok) throw new Error("HTTP " + res.status);
    const q = await res.json();
    renderUniversoYahooDetalle(q);
  } catch (err) {
    console.error("fetchUniversoYahooDetalle:", err);
    el.innerHTML = `<div class="empty-state small">Error al consultar Yahoo para ${symbol}.</div>`;
  }
}

function renderUniversoYahooDetalle(q) {
  const el = document.getElementById("yahoo-detail");
  if (!el) return;
  const chg = q.change_percent;
  const chgClass = chg > 0 ? "up" : chg < 0 ? "down" : "";
  const campo = (label, value) => `<div class="yd-item"><span class="yd-k">${label}</span><span class="yd-v">${value}</span></div>`;
  el.innerHTML = `
    <div class="yahoo-detail-card">
      <div class="yahoo-detail-head">
        <span class="yahoo-detail-symbol">${q.symbol}</span>
        <span class="yahoo-detail-name">${q.name || ""}</span>
      </div>
      <div class="yahoo-detail-grid">
        ${campo("Precio", q.last_price != null ? "$" + fmtNum(q.last_price, 2) : "--")}
        <div class="yd-item"><span class="yd-k">Cambio %</span><span class="yd-v ${chgClass}">${fmtPct(chg)}</span></div>
        ${campo("Volumen", q.volume != null ? Number(q.volume).toLocaleString("es") : "--")}
        ${campo("Vol. promedio", q.average_volume != null ? Number(q.average_volume).toLocaleString("es") : "--")}
        ${campo("RVOL", q.relative_volume != null ? fmtNum(q.relative_volume) + "x" : "--")}
        ${campo("Apertura", q.open != null ? "$" + fmtNum(q.open, 2) : "--")}
        ${campo("Máximo", q.high != null ? "$" + fmtNum(q.high, 2) : "--")}
        ${campo("Mínimo", q.low != null ? "$" + fmtNum(q.low, 2) : "--")}
        ${campo("Cierre anterior", q.previous_close != null ? "$" + fmtNum(q.previous_close, 2) : "--")}
        ${campo("Market Cap", q.market_cap != null ? Number(q.market_cap).toLocaleString("es") : "--")}
        ${campo("Sector", q.sector || "--")}
        ${campo("Industria", q.industry || "--")}
        ${campo("Sesión", q.price_type || "--")}
        ${campo("Estado mercado", q.market_state || "--")}
      </div>
    </div>`;
}

/* ---------------- TOP 100 EN MOVIMIENTO (protagonista de Universo Yahoo) ----------------
 * Fuente: GET /api/universo-yahoo/top -- ranking mecánico puro sobre las
 * quotes que el radar YA obtiene (radar_worker.get_last_quotes(), Tradier,
 * en memoria) -- ver atlas_live/universo_yahoo_ranking.py para la fórmula
 * exacta. CERO llamadas nuevas a Tradier/Yahoo para construir este
 * ranking; el clic en una fila reutiliza fetchUniversoYahooDetalle(), el
 * MISMO mecanismo de detalle puntual ya existente (1 sola llamada). */

async function fetchUniversoYahooTop() {
  const metaEl = document.getElementById("yahoo-top-meta");
  const el = document.getElementById("yahoo-top-results");
  if (!el) return;
  try {
    const res = await fetch("/api/universo-yahoo/top");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    renderUniversoYahooTop(data);
    if (metaEl) {
      const antiguedad = data.ultimo_sweep_at ? _mercadoAgeLabel(data.ultimo_sweep_at) : "sin barrido todavía";
      metaEl.textContent = `${data.candidatos_tras_filtros ?? 0} cumplen los filtros de ${data.quotes_disponibles ?? 0} cotizados · ${antiguedad}`;
    }
  } catch (err) {
    console.error("fetchUniversoYahooTop:", err);
    if (metaEl) metaEl.textContent = "No se pudo cargar el ranking";
    el.innerHTML = `<div class="empty-state small">No se pudo cargar el Top 100 ahora mismo.</div>`;
  }
}

function renderUniversoYahooTop(data) {
  const el = document.getElementById("yahoo-top-results");
  if (!el) return;

  if (!data.quotes_disponibles) {
    el.innerHTML = `<div class="empty-state small">El radar todavía no tiene cotizaciones disponibles -- sin datos para calcular el ranking (nunca se inventa uno).</div>`;
    return;
  }
  const top = data.top || [];
  if (!top.length) {
    el.innerHTML = `<div class="empty-state small">Ninguna acción cumple ahora mismo los criterios (subiendo + volumen relativo + liquidez mínima) sobre ${data.quotes_disponibles} instrumentos cotizados.</div>`;
    return;
  }

  el.innerHTML = top.map((c) => `
    <div class="yahoo-row yahoo-top-row" data-symbol="${c.symbol}">
      <span class="yahoo-top-rank">${c.rank}</span>
      <span class="yahoo-row-symbol">${c.symbol}</span>
      <span class="yahoo-row-name">${c.name || ""}</span>
      <span class="yahoo-top-price">${c.price != null ? "$" + fmtNum(c.price, 2) : "--"}</span>
      <span class="yahoo-top-chg up">${fmtPct(c.change_percent)}</span>
      <span class="yahoo-top-rvol">${fmtNum(c.relative_volume)}x</span>
    </div>`).join("");
  el.querySelectorAll(".yahoo-top-row").forEach((row) => {
    row.addEventListener("click", () => fetchUniversoYahooDetalle(row.dataset.symbol));
  });
}

const TOP_MOVIMIENTO_POLL_MS = 60000; // mismo orden que UNIVERSO_POLL_MS -- el
// costo de recalcular es nulo (solo ordena quotes ya en memoria), pero no
// tiene sentido pedirlo más seguido que la cadencia real del radar (30-120s).

function initUniversoYahoo() {
  fetchUniversoYahoo();
  fetchUniversoYahooTop();
  const input = document.getElementById("yahoo-search");
  if (input) {
    input.addEventListener("input", () => renderUniversoYahooResultados(input.value));
  }
  setInterval(fetchUniversoYahooTop, TOP_MOVIMIENTO_POLL_MS);
}

/* ============================================================
 * LEARNING (vista completa) -- reutiliza /api/learning-maturity, el
 * MISMO endpoint que ya alimenta los chips de Inicio, más
 * /api/aprendizaje-seguridad-resumen (Hito 4, ya existente). Fetch propio
 * de esta vista -- no duplica el polling de los chips de Inicio, que
 * siguen viniendo de fetchAprendizaje().
 * ============================================================ */

const statCard = (icon, label, value, sub) => `
  <div class="stat-card">
    <div class="sc-icon">${icon}</div>
    <div class="sc-label">${label}</div>
    <div class="sc-value">${value ?? '<span class="dim">--</span>'}</div>
    ${sub ? `<div class="sc-sub">${sub}</div>` : ""}
  </div>`;

async function fetchLearningFull() {
  try {
    const res = await fetch("/api/learning-maturity");
    if (!res.ok) throw new Error("HTTP " + res.status);
    renderLearningFull(await res.json());
  } catch (err) {
    console.error("fetchLearningFull:", err);
  }
}

function renderLearningFull(data) {
  const el = document.getElementById("learning-headline");
  const ejesEl = document.getElementById("learning-ejes");
  if (!el || !ejesEl) return;
  const hoy = data.hoy || {}, acum = data.acumulada || {}, rec = data.reciente || {}, m = data.madurez || {};
  const pctTxt = (v) => v != null ? `${fmtNum(v)}%` : "--";

  el.innerHTML =
    statCard("🔎", "Estudiadas hoy", hoy.estudiadas, "universo escaneado") +
    statCard("🕵️", "Candidatas hoy", hoy.candidatas) +
    statCard("✅", "Señales hoy", hoy.senales, "sobrevivieron confirmación") +
    statCard("📋", "Evaluables hoy", hoy.evaluables, "con resultado cerrado") +
    statCard("🎯", "Aciertos hoy", hoy.aciertos, `${hoy.fallos ?? "--"} fallos`) +
    statCard("📊", "Precisión del día", pctTxt(hoy.precision)) +
    statCard("📊", "Precisión acumulada", pctTxt(acum.precision), acum.dias ? `${acum.dias} días` : "") +
    statCard("📊", "Precisión reciente", pctTxt(rec.precision), rec.dias_incluidos ? `últimos ${rec.dias_incluidos} días` : "") +
    statCard("🧠", "Madurez actual", m.estado || "Sin evidencia", m.eje_limitante ? `limita: ${m.eje_limitante}` : "");

  const ejes = (m.ejes || []);
  ejesEl.innerHTML = ejes.length ? `
    <div class="table-scroll"><table class="simple-table">
      <thead><tr><th>Eje</th><th>Estado</th><th>Evidencia</th></tr></thead>
      <tbody>${ejes.map((a) => `<tr><td>${a.nombre}${a.nombre === m.eje_limitante ? " ⛔" : ""}</td><td>${a.estado}</td><td>${a.explicacion || ""}</td></tr>`).join("")}</tbody>
    </table></div>` : `<div class="empty-state small">Sin datos.</div>`;
}

async function fetchSeguridadAprendizaje() {
  try {
    const res = await fetch("/api/aprendizaje-seguridad-resumen");
    if (!res.ok) throw new Error("HTTP " + res.status);
    renderSeguridadAprendizaje(await res.json());
  } catch (err) {
    console.error("fetchSeguridadAprendizaje:", err);
  }
}

function renderSeguridadAprendizaje(data) {
  const el = document.getElementById("seguridad-aprendizaje-body");
  const mecEl = document.getElementById("seguridad-mecanismo");
  if (!el) return;
  if (mecEl) mecEl.textContent = `Mecanismo: ${data.activation_mechanism_state || "OFF"}`;

  const conteoCards = (titulo, obj) => {
    if (!obj || !obj.ok) return statCard("⚠️", titulo, "sin datos");
    const partes = Object.entries(obj.conteos_por_estado || {}).map(([k, v]) => `${k}: ${v}`).join(" · ");
    return statCard("🛡️", titulo, obj.n_eventos ?? 0, partes || "sin eventos");
  };

  el.innerHTML = `<div class="stat-cards">
    ${conteoCards("Elegibilidad (Hito 3.3)", data.eligibilidad)}
    ${conteoCards("Observación Shadow (3.4)", data.shadow_observation)}
    ${conteoCards("Activación (3.5)", data.activacion)}
    ${conteoCards("Evaluación continua (3.6)", data.evaluacion_continua)}
  </div>`;
}

function initLearningView() {
  fetchLearningFull();
  fetchSeguridadAprendizaje();
  setInterval(fetchLearningFull, UNIVERSO_POLL_MS);
  setInterval(fetchSeguridadAprendizaje, UNIVERSO_POLL_MS);
}

/* ============================================================
 * PREDICTION JOURNAL -- panel existente, reconectado.
 * Fuente: GET /api/prediction-journal (sin cambios de backend).
 * ============================================================ */

async function fetchPredictionJournal() {
  try {
    const res = await fetch("/api/prediction-journal");
    if (!res.ok) throw new Error("HTTP " + res.status);
    renderPredictionJournal(await res.json());
  } catch (err) {
    console.error("fetchPredictionJournal:", err);
  }
}

function renderPredictionJournal(pj) {
  const el = document.getElementById("prediction-journal-body");
  if (!el) return;
  const sellado = pj.sealed_today
    ? `<div class="stat-cards">
        ${statCard("🕐", "Sellado a las", fmtTimeSimple(pj.sealed_today.sealed_at))}
        ${statCard("📋", "Candidatos sellados", pj.sealed_today.candidate_count)}
        ${statCard("🏆", "Top del día", pj.sealed_today.top_symbol || "--")}
      </div>`
    : `<div class="empty-state small">Todavía no se selló el ranking de hoy (${pj.date}) -- el sellado ocurre 09:25-09:30 ET.</div>`;

  const rows = pj.recent_days || [];
  el.innerHTML = sellado + `
    <div class="panel panel-full">
      <div class="panel-head"><span class="panel-title">Últimos días sellados</span></div>
      <div class="table-scroll"><table class="simple-table">
        <thead><tr><th>Fecha</th><th>Top símbolo</th><th>Prob. predicha</th><th>Resultado</th><th>Rendimiento</th><th>Anticipación</th></tr></thead>
        <tbody>${rows.length ? rows.map((d) => `<tr>
          <td>${d.date}</td><td>${d.top_symbol || "--"}</td>
          <td>${d.predicted_probability_pct != null ? fmtNum(d.predicted_probability_pct) + "%" : "--"}</td>
          <td>${d.result_category || "sin calificar"}</td>
          <td>${d.result_pct != null ? fmtPct(d.result_pct) : "--"}</td>
          <td>${d.anticipation_minutes != null ? Math.round(d.anticipation_minutes) + " min" : "--"}</td>
        </tr>`).join("") : '<tr><td colspan="6" class="empty-state small">Sin días sellados todavía.</td></tr>'}</tbody>
      </table></div>
    </div>`;
}

function initPredictionJournalView() {
  fetchPredictionJournal();
  setInterval(fetchPredictionJournal, UNIVERSO_POLL_MS);
}

/* ============================================================
 * EXIT JOURNAL -- panel existente, reconectado.
 * Fuente: GET /api/exit-journal (sin cambios de backend).
 * ============================================================ */

async function fetchExitJournal() {
  try {
    const res = await fetch("/api/exit-journal");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    renderExitJournal(data.summaries || []);
  } catch (err) {
    console.error("fetchExitJournal:", err);
  }
}

function renderExitJournal(summaries) {
  const el = document.getElementById("exit-journal-body");
  if (!el) return;
  el.innerHTML = `<div class="table-scroll"><table class="simple-table">
    <thead><tr><th>Símbolo</th><th>Fecha</th><th>Detección</th><th>Entrada (sellado)</th><th>Máximo</th><th>Rendimiento final</th><th>Muestras</th></tr></thead>
    <tbody>${summaries.length ? summaries.map((r) => `<tr>
      <td>${r.symbol}</td><td>${r.date}</td>
      <td>${fmtTimeSimple(r.detected_at)}</td><td>${fmtTimeSimple(r.entry_at)}</td>
      <td>${r.peak_at ? `${fmtTimeSimple(r.peak_at)} (${fmtPct(r.peak_return_pct)})` : "--"}</td>
      <td>${r.final_return_pct != null ? fmtPct(r.final_return_pct) : "--"}</td>
      <td>${r.sample_count ?? "--"}</td>
    </tr>`).join("") : '<tr><td colspan="7" class="empty-state small">Sin resúmenes todavía.</td></tr>'}</tbody>
  </table></div>`;
}

function initExitJournalView() {
  fetchExitJournal();
  setInterval(fetchExitJournal, UNIVERSO_POLL_MS);
}

/* ============================================================
 * MARCADOR HISTÓRICO -- panel existente, reconectado (versión
 * simplificada: calidad + bandas acumulativas + últimos eventos; el
 * detalle de grupos A/B/C/D y discriminación sigue disponible en el
 * propio /api/explosion-history para quien lo consulte directo).
 * ============================================================ */

async function fetchExplosionHistory() {
  try {
    const res = await fetch("/api/explosion-history");
    if (!res.ok) throw new Error("HTTP " + res.status);
    renderExplosionHistory(await res.json());
  } catch (err) {
    console.error("fetchExplosionHistory:", err);
  }
}

function renderExplosionHistory(data) {
  const calEl = document.getElementById("marcador-calidad");
  const bandEl = document.getElementById("marcador-bandas");
  const listEl = document.getElementById("marcador-lista");
  if (!calEl || !bandEl || !listEl) return;
  const cal = (data.por_banda && data.por_banda.calidad) || {};
  calEl.innerHTML =
    statCard("🔥", "Explosiones (≥30%)", cal.eventos_incluidos, "no artefactos") +
    statCard("✅", "Limpias", cal.limpias_start_observado, "start observado") +
    statCard("⏭", "Pre-iniciadas", cal.pre_iniciadas) +
    statCard("🚫", "Artefactos excluidos", cal.artefactos_excluidos);

  const bandas = (data.por_banda && data.por_banda.por_banda_acumulativa) || {};
  bandEl.innerHTML = ["30", "50", "100", "150", "200"].map((b) => {
    const d = bandas[b];
    return statCard("📈", `≥ +${b}%`, d && d.n ? d.n : "0", d && d.n ? `máx ${d.max_absoluto_pct}%` : "");
  }).join("");

  const eventos = (data.eventos || []).slice(0, 30);
  listEl.innerHTML = eventos.length ? `<div class="table-scroll"><table class="simple-table">
    <thead><tr><th>Símbolo</th><th>Día</th><th>Cal.</th><th>Máx</th><th>Duración</th></tr></thead>
    <tbody>${eventos.map((e) => `<tr>
      <td>${e.symbol}</td><td>${e.date}</td>
      <td>${e.quality === "limpia" ? "✅" : e.quality === "pre_iniciada" ? "⏭" : "?"}</td>
      <td>+${e.max_return_pct}%</td>
      <td>${e.duracion_movimiento_min != null ? e.duracion_movimiento_min + " min" : "--"}</td>
    </tr>`).join("")}</tbody>
  </table></div>` : `<div class="empty-state small">Sin explosiones ≥30% en el histórico disponible.</div>`;
}

function initMarcadorHistoricoView() {
  fetchExplosionHistory();
  setInterval(fetchExplosionHistory, UNIVERSO_POLL_MS);
}

/* ============================================================
 * ESTUDIO HISTÓRICO -- panel existente, reconectado.
 * Fuente: GET /api/market-study (sin cambios de backend).
 * ============================================================ */

async function fetchMarketStudy() {
  try {
    const res = await fetch("/api/market-study");
    if (!res.ok) throw new Error("HTTP " + res.status);
    renderMarketStudy(await res.json());
  } catch (err) {
    console.error("fetchMarketStudy:", err);
  }
}

function renderMarketStudy(data) {
  const statusEl = document.getElementById("estudio-status");
  const listEl = document.getElementById("estudio-lista");
  if (!statusEl || !listEl) return;
  const s = data.status || {};
  statusEl.innerHTML =
    statCard("⚙️", "Estado", s.state || "IDLE") +
    statCard("📚", "Procesados", s.procesados, s.universe_total ? `de ${s.universe_total}` : "") +
    statCard("📈", "Progreso", s.progreso_pct != null ? `${s.progreso_pct}%` : "--") +
    statCard("🔥", "Explosiones totales", s.explosiones_totales) +
    statCard("🤝", "En Racional", s.en_racional) +
    statCard("🌎", "Fuera de Racional", s.fuera_de_racional);

  const top = (data.top_explosions || []).slice(0, 25);
  listEl.innerHTML = top.length ? `<div class="table-scroll"><table class="simple-table">
    <thead><tr><th>Símbolo</th><th>Nombre</th><th>Fecha</th><th>Máx. intradía</th><th>Banda</th><th>Racional</th></tr></thead>
    <tbody>${top.map((r) => `<tr>
      <td>${r.ticker}</td><td>${r.name || "--"}</td><td>${r.date}</td>
      <td>${r.max_intraday_pct != null ? "+" + r.max_intraday_pct + "%" : "--"}</td>
      <td>${r.band || "--"}</td><td>${r.available_in_racional ? "Sí" : "No"}</td>
    </tr>`).join("")}</tbody>
  </table></div>` : `<div class="empty-state small">Sin explosiones estudiadas todavía.</div>`;
}

function initEstudioHistoricoView() {
  fetchMarketStudy();
  setInterval(fetchMarketStudy, UNIVERSO_POLL_MS);
}

/* ============================================================
 * MISSION CONTROL -- panel existente, reconectado.
 * Fuente: GET /api/mission-control (sin cambios de backend).
 * ============================================================ */

async function fetchMissionControl() {
  try {
    const res = await fetch("/api/mission-control");
    if (!res.ok) throw new Error("HTTP " + res.status);
    renderMissionControl(await res.json());
  } catch (err) {
    console.error("fetchMissionControl:", err);
  }
}

function renderMissionControl(data) {
  const histEl = document.getElementById("mission-control-market-state");
  const procEl = document.getElementById("mission-control-procesos");
  if (!histEl || !procEl) return;

  const hist = (data.market_state_history || []).slice(0, 20);
  histEl.innerHTML = hist.length ? `<div class="table-scroll"><table class="simple-table">
    <thead><tr><th>Hora del cambio</th><th>Estado nuevo</th><th>Estado anterior</th></tr></thead>
    <tbody>${hist.map((h) => `<tr><td>${fmtTimeSimple(h.timestamp)}</td><td>${h.market_state || "--"}</td><td>${h.previous_market_state || "-- (primer estado)"}</td></tr>`).join("")}</tbody>
  </table></div>` : `<div class="empty-state small">Sin cambios de sesión detectados todavía.</div>`;

  const procs = data.processes || [];
  procEl.innerHTML = procs.length ? `<div class="table-scroll"><table class="simple-table">
    <thead><tr><th>Proceso</th><th>Estado</th><th>Último latido</th><th>Progreso</th></tr></thead>
    <tbody>${procs.map((r) => {
      const p = r.progress || {};
      return `<tr><td>${r.process_type || ""} -- ${r.label || ""}</td><td>${r.state || "--"}</td><td>${fmtTimeSimple(r.last_heartbeat)}</td><td>${p.total ? `${p.done ?? 0} / ${p.total} ${p.unit || ""}` : "--"}</td></tr>`;
    }).join("")}</tbody>
  </table></div>` : `<div class="empty-state small">Sin procesos con heartbeat activo.</div>`;
}

function initMissionControlView() {
  fetchMissionControl();
  setInterval(fetchMissionControl, UNIVERSO_POLL_MS);
}

function fmtTimeSimple(iso) {
  if (!iso) return "--";
  try {
    return new Date(iso).toLocaleString("es", { hour: "2-digit", minute: "2-digit", day: "2-digit", month: "2-digit" });
  } catch (e) {
    return iso;
  }
}

/* ============================================================
 * SIDEBAR -- navegación tipo SPA (2026-09-07, reestructuración
 * autorizada explícitamente). `activateView()` solo muestra/oculta
 * secciones -- Oportunidades/Aprendizaje/Universo/Mercado/Universo Yahoo
 * siguen exactamente igual que en Cabina 2.0 (arrancan y sondean desde
 * `init()`, sin importar la vista activa -- "mantener el polling vivo").
 * Los 6 paneles reconectados (Learning completo, Prediction Journal,
 * Exit Journal, Marcador Histórico, Estudio Histórico, Mission Control)
 * son de carga PEREZOSA: su fetch + su propio setInterval arrancan la
 * PRIMERA vez que se abre esa sección -- `_initializedViews` (un Set)
 * garantiza que esto ocurra una única vez por sección durante toda la
 * sesión, sin importar cuántas veces se vuelva a esa sección -- nunca se
 * duplica un timer ni un listener. */
function initHistoricoView() {
  initMarcadorHistoricoView();
  initEstudioHistoricoView();
}

const LAZY_VIEW_INIT = {
  "radar-ascenso": initRadarAscenso,
  "learning": initLearningView,
  "prediction-journal": initPredictionJournalView,
  "exit-journal": initExitJournalView,
  "historico": initHistoricoView,
  "mission-control": initMissionControlView,
};
const _initializedViews = new Set();

function activateView(viewId) {
  document.querySelectorAll(".view").forEach((el) => el.classList.remove("active"));
  document.querySelectorAll(".nav-item").forEach((el) => el.classList.remove("active"));
  const viewEl = document.getElementById(`view-${viewId}`);
  const navEl = document.querySelector(`.nav-item[data-view="${viewId}"]`);
  if (viewEl) viewEl.classList.add("active");
  if (navEl) navEl.classList.add("active");
  const titleEl = document.getElementById("topbar-view-title");
  if (titleEl && navEl) titleEl.textContent = navEl.textContent.trim();

  if (!_initializedViews.has(viewId)) {
    _initializedViews.add(viewId);
    const initFn = LAZY_VIEW_INIT[viewId];
    if (initFn) initFn();
  }
}

function setupSidebar() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => activateView(btn.dataset.view));
  });
}

/* Tabs internos de "Histórico" (2026-09-07) -- puramente de presentación:
 * alternan qué bloque se ve, nunca vuelven a pedir datos (ambos ya se
 * cargaron una vez al abrir "Histórico", ver initHistoricoView()). */
function setupHistoricoTabs() {
  document.querySelectorAll(".historico-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tabId = btn.dataset.historicoTab;
      document.querySelectorAll(".historico-tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".historico-tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      const panel = document.getElementById(`historico-tab-${tabId}`);
      if (panel) panel.classList.add("active");
    });
  });
}

/* ============================================================
 * CAPACITY MONITOR (2026-09-07, movido al sidebar el mismo día -- marcador
 * PERMANENTE, visible en cualquier vista, no solo Inicio). Sigue sin ser
 * una sección propia -- Mission Control sigue sin reintroducirse. Fuente:
 * GET /api/capacidad-resumen (público, sin token -- Cabina nunca maneja
 * ATLAS_ADMIN_TOKEN). Polling deliberadamente lento (10 min): la
 * capacidad del disco cambia despacio, no hace falta pedirla seguido.
 * Umbrales OK/WARNING/CRITICAL: NUNCA se calculan acá -- vienen ya
 * resueltos en `data.status` desde `capacity_monitor.py`.
 * ============================================================ */

function _fmtGB(bytes) {
  if (bytes == null) return "--";
  return (bytes / (1024 * 1024 * 1024)).toFixed(2) + " GB";
}

function renderCapacidadSinDatos() {
  const el = document.getElementById("capacity-widget");
  if (!el) return;
  el.classList.add("sin-datos");
  el.textContent = "Capacidad: sin datos";
}

async function fetchCapacidad() {
  try {
    const res = await fetch("/api/capacidad-resumen");
    if (!res.ok) throw new Error("HTTP " + res.status);
    renderCapacidad(await res.json());
  } catch (err) {
    console.error("fetchCapacidad:", err);
    renderCapacidadSinDatos();
  }
}

function renderCapacidad(data) {
  const el = document.getElementById("capacity-widget");
  if (!el) return;
  el.classList.remove("sin-datos");
  const pct = data.used_pct;
  const statusClass = "status-" + (data.status || "ok").toLowerCase();
  const barPct = pct != null ? Math.min(100, Math.max(0, pct)) : 0;

  // FIX 2026-09-18 (autorizado explícitamente -- "corrígelo"): antes se
  // anteponía un "+" fijo sin revisar el signo real de mb_per_day -- con
  // una tasa negativa (el disco achicándose, ej. tras una limpieza grande)
  // se mostraba igual como si estuviera creciendo rápido. Ahora se
  // respeta el signo real, y el caso negativo se aclara con una palabra
  // (nunca solo un "-" fácil de pasar por alto).
  let crecimientoTxt = "calculando...";
  if (data.growth && data.growth.history_status === "ok" && data.growth.mb_per_day != null) {
    const mbPerDay = data.growth.mb_per_day;
    const abs = Math.abs(mbPerDay);
    crecimientoTxt = mbPerDay >= 0 ? `+${abs} MB/día` : `-${abs} MB/día (achicándose)`;
  }

  const proj = data.projection || {};
  const proyeccionTxt = proj.days_to_80_pct != null
    ? `${proj.days_to_80_pct} días al 80%`
    : "disponible cuando exista histórico suficiente";

  el.innerHTML = `
    <div class="cw-head">
      <span class="cw-title">Capacidad Atlas</span>
      <span class="cw-pct ${statusClass}">${pct != null ? pct + "%" : "--"}</span>
    </div>
    <div class="capacity-bar"><div class="capacity-bar-fill ${statusClass}" style="width:${barPct}%"></div></div>
    <div class="cw-detail">
      <span>${_fmtGB(data.used_bytes)} / ${_fmtGB(data.total_bytes)}</span>
      <span class="dim">Libre: ${_fmtGB(data.free_bytes)}</span>
      <span class="dim">Crecimiento: ${crecimientoTxt}</span>
      <span class="dim">Proyección: ${proyeccionTxt}</span>
    </div>`;
}

/* ============================================================
 * PATRÓN HORARIO DEL MÁXIMO REAL (2026-09-17, pedido explícito --
 * "a que hora es el precio mas alto de las acciones"). Fuente:
 * GET /api/radar-patron-horario-maximos -- histograma real, cacheado en
 * el backend (TTL 6h), sobre todo el histórico de casos confiables ya
 * cerrados. La hora que devuelve el backend es SIEMPRE ET (hora del
 * mercado, America/New_York) -- acá se convierte a la hora LOCAL del
 * navegador de quien mira la pantalla (nunca hardcodeada a un país
 * puntual), usando Intl para resolver el offset real de HOY (EDT/EST se
 * resuelven solos, sin asumir un desfasaje fijo).
 * ============================================================ */

function _offsetHorasEasternHoy() {
  // Offset real (en horas) entre UTC y America/New_York para HOY --
  // resuelto vía Intl, nunca hardcodeado (así EDT/EST se ajustan solos).
  const ahora = new Date();
  const refUTC = new Date(Date.UTC(ahora.getUTCFullYear(), ahora.getUTCMonth(), ahora.getUTCDate(), 12, 0, 0));
  const partes = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York", hour12: false, hour: "2-digit",
  }).formatToParts(refUTC);
  const horaEnNY = parseInt(partes.find((p) => p.type === "hour").value, 10);
  return 12 - horaEnNY; // ET = UTC - offset
}

function _rangoHoraLocalDesdeET(horaEt) {
  const ahora = new Date();
  const offset = _offsetHorasEasternHoy();
  const inicioUTC = new Date(Date.UTC(
    ahora.getUTCFullYear(), ahora.getUTCMonth(), ahora.getUTCDate(), horaEt + offset, 0, 0,
  ));
  const finUTC = new Date(inicioUTC.getTime() + 60 * 60 * 1000);
  const fmt = { hour: "2-digit", minute: "2-digit" };
  return `${inicioUTC.toLocaleTimeString([], fmt)}–${finUTC.toLocaleTimeString([], fmt)}`;
}

async function fetchPatronHorario() {
  try {
    const res = await fetch("/api/radar-patron-horario-maximos");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    renderPatronHorario(data);
  } catch (err) {
    console.error("fetchPatronHorario:", err);
  }
}

function renderPatronHorario(data) {
  const el = document.getElementById("patron-horario-banner");
  if (!el) return;
  if (!data || data.hora_pico_et == null || !data.n_casos) {
    el.innerHTML = "";
    return;
  }
  const rangoLocal = _rangoHoraLocalDesdeET(data.hora_pico_et);
  el.innerHTML = `
    <div class="patron-horario-banner">
      <span class="icon">📊</span>
      <span>Los máximos reales tienden a concentrarse cerca de la apertura --
        <strong>${data.pct_pico_et}%</strong> ocurrieron entre <strong>${rangoLocal}</strong> (tu hora local),
        sobre ${data.n_casos.toLocaleString()} casos históricos confiables.</span>
    </div>`;
}

/* ---------------- arranque ---------------- */

// 2026-09-29, autorizado explícitamente -- bajado de 30s a 8s para poder
// ver "cambio desde detección" moverse casi en vivo, tarjeta por tarjeta.
// APRENDIZAJE_POLL_MS queda separada a propósito: ese chip no tiene motivo
// para refrescarse tan seguido, se mantiene en el intervalo anterior.
const OPORTUNIDADES_POLL_MS = 8000;
const APRENDIZAJE_POLL_MS = 30000;
const UNIVERSO_POLL_MS = 60000;
const CAPACITY_POLL_MS = 600000; // 10 min -- la capacidad cambia despacio
const PATRON_HORARIO_POLL_MS = 600000; // 10 min -- cambia muy despacio (TTL backend 6h)

// Modo solo Mercado (2026-12-07, pedido explícito: "quiero que quede andando
// la sección mercado nomás", para bajar el costo de Railway): el menú muestra
// solo Mercado y la Cabina consulta únicamente /api/mercado y la capacidad.
// Para volver a la Cabina completa, poner false.
const CABINA_SOLO_MERCADO = true;

function initSoloMercado() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    if (!["mercado", "radar-ascenso", "mercado-2", "mercado-micro", "mercado-estables", "mercado-perdedoras"].includes(btn.dataset.view)) btn.style.display = "none";
  });
  setupSidebar();
  activateView("mercado");
  startMercadoPolling();
  const m2Search = document.getElementById("mercado2-search");
  if (m2Search) {
    m2Search.addEventListener("input", () => {
      _mercado2Search = m2Search.value;
      renderMercado2();
    });
  }
  const microSearch = document.getElementById("mercado-micro-search");
  if (microSearch) {
    microSearch.addEventListener("input", () => {
      _mercadoMicroSearch = microSearch.value;
      renderMercadoMicro();
    });
  }
  fetchCapacidad();
  setInterval(fetchCapacidad, CAPACITY_POLL_MS);
}

function init() {
  if (CABINA_SOLO_MERCADO) {
    initSoloMercado();
    return;
  }
  setupSidebar();
  setupHistoricoTabs();
  activateView("inicio");

  fetchOportunidades();
  fetchAprendizaje();
  fetchUniverso();
  startMercadoPolling();
  startEtfsNormalesPolling();
  startMicrocapPolling();
  startVolumenPolling();
  startHorarioExtendidoPolling();
  initUniversoYahoo();
  fetchCapacidad();
  fetchPatronHorario();

  setInterval(fetchOportunidades, OPORTUNIDADES_POLL_MS);
  setInterval(fetchAprendizaje, APRENDIZAJE_POLL_MS);
  setInterval(fetchUniverso, UNIVERSO_POLL_MS);
  setInterval(fetchCapacidad, CAPACITY_POLL_MS);
  setInterval(fetchPatronHorario, PATRON_HORARIO_POLL_MS);
}

document.addEventListener("DOMContentLoaded", init);
