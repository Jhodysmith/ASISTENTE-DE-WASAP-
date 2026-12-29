// Exámenes Vet para celular: misma sala de Firebase que el asistente principal y la app de PC.
"use strict";

const TIPOS = ["Prequirúrgico", "Coprológico", "Ecografía", "Hemograma", "Química sanguínea", "Citología",
  "Patología", "Otro"];
const ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789";
const CADA_MS = 15000;
const REAPARECER_MS = 15 * 60 * 1000;
const $ = (id) => document.getElementById(id);

const guardado = {
  leer(k, d = "") { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  poner(k, v) { try { localStorage.setItem(k, v); } catch { /* sin almacenamiento: dura mientras esté abierta */ } },
  quitar(k) { try { localStorage.removeItem(k); } catch { /* idem */ } },
};

const params = new URLSearchParams(location.search);
if (params.get("url")) guardado.poner("url", params.get("url"));  // (solo para pruebas)
const URL_NUBE = (guardado.leer("url") || (window.CONFIG && window.CONFIG.url) || "").replace(/\/+$/, "");

let codigo = guardado.leer("codigo");
let nombre = guardado.leer("nombre");
let examenes = {};
try { examenes = JSON.parse(guardado.leer("examenes", "{}")); } catch { examenes = {}; }
let version = null;
let conocidos = null;
let reducidaHasta = 0;

// ---------------------------------------------------------------- utilidades
const normalizar = (t) => (t || "").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "");
const diasParaRecordar = (examen) => (/citolog|patolog|biops|histopat/.test(normalizar(examen)) ? 10 : 1);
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

// ---------------------------------------------------------------- nube
const sala = () => `${URL_NUBE}/c/${codigo.replace("-", "")}`;
async function pedir(metodo, ruta, datos) {
  const r = await fetch(`${sala()}/${ruta}.json`, {
    method: metodo, headers: { "Content-Type": "application/json" },
    body: datos === undefined ? undefined : JSON.stringify(datos),
  });
  if (!r.ok) throw new Error(r.status === 401 || r.status === 403 ? "Acceso rechazado" : `Error ${r.status}`);
  const t = await r.text();
  return t ? JSON.parse(t) : null;
}
const tocar = () => pedir("PUT", "version", Date.now());

const porLeerHoy = () => Object.entries(examenes).filter(([, e]) => e.estado !== "leido" && (e.recordar || "") <= hoyISO())
  .sort((a, b) => (a[1].recordar || "").localeCompare(b[1].recordar || "") || (a[1].creado || 0) - (b[1].creado || 0));
const proximos = () => Object.entries(examenes).filter(([, e]) => e.estado !== "leido" && (e.recordar || "") > hoyISO())
  .sort((a, b) => (a[1].recordar || "").localeCompare(b[1].recordar || ""));
const leidos = () => Object.entries(examenes).filter(([, e]) => e.estado === "leido")
  .sort((a, b) => (b[1].leido_en || 0) - (a[1].leido_en || 0)).slice(0, 8);

async function consultar(forzar = false) {
  if (!codigo) return;
  try {
    const v = await pedir("GET", "version");
    if (forzar || v !== version) {
      const lista = (await pedir("GET", "examenes")) || {};
      version = v;
      recibir(lista);
    }
    ponerEstado("● Conectado · código " + codigo, "var(--verde)");
  } catch (e) {
    ponerEstado("● Sin conexión — se reintenta sola", "var(--ambar)");
  }
}

function recibir(lista) {
  const nuevos = conocidos === null ? [] : Object.keys(lista).filter((k) => !conocidos.has(k));
  conocidos = new Set(Object.keys(lista));
  examenes = lista;
  guardado.poner("examenes", JSON.stringify(lista));
  for (const k of nuevos) {
    const e = lista[k];
    if (e.creado_por !== nombre && e.estado !== "leido") {
      notificar("🧪 Nuevo examen pendiente", `${e.paciente} — ${e.examen}\nSe recordará ${fechaCorta(e.recordar)}`);
    }
  }
  pintar();
}

// ---------------------------------------------------------------- notificaciones
let avisadosHoy = guardado.leer("avisados_" + hoyISO());
async function notificar(titulo, cuerpo) {
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  try {
    const reg = await navigator.serviceWorker?.getRegistration();
    if (reg) reg.showNotification(titulo, { body: cuerpo, icon: "icono-192.png", badge: "icono-192.png", tag: titulo + cuerpo });
    else new Notification(titulo, { body: cuerpo, icon: "icono-192.png" });
  } catch { /* sin notificaciones: la alerta en pantalla sigue funcionando */ }
}
function revisarPermiso() {
  const mostrar = "Notification" in window && Notification.permission === "default";
  $("permiso").classList.toggle("oculto", !mostrar);
}

// ---------------------------------------------------------------- interfaz
function ponerEstado(texto, color) { const el = $("estado"); el.textContent = texto; el.style.color = color; }

function tarjeta(k, e, detalle, conBoton) {
  const largo = diasParaRecordar(e.examen) === 10 ? " largo" : "";
  const lineas = [];
  if (e.propietario) lineas.push("Propietario: " + esc(e.propietario));
  lineas.push(detalle);
  if (e.nota) lineas.push("Nota: " + esc(e.nota));
  return `<div class="tarjeta"><div class="info"><div class="paciente">${esc(e.paciente)}</div>
    <div class="examen${largo}">${esc(e.examen)}</div><div class="detalle">${lineas.join("<br>")}</div></div>
    ${conBoton ? `<button class="btn-leido" data-leido="${esc(k)}">✔ Leído</button>` : ""}</div>`;
}

function pintar() {
  const hoy = porLeerHoy(), despues = proximos(), listos = leidos();
  let html = `<div class="titulo ${hoy.length ? "rojo" : ""}">POR LEER HOY (${hoy.length})</div>`;
  html += hoy.length ? hoy.map(([k, e]) => tarjeta(k, e, `Muestra del ${fechaLarga(e.fecha_muestra)} · registró ${esc(e.creado_por)}`, true)).join("")
    : `<div class="vacio">Nada por leer hoy ✔</div>`;
  html += `<div class="titulo">PRÓXIMOS (${despues.length})</div>`;
  html += despues.length ? despues.map(([k, e]) => tarjeta(k, e, `Se recordará ${fechaCorta(e.recordar)} (${fechaLarga(e.recordar)}) · registró ${esc(e.creado_por)}`, false)).join("")
    : `<div class="vacio">Sin resultados en camino</div>`;
  if (listos.length) {
    html += `<div class="titulo">LEÍDOS RECIENTEMENTE</div>`;
    html += listos.map(([k, e]) => tarjeta(k, e, `✔ Leído por ${esc(e.leido_por)}`, false)).join("");
  }
  $("lista").innerHTML = html;
  pintarAlerta(hoy);
}

function pintarAlerta(hoy) {
  const alerta = $("alerta"), pastilla = $("pastilla");
  if (!hoy.length) { alerta.classList.add("oculto"); pastilla.classList.add("oculto"); return; }
  const n = hoy.length;
  $("alerta-titulo").textContent = `🔔 ${n} ${n === 1 ? "examen" : "exámenes"} por leer hoy`;
  $("alerta-lista").innerHTML = hoy.map(([k, e]) => {
    const dias = Math.round((new Date(hoyISO()) - new Date(e.recordar)) / 86400000);
    const atraso = dias > 0 ? ` · ⚠ desde hace ${dias} día${dias === 1 ? "" : "s"}` : "";
    return tarjeta(k, e, `Muestra del ${fechaLarga(e.fecha_muestra)} · registró ${esc(e.creado_por)}${atraso}`, true);
  }).join("");
  pastilla.textContent = `🔔 ${n} por leer`;
  const reducida = Date.now() < reducidaHasta;
  alerta.classList.toggle("oculto", reducida);
  pastilla.classList.toggle("oculto", !reducida);
  const clave = hoyISO() + ":" + hoy.map(([k]) => k).join(",");
  if (avisadosHoy !== clave) {  // una notificación por cada cambio de la lista del día
    avisadosHoy = clave; guardado.poner("avisados_" + hoyISO(), clave);
    notificar(`🔔 ${n} ${n === 1 ? "examen" : "exámenes"} por leer hoy`, hoy.map(([, e]) => `${e.paciente} — ${e.examen}`).join("\n"));
  }
}

async function marcarLeido(k) {
  if (!examenes[k]) return;
  examenes[k] = { ...examenes[k], estado: "leido", leido_por: nombre };
  pintar();
  try {
    await pedir("PATCH", `examenes/${k}`, { estado: "leido", leido_por: nombre, leido_en: Date.now() });
    await tocar();
  } catch (e) {
    alert("No se pudo marcar como leído: " + e.message);
  }
  consultar(true);
}

// ---------------------------------------------------------------- formulario
function abrirFormulario(ecografia) {
  $("hoja-titulo").textContent = ecografia ? "🩻 Reporte de ecografía" : "🧪 Examen pendiente";
  for (const id of ["f-paciente", "f-propietario", "f-nota"]) $(id).value = "";
  $("f-examen").value = ecografia ? "Ecografía" : "";
  $("f-fecha").value = hoyISO();
  $("f-error").textContent = "";
  avisoRecordar();
  $("hoja").classList.remove("oculto");
  $("f-paciente").focus();
}
function avisoRecordar() {
  const ex = $("f-examen").value.trim();
  $("f-recordar").textContent = ex ? `🔔 Se recordará ${diasParaRecordar(ex) === 10 ? "a los 10 días (resultado demorado)" : "al día siguiente (máx. 24 h)"}.` : "";
}
async function guardarFormulario() {
  const paciente = $("f-paciente").value.trim(), examen = $("f-examen").value.trim();
  const fecha = $("f-fecha").value || hoyISO();
  if (!paciente || !examen) { $("f-error").textContent = "Escriba el paciente y el examen."; return; }
  const boton = $("f-guardar");
  boton.disabled = true; boton.textContent = "Guardando…";
  try {
    await pedir("POST", "examenes", {
      paciente, examen, propietario: $("f-propietario").value.trim(), nota: $("f-nota").value.trim(),
      fecha_muestra: fecha, recordar: sumarDias(fecha, diasParaRecordar(examen)), estado: "pendiente",
      creado_por: nombre, creado: Date.now(),
    });
    await tocar();
    $("hoja").classList.add("oculto");
    consultar(true);
  } catch (e) {
    $("f-error").textContent = "No se pudo guardar: " + e.message;
  } finally {
    boton.disabled = false; boton.textContent = "Guardar y avisar";
  }
}

// ---------------------------------------------------------------- conectar
async function conectar() {
  const c = limpiarCodigo($("codigo").value), n = $("nombre").value.trim();
  const error = $("error-conectar");
  if (!URL_NUBE) { error.textContent = "La conexión aún no está configurada."; return; }
  if (!c) { error.textContent = "El código debe tener 8 letras y números, como aparece en el asistente."; return; }
  if (!n) { error.textContent = "Escriba su nombre."; return; }
  $("btn-conectar").disabled = true; error.textContent = "";
  try {
    codigo = c;
    const v = await pedir("GET", "version");
    if (v === null) throw new Error("No encontramos ese código. Revíselo en el asistente principal.");
    nombre = n;
    guardado.poner("codigo", c); guardado.poner("nombre", n);
    if ("Notification" in window && Notification.permission === "default") {
      try { await Notification.requestPermission(); } catch { /* el usuario puede activarlas después */ }
    }
    iniciar();
  } catch (e) {
    codigo = "";
    error.textContent = e.message.startsWith("No encontramos") ? e.message : "Sin conexión a internet.";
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
  $("alerta").classList.add("oculto"); $("pastilla").classList.add("oculto");
  $("vista-panel").classList.add("oculto"); $("vista-conectar").classList.remove("oculto");
}

// ---------------------------------------------------------------- arranque
$("tipos").innerHTML = TIPOS.map((t) => `<option value="${t}">`).join("");
document.addEventListener("click", (ev) => {
  const k = ev.target.closest("[data-leido]")?.dataset.leido;
  if (k) marcarLeido(k);
});
$("btn-conectar").onclick = conectar;
$("nombre").addEventListener("keydown", (e) => { if (e.key === "Enter") conectar(); });
$("btn-cargar").onclick = () => abrirFormulario(false);
$("btn-eco").onclick = () => abrirFormulario(true);
$("f-cancelar").onclick = () => $("hoja").classList.add("oculto");
$("f-guardar").onclick = guardarFormulario;
$("f-examen").addEventListener("input", avisoRecordar);
$("btn-desconectar").onclick = desconectar;
$("btn-permiso").onclick = async () => { try { await Notification.requestPermission(); } catch { } revisarPermiso(); };
$("btn-reducir").onclick = () => { reducidaHasta = Date.now() + REAPARECER_MS; pintar(); };
$("pastilla").onclick = () => { reducidaHasta = 0; pintar(); };
document.addEventListener("visibilitychange", () => { if (!document.hidden) consultar(true); });
setInterval(() => { if (!document.hidden) consultar(); }, CADA_MS);
setInterval(() => { if (reducidaHasta && Date.now() >= reducidaHasta) { reducidaHasta = 0; pintar(); } }, 30000);
let diaActual = hoyISO();
setInterval(() => { if (hoyISO() !== diaActual) { diaActual = hoyISO(); pintar(); } }, 60000);

if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});

const codigoEnlace = limpiarCodigo(params.get("codigo") || "");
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
