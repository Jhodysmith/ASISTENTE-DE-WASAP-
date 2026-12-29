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
import sys
import threading
import tkinter as tk
from datetime import date, datetime
from pathlib import Path
from tkinter import messagebox

import customtkinter as ctk

import red_examenes as nx

VERSION = "1.0.1"
NOMBRE_APP = "Exámenes Vet"
DATOS = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ExamenesVet"
CONFIG = DATOS / "config.json"
CACHE = DATOS / "examenes.json"  # última lista recibida: la alerta sale aunque no haya internet al encender
CARPETA = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

FONDO, PANEL, PANEL_2 = "#050B16", "#0A1626", "#10233A"
TEXTO, SUAVE, BORDE = "#EAF2FF", "#8CA2BC", "#1F3A5A"
ACENTO, VERDE, AMBAR, ROJO = "#22C3EE", "#12B886", "#F5A524", "#F04461"
REAPARECER_MIN = 15  # la alerta reducida vuelve a abrirse sola a los 15 minutos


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


def una_sola_vez() -> bool:
    """Evita abrir la app dos veces (p. ej. al encender y otra vez a mano)."""
    if os.name != "nt":
        return True
    ctypes.windll.kernel32.CreateMutexW(None, False, "ExamenesVet_unica")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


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


# ---------------------------------------------------------------- Conectar

class Conectar(ctk.CTkFrame):
    """Primera vez: el código que muestra el asistente principal y el nombre del doctor."""

    def __init__(self, app: "App"):
        super().__init__(app.raiz, fg_color=FONDO)
        self.app = app
        ctk.CTkLabel(self, text="🧪", font=fuente(46)).pack(pady=(36, 4))
        ctk.CTkLabel(self, text="Conectar con el asistente", font=fuente(20, "bold"), text_color=TEXTO).pack()
        ctk.CTkLabel(self, text="En el asistente principal abra ⚙ Configuración › 🩺 Conectar doctores\n"
                                "y escriba aquí el código que aparece.", font=fuente(12), text_color=SUAVE,
                     justify="center").pack(pady=(6, 22))
        caja = dict(height=44, corner_radius=12, fg_color=PANEL, border_color=BORDE, text_color=TEXTO)
        ctk.CTkLabel(self, text="Código de conexión", font=fuente(12, "bold"), text_color=SUAVE).pack(anchor="w", padx=40)
        self.codigo = ctk.CTkEntry(self, placeholder_text="Ej. K7P2-Q9XM", font=fuente(18, "bold"), justify="center",
                                   **caja)
        self.codigo.pack(fill="x", padx=40, pady=(4, 14))
        ctk.CTkLabel(self, text="Su nombre (así verán quién leyó cada examen)", font=fuente(12, "bold"),
                     text_color=SUAVE).pack(anchor="w", padx=40)
        self.nombre = ctk.CTkEntry(self, placeholder_text="Ej. Dra. Ana Gómez", font=fuente(14), **caja)
        self.nombre.pack(fill="x", padx=40, pady=(4, 8))
        self.etiqueta_direccion = ctk.CTkLabel(self, text="Dirección del PC del asistente (solo si no lo encuentra solo)",
                                               font=fuente(12, "bold"), text_color=SUAVE)
        self.direccion = ctk.CTkEntry(self, placeholder_text="Ej. 192.168.1.20:47820", font=fuente(14), **caja)
        self.error = ctk.CTkLabel(self, text="", font=fuente(12), text_color=ROJO, wraplength=320)
        self.error.pack(pady=4)
        self.boton = ctk.CTkButton(self, text="Conectar", height=46, corner_radius=23, font=fuente(15, "bold"),
                                   fg_color=ACENTO, hover_color="#0EA5C9", text_color="#04121F", command=self.conectar)
        self.boton.pack(fill="x", padx=40, pady=(6, 0))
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
        self.boton.configure(state="normal", text="Conectar")
        self.error.configure(text=error)
        if error and not self.direccion.winfo_ismapped():  # por si la red no deja buscarlo: se puede escribir
            self.etiqueta_direccion.pack(anchor="w", padx=40, before=self.error)
            self.direccion.pack(fill="x", padx=40, pady=(4, 4), before=self.error)


# ---------------------------------------------------------------- Formulario

class Formulario(ctk.CTkToplevel):
    """Cargar un examen pendiente o un reporte de ecografía."""

    def __init__(self, app: "App", ecografia: bool = False):
        super().__init__(app.raiz, fg_color=FONDO)
        self.app = app
        self.title("Reporte de ecografía" if ecografia else "Cargar examen pendiente")
        self.geometry("420x560")
        self.resizable(False, False)
        self.transient(app.raiz)
        self.after(150, self.grab_set)
        self.after(200, lambda: self.iconbitmap(str(CARPETA / "icono.ico")) if (CARPETA / "icono.ico").exists() else None)
        ctk.CTkLabel(self, text=("🩻  Reporte de ecografía" if ecografia else "🧪  Examen pendiente"),
                     font=fuente(19, "bold"), text_color=TEXTO).pack(anchor="w", padx=26, pady=(22, 2))
        ctk.CTkLabel(self, text="Les llegará a todos los doctores conectados y se recordará el día de leerlo.",
                     font=fuente(12), text_color=SUAVE, wraplength=370, justify="left").pack(anchor="w", padx=26)
        caja = dict(height=40, corner_radius=10, fg_color=PANEL, border_color=BORDE, text_color=TEXTO, font=fuente(14))
        self.campos: dict[str, ctk.CTkEntry] = {}

        def campo(clave, etiqueta, ayuda=""):
            ctk.CTkLabel(self, text=etiqueta, font=fuente(12, "bold"), text_color=SUAVE).pack(anchor="w", padx=26,
                                                                                               pady=(12, 2))
            e = ctk.CTkEntry(self, placeholder_text=ayuda, **caja)
            e.pack(fill="x", padx=26)
            self.campos[clave] = e
            return e

        campo("paciente", "Nombre del paciente (mascota) *", "Ej. Luna").focus()
        campo("propietario", "Propietario", "Opcional")
        ctk.CTkLabel(self, text="Examen *", font=fuente(12, "bold"), text_color=SUAVE).pack(anchor="w", padx=26,
                                                                                         pady=(12, 2))
        self.examen = ctk.CTkComboBox(self, values=nx.TIPOS_EXAMEN, command=lambda _v: self.actualizar_aviso(),
                                      height=40, corner_radius=10, fg_color=PANEL, border_color=BORDE,
                                      button_color=BORDE, text_color=TEXTO, font=fuente(14),
                                      dropdown_fg_color=PANEL, dropdown_text_color=TEXTO)
        self.examen.pack(fill="x", padx=26)
        self.examen.set("Ecografía" if ecografia else "")
        self.examen.bind("<KeyRelease>", lambda _e: self.actualizar_aviso())
        campo("fecha", "Fecha de la muestra / del estudio", "dd/mm/aaaa").insert(0, date.today().strftime("%d/%m/%Y"))
        campo("nota", "Nota", "Opcional")
        self.aviso = ctk.CTkLabel(self, text="", font=fuente(12), text_color=ACENTO, wraplength=370, justify="left")
        self.aviso.pack(anchor="w", padx=26, pady=(10, 0))
        self.error = ctk.CTkLabel(self, text="", font=fuente(12), text_color=ROJO)
        self.error.pack(anchor="w", padx=26)
        self.boton = ctk.CTkButton(self, text="Guardar y avisar", height=44, corner_radius=22, font=fuente(15, "bold"),
                                   fg_color=ACENTO, hover_color="#0EA5C9", text_color="#04121F", command=self.guardar)
        self.boton.pack(fill="x", padx=26, pady=(8, 18))
        self.actualizar_aviso()

    def actualizar_aviso(self):
        examen = self.examen.get().strip()
        self.aviso.configure(text=f"🔔 Se recordará {cuando_recordar(examen)}." if examen else "")

    def guardar(self):
        paciente, examen = self.campos["paciente"].get().strip(), self.examen.get().strip()
        fecha = leer_fecha(self.campos["fecha"].get())
        if not paciente or not examen:
            self.error.configure(text="Escriba el paciente y el examen.")
            return
        if not fecha:
            self.error.configure(text="La fecha debe ser como 28/12/2026.")
            return
        self.boton.configure(state="disabled", text="Guardando…")
        datos = (paciente, examen, fecha, self.app.autor, self.campos["propietario"].get(), self.campos["nota"].get())

        def subir():
            try:
                self.app.vigia.cliente().agregar(*datos)
                self.app.eventos.put(("guardado", (self, "")))
            except nx.ErrorRed as e:
                self.app.eventos.put(("guardado", (self, str(e))))

        threading.Thread(target=subir, daemon=True).start()

    def terminado(self, error: str):
        if error:
            self.boton.configure(state="normal", text="Guardar y avisar")
            self.error.configure(text=error)
            return
        self.destroy()


# ---------------------------------------------------------------- Alerta y avisos

def fila_examen(padre, e: dict, boton=None, detalle: str = "") -> ctk.CTkFrame:
    tarjeta = ctk.CTkFrame(padre, fg_color=PANEL, corner_radius=14, border_width=1, border_color=BORDE)
    tarjeta.pack(fill="x", padx=4, pady=4)
    if boton:  # (antes que el texto, para que siempre tenga su espacio)
        boton(tarjeta).pack(side="right", padx=12)
    izquierda = ctk.CTkFrame(tarjeta, fg_color="transparent")
    izquierda.pack(side="left", fill="both", expand=True, padx=14, pady=10)
    ctk.CTkLabel(izquierda, text=e.get("paciente", "?"), font=fuente(15, "bold"), text_color=TEXTO,
                 anchor="w").pack(fill="x")
    examen = e.get("examen", "")
    color = AMBAR if nx.dias_para_recordar(examen) == 10 else ACENTO
    ctk.CTkLabel(izquierda, text=examen, font=fuente(13, "bold"), text_color=color, anchor="w").pack(fill="x")
    lineas = []
    if e.get("propietario"):
        lineas.append(f"Propietario: {e['propietario']}")
    if e.get("origen") == "whatsapp" and not detalle:
        detalle = "📱 Pedido por el cliente por WhatsApp"
    lineas.append(detalle or f"Muestra del {texto_fecha(e.get('fecha_muestra', ''))} · registró {e.get('creado_por', '')}")
    if e.get("nota"):
        lineas.append(f"Nota: {e['nota']}")
    ctk.CTkLabel(izquierda, text="\n".join(lineas), font=fuente(11), text_color=SUAVE, anchor="w", justify="left",
                 wraplength=260).pack(fill="x")
    return tarjeta


class Alerta(ctk.CTkToplevel):
    """Ventana emergente con los exámenes por leer hoy. Queda encima de todo y no se puede cerrar: solo se quita
    cuando todos están marcados como leídos. "Reducir" la deja como una pastilla que vuelve a abrirse sola."""

    def __init__(self, app: "App"):
        super().__init__(app.raiz, fg_color=FONDO)
        self.app = app
        self.title("Exámenes por leer hoy")
        self.attributes("-topmost", True)
        self.protocol("WM_DELETE_WINDOW", self.reducir)  # la X no la cierra: la reduce
        self.after(200, lambda: self.iconbitmap(str(CARPETA / "icono.ico")) if (CARPETA / "icono.ico").exists() else None)
        self.minsize(460, 360)
        ancho, alto = 500, 560
        x = self.winfo_screenwidth() - ancho - 40
        self.geometry(f"{ancho}x{alto}+{max(0, x)}+60")
        cabecera = ctk.CTkFrame(self, fg_color="#2A1220", corner_radius=0)
        cabecera.pack(fill="x")
        self.titulo = ctk.CTkLabel(cabecera, text="", font=fuente(19, "bold"), text_color="#FFD7DF")
        self.titulo.pack(anchor="w", padx=22, pady=(16, 0))
        ctk.CTkLabel(cabecera, text="Esta ventana se quita cuando todos los exámenes estén leídos.", font=fuente(12),
                     text_color="#F2A7B6").pack(anchor="w", padx=22, pady=(2, 14))
        self.lista = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.lista.pack(fill="both", expand=True, padx=12, pady=10)
        pie = ctk.CTkFrame(self, fg_color="transparent")
        pie.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkButton(pie, text=f"Reducir ({REAPARECER_MIN} min)", height=36, corner_radius=18, font=fuente(12),
                      fg_color=PANEL_2, hover_color=BORDE, text_color=SUAVE, command=self.reducir).pack(side="right")
        self.pastilla: tk.Toplevel | None = None
        self._reabrir = None
        self.pintar()
        self.vigilar_frente()

    def pintar(self):
        pendientes = self.app.por_leer
        n = len(pendientes)
        self.titulo.configure(text=f"🔔  {n} {'exámenes' if n != 1 else 'examen'} por leer hoy")
        for w in self.lista.winfo_children():
            w.destroy()
        for k, e in pendientes:
            dias = (date.today() - date.fromisoformat(e.get("recordar", date.today().isoformat()))).days
            atraso = f" · ⚠ desde hace {dias} día{'s' if dias != 1 else ''}" if dias > 0 else ""
            origen = ("📱 Pedido por el cliente por WhatsApp" if e.get("origen") == "whatsapp" else
                      f"Muestra del {texto_fecha(e.get('fecha_muestra', ''))} · registró {e.get('creado_por', '')}")
            fila_examen(self.lista, e, lambda t, k=k: ctk.CTkButton(
                t, text="✔  Leído", width=96, height=38, corner_radius=19, font=fuente(13, "bold"), fg_color=VERDE,
                hover_color="#0E9F74", text_color="white", command=lambda: self.app.marcar_leido(k)),
                detalle=origen + atraso)
        if self.pastilla:
            self.pastilla.texto.configure(text=f"🔔  {n} por leer")

    def vigilar_frente(self):
        """Si la minimizan, vuelve a aparecer (solo se puede reducir con el botón)."""
        if not self.winfo_exists():
            return
        if self.pastilla is None and self.state() == "iconic":
            self.deiconify()
            self.lift()
        self.after(3000, self.vigilar_frente)

    def reducir(self):
        if self.pastilla is not None:
            return
        self.withdraw()
        p = self.pastilla = tk.Toplevel(self)
        p.overrideredirect(True)
        p.attributes("-topmost", True)
        p.configure(bg="#2A1220")
        p.texto = tk.Label(p, text=f"🔔  {len(self.app.por_leer)} por leer", font=("Segoe UI", 12, "bold"),
                           fg="#FFD7DF", bg="#2A1220", padx=16, pady=10, cursor="hand2")
        p.texto.pack()
        p.update_idletasks()
        p.geometry(f"+{p.winfo_screenwidth() - p.winfo_reqwidth() - 24}+"
                   f"{p.winfo_screenheight() - p.winfo_reqheight() - 70}")
        p.texto.bind("<Button-1>", lambda _e: self.abrir())
        self._reabrir = self.after(REAPARECER_MIN * 60 * 1000, self.abrir)

    def abrir(self):
        if self._reabrir:
            self.after_cancel(self._reabrir)
            self._reabrir = None
        if self.pastilla is not None:
            self.pastilla.destroy()
            self.pastilla = None
        self.deiconify()
        self.attributes("-topmost", True)
        self.lift()
        self.focus_force()


class Aviso(tk.Toplevel):
    """Aviso corto abajo a la derecha (examen nuevo registrado, examen leído por otro doctor)."""

    abiertos: list["Aviso"] = []

    def __init__(self, raiz, titulo: str, texto: str, color: str = ACENTO, segundos: int = 9):
        super().__init__(raiz)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg=color)
        marco = tk.Frame(self, bg=PANEL)
        marco.pack(padx=(4, 0), pady=0)
        tk.Label(marco, text=titulo, font=("Segoe UI", 11, "bold"), fg=color, bg=PANEL, anchor="w").pack(
            fill="x", padx=14, pady=(10, 0))
        tk.Label(marco, text=texto, font=("Segoe UI", 11), fg=TEXTO, bg=PANEL, anchor="w", justify="left",
                 wraplength=300).pack(fill="x", padx=14, pady=(2, 12))
        self.update_idletasks()
        ancho, alto = max(320, self.winfo_reqwidth()), self.winfo_reqheight()
        Aviso.abiertos = [a for a in Aviso.abiertos if a.winfo_exists()]
        abajo = self.winfo_screenheight() - 70 - sum(a.winfo_height() + 10 for a in Aviso.abiertos)
        self.geometry(f"{ancho}x{alto}+{self.winfo_screenwidth() - ancho - 24}+{abajo - alto}")
        Aviso.abiertos.append(self)
        self.bind("<Button-1>", lambda _e: self.destroy())
        for w in marco.winfo_children():
            w.bind("<Button-1>", lambda _e: self.destroy())
        self.after(segundos * 1000, lambda: self.winfo_exists() and self.destroy())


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
        raiz.title(NOMBRE_APP)
        raiz.geometry("430x640")
        raiz.minsize(380, 480)
        raiz.configure(fg_color=FONDO)
        if (CARPETA / "icono.ico").exists():
            raiz.iconbitmap(str(CARPETA / "icono.ico"))
        if self.config.get("codigo") and self.config.get("nombre"):
            self.iniciar()
        else:
            self.mostrar(Conectar(self))
        self.atender()
        self.reloj()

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
                if e.get("origen") == "whatsapp":
                    Aviso(self.raiz, "📱 Solicitud por WhatsApp",
                          f"{e.get('paciente', '')} — {e.get('examen', '')}\nPropietario {e.get('propietario', '')}"
                          + (f" · {e['nota']}" if e.get("nota") else ""), ROJO)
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
            messagebox.showerror(NOMBRE_APP, f"No se pudo marcar como leído:\n{error}")
        if self.vigia:
            self.vigia.ahora()

    # ---- acciones
    def marcar_leido(self, k: str):
        if k not in self.examenes or self.vigia is None:
            return
        self.examenes[k] = {**self.examenes[k], "estado": "leido", "leido_por": self.autor}  # se ve de inmediato
        self.refrescar()

        def subir():
            try:
                self.vigia.cliente().marcar_leido(k, self.autor)
                self.eventos.put(("leido", (k, "")))
            except nx.ErrorRed as e:
                self.eventos.put(("leido", (k, str(e))))

        threading.Thread(target=subir, daemon=True).start()

    def refrescar(self):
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
            if self.alerta.pastilla:
                self.alerta.pastilla.destroy()
            self.alerta.destroy()
            self.alerta = None
            Aviso(self.raiz, "✔ Todo al día", "No quedan exámenes por leer hoy.", VERDE, 5)

    def reloj(self):
        """Cada minuto: al cambiar el día, los pendientes de hoy aparecen solos."""
        hoy = date.today().isoformat()
        if getattr(self, "_hoy", hoy) != hoy:
            self.refrescar()
        self._hoy = hoy
        self.raiz.after(60_000, self.reloj)


class Panel(ctk.CTkFrame):
    def __init__(self, app: App):
        super().__init__(app.raiz, fg_color=FONDO)
        self.app = app
        cabecera = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0)
        cabecera.pack(fill="x")
        ctk.CTkLabel(cabecera, text="🧪  Exámenes", font=fuente(20, "bold"), text_color=TEXTO).pack(
            anchor="w", padx=20, pady=(16, 0))
        self.estado = ctk.CTkLabel(cabecera, text="", font=fuente(12), text_color=SUAVE)
        self.estado.pack(anchor="w", padx=20, pady=(0, 14))
        botones = ctk.CTkFrame(self, fg_color="transparent")
        botones.pack(fill="x", padx=16, pady=(14, 4))
        estilo = dict(height=44, corner_radius=14, font=fuente(13, "bold"))
        ctk.CTkButton(botones, text="＋  Cargar examen pendiente", fg_color=ACENTO, hover_color="#0EA5C9",
                      text_color="#04121F", command=lambda: Formulario(app), **estilo).pack(fill="x", pady=3)
        ctk.CTkButton(botones, text="🩻  Reporte de ecografía", fg_color=PANEL_2, hover_color=BORDE,
                      border_width=1, border_color=ACENTO, text_color=TEXTO,
                      command=lambda: Formulario(app, ecografia=True), **estilo).pack(fill="x", pady=3)
        self.lista = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.lista.pack(fill="both", expand=True, padx=10, pady=8)
        pie = ctk.CTkFrame(self, fg_color="transparent")
        pie.pack(fill="x", padx=16, pady=(0, 10))
        ctk.CTkLabel(pie, text=f"{app.autor} · v{VERSION}", font=fuente(11), text_color=SUAVE).pack(side="left")
        boton = ctk.CTkLabel(pie, text="Desconectar", font=ctk.CTkFont(family="Segoe UI", size=11, underline=True),
                             text_color=SUAVE, cursor="hand2")
        boton.pack(side="right")
        boton.bind("<Button-1>", lambda _e: app.desconectar())
        self.pintar()

    def pintar_estado(self):
        texto, color = self.app.estado_texto
        self.estado.configure(text=f"●  {texto} · código {self.app.config.get('codigo', '')}", text_color=color)

    def titulo(self, texto: str, color: str = SUAVE):
        ctk.CTkLabel(self.lista, text=texto, font=fuente(12, "bold"), text_color=color, anchor="w").pack(
            fill="x", padx=6, pady=(12, 2))

    def pintar(self):
        self.pintar_estado()
        for w in self.lista.winfo_children():
            w.destroy()
        hoy, despues, listos = self.app.por_leer, nx.proximos(self.app.examenes), nx.leidos(self.app.examenes)[:8]
        self.titulo(f"POR LEER HOY ({len(hoy)})", ROJO if hoy else SUAVE)
        if not hoy:
            ctk.CTkLabel(self.lista, text="Nada por leer hoy ✔", font=fuente(12), text_color=SUAVE).pack(anchor="w", padx=8)
        for k, e in hoy:
            fila_examen(self.lista, e, lambda t, k=k: ctk.CTkButton(
                t, text="✔ Leído", width=80, height=34, corner_radius=17, font=fuente(12, "bold"), fg_color=VERDE,
                hover_color="#0E9F74", text_color="white", command=lambda: self.app.marcar_leido(k)))
        self.titulo(f"PRÓXIMOS ({len(despues)})")
        if not despues:
            ctk.CTkLabel(self.lista, text="Sin resultados en camino", font=fuente(12), text_color=SUAVE).pack(
                anchor="w", padx=8)
        for _k, e in despues:
            fila_examen(self.lista, e, detalle=f"Se recordará {nx.fecha_corta(e.get('recordar', ''))} "
                                                f"({texto_fecha(e.get('recordar', ''))}) · registró {e.get('creado_por', '')}")
        if listos:
            self.titulo("LEÍDOS RECIENTEMENTE")
            for _k, e in listos:
                fila_examen(self.lista, e, detalle=f"✔ Leído por {e.get('leido_por', '')}")


def main():
    if not una_sola_vez():
        return
    DATOS.mkdir(parents=True, exist_ok=True)
    ctk.set_appearance_mode("dark")
    raiz = ctk.CTk()
    App(raiz)
    if "--minimizado" in sys.argv:  # al encender el PC: solo la alerta, si hay algo por leer
        raiz.iconify()
    raiz.mainloop()


if __name__ == "__main__":
    main()
