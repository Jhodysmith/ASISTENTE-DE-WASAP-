"""Exámenes Vet: app pequeña para los doctores.

Se conecta al asistente principal por la red Wi-Fi de la clínica con un código (sin internet ni base de datos). Muestra los exámenes por leer en una ventana emergente que no se
quita hasta que todos estén leídos, avisa cuando registran un examen nuevo y permite cargar exámenes pendientes y
reportes de ecografía. No tiene la interfaz del asistente: solo un panel compacto y la ventana emergente.
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import messagebox

import customtkinter as ctk

import red_examenes as nx

VERSION = "1.4.7"
NOMBRE_APP = "Exámenes Vet"
DATOS = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ExamenesVet"
CONFIG = DATOS / "config.json"
CACHE = DATOS / "examenes.json"  # última lista recibida: la alerta sale aunque no haya internet al encender
CARPETA = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
# Las versiones nuevas se publican en GitHub (publicaciones "examenes-vX.Y.Z").
URL_VERSIONES = os.environ.get("EXAMENES_ACTUALIZACIONES_URL",
                               "https://api.github.com/repos/Jhodysmith/ASISTENTE-DE-WASAP-/releases?per_page=30")


def version_tupla(texto: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", texto)[:3])


# ---- actualizaciones seguras: solo se instala lo que se descargó de las publicaciones oficiales y llegó intacto
REPO_OFICIAL = "https://github.com/Jhodysmith/ASISTENTE-DE-WASAP-/releases/download/"
HUELLAS: dict[str, str] = {}  # enlace del instalador → huella SHA-256 que publica GitHub


def enlace_permitido(enlace: str) -> bool:
    if enlace.startswith(REPO_OFICIAL):
        return True
    # (pruebas locales: un servidor en este mismo PC, configurado a propósito en el .env)
    return bool(os.environ.get("EXAMENES_ACTUALIZACIONES_PRUEBA")) and enlace.startswith(("http://127.0.0.1:", "http://localhost:"))


def verificar_instalador(ruta: str, enlace: str) -> None:
    """Lanza un error (y borra el archivo) si el instalador no coincide con la huella publicada en GitHub."""
    import hashlib

    esperada = HUELLAS.get(enlace, "").lower().removeprefix("sha256:")
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        for bloque in iter(lambda: f.read(1 << 20), b""):
            h.update(bloque)
    if not esperada or not hmac_igual(h.hexdigest(), esperada):
        try:
            os.remove(ruta)
        except OSError:
            pass
        raise RuntimeError("El instalador descargado no coincide con el publicado (archivo dañado o alterado). "
                           "No se instaló nada; vuelva a intentarlo.")


def hmac_igual(a: str, b: str) -> bool:
    import hmac

    return hmac.compare_digest(a.encode(), b.encode())


def buscar_actualizacion() -> tuple[str, str] | None:
    """(versión, enlace del instalador) si en GitHub hay una versión de Exámenes Vet más nueva que esta."""
    import urllib.request

    pedido = urllib.request.Request(URL_VERSIONES, headers={"Accept": "application/vnd.github+json",
                                                           "User-Agent": "ExamenesVet"})
    with urllib.request.urlopen(pedido, timeout=20) as respuesta:
        publicaciones = json.load(respuesta)
    mejor = None
    for p in publicaciones if isinstance(publicaciones, list) else [publicaciones]:
        etiqueta = str(p.get("tag_name", ""))
        if not etiqueta.startswith("examenes-v"):
            continue
        activo = next((a for a in p.get("assets", [])
                       if a.get("name", "").lower().startswith("instalar_examenesvet")), None)
        exe = activo and activo.get("browser_download_url", "")
        if exe and not enlace_permitido(exe):
            continue
        if exe:
            HUELLAS[exe] = str(activo.get("digest") or "")
        if exe and (mejor is None or version_tupla(etiqueta) > version_tupla(mejor[0])):
            mejor = (etiqueta.removeprefix("examenes-v"), exe)
    if mejor and version_tupla(mejor[0]) > version_tupla(VERSION):
        return mejor
    return None

FONDO, PANEL, PANEL_2, PANEL_3 = "#F3F6FB", "#FFFFFF", "#EEF2F8", "#E2E8F2"
TEXTO, SUAVE, BORDE = "#0F1B2D", "#5B6B82", "#D5DDEA"
ACENTO, VIOLETA, VERDE, AMBAR, ROJO, NARANJA = "#0891B2", "#7C3AED", "#059669", "#D97706", "#E11D48", "#EA580C"
TEAL = "#0D9488"
URGENTE, PRIORIDAD = "#DC2626", "#B45309"  # urgente: rojo intenso · prioritario (muestra sin recoger): ámbar oscuro


def fuente(tam: int, peso: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family="Segoe UI", size=tam, weight=peso)


def leer_json(ruta: Path, defecto):
    try:
        return json.loads(ruta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return defecto


def escribir_json(ruta: Path, datos):
    DATOS.mkdir(parents=True, exist_ok=True)
    temporal = ruta.with_suffix(".tmp")
    temporal.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
    os.replace(temporal, ruta)


MUTEX_UNICA = "ExamenesVet_unica"
EVENTO_MOSTRAR = "ExamenesVet_mostrar"  # la segunda copia le pide a la primera que se muestre


def una_sola_vez() -> bool:
    """Evita abrir la app dos veces (p. ej. al encender y otra vez a mano). Si ya está abierta (por ejemplo
    minimizada desde que se encendió el PC), le pide que aparezca en pantalla y esta copia se cierra."""
    if os.name != "nt":
        return True
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW(None, False, MUTEX_UNICA)
    if k32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
        return True
    k32.OpenEventW.restype = ctypes.c_void_p
    evento = k32.OpenEventW(0x0002, False, EVENTO_MOSTRAR)  # EVENT_MODIFY_STATE
    if evento:
        k32.SetEvent(ctypes.c_void_p(evento))
        k32.CloseHandle(ctypes.c_void_p(evento))
    return False


class Llamado:
    """Escucha el pedido "muéstrate" de una segunda copia (cuando el doctor le da Abrir con la app ya abierta)."""

    def __init__(self, raiz, al_llamar):
        self.raiz, self.al_llamar, self.evento = raiz, al_llamar, None
        if os.name == "nt":
            k32 = ctypes.windll.kernel32
            k32.CreateEventW.restype = ctypes.c_void_p
            self.evento = k32.CreateEventW(None, False, False, EVENTO_MOSTRAR)  # se reinicia solo
        if self.evento:
            self._revisar()

    def _revisar(self):
        try:
            if ctypes.windll.kernel32.WaitForSingleObject(ctypes.c_void_p(self.evento), 0) == 0:
                self.al_llamar()
        finally:
            self.raiz.after(400, self._revisar)


def abrir_al_encender():
    """Registra la app para que abra sola al encender el PC (minimizada: solo sale la alerta si hay pendientes)."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    try:
        import winreg
        valor = f'"{sys.executable}" --minimizado'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                            winreg.KEY_READ | winreg.KEY_SET_VALUE) as clave:
            try:
                actual = winreg.QueryValueEx(clave, "ExamenesVet")[0]
            except OSError:
                actual = ""
            if actual != valor:
                winreg.SetValueEx(clave, "ExamenesVet", 0, winreg.REG_SZ, valor)
    except OSError:
        pass


def texto_fecha(iso: str) -> str:
    try:
        return date.fromisoformat(iso).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return ""


def leer_fecha(texto: str) -> str | None:
    """'28/12', '28/12/2026' o 'hoy' → '2026-12-28'."""
    t = texto.strip().lower()
    if t in ("", "hoy"):
        return date.today().isoformat()
    for formato in ("%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(t, formato).date().isoformat()
        except ValueError:
            pass
    try:
        return datetime.strptime(f"{t}/{date.today().year}", "%d/%m/%Y").date().isoformat()
    except ValueError:
        return None


def cuando_recordar(examen: str) -> str:
    return "a los 10 días (resultado demorado)" if nx.dias_para_recordar(examen) == 10 else "al día siguiente (máx. 24 h)"


def texto_dias(n: int) -> str:
    return "1 día (24 h)" if n == 1 else f"{n} días"


DIAS_SEMANA = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")
MESES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def fecha_bonita(iso: str) -> str:
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    corta = nx.fecha_corta(iso)
    larga = f"{DIAS_SEMANA[d.weekday()]} {d.day} {MESES[d.month - 1]}"
    return larga if corta == d.strftime("%d/%m") else f"{corta} ({larga})"


# ---------------------------------------------------------------- estilo

def mezclar(c1: str, c2: str, t: float) -> str:
    """Color entre c1 (t=0) y c2 (t=1)."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def color_examen(examen: str) -> str:
    n = nx.normalizar(examen)
    if "ecograf" in n:
        return VIOLETA
    if nx.dias_para_recordar(examen) == 10:
        return AMBAR
    if "lectura" in n or "informe" in n or "resultado" in n:
        return ACENTO
    return TEAL


def chip(padre, texto: str, color: str, fondo: str = PANEL) -> ctk.CTkLabel:
    return ctk.CTkLabel(padre, text=texto, font=fuente(11, "bold"), text_color=color, height=22, corner_radius=11,
                        fg_color=mezclar(fondo, color, 0.18))


def boton(padre, texto: str, color: str, comando, solido: bool = True, alto: int = 40, **extra) -> ctk.CTkButton:
    """Botón redondeado: sólido (color de fondo) o suave (fondo tenue y borde del color)."""
    if solido:
        estilo = dict(fg_color=color, hover_color=mezclar(color, "#FFFFFF", 0.18),
                      text_color="white")
    else:
        estilo = dict(fg_color=mezclar(PANEL, color, 0.12), hover_color=mezclar(PANEL, color, 0.26), text_color=color,
                      border_width=1, border_color=mezclar(PANEL, color, 0.55))
    letra = extra.pop("font", None) or fuente(13, "bold")
    estilo.update(extra)
    return ctk.CTkButton(padre, text=texto, height=alto, corner_radius=alto // 2, font=letra,
                         command=comando, **estilo)


class Degradado(tk.Canvas):
    """Franja con degradado horizontal (y texto opcional encima), se redibuja al cambiar de tamaño."""

    def __init__(self, padre, colores: tuple[str, str], alto: int, titulo: str = "", subtitulo: str = "",
                 fondo: str = FONDO):
        super().__init__(padre, height=alto, highlightthickness=0, bd=0, bg=fondo)
        self.colores, self.titulo, self.subtitulo = colores, titulo, subtitulo
        self.bind("<Configure>", lambda _e: self.dibujar())

    def textos(self, titulo: str, subtitulo: str = ""):
        self.titulo, self.subtitulo = titulo, subtitulo
        self.dibujar()

    def dibujar(self):
        self.delete("all")
        ancho, alto = max(self.winfo_width(), 2), max(self.winfo_height(), 2)
        pasos = 64
        for i in range(pasos):
            x0, x1 = ancho * i / pasos, ancho * (i + 1) / pasos + 1
            self.create_rectangle(x0, 0, x1, alto, outline="", fill=mezclar(*self.colores, i / (pasos - 1)))
        if self.titulo:
            self.create_text(22, alto / 2 - (10 if self.subtitulo else 0), text=self.titulo, anchor="w",
                             fill="white", font=("Segoe UI Semibold", 17))
        if self.subtitulo:
            self.create_text(22, alto / 2 + 15, text=self.subtitulo, anchor="w", fill="#FFF1F5",
                             font=("Segoe UI", 10))


def vacio(padre, icono: str, texto: str):
    marco = ctk.CTkFrame(padre, fg_color="transparent")
    marco.pack(fill="x", pady=26)
    ctk.CTkLabel(marco, text=icono, font=fuente(34)).pack()
    ctk.CTkLabel(marco, text=texto, font=fuente(13), text_color=SUAVE).pack(pady=(4, 0))


# ---------------------------------------------------------------- Conectar

class Conectar(ctk.CTkFrame):
    """Primera vez: el código que muestra el asistente principal y el nombre del doctor."""

    def __init__(self, app: "App"):
        super().__init__(app.raiz, fg_color=FONDO)
        self.app = app
        Degradado(self, (ACENTO, VIOLETA), 5).pack(fill="x")
        tarjeta = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=22, border_width=1, border_color=BORDE)
        tarjeta.pack(fill="both", expand=True, padx=22, pady=22)
        ctk.CTkLabel(tarjeta, text="🧪", font=fuente(34), width=74, height=74, corner_radius=22,
                     fg_color=mezclar(PANEL, ACENTO, 0.2)).pack(pady=(30, 10))
        ctk.CTkLabel(tarjeta, text="Exámenes Vet", font=fuente(22, "bold"), text_color=TEXTO).pack()
        ctk.CTkLabel(tarjeta, text="En el asistente principal abra ⚙ Configuración › 🩺 Conectar doctores\n"
                                   "y escriba aquí el código que aparece.", font=fuente(12), text_color=SUAVE,
                     justify="center").pack(pady=(6, 20))
        caja = dict(height=46, corner_radius=14, fg_color=PANEL_2, border_color=BORDE, border_width=1,
                    text_color=TEXTO)
        ctk.CTkLabel(tarjeta, text="CÓDIGO DE CONEXIÓN", font=fuente(11, "bold"), text_color=SUAVE).pack(
            anchor="w", padx=30)
        self.codigo = ctk.CTkEntry(tarjeta, placeholder_text="K7P2-Q9XM", font=fuente(20, "bold"), justify="center",
                                   **caja)
        self.codigo.pack(fill="x", padx=30, pady=(4, 14))
        ctk.CTkLabel(tarjeta, text="SU NOMBRE (así verán quién leyó cada examen)", font=fuente(11, "bold"),
                     text_color=SUAVE).pack(anchor="w", padx=30)
        self.nombre = ctk.CTkEntry(tarjeta, placeholder_text="Ej. Dra. Ana Gómez", font=fuente(14), **caja)
        self.nombre.pack(fill="x", padx=30, pady=(4, 8))
        self.etiqueta_direccion = ctk.CTkLabel(tarjeta, text="DIRECCIÓN DEL PC DEL ASISTENTE (solo si no lo encuentra)",
                                               font=fuente(11, "bold"), text_color=SUAVE)
        self.direccion = ctk.CTkEntry(tarjeta, placeholder_text="Ej. 192.168.1.20:47820", font=fuente(14), **caja)
        self.error = ctk.CTkLabel(tarjeta, text="", font=fuente(12), text_color=ROJO, wraplength=320)
        self.error.pack(pady=4)
        self.boton = boton(tarjeta, "Conectar  →", ACENTO, self.conectar, alto=48)
        self.boton.pack(fill="x", padx=30, pady=(6, 26))
        self.codigo.bind("<Return>", lambda _e: self.nombre.focus())
        self.nombre.bind("<Return>", lambda _e: self.conectar())
        self.codigo.focus()

    def conectar(self):
        codigo, nombre = nx.limpiar_codigo(self.codigo.get()), self.nombre.get().strip()
        if not codigo:
            self.error.configure(text="El código debe tener 8 letras y números, como aparece en el asistente.")
            return
        if not nombre:
            self.error.configure(text="Escriba su nombre.")
            return
        self.boton.configure(state="disabled", text="Buscando el asistente en la red…")
        self.error.configure(text="")
        escrita = nx.normalizar_direccion(self.direccion.get()) if self.direccion.winfo_ismapped() else ""

        def probar():
            direccion = escrita or nx.descubrir(codigo)
            error = ""
            if not direccion:
                error = ("No encontramos el asistente con ese código en esta red Wi-Fi. Revise que el PC del asistente "
                         "esté encendido, con el asistente abierto y en el mismo Wi-Fi.")
            else:
                try:
                    nx.Cliente(direccion, codigo).hola()
                except nx.ErrorRed as e:
                    error = str(e)
            self.app.eventos.put(("conectado", (codigo, nombre, direccion, error)))

        threading.Thread(target=probar, daemon=True).start()

    def resultado(self, error: str):
        self.boton.configure(state="normal", text="Conectar  →")
        self.error.configure(text=error)
        if error and not self.direccion.winfo_ismapped():  # por si la red no deja buscarlo: se puede escribir
            self.etiqueta_direccion.pack(anchor="w", padx=30, before=self.error)
            self.direccion.pack(fill="x", padx=30, pady=(4, 4), before=self.error)


# ---------------------------------------------------------------- Formulario

class Formulario(ctk.CTkToplevel):
    """Cargar un examen pendiente o un reporte de ecografía. El botón para guardar va fijo abajo: siempre se ve,
    aunque la pantalla sea pequeña o Windows tenga el texto ampliado."""

    def __init__(self, app: "App", ecografia: bool = False):
        super().__init__(app.raiz, fg_color=FONDO)
        self.app = app
        color = VIOLETA if ecografia else ACENTO
        self.title("Reporte de ecografía" if ecografia else "Cargar examen pendiente")
        alto = min(700, self.winfo_screenheight() - 120)
        self.geometry(f"470x{alto}")
        self.minsize(420, 420)
        self.transient(app.raiz)
        self.after(150, self.grab_set)
        self.after(200, lambda: self.iconbitmap(str(CARPETA / "icono.ico")) if (CARPETA / "icono.ico").exists() else None)
        Degradado(self, (color, VIOLETA if color != VIOLETA else ROJO), 78,
                  "🔍  Reporte de ecografía" if ecografia else "🧪  Nuevo examen pendiente",
                  "Les llega a todos los doctores conectados y se recuerda solo.").pack(fill="x")

        # Pie fijo (se empaca antes que el cuerpo para que nunca quede fuera de la ventana)
        pie = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0, border_width=0)
        pie.pack(side="bottom", fill="x")
        fila = ctk.CTkFrame(pie, fg_color="transparent")
        fila.pack(side="bottom", fill="x", padx=22, pady=(12, 16))
        self.error = ctk.CTkLabel(pie, text="", font=fuente(12), text_color=ROJO, wraplength=400, justify="left")
        self.boton = boton(fila, "✔  Guardar y avisar", color, self.guardar, alto=48)
        self.boton.pack(side="right", fill="x", expand=True, padx=(10, 0))
        boton(fila, "Cancelar", SUAVE, self.destroy, solido=False, alto=48, width=110).pack(side="left")

        cuerpo = ctk.CTkScrollableFrame(self, fg_color="transparent")
        cuerpo.pack(fill="both", expand=True, padx=8, pady=(6, 0))
        caja = dict(height=44, corner_radius=12, fg_color=PANEL_2, border_color=BORDE, border_width=1,
                    text_color=TEXTO, font=fuente(14))
        self.campos: dict[str, ctk.CTkEntry] = {}

        def etiqueta(texto):
            ctk.CTkLabel(cuerpo, text=texto, font=fuente(11, "bold"), text_color=SUAVE).pack(anchor="w", padx=14,
                                                                                              pady=(14, 4))

        def campo(clave, texto, ayuda=""):
            etiqueta(texto)
            e = ctk.CTkEntry(cuerpo, placeholder_text=ayuda, **caja)
            e.pack(fill="x", padx=14)
            e.bind("<Return>", lambda _e: self.guardar())
            self.campos[clave] = e
            return e

        campo("paciente", "PACIENTE (MASCOTA) *", "Ej. Luna").focus()
        campo("propietario", "PROPIETARIO", "Opcional")

        etiqueta("EXAMEN *")
        self.examen = ctk.StringVar(value="Ecografía" if ecografia else "")
        rejilla = ctk.CTkFrame(cuerpo, fg_color="transparent")
        rejilla.pack(fill="x", padx=10)
        self.chips: dict[str, ctk.CTkButton] = {}
        for i, tipo in enumerate(nx.TIPOS_EXAMEN):
            b = ctk.CTkButton(rejilla, text=tipo, height=34, corner_radius=17, font=fuente(11), width=60,
                              command=lambda t=tipo: self.elegir(t))
            b.grid(row=i // 3, column=i % 3, sticky="ew", padx=4, pady=4)
            self.chips[tipo] = b
        for c in range(3):
            rejilla.grid_columnconfigure(c, weight=1, uniform="tipos")
        self.otro = ctk.CTkEntry(cuerpo, placeholder_text="¿Cuál examen? (ej. PCR, Uroanálisis)", **caja)
        self.otro.bind("<KeyRelease>", lambda _e: self.actualizar_aviso())
        self.otro.bind("<Return>", lambda _e: self.guardar())
        self.ancla_otro = ctk.CTkFrame(cuerpo, fg_color="transparent", height=1)
        self.ancla_otro.pack(fill="x")

        etiqueta("FECHA DE LA MUESTRA / DEL ESTUDIO")
        fila_fecha = ctk.CTkFrame(cuerpo, fg_color="transparent")
        fila_fecha.pack(fill="x", padx=14)
        self.campos["fecha"] = ctk.CTkEntry(fila_fecha, placeholder_text="dd/mm/aaaa", **caja)
        self.campos["fecha"].pack(side="left", fill="x", expand=True)
        self.campos["fecha"].insert(0, date.today().strftime("%d/%m/%Y"))
        for texto, dias in (("Ayer", 1), ("Hoy", 0)):
            boton(fila_fecha, texto, ACENTO, lambda d=dias: self.poner_fecha(d), solido=False, alto=44,
                  width=64).pack(side="right", padx=(8, 0))

        # Cuándo recordar la lectura (1 a 10 días desde que se registra; por defecto, según el tipo de examen)
        etiqueta("RECORDAR LA LECTURA EN")
        fila_dias = ctk.CTkFrame(cuerpo, fg_color=PANEL_2, corner_radius=14, border_width=1, border_color=BORDE)
        fila_dias.pack(fill="x", padx=14)
        self.dias, self.dias_elegidos = 1, False
        self.menos = boton(fila_dias, "−", ACENTO, lambda: self.cambiar_dias(-1), solido=False, alto=40, width=48,
                           font=fuente(18, "bold"))
        self.menos.pack(side="left", padx=8, pady=8)
        self.texto_dias = ctk.CTkLabel(fila_dias, text="", font=fuente(15, "bold"), text_color=TEXTO)
        self.texto_dias.pack(side="left", fill="x", expand=True)
        self.mas = boton(fila_dias, "+", ACENTO, lambda: self.cambiar_dias(1), solido=False, alto=40, width=48,
                         font=fuente(18, "bold"))
        self.mas.pack(side="right", padx=8, pady=8)
        ctk.CTkLabel(cuerpo, text="Mínimo 24 horas, máximo 10 días, contados desde hoy.", font=fuente(11),
                     text_color=SUAVE).pack(anchor="w", padx=16, pady=(4, 0))
        for w in (self.campos["fecha"],):
            w.bind("<KeyRelease>", lambda _e: self.actualizar_aviso(), add="+")

        campo("nota", "NOTA", "Opcional")

        # Urgente
        urg = ctk.CTkFrame(cuerpo, fg_color=mezclar(PANEL, URGENTE, 0.07), corner_radius=14, border_width=1,
                           border_color=mezclar(PANEL, URGENTE, 0.4))
        urg.pack(fill="x", padx=14, pady=(18, 0))
        self.urgente = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(urg, text="🚨  Examen URGENTE", variable=self.urgente, command=self.actualizar_aviso,
                      font=fuente(13, "bold"), text_color=TEXTO, progress_color=URGENTE, button_color="white",
                      button_hover_color="#FFE1E1", fg_color=PANEL_3).pack(anchor="w", padx=14, pady=(12, 2))
        ctk.CTkLabel(urg, text="Sale de inmediato y de primero en la alerta, en rojo.", font=fuente(11),
                     text_color=mezclar(URGENTE, TEXTO, 0.3)).pack(anchor="w", padx=14, pady=(0, 12))

        self.aviso = ctk.CTkLabel(cuerpo, text="", font=fuente(12, "bold"), text_color=ACENTO, wraplength=380,
                                  justify="left")
        self.aviso.pack(anchor="w", padx=14, pady=(12, 10))
        self.elegir(self.examen.get())
        self.bind("<Escape>", lambda _e: self.destroy())

    def elegir(self, tipo: str):
        self.examen.set(tipo)
        for t, b in self.chips.items():
            activo = t == tipo
            color = color_examen(t)
            b.configure(fg_color=color if activo else PANEL_2, text_color="white" if activo else TEXTO,
                        hover_color=mezclar(color, "#FFFFFF", 0.15) if activo else PANEL_3,
                        border_width=1, border_color=color if activo else BORDE)
        if tipo == "Otro":
            self.otro.pack(fill="x", padx=14, pady=(6, 0), after=self.ancla_otro)
            self.otro.focus()
        else:
            self.otro.pack_forget()
        if not self.dias_elegidos:  # mientras no lo cambien a mano, sigue al tipo de examen
            self.dias = nx.dias_para_recordar(self.nombre_examen() or tipo)
        self.actualizar_aviso()

    def cambiar_dias(self, paso: int):
        self.dias = max(nx.DIAS_MIN, min(nx.DIAS_MAX, self.dias + paso))
        self.dias_elegidos = True
        self.actualizar_aviso()

    def fecha_aviso(self, examen: str) -> str:
        from datetime import timedelta
        if self.dias_elegidos:
            return (date.today() + timedelta(days=self.dias)).isoformat()
        return nx.fecha_recordar(examen)  # se cuenta desde hoy, el día en que se sube

    def poner_fecha(self, dias: int):
        from datetime import timedelta
        self.campos["fecha"].delete(0, "end")
        self.campos["fecha"].insert(0, (date.today() - timedelta(days=dias)).strftime("%d/%m/%Y"))

    def nombre_examen(self) -> str:
        tipo = self.examen.get().strip()
        return (self.otro.get().strip() or "") if tipo == "Otro" else tipo

    def actualizar_aviso(self):
        examen = self.nombre_examen()
        if not self.dias_elegidos and examen:
            self.dias = nx.dias_para_recordar(examen)
        self.texto_dias.configure(text=f"🔔  {texto_dias(self.dias)}")
        self.menos.configure(state="normal" if self.dias > nx.DIAS_MIN else "disabled")
        self.mas.configure(state="normal" if self.dias < nx.DIAS_MAX else "disabled")
        if not examen:
            self.aviso.configure(text="")
        elif self.urgente.get():
            self.aviso.configure(text="🚨 Urgente: aparece de inmediato en la alerta de los doctores.")
        else:
            self.aviso.configure(text=f"🔔 Se recordará la lectura {nx.texto_recordar(self.fecha_aviso(examen))}")

    def guardar(self):
        paciente, examen = self.campos["paciente"].get().strip(), self.nombre_examen()
        fecha = leer_fecha(self.campos["fecha"].get())
        if not paciente or not examen:
            self.mostrar_error("Escriba el paciente y elija el examen.")
            return
        if not fecha:
            self.mostrar_error("La fecha debe ser como 28/12/2026.")
            return
        self.boton.configure(state="disabled", text="Guardando…")
        self.mostrar_error("")
        datos = (paciente, examen, fecha, self.app.autor, self.campos["propietario"].get(), self.campos["nota"].get())
        urgente = bool(self.urgente.get())
        dias = self.dias if self.dias_elegidos else None

        def subir():
            try:
                self.app.vigia.cliente().agregar(*datos, urgente=urgente, dias_recordar=dias)
                self.app.eventos.put(("guardado", (self, "")))
            except nx.ErrorRed as e:
                self.app.eventos.put(("guardado", (self, str(e))))
            except AttributeError:  # (sin conexión todavía)
                self.app.eventos.put(("guardado", (self, "Aún no hay conexión con el asistente.")))

        threading.Thread(target=subir, daemon=True).start()

    def mostrar_error(self, texto: str):
        self.error.configure(text=texto)
        if texto:
            self.error.pack(anchor="w", padx=22, pady=(10, 0))
        else:
            self.error.pack_forget()

    def terminado(self, error: str):
        if error:
            self.boton.configure(state="normal", text="✔  Guardar y avisar")
            self.mostrar_error(error)
            return
        self.destroy()


# ---------------------------------------------------------------- Tarjetas, alerta y avisos

def detalle_examen(e: dict) -> str:
    lineas = []
    if e.get("propietario"):
        lineas.append(f"Propietario: {e['propietario']}")
    if nx.sin_recoger(e):
        aviso = int(e.get("aviso_laboratorio", 0))
        cuando = "ya" if nx.ahora_ms() >= aviso else nx.hora_corta(aviso)
        lineas.append(f"⏳ El laboratorio aún no se lo lleva · recordatorio {cuando}")
    elif e.get("origen") == "whatsapp":
        lineas.append("📱 Pedido por el cliente por WhatsApp")
    else:
        lineas.append(f"Muestra del {texto_fecha(e.get('fecha_muestra', ''))} · registró {e.get('creado_por', '')}")
    if e.get("nota"):
        lineas.append(f"Nota: {e['nota']}")
    return "\n".join(lineas)


def tarjeta_examen(padre, app: "App", k: str, e: dict, modo: str = "hoy", grande: bool = False) -> ctk.CTkFrame:
    """modo: 'hoy' o 'proximo' (botones Leído / laboratorio / Quitar) o 'leido' (solo información)."""
    examen = e.get("examen", "")
    es_urgente, urgente = nx.urgente(e), nx.prioritario(e)
    color = (URGENTE if es_urgente else PRIORIDAD if urgente else
             NARANJA if nx.sin_recoger(e) else color_examen(examen))
    fondo = (mezclar(PANEL, URGENTE, 0.10) if es_urgente else mezclar(PANEL, PRIORIDAD, 0.08) if urgente else PANEL)
    borde = mezclar(PANEL, color, 0.6 if (es_urgente or urgente) else 0.28)
    t = ctk.CTkFrame(padre, fg_color=fondo, corner_radius=16, border_width=2 if es_urgente else 1, border_color=borde)
    t.pack(fill="x", padx=4, pady=5)
    ctk.CTkFrame(t, fg_color=color, width=5, height=10, corner_radius=3).pack(side="left", fill="y", padx=(8, 0),
                                                                             pady=12)
    if modo in ("hoy", "proximo"):  # (los botones antes que el texto, para que siempre tengan su espacio)
        lado = ctk.CTkFrame(t, fg_color="transparent")
        lado.pack(side="right", padx=12, pady=10)
        ancho = 132 if grande else 122
        boton(lado, "✔  Leído", VERDE, lambda: app.marcar_leido(k), alto=36, width=ancho).pack(fill="x")
        if nx.sin_recoger(e):
            boton(lado, "🚚  Ya lo recogió", NARANJA, lambda: app.marcar_recogido(k), solido=False, alto=32,
                  width=ancho, font=fuente(11, "bold")).pack(fill="x", pady=(6, 0))
        else:
            boton(lado, "⏳  Lab. aún no lo lleva", NARANJA, lambda: app.marcar_sin_recoger(k), solido=False,
                  alto=32, width=ancho, font=fuente(11, "bold")).pack(fill="x", pady=(6, 0))
        quitar = ctk.CTkLabel(lado, text="🗑  Quitar", font=fuente(11), text_color=SUAVE, cursor="hand2")
        quitar.pack(pady=(6, 0))
        quitar.bind("<Button-1>", lambda _e: app.borrar(k))
        quitar.bind("<Enter>", lambda _e: quitar.configure(text_color=ROJO))
        quitar.bind("<Leave>", lambda _e: quitar.configure(text_color=SUAVE))
    inicial = (e.get("paciente", "?").strip()[:1] or "?").upper()
    ctk.CTkLabel(t, text=inicial, width=42, height=42, corner_radius=21, font=fuente(16, "bold"),
                 fg_color=mezclar(PANEL, color, 0.25), text_color=color).pack(side="left", padx=(10, 4), pady=12,
                                                                               anchor="n")
    centro = ctk.CTkFrame(t, fg_color="transparent")
    centro.pack(side="left", fill="both", expand=True, padx=(6, 6), pady=10)
    ctk.CTkLabel(centro, text=e.get("paciente", "?"), font=fuente(16 if grande else 15, "bold"), text_color=TEXTO,
                 anchor="w").pack(fill="x")
    chips = ctk.CTkFrame(centro, fg_color="transparent")
    chips.pack(fill="x", pady=(2, 4))
    if es_urgente:
        chip(chips, " 🚨 URGENTE ", URGENTE, fondo).pack(side="left", padx=(0, 5))
    if urgente:
        chip(chips, " ⚠ PRIORITARIO ", PRIORIDAD, fondo).pack(side="left", padx=(0, 5))
    chip(chips, f" {examen} ", color_examen(examen), fondo).pack(side="left", padx=(0, 5))
    if nx.sin_recoger(e) and not urgente and not es_urgente:
        chip(chips, " Sin recoger ", NARANJA, fondo).pack(side="left", padx=(0, 5))
    elif e.get("origen") == "whatsapp":
        chip(chips, " 📱 WhatsApp ", ACENTO, fondo).pack(side="left", padx=(0, 5))
    texto = detalle_examen(e)
    if modo == "hoy" and not nx.sin_recoger(e):
        dias = (date.today() - date.fromisoformat(e.get("recordar") or date.today().isoformat())).days
        if dias > 0:
            texto += f"\n⚠ Pendiente desde hace {dias} día{'s' if dias != 1 else ''}"
    elif modo == "proximo" and not nx.sin_recoger(e):
        texto += f"\n🔔 Se recordará {nx.fecha_corta(e.get('recordar', ''))} ({texto_fecha(e.get('recordar', ''))})"
    elif modo == "leido":
        texto = f"✔ Leído por {e.get('leido_por', '')}" + (f" · {e['propietario']}" if e.get("propietario") else "")
    detalle = ctk.CTkLabel(centro, text=texto, font=fuente(11), text_color=SUAVE, anchor="w", justify="left",
                           wraplength=200)
    detalle.pack(fill="x")
    centro.bind("<Configure>", lambda ev: detalle.configure(wraplength=max(120, ev.width - 8)), add="+")

    def resaltar(activo: bool):
        if t.winfo_exists():
            t.configure(border_color=color if activo else borde)
    for w in (t, centro):
        w.bind("<Enter>", lambda _e: resaltar(True))
        w.bind("<Leave>", lambda _e: resaltar(False))
    return t


class Alerta(tk.Toplevel):
    """Franja flotante (arriba a la derecha, encima de todo) con el número de exámenes por atender. Al tocarla se
    despliega la lista para marcar los reportados; se vuelve a recoger con "Ocultar lista". No tiene botón de
    cerrar: solo se quita cuando todos están reportados. Se puede arrastrar para moverla."""

    ANCHO, ALTO_FRANJA = 540, 86

    def __init__(self, app: "App"):
        super().__init__(app.raiz, bg=BORDE)
        self.app = app
        self.title("Exámenes por atender hoy")
        self.overrideredirect(True)  # sin barra de título: no se puede cerrar ni minimizar
        self.attributes("-topmost", True)
        self.abierta = False
        self.x = max(0, self.winfo_screenwidth() - self.ANCHO - 30)
        self.y = 30
        marco = tk.Frame(self, bg=FONDO)
        marco.pack(fill="both", expand=True, padx=1, pady=1)
        self.cabecera = Degradado(marco, (ROJO, VIOLETA), self.ALTO_FRANJA)
        self.cabecera.configure(cursor="hand2")
        self.cabecera.pack(fill="x")
        self.cuerpo = ctk.CTkFrame(marco, fg_color=FONDO, corner_radius=0)
        pie = ctk.CTkFrame(self.cuerpo, fg_color="transparent")
        pie.pack(side="bottom", fill="x", padx=16, pady=(0, 14))
        boton(pie, "▴  Ocultar lista", SUAVE, self.alternar, solido=False, alto=38).pack(side="right")
        self.resumen = ctk.CTkLabel(pie, text="", font=fuente(12, "bold"), text_color=ROJO)
        self.resumen.pack(side="left")
        self.lista = ctk.CTkScrollableFrame(self.cuerpo, fg_color="transparent")
        self.lista.pack(fill="both", expand=True, padx=12, pady=10)
        self._desde = None
        self.cabecera.bind("<ButtonPress-1>", self._presionar)
        self.cabecera.bind("<B1-Motion>", self._arrastrar)
        self.cabecera.bind("<ButtonRelease-1>", self._soltar)
        self._colocar()
        self.pintar()
        self.vigilar_frente()

    def _colocar(self):
        alto = min(640, self.winfo_screenheight() - 120) if self.abierta else self.ALTO_FRANJA + 2
        self.geometry(f"{self.ANCHO}x{alto}+{self.x}+{self.y}")

    # ---- tocar (abrir/recoger) o arrastrar la franja
    def _presionar(self, e):
        self._desde = (e.x_root, e.y_root, self.x, self.y, False)

    def _arrastrar(self, e):
        if not self._desde:
            return
        x0, y0, vx, vy, movida = self._desde
        if movida or abs(e.x_root - x0) + abs(e.y_root - y0) > 5:
            self.x = max(0, min(self.winfo_screenwidth() - 80, vx + e.x_root - x0))
            self.y = max(0, min(self.winfo_screenheight() - 60, vy + e.y_root - y0))
            self._desde = (x0, y0, vx, vy, True)
            self.geometry(f"+{self.x}+{self.y}")

    def _soltar(self, _e):
        movida = bool(self._desde and self._desde[4])
        self._desde = None
        if not movida:
            self.alternar()

    def alternar(self):
        self.abierta = not self.abierta
        if self.abierta:
            self.cuerpo.pack(fill="both", expand=True)
        else:
            self.cuerpo.pack_forget()
        self._colocar()
        self.pintar()
        self.lift()

    def pintar(self):
        pendientes = self.app.por_leer
        n = len(pendientes)
        urgentes = sum(1 for _k, e in pendientes if nx.prioritario(e))
        rojos = sum(1 for _k, e in pendientes if nx.urgente(e))
        titulo = f"🔔  {n} {'exámenes' if n != 1 else 'examen'} por atender hoy"
        if rojos:
            titulo += f"  ·  🚨 {rojos}"
        if urgentes:
            titulo += f"  ·  ⚠ {urgentes}"
        self.cabecera.textos(titulo, "Marque cada examen cuando lo reporte. La alerta se quita al reportarlos todos."
                             if self.abierta else "Toque aquí para ver los exámenes y marcar los reportados  ▾")
        partes = ([f"🚨 {rojos} urgente{'s' if rojos != 1 else ''}"] if rojos else []) + \
                 ([f"⚠ {urgentes} prioritario{'s' if urgentes != 1 else ''}"] if urgentes else [])
        self.resumen.configure(text="   ".join(partes))
        if not self.abierta:
            return
        for w in self.lista.winfo_children():
            w.destroy()
        for k, e in pendientes:
            tarjeta_examen(self.lista, self.app, k, e, "hoy", grande=True)

    def vigilar_frente(self):
        """Siempre visible y encima de las demás ventanas mientras haya exámenes por atender."""
        if not self.winfo_exists():
            return
        if self.state() != "normal":
            self.deiconify()
        self.attributes("-topmost", True)
        self.lift()
        self.after(4000, self.vigilar_frente)


class Aviso(tk.Toplevel):
    """Aviso corto abajo a la derecha (examen nuevo, examen leído por otro doctor); aparece con un fundido."""

    abiertos: list["Aviso"] = []

    def __init__(self, raiz, titulo: str, texto: str, color: str = ACENTO, segundos: int = 9):
        super().__init__(raiz)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        try:
            self.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
        self.configure(bg=mezclar(PANEL, color, 0.5))
        marco = tk.Frame(self, bg=PANEL)
        marco.pack(padx=1, pady=1)
        tk.Frame(marco, bg=color, width=5).pack(side="left", fill="y")
        cuerpo = tk.Frame(marco, bg=PANEL)
        cuerpo.pack(side="left", fill="both", expand=True)
        arriba = tk.Frame(cuerpo, bg=PANEL)
        arriba.pack(fill="x", padx=14, pady=(10, 0))
        tk.Label(arriba, text=titulo, font=("Segoe UI Semibold", 11), fg=color, bg=PANEL, anchor="w").pack(
            side="left")
        tk.Label(arriba, text="✕", font=("Segoe UI", 10), fg=SUAVE, bg=PANEL, cursor="hand2").pack(side="right")
        tk.Label(cuerpo, text=texto, font=("Segoe UI", 10), fg=TEXTO, bg=PANEL, anchor="w", justify="left",
                 wraplength=300).pack(fill="x", padx=14, pady=(3, 12))
        self.update_idletasks()
        ancho, alto = max(340, self.winfo_reqwidth()), self.winfo_reqheight()
        Aviso.abiertos = [a for a in Aviso.abiertos if a.winfo_exists()]
        abajo = self.winfo_screenheight() - 70 - sum(a.winfo_height() + 10 for a in Aviso.abiertos)
        self.geometry(f"{ancho}x{alto}+{self.winfo_screenwidth() - ancho - 24}+{abajo - alto}")
        Aviso.abiertos.append(self)

        def todos(w):
            yield w
            for h in w.winfo_children():
                yield from todos(h)
        for w in todos(self):
            w.bind("<Button-1>", lambda _e: self.destroy())
        self.fundido(0.0)
        self.after(segundos * 1000, lambda: self.winfo_exists() and self.destroy())

    def fundido(self, alfa: float):
        if not self.winfo_exists():
            return
        alfa = min(0.97, alfa + 0.12)
        try:
            self.attributes("-alpha", alfa)
        except tk.TclError:
            return
        if alfa < 0.97:
            self.after(16, lambda: self.fundido(alfa))


# ---------------------------------------------------------------- Panel

class App:
    def __init__(self, raiz: ctk.CTk):
        self.raiz = raiz
        self.eventos: queue.Queue = queue.Queue()
        self.config = leer_json(CONFIG, {})
        self.examenes: dict[str, dict] = leer_json(CACHE, {})
        self.conocidos: set[str] | None = None  # ids ya vistos: los nuevos se avisan
        self.vigia: nx.Vigia | None = None
        self.alerta: Alerta | None = None
        self.vista = None
        self.estado_texto = ("Conectando…", SUAVE)
        self._ultimos_por_leer: tuple = ()
        self.version_nueva: tuple[str, str] | None = None
        raiz.title(NOMBRE_APP)
        raiz.geometry(f"470x{min(760, raiz.winfo_screenheight() - 100)}")
        raiz.minsize(420, 520)
        raiz.configure(fg_color=FONDO)
        if (CARPETA / "icono.ico").exists():
            raiz.iconbitmap(str(CARPETA / "icono.ico"))
        if self.config.get("codigo") and self.config.get("nombre"):
            self.iniciar()
        else:
            self.mostrar(Conectar(self))
        self.atender()
        self.reloj()
        self.raiz.after(8000, self.buscar_version)

    def mostrar_ventana(self):
        """Trae la ventana al frente (también si quedó minimizada o escondida)."""
        r = self.raiz
        r.deiconify()
        r.state("normal")
        r.lift()
        r.attributes("-topmost", True)
        r.after(400, lambda: r.attributes("-topmost", False))
        r.focus_force()

    @property
    def autor(self) -> str:
        return self.config.get("nombre", "Doctor")

    @property
    def por_leer(self):
        return nx.por_leer_hoy(self.examenes)

    def mostrar(self, vista):
        if self.vista is not None:
            self.vista.destroy()
        self.vista = vista
        vista.pack(fill="both", expand=True)

    def iniciar(self):
        self.mostrar(Panel(self))
        self.vigia = nx.Vigia(self.config["codigo"], self.config.get("direccion", ""),
                              lambda lista: self.eventos.put(("lista", lista)),
                              lambda ok, error: self.eventos.put(("conexion", (ok, error))),
                              lambda direccion: self.eventos.put(("direccion", direccion)))
        self.revisar_alerta()

    def desconectar(self):
        if not messagebox.askyesno(NOMBRE_APP, "¿Desconectar este equipo? Tendrá que escribir el código otra vez."):
            return
        if self.vigia:
            self.vigia.detener()
        self.vigia, self.conocidos = None, None
        self.config = {}
        escribir_json(CONFIG, {})
        if self.alerta:
            self.alerta.destroy()
            self.alerta = None
        self.mostrar(Conectar(self))

    # ---- eventos de los hilos
    def atender(self):
        try:
            while True:
                tipo, datos = self.eventos.get_nowait()
                getattr(self, f"_ev_{tipo}")(datos)
        except queue.Empty:
            pass
        self.raiz.after(250, self.atender)

    def _ev_conectado(self, datos):
        codigo, nombre, direccion, error = datos
        if error:
            if isinstance(self.vista, Conectar):
                self.vista.resultado(error)
            return
        self.config = {"codigo": codigo, "nombre": nombre, "direccion": direccion}
        escribir_json(CONFIG, self.config)
        self.iniciar()

    def _ev_lista(self, lista: dict):
        nuevos = [] if self.conocidos is None else [k for k in lista if k not in self.conocidos]
        leidos_ahora = [k for k, e in lista.items() if e.get("estado") == "leido"
                        and self.examenes.get(k, {}).get("estado") not in (None, "leido")]
        self.conocidos = set(lista)
        self.examenes = lista
        escribir_json(CACHE, lista)
        self.estado_texto = ("Conectado al asistente", VERDE)
        for k in nuevos:
            e = lista[k]
            if e.get("creado_por") != self.autor and e.get("estado") != "leido":
                if nx.urgente(e):
                    Aviso(self.raiz, "🚨 Examen URGENTE",
                          f"{e.get('paciente', '')} — {e.get('examen', '')}\nregistró {e.get('creado_por', '')}",
                          URGENTE, 15)
                elif e.get("origen") == "whatsapp":
                    Aviso(self.raiz, "📱 Solicitud por WhatsApp",
                          f"{e.get('paciente', '')} — {e.get('examen', '')}\nPropietario {e.get('propietario', '')}"
                          + (f" · {e['nota']}" if e.get("nota") else ""), ROJO)
                elif nx.sin_recoger(e):
                    Aviso(self.raiz, "⏳ Muestra sin recoger",
                          f"{e.get('paciente', '')} — {e.get('examen', '')}\nSe recordará "
                          f"{nx.hora_corta(e.get('aviso_laboratorio', 0))} · registró {e.get('creado_por', '')}",
                          NARANJA)
                else:
                    Aviso(self.raiz, "🧪 Nuevo examen pendiente",
                          f"{e.get('paciente', '')} — {e.get('examen', '')}\nSe recordará "
                          f"{nx.fecha_corta(e.get('recordar', ''))} · registró {e.get('creado_por', '')}")
        for k in leidos_ahora:
            e = lista[k]
            if e.get("leido_por") != self.autor:
                Aviso(self.raiz, "✔ Examen leído", f"{e.get('paciente', '')} — {e.get('examen', '')}\n"
                                                    f"por {e.get('leido_por', '')}", VERDE, 6)
        self.refrescar()

    def _ev_conexion(self, datos):
        ok, error = datos
        nuevo = ("Conectado al asistente", VERDE) if ok else (error, AMBAR)
        if nuevo != self.estado_texto:
            self.estado_texto = nuevo
            if isinstance(self.vista, Panel):
                self.vista.pintar_estado()

    def _ev_direccion(self, direccion: str):
        """El PC del asistente cambió de dirección en el Wi-Fi: se recuerda la nueva."""
        self.config["direccion"] = direccion
        escribir_json(CONFIG, self.config)

    def _ev_guardado(self, datos):
        formulario, error = datos
        if formulario.winfo_exists():
            formulario.terminado(error)
        if not error and self.vigia:
            self.vigia.ahora()

    def _ev_leido(self, datos):
        k, error = datos
        if error:
            messagebox.showerror(NOMBRE_APP, f"No se pudo guardar el cambio:\n{error}")
        if self.vigia:
            self.vigia.ahora()

    # ---- acciones
    def _enviar(self, k: str, cambio: dict, llamar):
        if k not in self.examenes or self.vigia is None:
            return
        self.examenes[k] = {**self.examenes[k], **cambio}  # se ve de inmediato
        self.refrescar()

        def subir():
            try:
                llamar(self.vigia.cliente())
                self.eventos.put(("leido", (k, "")))
            except nx.ErrorRed as e:
                self.eventos.put(("leido", (k, str(e))))

        threading.Thread(target=subir, daemon=True).start()

    def marcar_leido(self, k: str):
        self._enviar(k, {"estado": "leido", "leido_por": self.autor, "leido_en": nx.ahora_ms()},
                     lambda c: c.marcar_leido(k, self.autor))

    def marcar_sin_recoger(self, k: str):
        """El laboratorio aún no se lleva la muestra: sale de la alerta y se recuerda en 7 horas."""
        self._enviar(k, nx.marcar_sin_recoger({}), lambda c: c.marcar_sin_recoger(k, self.autor))
        Aviso(self.raiz, "⏳ Muestra sin recoger", f"Se le recordará en {nx.HORAS_LABORATORIO} horas. Si sigue sin "
                                                   "reportarse, mañana sale como ⚠ PRIORITARIO.", NARANJA, 7)

    def borrar(self, k: str):
        e = self.examenes.get(k)
        if not e or self.vigia is None:
            return
        if not messagebox.askyesno(NOMBRE_APP, f"¿Quitar {e.get('paciente', '')} — {e.get('examen', '')}?\n\n"
                                               "Se quita para todos los doctores."):
            return
        self.examenes.pop(k, None)
        self.refrescar()

        def subir():
            try:
                self.vigia.cliente().borrar(k, self.autor)
                self.eventos.put(("leido", (k, "")))
            except nx.ErrorRed as err:
                self.eventos.put(("leido", (k, str(err))))

        threading.Thread(target=subir, daemon=True).start()

    # ---- actualizaciones
    def buscar_version(self, avisar: bool = False):
        def trabajo():
            try:
                self.eventos.put(("version", (buscar_actualizacion(), "", avisar)))
            except Exception as e:  # noqa: BLE001 - sin internet, GitHub caído…
                self.eventos.put(("version", (None, str(e), avisar)))

        threading.Thread(target=trabajo, daemon=True).start()
        if not avisar:
            self.raiz.after(6 * 3600 * 1000, self.buscar_version)

    def _ev_version(self, datos):
        nueva, error, avisar = datos
        if nueva and nueva != self.version_nueva:
            self.version_nueva = nueva
            if isinstance(self.vista, Panel):
                self.vista.pintar_actualizacion()
            Aviso(self.raiz, "🔄 Nueva versión", f"Ya está disponible Exámenes Vet {nueva[0]}. Toque «Actualizar» "
                                                "en la ventana de la app.", ACENTO, 12)
        if avisar and not nueva:
            if error:
                messagebox.showwarning(NOMBRE_APP, f"No se pudo consultar si hay versiones nuevas. Revise la conexión "
                                                   f"a internet.\n\n({error[:120]})")
            else:
                messagebox.showinfo(NOMBRE_APP, f"Ya tiene la versión más reciente ({VERSION}).")
        elif avisar and nueva:
            self.actualizar()

    def actualizar(self):
        if not self.version_nueva:
            self.buscar_version(avisar=True)
            return
        version, enlace = self.version_nueva
        if not messagebox.askyesno(NOMBRE_APP, f"Hay una versión nueva: {version}.\n\nSe descarga e instala sola; la "
                                               "app se cierra un momento y se vuelve a abrir. Se conservan la "
                                               "conexión y los exámenes.\n\n¿Actualizar ahora?"):
            return
        if isinstance(self.vista, Panel):
            self.vista.boton_actualizar.configure(text="⬇  Descargando…", state="disabled")

        def trabajo():
            import shutil
            import tempfile
            import urllib.request

            try:
                destino = Path(tempfile.gettempdir()) / f"Instalar_ExamenesVet_{version}.exe"
                pedido = urllib.request.Request(enlace, headers={"User-Agent": "ExamenesVet"})
                if not enlace_permitido(enlace):
                    raise RuntimeError("El enlace de la actualización no es el oficial.")
                with urllib.request.urlopen(pedido, timeout=120) as r, open(destino, "wb") as f:
                    shutil.copyfileobj(r, f)
                verificar_instalador(str(destino), enlace)
                self.eventos.put(("descargado", (str(destino), "")))
            except Exception as e:  # noqa: BLE001 - se muestra al doctor
                self.eventos.put(("descargado", (None, str(e))))

        threading.Thread(target=trabajo, daemon=True).start()

    def _ev_descargado(self, datos):
        ruta, error = datos
        if error:
            if isinstance(self.vista, Panel):
                self.vista.pintar_actualizacion()
            messagebox.showerror(NOMBRE_APP, f"No se pudo descargar la actualización:\n{error[:200]}")
            return
        # El instalador cierra la app, se instala sin preguntar nada y la vuelve a abrir.
        subprocess.Popen([ruta, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/ABRIR=1"], close_fds=True)
        self.raiz.after(500, self.raiz.destroy)

    def marcar_recogido(self, k: str):
        e = self.examenes.get(k, {})
        self._enviar(k, {"sin_recoger": False,
                         "recordar": (date.today() + timedelta(days=nx.dias_examen(e))).isoformat()},
                     lambda c: c.marcar_recogido(k, self.autor))

    def refrescar(self):
        self._ultimos_por_leer = tuple(k for k, _e in self.por_leer)
        if isinstance(self.vista, Panel):
            self.vista.pintar()
        self.revisar_alerta()

    def revisar_alerta(self):
        if self.vigia is None:
            return
        if self.por_leer:
            if self.alerta is None or not self.alerta.winfo_exists():
                self.alerta = Alerta(self)
            else:
                self.alerta.pintar()
        elif self.alerta is not None:
            self.alerta.destroy()
            self.alerta = None
            Aviso(self.raiz, "✔ Todo al día", "No quedan exámenes por leer hoy.", VERDE, 5)

    def reloj(self):
        """Cada 30 s: al cambiar el día o al cumplirse las 7 horas de una muestra sin recoger, la alerta se
        actualiza sola."""
        hoy = date.today().isoformat()
        if getattr(self, "_hoy", hoy) != hoy or tuple(k for k, _e in self.por_leer) != self._ultimos_por_leer:
            if any(nx.sin_recoger(self.examenes[k]) for k, _e in self.por_leer if k not in self._ultimos_por_leer):
                Aviso(self.raiz, "⏳ Recordatorio de laboratorio",
                      "Una muestra lleva 7 horas sin que el laboratorio se la lleve.", NARANJA, 12)
            self.refrescar()
        self._hoy = hoy
        self.raiz.after(30_000, self.reloj)


class Panel(ctk.CTkFrame):
    PESTANAS = ("Por leer hoy", "En camino", "Leídos")

    def __init__(self, app: App):
        super().__init__(app.raiz, fg_color=FONDO)
        self.app = app
        Degradado(self, (ACENTO, VIOLETA), 4).pack(fill="x")
        cabecera = ctk.CTkFrame(self, fg_color="transparent")
        cabecera.pack(fill="x", padx=18, pady=(16, 6))
        ctk.CTkLabel(cabecera, text="🧪", font=fuente(22), width=48, height=48, corner_radius=14,
                     fg_color=mezclar(FONDO, ACENTO, 0.2)).pack(side="left")
        textos = ctk.CTkFrame(cabecera, fg_color="transparent")
        textos.pack(side="left", padx=12)
        ctk.CTkLabel(textos, text="Exámenes Vet", font=fuente(20, "bold"), text_color=TEXTO, anchor="w").pack(
            anchor="w")
        self.estado = ctk.CTkLabel(textos, text="", font=fuente(11), text_color=SUAVE, anchor="w")
        self.estado.pack(anchor="w")
        # Botón resaltado: solo aparece cuando hay una versión nueva
        self.boton_actualizar = boton(self, "🔄  Actualizar", VERDE, app.actualizar, alto=42)
        self.ancla_actualizar = cabecera

        # Contadores
        cifras = ctk.CTkFrame(self, fg_color="transparent")
        cifras.pack(fill="x", padx=14, pady=(8, 4))
        self.cifras: dict[str, ctk.CTkLabel] = {}
        for i, (clave, texto, color) in enumerate((("hoy", "Por leer hoy", ROJO), ("camino", "En camino", ACENTO),
                                                   ("lab", "Sin recoger", NARANJA))):
            caja = ctk.CTkFrame(cifras, fg_color=PANEL, corner_radius=16, border_width=1, border_color=BORDE,
                                cursor="hand2")
            caja.grid(row=0, column=i, sticky="ew", padx=4)
            cifras.grid_columnconfigure(i, weight=1)
            numero = ctk.CTkLabel(caja, text="0", font=fuente(26, "bold"), text_color=color)
            numero.pack(anchor="w", padx=14, pady=(10, 0))
            nombre = ctk.CTkLabel(caja, text=texto, font=fuente(11), text_color=SUAVE)
            nombre.pack(anchor="w", padx=14, pady=(0, 10))
            self.cifras[clave] = numero
            destino = "Por leer hoy" if clave == "hoy" else "En camino"
            for w in (caja, numero, nombre):
                w.bind("<Button-1>", lambda _e, d=destino: self.cambiar(d))

        # Acciones
        acciones = ctk.CTkFrame(self, fg_color="transparent")
        acciones.pack(fill="x", padx=18, pady=(10, 4))
        boton(acciones, "＋  Examen pendiente", ACENTO, lambda: Formulario(app), alto=46).grid(
            row=0, column=0, sticky="ew", padx=(0, 5))
        boton(acciones, "🔍  Ecografía", VIOLETA, lambda: Formulario(app, ecografia=True), alto=46).grid(
            row=0, column=1, sticky="ew", padx=(5, 0))
        acciones.grid_columnconfigure((0, 1), weight=1)

        self.pestana = ctk.StringVar(value=self.PESTANAS[0])
        self.selector = ctk.CTkSegmentedButton(self, values=list(self.PESTANAS), variable=self.pestana,
                                               command=lambda _v: self.pintar(), height=36, corner_radius=18,
                                               font=fuente(12, "bold"), fg_color=PANEL,
                                               selected_color=mezclar(PANEL, ACENTO, 0.35),
                                               selected_hover_color=mezclar(PANEL, ACENTO, 0.45),
                                               unselected_color=PANEL, unselected_hover_color=PANEL_2,
                                               text_color=TEXTO)
        self.selector.pack(fill="x", padx=18, pady=(14, 4))
        self.lista = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.lista.pack(fill="both", expand=True, padx=10, pady=6)

        pie = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0)
        pie.pack(fill="x", side="bottom")
        iniciales = "".join(p[:1] for p in app.autor.replace(".", " ").split()[-2:]).upper() or "D"
        ctk.CTkLabel(pie, text=iniciales, width=30, height=30, corner_radius=15, font=fuente(11, "bold"),
                     fg_color=mezclar(PANEL, VIOLETA, 0.35), text_color=TEXTO).pack(side="left", padx=(14, 8), pady=8)
        ctk.CTkLabel(pie, text=f"{app.autor}  ·  v{VERSION}", font=fuente(11), text_color=SUAVE).pack(side="left")
        salir = ctk.CTkLabel(pie, text="Desconectar", font=ctk.CTkFont(family="Segoe UI", size=11, underline=True),
                             text_color=SUAVE, cursor="hand2")
        salir.pack(side="right", padx=14)
        salir.bind("<Button-1>", lambda _e: app.desconectar())
        buscar = ctk.CTkLabel(pie, text="Buscar actualizaciones", text_color=SUAVE, cursor="hand2",
                              font=ctk.CTkFont(family="Segoe UI", size=11, underline=True))
        buscar.pack(side="right", padx=(0, 4))
        buscar.bind("<Button-1>", lambda _e: app.actualizar())
        self.pintar()
        self.pintar_actualizacion()

    def pintar_actualizacion(self):
        nueva = self.app.version_nueva
        if nueva:
            self.boton_actualizar.configure(text=f"🔄  Actualizar a la versión {nueva[0]}", state="normal")
            self.boton_actualizar.pack(fill="x", padx=18, pady=(4, 2), after=self.ancla_actualizar)
        else:
            self.boton_actualizar.pack_forget()

    def cambiar(self, pestana: str):
        self.pestana.set(pestana)
        self.pintar()

    def pintar_estado(self):
        texto, color = self.app.estado_texto
        self.estado.configure(text=f"●  {texto} · código {self.app.config.get('codigo', '')}", text_color=color)

    def pintar(self):
        self.pintar_estado()
        examenes = self.app.examenes
        hoy, despues, listos = self.app.por_leer, nx.proximos(examenes), nx.leidos(examenes)[:15]
        self.cifras["hoy"].configure(text=str(len(hoy)), text_color=ROJO if hoy else SUAVE)
        self.cifras["camino"].configure(text=str(len(despues)))
        sin = sum(1 for e in examenes.values() if nx.sin_recoger(e))
        self.cifras["lab"].configure(text=str(sin), text_color=NARANJA if sin else SUAVE)
        for w in self.lista.winfo_children():
            w.destroy()
        pestana = self.pestana.get()
        if pestana == "Por leer hoy":
            if not hoy:
                vacio(self.lista, "✨", "Nada por leer hoy")
            for k, e in hoy:
                tarjeta_examen(self.lista, self.app, k, e, "hoy")
        elif pestana == "En camino":
            if not despues:
                vacio(self.lista, "📭", "Sin resultados en camino")
            for k, e in despues:
                tarjeta_examen(self.lista, self.app, k, e, "proximo")
        else:
            if not listos:
                vacio(self.lista, "🗂", "Aún no hay exámenes leídos")
            for k, e in listos:
                tarjeta_examen(self.lista, self.app, k, e, "leido")


def main():
    if not una_sola_vez():
        return
    DATOS.mkdir(parents=True, exist_ok=True)
    abrir_al_encender()
    ctk.set_appearance_mode("light")
    raiz = ctk.CTk()
    app = App(raiz)
    app.llamado = Llamado(raiz, app.mostrar_ventana)
    if "--minimizado" in sys.argv:  # al encender el PC: minimizada en la barra de tareas; sale la alerta si hay algo
        raiz.update()  # (primero se dibuja: si se minimiza antes, Windows la deja invisible y fuera de la barra)
        raiz.iconify()
    raiz.mainloop()


if __name__ == "__main__":
    main()
