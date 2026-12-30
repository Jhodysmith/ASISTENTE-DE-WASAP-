// Exámenes Vet para celular: la sirve el asistente principal en la red Wi-Fi de la clínica (mismo origen).
"use strict";

const TIPOS = ["Prequirúrgico", "Coprológico", "Ecografía", "Hemograma", "Química sanguínea", "Citología",
  "Patología", "Otro"];
const ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789";
const HORAS_LABORATORIO = 7;  // "Aún no se lo lleva el laboratorio": aviso a las 7 horas; al otro día, prioritario
let pestana = "hoy";
let tipoElegido = "";
const $ = (id) => document.getElementById(id);

const guardado = {
  leer(k, d = "") { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  poner(k, v) { try { localStorage.setItem(k, v); } catch { /* sin almacenamiento: dura mientras esté abierta */ } },
  quitar(k) { try { localStorage.removeItem(k); } catch { /* idem */ } },
};

const params = new URLSearchParams(location.search);

let codigo = guardado.leer("codigo");
let nombre = guardado.leer("nombre");
let examenes = {};
try { examenes = JSON.parse(guardado.leer("examenes", "{}")); } catch { examenes = {}; }
let version = 0;
let conocidos = null;
let alertaAbierta = false;

// ---------------------------------------------------------------- utilidades
const normalizar = (t) => (t || "").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "");
const diasParaRecordar = (examen) => (/citolog|patolog|biops|histopat/.test(normalizar(examen)) ? 10 : 1);
const DIAS_MIN = 1, DIAS_MAX = 10;  // tiempo que se puede elegir para recordar la lectura
const diasExamen = (e) => (e.dias_recordar >= DIAS_MIN && e.dias_recordar <= DIAS_MAX ? e.dias_recordar : diasParaRecordar(e.examen || ""));
let diasForm = 1, diasElegidos = false;
const hoyISO = () => { const d = new Date(); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 10); };
function sumarDias(iso, n) { const d = new Date(iso + "T12:00:00"); d.setDate(d.getDate() + n); return d.toISOString().slice(0, 10); }
function fechaCorta(iso) {
  if (!iso) return "";
  const hoy = hoyISO();
  if (iso === hoy) return "hoy";
  if (iso === sumarDias(hoy, 1)) return "mañana";
  if (iso === sumarDias(hoy, -1)) return "ayer";
  const [a, m, d] = iso.split("-"); return `${d}/${m}`;
}
const fechaLarga = (iso) => { if (!iso) return ""; const [a, m, d] = iso.split("-"); return `${d}/${m}/${a}`; };
function limpiarCodigo(c) {
  const s = (c || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
  return s.length === 8 && [...s].every((x) => ALFABETO.includes(x)) ? `${s.slice(0, 4)}-${s.slice(4)}` : "";
}
const esc = (t) => String(t ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// ---------------------------------------------------------------- red
async function pedir(metodo, ruta, datos, espera = 10000) {
  const control = new AbortController();
  const reloj = setTimeout(() => control.abort(), espera);
  try {
    const r = await fetch(ruta, {
      method: metodo, signal: control.signal, cache: "no-store",
      headers: { "Content-Type": "application/json", "X-Codigo": codigo },
      body: datos === undefined ? undefined : JSON.stringify(datos),
    });
    if (r.status === 403) throw new Error("El código no coincide con el del asistente.");
    if (r.status === 429) throw new Error("Demasiados intentos con códigos equivocados: espere 15 minutos.");
    if (!r.ok) throw new Error(`Error ${r.status}`);
    return await r.json();
  } finally {
    clearTimeout(reloj);
  }
}

const sinRecoger = (e) => !!e.sin_recoger && e.estado !== "leido";
const urgente = (e) => !!e.urgente && e.estado !== "leido";
const prioritario = (e) => sinRecoger(e) && (e.sin_recoger_desde || hoyISO()) < hoyISO();
const HORA_RECORDAR = 9;  // los exámenes programados aparecen a las 9 a. m. del día que les toca
const tocaHoy = (e) => e.estado !== "leido" && (urgente(e) && !sinRecoger(e) ? true : sinRecoger(e)
  ? Date.now() >= (e.aviso_laboratorio || 0) || prioritario(e)
  : (e.recordar || "") < hoyISO() || ((e.recordar || "") === hoyISO() && (e.origen === "whatsapp" || new Date().getHours() >= HORA_RECORDAR)));
const porLeerHoy = () => Object.entries(examenes).filter(([, e]) => tocaHoy(e))
  .sort((a, b) => urgente(b[1]) - urgente(a[1]) || prioritario(b[1]) - prioritario(a[1]) || (a[1].recordar || "").localeCompare(b[1].recordar || "")
    || (a[1].creado || 0) - (b[1].creado || 0));
const proximos = () => Object.entries(examenes).filter(([, e]) => e.estado !== "leido" && !tocaHoy(e))
  .sort((a, b) => sinRecoger(b[1]) - sinRecoger(a[1]) || (a[1].recordar || "").localeCompare(b[1].recordar || ""));
// Historial de leídos: se borra todos los días a las 9 a. m.
function corteHistorial() {
  const c = new Date(); c.setHours(9, 0, 0, 0);
  if (Date.now() < c.getTime()) c.setDate(c.getDate() - 1);
  return c.getTime();
}
const leidos = () => Object.entries(examenes).filter(([, e]) => e.estado === "leido" && (e.leido_en || 0) >= corteHistorial())
  .sort((a, b) => (b[1].leido_en || 0) - (a[1].leido_en || 0));
function horaCorta(ms) {
  if (!ms) return "";
  const d = new Date(ms);
  const h = d.toLocaleTimeString("es-CO", { hour: "numeric", minute: "2-digit" });
  const iso = new Date(ms - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  return iso === hoyISO() ? h : `${fechaCorta(iso)} ${h}`;
}
function colorExamen(examen) {
  const n = normalizar(examen);
  if (n.includes("ecograf")) return "var(--violeta)";
  if (diasParaRecordar(examen) === 10) return "var(--ambar)";
  if (/lectura|informe|resultado/.test(n)) return "var(--acento)";
  return "var(--teal)";
}

// Espera larga: el asistente responde apenas hay un cambio (o a los 25 s), y se vuelve a preguntar enseguida.
let escuchando = false;
async function escuchar() {
  if (escuchando) return;
  escuchando = true;
  while (codigo) {
    try {
      const r = await pedir("GET", `/api/estado?desde=${version}`, undefined, 35000);
      ponerEstado("● Conectado al asistente · código " + codigo, "var(--verde)");
      if (r.version !== version) { version = r.version; recibir(r.examenes || {}); }
    } catch (e) {
      ponerEstado("● " + (e.message.includes("código") ? e.message : "Sin conexión con el asistente — ¿mismo Wi-Fi?"), "var(--ambar)");
      await new Promise((ok) => setTimeout(ok, 5000));
    }
  }
  escuchando = false;
}
const consultar = () => { version = 0; escuchar(); };

function recibir(lista) {
  const nuevos = conocidos === null ? [] : Object.keys(lista).filter((k) => !conocidos.has(k));
  conocidos = new Set(Object.keys(lista));
  examenes = lista;
  guardado.poner("examenes", JSON.stringify(lista));
  for (const k of nuevos) {
    const e = lista[k];
    if (e.creado_por !== nombre && e.estado !== "leido") {
      if (urgente(e)) notificar("🚨 Examen URGENTE", `${e.paciente} — ${e.examen}\nregistró ${e.creado_por || ""}`, "var(--urgente)");
      else if (e.origen === "whatsapp") notificar("📱 Solicitud por WhatsApp", `${e.paciente} — ${e.examen}\nPropietario ${e.propietario || ""}`, "var(--rojo)");
      else if (sinRecoger(e)) notificar("⏳ Muestra sin recoger", `${e.paciente} — ${e.examen}\nSe recordará ${horaCorta(e.aviso_laboratorio)}`, "var(--naranja)");
      else notificar("🧪 Nuevo examen pendiente", `${e.paciente} — ${e.examen}\nSe recordará ${fechaCorta(e.recordar)}`);
    }
  }
  pintar();
}

// ---------------------------------------------------------------- avisos en pantalla (sin internet no hay notificaciones del sistema)
let avisadosHoy = guardado.leer("avisados_" + hoyISO());
function notificar(titulo, cuerpo, color) {
  const caja = document.createElement("div");
  caja.className = "aviso";
  if (color) caja.style.setProperty("--k", color);
  caja.innerHTML = `<b>${esc(titulo)}</b><br>${esc(cuerpo).replace(/\n/g, "<br>")}`;
  caja.onclick = () => caja.remove();
  document.body.appendChild(caja);
  if (navigator.vibrate) navigator.vibrate([200, 100, 200]);
  setTimeout(() => caja.remove(), 9000);
}
function revisarPermiso() {}

// ---------------------------------------------------------------- interfaz
function ponerEstado(texto, color) { const el = $("estado"); el.textContent = texto; el.style.color = color; }

function tarjeta(k, e, modo) {
  const rojo = urgente(e), prio = prioritario(e), sin = sinRecoger(e);
  const color = rojo ? "var(--urgente)" : prio ? "var(--prioridad)" : sin ? "var(--naranja)" : colorExamen(e.examen);
  const chips = [];
  if (rojo) chips.push(["🚨 URGENTE", "var(--urgente)"]);
  if (prio) chips.push(["⚠ PRIORITARIO", "var(--prioridad)"]);
  chips.push([e.examen, colorExamen(e.examen)]);
  if (sin && !prio && !rojo) chips.push(["Sin recoger", "var(--naranja)"]);
  else if (!sin && e.origen === "whatsapp") chips.push(["📱 WhatsApp", "var(--acento)"]);
  const lineas = [];
  if (modo === "leido") {
    lineas.push(`✔ Leído por ${esc(e.leido_por)}` + (e.propietario ? " · " + esc(e.propietario) : ""));
  } else {
    if (e.propietario) lineas.push("Propietario: " + esc(e.propietario));
    if (sin) lineas.push(`⏳ El laboratorio aún no se lo lleva · recordatorio ${Date.now() >= (e.aviso_laboratorio || 0) ? "ya" : horaCorta(e.aviso_laboratorio)}`);
    else if (e.origen === "whatsapp") lineas.push("📱 Pedido por el cliente por WhatsApp");
    else lineas.push(`Muestra del ${fechaLarga(e.fecha_muestra)} · registró ${esc(e.creado_por)}`);
    if (e.nota) lineas.push("Nota: " + esc(e.nota));
    if (modo === "hoy" && !sin) {
      const dias = Math.round((new Date(hoyISO()) - new Date(e.recordar)) / 86400000);
      if (dias > 0) lineas.push(`⚠ Pendiente desde hace ${dias} día${dias === 1 ? "" : "s"}`);
    } else if (modo === "proximo" && !sin) {
      lineas.push(`🔔 Se recordará ${fechaCorta(e.recordar)} (${fechaLarga(e.recordar)})`);
    }
  }
  const botones = [];
  if (modo !== "leido") {
    botones.push(`<button class="btn-leido" data-leido="${esc(k)}">✔ Leído</button>`);
    botones.push(sin ? `<button class="btn-recogido" data-recogido="${esc(k)}">🚚 Ya lo recogió</button>`
      : `<button class="btn-recogido" data-sinrecoger="${esc(k)}">⏳ Lab. aún no lo lleva</button>`);
    botones.push(`<button class="btn-quitar" data-quitar="${esc(k)}">🗑 Quitar</button>`);
  }
  const inicial = esc((e.paciente || "?").trim().slice(0, 1).toUpperCase() || "?");
  return `<div class="tarjeta${rojo ? " urgente" : prio ? " prioritario" : ""}" style="--c:${color}"><div class="avatar">${inicial}</div>
    <div class="info"><div class="paciente">${esc(e.paciente)}</div>
    <div class="chips">${chips.map(([t, c]) => `<span class="chip" style="--k:${c}">${esc(t)}</span>`).join("")}</div>
    <div class="detalle">${lineas.join("<br>")}</div></div>
    ${botones.length ? `<div class="botones">${botones.join("")}</div>` : ""}</div>`;
}

const vacio = (icono, texto) => `<div class="vacio"><div>${icono}</div>${texto}</div>`;

function pintar() {
  const hoy = porLeerHoy(), despues = proximos(), listos = leidos();
  const sin = Object.values(examenes).filter(sinRecoger).length;
  const cifra = (id, n, color) => { $(id).textContent = n; $(id).style.color = n ? color : "var(--suave)"; };
  cifra("n-hoy", hoy.length, "var(--rojo)"); cifra("n-camino", despues.length, "var(--acento)"); cifra("n-lab", sin, "var(--naranja)");
  document.querySelectorAll(".pestanas button").forEach((b) => b.classList.toggle("activa", b.dataset.pestana === pestana));
  let html;
  if (pestana === "hoy") html = hoy.length ? hoy.map(([k, e]) => tarjeta(k, e, "hoy")).join("") : vacio("✨", "Nada por leer hoy");
  else if (pestana === "camino") html = despues.length ? despues.map(([k, e]) => tarjeta(k, e, "proximo")).join("") : vacio("📭", "Sin resultados en camino");
  else html = listos.length ? listos.map(([k, e]) => tarjeta(k, e, "leido")).join("") : vacio("🗂", "Aún no hay exámenes leídos");
  $("lista").innerHTML = html;
  pintarAlerta(hoy);
}

function pintarAlerta(hoy) {
  const alerta = $("alerta");
  if (!hoy.length) { alerta.classList.add("oculto"); document.body.classList.remove("con-alerta"); alertaAbierta = false; return; }
  const n = hoy.length, urgentes = hoy.filter(([, e]) => prioritario(e)).length, rojos = hoy.filter(([, e]) => urgente(e)).length;
  $("alerta-titulo").textContent = `🔔 ${n} ${n === 1 ? "examen" : "exámenes"} por atender hoy` + (rojos ? ` · 🚨 ${rojos}` : "") + (urgentes ? ` · ⚠ ${urgentes}` : "");
  $("alerta-sub").textContent = alertaAbierta ? "Marque cada examen cuando lo reporte. La alerta se quita al reportarlos todos."
    : "Toque aquí para ver los exámenes y marcar los reportados ▾";
  $("alerta-urgentes").textContent = [rojos ? `🚨 ${rojos} urgente${rojos === 1 ? "" : "s"}` : "", urgentes ? `⚠ ${urgentes} prioritario${urgentes === 1 ? "" : "s"}` : ""].filter(Boolean).join("   ");
  $("alerta-lista").innerHTML = alertaAbierta ? hoy.map(([k, e]) => tarjeta(k, e, "hoy")).join("") : "";
  alerta.classList.remove("oculto");
  alerta.classList.toggle("abierta", alertaAbierta);
  document.body.classList.add("con-alerta");
  const clave = hoyISO() + ":" + hoy.map(([k]) => k).join(",");
  if (avisadosHoy !== clave) {  // una notificación por cada cambio de la lista del día
    avisadosHoy = clave; guardado.poner("avisados_" + hoyISO(), clave);
    if (navigator.vibrate) navigator.vibrate([200, 100, 200]);
  }
}

async function marcarRecogido(k) {
  if (!examenes[k]) return;
  examenes[k] = { ...examenes[k], sin_recoger: false, recordar: sumarDias(hoyISO(), diasExamen(examenes[k])) };
  pintar();
  try {
    await pedir("POST", "/api/recogido", { id: k, autor: nombre });
  } catch (e) {
    alert("No se pudo guardar: " + e.message);
  }
  consultar(true);
}

async function marcarSinRecoger(k) {
  if (!examenes[k]) return;
  const hoy = hoyISO();
  examenes[k] = { ...examenes[k], sin_recoger: true, sin_recoger_desde: hoy, aviso_laboratorio: Date.now() + HORAS_LABORATORIO * 3600000 };
  pintar();
  notificar("⏳ Muestra sin recoger", `Se le recordará en ${HORAS_LABORATORIO} horas. Si sigue sin reportarse, mañana sale como ⚠ PRIORITARIO.`, "var(--naranja)");
  try {
    await pedir("POST", "/api/sin_recoger", { id: k, autor: nombre });
  } catch (e) {
    alert("No se pudo guardar: " + e.message);
  }
  consultar(true);
}

async function quitar(k) {
  const e = examenes[k];
  if (!e || !confirm(`¿Quitar ${e.paciente} — ${e.examen}?\n\nSe quita para todos los doctores.`)) return;
  delete examenes[k];
  pintar();
  try {
    await pedir("POST", "/api/borrar", { id: k, autor: nombre });
  } catch (err) {
    alert("No se pudo quitar: " + err.message);
  }
  consultar(true);
}

async function marcarLeido(k) {
  if (!examenes[k]) return;
  examenes[k] = { ...examenes[k], estado: "leido", leido_por: nombre, leido_en: Date.now() };
  pintar();
  try {
    await pedir("POST", "/api/leido", { id: k, autor: nombre });
  } catch (e) {
    alert("No se pudo marcar como leído: " + e.message);
  }
  consultar(true);
}

// ---------------------------------------------------------------- formulario
function abrirFormulario(ecografia) {
  $("hoja-titulo").textContent = ecografia ? "🔍 Reporte de ecografía" : "🧪 Nuevo examen pendiente";
  $("hoja").querySelector(".cab").style.setProperty("--c", ecografia ? "var(--violeta)" : "var(--acento)");
  for (const id of ["f-paciente", "f-propietario", "f-nota", "f-otro"]) $(id).value = "";
  $("f-urgente").checked = false;
  $("f-fecha").value = hoyISO();
  diasElegidos = false;
  $("f-error").textContent = "";
  elegirTipo(ecografia ? "Ecografía" : "");
  $("hoja").classList.remove("oculto");
  $("f-paciente").focus();
}
function elegirTipo(t) {
  tipoElegido = t;
  $("tipos").innerHTML = TIPOS.map((x) => `<button type="button" data-tipo="${x}" class="${x === t ? "activo" : ""}" style="--k:${colorExamen(x)}">${x}</button>`).join("");
  $("f-otro").classList.toggle("oculto", t !== "Otro");
  if (t === "Otro") $("f-otro").focus();
  avisoRecordar();
}
const examenFormulario = () => (tipoElegido === "Otro" ? $("f-otro").value.trim() : tipoElegido);
const urgenteForm = () => $("f-urgente").checked;
function cuandoTexto(iso) {
  const corta = fechaCorta(iso);
  if (corta === "hoy" || corta === "mañana") return `${corta} a las ${HORA_RECORDAR} a. m.`;
  const dia = ["domingo", "lunes", "martes", "miércoles", "jueves", "viernes", "sábado"][new Date(iso + "T12:00:00").getDay()];
  return `el ${dia} ${fechaLarga(iso)} a las ${HORA_RECORDAR} a. m.`;
}
function cambiarDias(paso) {
  diasForm = Math.max(DIAS_MIN, Math.min(DIAS_MAX, diasForm + paso));
  diasElegidos = true;
  avisoRecordar();
}
function avisoRecordar() {
  const ex = examenFormulario();
  if (!diasElegidos) diasForm = diasParaRecordar(ex || tipoElegido || "");
  $("f-dias").textContent = "🔔 " + (diasForm === 1 ? "1 día (24 h)" : `${diasForm} días`);
  $("f-menos").disabled = diasForm <= DIAS_MIN;
  $("f-mas").disabled = diasForm >= DIAS_MAX;
  const fecha = sumarDias(hoyISO(), diasElegidos ? diasForm : diasParaRecordar(ex));  // desde hoy, el día en que se sube
  $("f-recordar").textContent = ex ? (urgenteForm() ? "🚨 Urgente: aparece de inmediato en la alerta de los doctores."
    : `🔔 Se recordará la lectura ${cuandoTexto(fecha)}`) : "";
}
async function guardarFormulario() {
  const paciente = $("f-paciente").value.trim(), examen = examenFormulario();
  const fecha = $("f-fecha").value || hoyISO();
  if (!paciente || !examen) { $("f-error").textContent = "Escriba el paciente y elija el examen."; return; }
  const boton = $("f-guardar");
  boton.disabled = true; boton.textContent = "Guardando…";
  try {
    await pedir("POST", "/api/examenes", {
      paciente, examen, propietario: $("f-propietario").value.trim(), nota: $("f-nota").value.trim(),
      fecha_muestra: fecha, autor: nombre, urgente: $("f-urgente").checked,
      dias_recordar: diasElegidos ? diasForm : null,
    });
    $("hoja").classList.add("oculto");
    consultar(true);
  } catch (e) {
    $("f-error").textContent = "No se pudo guardar: " + e.message;
  } finally {
    boton.disabled = false; boton.textContent = "✔ Guardar y avisar";
  }
}

// ---------------------------------------------------------------- conectar
async function conectar() {
  const c = limpiarCodigo($("codigo").value), n = $("nombre").value.trim();
  const error = $("error-conectar");
  if (!c) { error.textContent = "El código debe tener 8 letras y números, como aparece en el asistente."; return; }
  if (!n) { error.textContent = "Escriba su nombre."; return; }
  $("btn-conectar").disabled = true; error.textContent = "";
  try {
    codigo = c;
    await pedir("GET", "/api/hola", undefined, 5000);
    nombre = n;
    guardado.poner("codigo", c); guardado.poner("nombre", n);
    iniciar();
  } catch (e) {
    codigo = "";
    error.textContent = e.message.includes("código") ? "Ese código no coincide con el del asistente." : "No se encuentra el asistente: ¿está en el mismo Wi-Fi?";
  } finally {
    $("btn-conectar").disabled = false;
  }
}

function iniciar() {
  $("vista-conectar").classList.add("oculto");
  $("vista-panel").classList.remove("oculto");
  $("quien").textContent = nombre;
  revisarPermiso();
  pintar();
  consultar(true);
}

function desconectar(ev) {
  ev.preventDefault();
  if (!confirm("¿Desconectar este celular? Tendrá que escribir el código otra vez.")) return;
  for (const k of ["codigo", "nombre", "examenes"]) guardado.quitar(k);
  codigo = ""; nombre = ""; examenes = {}; conocidos = null;
  $("alerta").classList.add("oculto"); document.body.classList.remove("con-alerta");
  $("vista-panel").classList.add("oculto"); $("vista-conectar").classList.remove("oculto");
}

// ---------------------------------------------------------------- arranque
document.addEventListener("click", (ev) => {
  const k = ev.target.closest("[data-leido]")?.dataset.leido;
  if (k) marcarLeido(k);
  const r = ev.target.closest("[data-recogido]")?.dataset.recogido;
  if (r) marcarRecogido(r);
  const sr = ev.target.closest("[data-sinrecoger]")?.dataset.sinrecoger;
  if (sr) marcarSinRecoger(sr);
  const q = ev.target.closest("[data-quitar]")?.dataset.quitar;
  if (q) quitar(q);
  const t = ev.target.closest("[data-tipo]")?.dataset.tipo;
  if (t) elegirTipo(t);
  const p = ev.target.closest("[data-pestana]")?.dataset.pestana;
  if (p) { pestana = p; pintar(); }
});
$("btn-conectar").onclick = conectar;
$("nombre").addEventListener("keydown", (e) => { if (e.key === "Enter") conectar(); });
$("btn-cargar").onclick = () => abrirFormulario(false);
$("btn-eco").onclick = () => abrirFormulario(true);
$("f-cancelar").onclick = () => $("hoja").classList.add("oculto");
$("f-guardar").onclick = guardarFormulario;
$("f-otro").addEventListener("input", avisoRecordar);
$("f-menos").addEventListener("click", () => cambiarDias(-1));
$("f-mas").addEventListener("click", () => cambiarDias(1));
$("f-fecha").addEventListener("change", avisoRecordar);
$("f-urgente").addEventListener("change", avisoRecordar);
$("btn-desconectar").onclick = desconectar;
$("btn-reducir").onclick = () => { alertaAbierta = false; pintar(); };
$("alerta-cab").onclick = () => { alertaAbierta = !alertaAbierta; pintar(); };
document.addEventListener("visibilitychange", () => { if (!document.hidden) consultar(); });
let diaActual = hoyISO();
let ultimosHoy = "";
setInterval(() => {  // al cambiar el día o al cumplirse las 7 horas de una muestra sin recoger
  const ahora = porLeerHoy().map(([k]) => k).join(",");
  if (hoyISO() !== diaActual || ahora !== ultimosHoy) { diaActual = hoyISO(); ultimosHoy = ahora; pintar(); }
}, 30000);


const codigoEnlace = limpiarCodigo(params.get("codigo") || "");
// El código no se deja en la dirección (quedaría en el historial del navegador): se quita apenas se lee.
if (location.search) { try { history.replaceState(null, "", location.pathname); } catch { /* sin historial */ } }
if (codigoEnlace && codigoEnlace !== codigo) {  // llegó por el código QR del asistente
  $("codigo").value = codigoEnlace;
  if (params.get("nombre")) { $("nombre").value = params.get("nombre"); }
}
if (codigo && nombre && (!codigoEnlace || codigoEnlace === codigo)) {
  iniciar();
} else {
  $("vista-conectar").classList.remove("oculto");
  if (codigoEnlace && params.get("nombre")) conectar();
}
