"""Asistente gratuito para responder mensajes de WhatsApp de forma formal y educada.

- Se vincula a tu WhatsApp escaneando un código QR (como WhatsApp Web).
- Cuando llega un mensaje, Google Gemini (capa gratuita) redacta una respuesta.
- Tú revisas el borrador, lo editas si quieres y pulsas "Enviar". Nada se envía sin tu aprobación.

Configuración: copia .env.example a .env y pon tu GEMINI_API_KEY (gratis en https://aistudio.google.com/apikey).
Inicio: doble clic en iniciar.bat
"""

import os
import sys
from pathlib import Path

# Carpeta del asistente: la del .exe cuando está instalado (PyInstaller), o la de este archivo.
CARPETA = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent

# Sin consola (pythonw o el .exe) no hay stdout/stderr y las librerías fallan al escribir: se usa un archivo de log.
if sys.stdout is None or sys.stderr is None:
    sys.stdout = sys.stderr = open(CARPETA / "asistente.log", "a", encoding="utf-8", buffering=1)

import hashlib
import json
import math
import logging
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import tkinter as tk
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from tkinter import filedialog, messagebox

import customtkinter as ctk
import red_examenes as rx
import qrcode
from PIL import Image, ImageTk
import tkinter.font as tkfont

from google import genai
from google.genai import errors, types
from neonize.client import NewClient
from neonize.events import ConnectedEv, DisconnectedEv, LoggedOutEv, MessageEv, PairStatusEv
from neonize.utils import build_jid
from neonize.utils.enum import ChatPresence, ChatPresenceMedia, VoteType

try:  # efecto translúcido de Windows 11 (opcional)
    import pywinstyles
except ImportError:
    pywinstyles = None

# Registro detallado de la conexión con WhatsApp (va a la consola o a asistente.log).
logging.getLogger("neonize.utils.log").setLevel(logging.INFO)
# La sesión se guarda fuera de OneDrive: la sincronización puede bloquear la base de datos mientras se usa.
SESION = Path(os.environ.get("LOCALAPPDATA", CARPETA)) / "AsistenteWhatsApp" / "whatsapp_sesion.sqlite3"
SESION.parent.mkdir(parents=True, exist_ok=True)
FOTOS = SESION.parent / "fotos"  # fotos de perfil de los clientes (solo en este computador)
EXAMENES = SESION.parent / "examenes.json"  # exámenes pendientes de lectura (solo en este PC)
WEB_EXAMENES = Path(getattr(sys, "_MEIPASS", CARPETA)) / "web_examenes"  # versión para celular
AUDIOS = SESION.parent / "audios"  # notas de voz recibidas (solo en este computador; se borran a los 30 días)
MAX_HISTORIAL = 20  # mensajes recientes de cada chat que se envían a Gemini como contexto
MENSAJES_VISIBLES = 30  # mensajes que se dibujan al abrir un chat (los anteriores, con "Ver mensajes anteriores")
MAX_TARJETAS = 80  # chats que se muestran en la lista (los demás, con la búsqueda)
RESPUESTAS = CARPETA / "respuestas.json"
MENU = CARPETA / "menu.json"
ESTADO_RECEPCION = SESION.parent / "recepcion.json"  # en qué paso del menú está cada cliente hoy
CONVERSACIONES = SESION.parent / "conversaciones.json"  # chats abiertos, se conservan al reiniciar
CONTACTOS_MANUALES = SESION.parent / "contactos_manuales.json"  # contactos a los que nunca se responde solo


def cargar_env(ruta: Path) -> None:
    """Carga variables simples CLAVE=valor desde un archivo .env (sin sobrescribir las existentes)."""
    if not ruta.exists():
        return
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        os.environ.setdefault(clave.strip(), valor.strip().strip('"').strip("'"))


cargar_env(CARPETA / ".env")

# ---- La clave de Gemini se guarda cifrada con Windows (DPAPI): solo este usuario, en este PC, puede leerla. Si
# alguien copia la carpeta del asistente a otro equipo, la clave no le sirve.
CLAVES_PROTEGIDAS = ("GEMINI_API_KEY",)
PREFIJO_CIFRADO = "dpapi:"


def _dpapi(datos: bytes, cifrar: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    entrada = Blob(len(datos), ctypes.cast(ctypes.create_string_buffer(datos, len(datos)), ctypes.POINTER(ctypes.c_char)))
    salida = Blob()
    funcion = ctypes.windll.crypt32.CryptProtectData if cifrar else ctypes.windll.crypt32.CryptUnprotectData
    if not funcion(ctypes.byref(entrada), None, None, None, None, 0x1, ctypes.byref(salida)):  # 0x1: sin ventanas
        raise OSError("DPAPI no pudo procesar la clave")
    try:
        return ctypes.string_at(salida.pbData, salida.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(salida.pbData)


def proteger(valor: str) -> str:
    import base64

    if sys.platform != "win32" or not valor:
        return valor
    try:
        return PREFIJO_CIFRADO + base64.b64encode(_dpapi(valor.encode("utf-8"), True)).decode("ascii")
    except (OSError, AttributeError, ValueError):
        return valor  # sin DPAPI se guarda como antes


def desproteger(valor: str) -> str:
    """Clave descifrada; '' si estaba cifrada en otro PC u otro usuario (entonces se vuelve a pedir)."""
    import base64

    if not valor.startswith(PREFIJO_CIFRADO):
        return valor
    try:
        return _dpapi(base64.b64decode(valor[len(PREFIJO_CIFRADO):]), False).decode("utf-8")
    except (OSError, AttributeError, ValueError):
        return ""


def abrir_claves_protegidas() -> None:
    """Descifra las claves del .env y cifra las que aún estuvieran a la vista (instalaciones anteriores)."""
    ruta = CARPETA / ".env"
    try:
        lineas = ruta.read_text(encoding="utf-8").splitlines() if ruta.exists() else []
    except OSError:
        return
    for nombre in CLAVES_PROTEGIDAS:
        en_archivo = next((l.split("=", 1)[1].strip().strip('"').strip("'") for l in lineas
                           if l.strip().startswith(f"{nombre}=")), "")
        if os.environ.get(nombre, "") != en_archivo:
            continue  # la puso otro medio (variable del sistema): no se toca
        if en_archivo.startswith(PREFIJO_CIFRADO):
            os.environ[nombre] = desproteger(en_archivo)
        elif len(en_archivo) >= 20 and " " not in en_archivo and sys.platform == "win32":
            try:
                guardar_en_env(nombre, en_archivo)  # queda cifrada en el archivo
            except OSError:
                pass


GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
NOMBRE_NEGOCIO = os.environ.get("NOMBRE_NEGOCIO", "la clínica")
TIPO_NEGOCIO = os.environ.get("TIPO_NEGOCIO", "clínica veterinaria")
FIRMA = os.environ.get("FIRMA", "")
INFO_NEGOCIO = os.environ.get("INFO_NEGOCIO", "")

VERSION = "1.10.12"
# Dónde se publican las versiones nuevas (GitHub Releases: el repositorio debe ser público para consultarlo sin clave).
URL_ACTUALIZACIONES = os.environ.get(
    "ACTUALIZACIONES_URL", "https://api.github.com/repos/Jhodysmith/ASISTENTE-DE-WASAP-/releases/latest")


def version_tupla(texto: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", texto)[:3])


# ---- actualizaciones seguras: solo se instala lo que se descargó de las publicaciones oficiales y llegó intacto
REPO_OFICIAL = "https://github.com/Jhodysmith/ASISTENTE-DE-WASAP-/releases/download/"
HUELLAS: dict[str, str] = {}  # enlace del instalador → huella SHA-256 que publica GitHub


def enlace_permitido(enlace: str) -> bool:
    if enlace.startswith(REPO_OFICIAL):
        return True
    # (pruebas locales: un servidor en este mismo PC, configurado a propósito en el .env)
    return bool(os.environ.get("ACTUALIZACIONES_PRUEBA")) and enlace.startswith(("http://127.0.0.1:", "http://localhost:"))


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
    """(versión, enlace del instalador) si en GitHub hay publicada una versión más nueva que esta."""
    import urllib.request

    pedido = urllib.request.Request(URL_ACTUALIZACIONES, headers={"Accept": "application/vnd.github+json",
                                                                 "User-Agent": "AsistenteVet"})
    with urllib.request.urlopen(pedido, timeout=20) as respuesta:
        datos = json.load(respuesta)
    version = datos.get("tag_name", "")
    exes = [a for a in datos.get("assets", []) if a.get("name", "").lower().endswith(".exe")]
    propio = [a for a in exes if a["name"].lower().startswith("instalar_asistentevet")]  # no el de los doctores
    elegido = next(iter(propio or exes), None)
    instalador = elegido and elegido.get("browser_download_url", "")
    if instalador and not enlace_permitido(instalador):
        return None
    if instalador:
        HUELLAS[instalador] = str(elegido.get("digest") or "")
    if instalador and version_tupla(version) > version_tupla(VERSION):
        return version, instalador
    return None


def vigilar_bloqueos() -> None:
    """Si la ventana deja de responder 15 s, se escribe en asistente.log dónde estaba cada hilo (para corregirlo)."""
    try:
        import faulthandler

        faulthandler.cancel_dump_traceback_later()
        faulthandler.dump_traceback_later(15, file=sys.stderr)
    except (ImportError, ValueError, OSError, AttributeError):  # p. ej. sin archivo de registro real
        pass


def tomar_clave_del_instalador() -> None:
    """El instalador deja la clave API en clave_api.txt: se pasa a .env y se borra el archivo."""
    global GEMINI_API_KEY
    archivo = CARPETA / "clave_api.txt"
    if not archivo.exists():
        return
    try:
        clave = archivo.read_text(encoding="utf-8-sig").strip()
        if clave:
            guardar_en_env("GEMINI_API_KEY", clave)
            GEMINI_API_KEY = clave
        archivo.unlink()
    except OSError:
        pass


REGLA_FIREWALL = "Asistente Vet"


def estado_firewall(programa: str | None = None) -> str:
    """'ok', 'bloqueado' (hay una regla que bloquea: Windows la crea si se cierra su aviso sin tocar "Permitir"),
    'sin_regla' o 'desconocido'. Solo aplica al asistente instalado (.exe)."""
    programa = programa or sys.executable
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return "ok"
    orden = ("$r = Get-NetFirewallApplicationFilter -Program '" + programa.replace("'", "''") + "' -ErrorAction "
             "SilentlyContinue | Get-NetFirewallRule | Where-Object { $_.Enabled -eq 'True' -and "
             "$_.Direction -eq 'Inbound' }; ($r | ForEach-Object { $_.Action }) -join ','")
    try:
        salida = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", orden],
                                capture_output=True, text=True, timeout=25,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return "desconocido"
    acciones = salida.strip().lower()
    if "block" in acciones:
        return "bloqueado"
    return "ok" if "allow" in acciones else "sin_regla"


def permitir_en_firewall(programa: str | None = None) -> bool:
    """Quita las reglas que bloquean al asistente y agrega una que permite la conexión de los doctores (en
    cualquier tipo de red). Windows pide permiso de administrador. Devuelve False si no se pudo abrir."""
    programa = programa or sys.executable
    if os.name != "nt":
        return False
    import ctypes

    # (con PowerShell: el comando netsh a veces se quedaba colgado y no dejaba aplicar el cambio)
    ruta = programa.replace("'", "''")
    orden = (f"Get-NetFirewallApplicationFilter -Program '{ruta}' -ErrorAction SilentlyContinue | Get-NetFirewallRule | "
             "Where-Object { $_.Direction -eq 'Inbound' } | Remove-NetFirewallRule -ErrorAction SilentlyContinue; "
             f"Remove-NetFirewallRule -DisplayName '{REGLA_FIREWALL}','{REGLA_FIREWALL} (puertos TCP)',"
             f"'{REGLA_FIREWALL} (puertos UDP)' -ErrorAction SilentlyContinue; "
             f"New-NetFirewallRule -DisplayName '{REGLA_FIREWALL}' -Direction Inbound -Action Allow -Program '{ruta}' "
             "-Profile Any; "
             f"New-NetFirewallRule -DisplayName '{REGLA_FIREWALL} (puertos TCP)' -Direction Inbound -Action Allow "
             f"-Protocol TCP -LocalPort {rx.PUERTO}-{rx.PUERTO + 9} -Profile Any; "
             f"New-NetFirewallRule -DisplayName '{REGLA_FIREWALL} (puertos UDP)' -Direction Inbound -Action Allow "
             f"-Protocol UDP -LocalPort {rx.PUERTO_DESCUBRIR} -Profile Any")
    parametros = f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "{orden}"'
    return ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe", parametros, None, 0) > 32


def guardar_en_env(clave: str, valor: str) -> None:
    """Cambia (o añade) CLAVE=valor en el archivo .env, conservando el resto del archivo."""
    ruta = CARPETA / ".env"
    lineas = ruta.read_text(encoding="utf-8").splitlines() if ruta.exists() else []
    nueva = f"{clave}={proteger(valor) if clave in CLAVES_PROTEGIDAS else valor}"
    for i, linea in enumerate(lineas):
        if linea.strip().startswith(f"{clave}="):
            lineas[i] = nueva
            break
    else:
        lineas.append(nueva)
    ruta.write_text("\n".join(lineas) + "\n", encoding="utf-8")
    os.environ[clave] = valor


abrir_claves_protegidas()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
tomar_clave_del_instalador()


def instrucciones() -> str:
    """Instrucciones para la IA; se generan cada vez para usar el nombre actual de la clínica."""
    return f"""Eres el asistente de atención al cliente de {NOMBRE_NEGOCIO}, una {TIPO_NEGOCIO}. \
Redactas respuestas a mensajes de WhatsApp que el personal revisará antes de enviar.

Estilo:
- Siempre muy formal, cordial y educado. Trata al cliente de "usted".
- Saludo cortés al inicio y despedida amable al final.
- Claro y breve, como corresponde a WhatsApp: normalmente de 2 a 5 frases. Sin markdown, \
sin asteriscos ni listas con viñetas; texto plano listo para enviar.
- Responde en el mismo idioma en que escribe el cliente.
- Si el cliente está molesto, muestra comprensión y disculpas sinceras sin ponerte a la defensiva.

Contenido:
- Usa solo la información de la conversación, las notas del personal y los datos del negocio. \
No inventes precios, horarios, disponibilidad ni diagnósticos. Si falta un dato necesario, \
escribe un marcador entre corchetes, por ejemplo [hora de la cita], para que el personal lo complete.
- Si el mensaje describe un posible problema de salud urgente de un animal, recomienda con amabilidad \
acudir o llamar a la clínica cuanto antes; no des diagnósticos ni tratamientos por mensaje.
{f"- Termina con esta firma: {FIRMA}" if FIRMA else ""}

Devuelve únicamente el texto de la respuesta, sin comentarios adicionales.
{f"{chr(10)}Datos del negocio:{chr(10)}{INFO_NEGOCIO}" if INFO_NEGOCIO else ""}"""

ctk.set_appearance_mode("dark")  # controles con colores por defecto (campos, listas) en tema oscuro

# Paleta de la interfaz. Con el fondo translúcido, Windows SUMA estos colores a lo que hay detrás de la ventana:
# los tonos oscuros se ven como vidrio y los claros quedan nítidos. Por eso: textos claros sobre rellenos oscuros,
# y nunca rellenos brillantes con texto blanco (sobre un fondo claro se lavarían y el texto desaparecería).
# Dos temas: "oscuro" (modo noche, cristal azul noche con bordes cian) y "claro" (blanco, azul y cian sobrios).
# Cada nombre de la paleta es una variable del módulo; aplicar_tema() las cambia y la ventana se vuelve a construir.
TEMAS = {
    "oscuro": dict(  # negro y grises grafito (sin azul translúcido), recuadros en azul neón y plata
        FONDO="#08090B", PANEL="#121316", PANEL_2="#1A1C20", SELECCION="#262A31", FONDO_CHAT="#0B0C0E",
        NEON="#1E7BFF", ACENTO="#3DA5FF", CIAN_LUZ="#7CC4FF", NEON_SUAVE="#2A5FB8",
        RELLENO="#1F4FA8", RELLENO_HOVER="#2A62C9",
        BURBUJA_CLIENTE="#1B1D21", BURBUJA_NEGOCIO="#15181D", BORDE_CLIENTE="#8E96A1", BORDE_NEGOCIO="#2F86FF",
        VERDE="#22D39A", AMARILLO="#FFB52E", ROJO="#FF4D63", TEXTO="#F1F3F6", TEXTO_SUAVE="#A0A7B1", BORDE="#2A5FB8",
        LATERAL="#0B0C0E",
        LATERAL_TARJETA="#16171A", LATERAL_ELEGIDO="#24272D", LATERAL_TEXTO="#F1F3F6", LATERAL_SUAVE="#A0A7B1",
        LATERAL_ACENTO="#3DA5FF",
        ACTIVO_FONDO="#1C2A40", ACTIVO_HOVER="#243652", ACTIVO_TEXTO="#9CD0FF",
        FIN_FONDO="#0F2A22", FIN_HOVER="#153A2F", FIN_BRILLO="#7CFFD6", FIN_TEXTO="#F1F3F6", BORDE_EDITOR="#2F86FF",
        INTERRUPTOR="#3A3F47", BOTON="#16171A", BOTON_HOVER="#22252A", BOTON_TEXTO="#F1F3F6",
        AG_PISTA="#0E0F12", AG_LIBRE="#1C1E23", AG_PASADA="#131417", AG_BLOQUEO="#4A4F58", AG_ALMUERZO="#7A5212",
        AG_ALMUERZO_TEXTO="#FFD48A", AG_CITA="#1F5FA8", AG_SEPARADO="#4B4F9A", AG_LINEA="#2A2D33",
        FICHA="#1E1A10", FICHA_BORDE="#C9A24A", FICHA_URGENTE="#2A1214", FICHA_URGENTE_BORDE="#FF4D63",
        FICHA_HOVER="#3A3220",
    ),
    "claro": dict(  # blanco mate suave: grises perla, poco contraste brusco, acentos en tonos pastel firmes
        FONDO="#F0F2F5", PANEL="#FFFFFF", PANEL_2="#F4F6F9", SELECCION="#E7EEF9", FONDO_CHAT="#F3F5F8",
        NEON="#6C95E8", ACENTO="#3567C4", CIAN_LUZ="#4E9BD3", NEON_SUAVE="#DCE1E8",
        RELLENO="#4D7FDB", RELLENO_HOVER="#3F6FC9",
        BURBUJA_CLIENTE="#FFFFFF", BURBUJA_NEGOCIO="#E5F5EF", BORDE_CLIENTE="#DDE3EA", BORDE_NEGOCIO="#AEDCCB",
        VERDE="#3DA383", AMARILLO="#B07A1E", ROJO="#D2475F", TEXTO="#1F2B3A", TEXTO_SUAVE="#677689", BORDE="#DCE1E8",
        LATERAL="#ECEFF3",
        LATERAL_TARJETA="#E3E8EE", LATERAL_ELEGIDO="#FFFFFF", LATERAL_TEXTO="#1F2B3A", LATERAL_SUAVE="#677689",
        LATERAL_ACENTO="#3567C4",
        ACTIVO_FONDO="#E8EFFC", ACTIVO_HOVER="#DCE7FA", ACTIVO_TEXTO="#2C5DB5",
        FIN_FONDO="#E6F5EF", FIN_HOVER="#D6EEE4", FIN_BRILLO="#3DA383", FIN_TEXTO="#1E7357", BORDE_EDITOR="#D6DDE6",
        INTERRUPTOR="#C7CFD9", BOTON="#FFFFFF", BOTON_HOVER="#F2F5F9", BOTON_TEXTO="#1F2B3A",
        AG_PISTA="#FFFFFF", AG_LIBRE="#EDF2F7", AG_PASADA="#F5F7F9", AG_BLOQUEO="#BCC5D0", AG_ALMUERZO="#F7E4BF",
        AG_ALMUERZO_TEXTO="#8A5D12", AG_CITA="#4B90C8", AG_SEPARADO="#8592DC", AG_LINEA="#DCE2E9",
        FICHA="#FFF8E8", FICHA_BORDE="#E8CF94", FICHA_URGENTE="#FDEDEE", FICHA_URGENTE_BORDE="#E9A3AC",
        FICHA_HOVER="#F6E7C4",
    ),
}
TEMA = "oscuro"


def aplicar_tema(nombre: str) -> None:
    """Cambia la paleta de toda la interfaz ("oscuro" = modo noche, "claro" = blanco)."""
    global TEMA
    TEMA = nombre if nombre in TEMAS else "oscuro"
    globals().update(TEMAS[TEMA])
    modo = "dark" if TEMA == "oscuro" else "light"
    if ctk.get_appearance_mode().lower() != modo:  # cambiarlo sin necesidad hace que Windows repinte la ventana
        ctk.set_appearance_mode(modo)


def legible(color: str) -> str:
    """En el modo claro, oscurece los colores claros usados como texto (amarillos, rosados...) para que se lean
    sobre blanco. En el modo noche los deja igual."""
    if TEMA == "oscuro" or not isinstance(color, str) or not color.startswith("#") or len(color) != 7:
        return color
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    luz = (0.299 * r + 0.587 * g + 0.114 * b) / 255
    return mezclar(color, "#000000", 0.5) if luz > 0.55 else color


aplicar_tema(os.environ.get("TEMA", "oscuro"))
AVATARES = ["#9A3B2F", "#8A5A12", "#1F6B3E", "#2A4E8C", "#5B3D99", "#8C2F5A", "#0E6676", "#8F4520"]

# Etiquetas de estado de cada conversación: (fondo en la barra oscura, texto en la barra oscura, fondo claro, texto claro)
ESTADOS = {
    "urgente": ("#4A1D1A", "#FDA29B", "#FEF3F2", "#B42318"),
    "pendiente": ("#4A3A12", "#FDB022", "#FFFAEB", "#B54708"),
    "redactando": ("#12433F", "#5EDBC8", "#E6F4F1", "#0E7A6E"),
    "manual": ("#2B3F48", "#C3D1D7", "#F2F4F7", "#475467"),
    "cierre": ("#33295A", "#BDB4FE", "#F4F3FF", "#5925DC"),
    "menu": ("#12433F", "#5EDBC8", "#E6F4F1", "#0E7A6E"),
    "respondido": ("#173F2C", "#75E0A7", "#ECFDF3", "#067647"),
}


# ---------------------------------------------------------------- Respuestas guardadas

RESPUESTAS_INICIALES = [
    {
        "tema": "Horario",
        "palabras_clave": ["horario", "a que hora", "abren", "cierran", "atienden hoy", "estan abiertos"],
        "respuesta": "Buenos días. Muchas gracias por comunicarse con nosotros. Nuestro horario de atención es de "
                     "[lunes a viernes de 9:00 a 19:00] y [sábados de 9:00 a 13:00]. Será un gusto atenderle.",
    },
    {
        "tema": "Ubicación",
        "palabras_clave": ["direccion", "donde quedan", "ubicacion", "donde estan", "como llego"],
        "respuesta": "Buenos días. Muchas gracias por escribirnos. Nos encontramos en [dirección de la clínica]. "
                     "Con gusto le esperamos.",
    },
    {
        "tema": "Agendar cita",
        "palabras_clave": ["cita", "agendar", "consulta", "turno", "reservar"],
        "respuesta": "Buenos días. Muchas gracias por comunicarse con nosotros. Con mucho gusto le agendamos una cita. "
                     "¿Podría indicarnos, por favor, el nombre de su mascota, la especie y el día y la hora de su preferencia?",
    },
    {
        "tema": "Precio vacunas",
        "palabras_clave": ["vacuna", "vacunas", "vacunacion", "rabia"],
        "respuesta": "Buenos días. Muchas gracias por su consulta. El valor de la vacuna es de [precio]. "
                     "Le recomendamos agendar una cita para revisar el plan de vacunación de su mascota. Quedamos atentos.",
    },
    {
        "tema": "Urgencias",
        "palabras_clave": ["urgencia", "emergencia", "atropell", "envenen", "convulsion", "sangra", "no respira"],
        "respuesta": "Lamentamos mucho la situación. Por tratarse de una posible urgencia, le rogamos que acuda de inmediato "
                     "a la clínica o nos llame al [teléfono de urgencias] para atenderle cuanto antes.",
    },
]


def normalizar(texto: str) -> str:
    """Minúsculas y sin tildes, para comparar palabras clave sin importar cómo escriba el cliente."""
    sin_tildes = unicodedata.normalize("NFD", texto.lower())
    return "".join(c for c in sin_tildes if unicodedata.category(c) != "Mn")


def cargar_respuestas() -> list[dict]:
    if not RESPUESTAS.exists():
        guardar_respuestas(RESPUESTAS_INICIALES)
    try:
        return json.loads(RESPUESTAS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        messagebox.showerror("Respuestas guardadas", f"No se pudo leer {RESPUESTAS.name}. Se usarán las respuestas de ejemplo.")
        return list(RESPUESTAS_INICIALES)


def guardar_respuestas(respuestas: list[dict]) -> None:
    RESPUESTAS.write_text(json.dumps(respuestas, ensure_ascii=False, indent=2), encoding="utf-8")


def buscar_respuesta(texto: str, respuestas: list[dict], solo_clara: bool = False) -> dict | None:
    """Devuelve la respuesta guardada que mejor coincide con el mensaje.

    Gana la que tiene más palabras clave en el mensaje; si empatan, la de la palabra clave más larga (más específica).
    Se descartan las respuestas con alguna palabra de "excluir" en el mensaje (p. ej. los precios de consulta
    no se usan si preguntan por la vacuna). Con solo_clara=True, devuelve None si hay empate exacto.
    """
    mensaje = normalizar(texto)

    def aparece(palabra: str) -> bool:
        # Debe empezar en un límite de palabra: "cita" no coincide con "felicitaciones".
        return bool(palabra.strip()) and bool(re.search(r"\b" + re.escape(normalizar(palabra.strip())), mensaje))

    candidatas = []
    for r in respuestas:
        if any(aparece(p) for p in r.get("excluir", [])):
            continue
        claves = [c for c in r.get("palabras_clave", []) if aparece(c)]
        if claves:
            candidatas.append(((len(claves), max(len(c) for c in claves)), not r.get("automatica"), r))
    if not candidatas:
        return None
    # En empate exacto se prefiere la que no es automática: así la revisa el personal antes de enviarla.
    candidatas.sort(key=lambda c: (c[0], c[1]), reverse=True)
    if solo_clara and len(candidatas) > 1 and candidatas[0][0] == candidatas[1][0]:
        return None
    return candidatas[0][2]


def ajustar_saludo(texto: str) -> str:
    """Cambia "Buenos días/Buenas tardes/Buenas noches" (o {saludo}) por el saludo que corresponde a la hora actual."""
    texto = texto.replace("{saludo}", saludo_del_momento())
    return re.sub(r"\b(buen[oa]s?\s+(d[ií]as|tardes|noches)|buen\s+d[ií]a)\b",
                  lambda m: saludo_del_momento() if m.group(0)[0].isupper() else saludo_del_momento().lower(),
                  texto, flags=re.IGNORECASE)


def referencia_respuestas(respuestas: list[dict]) -> str:
    if not respuestas:
        return ""
    lineas = "\n".join(f"- {r['tema']}: {r['respuesta']}" for r in respuestas)
    return ("\n\nRespuestas oficiales del negocio. Si el cliente pregunta por alguno de estos temas, "
            f"usa esta información y no la contradigas:\n{lineas}")


# ---------------------------------------------------------------- Menú de bienvenida automático

FLUJOS = {
    "cita": "Pedir datos del paciente",
    "producto": "Preguntar qué producto busca",
    "humano": "Pasar directo al personal",
    "datos": "Hacer preguntas propias (⚙ Detalles)",
}
OPCIONES_HISTORIA = ["Sí, ya tiene historia clínica", "No, sería su primera consulta",
                     "Ya estoy registrado, pero es un nuevo integrante 🐾"]
OPCION_OTRO_HORARIO = "Otro horario u otro día"
HISTORIA_INTEGRANTE = "Propietario registrado · nuevo integrante"  # solo se piden la cédula y los datos de la mascota
CAMPOS_MASCOTA = 6  # los primeros campos de CAMPOS_NUEVO son de la mascota; los demás, del propietario
OPCIONES_CONTROL = ["Consulta (primera vez)", "Revisión de control (seguimiento)"]
OPCIONES_PARTICULAR = ["Sí, particular", "No"]
SERVICIO_LECTURA = "Lectura de exámenes o informe de ecografía"
EXT_IMAGEN = (".jpg", ".jpeg", ".png", ".webp")
OPCIONES_LECTURA = ["Resultado de exámenes", "Informe de ecografía"]
MAX_OPCIONES_ENCUESTA = 12  # límite de WhatsApp
NUMEROS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]

MENU_INICIAL = {
    "activo": False,
    "usar_encuestas": False,
    "saludo": "{saludo}, {nombre} 😊\n\nMuchas gracias por comunicarse con *{negocio}*. Es un gusto saludarle; "
              "estamos aquí para cuidar de su mascota y ayudarle en todo lo que necesite. 🐾",
    "aviso_agenda_llena": "📅 Le informamos que por hoy *ya no tenemos agenda disponible*. Con mucho gusto podemos "
                          "agendarle una cita para *otro día*. 😊",
    "confirmacion_cita": "✅ ¡Listo, {nombre}! Su cita de *{servicio}* para *{mascota}* quedó agendada para "
                         "*{fecha}* a las *{hora}*. Le esperamos con mucho gusto. 🐾",
    "encuesta_servicio": "Para atenderle mejor, cuéntenos por favor: ¿en qué podemos ayudarle hoy?",
    "servicios": [
        {"nombre": "Consulta general", "flujo": "cita"},
        {"nombre": "Revisión de consulta", "flujo": "cita", "solo_cedula": True},
        {"nombre": "Vacunas", "flujo": "cita", "opciones": ["Perro", "Gato"],
         "pregunta_opciones": "¿Su mascota es perro o gato? 🐶🐱", "etiqueta_opciones": "Especie",
         "detalles": {"Perro": {"imagen": "imagenes/esquema_vacunacion_perro.jpg", "pie": "📋 Esquema de vacunación canino"},
                      "Gato": {"imagen": "imagenes/esquema_vacunacion_gato.jpg", "pie": "📋 Esquema de vacunación felino"}}},
        {"nombre": "Exámenes de laboratorio", "flujo": "cita", "preguntar_particular": True,
         "opciones": ["Prequirúrgico", "Coprológico", "PCR", "Otro examen"],
         "pregunta_opciones": "¿Qué tipo de examen necesita su mascota? 🔬", "etiqueta_opciones": "Examen",
         "detalles": {"Otro examen": {
             "pregunta": "Manejamos muchos exámenes 🔬 ¿Nos indica por favor cuál necesita? Así le damos el precio.",
             "etiqueta": "Examen solicitado"}}},
        {"nombre": SERVICIO_LECTURA, "flujo": "datos", "preguntar_particular": True,
         "pregunta_particular": "¿El examen o la ecografía es *particular*? 📄",
         "opciones": OPCIONES_LECTURA, "pregunta_opciones": "¿Qué necesita? 📄", "etiqueta_opciones": "Solicitud",
         "preguntas": [
            {"pregunta": "¿Qué día nos enviaron o trajeron la *muestra* (o se hizo la ecografía)? 📅",
             "etiqueta": "Fecha de la muestra"},
            {"pregunta": "¿Cuál es el *nombre de su mascota*? 🐾", "etiqueta": "Mascota"},
            {"pregunta": "¿Cuál es el *nombre completo del propietario*? 📝", "etiqueta": "Propietario"}]},
        {"nombre": "Cirugías", "flujo": "cita", "pregunta_adicional": "¿Qué tipo de cirugía necesita su mascota? ✂️",
         "etiqueta_adicional": "Tipo de cirugía"},
        {"nombre": "Cita con especialista", "flujo": "cita",
         "aviso": "📌 Le informamos que para agendar con nuestros especialistas es necesario realizar un *abono del 50%* "
                  "del valor de la cita.\n\n⚠️ Si no se ve reflejado el abono, no es posible agendar la cita. "
                  "Nuestro equipo le indicará el valor y cómo realizar el pago.",
         "opciones": ["Odontología", "Oftalmología", "Neurología", "Nefrología", "Cardiología", "Nutrición",
                      "Oncología", "Ortopedia", "Anestesiología", "Dermatología", "Ecografía"],
         "pregunta_opciones": "¿Con cuál de nuestros especialistas desea agendar? 👩‍⚕️",
         "etiqueta_opciones": "Especialidad", "preguntar_control": True},
        {"nombre": "Corte de uñas", "flujo": "cita"},
        {"nombre": "Rayos X", "flujo": "cita",
         "aviso": "📌 Para agendar *Rayos X* es necesario realizar un *abono de $95.000*.\n\n⚠️ Si no se ve reflejado "
                  "el abono, no es posible agendar la cita. Nuestro equipo le indicará cómo realizar el pago.\n\n"
                  "🍽️ Le recomendamos traer a su mascota *en ayunas*, por si es necesario sedarla para tomar las imágenes."},
        {"nombre": "Certificado veterinario", "flujo": "cita",
         "opciones": ["Viaje nacional", "Viaje internacional", "Viaje a la Unión Europea"],
         "pregunta_opciones": "¿Para qué tipo de viaje necesita el certificado? ✈️", "etiqueta_opciones": "Tipo de viaje",
         "pregunta_adicional": "¿Qué día tiene programado el viaje? 📅\n(Por ejemplo: 15 de enero)",
         "etiqueta_adicional": "Fecha de viaje",
         "aviso": "📌 Para agendar la cita del certificado veterinario es necesario realizar un *abono*.\n\n⚠️ Si no se "
                  "ve reflejado el abono, no es posible agendar la cita. Nuestro equipo le indicará el valor y cómo "
                  "realizar el pago."},
        {"nombre": "Solicitar historia clínica", "flujo": "cita", "solo_cedula": True},
        {"nombre": "Productos de la tienda", "flujo": "producto"},
        {"nombre": "Otra consulta", "flujo": "humano"},
    ],
    "intro_historia": "¡Con mucho gusto le ayudamos con *{servicio}*! 🩺",
    "pregunta_particular": "¿Los exámenes son *particulares*? 🔬",
    "encuesta_historia": "Para brindarle una mejor atención, ¿nos podría indicar si su mascota ya cuenta con "
                         "*historia clínica* en {negocio}? 📋",
    "pedir_cedula": "¡Qué bueno tenerles de nuevo! 😊 Para ubicar la historia clínica, ¿nos regala por favor "
                    "el número de *cédula del propietario*?",
    "pedir_paciente": "Muchas gracias. ¿Y cómo se llama su mascota? 🐶🐱",
    "horarios_disponibles": "📅 Estos son los horarios disponibles para *{servicio}* ({duracion} min), {dia}:",
    "horario_apartado": "¡Perfecto! Le apartamos *{dia} a las {hora}* ⏳ En un momento nuestro equipo le confirma la cita.",
    "horario_ocupado": "Ese horario se acaba de ocupar 😕 Estos siguen disponibles:",
    "horario_no_disponible": "Ese horario no está disponible 😕 Estos son los que tenemos:",
    "pedir_cedula_integrante": "¡Qué alegría que la familia crezca! 🐾 Como usted ya está registrado, solo necesitamos "
                               "el número de *cédula del propietario* para ubicar sus datos.",
    "datos_integrante": "¡Muchas gracias! Ahora unos datos de su *nuevo integrante* para crear su historia clínica. "
                        "Le iré preguntando uno por uno 😊",
    "pedir_cedula_revision": "Para ubicar la historia clínica, ¿nos regala por favor el número de *cédula del propietario*? 📋",
    "volver_atras": "¡Claro que sí! Regresemos ↩️",
    "pregunta_control": "¿La cita de *{opcion}* es una consulta de primera vez o una revisión de control (seguimiento)? 🩺",
    "pista_volver": "↩️ _Si se equivocó de opción, escriba *0* para volver atrás._",
    "audio_personal": "¡Gracias! Recibimos su nota de voz 🎧 En un momento una persona de nuestro equipo le responde 😊",
    "audio_entendido": "Entendimos que necesita *{servicio}* ✅",
    "seguir_menu": "Recibimos su archivo 🙏 Para poder atenderle, por favor siga el paso a paso del menú "
                   "respondiendo con un *mensaje de texto* 😊",
    "datos_nuevo": "¡Bienvenidos! Será un gusto conocerles y atender a su mascota por primera vez 💚\n\n"
                   "Tan amable nos regala unos datos para crear la historia clínica y agendar la cita. "
                   "Le iré preguntando uno por uno, es muy rápido 😊",
    "nuevo_mascota": "¿Cuál es el *nombre de su mascota*? 🐾",
    "nuevo_especie": "¿{mascota} es perro o gato?\n\n1️⃣  Perro 🐶\n2️⃣  Gato 🐱",
    "nuevo_sexo": "¿{mascota} es macho o hembra?\n\n1️⃣  Macho\n2️⃣  Hembra",
    "nuevo_raza": "¿De qué *raza* es {mascota}? (Si no sabe, puede escribir \"criollo\")",
    "nuevo_color": "¿De qué *color* es {mascota}?",
    "nuevo_edad": "¿Cuál es la *fecha de nacimiento* o la *edad aproximada* de {mascota}?",
    "nuevo_propietario": "Ahora los datos del propietario 📝 ¿Nos regala su *nombre completo*?",
    "nuevo_cedula": "¿Cuál es su número de *cédula*?",
    "nuevo_direccion": "¿Cuál es su *dirección*?",
    "nuevo_telefonos": "¿A qué *número(s) de teléfono* le podemos contactar?",
    "nuevo_correo": "¿Cuál es su *correo electrónico*? 📧",
    "nuevo_familiar": "Por último, ¿nos regala el *nombre y teléfono de un familiar* como contacto adicional?",
    "dato_invalido": "Disculpe 🙏 este dato es necesario para crear la historia clínica. {ayuda}",
    "pregunta_producto": "¡Con gusto! ¿Qué producto está buscando? Puede escribirnos el nombre o la marca, o enviarnos una foto 📷",
    "otra_consulta": "Con mucho gusto. Cuéntenos su consulta y en un momento le respondemos 😊",
    "final": "¡Muchas gracias, {nombre}! Ya recibimos su solicitud de *{servicio}*. En un momento una persona de "
             "nuestro equipo le escribe para confirmar todos los detalles. 🐾",
    "opcion_invalida": "Disculpe, no logré identificar su respuesta 🙏 ¿Nos ayuda respondiendo solo con el número de la opción?",
    "cedula_invalida": "Disculpe, no logré identificar la cédula 🙏 ¿Nos la puede escribir solo con números, por favor?",
    "minutos_cierre": 10,  # tras responder el personal, minutos sin mensajes del cliente para preguntar si finaliza (0 = no)
    "pregunta_cierre": "{nombre}, ¿hay algo más en lo que podamos ayudarle? 😊\n\n"
                       "1️⃣  No, eso es todo. ¡Gracias!\n2️⃣  Sí, tengo otra consulta",
    "despedida": "¡Fue un gusto atenderle, {nombre}! 😊\n\nGracias por confiar en *{negocio}* el cuidado de su "
                 "mascota. Les deseamos un feliz resto de día 🐾\n\nRecuerde que puede escribirnos cuando lo "
                 "necesite; siempre estaremos aquí para ayudarle. 💚",
    "continuar": "¡Claro que sí! Con mucho gusto le seguimos ayudando 😊",
    "nueva_solicitud": "¡Con mucho gusto le ayudamos, {nombre}! 😊",
    "palabras_urgencia": ["urgencia", "urgente", "emergencia", "atropell", "envenen", "convulsion", "sangra",
                          "no respira", "se esta muriendo"],
}


def cargar_menu() -> dict:
    if not MENU.exists():
        guardar_menu(MENU_INICIAL)
    try:
        return migrar_menu({**MENU_INICIAL, **json.loads(MENU.read_text(encoding="utf-8"))})
    except (OSError, ValueError):
        messagebox.showerror("Menú de bienvenida", f"No se pudo leer {MENU.name}. El menú automático queda desactivado.")
        return {**MENU_INICIAL, "activo": False}


def migrar_menu(menu: dict) -> dict:
    """Menús guardados con versiones anteriores: exámenes y lecturas preguntan si son particulares (los que no lo
    son van a la app de los doctores) y la lectura incluye el informe de ecografía."""
    for s in menu.get("servicios", []):
        n = normalizar(s.get("nombre", ""))
        if "preguntar_particular" in s:  # ya migrado (o el personal lo cambió en el editor)
            continue
        if "laboratorio" in n and s.get("flujo", "cita") == "cita":
            s["preguntar_particular"] = True
        elif re.search(r"lectura|resultado", n) and s.get("flujo") == "datos":
            s.update(preguntar_particular=True, pregunta_particular="¿El examen o la ecografía es *particular*? 📄")
            if not s.get("opciones"):
                s.update(opciones=list(OPCIONES_LECTURA), pregunta_opciones="¿Qué necesita? 📄",
                         etiqueta_opciones="Solicitud")
            if s.get("nombre") == "Lectura o resultado de exámenes":
                s["nombre"] = SERVICIO_LECTURA
    return menu


def guardar_menu(menu: dict) -> None:
    MENU.write_text(json.dumps(menu, ensure_ascii=False, indent=2), encoding="utf-8")


def saludo_del_momento() -> str:
    hora = datetime.now().hour
    return "Buenos días" if hora < 12 else "Buenas tardes" if hora < 19 else "Buenas noches"


PALABRAS_NEGOCIO = {"vet", "veterinaria", "veterinario", "veterinary", "clinica", "clinic", "medical", "medica",
                    "medico", "hospital", "pet", "pets", "shop", "store", "tienda", "almacen", "empresa", "servicios",
                    "sas", "ltda", "grupo", "centro", "spa", "peluqueria", "agro", "agropecuaria", "drogueria",
                    "distribuidora", "oficial", "atencion", "ventas"}


def parece_negocio(nombre: str) -> bool:
    """'Vet Medical Bello Clínica Veterinaria' o 'Pet Shop La 80' no son nombres de persona."""
    palabras = set(re.findall(r"[a-z]+", normalizar(nombre)))
    propias = {p for p in re.findall(r"[a-z]+", normalizar(NOMBRE_NEGOCIO)) if len(p) >= 3}
    return bool(palabras & PALABRAS_NEGOCIO) or bool(propias) and propias <= palabras


def primer_nombre(nombre: str) -> str:
    """'Laura Gómez' -> 'Laura'. Si el nombre de WhatsApp no parece de una persona (número, emojis, un negocio),
    se usa el trato genérico."""
    if parece_negocio(nombre):
        return "estimado cliente"
    for palabra in nombre.split():
        letras = "".join(c for c in palabra if c.isalpha())
        if len(letras) >= 2 and letras.lower() not in ("dr", "dra", "sr", "sra", "srta", "don", "dona", "doña"):
            return letras.capitalize()
    return "estimado cliente"


def con_letras(texto: str, minimo: int = 2) -> str | None:
    texto = texto.strip()
    return texto if sum(c.isalpha() for c in texto) >= minimo else None


def digitos(texto: str) -> str:
    return re.sub(r"\D", "", texto)


def elegir_entre(texto: str, opciones: dict[str, tuple[str, ...]]) -> str | None:
    """'1', 'perrito', 'es un perro' -> 'Perro'. Cada opción acepta su número (por orden) o sus palabras."""
    t = normalizar(texto).strip()
    for i, (valor, palabras) in enumerate(opciones.items(), 1):
        if t.startswith(str(i)) or any(re.search(r"\b" + p, t) for p in palabras):
            return valor
    return None


def validar_nombre_mascota(texto: str) -> str | None:
    """Un nombre: sin números ni preguntas y de pocas palabras ("Te mando y lo pides?" no es un nombre)."""
    limpio = texto.strip()
    if re.search(r"\d", limpio) or len(limpio.split()) > 3:
        return None
    return con_letras(limpio)


def validar_edad(texto: str) -> str | None:
    t = normalizar(texto)
    return texto.strip() if re.search(r"\d", t) or any(p in t for p in ("ano", "mes", "seman", "dia", "cachorr")) else None


def validar_correo(texto: str) -> str | None:
    correo = re.search(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", texto)
    return correo.group(0).lower() if correo else None


# Datos obligatorios de un paciente nuevo, en el orden en que se preguntan:
# (clave del texto en el menú, nombre en el resumen, validador, ayuda si el dato no es válido)
CAMPOS_NUEVO = [
    ("nuevo_mascota", "Mascota", validar_nombre_mascota, "¿Nos escribe solo el nombre de su mascota?"),
    ("nuevo_especie", "Especie", lambda t: elegir_entre(t, {"Perro": ("perr", "can"), "Gato": ("gat", "felin")}),
     "Responda *1* si es perro o *2* si es gato."),
    ("nuevo_sexo", "Sexo", lambda t: elegir_entre(t, {"Macho": ("mach",), "Hembra": ("hembr",)}),
     "Responda *1* si es macho o *2* si es hembra."),
    ("nuevo_raza", "Raza", con_letras, "¿Nos escribe la raza? Si no la sabe, puede escribir \"criollo\"."),
    ("nuevo_color", "Color", con_letras, "¿Nos escribe el color de su mascota?"),
    ("nuevo_edad", "Edad / nacimiento", validar_edad, "Puede escribir la fecha (ej. 15/03/2022) o la edad (ej. 2 años)."),
    ("nuevo_propietario", "Propietario", lambda t: t.strip() if len(re.findall(r"[^\W\d_]{2,}", t)) >= 2 else None,
     "¿Nos escribe su nombre y apellido completos?"),
    ("nuevo_cedula", "Cédula", lambda t: digitos(t) if 5 <= len(digitos(t)) <= 12 else None,
     "¿Nos escribe la cédula solo con números?"),
    ("nuevo_direccion", "Dirección", lambda t: t.strip() if len(t.strip()) >= 5 else None,
     "¿Nos escribe su dirección completa?"),
    ("nuevo_telefonos", "Teléfonos", lambda t: t.strip() if len(digitos(t)) >= 7 else None,
     "¿Nos escribe un número de teléfono completo?"),
    ("nuevo_correo", "Correo", validar_correo, "¿Nos escribe un correo válido? (ej. nombre@gmail.com)"),
    ("nuevo_familiar", "Familiar de contacto", lambda t: t.strip() if con_letras(t) and len(digitos(t)) >= 7 else None,
     "Necesitamos el *nombre* y el *teléfono* del familiar en el mismo mensaje."),
]


PALABRAS_DESPEDIDA = ("finalizar", "terminar", "chao", "adios", "hasta luego", "hasta pronto", "eso es todo")
PALABRAS_SOLICITUD = ("agendar", "cita", "servicio", "necesito una consulta", "quiero una consulta", "solicitar")
PALABRAS_SALUDO = {"hola", "holi", "buenas", "buenos", "buen", "dia", "dias", "tardes", "noches", "saludos", "que",
                   "tal", "como", "esta", "estan", "muy", "doctor", "doctora", "dra", "dr"}


def es_saludo(t: str) -> bool:
    """'Hola', 'hola buenas tardes!!' -> True. 'Hola, ya está lista mi mascota' -> False (dice algo más)."""
    palabras = re.sub(r"(.)\1+", r"\1", re.sub(r"[^a-z ]", " ", t)).split()  # "holaaa" -> "hola"
    return bool(palabras) and palabras[0] in PALABRAS_SALUDO and all(p in PALABRAS_SALUDO for p in palabras)


def numero_emoji(n: int) -> str:
    """1 -> 1️⃣, 10 -> 🔟, 11 -> 1️⃣1️⃣."""
    return NUMEROS[n - 1] if n <= len(NUMEROS) else "".join(NUMEROS[int(d) - 1] if d != "0" else "0️⃣" for d in str(n))


def elegir_opcion(t: str, opciones: list[str]) -> str | None:
    """'3', 'cardio', 'cita con cardiología' -> 'Cardiología'."""
    numero = re.match(r"\s*(\d+)", t)
    if numero:
        i = int(numero.group(1))
        return opciones[i - 1] if 1 <= i <= len(opciones) else None
    exactas = [o for o in opciones if normalizar(o) in t]
    if len(exactas) == 1:
        return exactas[0]
    palabras = [p for p in re.findall(r"[a-z]+", t) if len(p) >= 3]

    def parecidas(p: str, w: str) -> bool:
        # "gatica" ~ "gato", "oftamologo" ~ "oftalmologia", "europeo" ~ "europea": mismo comienzo de palabra.
        return len(os.path.commonprefix([p, w])) >= min(4, len(w) - 1)

    puntos = {o: sum(1 for w in re.findall(r"[a-z]+", normalizar(o)) if len(w) >= 3
                     and any(parecidas(p, w) for p in palabras)) for o in opciones}
    mejor = max(puntos.values(), default=0)
    ganadoras = [o for o, n in puntos.items() if n == mejor]
    return ganadoras[0] if mejor and len(ganadoras) == 1 else None


def huella_opcion(opcion: str) -> bytes:
    """WhatsApp identifica cada opción votada en una encuesta por el SHA-256 de su texto."""
    return hashlib.sha256(opcion.encode("utf-8")).digest()


@dataclass
class Encuesta:
    titulo: str
    opciones: list[str]
    atras: bool = False  # añade "0️⃣ Volver atrás" (en todas las listas menos la principal de servicios)

    def como_texto(self) -> str:
        """Menú escrito con números en emoji, para responder con el número."""
        lineas = "\n".join(f"{numero_emoji(i + 1)}  {o}" for i, o in enumerate(self.opciones))
        if self.atras:
            lineas += f"\n0️⃣  {OPCION_ATRAS}"
        return f"{self.titulo}\n\n{lineas}\n\n✍️ _Responda solo con el número de la opción._"


OPCION_ATRAS = "Volver atrás ↩️"


def es_volver(t: str) -> bool:
    """'0', 'volver', 'atrás', 'regresar al menú', 'me equivoqué'... (texto ya normalizado)."""
    t = t.replace("↩", "").replace("️", "").replace("0️⃣", "0").strip(" *.!¡,")
    return t in ("0", "0⃣") or (len(t) <= 40 and bool(re.fullmatch(
        r"(quiero |deseo |puedo )?(volver|regresar|devolver(me)?)( (atras|al menu|a la lista|al inicio|"
        r"a la lista anterior|al paso anterior))?|atras|para atras|me equivoque.*|me confundi.*", t)))


@dataclass
class Imagen:
    """Imagen que el menú envía al cliente, p. ej. el esquema de vacunación."""
    ruta: str  # relativa a la carpeta del asistente o absoluta
    pie: str = ""

    @property
    def archivo(self) -> Path:
        ruta = Path(self.ruta)
        return ruta if ruta.is_absolute() else CARPETA / ruta


@dataclass
class Resultado:
    mensajes: list = field(default_factory=list)  # textos (str) e imágenes (Imagen) a enviar ya, en orden
    encuesta: Encuesta | None = None  # se envía después de los textos
    atender: bool = False  # True: el chat pasa a "Mensajes pendientes" para el personal
    resumen: str = ""  # resumen de la solicitud recogida por el menú
    urgente: bool = False
    cerrar: bool = False  # True: el cliente dio por finalizada la conversación
    datos: dict | None = None  # datos recogidos por el menú: se muestran en la burbuja de aviso


# ---------------------------------------------------------------- Agenda de citas

AGENDA = SESION.parent / "agenda.json"  # citas, espacios apartados y bloqueos (se conservan al reiniciar)
PASO_AGENDA = 15  # minutos de cada casilla de la agenda
AGENDA_INICIAL = {
    "inicio": "09:00", "fin": "20:30", "fin_domingo": "19:00", "almuerzo": ["12:00", "13:00"],
    "max_opciones": 6,  # horarios que se ofrecen al cliente
    # Duración de cada servicio en minutos (se busca este texto en el nombre del servicio; 0 = no usa la agenda).
    "duraciones": [["resultado", 0], ["lectura", 0], ["revision", 30], ["consulta general", 50], ["vacuna", 15], ["unas", 15],
                   ["ecograf", 30], ["examen", 30]],
    # Hora límite de algunos servicios (p. ej. las vacunas se aplican hasta las 5:00 pm).
    "limites": [["vacuna", "17:00"]],
}
DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def a_minutos(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def hora_texto(minutos: int) -> str:
    """540 -> "9:00 am"; 780 -> "1:00 pm"."""
    h, m = divmod(minutos, 60)
    return f"{(h - 1) % 12 + 1}:{m:02d} {'am' if h < 12 else 'pm'}"


def dia_texto(fecha, con_fecha: bool = True) -> str:
    """"hoy", "mañana" o "jueves 31/12"."""
    hoy = datetime.now().date()
    base = "hoy" if fecha == hoy else "mañana" if (fecha - hoy).days == 1 else DIAS_SEMANA[fecha.weekday()]
    if not con_fecha:
        return base
    return f"{base}, {DIAS_SEMANA[fecha.weekday()]} {fecha:%d/%m}" if base in ("hoy", "mañana") else \
        f"{base} {fecha:%d/%m}"


def leer_hora(texto: str) -> int | None:
    """"3:30 pm", "15:30", "3pm", "3.30 p. m." -> minutos desde medianoche. Sin am/pm, 1 a 8 se toman como pm."""
    t = normalizar(texto).replace(" ", "")
    m = re.search(r"(\d{1,2})(?:[:.h](\d{2}))?(a\.?m\.?|p\.?m\.?)?", t)
    if not m:
        return None
    h, mi, sufijo = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").replace(".", "")
    if h > 23 or mi > 59:
        return None
    if sufijo == "pm" and h < 12:
        h += 12
    elif sufijo == "am" and h == 12:
        h = 0
    elif not sufijo and 1 <= h <= 8:
        h += 12
    return h * 60 + mi


def leer_fecha(texto: str):
    """"hoy", "mañana", "pasado mañana", "30/12" o "30/12/2026" -> fecha (o None)."""
    from datetime import date, timedelta

    t = normalizar(texto).strip()
    hoy = datetime.now().date()
    if not t or t.startswith("hoy"):
        return hoy
    if t.startswith("pasado"):
        return hoy + timedelta(days=2)
    if t.startswith("manana"):
        return hoy + timedelta(days=1)
    m = re.search(r"(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?", t)
    if m:
        anio = int(m.group(3)) if m.group(3) else hoy.year
        anio += 2000 if anio < 100 else 0
        try:
            fecha = date(anio, int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
        if not m.group(3) and fecha < hoy:  # "05/01" en diciembre es enero del año siguiente
            fecha = date(anio + 1, fecha.month, fecha.day)
        return fecha
    for i, dia in enumerate(DIAS_SEMANA):
        if t.startswith(normalizar(dia)):
            return hoy + timedelta(days=(i - hoy.weekday()) % 7 or 7)
    return None


class Agenda:
    """Agenda de un día por casillas de 15 minutos: citas confirmadas, espacios apartados por clientes desde el
    menú (pendientes de confirmar) y bloqueos que el personal marca a mano."""

    def __init__(self, config: dict | None = None):
        self.config = {**AGENDA_INICIAL, **(config or {})}
        self.al_cambiar = None  # la interfaz pone aquí su función para redibujar la barra
        try:
            self.citas: list[dict] = json.loads(AGENDA.read_text(encoding="utf-8")).get("citas", [])
        except (OSError, ValueError):
            self.citas = []
        hace_una_semana = (datetime.now().date().toordinal() - 7)
        self.citas = [c for c in self.citas if datetime.fromisoformat(c["fecha"]).toordinal() >= hace_una_semana]

    # ---- configuración

    def horario(self, fecha) -> tuple[int, int, tuple[int, int]]:
        """(apertura, cierre, (inicio almuerzo, fin almuerzo)) en minutos."""
        fin = self.config["fin_domingo"] if fecha.weekday() == 6 and self.config.get("fin_domingo") else \
            self.config["fin"]
        almuerzo = self.config.get("almuerzo") or ["00:00", "00:00"]
        return a_minutos(self.config["inicio"]), a_minutos(fin), (a_minutos(almuerzo[0]), a_minutos(almuerzo[1]))

    def duracion(self, servicio: dict | None) -> int:
        """Minutos que ocupa el servicio en la agenda (0 si no se agenda por casillas)."""
        if not servicio:
            return 0
        if "duracion" in servicio:
            return int(servicio["duracion"] or 0)
        nombre = normalizar(servicio.get("nombre", ""))
        return next((int(d) for clave, d in self.config["duraciones"] if normalizar(clave) in nombre), 0)

    def limite(self, servicio: dict | None) -> int | None:
        """Hora (en minutos) hasta la que debe terminar el servicio, si tiene límite."""
        if not servicio:
            return None
        if servicio.get("hasta"):
            return a_minutos(servicio["hasta"])
        nombre = normalizar(servicio.get("nombre", ""))
        return next((a_minutos(h) for clave, h in self.config.get("limites", []) if normalizar(clave) in nombre), None)

    # ---- consultas

    def del_dia(self, fecha) -> list[dict]:
        iso = fecha.isoformat()
        return sorted((c for c in self.citas if c["fecha"] == iso), key=lambda c: c["inicio"])

    def ocupado(self, fecha, inicio: int, fin: int, ignorar: str | None = None) -> bool:
        return any(c["inicio"] < fin and inicio < c["inicio"] + c["dur"] and c["id"] != ignorar
                   for c in self.del_dia(fecha))

    def libres(self, fecha, duracion: int, maximo: int | None = None, seguidos: bool = True,
               hasta: int | None = None) -> list[int]:
        """Horas de inicio libres para un servicio de `duracion` minutos. Con `seguidos`, no se solapan entre sí
        (2:00, 2:50…), que es lo que se ofrece al cliente."""
        abre, cierra, (al_ini, al_fin) = self.horario(fecha)
        cierra = min(cierra, hasta) if hasta else cierra
        t = abre
        if fecha == datetime.now().date():  # hoy: desde dentro de un rato, en una casilla redonda
            ahora = datetime.now()
            desde = ahora.hour * 60 + ahora.minute + PASO_AGENDA
            t = max(t, -(-desde // PASO_AGENDA) * PASO_AGENDA)
        resultado: list[int] = []
        while t + duracion <= cierra and (maximo is None or len(resultado) < maximo):
            choca_almuerzo = t < al_fin and al_ini < t + duracion
            if not choca_almuerzo and not self.ocupado(fecha, t, t + duracion):
                resultado.append(t)
                t += -(-duracion // PASO_AGENDA) * PASO_AGENDA if seguidos else PASO_AGENDA
            else:
                t += PASO_AGENDA
        return resultado

    def esta_libre(self, fecha, inicio: int, duracion: int, hasta: int | None = None) -> bool:
        """¿Se puede agendar a esa hora? (dentro del horario, fuera del almuerzo y sin chocar con nada)."""
        abre, cierra, (al_ini, al_fin) = self.horario(fecha)
        cierra = min(cierra, hasta) if hasta else cierra
        ahora = datetime.now()
        if fecha == ahora.date() and inicio < ahora.hour * 60 + ahora.minute:
            return False
        return (abre <= inicio and inicio + duracion <= cierra and not (inicio < al_fin and al_ini < inicio + duracion)
                and not self.ocupado(fecha, inicio, inicio + duracion))

    def proximos_libres(self, duracion: int, saltar_hoy: bool = False,
                        hasta: int | None = None) -> tuple[object, list[int]]:
        """El primer día (hoy o los siguientes 6) con horarios libres, y unas horas repartidas a lo largo del día
        (no solo las primeras de la mañana)."""
        from datetime import timedelta

        hoy = datetime.now().date()
        maximo = self.config.get("max_opciones", 6)
        for i in range(1 if saltar_hoy else 0, 7):
            fecha = hoy + timedelta(days=i)
            horas = self.libres(fecha, duracion, hasta=hasta)
            if horas:
                if len(horas) > maximo:
                    horas = [horas[round(k * (len(horas) - 1) / (maximo - 1))] for k in range(maximo)]
                return fecha, sorted(set(horas))
        return hoy, []

    # ---- cambios

    def reservar(self, fecha, inicio: int, duracion: int, estado: str, **datos) -> dict:
        cita = {"id": hashlib.md5(f"{time.time()}{inicio}{datos}".encode()).hexdigest()[:10],
                "fecha": fecha.isoformat(), "inicio": inicio, "dur": duracion, "estado": estado, **datos}
        self.citas.append(cita)
        self.guardar()
        return cita

    def buscar(self, id_cita: str) -> dict | None:
        return next((c for c in self.citas if c["id"] == id_cita), None)

    def confirmar(self, id_cita: str, fecha=None, inicio: int | None = None) -> dict | None:
        cita = self.buscar(id_cita)
        if cita:
            cita["estado"] = "confirmada"
            if fecha is not None:
                cita["fecha"] = fecha.isoformat()
            if inicio is not None:
                cita["inicio"] = inicio
            self.guardar()
        return cita

    def actualizar(self, id_cita: str, **campos):
        cita = self.buscar(id_cita)
        if cita:
            cita.update(campos)
            self.guardar()

    def quitar(self, id_cita: str):
        self.citas = [c for c in self.citas if c["id"] != id_cita]
        self.guardar()

    def liberar_pendientes(self, clave: str):
        """Suelta los espacios apartados por un cliente que no llegaron a confirmarse."""
        antes = len(self.citas)
        self.citas = [c for c in self.citas if not (c.get("clave") == clave and c["estado"] == "pendiente")]
        if len(self.citas) != antes:
            self.guardar()

    def guardar(self):
        try:
            temporal = AGENDA.with_suffix(".tmp")
            temporal.write_text(json.dumps({"citas": self.citas}, ensure_ascii=False), encoding="utf-8")
            os.replace(temporal, AGENDA)
        except OSError as e:
            logging.getLogger(__name__).warning("No se pudo guardar la agenda: %s", e)
        if self.al_cambiar:
            self.al_cambiar()


class Recepcion:
    """Menú automático: saluda al primer mensaje del día, pregunta el servicio y recoge los datos."""

    def __init__(self, menu: dict):
        self.menu = menu
        self.nombre_actual = ""
        self.agenda: Agenda | None = None  # la interfaz la conecta: con ella se ofrecen los horarios libres
        try:
            self.estado: dict[str, dict] = json.loads(ESTADO_RECEPCION.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.estado = {}
        hoy = datetime.now().date().isoformat()  # los pasos de días anteriores ya no sirven
        self.estado = {c: e for c, e in self.estado.items() if e.get("fecha") == hoy}
        # La interfaz pone aquí su programador (raiz.after): los guardados seguidos se juntan en uno solo.
        self.programar = None
        self._guardado_pendiente = False

    def guardar(self):
        if self.programar is None:
            self.guardar_ahora()
        elif not self._guardado_pendiente:
            self._guardado_pendiente = True
            self.programar(800, self.guardar_ahora)

    def guardar_ahora(self):
        self._guardado_pendiente = False
        try:
            ESTADO_RECEPCION.write_text(json.dumps(self.estado, ensure_ascii=False), encoding="utf-8")
        except OSError as e:
            logging.getLogger(__name__).warning("No se pudo guardar el estado del menú: %s", e)

    def cerrar(self, clave: str):
        """Olvida el paso del menú: el próximo mensaje de este cliente recibe de nuevo el saludo."""
        if self.estado.pop(clave, None) is not None:
            self.guardar()

    def paso_hoy(self, clave: str) -> str | None:
        e = self.estado.get(clave)
        return e["paso"] if e and e["fecha"] == datetime.now().date().isoformat() else None

    def pregunta_actual(self, clave: str) -> list[str]:
        """Vuelve a formular lo que se le estaba preguntando al cliente (para retomar tras una interrupción)."""
        e = self.estado[clave]
        paso, datos = e["paso"], e["datos"]
        if paso.startswith("nuevo_"):
            return [self.texto(paso, mascota=datos.get("Mascota", "su mascota"))]
        if paso == "historia":
            return [Encuesta(self.texto("encuesta_historia"), OPCIONES_HISTORIA, atras=True).como_texto()]
        if paso == "horario" and e.get("horarios"):
            return [Encuesta(e["horarios"]["titulo"], e.get("opciones", []), atras=True).como_texto()]
        if paso == "opcion" and (servicio := self.servicio_actual(e)):
            return [Encuesta(self.pregunta_opciones(servicio), servicio.get("opciones", []), atras=True).como_texto()]
        if paso == "adicional" and (servicio := self.servicio_actual(e)):
            return [self.pregunta_extra(e, servicio)[0]]
        if paso == "cedula" and (servicio := self.servicio_actual(e)) and (
                servicio.get("solo_cedula") or datos.get("Tipo de cita") == OPCIONES_CONTROL[1]):
            return [self.texto("pedir_cedula_revision")]
        if paso == "particular" and (servicio := self.servicio_actual(e)):
            return [Encuesta(servicio.get("pregunta_particular") or self.texto("pregunta_particular"),
                             OPCIONES_PARTICULAR, atras=True).como_texto()]
        if paso == "control":
            opcion = datos.get((self.servicio_actual(e) or {}).get("etiqueta_opciones") or "Opción", "")
            return [Encuesta(self.texto("pregunta_control", opcion=opcion), OPCIONES_CONTROL, atras=True).como_texto()]
        if paso.startswith("propia_") and (servicio := self.servicio_actual(e)):
            preguntas = servicio.get("preguntas", [])
            i = int(paso.split("_")[1])
            return [preguntas[i]["pregunta"]] if i < len(preguntas) else []
        textos = {"cedula": "pedir_cedula", "paciente": "pedir_paciente", "producto": "pregunta_producto",
                  "cedula_integrante": "pedir_cedula_integrante"}
        return [self.texto(textos[paso], servicio=datos.get("servicio", ""))] if paso in textos else []

    def marcar_libre(self, clave: str):
        """Cliente atendido fuera del menú: no se le muestra el menú hasta que salude o pida un servicio."""
        hoy = datetime.now().date().isoformat()
        e = self.estado.get(clave)
        if not e or e["fecha"] != hoy:
            e = self.estado[clave] = {"fecha": hoy, "datos": {}}
        e["paso"], e["intentos"], e["opciones"] = "libre", 0, []
        self.guardar()

    def preguntar_cierre(self, clave: str, nombre: str) -> str:
        """Texto que pregunta al cliente si da por finalizada la conversación; su respuesta se lee en procesar()."""
        self.nombre_actual = primer_nombre(nombre)
        e = self.estado.setdefault(clave, {"fecha": datetime.now().date().isoformat(), "datos": {}})
        e["paso"], e["intentos"], e["opciones"] = "cierre", 0, []
        self.guardar()
        return self.texto("pregunta_cierre")

    def en_menu_hoy(self) -> int:
        hoy = datetime.now().date().isoformat()
        return sum(1 for e in self.estado.values() if e["fecha"] == hoy and e["paso"] not in ("libre", "cierre"))

    def texto(self, clave: str, **datos) -> str:
        datos.setdefault("servicio", "")
        datos.setdefault("nombre", self.nombre_actual)
        datos.setdefault("mascota", "su mascota")
        return self.menu[clave].format(saludo=saludo_del_momento(), negocio=NOMBRE_NEGOCIO, **datos)

    def preguntar(self, e: dict, titulo: str, opciones: list[str], antes: list[str] | None = None) -> Resultado:
        """Envía una pregunta con opciones: como encuesta para tocar, o como lista numerada."""
        atras = e["paso"] != "servicio"
        antes = antes or []
        if self.menu.get("usar_encuestas", True) and 2 <= len(opciones) + atras <= MAX_OPCIONES_ENCUESTA:
            e["opciones"] = opciones + [OPCION_ATRAS] * atras  # el voto "Volver atrás" se lee como es_volver()
            self.guardar()
            return Resultado(mensajes=antes, encuesta=Encuesta(titulo, e["opciones"]))
        e["opciones"] = opciones
        self.guardar()
        return Resultado(mensajes=antes + [Encuesta(titulo, opciones, atras).como_texto()])

    def agenda_llena(self) -> bool:
        """El botón "Agenda de hoy llena" vale solo para el día en que se activó."""
        return self.menu.get("agenda_llena") == datetime.now().date().isoformat()

    def preguntar_servicio(self, e: dict, antes: list[str] | None = None) -> Resultado:
        nombres = [s["nombre"] for s in self.menu["servicios"]]
        return self.preguntar(e, self.texto("encuesta_servicio"), nombres, antes)

    def preguntar_historia(self, e: dict, antes: list[str] | None = None) -> Resultado:
        return self.preguntar(e, self.texto("encuesta_historia"), OPCIONES_HISTORIA, antes)

    def opcion_votada(self, clave: str, huellas: list[bytes]) -> str | None:
        """Traduce un voto de encuesta al texto de la opción elegida."""
        e = self.estado.get(clave)
        if not e or not huellas:
            return None
        for opcion in e.get("opciones", []):
            if huella_opcion(opcion) in huellas:
                return opcion
        return None

    def procesar(self, clave: str, nombre: str, texto: str) -> Resultado:
        """Avanza el menú con la respuesta del cliente; recuerda cada paso para poder "Volver atrás"."""
        if not self.menu.get("activo"):
            return Resultado(atender=True)
        e = self.estado.get(clave)
        if e and e["fecha"] == datetime.now().date().isoformat() and es_volver(normalizar(texto)):
            self.nombre_actual = primer_nombre(nombre)
            if e["paso"] == "libre":  # p. ej. eligió "Otra consulta" por error: se le muestra otra vez la lista
                return self.volver_al_menu(e, "volver_atras")
            if e.get("pila"):
                e["paso"], e["datos"] = e["pila"].pop()
                e["intentos"] = 0
                return self.repreguntar(e, [self.texto("volver_atras")])
            if e["paso"] not in ("servicio", "cierre"):  # sin pasos guardados (p. ej. de antes de actualizar)
                return self.volver_al_menu(e, "volver_atras")
        if e and e["fecha"] == datetime.now().date().isoformat() and e["paso"] not in ("libre", "cierre") and (
                medio := MULTIMEDIA.match(texto.strip())):
            if not medio.group(2).strip():
                # Imagen, sticker o audio sin texto en medio del menú: no es el dato que se pedía.
                self.nombre_actual = primer_nombre(nombre)
                return self.no_entendido(e, lambda: self.repreguntar(e, [self.texto("seguir_menu")]))
            texto = medio.group(2).strip()  # imagen con texto: el texto sí puede ser la respuesta
        previo = (e["paso"], dict(e["datos"])) if e else None
        resultado = self._procesar(clave, nombre, texto)
        if previo and self.estado.get(clave) is e and e["paso"] != previo[0] and previo[0] not in ("libre", "cierre"):
            if e["paso"] in ("libre", "cierre"):
                e.pop("pila", None)  # el menú terminó
            else:
                e.setdefault("pila", []).append(previo)
                self.guardar()
            if previo[0] == "servicio" and e["paso"] not in ("opcion", "historia", "control", "particular") and resultado.mensajes:
                # Pregunta escrita (sin lista): se recuerda cómo volver por si eligió mal el servicio.
                resultado.mensajes.append(self.texto("pista_volver"))
        return resultado

    def desde_voz(self, clave: str, nombre: str, texto: str, tipo: str, servicio: str) -> Resultado | None:
        """Nota de voz ya transcrita. Si pide un servicio del menú, se le abre directamente; si pide algo que no está
        en el menú, se le avisa al personal (burbuja negra). None: se procesa como texto normal (p. ej. un dato)."""
        if not self.menu.get("activo"):
            return None
        paso = self.paso_hoy(clave)
        if paso not in (None, "servicio", "libre", "cierre"):
            return None  # está respondiendo un dato del menú (cédula, nombre...): la transcripción es la respuesta
        t = normalizar(texto)
        if paso is None and any(normalizar(p) in t for p in self.menu["palabras_urgencia"] if p.strip()):
            return None  # posible urgencia: el menú la pasa directo al personal
        nombres = [s["nombre"] for s in self.menu["servicios"]]
        if tipo == "servicio" and servicio not in nombres:
            tipo = "otro"
        if tipo not in ("servicio", "otro"):
            return None  # saludo o dato suelto: el menú sigue como siempre
        if paso == "cierre" and tipo == "otro" and len(t) <= 40:
            return None  # p. ej. "no, gracias": es la respuesta a si finaliza
        self.nombre_actual = primer_nombre(nombre)
        hoy = datetime.now().date().isoformat()
        antes: list = []
        if paso is None:
            antes.append(self.texto("saludo"))
            if self.agenda_llena():
                antes.append(self.texto("aviso_agenda_llena"))
        if tipo == "servicio":
            self.estado[clave] = {"fecha": hoy, "paso": "servicio", "datos": {}, "intentos": 0, "opciones": nombres}
            resultado = self.procesar(clave, nombre, str(nombres.index(servicio) + 1))
            resultado.mensajes[:0] = antes + [self.texto("audio_entendido", servicio=servicio)]
            return resultado
        self.estado[clave] = {"fecha": hoy, "paso": "libre", "datos": {}, "intentos": 0, "opciones": []}
        self.guardar()
        if paso != "libre":
            antes.append(self.texto("audio_personal"))
        return Resultado(mensajes=antes, atender=True,
                         resumen=self.resumir({"Mensaje": texto}, "Nota de voz: pide algo que no está en el menú"),
                         datos={"servicio": SERVICIO_VOZ, "Mensaje": texto})

    def repreguntar(self, e: dict, antes: list) -> Resultado:
        """Vuelve a hacer la pregunta del paso actual (tras "Volver atrás")."""
        paso = e["paso"]
        if paso == "servicio":
            return self.preguntar_servicio(e, antes)
        if paso == "historia":
            return self.preguntar_historia(e, antes)
        if paso == "control":
            return self.preguntar_control(e, antes)
        if paso == "particular" and (servicio := self.servicio_actual(e)):
            return self.preguntar_particular(e, servicio, antes)
        if paso == "horario" and self.agenda and e.get("horarios"):
            return self.ofrecer_horarios(e, e["horarios"]["dur"], antes)
        if paso == "opcion" and (servicio := self.servicio_actual(e)):
            return self.preguntar(e, self.pregunta_opciones(servicio), servicio["opciones"], antes)
        e["opciones"] = []
        self.guardar()
        return Resultado(mensajes=antes + self.pregunta_actual(self._clave_de(e)))

    def _clave_de(self, e: dict) -> str:
        return next(c for c, v in self.estado.items() if v is e)

    def _procesar(self, clave: str, nombre: str, texto: str) -> Resultado:
        self.nombre_actual = primer_nombre(nombre)
        hoy = datetime.now().date().isoformat()
        t = normalizar(texto).strip()
        e = self.estado.get(clave)
        reiniciar = t.strip("*. ") in ("menu", "inicio")

        if e is None or e["fecha"] != hoy or reiniciar:
            if any(normalizar(p) in t for p in self.menu["palabras_urgencia"] if p.strip()):
                # Ante una posible urgencia no se muestra el menú: pasa directo al personal.
                self.estado[clave] = {"fecha": hoy, "paso": "libre", "datos": {}, "intentos": 0}
                self.guardar()
                return Resultado(atender=True, urgente=True, resumen="⚠️ Posible URGENCIA: atender de inmediato",
                                 datos={"servicio": "Urgencia", "mensaje": texto.strip()})
            e = self.estado[clave] = {"fecha": hoy, "paso": "servicio", "datos": {}, "intentos": 0}
            antes = [self.texto("saludo")]
            if self.agenda_llena():
                antes.append(self.texto("aviso_agenda_llena"))
            return self.preguntar_servicio(e, antes)

        paso, datos = e["paso"], e["datos"]
        corto = len(t) <= 40 and "?" not in t
        if paso == "libre":
            # Ya terminó el menú: si se despide se cierra; si saluda o pide un servicio, se le muestra la lista otra vez.
            if corto and any(p in t for p in PALABRAS_DESPEDIDA):
                return self.cerrar_conversacion(e)
            if es_saludo(t) or any(p in t for p in PALABRAS_SOLICITUD):
                return self.volver_al_menu(e, "nueva_solicitud")
            return Resultado(atender=True)

        if paso == "cierre":
            if t.startswith("1") or (corto and (re.match(r"no\b", t) or any(
                    p in t for p in ("gracias", "eso es todo", "es todo", "listo", "nada mas", "ninguna")))):
                return self.cerrar_conversacion(e)
            if t.startswith("2") or (corto and re.match(r"(si|otra)\b", t)):
                return self.volver_al_menu(e, "continuar")
            e["paso"] = "libre"
            self.guardar()
            return Resultado(atender=True)  # escribió otra cosa: es un mensaje normal para el personal

        if paso == "servicio":
            servicio = self.elegir_servicio(t, e.get("opciones"))
            if servicio is None:
                return self.no_entendido(e, lambda: self.preguntar_servicio(e, [self.menu["opcion_invalida"]]))
            datos["servicio"] = servicio["nombre"]
            e["intentos"] = 0
            flujo = servicio.get("flujo", "cita")
            if flujo == "producto":
                return self.siguiente(e, "producto", "pregunta_producto")
            if flujo == "humano":
                e["paso"] = "libre"
                self.guardar()
                return Resultado(mensajes=[self.texto("otra_consulta", servicio=datos["servicio"])])
            antes = [self.texto("intro_historia", servicio=datos["servicio"])]
            if servicio.get("preguntar_particular"):  # exámenes: ¿particulares? (si no, van a los doctores)
                return self.preguntar_particular(e, servicio, antes)
            return self.iniciar_servicio(e, servicio, antes)

        if paso == "particular":
            servicio = self.servicio_actual(e)
            if servicio is None:  # se cambió el menú mientras el cliente respondía
                return self.finalizar(e)
            eleccion = elegir_opcion(t, OPCIONES_PARTICULAR)
            if eleccion is None and corto:
                eleccion = (OPCIONES_PARTICULAR[1] if re.match(r"no\b", t) else
                            OPCIONES_PARTICULAR[0] if re.match(r"(si|sip|claro|particular|correcto)", t) else None)
            if eleccion is None:
                return self.no_entendido(e, lambda: self.preguntar_particular(e, servicio, [self.menu["opcion_invalida"]]))
            datos["Particular"] = "Sí" if eleccion == OPCIONES_PARTICULAR[0] else "No"
            e["intentos"] = 0
            return self.iniciar_servicio(e, servicio, [f"Perfecto: *{'Particular' if datos['Particular'] == 'Sí' else 'No particular'}* ✅"])

        if paso.startswith("propia_"):
            servicio = self.servicio_actual(e)
            preguntas = (servicio or {}).get("preguntas", [])
            i = int(paso.split("_")[1])
            if i >= len(preguntas):  # se cambió el menú mientras el cliente respondía
                return self.finalizar(e)
            valor = None if "?" in texto else con_letras(texto, 1) or (texto.strip() if digitos(texto) else None)
            if not valor:
                return self.no_entendido(e, lambda: Resultado(mensajes=[
                    f"Disculpe, no logré identificar su respuesta 🙏\n\n{preguntas[i]['pregunta']}"]))
            datos[preguntas[i].get("etiqueta") or f"Dato {i + 1}"] = valor
            return self.preguntar_propia(e, servicio, i + 1)

        if paso == "control":
            servicio = self.servicio_actual(e)
            tipo = elegir_opcion(t, OPCIONES_CONTROL) or (
                OPCIONES_CONTROL[1] if re.search(r"\b(control|revis|seguim)", t) else
                OPCIONES_CONTROL[0] if re.search(r"\b(primera|nuev|consult)", t) else None)
            if servicio is None:
                return self.finalizar(e)
            if tipo is None:
                return self.no_entendido(e, lambda: self.preguntar_control(e, [self.menu["opcion_invalida"]]))
            datos["Tipo de cita"] = tipo
            e["intentos"] = 0
            return self.continuar_cita(e, servicio, [f"Perfecto: *{tipo}* ✅"])

        if paso == "opcion":
            servicio = self.servicio_actual(e)
            if servicio is None or not servicio.get("opciones"):  # se cambió el menú mientras el cliente respondía
                return self.finalizar(e)
            opcion = elegir_opcion(t, servicio["opciones"])
            detalles = servicio.get("detalles", {})
            # Opción abierta (p. ej. "Otro examen"): si el cliente escribe directamente lo que necesita, se toma como respuesta.
            abierta = next((o for o in servicio["opciones"] if detalles.get(o, {}).get("pregunta", "").strip()), None)
            if opcion is None and abierta and "?" not in texto and not digitos(texto) and con_letras(texto, 3):
                datos[servicio.get("etiqueta_opciones") or "Opción"] = abierta
                datos[self.pregunta_extra(e, servicio)[1]] = texto.strip()
                e["intentos"] = 0
                return self.continuar_cita(e, servicio, [f"Perfecto: *{texto.strip()}* ✅"])
            if opcion is None:
                return self.no_entendido(e, lambda: self.preguntar(
                    e, self.pregunta_opciones(servicio), servicio["opciones"], [self.menu["opcion_invalida"]]))
            datos[servicio.get("etiqueta_opciones") or "Opción"] = opcion
            e["intentos"] = 0
            antes: list = [f"Perfecto: *{opcion}* ✅"]
            detalle = detalles.get(opcion, {})
            if detalle.get("indicaciones", "").strip():  # p. ej. requisitos del certificado según el viaje
                antes.append(detalle["indicaciones"].strip())
            if detalle.get("imagen") and Imagen(detalle["imagen"]).archivo.exists():  # p. ej. esquema de vacunación
                antes.append(Imagen(detalle["imagen"], detalle.get("pie", "")))
            if servicio.get("flujo") == "datos":  # p. ej. lectura: resultado de exámenes o informe de ecografía
                if servicio.get("aviso", "").strip():
                    antes.append(servicio["aviso"].strip())
                return self.preguntar_propia(e, servicio, 0, antes)
            pregunta = self.pregunta_extra(e, servicio)[0]
            if pregunta:  # p. ej. la fecha del viaje, o qué examen necesita
                e["paso"] = "adicional"
                self.guardar()
                return Resultado(mensajes=antes + [pregunta])
            return self.continuar_cita(e, servicio, antes)

        if paso == "adicional":
            servicio = self.servicio_actual(e)
            if servicio is None:  # se cambió el menú mientras el cliente respondía
                return self.finalizar(e)
            pregunta, etiqueta = self.pregunta_extra(e, servicio)
            valor = None if "?" in texto else con_letras(texto, 1) or (texto.strip() if digitos(texto) else None)
            if not valor:
                return self.no_entendido(e, lambda: Resultado(mensajes=[
                    f"Disculpe, no logré identificar su respuesta 🙏\n\n{pregunta}"]))
            datos[etiqueta] = valor
            e["intentos"] = 0
            return self.continuar_cita(e, servicio, ["¡Muchas gracias! Lo tenemos en cuenta ✅"])

        if paso == "horario":
            return self.elegir_horario(clave, e, texto)

        if paso == "historia":
            if t.startswith("3") or any(p in t for p in ("integrante", "nueva mascota", "mascota nueva",
                                                         "otra mascota", "nuevo miembro", "registrad")):
                datos["historia"] = HISTORIA_INTEGRANTE
                return self.siguiente(e, "cedula_integrante", "pedir_cedula_integrante")
            if t.startswith(("1", "si", "ya")):
                datos["historia"] = "Paciente existente"
                return self.siguiente(e, "cedula", "pedir_cedula")
            if t.startswith(("2", "no", "nuev")):
                datos["historia"] = "Paciente nuevo"
                return self.preguntar_dato(e, 0, [self.texto("datos_nuevo")])
            return self.no_entendido(e, lambda: self.preguntar_historia(e, [self.menu["opcion_invalida"]]))

        if paso == "cedula_integrante":
            numeros = re.sub(r"\D", "", texto)
            if not 5 <= len(numeros) <= 12:
                return self.no_entendido(e, lambda: Resultado(mensajes=[self.menu["cedula_invalida"]]))
            datos["Cédula del propietario"] = numeros
            return self.preguntar_dato(e, 0, [self.texto("datos_integrante")])

        if paso == "cedula":
            numeros = re.sub(r"\D", "", texto)
            if len(numeros) < 5:
                return self.no_entendido(e, lambda: Resultado(mensajes=[self.menu["cedula_invalida"]]))
            datos["cédula"] = numeros
            return self.siguiente(e, "paciente", "pedir_paciente")

        if paso.startswith("nuevo_"):
            i = next((n for n, c in enumerate(CAMPOS_NUEVO) if c[0] == paso), None)
            if i is None:  # paso de una versión anterior: se vuelve a empezar la recogida de datos
                return self.preguntar_dato(e, 0)
            _, etiqueta, validar, ayuda = CAMPOS_NUEVO[i]
            valor = None if "?" in texto else validar(texto)  # una pregunta nunca es el dato que se pide
            if not valor:
                return self.no_entendido(e, lambda: Resultado(mensajes=[self.texto("dato_invalido", ayuda=ayuda)]))
            datos[etiqueta] = valor
            return self.preguntar_dato(e, i + 1)

        if paso == "paciente":
            datos["paciente"] = texto.strip()
        elif paso == "producto":
            datos["producto buscado"] = texto.strip()
        return self.finalizar(e)

    def elegir_servicio(self, t: str, mostrada: list[str] | None = None) -> dict | None:
        """Servicio que eligió el cliente. Un número se lee según la lista que él vio (`mostrada`): si el menú
        cambió de orden mientras tanto, "6" sigue siendo lo que decía su lista, no lo que dice la nueva."""
        servicios = self.menu["servicios"]
        numero = re.match(r"\s*(\d+)", t)
        if numero:
            i = int(numero.group(1))
            if mostrada and 1 <= i <= len(mostrada):
                elegido = next((s for s in servicios if s["nombre"] == mostrada[i - 1]), None)
                if elegido:
                    return elegido
            return servicios[i - 1] if 1 <= i <= len(servicios) else None
        coincidencias = [s for s in servicios if normalizar(s["nombre"]) in t or (len(t) >= 4 and t in normalizar(s["nombre"]))]
        return coincidencias[0] if len(coincidencias) == 1 else None

    def siguiente(self, e: dict, paso: str, mensaje: str) -> Resultado:
        e["paso"], e["intentos"], e["opciones"] = paso, 0, []
        self.guardar()
        return Resultado(mensajes=[self.texto(mensaje, servicio=e["datos"].get("servicio", ""))])

    def servicio_actual(self, e: dict) -> dict | None:
        return next((s for s in self.menu["servicios"] if s["nombre"] == e["datos"].get("servicio")), None)

    @staticmethod
    def pregunta_opciones(servicio: dict) -> str:
        return servicio.get("pregunta_opciones") or f"¿Qué opción de *{servicio['nombre']}* necesita?"

    def pregunta_extra(self, e: dict, servicio: dict) -> tuple[str, str]:
        """Pregunta que sigue a la opción elegida y nombre del dato: la propia de la opción o la del servicio."""
        opcion = e["datos"].get(servicio.get("etiqueta_opciones") or "Opción")
        detalle = servicio.get("detalles", {}).get(opcion, {}) if opcion else {}
        if detalle.get("pregunta", "").strip():  # p. ej. "Otro examen": ¿cuál necesita?
            return detalle["pregunta"].strip(), detalle.get("etiqueta") or "Dato adicional"
        return servicio.get("pregunta_adicional", "").strip(), servicio.get("etiqueta_adicional") or "Dato adicional"

    def preguntar_particular(self, e: dict, servicio: dict, antes: list | None = None) -> Resultado:
        e["paso"] = "particular"
        return self.preguntar(e, servicio.get("pregunta_particular") or self.texto("pregunta_particular"),
                              OPCIONES_PARTICULAR, antes)

    def iniciar_servicio(self, e: dict, servicio: dict, antes: list) -> Resultado:
        """Primera pregunta propia del servicio elegido (tras el '¿particular?' si el servicio lo pide)."""
        e["opciones"] = []
        if servicio.get("opciones"):  # p. ej. "Cita con especialista": primero se elige la especialidad
            e["paso"] = "opcion"
            return self.preguntar(e, self.pregunta_opciones(servicio), servicio["opciones"], antes)
        if servicio.get("flujo") == "datos":  # p. ej. resultados de exámenes: solo sus preguntas, sin historia
            if servicio.get("aviso", "").strip():
                antes.append(servicio["aviso"].strip())
            return self.preguntar_propia(e, servicio, 0, antes)
        pregunta = self.pregunta_extra(e, servicio)[0]
        if pregunta:  # p. ej. Cirugías: "¿Qué tipo de cirugía?" y se espera la respuesta antes de seguir
            e["paso"] = "adicional"
            self.guardar()
            return Resultado(mensajes=antes + [pregunta])
        return self.continuar_cita(e, servicio, antes)

    def preguntar_propia(self, e: dict, servicio: dict, i: int, antes: list | None = None) -> Resultado:
        """Pregunta número i de un servicio con preguntas propias; al terminar, la solicitud pasa al personal."""
        preguntas = servicio.get("preguntas", [])
        if i >= len(preguntas):
            return self.finalizar(e)
        e["paso"], e["intentos"], e["opciones"] = f"propia_{i}", 0, []
        self.guardar()
        return Resultado(mensajes=(antes or []) + [preguntas[i]["pregunta"]])

    def preguntar_control(self, e: dict, antes: list | None = None) -> Resultado:
        e["paso"] = "control"
        opcion = e["datos"].get((self.servicio_actual(e) or {}).get("etiqueta_opciones") or "Opción", "")
        return self.preguntar(e, self.texto("pregunta_control", opcion=opcion or e["datos"].get("servicio", "")),
                              OPCIONES_CONTROL, antes)

    def continuar_cita(self, e: dict, servicio: dict, antes: list) -> Resultado:
        """Envía el aviso del servicio (si tiene, p. ej. un abono) y pregunta si ya es paciente."""
        if servicio.get("preguntar_control") and "Tipo de cita" not in e["datos"]:
            return self.preguntar_control(e, antes)  # p. ej. especialista: ¿primera vez o revisión de control?
        if servicio.get("aviso", "").strip():
            antes.append(servicio["aviso"].strip())
            e["datos"]["⚠️ aviso enviado al cliente"] = servicio["aviso"].strip().splitlines()[0]
        if servicio.get("solo_cedula") or e["datos"].get("Tipo de cita") == OPCIONES_CONTROL[1]:
            # p. ej. revisión: ya es paciente, basta la cédula y el nombre de la mascota
            e["datos"]["historia"] = "Paciente existente"
            e["paso"], e["intentos"], e["opciones"] = "cedula", 0, []
            self.guardar()
            return Resultado(mensajes=antes + [self.texto("pedir_cedula_revision")])
        e["paso"] = "historia"
        return self.preguntar_historia(e, antes)

    def cerrar_conversacion(self, e: dict) -> Resultado:
        e["paso"] = "libre"
        self.guardar()
        return Resultado(mensajes=[self.texto("despedida")], cerrar=True)

    def volver_al_menu(self, e: dict, mensaje: str) -> Resultado:
        """Nueva solicitud en la misma conversación: se muestra otra vez la lista de servicios."""
        e["paso"], e["datos"], e["intentos"] = "servicio", {}, 0
        e.pop("pila", None)
        return self.preguntar_servicio(e, [self.texto(mensaje)])

    def preguntar_dato(self, e: dict, i: int, antes: list[str] | None = None) -> Resultado:
        """Pregunta el dato obligatorio número i de un paciente nuevo (salta los que ya dio, p. ej. la especie en Vacunas).
        Si el propietario ya está registrado (nuevo integrante), solo se preguntan los datos de la mascota."""
        total = CAMPOS_MASCOTA if e["datos"].get("historia") == HISTORIA_INTEGRANTE else len(CAMPOS_NUEVO)
        while i < total and CAMPOS_NUEVO[i][1] in e["datos"]:
            i += 1
        if i >= total:
            return self.finalizar(e)
        clave = CAMPOS_NUEVO[i][0]
        e["paso"], e["intentos"], e["opciones"] = clave, 0, []
        self.guardar()
        pregunta = self.texto(clave, mascota=e["datos"].get("Mascota", "su mascota"))
        return Resultado(mensajes=(antes or []) + [pregunta])

    def no_entendido(self, e: dict, repetir) -> Resultado:
        e["intentos"] += 1
        if e["intentos"] >= 3:
            # Tras tres respuestas no válidas, mejor que lo atienda una persona.
            e["paso"] = "libre"
            self.guardar()
            return Resultado(atender=True, resumen=self.resumir(e["datos"], "El cliente no pudo usar el menú"),
                             datos={"servicio": "Atender al cliente", **e["datos"]})
        self.guardar()
        return repetir()

    def finalizar(self, e: dict, antes: list | None = None) -> Resultado:
        # Servicios con duración (consulta, vacunas…): antes de terminar se ofrecen los horarios libres.
        servicio = self.servicio_actual(e) or {}
        if (self.agenda and "Horario solicitado" not in e["datos"] and "Particular" not in e["datos"]
                and servicio.get("flujo", "cita") != "datos"):  # exámenes y resultados: solo datos, sin cita
            duracion = self.agenda.duracion(servicio)
            if duracion:
                return self.ofrecer_horarios(e, duracion, antes)
        e["paso"], e["opciones"] = "libre", []
        self.guardar()
        return Resultado(
            mensajes=(antes or []) + [self.texto("final", servicio=e["datos"].get("servicio", ""))],
            atender=True, resumen=self.resumir(e["datos"]), datos=dict(e["datos"]),
        )

    def ofrecer_horarios(self, e: dict, duracion: int, antes: list | None = None) -> Resultado:
        """Lista de horarios libres del primer día con espacio (mañana si la agenda de hoy está llena)."""
        fecha, horas = self.agenda.proximos_libres(duracion, saltar_hoy=self.agenda_llena(),
                                                   hasta=self.agenda.limite(self.servicio_actual(e)))
        if not horas:
            e["datos"]["Horario solicitado"] = "Sin espacios libres en la agenda (lo coordina el equipo)"
            return self.finalizar(e, antes)
        servicio = e["datos"].get("servicio", "")
        titulo = self.texto("horarios_disponibles", servicio=servicio, duracion=duracion, dia=dia_texto(fecha))
        e["horarios"] = {"fecha": fecha.isoformat(), "horas": horas, "dur": duracion, "titulo": titulo}
        e["paso"] = "horario"
        return self.preguntar(e, titulo, [hora_texto(h) for h in horas] + [OPCION_OTRO_HORARIO], antes)

    def elegir_horario(self, clave: str, e: dict, texto: str) -> Resultado:
        from datetime import date

        info, t = e.get("horarios") or {}, normalizar(texto).strip()
        opciones = [hora_texto(h) for h in info.get("horas", [])]
        numero = re.fullmatch(r"\s*(\d{1,2})\s*", t)
        elegido = None
        if numero and 1 <= int(numero.group(1)) <= len(opciones) + 1:
            elegido = int(numero.group(1)) - 1
        elif "otro" in t or "otra" in t:
            elegido = len(opciones)
        elif (minutos := leer_hora(texto)) is not None:
            if minutos in info.get("horas", []):
                elegido = info["horas"].index(minutos)
            elif self.agenda.esta_libre(date.fromisoformat(info["fecha"]), minutos, info["dur"],
                                        self.agenda.limite(self.servicio_actual(e))):
                # Escribió una hora que no estaba en la lista, pero está libre: también sirve.
                info["horas"].append(minutos)
                opciones.append(hora_texto(minutos))
                elegido = len(info["horas"]) - 1
        if elegido is None:
            if leer_hora(texto) is not None:  # pidió una hora que no está libre
                return self.ofrecer_horarios(e, info["dur"], [self.texto("horario_no_disponible")])
            return self.no_entendido(e, lambda: self.repreguntar(e, [self.menu["opcion_invalida"]]))
        datos = e["datos"]
        if elegido == len(opciones):
            datos["Horario solicitado"] = "Otro horario u otro día (lo coordina el equipo)"
            return self.finalizar(e)
        fecha, inicio, duracion = date.fromisoformat(info["fecha"]), info["horas"][elegido], info["dur"]
        if self.agenda.ocupado(fecha, inicio, inicio + duracion):  # otro cliente lo tomó mientras tanto
            return self.ofrecer_horarios(e, duracion, [self.texto("horario_ocupado")])
        cita = self.agenda.reservar(fecha, inicio, duracion, "pendiente", clave=clave,
                                    servicio=datos.get("servicio", ""), cliente=self.nombre_actual,
                                    mascota=datos.get("Mascota") or datos.get("paciente") or "")
        dia, hora = dia_texto(fecha, con_fecha=False), hora_texto(inicio)
        datos["Horario solicitado"] = f"{dia_texto(fecha)} a las {hora}"
        datos["_reserva"] = cita["id"]
        datos["_fecha_txt"] = dia if dia in ("hoy", "mañana") else f"{fecha:%d/%m}"
        datos["_hora_txt"] = hora
        return self.finalizar(e, [self.texto("horario_apartado", dia=dia_texto(fecha), hora=hora)])

    @staticmethod
    def resumir(datos: dict, titulo: str = "Solicitud recibida por el menú") -> str:
        lineas = [f"📋 {titulo}"] + [f"{k.capitalize()}: {v}" for k, v in datos.items() if not k.startswith("_")]
        return "\n".join(lineas)


# ---------------------------------------------------------------- Gemini

class Redactor:
    def __init__(self, api_key: str, modelo: str):
        self.cliente = genai.Client(api_key=api_key)
        self.modelo = modelo

    def elegir_modelo(self) -> str:
        """Comprueba la clave y usa el modelo configurado, o el primer modelo 'flash' disponible."""
        disponibles = [
            m.name.removeprefix("models/")
            for m in self.cliente.models.list()
            if "generateContent" in (m.supported_actions or [])
        ]
        if self.modelo not in disponibles:
            flash = [m for m in disponibles if "flash" in m and "lite" not in m and "preview" not in m]
            if flash:
                self.modelo = flash[0]
        return self.modelo

    def redactar(self, historial: list[tuple[str, str]], notas: str, referencia: str = "") -> str:
        contenidos = []
        for rol, texto in historial:
            if rol == "sistema":
                texto = f"[Información interna para el personal, no es del cliente: {texto}]"
            contenidos.append(types.Content(role="model" if rol == "negocio" else "user", parts=[types.Part(text=texto)]))
        if notas:
            contenidos.append(types.Content(
                role="user",
                parts=[types.Part(text=f"[Nota interna del personal, no es del cliente: {notas}]")],
            ))
        config = types.GenerateContentConfig(system_instruction=instrucciones() + momento_actual() + referencia)
        respuesta = con_reintentos(self, lambda modelo: self.cliente.models.generate_content(
            model=modelo, contents=contenidos, config=config))
        texto = (respuesta.text or "").strip()
        if not texto:
            raise RuntimeError("Gemini no devolvió ninguna respuesta. Pulsa \"Regenerar\".")
        return texto


# ---- protección contra abuso por WhatsApp
RAFAGA_MENSAJES, RAFAGA_SEGUNDOS, PAUSA_RAFAGA = 20, 60, 300  # >20 mensajes en 1 min → 5 min sin respuestas solas
AUDIO_MAX_SEGUNDOS = 600            # notas de voz de más de 10 minutos no se transcriben (se pueden escuchar)
AUDIO_MAX_BYTES = 16_000_000        # ... ni las de más de 16 MB
AUDIO_MAX_DESCARGA = 40_000_000     # más de 40 MB ni se descargan
AUDIOS_POR_HORA = 15                # notas de voz transcritas por cliente en una hora
MAX_TEXTO_CLIENTE = 6000            # caracteres que se guardan de cada mensaje

MODELOS_RESPALDO = ("gemini-3.5-flash-lite", "gemini-3.5-flash")  # si el modelo principal está saturado (503)


def con_reintentos(redactor: "Redactor", llamar):
    """Gemini a veces responde "alta demanda" (503) o límite por minuto (429): se reintenta con espera y luego con
    modelos de respaldo, en vez de fallar al primer intento."""
    respaldos = [m for m in MODELOS_RESPALDO if m != redactor.modelo]
    modelos = [redactor.modelo] * 3 + respaldos
    for intento, modelo in enumerate(modelos):
        try:
            return llamar(modelo)
        except errors.APIError as e:
            ultimo = intento == len(modelos) - 1
            if ultimo or (e.code not in (429, 500, 502, 503, 504) and not (e.code == 404 and modelo in respaldos)):
                raise
            logging.getLogger(__name__).info("Gemini no disponible (%s) con %s; reintento con %s", e.code, modelo,
                                             modelos[intento + 1])
            if intento < 3:
                time.sleep((2, 4, 6)[intento])


def entender_audio(redactor: "Redactor", audio: bytes, tipo: str, servicios: list[str]) -> dict:
    """Transcribe la nota de voz y entiende qué pide: {"texto", "tipo" (saludo/servicio/dato/otro), "servicio"}.
    Los números se escriben con cifras para que el menú los lea (opciones, cédulas)."""
    lista = "\n".join(f"- {n}" for n in servicios)
    instruccion = (
        "Eres el asistente de una clínica veterinaria. Escucha esta nota de voz de un cliente y responde SOLO un JSON "
        "con estas claves:\n"
        "\"texto\": la transcripción exacta en español, con los números en cifras (\"tres\" → 3, una cédula dictada → "
        "1023456789). Si no se entiende nada, \"\".\n"
        "\"tipo\": \"saludo\" si solo saluda; \"servicio\" si pide uno de los servicios de la lista; \"dato\" si solo "
        "dice un dato (un número, una opción, una cédula, un nombre, una fecha); \"otro\" si pide o pregunta algo que "
        "no está en la lista.\n"
        "\"servicio\": si tipo es \"servicio\", el nombre EXACTO del servicio de la lista que mejor corresponde; si no, \"\".\n\n"
        f"Servicios de la clínica:\n{lista}")

    def llamar(modelo):
        return redactor.cliente.models.generate_content(
            model=modelo, contents=[types.Part.from_bytes(data=audio, mime_type=tipo), instruccion],
            config=types.GenerateContentConfig(temperature=0, response_mime_type="application/json"))

    crudo = (con_reintentos(redactor, llamar).text or "").strip()
    try:
        datos = json.loads(crudo[crudo.find("{"):crudo.rfind("}") + 1])
    except ValueError:
        datos = {"texto": crudo, "tipo": "otro", "servicio": ""}
    texto = str(datos.get("texto") or "").strip()
    servicio = str(datos.get("servicio") or "").strip()
    return {"texto": "" if texto in ("[inaudible]", "inaudible") else texto,
            "tipo": str(datos.get("tipo") or "otro").strip().lower(),
            "servicio": servicio if servicio in servicios else ""}


def momento_actual() -> str:
    """La IA no sabe qué hora es: se le indica para que salude bien y sepa si es fin de semana."""
    ahora = datetime.now()
    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    return (f"\n\nAhora es {dias[ahora.weekday()]} {ahora:%d/%m/%Y}, {ahora:%H:%M}. Si saludas, usa exactamente "
            f"\"{saludo_del_momento()}\" (nunca otro saludo de otra hora del día).")


def explicar_error(e: Exception) -> str:
    if isinstance(e, errors.APIError):
        if e.code == 429:
            return "Se alcanzó el límite gratuito de Gemini. Espera un minuto (o hasta mañana si es el límite diario)."
        if e.code in (400, 401, 403):
            return "La clave de Gemini no es válida. Revisa GEMINI_API_KEY en el archivo .env."
        if e.code == 404:
            return f"El modelo {GEMINI_MODEL} no existe. Cambia GEMINI_MODEL en el archivo .env."
        return f"Error de Gemini ({e.code}). Inténtalo de nuevo."
    return str(e) or e.__class__.__name__


# ---------------------------------------------------------------- WhatsApp

def _tiene(m, campo: str) -> bool:
    try:
        return m.HasField(campo)
    except ValueError:  # campo que no existe en esta versión de WhatsApp
        return False


def desenvolver(m):
    """Saca el mensaje real de los envoltorios que usan algunos teléfonos (sobre todo Android): mensajes
    temporales, de "ver una vez", editados o documentos con texto."""
    for _ in range(5):
        for campo in ("ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2", "viewOnceMessageV2Extension",
                      "documentWithCaptionMessage", "editedMessage", "deviceSentMessage"):
            if _tiene(m, campo):
                interno = getattr(m, campo).message
                if interno is not None and interno.ByteSize():
                    m = interno
                    break
        else:
            return m
    return m


# Mensajes sin texto (o con un pie de foto) que el menú no puede tomar como respuesta.
SERVICIO_VOZ = "Mensaje de voz"  # burbuja negra: nota de voz que pide algo fuera del menú
MULTIMEDIA = re.compile(r"^\[El cliente envió (una imagen|un sticker|un vídeo|una nota de voz)\](.*)$", re.S)


def es_audio(msg) -> bool:
    return _tiene(desenvolver(msg.Message), "audioMessage")


def texto_del_mensaje(msg) -> str:
    m = desenvolver(msg.Message)
    if _tiene(m, "protocolMessage") and _tiene(m.protocolMessage, "editedMessage"):
        m = desenvolver(m.protocolMessage.editedMessage)  # el cliente editó su mensaje
    if m.conversation:
        return m.conversation
    if m.extendedTextMessage.text:
        return m.extendedTextMessage.text
    # Respuestas tocando un botón o una lista (algunas versiones de WhatsApp las envían así).
    for campo, atributo in (("buttonsResponseMessage", "selectedDisplayText"), ("listResponseMessage", "title"),
                            ("templateButtonReplyMessage", "selectedDisplayText")):
        if _tiene(m, campo) and getattr(getattr(m, campo), atributo, ""):
            return getattr(getattr(m, campo), atributo)
    if _tiene(m, "contactMessage"):
        return f"[El cliente envió un contacto] {m.contactMessage.displayName}"
    for tipo, nombre in (("imageMessage", "una imagen"), ("videoMessage", "un vídeo"), ("documentMessage", "un documento")):
        if _tiene(m, tipo):
            pie = getattr(m, tipo).caption
            return f"[El cliente envió {nombre}]" + (f" {pie}" if pie else "")
    if _tiene(m, "audioMessage"):
        return "[El cliente envió una nota de voz]"
    if _tiene(m, "stickerMessage"):
        return "[El cliente envió un sticker]"
    if _tiene(m, "locationMessage") or _tiene(m, "liveLocationMessage"):
        return "[El cliente envió una ubicación]"
    return ""


@dataclass
class Mensaje:
    rol: str  # "cliente", "negocio" o "sistema" (resumen interno, no se envía)
    texto: str
    hora: str
    auto: bool = False  # enviado automáticamente por el menú de bienvenida
    telefono: bool = False  # escrito por el personal desde el teléfono o WhatsApp Business, no desde el asistente
    imagen: str = ""  # ruta de la imagen enviada (p. ej. el esquema de vacunación), si el mensaje es una imagen
    audio: str = ""  # ruta de la nota de voz recibida, para escucharla


@dataclass
class Chat:
    jid: object  # JID de neonize, necesario para responder
    nombre: str
    historial: list[Mensaje] = field(default_factory=list)
    borrador: str = ""
    origen: str = ""  # tema de la respuesta guardada usada, o "" si la redactó la IA
    redactando: bool = False
    urgente: bool = False
    pendiente: bool = False  # True: espera una respuesta del personal
    fecha: str = ""  # día de la conversación; al empezar un día nuevo se cierra sola
    respondido_en: float = 0.0  # hora (time.time) de la última respuesta del personal; 0 = el cliente escribió después
    cierre_preguntado: bool = False  # ya se le preguntó si da por finalizada la conversación
    manual: bool = False  # True: el asistente no envía nada automático a este cliente, todo lo responde el personal

    @property
    def numero(self) -> str:
        return f"+{self.jid.User}" if self.jid.Server == "s.whatsapp.net" else ""

    def a_dict(self) -> dict:
        return {"user": self.jid.User, "server": self.jid.Server, "nombre": self.nombre,
                "historial": [dict(vars(m)) for m in self.historial], "borrador": self.borrador, "origen": self.origen,
                "urgente": self.urgente, "pendiente": self.pendiente, "fecha": self.fecha,
                "respondido_en": self.respondido_en, "cierre_preguntado": self.cierre_preguntado, "manual": self.manual}

    @classmethod
    def de_dict(cls, d: dict) -> "Chat":
        return cls(jid=build_jid(d["user"], d["server"]), nombre=d["nombre"],
                   historial=[Mensaje(**m) for m in d["historial"]], borrador=d["borrador"], origen=d["origen"],
                   urgente=d["urgente"], pendiente=d["pendiente"], fecha=d["fecha"],
                   respondido_en=d.get("respondido_en", 0.0), cierre_preguntado=d.get("cierre_preguntado", False),
                   manual=d.get("manual", False))


def borrar_audios_viejos(dias: int = 30):
    """Las notas de voz se guardan solo para escucharlas: a los 30 días se borran."""
    limite = time.time() - dias * 86400
    for archivo in AUDIOS.glob("*.ogg") if AUDIOS.exists() else []:
        try:
            if archivo.stat().st_mtime < limite:
                archivo.unlink()
        except OSError:
            pass


def cargar_conversaciones() -> dict[str, Chat]:
    """Chats abiertos guardados, en orden (el más reciente primero)."""
    try:
        chats = [Chat.de_dict(d) for d in json.loads(CONVERSACIONES.read_text(encoding="utf-8"))]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return {f"{c.jid.User}@{c.jid.Server}": c for c in chats}


def guardar_conversaciones(chats: list[Chat]) -> None:
    # Se escribe en un archivo aparte y luego se reemplaza: un corte a mitad de camino no daña las conversaciones.
    temporal = CONVERSACIONES.with_suffix(".tmp")
    temporal.write_text(json.dumps([c.a_dict() for c in chats], ensure_ascii=False), encoding="utf-8")
    os.replace(temporal, CONVERSACIONES)


def limpiar_sesion(forzar: bool = False):
    """Borra los restos de una vinculación cerrada (contactos, LID, claves) para que el próximo QR funcione.

    Sin `forzar` solo actúa si ya no hay dispositivo vinculado, así nunca se pierde una sesión válida.
    """
    if not SESION.exists():
        return
    try:
        with sqlite3.connect(SESION, timeout=10) as bd:
            tablas = [t for (t,) in bd.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'whatsmeow_%'")]
            if "whatsmeow_device" not in tablas:
                return
            if not forzar and bd.execute("SELECT COUNT(*) FROM whatsmeow_device").fetchone()[0]:
                return
            for tabla in tablas:
                if tabla != "whatsmeow_version":
                    bd.execute(f'DELETE FROM "{tabla}"')
        logging.getLogger(__name__).info("Sesión de WhatsApp limpiada para vincular de nuevo")
    except sqlite3.Error as e:
        logging.getLogger(__name__).warning("No se pudo limpiar la sesión: %s", e)


class Puente:
    """Conecta con WhatsApp en un hilo aparte y pasa los eventos a la interfaz mediante una cola."""

    generacion = 0  # cada conexión nueva usa un identificador distinto en neonize

    def foto_perfil(self, jid) -> bytes | None:
        """Foto de perfil (versión pequeña) del contacto, o None si no tiene o no la muestra."""
        import urllib.request

        from neonize.proto.Neonize_pb2 import GetProfilePictureParams

        info = self.cliente.get_profile_picture(jid, GetProfilePictureParams(Preview=True))
        if not info or not info.URL:
            return None
        with urllib.request.urlopen(info.URL, timeout=15) as respuesta:
            return respuesta.read()

    def __init__(self, eventos: queue.Queue):
        self.activo = True  # al detenerlo, sus eventos tardíos ya no llegan a la interfaz
        self.ids_enviados: set[str] = set()  # mensajes enviados por el asistente, para no confundirlos con los del personal
        Puente.generacion += 1
        self.cliente = NewClient(str(SESION), uuid=f"{SESION}#{Puente.generacion}")

        cola = eventos

        class _Cola:
            def put(_s, evento):
                if self.activo:
                    cola.put(evento)

        self.eventos = eventos = _Cola()

        def _qr(_c, datos: bytes):
            logging.getLogger(__name__).info("Nuevo código QR para vincular")
            eventos.put(("qr", datos.decode()))

        self.cliente.event.qr(_qr)

        @self.cliente.event(PairStatusEv)
        def _vinculado(_c, ev):
            if ev.Error:  # el teléfono escaneó el QR pero WhatsApp rechazó la vinculación
                logging.getLogger(__name__).error("Vinculación fallida: %s", ev.Error)
                eventos.put(("error_vinculacion", ev.Error))
                return
            logging.getLogger(__name__).info("Vinculado con %s", ev.ID.User)
            eventos.put(("vinculado", None))

        @self.cliente.event(ConnectedEv)
        def _conectado(_c, _ev):
            eventos.put(("conectado", None))

        @self.cliente.event(DisconnectedEv)
        def _desconectado(_c, _ev):
            eventos.put(("desconectado", None))

        @self.cliente.event(LoggedOutEv)
        def _cerrada(_c, _ev):
            eventos.put(("sesion_cerrada", False))

        @self.cliente.event(MessageEv)
        def _mensaje(_c, msg: MessageEv):
            try:
                recibir(msg)
            except Exception:  # noqa: BLE001 - un mensaje raro no debe frenar los demás
                logging.getLogger(__name__).exception("No se pudo leer un mensaje entrante")

        def recibir(msg):
            origen = msg.Info.MessageSource
            # Solo chats individuales: se ignoran grupos, estados y canales.
            if origen.IsGroup or origen.Chat.Server not in ("s.whatsapp.net", "lid"):
                return
            if origen.IsFromMe:
                self.mensaje_propio(msg)
                return
            if msg.Message.HasField("pollUpdateMessage"):  # el cliente tocó una opción de una encuesta
                nombre = msg.Info.Pushname or f"+{origen.Chat.User}"
                try:
                    voto = self.cliente.decrypt_poll_vote(msg)
                    eventos.put(("voto", (origen.Chat, nombre, list(voto.selectedOptions))))
                except Exception as e:  # noqa: BLE001 - se registra y se pide la respuesta por escrito
                    logging.getLogger(__name__).warning("No se pudo leer el voto de la encuesta: %s", e)
                    eventos.put(("voto", (origen.Chat, nombre, None)))
                return
            if es_audio(msg):  # nota de voz: la interfaz la descarga y la transcribe en segundo plano
                nombre = msg.Info.Pushname or f"+{origen.Chat.User}"
                alterno = origen.SenderAlt if origen.SenderAlt.User else None
                eventos.put(("audio", (origen.Chat, nombre, msg, alterno)))
                return
            texto = texto_del_mensaje(msg)
            if not texto:
                tipos = [d.name for d, _v in msg.Message.ListFields()]
                if not any(t in tipos for t in ("reactionMessage", "protocolMessage", "senderKeyDistributionMessage",
                                                "messageContextInfo", "pollUpdateMessage")) or len(tipos) > 1:
                    logging.getLogger(__name__).info("Mensaje sin texto de +%s (tipo: %s)", origen.Chat.User, tipos)
            if texto:
                nombre = msg.Info.Pushname or f"+{origen.Chat.User}"
                alterno = origen.SenderAlt if origen.SenderAlt.User else None  # el mismo cliente con número o LID
                eventos.put(("mensaje", (origen.Chat, nombre, texto, alterno)))

    def mensaje_propio(self, msg):
        """Mensaje escrito por el personal desde el teléfono o WhatsApp Business (no por el asistente)."""
        if msg.Info.ID in self.ids_enviados:
            return
        texto = texto_del_mensaje(msg).replace("El cliente envió", "Enviaste")
        if not texto:
            return  # reacciones, mensajes borrados, etc.
        origen = msg.Info.MessageSource
        # El mismo contacto puede aparecer con su número (s.whatsapp.net) o con su LID: se envían ambos.
        candidatos = [origen.Chat] + ([origen.RecipientAlt] if origen.RecipientAlt.User else [])
        if not any(j.Server == "lid" for j in candidatos):
            try:
                lid = self.cliente.get_lid_from_pn(origen.Chat)
                if lid.User:
                    candidatos.append(lid)
            except Exception:  # noqa: BLE001 - sin LID se usa el número
                pass
        self.eventos.put(("propio", (candidatos, texto)))

    def iniciar(self):
        def correr():
            try:
                self.cliente.connect()
            except Exception as e:  # noqa: BLE001 - se muestra al usuario
                self.eventos.put(("error_conexion", str(e)))

        threading.Thread(target=correr, daemon=True).start()

    def enviar(self, jid, texto: str):
        self.ids_enviados.add(self.cliente.send_message(jid, texto).ID)

    def escribiendo(self, jid, activo: bool = True):
        """Muestra (o quita) el aviso "escribiendo..." en el chat del cliente."""
        estado = ChatPresence.CHAT_PRESENCE_COMPOSING if activo else ChatPresence.CHAT_PRESENCE_PAUSED
        self.cliente.send_chat_presence(jid, estado, ChatPresenceMedia.CHAT_PRESENCE_MEDIA_TEXT)

    def enviar_imagen(self, jid, ruta: str, pie: str = ""):
        self.ids_enviados.add(self.cliente.send_image(jid, ruta, caption=pie or None).ID)

    def enviar_documento(self, jid, ruta: str, pie: str = ""):
        import mimetypes

        nombre = Path(ruta).name
        tipo = mimetypes.guess_type(nombre)[0] or "application/octet-stream"
        self.ids_enviados.add(self.cliente.send_document(jid, ruta, caption=pie or None, title=nombre,
                                                         filename=nombre, mimetype=tipo).ID)

    def enviar_encuesta(self, jid, encuesta: "Encuesta"):
        mensaje = self.cliente.build_poll_vote_creation(encuesta.titulo, encuesta.opciones, VoteType.SINGLE)
        self.ids_enviados.add(self.cliente.send_message(jid, mensaje).ID)

    def desvincular(self):
        self.cliente.logout()

    def detener(self):
        """Corta la conexión de este cliente para reemplazarlo por uno nuevo (o al cerrar el asistente)."""
        self.activo = False
        try:
            self.cliente.stop()
        except Exception:  # noqa: BLE001 - puede estar ya detenido
            pass


# ---------------------------------------------------------------- Interfaz

# Fondos de ventana (DWMWA_SYSTEMBACKDROP_TYPE de Windows 11). Las zonas en negro puro de la interfaz los dejan ver.
#   Translúcido: interfaz oscura y nítida con algo de transparencia; se lee bien sobre fondos claros y oscuros.
#   Acrílico: deja ver difuminado lo que hay detrás; sobre fondos blancos se aclara y pierde contraste.
#   Mica: toma los colores del fondo de pantalla, difuminados y oscurecidos.
FONDOS_VENTANA = {"Translúcido": 1, "Acrílico": 3, "Mica": 2, "Sólido": 1}


def aplicar_fondo_ventana(ventana, modo: str, transparencia: int = 0) -> None:
    """Aplica el fondo de la ventana; `transparencia` (0-40 %) solo se usa en el modo Translúcido."""
    opacidad = 1 - min(max(transparencia, 0), 40) / 100 if modo == "Translúcido" else 1.0
    ventana.attributes("-alpha", opacidad)  # el acrílico y la Mica no funcionan con la ventana semitransparente
    if pywinstyles is None:
        return
    try:
        from ctypes import c_int
        from pywinstyles.py_win_style import ChangeDWMAttrib, ExtendFrameIntoClientArea, detect
        ventana.update_idletasks()
        hwnd = detect(ventana)
        if TEMA != "oscuro" or modo == "Sólido":
            # Sin vidrio: en el modo claro Windows taparía la interfaz con el color del marco, y en "Sólido" la
            # ventana se veía grisácea cuando no era la ventana activa.
            import ctypes

            class Margenes(ctypes.Structure):
                _fields_ = [("izq", c_int), ("der", c_int), ("arr", c_int), ("aba", c_int)]

            ChangeDWMAttrib(hwnd, 20, c_int(1 if TEMA == "oscuro" else 0))
            ChangeDWMAttrib(hwnd, 38, c_int(1))
            ctypes.windll.dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(Margenes(0, 0, 0, 0)))
            return
        ChangeDWMAttrib(hwnd, 20, c_int(1))  # barra de título y fondo en modo oscuro
        ExtendFrameIntoClientArea(hwnd)
        ChangeDWMAttrib(hwnd, 38, c_int(FONDOS_VENTANA.get(modo, 1)))
    except Exception as e:  # noqa: BLE001 - es solo estética
        logging.getLogger(__name__).warning("No se pudo aplicar el fondo de ventana %s: %s", modo, e)


def animar_color(widget, opcion: str, desde: str, hasta: str, pasos: int = 7, ms: int = 18) -> None:
    """Transición suave de un color (`border_color`, `fg_color`...) de un widget de customtkinter. Una transición
    nueva sobre el mismo widget y opción reemplaza a la anterior."""
    marca = object()
    setattr(widget, f"_anim_{opcion}", marca)

    def paso(i: int):
        try:
            if getattr(widget, f"_anim_{opcion}", None) is not marca or not widget.winfo_exists():
                return
            widget.configure(**{opcion: mezclar(desde, hasta, i / pasos)})
        except Exception:  # noqa: BLE001 - el widget se destruyó a mitad de la animación
            return
        if i < pasos:
            widget.after(ms, paso, i + 1)

    paso(1)


def brillo_neon(widget, normal: str | None = None, activo: str | None = None, foco: bool = False):
    """Borde que se ilumina en cian al pasar el cursor (con `foco`, también mientras se escribe en el campo)."""
    normal, activo = normal or NEON_SUAVE, activo or ACENTO
    estado = {"color": normal, "encima": False, "foco": False}

    def ir(_e=None):
        color = activo if estado["encima"] or estado["foco"] else normal
        if color != estado["color"]:
            animar_color(widget, "border_color", estado["color"], color)
            estado["color"] = color

    def cambia(clave, valor):
        estado[clave] = valor
        ir()

    widget.bind("<Enter>", lambda _e: cambia("encima", True), add="+")
    widget.bind("<Leave>", lambda _e: cambia("encima", False), add="+")
    if foco:
        widget.bind("<FocusIn>", lambda _e: cambia("foco", True), add="+")
        widget.bind("<FocusOut>", lambda _e: cambia("foco", False), add="+")
    return widget


def fuente(tam: int = 13, peso: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family="Segoe UI", size=tam, weight=peso)


def color_avatar(nombre: str) -> str:
    return AVATARES[sum(map(ord, nombre)) % len(AVATARES)]


def iniciales(nombre: str) -> str:
    partes = [p for p in nombre.replace("+", "").split() if p]
    if not partes:
        return "?"
    return (partes[0][0] + (partes[1][0] if len(partes) > 1 else "")).upper()


_fotos_redondas: dict[tuple, ImageTk.PhotoImage] = {}


def foto_redonda(ruta, tam: int, anillo: str | None = None) -> ImageTk.PhotoImage:
    """La foto de perfil recortada en círculo (con bordes suaves y, si se pide, un aro de color)."""
    clave = (str(ruta), tam, anillo)
    if clave in _fotos_redondas:
        return _fotos_redondas[clave]
    from PIL import ImageDraw, ImageOps

    k, T = 3, tam * 3
    imagen = ImageOps.fit(Image.open(ruta).convert("RGB"), (T, T), Image.LANCZOS)
    margen = 5 * k if anillo else k
    mascara = Image.new("L", (T, T), 0)
    ImageDraw.Draw(mascara).ellipse((margen, margen, T - margen, T - margen), fill=255)
    salida = Image.new("RGBA", (T, T), (0, 0, 0, 0))
    salida.paste(imagen, (0, 0), mascara)
    if anillo:
        ImageDraw.Draw(salida).ellipse((k, k, T - k, T - k), outline=_rgb(anillo) + (255,), width=2 * k)
    foto = ImageTk.PhotoImage(salida.resize((tam, tam), Image.LANCZOS))
    if len(_fotos_redondas) > 400:
        _fotos_redondas.clear()
    _fotos_redondas[clave] = foto
    return foto


def avatar(padre, nombre: str, fondo: str, tam: int = 42, anillo: str | None = None, foto=None) -> tk.Canvas:
    """Foto de perfil del contacto si la hay; si no, un círculo de color con sus iniciales (con `anillo`, un aro
    luminoso alrededor)."""
    lienzo = tk.Canvas(padre, width=tam, height=tam, bg=fondo, highlightthickness=0, cursor="hand2")
    if foto:
        try:
            lienzo._foto = foto_redonda(foto, tam, anillo)  # la referencia evita que Tk borre la imagen
            lienzo.create_image(tam / 2, tam / 2, image=lienzo._foto)
            return lienzo
        except Exception:  # noqa: BLE001 - foto dañada: se usan las iniciales
            pass
    if anillo:
        lienzo.create_oval(1, 1, tam - 1, tam - 1, outline=anillo, width=2)
        lienzo.create_oval(5, 5, tam - 5, tam - 5, fill=color_avatar(nombre), outline="")
    else:
        lienzo.create_oval(1, 1, tam - 1, tam - 1, fill=color_avatar(nombre), outline="")
    lienzo.create_text(tam / 2, tam / 2, text=iniciales(nombre), fill="white", font=("Segoe UI", tam // 4 + 2, "bold"))
    return lienzo


class App:
    def __init__(self, raiz: ctk.CTk):
        self.raiz = raiz
        self.eventos: queue.Queue = queue.Queue()
        self.chats: dict[str, Chat] = cargar_conversaciones()
        self.orden: list[str] = list(self.chats)  # claves de los chats abiertos, el más reciente primero
        try:
            self.manuales: set[str] = set(json.loads(CONTACTOS_MANUALES.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            self.manuales = set()
        self.actual: str | None = None
        # Redibujos y guardados pendientes: se juntan para que la ventana no se trabe con muchos mensajes seguidos.
        self._guardado_pendiente = self._lista_pendiente = self._chat_pendiente = False
        self._dibujado: tuple = (None, 0, 0)  # (chat que se ve, su id, cuántos mensajes tiene dibujados)
        self._borrador_mostrado: tuple | None = None
        self._tarjetas: dict[str, dict] = {}  # tarjetas de la lista de chats, por clave
        self._tarjetas_libres: list[dict] = []  # tarjetas guardadas para reutilizar
        self._lista_vacia: ctk.CTkLabel | None = None
        self._ver_todo = 0  # id del chat en el que se pidió ver también los mensajes anteriores
        self.ventana_qr: ctk.CTkToplevel | None = None
        self.redactor = Redactor(GEMINI_API_KEY, GEMINI_MODEL)
        self.respuestas = cargar_respuestas()
        self.editor: EditorRespuestas | None = None
        self.recepcion = Recepcion(cargar_menu())
        self.recepcion.programar = raiz.after
        self.agenda = Agenda(self.recepcion.menu.get("agenda"))
        self.recepcion.agenda = self.agenda
        self.editor_menu: EditorMenu | None = None
        self.envios: queue.Queue = queue.Queue()  # mensajes automáticos del menú, se envían en orden
        self.cola_ia: queue.Queue = queue.Queue()  # borradores pendientes de redactar con Gemini
        for _ in range(2):
            threading.Thread(target=self._redactor_ia, daemon=True).start()
        self.fotos: dict[str, Path] = {}  # clave del chat -> foto de perfil guardada
        self._fotos_pedidas: set[str] = set()
        self.cola_fotos: queue.Queue = queue.Queue()
        self.conectado = False
        threading.Thread(target=self._buscador_fotos, daemon=True).start()
        self._cola_audio: dict[str, list[dict]] = {}  # mensajes que esperan a que termine una nota de voz anterior
        self._pool_audio = ThreadPoolExecutor(max_workers=3, thread_name_prefix="audio")
        self._ritmo: dict[str, list[float]] = {}  # horas de los últimos mensajes de cada chat (ráfagas)
        self._pausa_rafaga: dict[str, float] = {}  # chats sin respuesta automática hasta esa hora
        self._audios_chat: dict[str, list[float]] = {}  # notas de voz transcritas por chat en la última hora
        threading.Thread(target=borrar_audios_viejos, daemon=True).start()

        raiz.title(f"Asistente WhatsApp - {NOMBRE_NEGOCIO}")
        raiz.geometry("1320x820")
        raiz.minsize(1000, 600)
        aplicar_tema(os.environ.get("TEMA", "oscuro"))
        raiz.configure(fg_color=LATERAL)
        raiz.grid_columnconfigure(1, weight=1)
        raiz.grid_rowconfigure(0, weight=1)

        self._crear_lateral()
        self._crear_conversacion()
        # Agenda del día, como una barra debajo del chat.
        self.barra_agenda = BarraAgenda(raiz, self)
        self.barra_agenda.grid(row=1, column=1, sticky="ew", padx=(0, 12), pady=(0, 12))
        self.agenda.al_cambiar = lambda: self.raiz.after_idle(self.barra_agenda.redibujar)
        self.cambiar_fondo_ventana(self.fondo_ventana.get())
        self.notificaciones = Notificaciones(raiz)
        self.examenes_nube: dict[str, dict] = {}
        self.servidor_examenes: rx.Servidor | None = None
        self.iniciar_servidor_examenes()
        self._examenes_hoy: tuple = ()
        self.raiz.after(60_000, self.vigilar_examenes)
        self._entrada_suave()
        for clave in [c for c in self.recepcion.estado if c not in self.chats]:
            self.recepcion.cerrar(clave)
        self.revisar_conversaciones()
        self.actual = next((c for c in self.orden if self.chats[c].pendiente), self.orden[0] if self.orden else None)
        self.refrescar_lista()
        self.mostrar_chat()

        threading.Thread(target=self._comprobar_gemini, daemon=True).start()
        self.reiniciando = False
        limpiar_sesion()  # restos de una sesión cerrada mientras el asistente estaba apagado
        self.puente = Puente(self.eventos)
        self.puente.iniciar()
        threading.Thread(target=self._enviador, daemon=True).start()
        self.actualizar_info_menu()
        self.raiz.after(150, self.procesar_eventos)

    # ---- construcción de la ventana

    def alternar_ajustes(self):
        """Muestra u oculta la configuración (respuestas guardadas, menú, Gemini, versión, fondo...)."""
        self._ajustes_abiertos = not self._ajustes_abiertos
        if self._ajustes_abiertos:
            self.panel_ajustes.pack(fill="x", side="bottom", pady=(0, 8), after=self.boton_ajustes)
            self.boton_ajustes.configure(text="✕   Cerrar configuración", fg_color=SELECCION)
        else:
            self.panel_ajustes.pack_forget()
            self.boton_ajustes.configure(text="⚙   Configuración", fg_color=BOTON)

    def cambiar_tema(self):
        """Interruptor "Modo noche": encendido = oscuro, apagado = blanco. La ventana se vuelve a construir con la
        nueva paleta; las conversaciones, el WhatsApp y todo lo demás siguen igual."""
        tema = "oscuro" if self.interruptor_tema.get() else "claro"
        guardar_en_env("TEMA", tema)
        aplicar_tema(tema)
        self.raiz.after(10, self.reconstruir_interfaz)

    def reconstruir_interfaz(self):
        """Vuelve a crear los paneles de la ventana (p. ej. al cambiar de tema) conservando lo escrito."""
        borrador = self.borrador.get("1.0", "end-1c")
        notas = self.notas.get()
        estado = getattr(self, "_estado_actual", None)
        info_gemini = (self.info_gemini.cget("text"), self.info_gemini.cget("text_color"))
        info_version = (self.info_version.cget("text"), self.info_version.cget("text_color"))
        fecha_agenda = self.barra_agenda.fecha
        ajustes_abiertos = getattr(self, "_ajustes_abiertos", False)
        for hijo in self.raiz.winfo_children():
            if not isinstance(hijo, tk.Toplevel):  # burbuja, notificaciones y editores abiertos se quedan
                hijo.destroy()
        self._tarjetas = {}
        self._tarjetas_libres = []
        self._cabecera_dibujada = None
        self._dibujado = (None, 0, 0)
        self._chat_pendiente = self._lista_pendiente = False
        self.raiz.configure(fg_color=LATERAL)
        self._crear_lateral()
        self._crear_conversacion()
        self.barra_agenda = BarraAgenda(self.raiz, self)
        self.barra_agenda.grid(row=1, column=1, sticky="ew", padx=(0, 12), pady=(0, 12))
        self.barra_agenda.fecha = fecha_agenda
        self.cambiar_fondo_ventana(self.fondo_ventana.get())
        if estado:
            self.poner_estado(*estado)
        self.info_gemini.configure(text=info_gemini[0], text_color=legible(info_gemini[1]) if
                                   isinstance(info_gemini[1], str) else info_gemini[1])
        self.info_version.configure(text=info_version[0])
        if self._version_nueva:
            version, enlace = self._version_nueva
            self.info_version.configure(text_color=legible("#FEC84B"))
            self.boton_actualizar.configure(text=f"⬆   Actualizar a la versión {version}",
                                            command=lambda: self.instalar_actualizacion(version, enlace))
            self.boton_actualizar.pack(fill="x", pady=(0, 12), before=self.auto_general)
        self.actualizar_info_menu()
        self.actualizar_solicitudes()
        self.refrescar_lista()
        self.mostrar_chat()
        if borrador:
            self.raiz.after(50, lambda: (self.borrador.delete("1.0", "end"), self.borrador.insert("1.0", borrador)))
        if notas:
            self.notas.insert(0, notas)
        self.barra_agenda.redibujar()
        if ajustes_abiertos:
            self.alternar_ajustes()

    def _entrada_suave(self):
        """La ventana aparece con un fundido corto en lugar de golpe."""
        try:
            destino = float(self.raiz.attributes("-alpha"))
        except Exception:  # noqa: BLE001
            return
        pasos = 10

        def paso(i: int):
            try:
                self.raiz.attributes("-alpha", destino * i / pasos)
            except Exception:  # noqa: BLE001
                return
            if i < pasos:
                self.raiz.after(22, paso, i + 1)

        self.raiz.attributes("-alpha", 0.0)
        self.raiz.after(60, paso, 1)

    def _crear_divisor(self, lateral):
        """Borde derecho de la barra lateral: se arrastra para hacerla más ancha o más angosta."""
        divisor = tk.Frame(lateral, width=6, bg=LATERAL, cursor="sb_h_double_arrow", highlightthickness=0)
        divisor.place(relx=1.0, rely=0, relheight=1.0, anchor="ne")
        linea = tk.Frame(divisor, width=1, bg=NEON_SUAVE)
        linea.place(relx=1.0, rely=0, relheight=1.0, anchor="ne")
        escala = lateral._get_widget_scaling()

        def mover(e):
            ancho = (e.x_root - lateral.winfo_rootx()) / escala
            lateral.configure(width=int(min(max(ancho, 280), 480)))

        def soltar(_e):
            guardar_en_env("ANCHO_LATERAL", str(int(lateral.cget("width"))))

        for w in (divisor, linea):
            w.bind("<B1-Motion>", mover)
            w.bind("<ButtonRelease-1>", soltar)
            w.bind("<Enter>", lambda _e: linea.configure(bg=ACENTO))
            w.bind("<Leave>", lambda _e: linea.configure(bg=NEON_SUAVE))

    def _crear_lateral(self):
        try:
            ancho = int(os.getenv("ANCHO_LATERAL", "350"))
        except ValueError:
            ancho = 350
        lateral = ctk.CTkFrame(self.raiz, width=min(max(ancho, 280), 480), corner_radius=0, fg_color=LATERAL)
        lateral.grid(row=0, column=0, rowspan=2, sticky="nsw")
        lateral.grid_propagate(False)
        lateral.grid_rowconfigure(3, weight=1)
        lateral.grid_columnconfigure(0, weight=1)
        self._crear_divisor(lateral)

        # Marca: logo, nombre de la clínica (editable) y estado de la conexión
        marca = ctk.CTkFrame(lateral, fg_color="transparent")
        marca.grid(row=0, column=0, sticky="ew", padx=18, pady=(20, 14))
        marca.grid_columnconfigure(1, weight=1)
        self.nucleo = Nucleo(marca, 58)
        self.nucleo.grid(row=0, column=0, rowspan=2, padx=(0, 12))
        self.titulo_negocio = ctk.CTkLabel(marca, text=NOMBRE_NEGOCIO, font=fuente(16, "bold"),
                                           text_color=LATERAL_TEXTO, anchor="w")
        self.titulo_negocio.grid(row=0, column=1, sticky="ew")
        ctk.CTkButton(marca, text="✏️", width=30, height=28, corner_radius=8, font=fuente(12), fg_color="transparent",
                      hover_color=LATERAL_TARJETA, command=self.cambiar_nombre_negocio).grid(row=0, column=2, sticky="e")
        self.estado = ctk.CTkLabel(marca, text="●  Conectando con WhatsApp...", font=fuente(12), text_color=legible("#FDE68A"),
                                   anchor="w")
        self.estado.grid(row=1, column=1, columnspan=2, sticky="ew")

        self.buscar = ctk.CTkEntry(lateral, height=40, corner_radius=20, border_width=1, border_color=NEON_SUAVE,
                                   fg_color=LATERAL_TARJETA,
                                   text_color=LATERAL_TEXTO, placeholder_text="🔍  Buscar por nombre o número",
                                   placeholder_text_color=LATERAL_SUAVE, font=fuente(13))
        self.buscar.grid(row=1, column=0, sticky="ew", padx=16)
        self.buscar.bind("<KeyRelease>", lambda _e: self.refrescar_lista())
        brillo_neon(self.buscar, foco=True)

        seccion = ctk.CTkFrame(lateral, fg_color="transparent")
        seccion.grid(row=2, column=0, sticky="ew", padx=20, pady=(16, 6))
        ctk.CTkLabel(seccion, text="CONVERSACIONES", font=fuente(11, "bold"), text_color=LATERAL_SUAVE).pack(side="left")
        self.contador = ctk.CTkLabel(seccion, text="0", width=26, height=20, corner_radius=10, fg_color=SELECCION,
                                     text_color=CIAN_LUZ, font=fuente(11, "bold"))
        self.contador.pack(side="left", padx=8)

        self.lista = ctk.CTkScrollableFrame(lateral, fg_color=LATERAL, corner_radius=0, scrollbar_button_color=LATERAL_TARJETA,
                                            scrollbar_button_hover_color=LATERAL_ELEGIDO)
        self.lista.grid(row=3, column=0, sticky="nsew", padx=8)
        self.lista.grid_columnconfigure(0, weight=1)

        pie = ctk.CTkFrame(lateral, fg_color="transparent")
        pie.grid(row=4, column=0, sticky="ew", padx=16, pady=(10, 16))
        ctk.CTkFrame(pie, fg_color=LATERAL_TARJETA, height=1).pack(fill="x", pady=(0, 12))
        self.auto_general = ctk.CTkSwitch(pie, text="Respuestas automáticas", command=self.cambiar_automatico_general,
                                          font=fuente(13, "bold"), progress_color=ACENTO, text_color=LATERAL_TEXTO,
                                          fg_color=INTERRUPTOR, button_color="white", button_hover_color="#E6EEF1")
        # Botón grande y llamativo que aparece solo cuando hay una versión nueva.
        self.boton_actualizar = ctk.CTkButton(pie, text="", height=44, corner_radius=12, font=fuente(14, "bold"),
                                              fg_color="#F79009", hover_color="#DC6803", text_color="white",
                                              border_width=2, border_color="#FEC84B")
        if not hasattr(self, "_version_nueva"):
            self._version_nueva: tuple[str, str] | None = None
        self.boton_solicitudes = ctk.CTkButton(pie, text="", height=40, corner_radius=12, font=fuente(13, "bold"),
                                               fg_color="#9333EA", hover_color="#7E22CE", text_color="white",
                                               command=self.traer_solicitudes)
        if not hasattr(self, "burbuja_actual"):
            self.burbuja_actual: Burbuja | None = None  # se muestra una sola solicitud a la vez
            self.solicitudes_espera: list[dict] = []  # las demás, en orden de llegada
        self.boton_examenes = ctk.CTkButton(pie, text="🧪  Exámenes pendientes", height=40, corner_radius=12,
                                            font=fuente(13, "bold"), fg_color="#0E7490", hover_color="#155E75",
                                            text_color="white", command=self.abrir_examenes)
        self.auto_general.pack(fill="x", pady=(0, 8))
        self.mostrar_boton_examenes()
        self.interruptor_agenda = ctk.CTkSwitch(pie, text="📅 Agenda de hoy llena", command=self.cambiar_agenda_llena,
                                    font=fuente(13, "bold"), progress_color="#F79009", text_color=LATERAL_TEXTO,
                                    fg_color=INTERRUPTOR, button_color="white", button_hover_color="#E6EEF1")
        self.interruptor_agenda.pack(fill="x", pady=(0, 8))
        self.interruptor_tema = ctk.CTkSwitch(pie, text="🌙 Modo noche", command=self.cambiar_tema,
                                              font=fuente(13, "bold"), progress_color=NEON, text_color=LATERAL_TEXTO,
                                              fg_color=INTERRUPTOR, button_color="white", button_hover_color="#E6EEF1")
        self.interruptor_tema.pack(fill="x", pady=(0, 10))
        if TEMA == "oscuro":
            self.interruptor_tema.select()
        # Configuración: todo lo de abajo queda guardado tras el botón de la tuerca (más espacio y más orden).
        self.panel_ajustes = ajustes = ctk.CTkFrame(pie, fg_color="transparent")
        estilo_nav = dict(height=38, corner_radius=19, font=fuente(13), fg_color=BOTON,
                          hover_color=BOTON_HOVER, text_color=BOTON_TEXTO, anchor="w", border_width=1,
                          border_color=NEON_SUAVE)
        brillo_neon(ctk.CTkButton(ajustes, text="📝   Respuestas guardadas", command=self.abrir_editor, **estilo_nav)).pack(fill="x", pady=(0, 6))
        brillo_neon(ctk.CTkButton(ajustes, text="🤖   Menú de bienvenida", command=self.abrir_editor_menu, **estilo_nav)).pack(fill="x", pady=(0, 6))
        brillo_neon(ctk.CTkButton(ajustes, text="🩺   Conectar doctores", command=self.conectar_doctores, **estilo_nav)).pack(fill="x", pady=(0, 10))
        self.info_menu = ctk.CTkLabel(ajustes, text="", font=fuente(11), text_color=LATERAL_SUAVE, anchor="w")
        self.info_menu.pack(fill="x")
        self.info_gemini = ctk.CTkLabel(ajustes, text="Comprobando la IA...", font=fuente(11), text_color=LATERAL_SUAVE, anchor="w")
        self.info_gemini.pack(fill="x")
        cambiar = ctk.CTkLabel(ajustes, text="🔑 Cambiar clave de Gemini", font=ctk.CTkFont(family="Segoe UI", size=11, underline=True),
                               text_color=LATERAL_ACENTO, anchor="w", cursor="hand2")
        cambiar.pack(fill="x")
        cambiar.bind("<Button-1>", lambda _e: self.cambiar_clave_gemini())
        self.info_version = ctk.CTkLabel(ajustes, text=f"Versión {VERSION} · Buscar actualizaciones",
                                         font=ctk.CTkFont(family="Segoe UI", size=11, underline=True),
                                         text_color=LATERAL_SUAVE, anchor="w", cursor="hand2")
        self.info_version.pack(fill="x")
        self.info_version.bind("<Button-1>", lambda _e: self.revisar_actualizacion(avisar=True))
        if not getattr(self, "_revision_programada", False):
            self._revision_programada = True
            self.raiz.after(8000, self.revisar_actualizacion)
        fila_fondo = ctk.CTkFrame(ajustes, fg_color="transparent")
        fila_fondo.pack(fill="x", pady=(8, 0))
        ctk.CTkLabel(fila_fondo, text="Fondo", font=fuente(11), text_color=LATERAL_SUAVE).pack(side="left", padx=(0, 8))
        modo = os.environ.get("FONDO_VENTANA", "Translúcido")
        self.fondo_ventana = ctk.CTkSegmentedButton(
            fila_fondo, values=list(FONDOS_VENTANA), command=self.cambiar_fondo_ventana, height=26, font=fuente(11),
            fg_color=LATERAL_TARJETA, selected_color=RELLENO, selected_hover_color=RELLENO_HOVER,
            unselected_color=LATERAL_TARJETA, unselected_hover_color=LATERAL_ELEGIDO, text_color=LATERAL_TEXTO)
        self.fondo_ventana.pack(side="left", fill="x", expand=True)
        self.fondo_ventana.set(modo if modo in FONDOS_VENTANA else "Translúcido")
        self.fila_transparencia = ctk.CTkFrame(ajustes, fg_color="transparent")
        ctk.CTkLabel(self.fila_transparencia, text="Transparencia", font=fuente(11), text_color=LATERAL_SUAVE).pack(
            side="left", padx=(0, 8))
        self.valor_transparencia = ctk.CTkLabel(self.fila_transparencia, text="", width=34, font=fuente(11, "bold"),
                                                text_color=LATERAL_TEXTO)
        self.valor_transparencia.pack(side="right")
        self.transparencia = ctk.CTkSlider(self.fila_transparencia, from_=0, to=40, number_of_steps=40, height=16,
                                           button_color=ACENTO, button_hover_color=TEXTO, progress_color=RELLENO,
                                           fg_color=LATERAL_TARJETA, command=self.cambiar_transparencia)
        self.transparencia.pack(side="left", fill="x", expand=True)
        try:
            self.transparencia.set(int(os.environ.get("TRANSPARENCIA", "12")))
        except ValueError:
            self.transparencia.set(12)
        self.valor_transparencia.configure(text=f"{int(self.transparencia.get())} %")
        self.fila_fondo = fila_fondo
        ctk.CTkButton(ajustes, text="Desvincular WhatsApp", command=self.desvincular, height=26, font=fuente(11),
                      fg_color="transparent", hover_color="#3A2222", text_color=legible("#FDA29B"), anchor="w").pack(fill="x", pady=(6, 0))
        self.boton_ajustes = brillo_neon(ctk.CTkButton(
            pie, text="⚙   Configuración", height=38, corner_radius=19, font=fuente(13), fg_color=BOTON,
            hover_color=BOTON_HOVER, text_color=BOTON_TEXTO, anchor="w", border_width=1, border_color=NEON_SUAVE,
            command=self.alternar_ajustes))
        self.boton_ajustes.pack(fill="x", side="bottom")
        self._ajustes_abiertos = False


    def _crear_conversacion(self):
        # El chat es una tarjeta redondeada que flota sobre el fondo de vidrio de la ventana.
        zona = ctk.CTkFrame(self.raiz, fg_color=FONDO_CHAT, corner_radius=18, bg_color=LATERAL, border_width=1,
                            border_color=NEON)
        zona.grid(row=0, column=1, sticky="nsew", padx=(0, 12), pady=(12, 8))
        zona.grid_rowconfigure(2, weight=1)
        zona.grid_columnconfigure(0, weight=1)

        self.cabecera_chat = ctk.CTkFrame(zona, fg_color=PANEL, corner_radius=16, height=78, border_width=1,
                                          border_color=NEON_SUAVE)
        self.cabecera_chat.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 4))
        self.cabecera_chat.grid_propagate(False)
        self.cabecera_chat.grid_columnconfigure(1, weight=1)
        self.cabecera_chat.grid_rowconfigure(0, weight=1)

        self.burbujas = ctk.CTkScrollableFrame(zona, fg_color=FONDO_CHAT, corner_radius=0, scrollbar_button_color=NEON_SUAVE,
                                               scrollbar_button_hover_color=NEON)
        self.burbujas.grid(row=2, column=0, sticky="nsew", padx=4)
        self.burbujas.grid_columnconfigure(0, weight=1)

        # Tarjeta de la respuesta sugerida
        self.tarjeta = ctk.CTkFrame(zona, fg_color=PANEL, corner_radius=16, border_width=1, border_color=BORDE_EDITOR)
        self.tarjeta.grid(row=3, column=0, sticky="ew", padx=20, pady=(8, 18))
        self.tarjeta.grid_columnconfigure(0, weight=1)

        fila = ctk.CTkFrame(self.tarjeta, fg_color="transparent")
        fila.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 6))
        self.titulo_borrador = ctk.CTkLabel(fila, text="  ✨  Respuesta con IA  ", font=fuente(12, "bold"), text_color=ACENTO,
                                            fg_color=SELECCION, corner_radius=12, height=30)
        self.titulo_borrador.pack(side="left")
        self.btn_descartar = ctk.CTkButton(fila, text="Descartar", width=80, height=26, corner_radius=8, font=fuente(12),
                                           fg_color="transparent", hover_color=FONDO, text_color=TEXTO_SUAVE,
                                           command=self.descartar)
        self.btn_descartar.pack(side="right")
        self.aviso = ctk.CTkLabel(fila, text="", font=fuente(12), text_color=TEXTO_SUAVE)
        self.aviso.pack(side="left", padx=12)

        self.borrador = ctk.CTkTextbox(
            self.tarjeta, height=96, corner_radius=14, border_width=1, border_color=NEON_SUAVE, fg_color=FONDO,
            text_color=TEXTO, font=fuente(14), wrap="word",
        )
        self.borrador.grid(row=1, column=0, sticky="ew", padx=16, pady=4)

        controles = ctk.CTkFrame(self.tarjeta, fg_color="transparent")
        controles.grid(row=2, column=0, sticky="ew", padx=16, pady=(8, 14))
        controles.grid_columnconfigure(0, weight=1)
        self.notas = ctk.CTkEntry(
            controles, height=38, corner_radius=19, border_width=1, border_color=NEON_SUAVE, fg_color=PANEL,
            font=fuente(13), placeholder_text="✨ Indicación para la IA (opcional)",
        )
        self.notas.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.notas.bind("<Return>", lambda _e: self.regenerar())

        estilo_secundario = dict(height=38, corner_radius=19, font=fuente(13), fg_color=BOTON,
                                 hover_color=BOTON_HOVER, text_color=BOTON_TEXTO, border_width=1, border_color=NEON_SUAVE)
        self.btn_imagen = ctk.CTkButton(controles, text="📎 Imagen", width=96, command=self.enviar_imagen_manual,
                                        **estilo_secundario)
        self.btn_imagen.grid(row=0, column=1, padx=3)
        self.btn_guardadas = ctk.CTkButton(controles, text="📌 Guardadas ▾", width=124, command=self.menu_guardadas, **estilo_secundario)
        self.btn_guardadas.grid(row=0, column=2, padx=3)
        self.btn_regenerar = ctk.CTkButton(controles, text="✨ Con IA", width=92, command=self.regenerar, **estilo_secundario)
        self.btn_regenerar.grid(row=0, column=3, padx=3)
        for boton in (self.btn_imagen, self.btn_guardadas, self.btn_regenerar):
            brillo_neon(boton)
        brillo_neon(self.notas, foco=True)
        brillo_neon(self.borrador, foco=True)
        self.btn_enviar = ctk.CTkButton(
            controles, text="Enviar  ➤", width=118, height=38, corner_radius=19, font=fuente(13, "bold"),
            fg_color=RELLENO, hover_color=RELLENO_HOVER, border_width=2, border_color=NEON, command=self.enviar,
            text_color="white",
        )
        self.btn_enviar.grid(row=0, column=5, padx=(6, 0))

    # ---- eventos desde los hilos de WhatsApp y Gemini

    def procesar_eventos(self):
        """Atiende lo que llega de WhatsApp y de Gemini. Nunca se detiene: un error en un mensaje se anota en el
        registro y se sigue con los demás (antes, un solo error dejaba al asistente sin procesar nada más)."""
        vigilar_bloqueos()
        limite = time.perf_counter() + 0.05  # tandas cortas: con muchos mensajes juntos la ventana sigue respondiendo
        quedan = False
        try:
            while time.perf_counter() < limite:
                try:
                    tipo, datos = self.eventos.get_nowait()
                except queue.Empty:
                    break
                try:
                    getattr(self, f"_ev_{tipo}")(datos)
                except Exception:  # noqa: BLE001 - se registra y se sigue
                    logging.getLogger(__name__).exception("Error al procesar el evento %s", tipo)
            else:
                quedan = True
        finally:
            self.raiz.after(10 if quedan else 100, self.procesar_eventos)

    def poner_estado(self, texto: str, color: str | None = None):
        color = color or LATERAL_ACENTO
        self._estado_actual = (texto, color)
        self.estado.configure(text=f"●  {texto}", text_color=legible(color))
        if getattr(self, "nucleo", None):
            self.nucleo.estado = color

    def _ev_qr(self, datos: str):
        self.reiniciando = False
        self.poner_estado("Escanea el código QR", "#FFE08A")
        self.mostrar_qr(datos)

    def _ev_error_vinculacion(self, error: str):
        self.poner_estado("No se pudo vincular", "#FDA29B")
        self.avisar("Vincular WhatsApp", f"WhatsApp rechazó la vinculación:\n{error}\n\n"
                             "Cierre y vuelva a abrir el asistente para obtener un código QR nuevo.")

    def _ev_vinculado(self, _):
        self.cerrar_qr()
        self.poner_estado("Vinculado. Conectando...")

    def pedir_foto(self, clave: str, chat: Chat):
        """Pide (una sola vez por sesión) la foto de perfil del contacto; se descarga en segundo plano."""
        if clave in self._fotos_pedidas or chat.jid is None or not getattr(chat.jid, "User", ""):
            return
        self._fotos_pedidas.add(clave)
        ruta = FOTOS / f"{chat.jid.User}_{chat.jid.Server}.jpg"
        if ruta.exists():
            self.fotos[clave] = ruta
            if time.time() - ruta.stat().st_mtime < 3 * 86400:  # se renueva cada 3 días
                return
        self.cola_fotos.put((clave, chat.jid, ruta))

    def _buscador_fotos(self):
        """Hilo que descarga las fotos de perfil de a una, con pausas, para no saturar WhatsApp."""
        while True:
            clave, jid, ruta = self.cola_fotos.get()
            while not self.conectado:
                time.sleep(3)
            try:
                datos = self.puente.foto_perfil(jid)
                if datos:
                    FOTOS.mkdir(parents=True, exist_ok=True)
                    temporal = ruta.with_suffix(".tmp")
                    temporal.write_bytes(datos)
                    os.replace(temporal, ruta)
                    self.eventos.put(("foto", (clave, ruta)))
            except Exception as e:  # noqa: BLE001 - sin foto, oculta o sin conexión: se usan las iniciales
                logging.getLogger(__name__).debug("Sin foto de perfil para %s: %s", jid.User, e)
            time.sleep(1.2)

    def _ev_foto(self, datos):
        clave, ruta = datos
        self.fotos[clave] = ruta
        for llave in [k for k in _fotos_redondas if k[0] == str(ruta)]:
            del _fotos_redondas[llave]  # foto renovada
        self.refrescar_lista()
        if clave == self.actual and clave in self.chats:
            self._cabecera_dibujada = None
            self._dibujar_cabecera(self.chats[clave])

    def _ev_conectado(self, _):
        self.conectado = True
        self.reiniciando = False
        self.cerrar_qr()
        self.poner_estado("Conectado a WhatsApp")

    def _ev_desconectado(self, _):
        self.conectado = False
        self.poner_estado("Sin conexión. Reintentando...", "#FFE08A")

    def _ev_sesion_cerrada(self, forzar: bool):
        """WhatsApp quitó el dispositivo (desde el celular o con "Desvincular"): se prepara un QR nuevo sin reiniciar."""
        self.conectado = False
        if self.reiniciando:
            return
        self.reiniciando = True
        self.poner_estado("WhatsApp desvinculado. Preparando QR nuevo...", "#FFE08A")
        # Se espera un momento para que neonize termine de borrar la sesión antes de limpiar y reconectar.
        self.raiz.after(2000, lambda: self.reconectar_whatsapp(forzar))

    def reconectar_whatsapp(self, forzar: bool = False):
        self.puente.detener()
        limpiar_sesion(forzar)
        self.puente = Puente(self.eventos)
        self.puente.iniciar()

    def _ev_error_desvincular(self, texto: str):
        self.avisar(
            "Desvincular",
            f"WhatsApp no confirmó la desvinculación ({texto}).\n\nLa sesión se borró en este equipo. Si el "
            "dispositivo sigue apareciendo en el celular, quítelo en WhatsApp › Dispositivos vinculados.",
        )

    def _ev_error_conexion(self, texto: str):
        self.poner_estado("No se pudo conectar", "#FFB4AB")
        self.avisar("WhatsApp", f"No se pudo conectar con WhatsApp:\n{texto}")

    def _ev_gemini_ok(self, modelo: str):
        self.info_gemini.configure(text=f"●  IA lista · {modelo}")

    def _ev_gemini_error(self, texto: str):
        self.info_gemini.configure(text="IA con errores", text_color=legible("#FDA29B"))
        self.avisar("Gemini", texto + "\n\nSi la clave está mal escrita, use \"🔑 Cambiar clave de Gemini\" "
                             "(abajo a la izquierda).")

    def revisar_actualizacion(self, avisar: bool = False):
        """Pregunta en segundo plano si hay una versión nueva (al abrir y cada 15 minutos). Si la hay, aparece sola
        el botón "Actualizar" y una notificación: no hace falta tocar "Buscar actualizaciones"."""
        if not avisar:
            self.raiz.after(15 * 60 * 1000, self.revisar_actualizacion)

        def trabajo():
            try:
                self.eventos.put(("actualizacion", (buscar_actualizacion(), avisar, None)))
            except Exception as e:  # noqa: BLE001 - sin internet o sin publicaciones: no es grave
                self.eventos.put(("actualizacion", (None, avisar, str(e))))

        threading.Thread(target=trabajo, daemon=True).start()

    def _ev_actualizacion(self, datos):
        nueva, avisar, error = datos
        if nueva:
            version, enlace = nueva
            self.info_version.configure(text=f"Versión {VERSION} · hay una nueva: {version}", text_color=legible("#FEC84B"))
            self.boton_actualizar.configure(text=f"⬆   Actualizar a la versión {version}",
                                            command=lambda: self.instalar_actualizacion(version, enlace))
            if self._version_nueva is None:
                self.boton_actualizar.pack(fill="x", pady=(0, 12), before=self.auto_general)
                self._parpadear_actualizacion()
            if self._version_nueva != nueva and not avisar and getattr(self, "notificaciones", None):
                self.notificaciones.mostrar("Nueva actualización", f"Ya está disponible la versión {version}. "
                                            "Toque «Ver ahora» para instalarla.", "info",
                                            al_ver=lambda: self.instalar_actualizacion(version, enlace), segundos=20)
            self._version_nueva = nueva
            if avisar:
                self.instalar_actualizacion(version, enlace)
        elif avisar:
            if error:
                self.avisar("Actualizaciones", f"No se pudo consultar si hay versiones nuevas.\n\n"
                                    f"Revise la conexión a internet. Si el repositorio de GitHub es privado, las "
                                    f"actualizaciones se instalan con el instalador nuevo, encima del actual.\n\n({error[:120]})")
            else:
                self.avisar("Actualizaciones", f"Ya tiene la versión más reciente ({VERSION}).")

    def _parpadear_actualizacion(self, encendido: bool = True):
        """Cambia suavemente el borde del botón de actualizar para que se note."""
        self.boton_actualizar.configure(border_color="#FFFFFF" if encendido else "#FEC84B")
        self.raiz.after(900, self._parpadear_actualizacion, not encendido)

    def instalar_actualizacion(self, version: str, enlace: str):
        if not messagebox.askyesno("Actualización disponible",
                                   f"Hay una versión nueva del asistente ({version}).\n\nSe descargará e instalará; el "
                                   "asistente se cerrará un momento y se abrirá solo. Se conservan su menú, respuestas, "
                                   "clave y WhatsApp vinculado.\n\n¿Actualizar ahora?"):
            return
        self.info_version.configure(text="⬇ Descargando la actualización…")
        self.boton_actualizar.configure(text="⬇   Descargando la actualización…", state="disabled")

        def trabajo():
            import tempfile
            import urllib.request

            try:
                destino = Path(tempfile.gettempdir()) / f"Instalar_AsistenteVet_{version}.exe"
                pedido = urllib.request.Request(enlace, headers={"User-Agent": "AsistenteVet"})
                if not enlace_permitido(enlace):
                    raise RuntimeError("El enlace de la actualización no es el oficial.")
                with urllib.request.urlopen(pedido, timeout=120) as r, open(destino, "wb") as f:
                    shutil.copyfileobj(r, f)
                verificar_instalador(str(destino), enlace)
                self.eventos.put(("actualizacion_lista", (str(destino), None)))
            except Exception as e:  # noqa: BLE001 - se muestra al usuario
                self.eventos.put(("actualizacion_lista", (None, str(e))))

        threading.Thread(target=trabajo, daemon=True).start()

    def _ev_actualizacion_lista(self, datos):
        ruta, error = datos
        if error:
            self.info_version.configure(text=f"Versión {VERSION} · Buscar actualizaciones")
            self.boton_actualizar.configure(state="normal", text="⬆   Reintentar la actualización")
            self.avisar("Actualización", f"No se pudo descargar la actualización:\n{error[:200]}")
            return
        # El instalador cierra el asistente, se instala sin preguntar nada y lo vuelve a abrir.
        subprocess.Popen([ruta, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/ABRIR=1"], close_fds=True)
        self.raiz.after(500, self.raiz.destroy)

    def avisar(self, titulo: str, texto: str, nivel: str = "importante"):
        """Aviso que NO detiene el asistente (messagebox sí lo detenía: mientras estaba abierto no se procesaban
        los mensajes de los clientes): una notificación flotante; "Ver ahora" abre el texto completo."""
        self.aviso.configure(text=f"{titulo}: {texto.splitlines()[0][:90]}", text_color=legible("#F97066"))
        notificaciones = getattr(self, "notificaciones", None)
        if notificaciones is not None:
            notificaciones.mostrar(titulo, texto, nivel, al_ver=lambda: self._detalle_aviso(titulo, texto))
            return
        self._detalle_aviso(titulo, texto)

    def _detalle_aviso(self, titulo: str, texto: str):
        """Ventana con el texto completo de un aviso; si llegan varios, se juntan en la misma ventana."""
        ventana = getattr(self, "_ventana_aviso", None)
        if ventana is not None and ventana.winfo_exists():
            ventana.texto.configure(text=texto[:600])
            ventana.title(titulo)
            ventana.lift()
            return
        ventana = self._ventana_aviso = ctk.CTkToplevel(self.raiz, fg_color=PANEL)
        ventana.title(titulo)
        ventana.resizable(False, False)
        ventana.attributes("-topmost", True)
        ventana.texto = ctk.CTkLabel(ventana, text=texto[:600], font=fuente(13), text_color=TEXTO, justify="left",
                                     wraplength=420)
        ventana.texto.pack(padx=22, pady=(20, 12))
        ctk.CTkButton(ventana, text="Entendido", width=120, command=ventana.destroy).pack(pady=(0, 18))

    def cambiar_clave_gemini(self):
        clave = ctk.CTkInputDialog(title="Clave de Google Gemini",
                                   text="Pegue la nueva clave API de Gemini\n(gratis en https://aistudio.google.com/apikey)"
                                   ).get_input()
        if not clave or not clave.strip():
            return
        guardar_en_env("GEMINI_API_KEY", clave.strip())
        self.redactor = Redactor(clave.strip(), GEMINI_MODEL)
        self.info_gemini.configure(text="Comprobando la IA...", text_color=LATERAL_SUAVE)
        threading.Thread(target=self._comprobar_gemini, daemon=True).start()

    def obtener_chat(self, jid, nombre: str, alternos=(), manual: bool = False) -> tuple[str, Chat]:
        """Chat abierto de este contacto, o uno nuevo si no tiene (o si el que tenía era de otro día).

        Un mismo contacto puede llegar con su número o con su LID; `alternos` son sus otras formas.
        """
        claves = [f"{j.User}@{j.Server}" for j in (jid, *alternos) if j is not None]
        clave = next((c for c in claves if c in self.chats), claves[0])
        if clave in self.chats and self.chats[clave].fecha != datetime.now().date().isoformat():
            self.cerrar_chat(clave)
            clave = claves[0]
        if clave not in self.chats:
            self.chats[clave] = Chat(jid=jid, nombre=nombre, fecha=datetime.now().date().isoformat(),
                                     manual=manual or any(c in self.manuales for c in claves))
            self.orden.insert(0, clave)
        return clave, self.chats[clave]

    def _ev_propio(self, datos):
        """El personal escribió desde el teléfono: esa conversación pasa a manual y el asistente no responde solo."""
        candidatos, texto = datos
        jid = next((j for j in candidatos if j.Server == "lid"), candidatos[0])  # los clientes llegan con su LID
        numero = next((f"+{j.User}" for j in candidatos if j.Server == "s.whatsapp.net"), "Contacto")
        clave, chat = self.obtener_chat(jid, numero, [j for j in candidatos if j is not jid], manual=True)
        chat.manual, chat.pendiente, chat.urgente = True, False, False
        chat.borrador, chat.origen = "", ""
        self.agregar(chat, Mensaje("negocio", texto, datetime.now().strftime("%H:%M"), telefono=True))
        if self.actual is None:
            self.actual = clave
        self.refrescar_lista()
        if self.actual == clave:
            self.mostrar_chat()
        self.aviso.configure(text=f"📱 Escribiste a {chat.nombre} desde el teléfono: esa conversación queda en ✋ manual",
                             text_color=TEXTO_SUAVE)

    def _ev_mensaje(self, datos):
        cola = self._cola_audio.get(f"{datos[0].User}@{datos[0].Server}")
        if cola:  # hay una nota de voz anterior de este cliente transcribiéndose: se respeta el orden
            cola.append({"listo": True, "datos": datos})
            return
        self.procesar_mensaje(*datos)

    def en_rafaga(self, clave: str) -> bool:
        """Protección contra abuso: si un número envía demasiados mensajes seguidos (un robot, alguien molestando),
        el asistente deja de responderle solo por unos minutos (los mensajes se siguen viendo). Así no se gasta la
        clave de Gemini, no se traba el asistente y WhatsApp no bloquea el número de la clínica por enviar en exceso."""
        ahora = time.time()
        marcas = [t for t in self._ritmo.get(clave, []) if t > ahora - RAFAGA_SEGUNDOS] + [ahora]
        self._ritmo[clave] = marcas
        if len(self._ritmo) > 3000:
            self._ritmo = {k: v for k, v in self._ritmo.items() if v and v[-1] > ahora - RAFAGA_SEGUNDOS}
        if len(marcas) > RAFAGA_MENSAJES and self._pausa_rafaga.get(clave, 0) < ahora:
            self._pausa_rafaga[clave] = ahora + PAUSA_RAFAGA
            logging.getLogger(__name__).warning("Ráfaga de mensajes de %s: respuestas automáticas en pausa", clave)
        return self._pausa_rafaga.get(clave, 0) > ahora

    def permitir_audio(self, clave: str, segundos: int, tamano: int) -> bool:
        """Solo se transcriben notas de voz razonables (cada transcripción gasta la clave de Gemini)."""
        if segundos > AUDIO_MAX_SEGUNDOS or tamano > AUDIO_MAX_BYTES:
            return False
        ahora = time.time()
        recientes = [t for t in self._audios_chat.get(clave, []) if t > ahora - 3600]
        if len(recientes) >= AUDIOS_POR_HORA:
            self._audios_chat[clave] = recientes
            return False
        self._audios_chat[clave] = recientes + [ahora]
        return True

    def _ev_audio(self, datos):
        """Nota de voz: se descarga y se transcribe en segundo plano; luego entra al menú como si la hubiera escrito."""
        jid, nombre, msg, alterno = datos
        try:
            info_audio = desenvolver(msg.Message).audioMessage
            segundos, tamano = int(info_audio.seconds or 0), int(info_audio.fileLength or 0)
        except Exception:  # noqa: BLE001
            segundos, tamano = 0, 0
        transcribir = self.permitir_audio(f"{jid.User}@{jid.Server}", segundos, tamano)
        hueco = {"listo": False}
        self._cola_audio.setdefault(f"{jid.User}@{jid.Server}", []).append(hueco)

        def trabajar():
            ruta, entendido = "", {"texto": "", "tipo": "", "servicio": ""}
            try:
                m = desenvolver(msg.Message).audioMessage
                if tamano > AUDIO_MAX_DESCARGA:
                    raise ValueError(f"nota de voz demasiado grande ({tamano // 1_000_000} MB)")
                audio = self.puente.cliente.download_any(msg.Message)
                if len(audio) > AUDIO_MAX_DESCARGA:
                    raise ValueError("nota de voz demasiado grande")
                AUDIOS.mkdir(parents=True, exist_ok=True)
                destino = AUDIOS / f"{re.sub(r'[^A-Za-z0-9]', '', msg.Info.ID) or int(time.time())}.ogg"
                destino.write_bytes(audio)
                ruta = str(destino)
                if not transcribir:
                    raise ValueError(f"no se transcribe ({segundos} s; límite por hora o duración)")
                entendido = entender_audio(self.redactor, audio, (m.mimetype or "audio/ogg").split(";")[0].strip(),
                                           [s["nombre"] for s in self.recepcion.menu["servicios"]
                                            if s.get("flujo") != "humano"])  # "Otra consulta" → burbuja negra
            except Exception as e:  # noqa: BLE001 - sin transcripción el cliente igual queda atendido
                logging.getLogger(__name__).warning("No se pudo transcribir una nota de voz: %s", e)
            self.eventos.put(("audio_listo", (jid, hueco, (jid, nombre, entendido["texto"], alterno, ruta, entendido))))

        self._pool_audio.submit(trabajar)

    def _ev_audio_listo(self, datos):
        jid, hueco, mensaje = datos
        k = f"{jid.User}@{jid.Server}"
        hueco["listo"], hueco["datos"] = True, mensaje
        cola = self._cola_audio.get(k, [])
        while cola and cola[0]["listo"]:
            self.procesar_mensaje(*cola.pop(0)["datos"])
        if not cola:
            self._cola_audio.pop(k, None)

    def procesar_mensaje(self, jid, nombre, texto, alterno, audio="", voz=None):
        clave, chat = self.obtener_chat(jid, nombre, [alterno])
        chat.nombre = str(nombre or "")[:80]
        texto = str(texto or "")[:MAX_TEXTO_CLIENTE]
        rafaga = self.en_rafaga(clave)
        hora = datetime.now().strftime("%H:%M")
        if voz is not None:
            vista = f"🎤 Nota de voz:\n«{texto}»" if texto else "🎤 Nota de voz (no se pudo transcribir; toque ▶ Escuchar)"
            self.agregar(chat, Mensaje("cliente", vista, hora, audio=audio))
            chat.respondido_en = 0.0
            if texto and not chat.manual and not rafaga:
                # Se entiende lo que pide: se le abre ese servicio del menú, o se avisa al personal si no está en él.
                resultado = self.recepcion.desde_voz(clave, nombre, texto, voz.get("tipo", ""), voz.get("servicio", ""))
                if resultado is not None:
                    self.aplicar_resultado(clave, chat, texto, resultado)
                    return
            texto = texto or "[El cliente envió una nota de voz]"
        else:
            self.agregar(chat, Mensaje("cliente", texto, hora))
        chat.respondido_en = 0.0
        if rafaga:  # demasiados mensajes seguidos: lo ve el personal, sin respuestas automáticas por unos minutos
            self.aplicar_resultado(clave, chat, texto, Resultado(atender=True))
            return

        automatica = self.respuesta_automatica(clave, chat, texto)
        if automatica:
            resultado = automatica
            chat.respondido_en, chat.cierre_preguntado = time.time(), False  # luego se le pregunta si finaliza
        elif chat.manual:
            resultado = Resultado(atender=True)
            if self.recepcion.paso_hoy(clave) == "cierre":  # el personal le preguntó si finaliza: su respuesta sí cuenta
                cierre = self.recepcion.procesar(clave, nombre, texto)
                if cierre.cerrar:
                    resultado = cierre
                else:  # quiere seguir: lo atiende el personal, sin volver a mostrarle el menú
                    self.recepcion.marcar_libre(clave)
        else:
            resultado = self.recepcion.procesar(clave, nombre, texto)
        self.aplicar_resultado(clave, chat, texto, resultado)

    def respuesta_automatica(self, clave: str, chat: Chat, texto: str) -> Resultado | None:
        """Respuestas guardadas marcadas como automáticas (p. ej. ubicación, precios): se envían sin aprobación."""
        if chat.manual or not self.recepcion.menu.get("activo") or re.fullmatch(r"\s*\d+\s*", texto):
            return None  # un número es una opción del menú, no una pregunta
        r = buscar_respuesta(texto, self.respuestas, solo_clara=True)
        if not r or not r.get("automatica"):
            return None
        paso = self.recepcion.paso_hoy(clave)
        if paso not in (None, "libre", "servicio", "cierre"):
            # Recogiendo datos: solo si es claramente una pregunta; se responde y se repite el dato que se pedía.
            if "?" not in texto:
                return None
            return Resultado(mensajes=[ajustar_saludo(r["respuesta"])] + self.recepcion.pregunta_actual(clave))
        if paso != "servicio":  # con la lista de servicios a la vista, aún puede elegir
            self.recepcion.marcar_libre(clave)
        return Resultado(mensajes=[ajustar_saludo(r["respuesta"])])

    def _ev_voto(self, datos):
        jid, nombre, huellas = datos
        clave, chat = self.obtener_chat(jid, nombre)
        if huellas is not None and not huellas:
            return  # el cliente quitó su voto
        if chat.manual:
            return
        opcion = self.recepcion.opcion_votada(clave, huellas or [])
        hora = datetime.now().strftime("%H:%M")
        if opcion is None:
            # No se pudo leer el voto: se le pide que escriba el número de la opción.
            e = self.recepcion.estado.get(clave, {})
            pedido = Encuesta("Disculpe, no pudimos leer su selección. Por favor responda con el número de la opción:",
                              e.get("opciones", []))
            if pedido.opciones and e.get("paso") != "libre":
                self.agregar(chat, Mensaje("cliente", "☑️ (votó en la encuesta)", hora))
                self.agregar(chat, Mensaje("negocio", pedido.como_texto(), hora, auto=True))
                self.envios.put(("texto", chat.jid, pedido.como_texto()))
                if self.actual == clave:
                    self.mostrar_chat()
            return
        chat.nombre = nombre
        self.agregar(chat, Mensaje("cliente", f"☑️ {opcion}", hora))
        chat.respondido_en = 0.0
        self.aplicar_resultado(clave, chat, opcion, self.recepcion.procesar(clave, nombre, opcion))

    def aplicar_resultado(self, clave: str, chat: Chat, texto: str, resultado: Resultado):
        hora = datetime.now().strftime("%H:%M")
        for respuesta in resultado.mensajes:
            if isinstance(respuesta, Imagen):
                self.agregar(chat, Mensaje("negocio", respuesta.pie or f"🖼️ {respuesta.archivo.stem}", hora, auto=True,
                                           imagen=str(respuesta.archivo)))
                self.envios.put(("imagen", chat.jid, respuesta))
                continue
            self.agregar(chat, Mensaje("negocio", respuesta, hora, auto=True))
            self.envios.put(("texto", chat.jid, respuesta))
        if resultado.encuesta:
            vista = "📊 " + resultado.encuesta.titulo + "\n" + "\n".join(f"○ {o}" for o in resultado.encuesta.opciones)
            self.agregar(chat, Mensaje("negocio", vista, hora, auto=True))
            self.envios.put(("encuesta", chat.jid, resultado.encuesta))
        if resultado.resumen:
            self.agregar(chat, Mensaje("sistema", resultado.resumen, hora))
        self.actualizar_info_menu()
        if resultado.cerrar:  # el cliente respondió que no necesita nada más
            self.cerrar_chat(clave)
            self.refrescar_lista()
            self.mostrar_chat()
            self.aviso.configure(text=f"✓ {chat.nombre} dio por finalizada la conversación", text_color=ACENTO)
            return
        if self.actual is None:
            self.actual = clave
        if not resultado.atender:  # el menú automático sigue atendiendo a este cliente
            self.refrescar_lista()
            if self.actual == clave:
                self.mostrar_chat()
            return
        if resultado.datos is not None and self.examen_desde_whatsapp(clave, chat, resultado.datos):
            # Exámenes, lecturas o ecografías NO particulares: van solo a la app de los doctores (sin burbuja aquí).
            self.agregar(chat, Mensaje("sistema", "🩺 Solicitud enviada a la app de los doctores (no es particular)",
                                       hora))
            self.refrescar_lista()
            if self.actual == clave:
                self.mostrar_chat()
            return

        chat.urgente = chat.urgente or resultado.urgente
        chat.pendiente = True
        self.guardar_chats()
        # Si el mensaje cierra el menú (p. ej. el nombre de la mascota), no se busca una respuesta guardada.
        guardada = None if resultado.resumen else buscar_respuesta(texto, self.respuestas)
        if guardada and not chat.redactando:
            chat.borrador, chat.origen = ajustar_saludo(guardada["respuesta"]), guardada["tema"]
        else:
            self.redactar(clave)
        self.refrescar_lista()
        if self.actual == clave:
            self.mostrar_chat()
        self.raiz.bell()
        if resultado.datos is not None:
            self.notificar_solicitud(clave, chat, resultado.datos, resultado.urgente)

    def _ev_borrador(self, datos):
        clave, texto, error = datos
        chat = self.chats.get(clave)
        if chat is None:  # la conversación se finalizó mientras se redactaba
            return
        chat.redactando = False
        chat.borrador = texto if not error else ""
        chat.origen = ""
        if error:
            self.aviso.configure(text=error, text_color=legible("#F97066"))
        self.guardar_chats()
        self.refrescar_lista()
        if self.actual == clave:
            self.mostrar_borrador()

    def _ev_enviado(self, datos):
        clave, texto, error = datos
        self.btn_enviar.configure(state="normal")
        if error:
            self.avisar("WhatsApp", f"No se pudo enviar el mensaje:\n{error}")
            return
        chat = self.chats.get(clave)
        if chat is None:
            return
        self.agregar(chat, Mensaje("negocio", texto, datetime.now().strftime("%H:%M")))
        chat.respondido_en, chat.cierre_preguntado = time.time(), False
        manual = self.pasar_a_manual(chat)
        self.marcar_atendido(clave)
        if self.actual == clave:
            self.mostrar_borrador()  # vacía el cuadro de respuesta
        self.aviso.configure(text=f"✓ Enviado a {chat.nombre}" + manual, text_color=ACENTO)

    def _ev_error_envio_auto(self, error: str):
        self.aviso.configure(text=f"Falló un mensaje automático: {error}", text_color=legible("#F97066"))

    # ---- acciones

    def agregar(self, chat: Chat, m: Mensaje):
        """Añade el mensaje a la conversación (se conserva completa hasta que se finalice)."""
        chat.historial.append(m)
        clave = f"{chat.jid.User}@{chat.jid.Server}"
        if clave in self.orden:  # la conversación con actividad sube al principio de la lista
            self.orden.remove(clave)
            self.orden.insert(0, clave)
        self.guardar_chats()

    def guardar_chats(self):
        """Guarda en disco poco después: varios cambios seguidos (p. ej. el saludo y la lista) se escriben una sola vez."""
        if not self._guardado_pendiente:
            self._guardado_pendiente = True
            self.raiz.after(1500, self.guardar_chats_ahora)

    def guardar_chats_ahora(self):
        self._guardado_pendiente = False
        try:
            guardar_conversaciones([self.chats[c] for c in self.orden])
        except OSError as e:
            self.aviso.configure(text=f"No se pudieron guardar las conversaciones: {e}", text_color=legible("#F97066"))

    def cerrar_chat(self, clave: str):
        """Cierra la conversación: sale de la lista y el próximo mensaje del cliente empieza con el saludo."""
        self.chats.pop(clave, None)
        if clave in self.orden:
            self.orden.remove(clave)
        self.recepcion.cerrar(clave)
        self.agenda.liberar_pendientes(clave)
        if self.actual == clave:
            self.actual = self.orden[0] if self.orden else None
        self.guardar_chats()

    def finalizar_conversacion(self):
        if not self.actual:
            return
        chat = self.chats[self.actual]
        despedir = messagebox.askyesnocancel(
            "Finalizar conversación",
            f"¿Finalizar la conversación con {chat.nombre}?\n\nSe quitará de la lista. Si vuelve a escribir, "
            "recibirá de nuevo el saludo y el menú de bienvenida.\n\n"
            "Sí = enviarle el mensaje de despedida y finalizar\nNo = finalizar sin enviar nada")
        if despedir is None:
            return
        if despedir:
            self.recepcion.nombre_actual = primer_nombre(chat.nombre)
            self.envios.put(("texto", chat.jid, self.recepcion.texto("despedida")))
        self.cerrar_chat(self.actual)
        self.actualizar_info_menu()
        self.refrescar_lista()
        self.mostrar_chat()
        self.aviso.configure(text=f"✓ Conversación con {chat.nombre} finalizada", text_color=ACENTO)

    def revisar_conversaciones(self):
        """Cada minuto: cierra las conversaciones de días anteriores y pregunta si finaliza a quien ya fue atendido."""
        hoy = datetime.now().date().isoformat()
        self.actualizar_info_menu()  # p. ej. "Agenda de hoy llena" se apaga al empezar otro día
        if hasattr(self, "barra_agenda"):
            self.barra_agenda.redibujar()  # las casillas que ya pasaron y la línea de la hora
        viejas = [c for c in self.orden if self.chats[c].fecha != hoy]
        for clave in viejas:
            self.cerrar_chat(clave)
        if viejas:
            self.actualizar_info_menu()
            self.refrescar_lista()
            self.mostrar_chat()
        minutos = self.recepcion.menu.get("minutos_cierre", 0)
        if self.recepcion.menu.get("activo") and minutos:
            for clave in list(self.orden):
                chat = self.chats[clave]
                if (chat.respondido_en and not chat.pendiente and not chat.cierre_preguntado and not chat.manual
                        and time.time() - chat.respondido_en >= minutos * 60):
                    self.preguntar_cierre(clave)
        self.raiz.after(60_000, self.revisar_conversaciones)

    def cambiar_nombre_negocio(self):
        """Cambia el nombre de la clínica: se usa en los mensajes, en la IA y en la firma, y se guarda en .env."""
        dialogo = ctk.CTkInputDialog(title="Nombre de la clínica",
                                     text=f"Nombre actual: {NOMBRE_NEGOCIO}\n\nEscriba el nuevo nombre de la clínica:")
        nuevo = (dialogo.get_input() or "").strip()
        if not nuevo or nuevo == NOMBRE_NEGOCIO:
            return
        self.aplicar_nombre_negocio(nuevo)

    def aplicar_nombre_negocio(self, nuevo: str):
        global NOMBRE_NEGOCIO, FIRMA
        if FIRMA and NOMBRE_NEGOCIO in FIRMA:  # "Atentamente, el equipo de <nombre>" sigue el cambio
            FIRMA = FIRMA.replace(NOMBRE_NEGOCIO, nuevo)
            guardar_en_env("FIRMA", FIRMA)
        NOMBRE_NEGOCIO = nuevo
        guardar_en_env("NOMBRE_NEGOCIO", nuevo)
        self.titulo_negocio.configure(text=nuevo)
        self.raiz.title(f"Asistente WhatsApp - {nuevo}")
        self.aviso.configure(text=f"✓ Nombre de la clínica: {nuevo}", text_color=ACENTO)

    def cambiar_modo(self):
        """Automático: el menú y las preguntas de cierre atienden al cliente. Manual: solo responde el personal."""
        if not self.actual:
            return
        chat = self.chats[self.actual]
        chat.manual = not chat.manual
        # Se recuerda para este contacto: sus próximas conversaciones empiezan en el mismo modo.
        (self.manuales.add if chat.manual else self.manuales.discard)(self.actual)
        try:
            CONTACTOS_MANUALES.write_text(json.dumps(sorted(self.manuales)), encoding="utf-8")
        except OSError:
            pass
        self.guardar_chats()
        self.refrescar_lista()
        self.mostrar_chat()
        if chat.manual:
            self.aviso.configure(text=f"✋ {chat.nombre} en manual: el asistente no le responderá solo (ni en el futuro)",
                                 text_color=TEXTO_SUAVE)
        elif not self.recepcion.menu.get("activo"):
            self.aviso.configure(text="Las respuestas automáticas están apagadas para todos (interruptor de la izquierda)",
                                 text_color=legible("#FDB022"))
        else:
            self.aviso.configure(text=f"🤖 {chat.nombre} en modo automático", text_color=ACENTO)

    def cambiar_fondo_ventana(self, modo: str):
        aplicar_fondo_ventana(self.raiz, modo, int(self.transparencia.get()))
        guardar_en_env("FONDO_VENTANA", modo)
        # El control de transparencia solo tiene sentido en el modo Translúcido.
        if modo == "Translúcido":
            self.fila_transparencia.pack(fill="x", pady=(6, 0), after=self.fila_fondo)
        else:
            self.fila_transparencia.pack_forget()

    def cambiar_transparencia(self, valor: float):
        self.valor_transparencia.configure(text=f"{int(valor)} %")
        aplicar_fondo_ventana(self.raiz, self.fondo_ventana.get(), int(valor))
        # Se guarda al soltar el control, no en cada movimiento.
        if getattr(self, "_guardar_transparencia", None):
            self.raiz.after_cancel(self._guardar_transparencia)
        self._guardar_transparencia = self.raiz.after(
            600, lambda: guardar_en_env("TRANSPARENCIA", str(int(self.transparencia.get()))))

    # ---- burbujas de aviso de solicitudes (una a la vez, en orden de llegada)

    def notificar_solicitud(self, clave: str, chat: "Chat", datos: dict, urgente: bool):
        """Cuando un cliente termina de dar sus datos, su solicitud entra a la fila. Se muestra una sola burbuja a
        la vez: la de quien pidió primero; al agendarla (o cerrarla) aparece la siguiente."""
        self.solicitudes_espera = [x for x in self.solicitudes_espera if x["clave"] != clave]
        solicitud = {"clave": clave, "nombre": chat.nombre, "datos": datos, "urgente": urgente,
                     "momento": time.time()}
        actual = self.burbuja_actual
        if actual is not None and actual.winfo_exists() and actual.clave == clave:
            actual.destroy()  # el mismo cliente volvió a pedir: se actualiza su burbuja
            self.burbuja_actual = None
            self.solicitudes_espera.insert(0, solicitud)
        elif urgente:  # una urgencia pasa delante de las citas (detrás de otras urgencias)
            posicion = sum(1 for x in self.solicitudes_espera if x["urgente"])
            self.solicitudes_espera.insert(posicion, solicitud)
        else:
            self.solicitudes_espera.append(solicitud)
        if self.burbuja_actual is None or not self.burbuja_actual.winfo_exists():
            self.siguiente_solicitud()
        else:
            self.actualizar_solicitudes()

    def siguiente_solicitud(self):
        """Muestra la burbuja de la siguiente solicitud de la fila (si la hay)."""
        self.burbuja_actual = None
        while self.solicitudes_espera:
            solicitud = self.solicitudes_espera.pop(0)
            if solicitud["clave"] in self.chats:  # si la conversación ya se finalizó, se salta
                self.burbuja_actual = Burbuja(self, solicitud, len(self.solicitudes_espera))
                self.acomodar_burbuja()
                break
        self.actualizar_solicitudes()

    def acomodar_burbuja(self):
        """Pone la burbuja en la esquina superior derecha de la pantalla, siempre visible y encima de todo.
        (Antes se usaba su ancho antes de dibujarse, que vale 1 píxel, y quedaba fuera de la pantalla.)"""
        b = self.burbuja_actual
        if b is None:
            return
        ancho, _alto = b.tam_px
        x = max(0, self.raiz.winfo_screenwidth() - ancho - 12)
        # wm_geometry directo: la posición va en píxeles reales (CustomTkinter la escalaría con el zoom).
        tk.Wm.wm_geometry(b, f"+{x}+12")
        b.deiconify()
        b.attributes("-topmost", True)
        b.lift()

    def actualizar_solicitudes(self):
        actual = self.burbuja_actual if self.burbuja_actual is not None and self.burbuja_actual.winfo_exists() else None
        n = len(self.solicitudes_espera) + (actual is not None)
        if n:
            atras = actual is not None and not actual.al_frente
            self.boton_solicitudes.configure(text=f"🔔   Solicitudes por agendar ({n})" + ("  · ver" if atras else ""))
            if not self.boton_solicitudes.winfo_ismapped():
                self.boton_solicitudes.pack(fill="x", pady=(0, 10), before=self.auto_general)
        else:
            self.boton_solicitudes.pack_forget()

    # ---------------------------------------------------------------- Exámenes (app de los doctores)
    def iniciar_servidor_examenes(self, codigo: str | None = None):
        """Comparte los exámenes en la red Wi-Fi (solo cuando ya se creó el código de conexión)."""
        codigo = rx.limpiar_codigo(codigo or os.environ.get("DOCTORES_CODIGO", ""))
        if self.servidor_examenes is not None:
            self.servidor_examenes.detener()
            self.servidor_examenes = None
        if not codigo:
            return
        servidor = rx.Servidor(codigo, EXAMENES, WEB_EXAMENES, NOMBRE_NEGOCIO,
                               al_cambiar=lambda lista: self.eventos.put(("examenes", lista)))
        try:
            servidor.iniciar()
        except OSError as e:
            logging.getLogger(__name__).warning("No se pudieron compartir los exámenes en la red: %s", e)
            return
        self.servidor_examenes = servidor
        self._examenes_vistos = None
        self._ev_examenes(servidor.lista())
        self.mostrar_boton_examenes()
        self.revisar_firewall()

    def revisar_firewall(self, avisar_ok: bool = False):
        """Comprueba (sin detener la ventana) que el firewall de Windows deje entrar a los doctores."""
        threading.Thread(target=lambda: self.eventos.put(("firewall", (estado_firewall(), avisar_ok))),
                         daemon=True).start()

    def _ev_firewall(self, datos):
        estado, avisar_ok = datos
        self.estado_firewall = estado
        ventana = getattr(self, "ventana_doctores", None)
        if ventana is not None and ventana.winfo_exists():
            ventana.pintar_firewall()
        if estado in ("bloqueado", "sin_regla"):
            self.notificaciones.mostrar(
                "Los doctores no pueden conectarse",
                "El firewall de Windows está bloqueando el asistente, por eso el PC de los doctores no lo encuentra "
                "(y pide la dirección IP). Toque «Ver ahora» para permitir la conexión; Windows pedirá permiso.",
                "urgente", al_ver=self.permitir_firewall, segundos=30)
        elif avisar_ok and estado == "ok":
            self.notificaciones.mostrar("Firewall listo", "Los doctores ya pueden conectarse a este PC. En su "
                                        "app, escriban el código otra vez.", "info")

    def permitir_firewall(self):
        if not permitir_en_firewall():
            self.avisar("Firewall", "No se pudo abrir el permiso de Windows. Intente de nuevo.")
            return
        self.raiz.after(8000, lambda: self.revisar_firewall(avisar_ok=True))

    def examen_desde_whatsapp(self, clave: str, chat: "Chat", datos: dict) -> bool:
        """Exámenes de laboratorio, lecturas de resultados o informes de ecografía que NO son particulares: le llegan
        a la app de los doctores. Devuelve True si se envió (entonces no se muestra la burbuja en este PC)."""
        servicio = normalizar(datos.get("servicio", ""))
        lectura = bool(re.search(r"lectura|resultado", servicio))
        if not (lectura or re.search(r"laboratorio|examen|ecograf", servicio)):
            return False
        particular = normalizar(str(datos.get("Particular", "")))
        # Si el menú no preguntó (p. ej. lo desactivaron en el editor), las lecturas siguen yendo a los doctores.
        if particular.startswith("si") or (not particular and not lectura):
            return False
        log = logging.getLogger(__name__)
        if self.servidor_examenes is None and os.environ.get("DOCTORES_CODIGO"):
            self.iniciar_servidor_examenes()
        if self.servidor_examenes is None:
            log.warning("Solicitud de %s para los doctores, pero la conexión con los doctores no está activa: "
                        "se muestra aquí", datos.get("servicio"))
            return False

        def dato(*nombres):
            return next((str(v) for n in nombres for k, v in datos.items() if normalizar(k) == normalizar(n) and v), "")
        solicitud = dato("Solicitud")
        if lectura:
            examen = "Informe de ecografía" if "ecograf" in normalizar(solicitud) else rx.EXAMEN_WHATSAPP
        else:
            examen = dato("Examen solicitado", "Examen") or datos.get("servicio", "Examen de laboratorio")
            if normalizar(examen) == "otro examen":
                examen = "Examen de laboratorio"
        nota = "; ".join(x for x in (
            f"Muestra: {dato('Fecha de la muestra', 'fecha')}" if dato("Fecha de la muestra", "fecha") else "",
            f"Cédula: {dato('cédula', 'cedula')}" if dato("cédula", "cedula") else "",
            f"Tel: {chat.numero}" if chat.numero else "") if x)
        nuevo = rx.nuevo_examen(dato("Mascota", "paciente", "nombre de la mascota") or chat.nombre, examen,
                                datetime.now().date().isoformat(), "WhatsApp", dato("Propietario") or chat.nombre,
                                nota, chat=clave, origen="whatsapp")
        nuevo["recordar"] = datetime.now().date().isoformat()  # el cliente ya está esperando: se ve hoy
        self.servidor_examenes.agregar(nuevo)
        log.info("Solicitud de WhatsApp enviada a los doctores: %s (%s)", examen, datos.get("servicio"))
        return True

    def _ev_llamar(self, funcion):
        """Tarea de la interfaz pedida desde un hilo (Tk solo se puede tocar desde el hilo principal)."""
        funcion()

    def _ev_examenes(self, lista: dict):
        antes = getattr(self, "_examenes_vistos", None)
        if antes is not None:
            for k, e in lista.items():
                if e.get("estado") == "leido" and antes.get(k) not in (None, "leido"):
                    chat = e.get("chat") if e.get("chat") in self.chats else None
                    self.notificaciones.mostrar(
                        "Examen leído", f"{e.get('leido_por', '')} leyó: {e.get('paciente', '')} — {e.get('examen', '')}"
                        + (" · toque Ver ahora para responderle al cliente" if chat else ""), "info",
                        al_ver=(lambda c=chat: self.abrir(c)) if chat else self.abrir_examenes, segundos=10)
        self._examenes_vistos = {k: e.get("estado", "") for k, e in lista.items()}
        self.examenes_nube = lista
        self.pintar_boton_examenes()
        ventana = getattr(self, "ventana_examenes", None)
        if ventana is not None and ventana.winfo_exists():
            ventana.pintar()

    def mostrar_boton_examenes(self):
        """El botón "Exámenes" se ve siempre que los exámenes se compartan con los doctores (también al abrir el
        asistente: antes solo aparecía al redibujar la pantalla)."""
        boton = getattr(self, "boton_examenes", None)
        if boton is None or not boton.winfo_exists():
            return
        if getattr(self, "servidor_examenes", None) is not None:
            if not boton.winfo_manager():
                boton.pack(fill="x", pady=(0, 10), before=self.auto_general)
            self.pintar_boton_examenes()
        elif boton.winfo_manager():
            boton.pack_forget()

    def pintar_boton_examenes(self):
        boton = getattr(self, "boton_examenes", None)
        if boton is None or not boton.winfo_exists():
            return
        hoy, despues = len(rx.por_leer_hoy(self.examenes_nube)), len(rx.proximos(self.examenes_nube))
        partes = ([f"{hoy} por leer hoy"] if hoy else []) + ([f"{despues} en camino"] if despues else [])
        boton.configure(text="🧪  Exámenes" + (f" · {' · '.join(partes)}" if partes else " pendientes"),
                        fg_color="#B42318" if hoy else "#0E7490", hover_color="#912018" if hoy else "#155E75")

    def vigilar_examenes(self):
        """Cada minuto: si se cumplieron las 7 horas de una muestra sin recoger (o cambió el día), se actualizan el
        botón y la lista de exámenes."""
        try:
            if self.servidor_examenes is not None:
                hoy = tuple(k for k, _e in rx.por_leer_hoy(self.examenes_nube)) + (datetime.now().date().isoformat(),)
                if hoy != self._examenes_hoy:
                    self._examenes_hoy = hoy
                    self.pintar_boton_examenes()
                    ventana = getattr(self, "ventana_examenes", None)
                    if ventana is not None and ventana.winfo_exists():
                        ventana.pintar()
        finally:
            self.raiz.after(60_000, self.vigilar_examenes)

    def abrir_examenes(self):
        ventana = getattr(self, "ventana_examenes", None)
        if ventana is not None and ventana.winfo_exists():
            ventana.deiconify()
            ventana.lift()
            return
        if self.servidor_examenes is None:
            self.conectar_doctores()
            return
        self.ventana_examenes = DialogoExamenes(self)

    def conectar_doctores(self):
        ventana = getattr(self, "ventana_doctores", None)
        if ventana is not None and ventana.winfo_exists():
            ventana.lift()
            return
        self.ventana_doctores = DialogoDoctores(self)

    def traer_solicitudes(self):
        if self.burbuja_actual is not None and self.burbuja_actual.winfo_exists():
            self.burbuja_actual.traer_al_frente()
        else:
            self.siguiente_solicitud()
        self.actualizar_solicitudes()

    def anotar_en_agenda(self, clave: str, servicio: str, datos: dict, fecha_txt: str, hora_txt: str, nombre: str,
                         mascota: str):
        """La cita agendada desde la burbuja queda en la agenda (confirma el espacio apartado o crea uno nuevo)."""
        fecha, inicio = leer_fecha(fecha_txt), leer_hora(hora_txt)
        reserva = self.agenda.buscar(datos.get("_reserva", "")) if datos.get("_reserva") else None
        if fecha is None or inicio is None:  # p. ej. "el jueves en la tarde": no se puede ubicar en la agenda
            if reserva:
                self.agenda.confirmar(reserva["id"])
            return
        if reserva:
            self.agenda.confirmar(reserva["id"], fecha, inicio)
            return
        duracion = self.agenda.duracion(next((s for s in self.recepcion.menu["servicios"]
                                              if s["nombre"] == datos.get("servicio")), None)) or 30
        self.agenda.reservar(fecha, inicio, duracion, "confirmada", clave=clave, servicio=servicio,
                             cliente=primer_nombre(nombre), mascota=mascota)

    def confirmar_cita(self, clave: str, servicio: str, datos: dict, fecha: str, hora: str) -> bool:
        """Envía al cliente la confirmación de la cita y la deja anotada en la conversación."""
        chat = self.chats.get(clave)
        if chat is None:
            return False
        mascota = datos.get("Mascota") or datos.get("paciente") or "su mascota"
        self.recepcion.nombre_actual = primer_nombre(chat.nombre)
        # "Su cita de *Oftalmología*" se lee mejor que "Su cita de *Cita con especialista*".
        nombre_servicio = datos.get("Especialidad") or re.sub(r"(?i)^cita con ", "", servicio)
        texto = self.recepcion.texto("confirmacion_cita", servicio=nombre_servicio, mascota=mascota, fecha=fecha,
                                     hora=hora)
        ahora = datetime.now().strftime("%H:%M")
        self.agregar(chat, Mensaje("negocio", texto, ahora))
        self.agregar(chat, Mensaje("sistema", f"📅 Cita agendada: {servicio} · {fecha} a las {hora}", ahora))
        self.envios.put(("texto", chat.jid, texto))
        self.anotar_en_agenda(clave, servicio, datos, fecha, hora, chat.nombre, mascota)
        chat.respondido_en, chat.cierre_preguntado = time.time(), False
        self.marcar_atendido(clave)
        self.aviso.configure(text=f"📅 Cita de {chat.nombre} agendada ({fecha}, {hora}) y confirmada por WhatsApp",
                             text_color=ACENTO)
        return True

    def enviar_resultados(self, clave: str, servicio: str, datos: dict, archivos: list[str]) -> bool:
        """Exámenes particulares: envía al cliente el archivo del examen (sin agendar cita)."""
        chat = self.chats.get(clave)
        if chat is None:
            return False
        mascota = datos.get("Mascota") or datos.get("paciente") or "su mascota"
        texto = (f"¡Hola, {primer_nombre(chat.nombre)}! 📄 Le enviamos el resultado de *{mascota}*. "
                 "Si tiene alguna pregunta, con gusto le ayudamos 🐾")
        ahora = datetime.now().strftime("%H:%M")
        self.agregar(chat, Mensaje("negocio", texto, ahora))
        self.envios.put(("texto", chat.jid, texto))
        for ruta in archivos:
            es_imagen = Path(ruta).suffix.lower() in EXT_IMAGEN
            self.agregar(chat, Mensaje("negocio", f"{'🖼️' if es_imagen else '📎'} {Path(ruta).name}", ahora,
                                       imagen=ruta if es_imagen else None))
            self.envios.put(("archivo", chat.jid, (ruta, "")))
        self.agregar(chat, Mensaje("sistema", f"📄 Resultado enviado: {servicio} · {len(archivos)} archivo"
                                              f"{'s' if len(archivos) != 1 else ''}", ahora))
        chat.respondido_en, chat.cierre_preguntado = time.time(), False
        self.marcar_atendido(clave)
        self.aviso.configure(text=f"📄 Resultado de {mascota} enviado a {chat.nombre} por WhatsApp", text_color=ACENTO)
        return True

    def cambiar_agenda_llena(self):
        """Mientras esté activo (y solo por hoy), el saludo avisa que no hay agenda y ofrece otro día."""
        self.recepcion.menu["agenda_llena"] = datetime.now().date().isoformat() if self.interruptor_agenda.get() else ""
        guardar_menu(self.recepcion.menu)
        self.actualizar_info_menu()
        if self.interruptor_agenda.get():
            self.aviso.configure(text="📅 Agenda llena: a los clientes nuevos de hoy se les avisa y se les ofrece otro "
                                 "día. Se desactiva solo mañana.", text_color=legible("#FEC84B"))

    def cambiar_automatico_general(self):
        self.recepcion.menu["activo"] = bool(self.auto_general.get())
        guardar_menu(self.recepcion.menu)
        self.actualizar_info_menu()

    def preguntar_cierre(self, clave: str | None = None):
        """Envía al cliente la pregunta de si da por finalizada la conversación."""
        clave = clave or self.actual
        if not clave:
            return
        chat = self.chats[clave]
        texto = self.recepcion.preguntar_cierre(clave, chat.nombre)
        chat.cierre_preguntado = True
        self.agregar(chat, Mensaje("negocio", texto, datetime.now().strftime("%H:%M"), auto=True))
        self.envios.put(("texto", chat.jid, texto))
        self.refrescar_lista()
        if self.actual == clave:
            self.mostrar_chat()

    def _enviador(self):
        # Cada chat tiene su propia fila y su propio hilo: los mensajes de un cliente salen en orden, pero varios
        # clientes se atienden a la vez (antes uno esperaba a que terminaran los mensajes de todos los demás).
        filas: dict[str, queue.Queue] = {}
        candado = threading.Lock()

        def trabajador(clave: str, fila: queue.Queue):
            while True:
                try:
                    envio = fila.get(timeout=60)
                except queue.Empty:
                    with candado:  # sin mensajes en un minuto: el hilo de este chat termina
                        if fila.empty():
                            filas.pop(clave, None)
                            return
                    continue
                self._enviar_uno(*envio)

        while True:
            envio = self.envios.get()
            clave = f"{envio[1].User}@{envio[1].Server}"
            with candado:
                fila = filas.get(clave)
                if fila is None:
                    fila = filas[clave] = queue.Queue()
                    threading.Thread(target=trabajador, args=(clave, fila), daemon=True).start()
                fila.put(envio)

    def _enviar_uno(self, tipo: str, jid, contenido):
        try:
            # "escribiendo..." un momento, según lo largo del mensaje, como lo haría una persona.
            largo = len(contenido) if isinstance(contenido, str) else 60
            try:
                self.puente.escribiendo(jid)
            except Exception:  # noqa: BLE001 - el aviso es opcional; si falla, se envía igual
                pass
            time.sleep(min(0.6 + largo / 250, 2.0))
            if tipo == "encuesta":
                self.puente.enviar_encuesta(jid, contenido)
            elif tipo == "imagen":
                self.puente.enviar_imagen(jid, str(contenido.archivo), contenido.pie)
            elif tipo == "archivo":  # resultados de exámenes: imagen o documento (PDF, Word…)
                ruta, pie = contenido
                if Path(ruta).suffix.lower() in EXT_IMAGEN:
                    self.puente.enviar_imagen(jid, ruta, pie)
                else:
                    self.puente.enviar_documento(jid, ruta, pie)
            else:
                self.puente.enviar(jid, contenido)
        except Exception as e:  # noqa: BLE001 - se muestra al usuario
            self.eventos.put(("error_envio_auto", str(e)))
        time.sleep(0.3)

    def actualizar_info_menu(self):
        if bool(self.auto_general.get()) != bool(self.recepcion.menu.get("activo")):
            # p. ej. si se cambió desde la ventana del menú
            self.auto_general.select() if self.recepcion.menu.get("activo") else self.auto_general.deselect()
        llena = self.recepcion.agenda_llena()
        if bool(self.interruptor_agenda.get()) != llena:  # al empezar un nuevo día se apaga solo
            self.interruptor_agenda.select() if llena else self.interruptor_agenda.deselect()
        self.interruptor_agenda.configure(text="📅 Agenda de hoy LLENA" if llena else "📅 Agenda de hoy llena",
                              text_color=legible("#FEC84B") if llena else LATERAL_TEXTO)
        if self.recepcion.menu.get("activo"):
            n = self.recepcion.en_menu_hoy()
            self.info_menu.configure(text=f"●  Menú activo · {n} cliente(s) en el menú ahora", text_color=LATERAL_ACENTO)
        else:
            self.info_menu.configure(text="●  Menú de bienvenida desactivado", text_color=LATERAL_SUAVE)

    def abrir_editor_menu(self):
        if self.editor_menu is not None and self.editor_menu.winfo_exists():
            self.editor_menu.focus()
            return
        self.editor_menu = EditorMenu(self.raiz, self.recepcion.menu, self.al_guardar_menu)

    def al_guardar_menu(self, menu: dict):
        self.recepcion.menu = menu
        guardar_menu(menu)
        self.actualizar_info_menu()

    def _comprobar_gemini(self):
        try:
            self.eventos.put(("gemini_ok", self.redactor.elegir_modelo()))
        except Exception as e:  # noqa: BLE001 - se muestra al usuario
            self.eventos.put(("gemini_error", explicar_error(e)))

    def redactar(self, clave: str, notas: str = ""):
        chat = self.chats[clave]
        chat.redactando = True
        historial = [(m.rol, m.texto) for m in chat.historial[-MAX_HISTORIAL:]]
        referencia = referencia_respuestas(self.respuestas)

        self.cola_ia.put((clave, historial, notas, referencia))
        if self.actual == clave:
            self.mostrar_borrador()

    def _redactor_ia(self):
        """Redacta los borradores en fila (2 a la vez). La capa gratuita de Gemini admite pocas solicitudes por
        minuto: si avisa que hay que esperar (429), se reintenta en lugar de fallar."""
        while True:
            clave, historial, notas, referencia = self.cola_ia.get()
            for intento in range(3):
                try:
                    texto = self.redactor.redactar(historial, notas, referencia)
                    self.eventos.put(("borrador", (clave, texto, None)))
                    break
                except Exception as e:  # noqa: BLE001 - se muestra al usuario
                    if intento < 2 and ("429" in str(e) or "RESOURCE_EXHAUSTED" in str(e)):
                        time.sleep(20 * (intento + 1))
                        continue
                    self.eventos.put(("borrador", (clave, "", explicar_error(e))))
                    break

    def regenerar(self):
        if self.actual:
            self.aviso.configure(text="")
            self.redactar(self.actual, self.notas.get().strip())
            self.refrescar_lista()

    def menu_guardadas(self):
        menu = tk.Menu(self.raiz, tearoff=0, font=("Segoe UI", 11))
        for r in self.respuestas:
            menu.add_command(label=r["tema"], command=lambda r=r: self.usar_guardada(r))
        if self.respuestas:
            menu.add_separator()
        menu.add_command(label="📝 Editar respuestas guardadas...", command=self.abrir_editor)
        x = self.btn_guardadas.winfo_rootx()
        y = self.btn_guardadas.winfo_rooty() - 28 * (len(self.respuestas) + 2)
        menu.tk_popup(x, y)

    def usar_guardada(self, r: dict):
        if not self.actual or self.chats[self.actual].redactando:
            return
        chat = self.chats[self.actual]
        chat.borrador, chat.origen = ajustar_saludo(r["respuesta"]), r["tema"]
        self.mostrar_borrador()

    def abrir_editor(self):
        if self.editor is not None and self.editor.winfo_exists():
            self.editor.focus()
            return
        self.editor = EditorRespuestas(self.raiz, self.respuestas, self.al_guardar_respuestas)

    def al_guardar_respuestas(self, respuestas: list[dict]):
        self.respuestas = respuestas
        guardar_respuestas(respuestas)

    def enviar(self):
        if not self.actual or self.chats[self.actual].redactando:
            return
        texto = self.borrador.get("1.0", "end").strip()
        if not texto:
            return
        if "[" in texto and "]" in texto and not messagebox.askyesno(
            "Revisar respuesta", "La respuesta tiene datos entre [corchetes] sin completar.\n¿Enviarla igualmente?"
        ):
            return
        clave, chat = self.actual, self.chats[self.actual]
        self.btn_enviar.configure(state="disabled")
        self.aviso.configure(text="Enviando...", text_color=TEXTO_SUAVE)

        def trabajo():
            try:
                self.puente.enviar(chat.jid, texto)
                self.eventos.put(("enviado", (clave, texto, None)))
            except Exception as e:  # noqa: BLE001 - se muestra al usuario
                self.eventos.put(("enviado", (clave, texto, str(e))))

        threading.Thread(target=trabajo, daemon=True).start()

    def enviar_imagen_manual(self):
        """Envía una imagen elegida por el personal (p. ej. un esquema, una receta o una foto) al chat abierto."""
        if not self.actual:
            return
        ruta = filedialog.askopenfilename(parent=self.raiz, title="Enviar imagen",
                                          initialdir=str(CARPETA / "imagenes"),
                                          filetypes=[("Imágenes", "*.jpg *.jpeg *.png *.webp"), ("Todos", "*.*")])
        if not ruta:
            return
        clave, chat = self.actual, self.chats[self.actual]
        self.aviso.configure(text="Enviando imagen...", text_color=TEXTO_SUAVE)

        def trabajo():
            try:
                self.puente.enviar_imagen(chat.jid, ruta)
                self.eventos.put(("imagen_enviada", (clave, ruta, None)))
            except Exception as e:  # noqa: BLE001 - se muestra al usuario
                self.eventos.put(("imagen_enviada", (clave, ruta, str(e))))

        threading.Thread(target=trabajo, daemon=True).start()

    def _ev_imagen_enviada(self, datos):
        clave, ruta, error = datos
        if error:
            self.avisar("WhatsApp", f"No se pudo enviar la imagen:\n{error}")
            self.aviso.configure(text="")
            return
        chat = self.chats.get(clave)
        if chat is None:
            return
        self.agregar(chat, Mensaje("negocio", f"🖼️ {Path(ruta).name}", datetime.now().strftime("%H:%M"), imagen=ruta))
        chat.respondido_en, chat.cierre_preguntado, chat.pendiente = time.time(), False, False
        manual = self.pasar_a_manual(chat)
        self.guardar_chats()
        self.refrescar_lista()
        if self.actual == clave:
            self.mostrar_chat()
        self.aviso.configure(text=f"✓ Imagen enviada a {chat.nombre}" + manual, text_color=ACENTO)

    def pasar_a_manual(self, chat: Chat) -> str:
        """Una persona del equipo ya atiende este chat: el menú y las respuestas automáticas se apagan solo aquí,
        hasta que se finalice la conversación. Los demás chats siguen en automático."""
        if chat.manual:
            return ""
        chat.manual = True
        return " · el chat pasa a ✋ manual (el asistente ya no le responde solo)"

    def descartar(self):
        if self.actual:
            self.marcar_atendido(self.actual)
            self.mostrar_borrador()
            self.aviso.configure(text="Respuesta descartada (no se envió nada)", text_color=TEXTO_SUAVE)

    def desvincular(self):
        if not messagebox.askyesno("Desvincular", "¿Desvincular este WhatsApp del asistente?\n\n"
                                   "Después aparecerá un código QR nuevo para vincular otro (o el mismo) número."):
            return
        self.poner_estado("Desvinculando...", "#FFE08A")
        puente = self.puente

        def desvincular():
            # logout() habla con los servidores de WhatsApp: se hace fuera de la interfaz para que no se congele.
            try:
                puente.desvincular()
            except Exception as e:  # noqa: BLE001 - se avisa y se borra la sesión local de todas formas
                self.eventos.put(("error_desvincular", str(e)))
            self.eventos.put(("sesion_cerrada", True))

        threading.Thread(target=desvincular, daemon=True).start()

    # ---- vista

    def marcar_atendido(self, clave: str):
        """Ya no espera respuesta, pero la conversación sigue abierta hasta que se finalice."""
        chat = self.chats[clave]
        chat.borrador, chat.origen = "", ""
        chat.urgente = chat.pendiente = False
        self.guardar_chats()
        self.refrescar_lista()
        self.mostrar_chat()

    def abrir(self, clave: str):
        self.guardar_borrador()
        self.actual = clave
        self.notas.delete(0, "end")
        self.aviso.configure(text="")
        self.refrescar_lista()
        self.mostrar_chat()

    def guardar_borrador(self):
        if self.actual and self.actual in self.chats and not self.chats[self.actual].redactando:
            self.chats[self.actual].borrador = self.borrador.get("1.0", "end").strip()

    def estado_chat(self, clave: str) -> tuple[str, str]:
        """(tipo, texto) de la etiqueta de estado de una conversación; tipo es una clave de ESTADOS."""
        chat = self.chats[clave]
        paso = self.recepcion.estado.get(clave, {}).get("paso", "libre")
        if chat.urgente:
            return "urgente", "⚠ Posible urgencia"
        if chat.redactando:
            return "redactando", "✨ Redactando…"
        if chat.pendiente:
            return "pendiente", "● Por responder"
        if chat.manual:
            return "manual", "✋ Manual"
        if paso == "cierre":
            return "cierre", "❓ ¿Finaliza?"
        if paso != "libre":
            return "menu", "🤖 En el menú"
        return "respondido", "✓ Respondido"

    @staticmethod
    def etiqueta_estado(padre, tipo: str, texto: str, oscuro: bool) -> ctk.CTkLabel:
        fondo_oscuro, texto_oscuro, fondo_claro, texto_claro = ESTADOS[tipo]
        oscuro = TEMA == "oscuro"
        return ctk.CTkLabel(padre, text=texto, height=20, corner_radius=6, font=fuente(11, "bold"),
                            fg_color=fondo_oscuro if oscuro else fondo_claro,
                            text_color=texto_oscuro if oscuro else texto_claro)

    def refrescar_lista(self):
        """Pide redibujar la lista de chats; varias peticiones seguidas se juntan en un solo dibujo."""
        if not self._lista_pendiente:
            self._lista_pendiente = True
            self.raiz.after_idle(self._dibujar_lista)

    def _dibujar_lista(self):
        self._lista_pendiente = False
        filtro = normalizar(self.buscar.get().strip())
        visibles = [c for c in self.orden if not filtro or filtro in normalizar(self.chats[c].nombre)
                    or filtro.replace("+", "") in self.chats[c].numero]
        # Con cientos de chats abiertos solo se dibujan los más recientes; los demás se encuentran con la búsqueda.
        ocultos = max(0, len(visibles) - MAX_TARJETAS)
        visibles = visibles[:MAX_TARJETAS]
        self.contador.configure(text=str(len(self.orden)))
        if self._lista_vacia is not None:
            self._lista_vacia.destroy()
            self._lista_vacia = None
        if ocultos:
            self._lista_vacia = ctk.CTkLabel(self.lista, text=f"… y {ocultos} conversación(es) más.\nBúsquelas por nombre "
                                             "o número.", font=fuente(11), text_color=LATERAL_SUAVE, justify="center")
            self._lista_vacia.grid(row=MAX_TARJETAS, column=0, pady=12)
        # Tarjetas de chats que ya no se muestran (finalizados, filtrados o reemplazados por una conversación nueva).
        # Sus tarjetas se guardan para reutilizarlas: crear tarjetas nuevas es lo más lento de la lista.
        quedan = set(visibles)
        for clave in [c for c, t in self._tarjetas.items() if c not in quedan or t["chat"] is not self.chats.get(c)]:
            t = self._tarjetas.pop(clave)
            t["marco"].grid_remove()
            t["valores"].pop("fila", None)
            self._tarjetas_libres.append(t)
        if not visibles:
            texto = ("Sin resultados para la búsqueda." if self.orden else
                     "Sin conversaciones abiertas\n\nLos mensajes nuevos\naparecerán aquí.")
            self._lista_vacia = ctk.CTkLabel(self.lista, text=texto, font=fuente(12), text_color=LATERAL_SUAVE,
                                             justify="center")
            self._lista_vacia.grid(row=0, column=0, pady=40)
            return
        for i, clave in enumerate(visibles):
            chat = self.chats[clave]
            t = self._tarjetas.get(clave) or self._tomar_tarjeta(clave, chat)
            fondo = LATERAL_ELEGIDO if clave == self.actual else LATERAL
            ultimo = next((m for m in reversed(chat.historial) if m.rol != "sistema"), None)
            vista = ""
            if ultimo:
                vista = ("Tú: " if ultimo.rol == "negocio" else "") + ultimo.texto.replace("\n", " ")
                vista = vista[:36] + "…" if len(vista) > 36 else vista
            self.pedir_foto(clave, chat)
            foto = self.fotos.get(clave)
            nuevos = {"fila": i, "fondo": fondo, "nombre": chat.nombre, "vista": vista, "foto": str(foto) if foto else None,
                      "hora": (ultimo.hora if ultimo else "", LATERAL_ACENTO if chat.pendiente else LATERAL_SUAVE),
                      "estado": self.estado_chat(clave)}
            viejos, t["valores"] = t["valores"], nuevos
            # Solo se toca lo que cambió: reconfigurar widgets de CustomTkinter es lento.
            if viejos.get("fila") != i:
                t["marco"].grid(row=i, column=0, sticky="ew", pady=2)
            if viejos.get("nombre") != chat.nombre or viejos.get("foto") != nuevos["foto"]:
                t["nombre"].configure(text=chat.nombre[:24])
                t["foto"].destroy()
                t["foto"] = avatar(t["marco"], chat.nombre, fondo, 44, foto=foto)
                t["foto"].grid(row=0, column=0, rowspan=3, padx=(10, 12), pady=10)
                t["foto"].bind("<Button-1>", lambda _e, t=t: self.abrir(t["clave"]))
            elif viejos.get("fondo") != fondo:
                t["foto"].configure(bg=fondo)
            if viejos.get("fondo") != fondo:
                elegido = clave == self.actual
                t["marco"].configure(fg_color=fondo, border_width=1 if elegido else 0, border_color=fondo)
                if elegido:
                    animar_color(t["marco"], "border_color", fondo, ACENTO, pasos=10, ms=25)
            if viejos.get("hora") != nuevos["hora"]:
                t["hora"].configure(text=nuevos["hora"][0], text_color=nuevos["hora"][1])
            if viejos.get("vista") != vista:
                t["vista"].configure(text=vista)
            if viejos.get("estado") != nuevos["estado"]:
                tipo, texto = nuevos["estado"]
                n = 0 if TEMA == "oscuro" else 2
                t["estado"].configure(text=texto, fg_color=ESTADOS[tipo][n], text_color=ESTADOS[tipo][n + 1])
        if self.actual in self.chats:  # el estado del encabezado cambia con la lista (p. ej. "Redactando...")
            self._dibujar_cabecera(self.chats[self.actual])

    def _tomar_tarjeta(self, clave: str, chat: Chat) -> dict:
        """Reutiliza una tarjeta guardada (cambiando sus textos) o crea una si no hay."""
        if not self._tarjetas_libres:
            return self._crear_tarjeta(clave, chat)
        t = self._tarjetas_libres.pop()
        t["clave"], t["chat"] = clave, chat
        self._tarjetas[clave] = t
        return t

    def _crear_tarjeta(self, clave: str, chat: Chat) -> dict:
        """Tarjeta de un chat en la lista; se crea una vez y luego solo se actualizan sus textos."""
        marco = ctk.CTkFrame(self.lista, fg_color=LATERAL, corner_radius=12, cursor="hand2")
        marco.grid_columnconfigure(1, weight=1)
        t = {"clave": clave, "chat": chat, "marco": marco, "valores": {}}
        t["foto"] = avatar(marco, chat.nombre, LATERAL, 44)
        t["foto"].grid(row=0, column=0, rowspan=3, padx=(10, 12), pady=10)
        t["nombre"] = ctk.CTkLabel(marco, text=chat.nombre[:24], font=fuente(14, "bold"), text_color=LATERAL_TEXTO,
                                   anchor="w")
        t["nombre"].grid(row=0, column=1, sticky="ew", pady=(10, 0))
        t["hora"] = ctk.CTkLabel(marco, text="", font=fuente(11), text_color=LATERAL_SUAVE)
        t["hora"].grid(row=0, column=2, padx=(4, 12), pady=(10, 0), sticky="e")
        t["vista"] = ctk.CTkLabel(marco, text="", font=fuente(12), text_color=LATERAL_SUAVE, anchor="w")
        t["vista"].grid(row=1, column=1, columnspan=2, sticky="ew", padx=(0, 12))
        t["estado"] = self.etiqueta_estado(marco, "respondido", "", oscuro=True)
        t["estado"].grid(row=2, column=1, sticky="w", pady=(3, 10))
        t["valores"]["nombre"] = chat.nombre

        def resaltar(_e, encima=True):
            if t["clave"] != self.actual:
                color = LATERAL_TARJETA if encima else LATERAL
                marco.configure(fg_color=color)
                t["foto"].configure(bg=color)
                t["valores"]["fondo"] = color

        marco.bind("<Enter>", resaltar)
        marco.bind("<Leave>", lambda e: resaltar(e, encima=False))
        for w in (marco, *marco.winfo_children()):
            w.bind("<Button-1>", lambda _e: self.abrir(t["clave"]))
        self._tarjetas[clave] = t
        return t

    def mostrar_chat(self):
        """Pide redibujar la conversación abierta; varias peticiones seguidas se juntan en un solo dibujo."""
        if not self._chat_pendiente:
            self._chat_pendiente = True
            self.raiz.after_idle(self._dibujar_chat)

    def _dibujar_chat(self):
        self._chat_pendiente = False
        chat = self.chats.get(self.actual) if self.actual else None
        ya_dibujados = self._dibujado[2] if chat and self._dibujado[:2] == (self.actual, id(chat)) else -1
        if chat and 0 <= ya_dibujados <= len(chat.historial):
            # Mismo chat: solo se añaden los mensajes nuevos (redibujar todo con cada mensaje traba la ventana).
            self._dibujar_cabecera(chat)
            self._destello = True
            for i in range(ya_dibujados + 1, len(chat.historial) + 1):
                self.burbuja(i, chat.historial[i - 1])
            self._destello = False
            if len(chat.historial) > ya_dibujados:
                self.bajar_scroll()
            self._dibujado = (self.actual, id(chat), len(chat.historial))
            self.mostrar_borrador(forzar=False)
            return
        for hijo in self.burbujas.winfo_children():
            hijo.destroy()
        self.miniaturas: list[ctk.CTkImage] = []  # referencias para que Tk no borre las imágenes
        self._dibujado = (self.actual, id(chat), len(chat.historial)) if chat else (None, 0, 0)

        if not self.actual:
            self._dibujar_cabecera(None)
            if not self.cabecera_chat.winfo_children():
                ctk.CTkLabel(self.cabecera_chat, text="Asistente de WhatsApp", font=fuente(16, "bold"),
                             text_color=TEXTO).grid(row=0, column=0, padx=24, sticky="w")
            vacio = ctk.CTkFrame(self.burbujas, fg_color="transparent")
            vacio.grid(row=0, column=0, pady=130)
            ctk.CTkLabel(vacio, text="💬", width=76, height=76, corner_radius=38, fg_color=SELECCION,
                         font=fuente(32)).pack()
            ctk.CTkLabel(vacio, text="Todo al día", font=fuente(18, "bold"), text_color=TEXTO).pack(pady=(16, 4))
            ctk.CTkLabel(vacio, text="Cuando un cliente escriba, verás aquí la conversación\n"
                                     "y una respuesta lista para revisar y enviar.",
                         font=fuente(13), text_color=TEXTO_SUAVE, justify="center").pack()
            self.tarjeta.grid_remove()
            return

        self.tarjeta.grid()
        self._dibujar_cabecera(chat)
        cabeza = ctk.CTkFrame(self.burbujas, fg_color="transparent")
        cabeza.grid(row=0, column=0, pady=(14, 6))
        ctk.CTkLabel(cabeza, text=f"Hoy · {datetime.now():%d/%m/%Y}" if chat.fecha == datetime.now().date().isoformat()
                     else chat.fecha, font=fuente(11, "bold"), text_color=TEXTO_SUAVE, fg_color=PANEL, corner_radius=8,
                     height=24).pack()
        # Solo los últimos mensajes: dibujar una conversación muy larga de una vez traba la ventana.
        inicio = 1 if self._ver_todo == id(chat) else max(1, len(chat.historial) - MENSAJES_VISIBLES + 1)
        if inicio > 1:
            ctk.CTkButton(cabeza, text=f"⬆ Ver {inicio - 1} mensaje(s) anteriores", height=26, corner_radius=13,
                          font=fuente(11, "bold"), fg_color=SELECCION, hover_color=RELLENO_HOVER, text_color=ACENTO,
                          command=lambda: self.ver_anteriores(chat)).pack(pady=(6, 0))
        for i in range(inicio, len(chat.historial) + 1):
            self.burbuja(i, chat.historial[i - 1])
        self.bajar_scroll()
        self.mostrar_borrador()

    def ver_anteriores(self, chat: Chat):
        self._ver_todo = id(chat)
        self._dibujado = (None, 0, 0)  # obliga a dibujar la conversación completa
        self.mostrar_chat()

    def _dibujar_cabecera(self, chat: Chat | None):
        """Encabezado del chat abierto: avatar, nombre, estado, modo Automático / Manual y acciones."""
        firma = (self.actual, id(chat), chat and chat.nombre, chat and chat.manual,
                 self.estado_chat(self.actual) if chat else None)
        if firma == getattr(self, "_cabecera_dibujada", None):
            return  # no cambió nada: rehacerla con cada mensaje es lo que más tardaba
        self._cabecera_dibujada = firma
        for hijo in self.cabecera_chat.winfo_children():
            hijo.destroy()
        if chat is None:
            return
        avatar(self.cabecera_chat, chat.nombre, PANEL, 50, anillo=NEON, foto=self.fotos.get(self.actual)).grid(
            row=0, column=0, padx=(20, 12))
        datos = ctk.CTkFrame(self.cabecera_chat, fg_color="transparent")
        datos.grid(row=0, column=1, sticky="w")
        ctk.CTkLabel(datos, text=chat.nombre, font=fuente(16, "bold"), text_color=TEXTO, anchor="w").pack(anchor="w")
        linea = ctk.CTkFrame(datos, fg_color="transparent")
        linea.pack(anchor="w")
        ctk.CTkLabel(linea, text=chat.numero or "WhatsApp", font=fuente(12), text_color=TEXTO_SUAVE).pack(side="left")
        tipo, texto = self.estado_chat(self.actual)
        self.etiqueta_estado(linea, tipo, texto, oscuro=True).pack(side="left", padx=10)

        acciones = ctk.CTkFrame(self.cabecera_chat, fg_color="transparent")
        acciones.grid(row=0, column=2, padx=(8, 20))
        # Selector Automático / Manual
        for etiqueta, manual in (("🤖  Automático", False), ("⚡  Manual", True)):
            activo = chat.manual == manual
            boton = ctk.CTkButton(acciones, text=etiqueta, width=118, height=38, corner_radius=19,
                                  font=fuente(12, "bold"), fg_color=ACTIVO_FONDO if activo else BOTON,
                                  hover_color=ACTIVO_HOVER if activo else BOTON_HOVER, border_width=1,
                                  border_color=ACENTO if activo else NEON_SUAVE,
                                  text_color=ACTIVO_TEXTO if activo else TEXTO_SUAVE,
                                  command=None if activo else self.cambiar_modo)
            boton.pack(side="left", padx=(0, 8))
            if not activo:
                brillo_neon(boton)
        brillo_neon(ctk.CTkButton(acciones, text="❔  Preguntar si finaliza", command=self.preguntar_cierre, width=170,
                                  height=38, corner_radius=19, font=fuente(12), fg_color=BOTON, hover_color=BOTON_HOVER,
                                  text_color=BOTON_TEXTO, border_width=1, border_color=NEON_SUAVE)).pack(side="left", padx=(4, 8))
        brillo_neon(ctk.CTkButton(acciones, text="✔  Finalizar", command=self.finalizar_conversacion, width=118,
                                  height=38, corner_radius=19, font=fuente(12, "bold"), fg_color=FIN_FONDO,
                                  hover_color=FIN_HOVER, border_width=1, border_color=VERDE, text_color=FIN_TEXTO),
                    normal=VERDE, activo=FIN_BRILLO).pack(side="left")

    def burbuja(self, fila: int, m: Mensaje):
        if m.rol == "sistema":  # ficha interna con la solicitud recogida por el menú
            urgente = "URGENCIA" in m.texto
            ficha = ctk.CTkFrame(self.burbujas, fg_color=FICHA_URGENTE if urgente else FICHA, corner_radius=14,
                                 border_width=1, border_color=FICHA_URGENTE_BORDE if urgente else FICHA_BORDE)
            ficha.grid(row=fila, column=0, padx=60, pady=10)
            self.ficha_datos(ficha, m.texto)
            return
        del_cliente = m.rol == "cliente"
        contenedor = ctk.CTkFrame(self.burbujas, fg_color="transparent")
        contenedor.grid(row=fila, column=0, sticky="w" if del_cliente else "e", padx=22, pady=3)
        borde = BORDE_CLIENTE if del_cliente else BORDE_NEGOCIO
        globo = ctk.CTkFrame(contenedor, fg_color=BURBUJA_CLIENTE if del_cliente else BURBUJA_NEGOCIO, corner_radius=14,
                             border_width=1, border_color=borde)
        globo.pack()
        if getattr(self, "_destello", False):
            animar_color(globo, "border_color", CIAN_LUZ, borde, pasos=14, ms=45)
        if m.imagen and Path(m.imagen).exists():
            try:
                foto = Image.open(m.imagen)
                foto.thumbnail((260, 260))
                miniatura = ctk.CTkImage(light_image=foto, size=foto.size)
                self.miniaturas.append(miniatura)
                ctk.CTkLabel(globo, image=miniatura, text="").pack(padx=8, pady=(8, 0))
            except OSError:
                pass
        texto = ctk.CTkLabel(globo, text=m.texto, font=fuente(14), text_color=TEXTO, wraplength=460,
                             justify="left", anchor="w")
        texto.pack(padx=14, pady=(10, 0), anchor="w")
        pie = ctk.CTkFrame(globo, fg_color="transparent")
        pie.pack(fill="x", padx=12, pady=(0, 6))
        copiar = ctk.CTkLabel(pie, text="📋 Copiar", font=fuente(10, "bold"), text_color=ACENTO, cursor="hand2")
        copiar.pack(side="left", padx=(0, 12))
        if m.audio:
            escuchar = ctk.CTkLabel(pie, text="▶ Escuchar", font=fuente(10, "bold"), text_color=ACENTO, cursor="hand2")
            escuchar.pack(side="left", padx=(0, 12))
            escuchar.bind("<Button-1>", lambda _e, r=m.audio: self.escuchar(r))
        marca = ("" if del_cliente else "  📱 desde el teléfono ✓✓" if m.telefono
                 else "  🤖 automático ✓✓" if m.auto else "  ✓✓")
        ctk.CTkLabel(pie, text=m.hora + marca, font=fuente(10), text_color=TEXTO_SUAVE).pack(side="right")
        # Para copiar el mensaje: "📋 Copiar", doble clic o clic derecho sobre el texto.
        for w, evento in ((copiar, "<Button-1>"), (texto, "<Double-Button-1>"), (texto, "<Button-3>")):
            w.bind(evento, lambda _e, t=m.texto: self.copiar(t))

    def ficha_datos(self, ficha: ctk.CTkFrame, resumen: str):
        """Resumen de la solicitud con un botón para copiar cada dato (para crear la historia clínica sin transcribir)."""
        lineas = resumen.splitlines()
        cabecera = ctk.CTkFrame(ficha, fg_color="transparent")
        cabecera.pack(fill="x", padx=16, pady=(10, 4))
        ctk.CTkLabel(cabecera, text=lineas[0] if lineas else "", font=fuente(13, "bold"), text_color=TEXTO,
                     wraplength=330, justify="left").pack(side="left")
        ctk.CTkButton(cabecera, text="📋 Copiar todo", width=110, height=26, corner_radius=13, font=fuente(11, "bold"),
                      fg_color=RELLENO, hover_color=RELLENO_HOVER,
                      command=lambda: self.copiar("\n".join(lineas[1:]))).pack(side="right", padx=(12, 0))
        # "Campo: valor"; una línea sin ":" continúa el valor anterior (p. ej. un teléfono en otra línea).
        datos: list[list[str]] = []
        for linea in lineas[1:]:
            if ": " in linea:
                datos.append(linea.split(": ", 1))
            elif datos:
                datos[-1][1] += "\n" + linea
        for campo, valor in datos:
            fila = ctk.CTkFrame(ficha, fg_color="transparent")
            fila.pack(fill="x", padx=16, pady=1)
            ctk.CTkLabel(fila, text=f"{campo}:", font=fuente(12, "bold"), text_color=TEXTO_SUAVE, width=130,
                         anchor="nw", justify="left", wraplength=130).pack(side="left", anchor="n")
            etiqueta = ctk.CTkLabel(fila, text=valor.strip(), font=fuente(13), text_color=TEXTO, anchor="w",
                                    justify="left", wraplength=250, cursor="hand2")
            etiqueta.pack(side="left", fill="x", expand=True, anchor="n")
            ctk.CTkButton(fila, text="📋", width=30, height=24, corner_radius=12, font=fuente(12),
                          fg_color="transparent", hover_color=FICHA_HOVER, text_color=TEXTO,
                          command=lambda v=valor.strip(): self.copiar(v)).pack(side="right", anchor="n")
            etiqueta.bind("<Button-1>", lambda _e, v=valor.strip(): self.copiar(v))
        ctk.CTkFrame(ficha, fg_color="transparent", height=8).pack()

    def escuchar(self, ruta: str):
        """Abre la nota de voz con el reproductor de Windows."""
        if not Path(ruta).exists():
            self.aviso.configure(text="La nota de voz ya no está en este computador", text_color=TEXTO_SUAVE)
            return
        try:
            os.startfile(ruta)  # noqa: S606 - archivo propio descargado de WhatsApp
        except OSError as e:
            self.avisar("Nota de voz", f"No se pudo abrir la nota de voz:\n{e}")

    def copiar(self, texto: str):
        self.raiz.clipboard_clear()
        self.raiz.clipboard_append(texto)
        vista = texto.replace("\n", " ")
        self.aviso.configure(text=f"📋 Copiado: {vista[:45]}{'…' if len(vista) > 45 else ''}", text_color=ACENTO)

    def bajar_scroll(self):
        """Muestra el último mensaje. Se repite un instante después porque la zona de desplazamiento se ajusta
        cuando Tk termina de acomodar las burbujas nuevas (si no, el mensaje nuevo quedaba fuera de la vista)."""
        lienzo = getattr(self.burbujas, "_parent_canvas", None)
        if lienzo is None:
            return

        def bajar():
            lienzo.configure(scrollregion=lienzo.bbox("all"))
            lienzo.yview_moveto(1.0)

        self.raiz.after(30, bajar)
        self.raiz.after(250, bajar)

    def mostrar_borrador(self, forzar: bool = True):
        """Pone en el cuadro de respuesta el borrador del chat. Sin `forzar` no toca lo que el personal está
        escribiendo, a menos que el borrador haya cambiado (p. ej. llegó uno nuevo de la IA)."""
        if not self.actual:
            return
        chat = self.chats[self.actual]
        estado = (self.actual, chat.borrador, chat.redactando, chat.origen)
        if not forzar and estado == self._borrador_mostrado:
            return
        self._borrador_mostrado = estado
        self.borrador.configure(state="normal")
        self.borrador.delete("1.0", "end")
        self.titulo_borrador.configure(text=f"📌  Respuesta guardada: {chat.origen}" if chat.origen else "✨  Respuesta con IA")
        if chat.redactando:
            self.borrador.insert("1.0", "✨ Redactando una respuesta formal...")
            self.borrador.configure(state="disabled", text_color=TEXTO_SUAVE)
            self.btn_enviar.configure(state="disabled")
        else:
            self.borrador.insert("1.0", chat.borrador)
            self.borrador.configure(text_color=TEXTO)
            self.btn_enviar.configure(state="normal")

    def mostrar_qr(self, datos: str):
        matriz = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_L)
        matriz.add_data(datos)
        celdas = matriz.get_matrix()
        tam = 7
        if self.ventana_qr is None or not self.ventana_qr.winfo_exists():  # el personal pudo haberla cerrado
            self.ventana_qr = ctk.CTkToplevel(self.raiz, fg_color=PANEL)
            self.ventana_qr.title("Vincular WhatsApp")
            self.ventana_qr.resizable(False, False)
            self.ventana_qr.attributes("-topmost", True)
            ctk.CTkLabel(self.ventana_qr, text="Vincula tu WhatsApp", font=fuente(18, "bold"), text_color=TEXTO).pack(pady=(18, 4))
            ctk.CTkLabel(
                self.ventana_qr, font=fuente(12), text_color=TEXTO_SUAVE, justify="center",
                text="En el teléfono: WhatsApp › Ajustes › Dispositivos vinculados ›\nVincular un dispositivo, y escanea este código.",
            ).pack(padx=20)
            self.lienzo = tk.Canvas(self.ventana_qr, bg="white", highlightthickness=0)
            self.lienzo.pack(padx=24, pady=18)
        self.lienzo.config(width=len(celdas) * tam, height=len(celdas) * tam)
        self.lienzo.delete("all")
        for y, fila in enumerate(celdas):
            for x, negro in enumerate(fila):
                if negro:
                    self.lienzo.create_rectangle(x * tam, y * tam, (x + 1) * tam, (y + 1) * tam, fill="black", width=0)

    def cerrar_qr(self):
        if self.ventana_qr is not None:
            self.ventana_qr.destroy()
            self.ventana_qr = None


class EditorRespuestas(ctk.CTkToplevel):
    """Ventana para crear, cambiar y borrar las respuestas guardadas."""

    def __init__(self, padre, respuestas: list[dict], al_guardar):
        super().__init__(padre, fg_color=FONDO)
        self.respuestas = [dict(r) for r in respuestas]
        self.al_guardar = al_guardar
        self.indice: int | None = None

        self.title("Respuestas guardadas")
        self.geometry("900x640")
        self.minsize(720, 460)
        self.transient(padre)
        self.after(100, self.lift)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        izquierda = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0, width=250)
        izquierda.grid(row=0, column=0, sticky="nsw")
        izquierda.grid_propagate(False)
        izquierda.grid_rowconfigure(1, weight=1)
        izquierda.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(izquierda, text="TEMAS", font=fuente(11, "bold"), text_color=TEXTO_SUAVE, anchor="w").grid(
            row=0, column=0, sticky="ew", padx=16, pady=(16, 6))
        self.lista = ctk.CTkScrollableFrame(izquierda, fg_color=PANEL, scrollbar_button_color=BORDE)
        self.lista.grid(row=1, column=0, sticky="nsew", padx=6)
        self.lista.grid_columnconfigure(0, weight=1)
        ctk.CTkButton(izquierda, text="＋  Nueva respuesta", height=38, corner_radius=19, font=fuente(13, "bold"),
                      fg_color=RELLENO, hover_color=RELLENO_HOVER, command=self.nueva).grid(row=2, column=0, sticky="ew", padx=14, pady=14)

        derecha = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=18, border_width=1, border_color=BORDE)
        derecha.grid(row=0, column=1, sticky="nsew", padx=18, pady=18)
        derecha.grid_columnconfigure(0, weight=1)
        derecha.grid_rowconfigure(5, weight=1)

        estilo = dict(height=38, corner_radius=12, border_width=1, border_color=BORDE, fg_color=FONDO, font=fuente(13))
        ctk.CTkLabel(derecha, text="Tema", font=fuente(13, "bold"), text_color=TEXTO, anchor="w").grid(
            row=0, column=0, sticky="ew", padx=18, pady=(16, 2))
        self.tema = ctk.CTkEntry(derecha, placeholder_text="Ej.: Horario", **estilo)
        self.tema.grid(row=1, column=0, sticky="ew", padx=18)
        ctk.CTkLabel(derecha, text="Palabras clave (separadas por comas)", font=fuente(13, "bold"), text_color=TEXTO,
                     anchor="w").grid(row=2, column=0, sticky="ew", padx=18, pady=(12, 2))
        self.claves = ctk.CTkEntry(derecha, placeholder_text="Ej.: horario, a que hora, abren", **estilo)
        self.claves.grid(row=3, column=0, sticky="ew", padx=18)
        ctk.CTkLabel(derecha, text="Respuesta (\"Buenos días\" se cambia solo según la hora; puedes dejar [datos] por completar)", font=fuente(13, "bold"),
                     text_color=TEXTO, anchor="w").grid(row=4, column=0, sticky="ew", padx=18, pady=(12, 2))
        self.texto = ctk.CTkTextbox(derecha, corner_radius=14, border_width=0, fg_color=BURBUJA_NEGOCIO,
                                    text_color=TEXTO, font=fuente(14), wrap="word")
        self.texto.grid(row=5, column=0, sticky="nsew", padx=18)
        fila = ctk.CTkFrame(derecha, fg_color="transparent")
        fila.grid(row=6, column=0, sticky="ew", padx=18, pady=(10, 0))
        fila.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(fila, text="No usar si menciona:", font=fuente(12, "bold"), text_color=TEXTO).grid(
            row=0, column=0, padx=(0, 8))
        self.excluir = ctk.CTkEntry(fila, placeholder_text="Ej.: vacuna, cirugía (opcional)", **estilo)
        self.excluir.grid(row=0, column=1, sticky="ew")
        self.automatica = ctk.CTkCheckBox(
            derecha, text="Enviar automáticamente, sin esperar aprobación (si el chat está en 🤖 Automático)",
            font=fuente(12, "bold"), text_color=TEXTO, fg_color=RELLENO, hover_color=RELLENO_HOVER)
        self.automatica.grid(row=7, column=0, sticky="w", padx=18, pady=(10, 0))

        botones = ctk.CTkFrame(derecha, fg_color="transparent")
        botones.grid(row=8, column=0, sticky="ew", padx=18, pady=16)
        self.aviso = ctk.CTkLabel(botones, text="", font=fuente(12), text_color=ACENTO)
        self.aviso.pack(side="left")
        ctk.CTkButton(botones, text="Guardar", width=110, height=38, corner_radius=19, font=fuente(13, "bold"),
                      fg_color=RELLENO, hover_color=RELLENO_HOVER, command=self.guardar).pack(side="right")
        ctk.CTkButton(botones, text="Eliminar", width=100, height=38, corner_radius=19, font=fuente(13),
                      fg_color="transparent", hover_color="#3A1F1F", text_color=legible("#F97066"), border_width=1,
                      border_color="#7A2E2A", command=self.eliminar).pack(side="right", padx=8)

        self.refrescar()
        if self.respuestas:
            self.seleccionar(0)
        else:
            self.nueva()

    def refrescar(self):
        for hijo in self.lista.winfo_children():
            hijo.destroy()
        for i, r in enumerate(self.respuestas):
            elegido = i == self.indice
            ctk.CTkButton(
                self.lista, text=r["tema"], anchor="w", height=36, corner_radius=10, font=fuente(13, "bold" if elegido else "normal"),
                fg_color=SELECCION if elegido else "transparent", hover_color=SELECCION, text_color=TEXTO,
                command=lambda i=i: self.seleccionar(i),
            ).grid(row=i, column=0, sticky="ew", pady=1)

    def cargar_campos(self, r: dict):
        self.tema.delete(0, "end")
        self.claves.delete(0, "end")
        self.excluir.delete(0, "end")
        if r.get("excluir"):
            self.excluir.insert(0, ", ".join(r["excluir"]))
        self.texto.delete("1.0", "end")
        if r.get("tema"):
            self.tema.insert(0, r["tema"])
        if r.get("palabras_clave"):
            self.claves.insert(0, ", ".join(r["palabras_clave"]))
        self.texto.insert("1.0", r.get("respuesta", ""))
        self.automatica.select() if r.get("automatica") else self.automatica.deselect()

    def seleccionar(self, i: int):
        self.indice = i
        self.aviso.configure(text="")
        self.cargar_campos(self.respuestas[i])
        self.refrescar()

    def nueva(self):
        self.indice = None
        self.aviso.configure(text="Nueva respuesta: rellena los campos y pulsa Guardar", text_color=TEXTO_SUAVE)
        self.cargar_campos({})
        self.refrescar()
        self.tema.focus_set()

    def guardar(self):
        tema = self.tema.get().strip()
        respuesta = self.texto.get("1.0", "end").strip()
        claves = [c.strip() for c in self.claves.get().split(",") if c.strip()]
        if not tema or not respuesta:
            messagebox.showwarning("Faltan datos", "Escribe al menos el tema y la respuesta.", parent=self)
            return
        if not claves and not messagebox.askyesno(
            "Sin palabras clave",
            "Sin palabras clave esta respuesta no se usará automáticamente;\nsolo podrás elegirla desde el menú 📌 Guardadas.\n\n¿Guardar igualmente?",
            parent=self,
        ):
            return
        registro = {"tema": tema, "palabras_clave": claves, "respuesta": respuesta,
                    "automatica": bool(self.automatica.get()),
                    "excluir": [c.strip() for c in self.excluir.get().split(",") if c.strip()]}
        if self.indice is None:
            self.respuestas.append(registro)
            self.indice = len(self.respuestas) - 1
        else:
            self.respuestas[self.indice] = registro
        self.al_guardar([dict(r) for r in self.respuestas])
        self.refrescar()
        self.aviso.configure(text="✓ Guardado", text_color=ACENTO)

    def eliminar(self):
        if self.indice is None:
            self.nueva()
            return
        tema = self.respuestas[self.indice]["tema"]
        if not messagebox.askyesno("Eliminar", f"¿Eliminar la respuesta \"{tema}\"?", parent=self):
            return
        del self.respuestas[self.indice]
        self.al_guardar([dict(r) for r in self.respuestas])
        if self.respuestas:
            self.seleccionar(0)
        else:
            self.nueva()
        self.aviso.configure(text=f"✓ \"{tema}\" eliminada", text_color=ACENTO)


# ---------------------------------------------------------------- Burbujas de aviso

# Color de cada tipo de servicio (se puede cambiar con "color" en el servicio de menu.json).
COLORES_SERVICIO = [
    ("urgencia", "#DC2626", "🚨"),
    ("especialista", "#9333EA", "🩺"),
    ("revision", "#16A34A", "🔁"),
    ("otra consulta", "#52525B", "💬"),
    ("consulta", "#0EA5E9", "🐾"),
    ("vacuna", "#D97706", "💉"),
    ("resultado", "#0D9488", "📄"),
    ("examen", "#0D9488", "🔬"),
    ("cirug", "#EA580C", "✂️"),
    ("unas", "#DB2777", "💅"),
    ("rayos", "#4F46E5", "🩻"),
    ("certificado", "#475569", "📜"),
    ("historia", "#0891B2", "📋"),
    ("producto", "#65A30D", "🛍️"),
    ("mensaje de voz", "#C9CED6", "🎤"),
]
COLOR_OTRO = ("#667085", "💬")
CLAVES_OCULTAS = ("aviso", "⚠", "servicio")  # datos internos que no van en la burbuja


def color_servicio(servicio: str, menu: dict | None = None) -> tuple[str, str]:
    for s in (menu or {}).get("servicios", []):
        if s.get("nombre") == servicio and s.get("color"):
            return s["color"], ""
    n = normalizar(servicio)
    for clave, color, emoji in COLORES_SERVICIO:
        if clave in n:
            return color, emoji
    return COLOR_OTRO


class Burbuja(ctk.CTkToplevel):
    """Aviso flotante de una solicitud (una a la vez, en orden de llegada). Queda encima de todas las
    aplicaciones hasta que el personal la agende, la cierre o la eche para atrás."""

    ANCHO = 660
    MARGEN = 22  # espacio del resplandor alrededor del panel
    FONDO = "#111215"  # interior del panel (los controles usan el mismo color para fundirse)
    CLAVE = "#010203"  # color que Windows vuelve transparente (esquinas fuera del panel)
    CAJA, BOTON = "#1B1D21", "#17191D"  # campos de fecha/hora y botón "Agendar"
    X_TEXTO = 238

    def __init__(self, app: "App", solicitud: dict, en_espera: int):
        super().__init__(app.raiz)
        self.app, self.solicitud = app, solicitud
        self.clave, self.datos = solicitud["clave"], solicitud["datos"]
        self.servicio = "Urgencia" if solicitud["urgente"] else self.datos.get("servicio", "Solicitud")
        self.color, emoji = color_servicio(self.servicio, app.recepcion.menu)
        if self.servicio == SERVICIO_VOZ:  # nota de voz fuera del menú: panel negro con brillo plateado
            self.FONDO, self.CAJA, self.BOTON = "#000000", "#141414", "#1C1C1C"
        self.claro = mezclar(self.color, "#FFFFFF", 0.45)
        self.al_frente, self.movida = True, False
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(fg_color=self.CLAVE)
        if not os.environ.get("BURBUJA_SIN_TRANSPARENCIA"):  # (las pruebas la desactivan)
            try:
                self.attributes("-transparentcolor", self.CLAVE)
            except tk.TclError:
                pass

        # Todo se diseña en unidades "lógicas"; el lienzo trabaja en píxeles reales (con el zoom de Windows, p. ej.
        # 125 %), y los controles de CustomTkinter se escalan solos.
        esc = self._get_window_scaling()  # (en una ventana, igual al de sus controles)
        self.esc = esc

        def px(v: float) -> int:
            return round(v * esc)

        M, W, X = self.MARGEN, self.ANCHO, self.X_TEXTO
        ancho_texto = W - M - 40 - X
        especialidad = self.datos.get("Especialidad") or self.datos.get("especialidad")
        titulo = especialidad.upper() if especialidad else self.servicio.upper()
        subtitulo = ("Cita con especialista" if especialidad else
                     "Atender de inmediato" if solicitud["urgente"] else
                     "Pide algo que no está en el menú" if self.servicio == SERVICIO_VOZ else "Solicitud de servicio")
        filas = [(k, str(v)) for k, v in self.datos.items()
                 if not any(o in k.lower() for o in CLAVES_OCULTAS) and k != "Especialidad" and str(v).strip()
                 and not k.startswith("_")]
        self.agendada = False
        f_valor = tkfont.Font(family="Segoe UI", size=12)
        f_titulo = tkfont.Font(family="Segoe UI", size=21, weight="bold")
        f_dato = tkfont.Font(family="Segoe UI", size=11, weight="bold")
        alto_filas = sum(22 * max(-(-f_valor.measure(v) // px(ancho_texto - 190)),
                                  -(-f_dato.measure(k.capitalize()) // px(138)), 1) + 16 for k, v in filas) + 22
        lineas_titulo = max(1, -(-f_titulo.measure(titulo) // px(ancho_texto)))
        alto = M + 24 + 24 + 14 + 40 * lineas_titulo + 8 + 12 + 34 + alto_filas + 14 + 14 + 48 + 14 + 50 + 22 + M
        alto = max(alto, 360)
        self.geometry(f"{W}x{alto}")
        self.tam_px = (px(W), px(alto))  # tamaño real en pantalla (se conoce antes de que Windows la dibuje)

        # Emblema circular con la huella de la app, a la izquierda (se funde con el panel).
        centro_emblema = (M + 108, M + 40 + 88)
        panel = dibujar_panel(px(W), px(alto), px(M), self.color, self.FONDO, self.CLAVE, px(30),
                              dibujar_emblema(px(176), self.color), (px(centro_emblema[0]), px(centro_emblema[1])))
        self.fondo = ImageTk.PhotoImage(panel)

        def fondo_en(x: float, y: float) -> str:
            """Color del panel en ese punto: los controles lo usan en sus esquinas para fundirse."""
            return "#%02X%02X%02X" % panel.getpixel((min(px(x), panel.width - 1), min(px(y), panel.height - 1)))[:3]
        lienzo = self.lienzo = tk.Canvas(self, width=px(W), height=px(alto), highlightthickness=0, bd=0,
                                         bg=self.CLAVE)
        lienzo.place(x=0, y=0)
        lienzo.create_image(0, 0, image=self.fondo, anchor="nw")
        lienzo.bind("<ButtonPress-1>", self._tomar)
        lienzo.bind("<B1-Motion>", self._arrastrar)

        def texto(x, y, t, tam, color, peso="normal", ancla="w", ancho=None):
            return lienzo.create_text(px(x), px(y), text=t, font=("Segoe UI", tam, peso), fill=color, anchor=ancla,
                                      width=px(ancho) if ancho else 0)

        # Cabecera: "NUEVA SOLICITUD", campana con las que esperan y botón cerrar.
        y = M + 24
        texto(X, y, "ⓘ  NUEVA SOLICITUD", 11, self.claro, "bold")
        if en_espera:
            texto(W - M - 70, y, f"🔔 {en_espera} en espera", 10, "#FECDCA", "bold", "e")
        cerrar = texto(W - M - 30, y, "✕", 15, "#D0D5DD", ancla="center")
        lienzo.tag_bind(cerrar, "<Button-1>", lambda _e: self.cerrar())
        lienzo.tag_bind(cerrar, "<Enter>", lambda _e: lienzo.itemconfigure(cerrar, fill="white"))
        lienzo.tag_bind(cerrar, "<Leave>", lambda _e: lienzo.itemconfigure(cerrar, fill="#D0D5DD"))
        y += 24
        texto(X, y, subtitulo, 11, "#98A2B3")
        y += 14
        cartel = texto(X, y, titulo, 21, "white", "bold", "nw", ancho_texto)
        y = lienzo.bbox(cartel)[3] / esc + 8
        lienzo.create_line(px(X), px(y), px(W - M - 30), px(y), fill=mezclar(self.color, self.FONDO, 0.4), width=2)
        y += 12

        # Cliente y hace cuánto lo pidió.
        texto(X, y, f"👤  {solicitud['nombre']}", 15, "white", "bold", "nw")
        self.hace = texto(W - M - 30, y + 4, "", 11, "#98A2B3", ancla="ne")
        self._actualizar_hace()
        y += 34
        if filas:
            texto(X, y, "📋 Toque un dato para copiarlo", 9, "#667085", ancla="nw")
            y += 22
        # Cada dato es una fila propia: al tocarla se copia SOLO ese dato (para pegarlo en la historia clínica).
        for etiqueta, valor in filas:
            fondo_fila = lienzo.create_rectangle(px(X - 8), px(y), px(W - M - 26), px(y + 30), width=0,
                                                 fill=fondo_en(X - 6, y + 2))
            nombre_dato = texto(X, y + 7, etiqueta.capitalize(), 11, "#98A2B3", "bold", "nw", 138)
            t = texto(X + 150, y + 6, valor, 12, "#F2F4F7", ancla="nw", ancho=ancho_texto - 190)
            abajo = max(lienzo.bbox(t)[3], lienzo.bbox(nombre_dato)[3]) / esc + 6
            lienzo.coords(fondo_fila, px(X - 8), px(y), px(W - M - 26), px(abajo))
            icono = texto(W - M - 36, (y + abajo) / 2, "⧉", 13, "#667085", ancla="e")
            self._fila_copiable([fondo_fila, t, icono, nombre_dato], fondo_fila, icono, valor)
            y = abajo + 4
        y += 12

        self.archivos: list[str] = []
        self.es_resultado = self.datos.get("Particular") == "Sí" and not solicitud["urgente"]
        if self.es_resultado:  # examen particular: solo se carga el archivo y se envía (sin cita)
            texto(X, y, "📎  Archivo del examen (PDF o imagen)", 10, "#98A2B3", "bold")
            y += 14
            color_aqui = fondo_en(X + 2, y + 2)
            ctk.CTkButton(self, text="📎  Cargar archivo…", width=170, height=42, corner_radius=14, font=fuente(13),
                          fg_color=self.CAJA, bg_color=color_aqui, hover_color=mezclar(self.color, self.CAJA, 0.3),
                          border_color=mezclar(self.color, self.FONDO, 0.3), border_width=2, text_color="white",
                          command=self.cargar_archivo).place(x=X, y=y)
            self.aviso = texto(X + 184, y + 21, "Aún no hay archivo", 10, "#98A2B3", "bold",
                               ancho=W - M - 36 - (X + 184))
            y += 48 + 16
            ctk.CTkButton(self, text="Enviar al cliente   ›", width=W - M - 30 - X, height=50, corner_radius=25,
                          font=fuente(15, "bold"), fg_color=self.BOTON,
                          hover_color=mezclar(self.color, self.BOTON, 0.35), border_width=2,
                          border_color=self.claro, text_color="white", bg_color=fondo_en(X + 2, y + 2),
                          command=self.enviar).place(x=X, y=y)
        else:
            self._crear_agenda(X, y, W, M, texto, fondo_en)
        estilo_link = dict(height=34, corner_radius=17, font=fuente(12), fg_color=self.FONDO, bg_color=self.FONDO,
                           hover_color="#1D2939", text_color="#D0D5DD", border_width=1, border_color="#344054")
        y_links = centro_emblema[1] + 88 + 14
        for i, (texto_boton, accion) in enumerate((("💬  Abrir chat", self.abrir_chat),
                                                    ("↩  Echar para atrás", self.echar_atras))):
            x0, y0 = centro_emblema[0] - 80, y_links + 42 * i
            color_aqui = fondo_en(x0 + 2, y0 + 2)
            ctk.CTkButton(self, text=texto_boton, width=160, command=accion,
                          **{**estilo_link, "bg_color": color_aqui, "fg_color": color_aqui}).place(x=x0, y=y0)
        self.bind("<Map>", lambda _e: self.lift())

    def cargar_archivo(self):
        rutas = filedialog.askopenfilenames(parent=self, title="Archivo del examen", filetypes=[
            ("Exámenes (PDF, imágenes, Word)", "*.pdf *.jpg *.jpeg *.png *.webp *.doc *.docx"), ("Todos", "*.*")])
        if not rutas:
            return
        self.archivos = list(rutas)
        nombres = ", ".join(Path(r).name for r in self.archivos)
        self.lienzo.itemconfigure(self.aviso, text=f"✓ {nombres[:80]}", fill="#6CE9A6")
        self.traer_al_frente()

    def enviar(self):
        if not self.archivos:
            self.lienzo.itemconfigure(self.aviso, text="⚠ Cargue el archivo del examen", fill="#FDA29B")
            return
        if not self.app.enviar_resultados(self.clave, self.servicio, self.datos, self.archivos):
            self.lienzo.itemconfigure(self.aviso, text="⚠ La conversación ya se finalizó", fill="#FDA29B")
            return
        self.agendada = True
        self.cerrar()

    def _crear_agenda(self, X, y, W, M, texto, fondo_en):
        # Fecha y hora de la cita.
        app = self.app
        texto(X, y, "📅  Fecha", 10, "#98A2B3", "bold")
        texto(X + 182, y, "🕒  Hora", 10, "#98A2B3", "bold")
        y += 14
        estilo_caja = dict(height=42, corner_radius=14, font=fuente(13), fg_color=self.CAJA, bg_color=self.FONDO,
                           border_color=mezclar(self.color, self.FONDO, 0.3), border_width=2, text_color="white",
                           placeholder_text_color="#667085")
        estilo_caja["bg_color"] = fondo_en(X + 2, y + 2)
        self.fecha = ctk.CTkEntry(self, width=170, placeholder_text="hoy, mañana, 30/12", **estilo_caja)
        # Si el cliente eligió un horario de la agenda, ya viene escrito.
        self.fecha.insert(0, self.datos.get("_fecha_txt") or ("mañana" if app.recepcion.agenda_llena() else "hoy"))
        self.hora = ctk.CTkEntry(self, width=170, placeholder_text="ej. 3:30 pm", **estilo_caja)
        if self.datos.get("_hora_txt"):
            self.hora.insert(0, self.datos["_hora_txt"])
        self.fecha.place(x=X, y=y)
        self.hora.place(x=X + 182, y=y)
        self.hora.bind("<Return>", lambda _e: self.agendar())
        self.aviso = texto(X + 366, y + 21, "", 10, "#FDA29B", "bold", ancho=W - M - 36 - (X + 366))
        y += 48 + 16

        # Botón principal tipo "píldora" con borde luminoso; las acciones secundarias van bajo el emblema.
        ctk.CTkButton(self, text="Agendar y avisar   ›", width=W - M - 30 - X, height=50, corner_radius=25,
                      font=fuente(15, "bold"), fg_color=self.BOTON, hover_color=mezclar(self.color, self.BOTON, 0.35),
                      border_width=2, border_color=self.claro, text_color="white", bg_color=fondo_en(X + 2, y + 2),
                      command=self.agendar).place(x=X, y=y)

    def _fila_copiable(self, elementos: list, fondo_fila, icono, valor: str):
        """Resalta la fila al pasar el mouse y copia su valor al tocarla."""
        lienzo = self.lienzo
        normal = lienzo.itemcget(fondo_fila, "fill")
        resaltado = mezclar(self.color, self.FONDO, 0.78)

        def encima(_e=None, activo=True):
            lienzo.itemconfigure(fondo_fila, fill=resaltado if activo else normal)
            lienzo.configure(cursor="hand2" if activo else "")

        def copiar(_e=None):
            self.clipboard_clear()
            self.clipboard_append(valor)
            lienzo.itemconfigure(icono, text="✓ Copiado", fill="#6CE9A6")
            self.after(1400, lambda: lienzo.itemconfigure(icono, text="⧉", fill="#667085"))
            return "break"  # no empieza a arrastrar la burbuja

        for item in set(elementos):
            if item == 1:  # la imagen de fondo del panel
                continue
            lienzo.tag_bind(item, "<Enter>", encima)
            lienzo.tag_bind(item, "<Leave>", lambda e: encima(e, False))
            lienzo.tag_bind(item, "<Button-1>", copiar)

    def _actualizar_hace(self):
        if not self.winfo_exists():
            return
        minutos = int((time.time() - self.solicitud["momento"]) // 60)
        texto = "🕒 Hace un momento" if minutos < 1 else f"🕒 Hace {minutos} min" if minutos < 60 else \
            f"🕒 Hace {minutos // 60} h {minutos % 60} min"
        self.lienzo.itemconfigure(self.hace, text=texto)
        self.after(30_000, self._actualizar_hace)

    def _tomar(self, e):
        self._desde = (e.x_root - self.winfo_x(), e.y_root - self.winfo_y())
        self.movida = True

    def _arrastrar(self, e):
        tk.Wm.wm_geometry(self, f"+{e.x_root - self._desde[0]}+{e.y_root - self._desde[1]}")

    def traer_al_frente(self):
        self.al_frente = True
        self.deiconify()
        self.attributes("-topmost", True)
        self.lift()

    def echar_atras(self):
        """Deja de estar encima de todo (se recupera con "🔔 Solicitudes por agendar")."""
        self.al_frente = False
        self.attributes("-topmost", False)
        self.lower()
        self.app.actualizar_solicitudes()

    def abrir_chat(self):
        if self.clave in self.app.chats:
            self.app.raiz.deiconify()
            self.app.raiz.lift()
            self.app.abrir(self.clave)
        self.echar_atras()

    def agendar(self):
        fecha, hora = self.fecha.get().strip(), self.hora.get().strip()
        if not hora:
            self.lienzo.itemconfigure(self.aviso, text="⚠ Escriba la hora")
            self.hora.focus()
            return
        if not self.app.confirmar_cita(self.clave, self.servicio, self.datos, fecha or "hoy", hora):
            self.lienzo.itemconfigure(self.aviso, text="⚠ La conversación ya se finalizó")
            return
        self.agendada = True
        self.cerrar()

    def cerrar(self):
        if not self.agendada and self.datos.get("_reserva"):  # cerrada sin agendar: el espacio queda libre
            cita = self.app.agenda.buscar(self.datos["_reserva"])
            if cita and cita["estado"] == "pendiente":
                self.app.agenda.quitar(cita["id"])
        self.destroy()
        self.app.siguiente_solicitud()


def mezclar(color: str, otro: str, cuanto: float) -> str:
    """Mezcla dos colores #RRGGBB (cuanto = proporción del segundo)."""
    a = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(otro[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * cuanto):02X}" for x, y in zip(a, b))


def _rgb(color: str) -> tuple[int, int, int]:
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def dibujar_panel(ancho: int, alto: int, margen: int, color: str, fondo: str, clave: str,
                  radio_panel: int = 30, emblema: Image.Image | None = None,
                  centro: tuple[int, int] = (0, 0)) -> Image.Image:
    """Panel oscuro de vidrio con borde luminoso del color del servicio (como una notificación moderna)."""
    from PIL import ImageDraw, ImageFilter

    escala = 2  # se dibuja al doble y se reduce: bordes suaves
    W, H, m = ancho * escala, alto * escala, margen * escala
    radio = radio_panel * escala
    imagen = Image.new("RGB", (W, H), _rgb("#03060D"))
    # Resplandor exterior.
    brillo = Image.new("L", (W, H), 0)
    ImageDraw.Draw(brillo).rounded_rectangle((m, m, W - m, H - m), radio, outline=255, width=10 * escala)
    brillo = brillo.filter(ImageFilter.GaussianBlur(11 * escala))
    imagen.paste(Image.new("RGB", (W, H), _rgb(color)), (0, 0), brillo.point(lambda v: int(v * 0.85)))
    # Interior con un degradado suave desde la esquina superior izquierda.
    interior = Image.new("RGB", (W, H), _rgb(fondo))
    luz = Image.new("L", (W, H), 0)
    ImageDraw.Draw(luz).ellipse((-W // 3, -H, W // 2, H // 1.3), fill=60)
    luz = luz.filter(ImageFilter.GaussianBlur(60 * escala))
    interior.paste(Image.new("RGB", (W, H), _rgb(color)), (0, 0), luz)
    mascara = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mascara).rounded_rectangle((m, m, W - m, H - m), radio, fill=255)
    imagen.paste(interior, (0, 0), mascara)
    # Borde nítido y brillante.
    borde = ImageDraw.Draw(imagen)
    borde.rounded_rectangle((m, m, W - m, H - m), radio, outline=_rgb(mezclar(color, "#FFFFFF", 0.35)),
                            width=2 * escala)
    imagen = imagen.resize((ancho, alto), Image.LANCZOS)
    if emblema is not None:
        imagen.paste(emblema, (centro[0] - emblema.width // 2, centro[1] - emblema.height // 2), emblema)
    # Fuera de la forma redondeada (con el resplandor incluido) la ventana es transparente.
    forma = Image.new("L", (ancho, alto), 0)
    ImageDraw.Draw(forma).rounded_rectangle((2, 2, ancho - 3, alto - 3), margen + 26, fill=255)
    fuera = Image.new("RGB", (ancho, alto), _rgb(clave))
    fuera.paste(imagen, (0, 0), forma)
    return fuera


def dibujar_emblema(tam: int, color: str) -> Image.Image:
    """Círculo luminoso con la huella del logo de la app."""
    from PIL import ImageDraw, ImageFilter

    escala = 2
    T = tam * escala
    base = Image.new("RGBA", (T, T), (0, 0, 0, 0))
    claro = _rgb(mezclar(color, "#FFFFFF", 0.4))
    # Halo.
    halo = Image.new("L", (T, T), 0)
    ImageDraw.Draw(halo).ellipse((T * 0.12, T * 0.12, T * 0.88, T * 0.88), outline=255, width=8 * escala)
    halo = halo.filter(ImageFilter.GaussianBlur(9 * escala))
    base.paste(Image.new("RGBA", (T, T), _rgb(color) + (255,)), (0, 0), halo)
    d = ImageDraw.Draw(base)
    d.ellipse((T * 0.14, T * 0.14, T * 0.86, T * 0.86), fill=_rgb("#08101F") + (255,))
    d.ellipse((T * 0.14, T * 0.14, T * 0.86, T * 0.86), outline=claro + (255,), width=3 * escala)
    # Anillos segmentados, como en un tablero.
    for i in range(0, 360, 45):
        d.arc((T * 0.05, T * 0.05, T * 0.95, T * 0.95), i, i + 30, fill=_rgb(color) + (255,), width=3 * escala)
    d.arc((T * 0.2, T * 0.2, T * 0.8, T * 0.8), 200, 340, fill=claro + (180,), width=2 * escala)
    # Huella del logo (los píxeles claros del icono).
    try:
        icono = Image.open(CARPETA / "icono.ico")
        icono.size = (256, 256)
        icono = icono.convert("RGBA")
        gris = icono.convert("L").point(lambda v: 255 if v > 200 else 0)
        huella = Image.new("RGBA", icono.size, (255, 255, 255, 0))
        from PIL import ImageChops

        # Solo la huella: píxeles claros y totalmente opacos (sin el borde suavizado del cuadrado del icono).
        opaco = icono.getchannel("A").point(lambda v: 255 if v > 250 else 0)
        mascara_huella = ImageChops.multiply(gris, opaco).filter(ImageFilter.MinFilter(3))
        huella.putalpha(mascara_huella)
        caja = mascara_huella.getbbox()
        if caja:
            huella = huella.crop(caja)
            lado = int(T * 0.36)
            huella.thumbnail((lado, lado), Image.LANCZOS)
            sombra = Image.new("RGBA", huella.size, _rgb(color) + (0,))
            sombra.putalpha(huella.getchannel("A").filter(ImageFilter.GaussianBlur(6 * escala)))
            px, py = (T - huella.width) // 2, (T - huella.height) // 2
            base.alpha_composite(sombra, (px, py))
            base.alpha_composite(huella, (px, py))
    except (OSError, ValueError):
        pass
    return base.resize((tam, tam), Image.LANCZOS)


class DialogoDoctores(ctk.CTkToplevel):
    """Código para conectar la app de los doctores por la red Wi-Fi (PC) y el celular (código QR)."""

    def __init__(self, app: "App"):
        super().__init__(app.raiz, fg_color=PANEL)
        self.app = app
        self.title("Conectar doctores")
        self.resizable(False, False)
        self.transient(app.raiz)
        ctk.CTkLabel(self, text="🩺  Conectar doctores", font=fuente(20, "bold"), text_color=TEXTO).pack(
            anchor="w", padx=26, pady=(22, 2))
        self.cuerpo = ctk.CTkFrame(self, fg_color="transparent")
        self.cuerpo.pack(fill="both", expand=True, padx=26, pady=(4, 22))
        if app.servidor_examenes is None:
            self.crear()
        else:
            self.mostrar()

    def crear(self, reemplazar: bool = False):
        if reemplazar and not messagebox.askyesno(
                "Conectar doctores", "Con un código nuevo, los equipos de los doctores se desconectan hasta que "
                "escriban el código nuevo. Los exámenes registrados se conservan. ¿Continuar?", parent=self):
            return
        codigo = rx.nuevo_codigo()
        guardar_en_env("DOCTORES_CODIGO", codigo)
        primera = self.app.servidor_examenes is None
        self.app.iniciar_servidor_examenes(codigo)
        if self.app.servidor_examenes is None:
            for w in self.cuerpo.winfo_children():
                w.destroy()
            ctk.CTkLabel(self.cuerpo, text="No se pudo compartir en la red de este PC. Cierre otros programas que "
                                           "puedan estar usando la red e intente de nuevo.", font=fuente(13),
                         text_color=legible("#F97066"), wraplength=440, justify="left").pack(anchor="w")
            return
        if primera:
            self.app.reconstruir_interfaz()  # aparece el botón "Exámenes"
        self.mostrar()

    def mostrar(self):
        servidor = self.app.servidor_examenes
        codigo = servidor.codigo
        for w in self.cuerpo.winfo_children():
            w.destroy()
        ctk.CTkLabel(self.cuerpo, text="Código de conexión", font=fuente(12, "bold"), text_color=TEXTO_SUAVE).pack(anchor="w")
        fila = ctk.CTkFrame(self.cuerpo, fg_color="transparent")
        fila.pack(fill="x", pady=(2, 10))
        ctk.CTkLabel(fila, text=codigo, font=ctk.CTkFont(family="Consolas", size=34, weight="bold"),
                     text_color=ACENTO).pack(side="left")
        ctk.CTkButton(fila, text="📋 Copiar", width=90, height=32, corner_radius=16, fg_color=RELLENO,
                      hover_color=RELLENO_HOVER, command=lambda: self.app.copiar(codigo)).pack(side="left", padx=14)
        ips = rx.ips_locales()
        direccion = f"{ips[0]}:{servidor.puerto}" if ips else ""
        columnas = ctk.CTkFrame(self.cuerpo, fg_color="transparent")
        columnas.pack(fill="x")
        izquierda = ctk.CTkFrame(columnas, fg_color="transparent")
        izquierda.pack(side="left", fill="both", expand=True, padx=(0, 16))
        ctk.CTkLabel(izquierda, text="💻  En el PC del doctor (mismo Wi-Fi)", font=fuente(14, "bold"),
                     text_color=TEXTO).pack(anchor="w")
        ctk.CTkLabel(izquierda, text="1. Instale \"Instalar_ExamenesVet\".\n2. Escriba este código y su nombre.\n"
                                     "3. Listo: los exámenes le llegan solos.", font=fuente(12),
                     text_color=TEXTO_SUAVE, justify="left").pack(anchor="w", pady=(2, 12))
        ctk.CTkLabel(izquierda, text="📱  En el celular (mismo Wi-Fi)", font=fuente(14, "bold"), text_color=TEXTO).pack(anchor="w")
        ctk.CTkLabel(izquierda, text="Escanee el código QR con la cámara.", font=fuente(12), text_color=TEXTO_SUAVE,
                     justify="left").pack(anchor="w", pady=(2, 8))
        if direccion:
            ctk.CTkLabel(izquierda, text=f"Dirección de este PC: {direccion}\n(por si el doctor necesita escribirla)",
                         font=fuente(11), text_color=TEXTO_SUAVE, justify="left").pack(anchor="w")
            matriz = qrcode.QRCode(border=2, box_size=5, error_correction=qrcode.constants.ERROR_CORRECT_M)
            matriz.add_data(f"http://{direccion}/?codigo={codigo}")
            imagen = matriz.make_image(fill_color="black", back_color="white").get_image().convert("RGB")
            self._qr = ctk.CTkImage(light_image=imagen, size=(170, 170))
            ctk.CTkLabel(columnas, image=self._qr, text="").pack(side="right")
        self.caja_firewall = ctk.CTkFrame(self.cuerpo, fg_color="transparent")
        self.caja_firewall.pack(fill="x", pady=(10, 0))
        self.pintar_firewall()
        self.app.revisar_firewall()
        pie = ctk.CTkFrame(self.cuerpo, fg_color="transparent")
        pie.pack(fill="x", pady=(12, 0))
        ctk.CTkButton(pie, text="🧪  Ver exámenes", height=36, corner_radius=18, fg_color=RELLENO,
                      hover_color=RELLENO_HOVER, command=self.app.abrir_examenes).pack(side="left")
        cambiar = ctk.CTkLabel(pie, text="Generar código nuevo", font=ctk.CTkFont(family="Segoe UI", size=11, underline=True),
                               text_color=TEXTO_SUAVE, cursor="hand2")
        cambiar.pack(side="right")
        cambiar.bind("<Button-1>", lambda _e: self.crear(reemplazar=True))

    def pintar_firewall(self):
        """Estado del firewall de Windows: si bloquea al asistente, un botón para permitir la conexión."""
        caja = getattr(self, "caja_firewall", None)
        if caja is None or not caja.winfo_exists():
            return
        for w in caja.winfo_children():
            w.destroy()
        estado = getattr(self.app, "estado_firewall", None)
        if estado == "ok":
            ctk.CTkLabel(caja, text="✓ El firewall de Windows permite la conexión de los doctores.", font=fuente(12),
                         text_color=legible("#32D583"), justify="left").pack(anchor="w")
        elif estado in ("bloqueado", "sin_regla"):
            marco = ctk.CTkFrame(caja, fg_color=PANEL_2, corner_radius=12, border_width=2,
                                 border_color=legible("#F97066"))
            marco.pack(fill="x")
            ctk.CTkLabel(marco, text="⛔ El firewall de Windows bloquea el asistente: el PC de los doctores no lo "
                                     "encuentra y le pide la dirección IP.", font=fuente(12, "bold"),
                         text_color=legible("#F97066"), wraplength=520, justify="left").pack(anchor="w", padx=14,
                                                                                             pady=(10, 6))
            ctk.CTkButton(marco, text="🛡  Permitir la conexión de los doctores", height=38, corner_radius=19,
                          font=fuente(13, "bold"), fg_color="#DC2626", hover_color="#B91C1C", text_color="white",
                          command=self.app.permitir_firewall).pack(anchor="w", padx=14, pady=(0, 6))
            ctk.CTkLabel(marco, text="Windows pedirá permiso: toque «Sí».", font=fuente(11), text_color=TEXTO_SUAVE).pack(
                anchor="w", padx=14, pady=(0, 10))
        else:
            ctk.CTkLabel(caja, text="Revisando el firewall de Windows…", font=fuente(11),
                         text_color=TEXTO_SUAVE).pack(anchor="w")


class DialogoExamenes(ctk.CTkToplevel):
    """Exámenes pendientes compartidos con los doctores: registrar uno nuevo y ver en qué va cada uno."""

    def __init__(self, app: "App"):
        super().__init__(app.raiz, fg_color=PANEL)
        self.app = app
        self.title("Exámenes pendientes")
        self.geometry("900x600")
        self.minsize(780, 480)
        izquierda = ctk.CTkFrame(self, fg_color=PANEL_2, corner_radius=16, width=330)
        izquierda.pack(side="left", fill="y", padx=(16, 8), pady=16)
        izquierda.pack_propagate(False)
        ctk.CTkLabel(izquierda, text="＋  Registrar examen", font=fuente(16, "bold"), text_color=TEXTO).pack(
            anchor="w", padx=18, pady=(16, 2))
        ctk.CTkLabel(izquierda, text="Les llega a los doctores y se les recuerda el día de leerlo.", font=fuente(11),
                     text_color=TEXTO_SUAVE, wraplength=290, justify="left").pack(anchor="w", padx=18)
        # El botón va fijo abajo (siempre visible); los campos encima, con desplazamiento si la ventana es baja.
        self.boton = ctk.CTkButton(izquierda, text="✔  Guardar y enviar a los doctores", height=44, corner_radius=22,
                                   font=fuente(14, "bold"), fg_color=RELLENO, hover_color=RELLENO_HOVER,
                                   text_color="white", command=self.guardar)
        self.boton.pack(fill="x", padx=18, pady=(8, 16), side="bottom")
        formulario = ctk.CTkScrollableFrame(izquierda, fg_color="transparent")
        formulario.pack(fill="both", expand=True, padx=0, pady=(4, 0))
        caja = dict(height=36, corner_radius=10, fg_color=PANEL, border_color=NEON_SUAVE, text_color=TEXTO,
                    font=fuente(13))
        self.campos: dict[str, ctk.CTkEntry] = {}
        for clave, etiqueta, ayuda in (("paciente", "Paciente (mascota) *", "Ej. Luna"),
                                       ("propietario", "Propietario", "Opcional")):
            ctk.CTkLabel(formulario, text=etiqueta, font=fuente(11, "bold"), text_color=TEXTO_SUAVE).pack(
                anchor="w", padx=18, pady=(10, 1))
            self.campos[clave] = ctk.CTkEntry(formulario, placeholder_text=ayuda, **caja)
            self.campos[clave].pack(fill="x", padx=18)
        ctk.CTkLabel(formulario, text="Examen *", font=fuente(11, "bold"), text_color=TEXTO_SUAVE).pack(
            anchor="w", padx=18, pady=(10, 1))
        self.examen = ctk.CTkComboBox(formulario, values=rx.TIPOS_EXAMEN, height=36, corner_radius=10, fg_color=PANEL,
                                      border_color=NEON_SUAVE, button_color=NEON_SUAVE, text_color=TEXTO,
                                      font=fuente(13), command=lambda _v: self.aviso_recordar())
        self.examen.set("")
        self.examen.pack(fill="x", padx=18)
        self.examen.bind("<KeyRelease>", lambda _e: self.aviso_recordar())
        for clave, etiqueta, ayuda in (("fecha", "Fecha de la muestra", "dd/mm/aaaa"), ("nota", "Nota", "Opcional")):
            ctk.CTkLabel(formulario, text=etiqueta, font=fuente(11, "bold"), text_color=TEXTO_SUAVE).pack(
                anchor="w", padx=18, pady=(10, 1))
            self.campos[clave] = ctk.CTkEntry(formulario, placeholder_text=ayuda, **caja)
            self.campos[clave].pack(fill="x", padx=18)
        # Cuándo recordar la lectura: 1 a 10 días desde hoy (por defecto, según el tipo de examen)
        ctk.CTkLabel(formulario, text="Recordar la lectura en", font=fuente(11, "bold"), text_color=TEXTO_SUAVE).pack(
            anchor="w", padx=18, pady=(10, 1))
        fila_dias = ctk.CTkFrame(formulario, fg_color=PANEL, corner_radius=10, border_width=1, border_color=NEON_SUAVE)
        fila_dias.pack(fill="x", padx=18)
        self.dias, self.dias_elegidos = 1, False
        estilo_paso = dict(width=40, height=32, corner_radius=16, font=fuente(16, "bold"), fg_color="transparent",
                           hover_color=PANEL_2, text_color=ACENTO, border_width=1, border_color=NEON_SUAVE)
        self.menos = ctk.CTkButton(fila_dias, text="−", command=lambda: self.cambiar_dias(-1), **estilo_paso)
        self.menos.pack(side="left", padx=6, pady=6)
        self.texto_dias = ctk.CTkLabel(fila_dias, text="", font=fuente(13, "bold"), text_color=TEXTO)
        self.texto_dias.pack(side="left", fill="x", expand=True)
        self.mas = ctk.CTkButton(fila_dias, text="+", command=lambda: self.cambiar_dias(1), **estilo_paso)
        self.mas.pack(side="right", padx=6, pady=6)
        ctk.CTkLabel(formulario, text="Mínimo 24 horas, máximo 10 días, desde hoy.", font=fuente(10),
                     text_color=TEXTO_SUAVE).pack(anchor="w", padx=18)
        for campo in self.campos.values():
            campo.bind("<Return>", lambda _e: self.guardar())
        self.campos["fecha"].insert(0, datetime.now().strftime("%d/%m/%Y"))
        self.campos["fecha"].bind("<KeyRelease>", lambda _e: self.aviso_recordar(), add="+")
        self.urgente = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(formulario, text="🚨 Examen URGENTE", variable=self.urgente,
                        command=self.aviso_recordar, font=fuente(12), text_color=TEXTO, fg_color="#DC2626",
                        hover_color="#B91C1C", border_color=NEON_SUAVE).pack(anchor="w", padx=18, pady=(12, 0))
        self.recordar = ctk.CTkLabel(formulario, text="", font=fuente(11), text_color=ACENTO, wraplength=290,
                                     justify="left")
        self.recordar.pack(anchor="w", padx=18, pady=(8, 0))
        self.error = ctk.CTkLabel(formulario, text="", font=fuente(11), text_color=legible("#F97066"), wraplength=290)
        self.error.pack(anchor="w", padx=18)
        self.lista = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.lista.pack(side="left", fill="both", expand=True, padx=(8, 16), pady=16)
        self.pintar()

    def cambiar_dias(self, paso: int):
        self.dias = max(rx.DIAS_MIN, min(rx.DIAS_MAX, self.dias + paso))
        self.dias_elegidos = True
        self.aviso_recordar()

    def aviso_recordar(self):
        examen = self.examen.get().strip()
        if not self.dias_elegidos:
            self.dias = rx.dias_para_recordar(examen)
        if hasattr(self, "texto_dias"):
            self.texto_dias.configure(text=f"🔔  {'1 día (24 h)' if self.dias == 1 else f'{self.dias} días'}")
            self.menos.configure(state="normal" if self.dias > rx.DIAS_MIN else "disabled")
            self.mas.configure(state="normal" if self.dias < rx.DIAS_MAX else "disabled")
        if not examen:
            self.recordar.configure(text="")
            return
        if self.urgente.get():
            self.recordar.configure(text="🚨 Urgente: les aparece de inmediato a los doctores")
            return
        if self.dias_elegidos:
            fecha = (datetime.now().date() + timedelta(days=self.dias)).isoformat()
        else:
            try:
                muestra = datetime.strptime(self.campos["fecha"].get().strip(), "%d/%m/%Y").date().isoformat()
            except ValueError:
                muestra = datetime.now().date().isoformat()
            fecha = rx.fecha_recordar(examen, muestra)
        d, corta = datetime.fromisoformat(fecha), rx.fecha_corta(fecha)
        dia = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")[d.weekday()]
        cuando = f"{corta} ({d:%d/%m/%Y})" if corta in ("hoy", "mañana") else f"el {dia} {d:%d/%m/%Y}"
        self.recordar.configure(text=f"🔔 Se recordará a los doctores {cuando}")

    def guardar(self):
        paciente, examen = self.campos["paciente"].get().strip(), self.examen.get().strip()
        texto_fecha = self.campos["fecha"].get().strip()
        try:
            fecha = (datetime.strptime(texto_fecha, "%d/%m/%Y").date().isoformat() if texto_fecha
                     else datetime.now().date().isoformat())
        except ValueError:
            self.error.configure(text="La fecha debe ser como 28/12/2026.")
            return
        if not paciente or not examen:
            self.error.configure(text="Escriba el paciente y el examen.")
            return
        servidor = self.app.servidor_examenes
        if servidor is None:
            return
        nuevo = rx.nuevo_examen(paciente, examen, fecha, "Recepción", self.campos["propietario"].get(),
                                self.campos["nota"].get(), dias_recordar=self.dias if self.dias_elegidos else None)
        if self.urgente.get():
            nuevo["urgente"] = True
        servidor.agregar(nuevo)
        self.urgente.set(False)
        self.error.configure(text="")
        for clave in ("paciente", "propietario", "nota"):
            self.campos[clave].delete(0, "end")
        self.examen.set("")
        self.dias_elegidos = False
        self.aviso_recordar()

    def borrar(self, k: str, e: dict):
        if not messagebox.askyesno("Exámenes", f"¿Quitar {e.get('paciente', '')} — {e.get('examen', '')}?", parent=self):
            return
        if self.app.servidor_examenes is not None:
            self.app.servidor_examenes.borrar(k)

    def marcar_leido(self, k: str):
        if self.app.servidor_examenes is not None:
            self.app.servidor_examenes.marcar_leido(k, "Recepción")

    def marcar_recogido(self, k: str):
        if self.app.servidor_examenes is not None:
            self.app.servidor_examenes.marcar_recogido(k, "Recepción")

    def marcar_sin_recoger(self, k: str):
        if self.app.servidor_examenes is not None:
            self.app.servidor_examenes.marcar_sin_recoger(k, "Recepción")

    def pintar(self):
        for w in self.lista.winfo_children():
            w.destroy()
        lista = self.app.examenes_nube
        grupos = (("POR LEER HOY", rx.por_leer_hoy(lista), legible("#F97066")),
                  ("EN CAMINO", rx.proximos(lista), ACENTO),
                  ("LEÍDOS HOY (se borran a las 9 a. m.)", rx.leidos(lista), VERDE))
        for titulo, filas, color in grupos:
            ctk.CTkLabel(self.lista, text=f"{titulo} ({len(filas)})", font=fuente(12, "bold"), text_color=color,
                         anchor="w").pack(fill="x", padx=4, pady=(10, 4))
            for k, e in filas:
                tarjeta = ctk.CTkFrame(self.lista, fg_color=PANEL_2, corner_radius=12, border_width=1,
                                       border_color=NEON_SUAVE)
                tarjeta.pack(fill="x", padx=4, pady=3)
                urgente = rx.prioritario(e)
                if rx.urgente(e):
                    tarjeta.configure(border_color="#DC2626", border_width=2,
                                      fg_color="#2A1214" if TEMA == "oscuro" else "#FDECEC")
                elif urgente:
                    tarjeta.configure(border_color="#D97706")
                if e.get("estado") != "leido":  # (antes que el texto, para que siempre tenga su espacio)
                    ctk.CTkButton(tarjeta, text="🗑", width=34, height=30, corner_radius=15, fg_color="transparent",
                                  hover_color=PANEL, text_color=TEXTO_SUAVE,
                                  command=lambda k=k, e=e: self.borrar(k, e)).pack(side="right", padx=8)
                if e.get("estado") != "leido":
                    botones = ctk.CTkFrame(tarjeta, fg_color="transparent")
                    botones.pack(side="right", padx=(8, 0), pady=6)
                    ctk.CTkButton(botones, text="✔ Leído", width=124, height=28, corner_radius=14,
                                  fg_color="#059669", hover_color="#047857", text_color="white",
                                  font=fuente(12, "bold"), command=lambda k=k: self.marcar_leido(k)).pack(fill="x")
                    naranja = "#FF8A3D" if TEMA == "oscuro" else "#C2410C"
                    ctk.CTkButton(botones, text="🚚 Ya lo recogió" if rx.sin_recoger(e) else "⏳ Lab. no lo lleva",
                                  width=124, height=28, corner_radius=14, fg_color="transparent",
                                  hover_color=PANEL, text_color=naranja, border_width=1, border_color=naranja,
                                  font=fuente(11, "bold"),
                                  command=(lambda k=k: self.marcar_recogido(k)) if rx.sin_recoger(e) else
                                  (lambda k=k: self.marcar_sin_recoger(k))).pack(fill="x", pady=(4, 0))
                texto = ctk.CTkFrame(tarjeta, fg_color="transparent")
                texto.pack(side="left", fill="x", expand=True, padx=14, pady=8)
                ctk.CTkLabel(texto, text=("🚨 URGENTE  ·  " if rx.urgente(e) else "")
                             + f"{e.get('paciente', '')}  ·  {e.get('examen', '')}", font=fuente(14, "bold"),
                             text_color=legible("#F87171") if rx.urgente(e) else TEXTO, anchor="w").pack(fill="x")
                if e.get("estado") == "leido":
                    detalle = f"✔ Leído por {e.get('leido_por', '')}"
                else:
                    detalle = (f"Muestra: {rx.fecha_corta(e.get('fecha_muestra', ''))} · se recuerda "
                               f"{rx.fecha_corta(e.get('recordar', ''))} · registró {e.get('creado_por', '')}")
                    if e.get("origen") == "whatsapp":
                        detalle = f"📱 Pedido por WhatsApp · {e.get('nota', '')}"
                    if rx.sin_recoger(e):
                        detalle = (("⚠ PRIORITARIO · " if urgente else "") + "⏳ El laboratorio aún no se lo lleva · "
                                   f"recordatorio {rx.hora_corta(e.get('aviso_laboratorio', 0))} · "
                                   f"registró {e.get('creado_por', '')}")
                if e.get("propietario"):
                    detalle = f"Propietario: {e['propietario']} · " + detalle
                ctk.CTkLabel(texto, text=detalle, font=fuente(11), text_color=TEXTO_SUAVE, anchor="w",
                             justify="left", wraplength=420).pack(fill="x")
            if not filas:
                ctk.CTkLabel(self.lista, text="—", font=fuente(12), text_color=TEXTO_SUAVE, anchor="w").pack(fill="x", padx=8)


class DialogoCita(ctk.CTkToplevel):
    """Ventana para anotar a mano una cita en la agenda (p. ej. una que se agendó por teléfono días antes), o para
    cambiar o borrar una que ya está."""

    def __init__(self, app: "App", fecha, inicio: int, cita: dict | None = None):
        super().__init__(app.raiz, fg_color=PANEL)
        self.app, self.cita = app, cita
        self.title("Editar cita" if cita else "Nueva cita")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self._confirmar_cruce = False
        servicios = [s["nombre"] for s in app.recepcion.menu["servicios"]]
        con_duracion = [n for n in servicios
                        if app.agenda.duracion(next(s for s in app.recepcion.menu["servicios"] if s["nombre"] == n))]
        self.opciones_servicio = con_duracion + [n for n in servicios if n not in con_duracion] + ["Otro"]

        ctk.CTkLabel(self, text="✏️  Editar cita" if cita else "➕  Nueva cita en la agenda", font=fuente(17, "bold"),
                     text_color=TEXTO).grid(row=0, column=0, columnspan=2, sticky="w", padx=22, pady=(18, 10))
        estilo = dict(height=36, corner_radius=12, border_width=1, border_color=NEON_SUAVE, fg_color=FONDO,
                      text_color=TEXTO, font=fuente(13))
        self.campos: dict[str, ctk.CTkEntry] = {}

        def campo(fila: int, columna: int, etiqueta: str, clave: str, valor: str = "", ancho: int = 200,
                  ayuda: str = ""):
            ctk.CTkLabel(self, text=etiqueta, font=fuente(11, "bold"), text_color=TEXTO_SUAVE).grid(
                row=fila, column=columna, sticky="w", padx=(22 if columna == 0 else 8, 8))
            caja = ctk.CTkEntry(self, width=ancho, placeholder_text=ayuda, **estilo)
            caja.grid(row=fila + 1, column=columna, sticky="w", padx=(22 if columna == 0 else 8, 22 if columna else 8),
                      pady=(0, 10))
            if valor:
                caja.insert(0, valor)
            self.campos[clave] = caja

        c = dict(cita or {})
        if c.get("separado"):
            c["servicio"] = ""
        campo(1, 0, "📅 Fecha", "fecha", f"{fecha:%d/%m/%Y}", ayuda="dd/mm/aaaa")
        campo(1, 1, "🕒 Hora de inicio", "hora", hora_texto(c.get("inicio", inicio)), ayuda="ej. 3:30 pm")
        ctk.CTkLabel(self, text="🩺 Servicio", font=fuente(11, "bold"), text_color=TEXTO_SUAVE).grid(
            row=3, column=0, sticky="w", padx=(22, 8))
        self.servicio = ctk.CTkComboBox(self, values=self.opciones_servicio, width=200, height=36, corner_radius=12,
                                        border_width=1, border_color=NEON_SUAVE, fg_color=FONDO, button_color=RELLENO,
                                        dropdown_fg_color=PANEL, font=fuente(13), command=self._al_elegir_servicio)
        self.servicio.grid(row=4, column=0, sticky="w", padx=(22, 8), pady=(0, 10))
        self.servicio.set(c.get("servicio") or (con_duracion[0] if con_duracion else "Otro"))
        duracion = c.get("dur") or app.agenda.duracion(self._servicio_dict(self.servicio.get())) or 30
        campo(3, 1, "⏱ Duración (minutos)", "dur", str(duracion))
        campo(5, 0, "👤 Cliente", "cliente", c.get("cliente", ""), ayuda="Nombre del propietario")
        campo(5, 1, "🐾 Mascota", "mascota", c.get("mascota", ""), ayuda="Nombre de la mascota")
        campo(7, 0, "📞 Teléfono (opcional)", "telefono", c.get("telefono", ""))
        campo(7, 1, "📝 Nota (opcional)", "nota", c.get("nota", ""))
        self.aviso = ctk.CTkLabel(self, text="", font=fuente(12), text_color=legible("#FDB022"), wraplength=420, justify="left")
        self.aviso.grid(row=9, column=0, columnspan=2, sticky="w", padx=22)

        botones = ctk.CTkFrame(self, fg_color="transparent")
        botones.grid(row=10, column=0, columnspan=2, sticky="ew", padx=22, pady=(8, 18))
        ctk.CTkButton(botones, text="💾  Guardar", width=130, height=38, corner_radius=19, font=fuente(13, "bold"),
                      fg_color=RELLENO, hover_color=RELLENO_HOVER, border_width=2, border_color=NEON,
                      command=self.guardar).pack(side="right")
        ctk.CTkButton(botones, text="Cancelar", width=100, height=38, corner_radius=19, font=fuente(13),
                      fg_color=BOTON, hover_color=BOTON_HOVER, border_width=1, border_color=NEON_SUAVE,
                      command=self.destroy).pack(side="right", padx=8)
        if not cita or cita.get("separado"):
            brillo_neon(ctk.CTkButton(botones, text="📌  Solo separar", width=130, height=38, corner_radius=19,
                                      font=fuente(13), fg_color=BOTON, hover_color=BOTON_HOVER, text_color=BOTON_TEXTO,
                                      border_width=1, border_color=NEON_SUAVE, command=self.solo_separar)).pack(
                side="right", padx=(0, 8))
        if cita:
            ctk.CTkButton(botones, text="🗑  Borrar cita", width=120, height=38, corner_radius=19, font=fuente(13),
                          fg_color="#3A1218", hover_color="#5A1A22", border_width=1, border_color="#F97066",
                          command=self.borrar).pack(side="left")
        self.after(150, self.campos["cliente" if not cita else "hora"].focus)

    def _servicio_dict(self, nombre: str) -> dict | None:
        return next((s for s in self.app.recepcion.menu["servicios"] if s["nombre"] == nombre), None)

    def _al_elegir_servicio(self, nombre: str):
        duracion = self.app.agenda.duracion(self._servicio_dict(nombre))
        if duracion:
            self.campos["dur"].delete(0, "end")
            self.campos["dur"].insert(0, str(duracion))

    def guardar(self):
        v = {k: caja.get().strip() for k, caja in self.campos.items()}
        fecha, inicio = leer_fecha(v["fecha"]), leer_hora(v["hora"])
        if fecha is None or inicio is None:
            self.aviso.configure(text="⚠ Revise la fecha (dd/mm/aaaa) y la hora (ej. 3:30 pm).", text_color=legible("#F97066"))
            return
        if not v["dur"].isdigit() or not 5 <= int(v["dur"]) <= 480:
            self.aviso.configure(text="⚠ La duración va en minutos (ej. 30).", text_color=legible("#F97066"))
            return
        duracion = int(v["dur"])
        ignorar = self.cita["id"] if self.cita else None
        cruce = next((c for c in self.app.agenda.del_dia(fecha) if c["id"] != ignorar
                      and c["inicio"] < inicio + duracion and inicio < c["inicio"] + c["dur"]), None)
        abre, cierra, _ = self.app.agenda.horario(fecha)
        if (cruce or inicio < abre or inicio + duracion > cierra) and not self._confirmar_cruce:
            motivo = (f"se cruza con {cruce.get('mascota') or cruce.get('servicio') or 'otra cita'} "
                      f"({hora_texto(cruce['inicio'])})" if cruce else "queda fuera del horario de atención")
            self.aviso.configure(text=f"⚠ Esta cita {motivo}. Pulse Guardar otra vez para guardarla igual.")
            self._confirmar_cruce = True
            return
        datos = dict(servicio=self.servicio.get(), cliente=v["cliente"], mascota=v["mascota"],
                     telefono=v["telefono"], nota=v["nota"], separado=False)
        if getattr(self, "_solo_separar", False):
            datos.update(servicio="Espacio separado", cliente="", mascota="", telefono="", separado=True)
        if self.cita:
            self.app.agenda.actualizar(self.cita["id"], fecha=fecha.isoformat(), inicio=inicio, dur=duracion,
                                       estado="confirmada" if self.cita["estado"] == "bloqueo" else self.cita["estado"],
                                       **datos)
        else:
            self.app.agenda.reservar(fecha, inicio, duracion, "confirmada", **datos)
        self.app.barra_agenda.fecha = fecha
        self.app.barra_agenda.redibujar()
        que = "📌 Espacio separado" if datos["separado"] else "📅 Cita guardada"
        self.app.aviso.configure(text=f"{que}: {dia_texto(fecha)} a las {hora_texto(inicio)}"
                                 f"{' · ' + datos['mascota'] if datos['mascota'] else ''}", text_color=ACENTO)
        self.destroy()

    def solo_separar(self):
        """Guarda solo el espacio (fecha, hora y duración), sin datos del cliente; la nota se conserva."""
        self._solo_separar = True
        self.guardar()
        if self.winfo_exists():  # no se guardó (dato mal escrito o cruce por confirmar)
            self._solo_separar = False

    def borrar(self):
        if messagebox.askyesno("Borrar cita", "¿Borrar esta cita de la agenda?\n\nNo se le avisa nada al cliente.",
                               parent=self):
            self.app.agenda.quitar(self.cita["id"])
            self.destroy()


def huella_del_icono(lado: int) -> Image.Image | None:
    """La huella blanca del icono de la app (sin el cuadrado de fondo), de `lado` px como máximo."""
    from PIL import ImageChops, ImageFilter

    try:
        icono = Image.open(CARPETA / "icono.ico")
        icono.size = (256, 256)
        icono = icono.convert("RGBA")
    except Exception:  # noqa: BLE001
        return None
    gris = icono.convert("L").point(lambda v: 255 if v > 200 else 0)
    opaco = icono.getchannel("A").point(lambda v: 255 if v > 250 else 0)
    mascara = ImageChops.multiply(gris, opaco).filter(ImageFilter.MinFilter(3))
    caja = mascara.getbbox()
    if not caja:
        return None
    huella = Image.new("RGBA", icono.size, (255, 255, 255, 0))
    huella.putalpha(mascara)
    huella = huella.crop(caja)
    huella.thumbnail((lado, lado), Image.LANCZOS)
    return huella


class Nucleo(tk.Canvas):
    """Logo animado de la barra lateral: la huella de la app en un núcleo de energía cian que late, con anillos que
    giran despacio y un punto en órbita. El puntito de abajo a la derecha muestra el estado de WhatsApp."""

    CUADROS = 48  # cuadros por vuelta (~3 s)
    MS = 65

    def __init__(self, padre, tam: int = 58):
        self.esc = padre._get_widget_scaling() if hasattr(padre, "_get_widget_scaling") else 1.0
        self.T = round(tam * self.esc)
        super().__init__(padre, width=self.T, height=self.T, bg=LATERAL, highlightthickness=0)
        self.estado = "#FFE08A"  # color del estado de la conexión
        self.cuadros = [ImageTk.PhotoImage(img) for img in self._dibujar_cuadros()]
        self.imagen = self.create_image(0, 0, image=self.cuadros[0], anchor="nw")
        r = max(4, round(5 * self.esc))
        self.punto_halo = self.create_oval(self.T - 3 * r, self.T - 3 * r, self.T, self.T, fill=LATERAL, outline="")
        self.punto = self.create_oval(self.T - 2.5 * r, self.T - 2.5 * r, self.T - 0.5 * r, self.T - 0.5 * r,
                                      fill=self.estado, outline=LATERAL, width=max(1, round(self.esc)))
        self.i = 0
        self.after(self.MS, self._latir)

    def _dibujar_cuadros(self) -> list:
        from PIL import ImageDraw, ImageFilter

        k = 2  # se dibuja al doble y se reduce: bordes suaves
        T = self.T * k
        cian, luz, azul = _rgb(ACENTO), _rgb(CIAN_LUZ), _rgb(NEON)
        lado = int(T * 0.34)
        huella = huella_del_icono(lado)
        brillo_huella = None
        if huella is not None:
            brillo_huella = Image.new("RGBA", huella.size, cian + (0,))
            brillo_huella.putalpha(huella.getchannel("A").filter(ImageFilter.GaussianBlur(3 * k)))
        cuadros = []
        for n in range(self.CUADROS):
            fase = n / self.CUADROS
            pulso = 0.5 + 0.5 * math.sin(fase * 2 * math.pi)  # 0..1
            img = Image.new("RGBA", (T, T), _rgb(LATERAL) + (255,))
            # Halo que late.
            halo = Image.new("L", (T, T), 0)
            ImageDraw.Draw(halo).ellipse((T * 0.16, T * 0.16, T * 0.84, T * 0.84), outline=255, width=int(5 * k))
            halo = halo.filter(ImageFilter.GaussianBlur((4 + 3 * pulso) * k))
            halo = halo.point(lambda v, f=0.55 + 0.45 * pulso: int(v * f))
            img.paste(Image.new("RGBA", (T, T), cian + (255,)), (0, 0), halo)
            d = ImageDraw.Draw(img)
            # Núcleo oscuro con borde cian.
            d.ellipse((T * 0.2, T * 0.2, T * 0.8, T * 0.8), fill=_rgb("#04101F") + (255,))
            borde = tuple(int(c1 + (c2 - c1) * pulso) for c1, c2 in zip(cian, luz))
            d.ellipse((T * 0.2, T * 0.2, T * 0.8, T * 0.8), outline=borde + (255,), width=int(1.5 * k))
            # Anillo segmentado que gira despacio.
            giro = fase * 360
            for a in range(0, 360, 60):
                d.arc((T * 0.06, T * 0.06, T * 0.94, T * 0.94), a + giro, a + giro + 34, fill=azul + (255,),
                      width=int(1.5 * k))
            d.arc((T * 0.12, T * 0.12, T * 0.88, T * 0.88), -giro * 1.5, -giro * 1.5 + 90, fill=cian + (200,),
                  width=int(1 * k))
            # Huella con un poco de brillo.
            if huella is not None:
                x, y = (T - huella.width) // 2, (T - huella.height) // 2
                img.alpha_composite(brillo_huella, (x, y))
                img.alpha_composite(huella, (x, y))
            # Punto en órbita (elipse inclinada).
            ang = fase * 2 * math.pi
            ox = T / 2 + math.cos(ang) * T * 0.41
            oy = T / 2 + math.sin(ang) * T * 0.17 - math.cos(ang) * T * 0.12
            brillo = Image.new("L", (T, T), 0)
            ImageDraw.Draw(brillo).ellipse((ox - 4 * k, oy - 4 * k, ox + 4 * k, oy + 4 * k), fill=255)
            img.paste(Image.new("RGBA", (T, T), luz + (255,)), (0, 0), brillo.filter(ImageFilter.GaussianBlur(3 * k)))
            ImageDraw.Draw(img).ellipse((ox - 1.6 * k, oy - 1.6 * k, ox + 1.6 * k, oy + 1.6 * k), fill=(255, 255, 255, 255))
            cuadros.append(img.resize((self.T, self.T), Image.LANCZOS).convert("RGB"))
        return cuadros

    def _latir(self):
        try:
            if not self.winfo_exists():
                return
            if self.winfo_toplevel().state() != "iconic":  # minimizada: no se gasta nada en animar
                self.i = (self.i + 1) % self.CUADROS
                self.itemconfigure(self.imagen, image=self.cuadros[self.i])
                pulso = 0.5 + 0.5 * math.sin(self.i / self.CUADROS * 4 * math.pi)
                self.itemconfigure(self.punto, fill=self.estado)
                self.itemconfigure(self.punto_halo, fill=mezclar(LATERAL, self.estado, 0.15 + 0.35 * pulso))
        except Exception:  # noqa: BLE001 - es solo estética
            return
        self.after(self.MS, self._latir)


class Notificacion(tk.Toplevel):
    """Notificación holográfica flotante (abajo a la derecha): entra deslizándose, el núcleo late y se desvanece
    sola. No toma el foco, así que no interrumpe lo que se esté escribiendo en otra aplicación."""

    CLAVE = "#010203"  # color que Windows vuelve transparente (esquinas redondeadas)
    T1, T2, BASE = "#F1F3F6", "#A0A7B1", "#0B0C0E"  # siempre oscura, en los dos temas

    def __init__(self, gestor: "Notificaciones", titulo: str, texto: str, nivel: str, al_ver, segundos: int):
        super().__init__(gestor.raiz)
        self.gestor, self.al_ver, self.cerrando = gestor, al_ver, False
        self.color = Notificaciones.COLORES.get(nivel, ACENTO)
        self.esc = gestor.raiz._get_window_scaling()
        px = lambda v: round(v * self.esc)  # noqa: E731
        self.px = px
        self.W, self.H = px(Notificaciones.ANCHO), px(Notificaciones.ALTO)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.0)
        transparente = not os.getenv("BURBUJA_SIN_TRANSPARENCIA")
        fondo = self.CLAVE if transparente else self.BASE
        self.configure(bg=fondo)
        if transparente:
            self.attributes("-transparentcolor", self.CLAVE)
        c = self.lienzo = tk.Canvas(self, width=self.W, height=self.H, bg=fondo, highlightthickness=0)
        c.pack()
        self.panel = ImageTk.PhotoImage(self._panel(fondo))
        c.create_image(0, 0, image=self.panel, anchor="nw")
        # Núcleo con la huella.
        cx, cy, r = px(44), self.H / 2, px(22)
        self.cx, self.cy, self.r = cx, cy, r
        self.anillo = c.create_oval(cx - r - px(5), cy - r - px(5), cx + r + px(5), cy + r + px(5),
                                    outline=self.color, width=max(1, px(1)))
        c.create_oval(cx - r, cy - r, cx + r, cy + r, fill="#111215", outline=self.color, width=max(1, px(2)))
        huella = huella_del_icono(int(r * 1.15))
        if huella is not None:
            self.huella = ImageTk.PhotoImage(huella)
            c.create_image(cx, cy, image=self.huella)
        # Textos.
        x = px(80)
        c.create_text(x, px(16), text=titulo[:40], anchor="nw", fill=self.color, font=("Segoe UI", 10, "bold"))
        c.create_text(self.W - px(34), px(17), text=datetime.now().strftime("%I:%M %p").lstrip("0").lower(),
                      anchor="ne", fill=self.T2, font=("Segoe UI", 8))
        resumen = " ".join(texto.split())
        resumen = resumen if len(resumen) <= 70 else resumen[:68].rstrip() + "…"  # 2 líneas como máximo
        c.create_text(x, px(36), text=resumen, anchor="nw", fill=self.T1, width=self.W - x - px(16),
                      font=("Segoe UI", 9))
        # Botones "Ver ahora" y cerrar.
        bx0, by0, bx1, by1 = self.W - px(104), self.H - px(32), self.W - px(16), self.H - px(10)
        self.boton = c.create_rectangle(bx0, by0, bx1, by1, outline=self.color, fill="#1A1C20", width=max(1, px(1)),
                                        tags="ver")
        c.create_text((bx0 + bx1) / 2, (by0 + by1) / 2, text="Ver ahora ›", fill=self.T1, font=("Segoe UI", 9, "bold"),
                      tags="ver")
        c.create_text(self.W - px(16), px(14), text="✕", anchor="ne", fill=self.T2, font=("Segoe UI", 10),
                      tags="cerrar")
        c.tag_bind("ver", "<Button-1>", lambda _e: self.ver())
        c.tag_bind("cerrar", "<Button-1>", lambda _e: self.cerrar())
        for tag in ("ver", "cerrar"):
            c.tag_bind(tag, "<Enter>", lambda _e: c.configure(cursor="hand2"))
            c.tag_bind(tag, "<Leave>", lambda _e: c.configure(cursor=""))
        c.tag_bind("ver", "<Enter>", lambda _e: c.itemconfigure(self.boton, fill="#26292F"), add="+")
        c.tag_bind("ver", "<Leave>", lambda _e: c.itemconfigure(self.boton, fill="#1A1C20"), add="+")
        self.encima = False
        self.bind("<Enter>", lambda _e: setattr(self, "encima", True))
        self.bind("<Leave>", lambda _e: setattr(self, "encima", False))
        self.restante = segundos * 1000
        self.y = 0
        self.fase = 0

    def _panel(self, fondo: str) -> Image.Image:
        """Panel de cristal oscuro con borde y resplandor del color del nivel."""
        from PIL import ImageDraw, ImageFilter

        k, W, H, m = 2, self.W * 2, self.H * 2, self.px(6) * 2
        img = Image.new("RGBA", (W, H), _rgb(fondo) + (255,))
        brillo = Image.new("L", (W, H), 0)
        ImageDraw.Draw(brillo).rounded_rectangle((m, m, W - m, H - m), radius=self.px(16) * k, outline=255,
                                                 width=self.px(3) * k)
        brillo = brillo.filter(ImageFilter.GaussianBlur(self.px(4) * k)).point(lambda v: int(v * 0.8))
        img.paste(Image.new("RGBA", (W, H), _rgb(self.color) + (255,)), (0, 0), brillo)
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((m, m, W - m, H - m), radius=self.px(16) * k, fill=_rgb("#121316") + (255,),
                            outline=_rgb(self.color) + (255,), width=max(1, self.px(1)) * k)
        # Reflejo de cristal arriba.
        d.rounded_rectangle((m + 6 * k, m + 3 * k, W - m - 6 * k, m + H * 0.32), radius=self.px(12) * k,
                            fill=_rgb("#1C1E22") + (255,))
        return img.resize((self.W, self.H), Image.LANCZOS)

    def ubicar(self, y_destino: int, animar: bool = True):
        """Mueve la notificación a su lugar en la pila (deslizándose si ya estaba visible)."""
        x = self.winfo_screenwidth() - self.W - self.px(18)
        if not animar or not self.y:
            self.y = y_destino
            self.geometry(f"{self.W}x{self.H}+{x}+{y_destino}")
            return
        desde = self.y
        self.y = y_destino

        def paso(i, pasos=8):
            if self.cerrando or not self.winfo_exists():
                return
            t = 1 - (1 - i / pasos) ** 3
            self.geometry(f"+{x}+{round(desde + (y_destino - desde) * t)}")
            if i < pasos:
                self.after(16, paso, i + 1)

        paso(1)

    def entrar(self):
        """Entrada lateral: se desliza desde el borde derecho mientras aparece."""
        x_fin = self.winfo_screenwidth() - self.W - self.px(18)
        x_ini = self.winfo_screenwidth()
        pasos = 14

        def paso(i):
            if self.cerrando or not self.winfo_exists():
                return
            t = 1 - (1 - i / pasos) ** 3
            self.geometry(f"+{round(x_ini + (x_fin - x_ini) * t)}+{self.y}")
            self.attributes("-alpha", 0.97 * min(1.0, t * 1.3))
            if i < pasos:
                self.after(16, paso, i + 1)

        self.geometry(f"{self.W}x{self.H}+{x_ini}+{self.y}")
        paso(1)
        self.after(70, self._latir)

    def _latir(self):
        """Pulso del núcleo y cuenta regresiva (se pausa mientras el cursor está encima)."""
        if self.cerrando or not self.winfo_exists():
            return
        self.fase += 1
        pulso = 0.5 + 0.5 * math.sin(self.fase / 6)
        d = self.r + self.px(3) + pulso * self.px(5)
        self.lienzo.coords(self.anillo, self.cx - d, self.cy - d, self.cx + d, self.cy + d)
        self.lienzo.itemconfigure(self.anillo, outline=mezclar("#121316", self.color, 0.3 + 0.7 * (1 - pulso)))
        if not self.encima:
            self.restante -= 70
            if self.restante <= 0:
                self.cerrar()
                return
        self.after(70, self._latir)

    def ver(self):
        if self.al_ver:
            try:
                self.al_ver()
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).exception("Error al abrir la notificación")
        else:
            raiz = self.gestor.raiz
            raiz.deiconify()
            raiz.lift()
        self.cerrar()

    def cerrar(self):
        """Desaparición progresiva."""
        if self.cerrando:
            return
        self.cerrando = True
        pasos = 9

        def paso(i):
            try:
                if not self.winfo_exists():
                    return
                self.attributes("-alpha", 0.97 * (1 - i / pasos))
                if i < pasos:
                    self.after(18, paso, i + 1)
                    return
                self.destroy()
            except Exception:  # noqa: BLE001
                pass
            self.gestor._cerrada(self)

        paso(1)


class Notificaciones:
    """Cola de notificaciones holográficas: hasta 3 visibles a la vez, una encima de otra; las demás esperan."""

    ANCHO, ALTO, MAXIMO = 340, 104, 3
    COLORES = {"info": "#00D9FF", "importante": "#FFB52E", "urgente": "#FF405A"}

    def __init__(self, raiz):
        self.raiz = raiz
        self.visibles: list[Notificacion] = []
        self.cola: list[tuple] = []

    def mostrar(self, titulo: str, texto: str, nivel: str = "info", al_ver=None, segundos: int = 10):
        if len(self.visibles) >= self.MAXIMO:
            self.cola.append((titulo, texto, nivel, al_ver, segundos))
            return
        try:
            n = Notificacion(self, titulo, texto, nivel, al_ver, segundos)
        except Exception:  # noqa: BLE001 - si algo falla, el aviso igual queda en la barra de estado
            logging.getLogger(__name__).exception("No se pudo mostrar la notificación")
            return
        self.visibles.append(n)
        self._acomodar(nueva=n)
        n.entrar()

    def _acomodar(self, nueva=None):
        esc = self.raiz._get_window_scaling()
        alto, sep = round(self.ALTO * esc), round(12 * esc)
        abajo = self.raiz.winfo_screenheight() - round(64 * esc)  # sobre la barra de tareas
        for i, n in enumerate(self.visibles):
            n.ubicar(abajo - (i + 1) * alto - i * sep, animar=n is not nueva)

    def _cerrada(self, n: Notificacion):
        if n in self.visibles:
            self.visibles.remove(n)
            self._acomodar()
        if self.cola and len(self.visibles) < self.MAXIMO:
            self.raiz.after(150, lambda: self.mostrar(*self.cola.pop(0)) if self.cola else None)


def rect_redondo(lienzo: tk.Canvas, x0, y0, x1, y1, r, **opciones):
    """Rectángulo con esquinas redondeadas en un Canvas (polígono suavizado)."""
    r = max(0, min(r, (x1 - x0) / 2, (y1 - y0) / 2))
    puntos = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1, x1 - r, y1, x0 + r, y1, x0, y1,
              x0, y1 - r, x0, y0 + r, x0, y0]
    return lienzo.create_polygon(puntos, smooth=True, **opciones)


class BarraAgenda(ctk.CTkFrame):
    """Agenda del día como una barra, abajo en la ventana: cada casilla son 15 minutos. Clic (o arrastrar) en una
    casilla libre la marca ocupada; clic en una ocupada a mano la libera; clic en una cita muestra sus opciones."""

    def __init__(self, padre, app: "App"):
        super().__init__(padre, fg_color=PANEL, corner_radius=18, bg_color=LATERAL, border_width=1,
                         border_color=NEON)
        self.app = app
        self.fecha = datetime.now().date()
        self.casillas: list[tuple[int, int, int]] = []  # (x0, x1, minuto de inicio)
        self._modo_arrastre: str | None = None
        arriba = ctk.CTkFrame(self, fg_color="transparent")
        arriba.pack(fill="x", padx=14, pady=(8, 0))
        ctk.CTkLabel(arriba, text="📅  Agenda de consultas", font=fuente(13, "bold"), text_color=TEXTO).pack(side="left")
        estilo = dict(width=30, height=28, corner_radius=14, font=fuente(12, "bold"), fg_color=BOTON,
                      hover_color=BOTON_HOVER, text_color=BOTON_TEXTO, border_width=1, border_color=NEON_SUAVE)
        brillo_neon(ctk.CTkButton(arriba, text="‹", command=lambda: self.mover_dia(-1), **estilo)).pack(
            side="left", padx=(12, 4))
        self.etiqueta_dia = ctk.CTkLabel(arriba, text="", font=fuente(12, "bold"), text_color=ACENTO, width=170)
        self.etiqueta_dia.pack(side="left")
        brillo_neon(ctk.CTkButton(arriba, text="›", command=lambda: self.mover_dia(1), **estilo)).pack(
            side="left", padx=4)
        brillo_neon(ctk.CTkButton(arriba, text="Hoy", command=self.ir_a_hoy, **{**estilo, "width": 50})).pack(
            side="left", padx=4)
        brillo_neon(ctk.CTkButton(arriba, text="＋  Nueva cita", command=self.nueva_cita,
                                  **{**estilo, "width": 112, "fg_color": RELLENO, "hover_color": RELLENO_HOVER,
                                     "text_color": "white", "border_color": NEON}), normal=NEON).pack(
            side="left", padx=(10, 4))
        self.conteos = {}
        for etiqueta in ("15'", "30'", "Consulta 50'"):
            chip = ctk.CTkLabel(arriba, text="", font=fuente(11, "bold"), text_color=ACENTO, fg_color=PANEL_2,
                                corner_radius=11, height=22, padx=10)
            chip.pack(side="right", padx=(6, 0))
            self.conteos[etiqueta] = chip
        ctk.CTkLabel(arriba, text="Libres:", font=fuente(11), text_color=TEXTO_SUAVE).pack(side="right")
        fila = ctk.CTkFrame(self, fg_color="transparent")
        fila.pack(fill="x", padx=16, pady=(2, 0))
        self.info = ctk.CTkLabel(fila, text="", font=fuente(11), text_color=TEXTO_SUAVE, anchor="w", height=18)
        self.info.pack(side="left", fill="x", expand=True)
        for nombre, color in (("Libre", AG_LIBRE), ("Cita", AG_CITA), ("Por confirmar", ACENTO),
                              ("Separado", AG_SEPARADO), ("Ocupado", AG_BLOQUEO), ("Almuerzo", AG_ALMUERZO)):
            ctk.CTkLabel(fila, text="●", font=fuente(11), text_color=color, width=10).pack(side="left", padx=(10, 3))
            ctk.CTkLabel(fila, text=nombre, font=fuente(10), text_color=TEXTO_SUAVE).pack(side="left")
        self.lienzo = tk.Canvas(self, height=66, bg=PANEL, highlightthickness=0, bd=0)
        self.lienzo.pack(fill="x", padx=14, pady=(2, 10))
        self.lienzo.bind("<Configure>", lambda _e: self.redibujar())
        self.lienzo.bind("<Motion>", self._al_mover)
        self.lienzo.bind("<Leave>", lambda _e: (self.info.configure(text=self._ayuda()), self.lienzo.delete("cursor")))
        self.lienzo.bind("<ButtonPress-1>", self._al_presionar)
        self.lienzo.bind("<B1-Motion>", self._al_arrastrar)
        self.lienzo.bind("<ButtonRelease-1>", self._al_soltar)
        self.info.configure(text=self._ayuda())

    @staticmethod
    def _ayuda() -> str:
        return "Clic en un espacio libre para agendar o separar · clic en una cita para editarla"

    # ---- navegación

    def mover_dia(self, dias: int):
        from datetime import timedelta

        self.fecha = max(datetime.now().date(), self.fecha + timedelta(days=dias))
        self.redibujar()

    def ir_a_hoy(self):
        self.fecha = datetime.now().date()
        self.redibujar()

    # ---- dibujo

    def estado_en(self, minuto: int) -> tuple[str, dict | None]:
        abre, cierra, (al_ini, al_fin) = self.app.agenda.horario(self.fecha)
        cita = next((c for c in self.app.agenda.del_dia(self.fecha) if c["inicio"] <= minuto < c["inicio"] + c["dur"]),
                    None)
        if cita:
            return cita["estado"], cita
        if al_ini <= minuto < al_fin:
            return "almuerzo", None
        ahora = datetime.now()
        if self.fecha == ahora.date() and minuto + PASO_AGENDA <= ahora.hour * 60 + ahora.minute:
            return "pasada", None
        return "libre", None

    def redibujar(self):
        if not self.winfo_exists():
            return
        agenda, lienzo = self.app.agenda, self.lienzo
        hoy = datetime.now().date()
        if self.fecha < hoy:
            self.fecha = hoy
        self.etiqueta_dia.configure(text=dia_texto(self.fecha).capitalize())
        lienzo.delete("all")
        abre, cierra, (al_ini, al_fin) = agenda.horario(self.fecha)
        n = max(1, (cierra - abre) // PASO_AGENDA)
        ancho = max(lienzo.winfo_width(), 300)
        paso = ancho / n
        arriba, abajo = 20, 62
        self.casillas = []
        # 1) Barra continua: libre en un solo color, lo que ya pasó hoy un poco más apagado.
        for x0, x1, minuto in ((round(i * paso), round((i + 1) * paso) - 1, abre + i * PASO_AGENDA) for i in range(n)):
            self.casillas.append((x0, x1, minuto))
        rect_redondo(lienzo, 0, arriba, ancho - 1, abajo, 9, fill=AG_LIBRE, outline=AG_LINEA)
        if self.fecha == hoy:
            ahora_min = datetime.now().hour * 60 + datetime.now().minute
            if ahora_min > abre:
                xp = min(ancho - 1, (min(ahora_min, cierra) - abre) / PASO_AGENDA * paso)
                rect_redondo(lienzo, 0, arriba, xp, abajo, 9, fill=AG_PASADA, outline=AG_LINEA)
        # Líneas finas de cada hora y, más tenues, de cada media hora.
        for x0, _x1, minuto in self.casillas:
            if minuto == abre:
                continue
            if minuto % 60 == 0:
                lienzo.create_line(x0, arriba + 4, x0, abajo - 4, fill=AG_LINEA)
            elif minuto % 30 == 0:
                lienzo.create_line(x0, arriba + 12, x0, abajo - 12, fill=AG_LINEA)
        # 2) Almuerzo como un solo bloque.
        if al_fin > al_ini and abre <= al_ini < cierra:
            x0 = (al_ini - abre) / PASO_AGENDA * paso
            x1 = (min(al_fin, cierra) - abre) / PASO_AGENDA * paso
            rect_redondo(lienzo, x0 + 2, arriba + 3, x1 - 2, abajo - 3, 7, fill=AG_ALMUERZO, outline="")
            lienzo.create_text((x0 + x1) / 2, (arriba + abajo) / 2, text="🍽 Almuerzo", font=("Segoe UI", 8, "bold"),
                               fill=AG_ALMUERZO_TEXTO)
        # 3) Citas, espacios separados y bloqueos.
        for cita in agenda.del_dia(self.fecha):
            ini = max(cita["inicio"], abre)
            fin = min(cita["inicio"] + cita["dur"], cierra)
            if fin <= ini:
                continue
            x0 = (ini - abre) / PASO_AGENDA * paso + 2
            x1 = (fin - abre) / PASO_AGENDA * paso - 2
            ancho_bloque = x1 - x0
            medio = (arriba + abajo) / 2
            if cita["estado"] == "bloqueo":
                rect_redondo(lienzo, x0, arriba + 3, x1, abajo - 3, 5, fill=AG_BLOQUEO, outline="")
                if ancho_bloque > 16:
                    lienzo.create_text((x0 + x1) / 2, medio, text="⛔", font=("Segoe UI", 8), fill="white")
                continue
            if cita.get("separado"):
                rect_redondo(lienzo, x0, arriba + 3, x1, abajo - 3, 7, fill=AG_SEPARADO,
                             outline=mezclar(AG_SEPARADO, "#FFFFFF", 0.5), width=1, dash=(4, 3))
                if ancho_bloque > 24:
                    lienzo.create_text((x0 + x1) / 2, medio - (7 if ancho_bloque > 60 else 0),
                                       text="📌 Separado" if ancho_bloque > 60 else "📌", fill="white",
                                       font=("Segoe UI", 8, "bold"))
                    if ancho_bloque > 60:
                        lienzo.create_text((x0 + x1) / 2, medio + 8, text=hora_texto(cita["inicio"]), fill="white",
                                           font=("Segoe UI", 7))
                continue
            pendiente = cita["estado"] == "pendiente"
            color = color_servicio(cita.get("servicio", ""), self.app.recepcion.menu)[0]
            relleno = mezclar(AG_CITA, PANEL, 0.6) if pendiente else AG_CITA
            rect_redondo(lienzo, x0, arriba + 3, x1, abajo - 3, 7, fill=relleno,
                         outline=ACENTO if pendiente else mezclar(AG_CITA, "#FFFFFF", 0.3), width=1,
                         dash=(3, 2) if pendiente else ())
            rect_redondo(lienzo, x0 + 3, arriba + 8, x0 + 6, abajo - 8, 1.5, fill=color, outline="")  # color del servicio
            if ancho_bloque > 26:
                nombre = ("⏳ " if pendiente and ancho_bloque > 70 else "") + (cita.get("mascota") or cita.get("cliente")
                                                         or cita.get("servicio", ""))
                cabe = max(2, int((ancho_bloque - 12) / 6.5))  # letras que caben en una línea
                nombre = nombre if len(nombre) <= cabe else nombre[:cabe - 1] + "…"
                texto_color = TEXTO if pendiente else "white"
                lienzo.create_text((x0 + x1) / 2 + 2, medio - (7 if ancho_bloque > 54 else 0), text=nombre,
                                   font=("Segoe UI", 8, "bold"), fill=texto_color)
                if ancho_bloque > 54:
                    lienzo.create_text((x0 + x1) / 2 + 2, medio + 9, text=hora_texto(cita["inicio"]),
                                       font=("Segoe UI", 7), fill=texto_color)
        # 4) Horas arriba, discretas.
        for x0, _x1, minuto in self.casillas:
            if minuto % 60 == 0:
                h = minuto // 60
                lienzo.create_text(x0 + (3 if minuto == abre else 0), 9,
                                   text=f"{(h - 1) % 12 + 1} {'am' if h < 12 else 'pm'}", font=("Segoe UI", 8),
                                   fill=TEXTO_SUAVE, anchor="w" if minuto == abre else "center")
        # 5) Línea de la hora actual, con resplandor.
        if self.fecha == hoy:
            ahora = datetime.now().hour * 60 + datetime.now().minute
            if abre <= ahora <= cierra:
                x = (ahora - abre) / PASO_AGENDA * paso
                lienzo.create_line(x, arriba - 2, x, abajo + 2, fill=mezclar(ROJO, PANEL, 0.7), width=5)
                lienzo.create_line(x, arriba - 2, x, abajo + 2, fill=ROJO, width=2)
                lienzo.create_oval(x - 3.5, arriba - 6, x + 3.5, arriba + 1, fill=ROJO, outline="")
        # Cuántos espacios quedan para cada duración.
        for etiqueta, minutos in (("Consulta 50'", 50), ("30'", 30), ("15'", 15)):
            self.conteos[etiqueta].configure(text=f"{etiqueta}  {len(agenda.libres(self.fecha, minutos))}")

    # ---- interacción

    def _minuto_en(self, x: int) -> int | None:
        return next((m for x0, x1, m in self.casillas if x0 <= x <= x1 + 1), None)

    def _al_mover(self, e):
        minuto = self._minuto_en(e.x)
        if minuto is None:
            return
        estado, cita = self.estado_en(minuto)
        self.lienzo.delete("cursor")
        caja = next(((x0, x1) for x0, x1, m in self.casillas if m == minuto), None)
        if caja and estado == "libre":
            rect_redondo(self.lienzo, caja[0] + 1, 23, caja[1] - 1, 59, 5, fill="", outline=ACENTO, width=2,
                         tags="cursor")
        hora = hora_texto(minuto)
        if cita:
            rango = f"{hora_texto(cita['inicio'])} – {hora_texto(cita['inicio'] + cita['dur'])}"
            if estado == "bloqueo":
                texto = f"{rango} · Ocupado (marcado a mano) — clic para liberar"
            elif cita.get("separado"):
                nota = f" · 📝 {cita['nota']}" if cita.get("nota") else ""
                texto = f"{rango} · 📌 Espacio separado, sin datos{nota} — clic para llenar los datos o liberarlo"
            else:
                quien = " · ".join(x for x in (cita.get("cliente"), cita.get("mascota")) if x)
                tipo = "⏳ apartado por el cliente, falta confirmar" if estado == "pendiente" else "✅ confirmada"
                nota = f" · 📝 {cita['nota']}" if cita.get("nota") else ""
                texto = f"{rango} · {cita.get('servicio', '')} · {quien} · {tipo}{nota} — clic para opciones"
        else:
            texto = {"almuerzo": f"{hora} · Almuerzo", "pasada": f"{hora} · ya pasó"}.get(
                estado, f"{hora} · libre — clic para agendar una cita, separar el espacio o marcarlo ocupado")
        self.info.configure(text=texto)

    def _al_presionar(self, e):
        minuto = self._minuto_en(e.x)
        if minuto is None:
            return
        estado, cita = self.estado_en(minuto)
        if estado == "libre":
            # Si suelta sin arrastrar, se le pregunta qué hacer; si arrastra, se marcan ocupadas.
            self._modo_arrastre, self._inicio_arrastre = "esperando", minuto
        elif estado == "bloqueo":
            self._modo_arrastre = "liberar"
            self._aplicar(minuto)
        elif cita:
            self._menu_cita(e, cita)

    def _al_arrastrar(self, e):
        minuto = self._minuto_en(e.x)
        if minuto is None or not self._modo_arrastre:
            return
        if self._modo_arrastre == "esperando":
            if minuto == self._inicio_arrastre:
                return
            self._modo_arrastre = "bloquear"
            self._aplicar(self._inicio_arrastre)
        self._aplicar(minuto)

    def _al_soltar(self, e):
        if self._modo_arrastre == "esperando":
            minuto = self._inicio_arrastre
            menu = tk.Menu(self, tearoff=0)
            menu.add_command(label=f"➕  Agendar una cita a las {hora_texto(minuto)}…",
                             command=lambda: DialogoCita(self.app, self.fecha, minuto))
            separar = tk.Menu(menu, tearoff=0)
            for minutos in (15, 30, 50, 60, 90):
                cabe = self._cabe(minuto, minutos)
                separar.add_command(label=f"{minutos} minutos" + ("" if cabe else "  (no cabe)"),
                                    state="normal" if cabe else "disabled",
                                    command=lambda m=minutos: self.separar(minuto, m))
            menu.add_cascade(label=f"📌  Solo separar el espacio (sin datos)", menu=separar)
            menu.add_command(label="⛔  Marcar ocupado (15 min)",
                             command=lambda: self.app.agenda.reservar(self.fecha, minuto, PASO_AGENDA, "bloqueo",
                                                                      servicio="Ocupado"))
            menu.tk_popup(e.x_root, e.y_root)
        self._modo_arrastre = None

    def _cabe(self, inicio: int, minutos: int) -> bool:
        """¿Hay `minutos` libres seguidos desde esa hora (sin pasar el cierre ni el almuerzo)?"""
        abre, cierra, (al_ini, al_fin) = self.app.agenda.horario(self.fecha)
        fin = inicio + minutos
        if inicio < abre or fin > cierra or (inicio < al_fin and al_ini < fin):
            return False
        return not self.app.agenda.ocupado(self.fecha, inicio, fin)

    def separar(self, inicio: int, minutos: int):
        """Aparta el espacio en la agenda sin datos del cliente (se pueden llenar después con "Editar cita")."""
        self.app.agenda.reservar(self.fecha, inicio, minutos, "confirmada", servicio="Espacio separado", separado=True)
        self.app.aviso.configure(text=f"📌 Espacio separado: {dia_texto(self.fecha)} de {hora_texto(inicio)} a "
                                      f"{hora_texto(inicio + minutos)}", text_color=ACENTO)

    def nueva_cita(self):
        """Cita anotada a mano: propone la primera hora libre del día que se está viendo."""
        libres = self.app.agenda.libres(self.fecha, PASO_AGENDA, 1)
        DialogoCita(self.app, self.fecha, libres[0] if libres else self.app.agenda.horario(self.fecha)[0])

    def _aplicar(self, minuto: int):
        estado, cita = self.estado_en(minuto)
        if self._modo_arrastre == "bloquear" and estado == "libre":
            self.app.agenda.reservar(self.fecha, minuto, PASO_AGENDA, "bloqueo", servicio="Ocupado")
        elif self._modo_arrastre == "liberar" and estado == "bloqueo" and cita:
            self.app.agenda.quitar(cita["id"])

    def _menu_cita(self, e, cita: dict):
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="✏️  Llenar los datos…" if cita.get("separado") else "✏️  Editar cita…",
                         command=lambda: DialogoCita(self.app, self.fecha, cita["inicio"], cita))
        clave = cita.get("clave")
        if clave and clave in self.app.chats:
            menu.add_command(label=f"💬  Abrir el chat de {cita.get('cliente') or 'este cliente'}",
                             command=lambda: self.app.abrir(clave))
        menu.add_command(label="🗑  Liberar este espacio", command=lambda: self._liberar(cita))
        menu.tk_popup(e.x_root, e.y_root)

    def _liberar(self, cita: dict):
        quien = cita.get("mascota") or cita.get("cliente") or "esta cita"
        if messagebox.askyesno("Liberar espacio", f"¿Liberar el espacio de {quien} "
                               f"({hora_texto(cita['inicio'])})?\n\nNo se le avisa nada al cliente."):
            self.app.agenda.quitar(cita["id"])


class EditorMenu(ctk.CTkToplevel):
    """Ventana para activar el menú de bienvenida y cambiar sus servicios y textos."""

    TEXTOS = [
        ("saludo", "Saludo (primer mensaje del día)", 70),
        ("aviso_agenda_llena", "Aviso con \"Agenda de hoy llena\" activado (va después del saludo)", 50),
        ("confirmacion_cita", "Mensaje al agendar desde la burbuja ({fecha}, {hora}, {servicio}, {mascota})", 50),
        ("encuesta_servicio", "Pregunta de la lista de servicios", 50),
        ("intro_historia", "Mensaje al elegir un servicio con cita", 50),
        ("pregunta_particular", "Pregunta: ¿los exámenes son particulares?", 50),
        ("encuesta_historia", "Pregunta: ¿ya tiene historia clínica? (opciones: Sí / No)", 50),
        ("pedir_cedula", "Si ya es paciente: pedir la cédula", 50),
        ("pedir_paciente", "Si ya es paciente: pedir el nombre de la mascota", 50),
        ("pedir_cedula_revision", "Servicios que solo piden cédula (p. ej. Revisión de consulta): pedir la cédula", 50),
        ("volver_atras", "Cuando el cliente elige \"0 · Volver atrás\"", 40),
        ("pregunta_control", "¿Primera vez o revisión de control? ({opcion} = especialidad elegida)", 50),
        ("pista_volver", "Recordatorio de cómo volver atrás (tras elegir un servicio sin lista)", 50),
        ("audio_entendido", "Nota de voz: servicio que se entendió ({servicio})", 40),
        ("audio_personal", "Nota de voz que pide algo fuera del menú: aviso de que lo atiende el personal", 50),
        ("seguir_menu", "Si envía una imagen, sticker o audio en medio del menú: pedir que siga el paso a paso", 50),
        ("datos_nuevo", "Si es nuevo: mensaje antes de pedir los datos", 70),
        ("horarios_disponibles", "Agenda: horarios libres ({servicio}, {duracion} = minutos, {dia})", 50),
        ("horario_apartado", "Agenda: el cliente eligió un horario ({dia}, {hora})", 50),
        ("horario_ocupado", "Agenda: el horario elegido ya se ocupó", 40),
        ("horario_no_disponible", "Agenda: el cliente pidió una hora que no está libre", 40),
        ("pedir_cedula_integrante", "Nuevo integrante (propietario registrado): pedir la cédula", 50),
        ("datos_integrante", "Nuevo integrante: antes de los datos de la mascota", 50),
        ("nuevo_mascota", "Paciente nuevo · nombre de la mascota", 40),
        ("nuevo_especie", "Paciente nuevo · perro o gato (1 = Perro, 2 = Gato)", 70),
        ("nuevo_sexo", "Paciente nuevo · sexo (1 = Macho, 2 = Hembra)", 70),
        ("nuevo_raza", "Paciente nuevo · raza", 40),
        ("nuevo_color", "Paciente nuevo · color", 40),
        ("nuevo_edad", "Paciente nuevo · fecha de nacimiento o edad", 40),
        ("nuevo_propietario", "Paciente nuevo · nombre completo del propietario", 40),
        ("nuevo_cedula", "Paciente nuevo · cédula", 40),
        ("nuevo_direccion", "Paciente nuevo · dirección", 40),
        ("nuevo_telefonos", "Paciente nuevo · teléfonos", 40),
        ("nuevo_correo", "Paciente nuevo · correo electrónico", 40),
        ("nuevo_familiar", "Paciente nuevo · nombre y teléfono de un familiar", 50),
        ("dato_invalido", "Si un dato obligatorio no es válido ({ayuda} = cómo responder)", 50),
        ("pregunta_producto", "Productos de la tienda: pregunta", 60),
        ("otra_consulta", "Pasar directo al personal: mensaje", 50),
        ("final", "Mensaje final (al terminar el menú)", 70),
        ("pregunta_cierre", "Pregunta si da por finalizada la conversación (1 = sí finaliza, 2 = otra consulta)", 80),
        ("despedida", "Despedida (cuando el cliente finaliza)", 70),
        ("continuar", "Si el cliente tiene otra consulta", 50),
        ("opcion_invalida", "Si responde algo que no es una opción", 50),
        ("cedula_invalida", "Si la cédula no es válida", 50),
    ]

    def __init__(self, padre, menu: dict, al_guardar):
        super().__init__(padre, fg_color=FONDO)
        self.menu = json.loads(json.dumps(menu))
        self.al_guardar = al_guardar
        self.filas: list[tuple] = []  # (nombre, flujo, bloque, aviso, número) de cada servicio

        self.title("Menú de bienvenida")
        self.geometry("820x700")
        self.minsize(700, 520)
        self.transient(padre)
        self.after(100, self.lift)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        cabecera = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0)
        cabecera.grid(row=0, column=0, sticky="ew")
        self.activo = ctk.CTkSwitch(cabecera, text="Menú automático activado", font=fuente(14, "bold"),
                                    progress_color=ACENTO, text_color=TEXTO)
        self.activo.pack(side="left", padx=20, pady=16)
        if self.menu.get("activo"):
            self.activo.select()
        self.encuestas = ctk.CTkSwitch(cabecera, text="Usar encuestas en vez de menú con números", font=fuente(13),
                                       progress_color=ACENTO, text_color=TEXTO)
        self.encuestas.pack(side="left", padx=(0, 20), pady=16)
        if self.menu.get("usar_encuestas", True):
            self.encuestas.select()
        ctk.CTkButton(cabecera, text="Guardar", width=110, height=38, corner_radius=19, font=fuente(13, "bold"),
                      fg_color=RELLENO, hover_color=RELLENO_HOVER, command=self.guardar).pack(side="right", padx=20)
        self.aviso = ctk.CTkLabel(cabecera, text="", font=fuente(12), text_color=ACENTO)
        self.aviso.pack(side="right")

        cuerpo = ctk.CTkScrollableFrame(self, fg_color=FONDO, scrollbar_button_color=BORDE)
        cuerpo.grid(row=1, column=0, sticky="nsew")
        cuerpo.grid_columnconfigure(0, weight=1)

        ayuda = ("Cuando un cliente escribe por primera vez en el día, el asistente le saluda y le muestra los servicios "
                 "en un menú numerado (o como encuesta, si lo activa arriba). Según lo que elija, le pide los datos y "
                 "después pasa la conversación al personal con un resumen.\n"
                 "En los textos puede usar: {saludo} (Buenos días/tardes/noches), {nombre} (nombre del cliente), "
                 "{negocio}, {servicio} y {mascota} (nombre de la mascota, en los datos del paciente nuevo). "
                 "Los datos del paciente nuevo son obligatorios: se piden uno por uno y se valida cada respuesta. "
                 "Para negrita en WhatsApp use *asteriscos*. "
                 "El cliente puede escribir \"menu\" para volver a empezar.")
        ctk.CTkLabel(cuerpo, text=ayuda, font=fuente(12), text_color=TEXTO_SUAVE, wraplength=720, justify="left").grid(
            row=0, column=0, sticky="w", padx=20, pady=(14, 6))

        tarjeta = self.tarjeta(cuerpo, 1, "Servicios del menú")
        self.contenedor_servicios = ctk.CTkFrame(tarjeta, fg_color="transparent")
        self.contenedor_servicios.pack(fill="x", padx=16)
        for s in self.menu["servicios"]:
            self.agregar_servicio(s)
        ctk.CTkButton(tarjeta, text="＋  Añadir servicio", height=34, corner_radius=17, font=fuente(12, "bold"),
                      fg_color=SELECCION, hover_color="#17504A", text_color=ACENTO,
                      command=lambda: self.agregar_servicio({})).pack(anchor="w", padx=16, pady=(6, 14))

        tarjeta = self.tarjeta(cuerpo, 2, "Textos de los mensajes")
        self.campos: dict[str, ctk.CTkTextbox] = {}
        for clave, etiqueta, alto in self.TEXTOS:
            ctk.CTkLabel(tarjeta, text=etiqueta, font=fuente(12, "bold"), text_color=TEXTO, anchor="w").pack(
                fill="x", padx=16, pady=(8, 2))
            caja = ctk.CTkTextbox(tarjeta, height=alto, corner_radius=12, border_width=0, fg_color=BURBUJA_NEGOCIO,
                                  text_color=TEXTO, font=fuente(13), wrap="word")
            caja.pack(fill="x", padx=16)
            caja.insert("1.0", self.menu.get(clave, ""))
            self.campos[clave] = caja
        ctk.CTkFrame(tarjeta, fg_color="transparent", height=10).pack()

        tarjeta = self.tarjeta(cuerpo, 3, "Palabras de urgencia")
        ctk.CTkLabel(tarjeta, text="Si el primer mensaje contiene alguna de estas palabras, no se muestra el menú: "
                                   "el chat pasa directo al personal marcado como posible urgencia.",
                     font=fuente(12), text_color=TEXTO_SUAVE, wraplength=700, justify="left").pack(fill="x", padx=16)
        self.urgencia = ctk.CTkEntry(tarjeta, height=38, corner_radius=12, border_width=1, border_color=BORDE,
                                     fg_color=FONDO, font=fuente(13))
        self.urgencia.pack(fill="x", padx=16, pady=(6, 14))
        self.urgencia.insert(0, ", ".join(self.menu.get("palabras_urgencia", [])))

        tarjeta = self.tarjeta(cuerpo, 4, "Cierre de conversaciones")
        ctk.CTkLabel(tarjeta, text="Después de que el personal responde, si el cliente no escribe durante estos minutos, "
                                   "el asistente le pregunta si da por finalizada la conversación. Si responde que sí, "
                                   "se despide y la conversación se cierra. Escriba 0 para no preguntar. Las "
                                   "conversaciones que nadie cierre se cierran solas al empezar un día nuevo.",
                     font=fuente(12), text_color=TEXTO_SUAVE, wraplength=700, justify="left").pack(fill="x", padx=16)
        self.minutos = ctk.CTkEntry(tarjeta, width=90, height=38, corner_radius=12, border_width=1, border_color=BORDE,
                                    fg_color=FONDO, font=fuente(13))
        self.minutos.pack(anchor="w", padx=16, pady=(6, 14))
        self.minutos.insert(0, str(self.menu.get("minutos_cierre", 10)))

    @staticmethod
    def tarjeta(padre, fila: int, titulo: str) -> ctk.CTkFrame:
        marco = ctk.CTkFrame(padre, fg_color=PANEL, corner_radius=16, border_width=1, border_color=BORDE)
        marco.grid(row=fila, column=0, sticky="ew", padx=16, pady=8)
        ctk.CTkLabel(marco, text=titulo, font=fuente(14, "bold"), text_color=ACENTO, anchor="w").pack(
            fill="x", padx=16, pady=(12, 6))
        return marco

    def agregar_servicio(self, servicio: dict):
        nombre, flujo, aviso = servicio.get("nombre", ""), servicio.get("flujo", "cita"), servicio.get("aviso", "")
        bloque = ctk.CTkFrame(self.contenedor_servicios, fg_color="transparent")
        bloque.pack(fill="x", pady=(3, 6))
        fila = ctk.CTkFrame(bloque, fg_color="transparent")
        fila.pack(fill="x")
        numero = ctk.CTkLabel(fila, text="", width=26, font=fuente(13, "bold"), text_color=TEXTO_SUAVE)
        numero.pack(side="left")
        nombre_campo = ctk.CTkEntry(fila, height=34, corner_radius=10, border_width=1, border_color=BORDE,
                                    fg_color=FONDO, font=fuente(13), placeholder_text="Nombre del servicio")
        nombre_campo.pack(side="left", fill="x", expand=True, padx=(0, 8))
        if nombre:
            nombre_campo.insert(0, nombre)
        opcion = ctk.CTkOptionMenu(fila, values=list(FLUJOS.values()), width=230, height=34, corner_radius=10,
                                   font=fuente(12), fg_color=FONDO, button_color=BORDE, button_hover_color="#3A4A54",
                                   text_color=TEXTO, dropdown_font=fuente(12))
        opcion.set(FLUJOS.get(flujo, FLUJOS["cita"]))
        opcion.pack(side="left")
        campo_aviso = ctk.CTkEntry(bloque, height=30, corner_radius=10, border_width=1, border_color=BORDE,
                                   fg_color=PANEL, font=fuente(12),
                                   placeholder_text="Aviso al elegir este servicio (opcional), p. ej. condiciones o abonos")
        campo_aviso.pack(fill="x", padx=(26, 48), pady=(3, 0))
        if aviso:
            campo_aviso.insert(0, aviso.replace("\n", " ⏎ "))  # ⏎ = salto de línea
        campo_opciones = ctk.CTkEntry(bloque, height=30, corner_radius=10, border_width=1, border_color=BORDE,
                                      fg_color=PANEL, font=fuente(12),
                                      placeholder_text="Segunda lista (opcional), separadas por comas: p. ej. las especialidades")
        campo_opciones.pack(fill="x", padx=(26, 48), pady=(3, 0))
        if servicio.get("opciones"):
            campo_opciones.insert(0, ", ".join(servicio["opciones"]))
        registro = (nombre_campo, opcion, bloque, campo_aviso, numero, campo_opciones, servicio)
        ctk.CTkButton(fila, text="⚙ Detalles", width=92, height=34, corner_radius=17, font=fuente(12),
                      fg_color=SELECCION, hover_color="#17504A", text_color=ACENTO,
                      command=lambda: DetallesServicio(self, registro)).pack(side="left", padx=(6, 0))
        ctk.CTkButton(fila, text="✕", width=34, height=34, corner_radius=17, font=fuente(13), fg_color="transparent",
                      hover_color="#3A1F1F", text_color=legible("#F97066"), command=lambda: self.quitar_servicio(registro)).pack(
            side="left", padx=(6, 0))
        self.filas.append(registro)
        self.numerar()

    def quitar_servicio(self, registro):
        registro[2].destroy()
        self.filas.remove(registro)
        self.numerar()

    def numerar(self):
        for i, registro in enumerate(self.filas, 1):
            registro[4].configure(text=f"{i}.")

    def guardar(self):
        flujo_por_texto = {v: k for k, v in FLUJOS.items()}
        servicios = []
        for e, o, _, aviso, _, opciones, original in self.filas:
            if not e.get().strip():
                continue
            servicio = {**original, "nombre": e.get().strip(), "flujo": flujo_por_texto[o.get()],
                        "aviso": aviso.get().strip().replace(" ⏎ ", "\n").replace("⏎", "\n"),
                        "opciones": [x.strip() for x in opciones.get().split(",") if x.strip()]}
            if len(servicio["opciones"]) > len(NUMEROS) * 2:
                messagebox.showwarning("Demasiadas opciones", f"\"{servicio['nombre']}\" tiene demasiadas opciones "
                                       "en la segunda lista.", parent=self)
                return
            servicios.append(servicio)
        if not servicios:
            messagebox.showwarning("Faltan servicios", "Añade al menos un servicio al menú.", parent=self)
            return
        menu = dict(self.menu)
        menu["activo"] = bool(self.activo.get())
        menu["usar_encuestas"] = bool(self.encuestas.get())
        menu["servicios"] = servicios
        if menu["usar_encuestas"] and len(servicios) > MAX_OPCIONES_ENCUESTA:
            messagebox.showinfo("Muchos servicios", f"WhatsApp permite máximo {MAX_OPCIONES_ENCUESTA} opciones por encuesta. "
                                "Con más servicios, la lista se enviará escrita con números.", parent=self)
        for clave, caja in self.campos.items():
            menu[clave] = caja.get("1.0", "end").strip()
        menu["palabras_urgencia"] = [p.strip() for p in self.urgencia.get().split(",") if p.strip()]
        if not self.minutos.get().strip().isdigit():
            messagebox.showwarning("Minutos no válidos", "Escriba los minutos solo con números (0 para no preguntar).",
                                   parent=self)
            return
        menu["minutos_cierre"] = int(self.minutos.get().strip())
        try:  # comprueba que las {variables} de los textos sean válidas
            for clave, _, _ in self.TEXTOS:
                menu[clave].format(saludo="", nombre="", negocio="", servicio="", mascota="", ayuda="", opcion="",
                                   fecha="", hora="", dia="", duracion="")
        except (KeyError, IndexError, ValueError) as e:
            messagebox.showerror("Texto no válido", f"Hay una {{variable}} que no existe en los textos: {e}\n"
                                 "Solo se pueden usar {saludo}, {nombre}, {negocio}, {servicio}, {mascota}, {opcion}, "
                                 "{fecha}, {hora}, {dia}, {duracion} y {ayuda}.",
                                 parent=self)
            return
        self.menu = menu
        self.al_guardar(json.loads(json.dumps(menu)))
        self.aviso.configure(text="✓ Guardado  " + ("(menú ACTIVO)" if menu["activo"] else "(menú desactivado)"))


class DetallesServicio(ctk.CTkToplevel):
    """Detalles de un servicio: si solo pide la cédula y, por opción de la segunda lista, indicaciones, imagen y pregunta."""

    def __init__(self, editor: "EditorMenu", registro: tuple):
        super().__init__(editor, fg_color=FONDO)
        self.servicio = registro[6]  # se modifica en el sitio; se guarda al pulsar Guardar en el editor del menú
        nombre = registro[0].get().strip() or "Servicio"
        self.opciones = [x.strip() for x in registro[5].get().split(",") if x.strip()]
        self.title(f"Detalles · {nombre}")
        self.geometry("720x680")
        self.transient(editor)
        self.after(100, self.lift)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        cuerpo = ctk.CTkScrollableFrame(self, fg_color=FONDO, scrollbar_button_color=BORDE)
        cuerpo.grid(row=0, column=0, sticky="nsew")
        estilo = dict(height=36, corner_radius=10, border_width=1, border_color=BORDE, fg_color=PANEL, font=fuente(13))

        def titulo(texto: str, ayuda: str = ""):
            ctk.CTkLabel(cuerpo, text=texto, font=fuente(14, "bold"), text_color=TEXTO, anchor="w").pack(
                fill="x", padx=20, pady=(16, 2))
            if ayuda:
                ctk.CTkLabel(cuerpo, text=ayuda, font=fuente(12), text_color=TEXTO_SUAVE, anchor="w", justify="left",
                             wraplength=640).pack(fill="x", padx=20)

        titulo("Paciente")
        self.solo_cedula = ctk.BooleanVar(value=bool(self.servicio.get("solo_cedula")))
        ctk.CTkCheckBox(cuerpo, text="Ya es paciente: pedir solo la cédula del propietario y el nombre de la mascota\n"
                                     "(no preguntar si tiene historia clínica; p. ej. Revisión de consulta)",
                        variable=self.solo_cedula, font=fuente(12), text_color=TEXTO, fg_color=RELLENO,
                        hover_color=RELLENO_HOVER, border_color=ACENTO).pack(fill="x", padx=20, pady=(6, 0))
        self.particular = ctk.BooleanVar(value=bool(self.servicio.get("preguntar_particular")))
        ctk.CTkCheckBox(cuerpo, text="Preguntar primero si es particular (exámenes, lecturas, ecografías)\n"
                                     "Particular: llega aquí como burbuja · No particular: va a la app de los doctores",
                        variable=self.particular, font=fuente(12), text_color=TEXTO, fg_color=RELLENO,
                        hover_color=RELLENO_HOVER, border_color=ACENTO).pack(fill="x", padx=20, pady=(8, 0))
        self.control = ctk.BooleanVar(value=bool(self.servicio.get("preguntar_control")))
        ctk.CTkCheckBox(cuerpo, text="Después de la opción, preguntar si es primera vez o revisión de control\n"
                                     "(revisión de control: solo cédula y nombre de la mascota; p. ej. especialistas)",
                        variable=self.control, font=fuente(12), text_color=TEXTO, fg_color=RELLENO,
                        hover_color=RELLENO_HOVER, border_color=ACENTO).pack(fill="x", padx=20, pady=(8, 0))

        titulo("Preguntas propias",
               "Solo para servicios con la acción \"Hacer preguntas propias\" (p. ej. Resultados de exámenes). "
               "Una por línea: pregunta | nombre del dato en el resumen.")
        self.propias = ctk.CTkTextbox(cuerpo, height=90, corner_radius=10, border_width=1, border_color=BORDE,
                                      fg_color=PANEL, text_color=TEXTO, font=fuente(13), wrap="none")
        self.propias.pack(fill="x", padx=20, pady=(6, 0))
        self.propias.insert("1.0", "\n".join(f"{p['pregunta']} | {p.get('etiqueta', '')}".replace("\n", " ⏎ ")
                                             for p in self.servicio.get("preguntas", [])))

        titulo("Segunda lista", "Pregunta que se hace al cliente y nombre del dato en el resumen para el personal.")
        self.pregunta = ctk.CTkEntry(cuerpo, placeholder_text=f"¿Qué opción de {nombre} necesita?", **estilo)
        self.pregunta.pack(fill="x", padx=20, pady=(6, 4))
        self.pregunta.insert(0, self.servicio.get("pregunta_opciones", ""))
        self.etiqueta = ctk.CTkEntry(cuerpo, placeholder_text="Nombre del dato, p. ej. Especialidad", **estilo)
        self.etiqueta.pack(fill="x", padx=20)
        self.etiqueta.insert(0, self.servicio.get("etiqueta_opciones", ""))

        titulo("Qué se envía según la opción elegida",
               "Indicaciones (texto) y una imagen opcional, p. ej. el esquema de vacunación o los requisitos del viaje.")
        if not self.opciones:
            ctk.CTkLabel(cuerpo, text="Este servicio no tiene segunda lista. Escríbala en el campo \"Segunda lista\" "
                                      "del menú (separada por comas) y vuelva a abrir esta ventana.",
                         font=fuente(12), text_color=legible("#FDB022"), wraplength=640, justify="left").pack(fill="x", padx=20, pady=6)
        detalles = self.servicio.get("detalles", {})
        self.campos: dict[str, tuple[ctk.CTkTextbox, ctk.CTkEntry, ctk.CTkEntry, dict]] = {}
        for opcion in self.opciones:
            datos = dict(detalles.get(opcion, {}))
            tarjeta = ctk.CTkFrame(cuerpo, fg_color=PANEL, corner_radius=14, border_width=1, border_color=BORDE)
            tarjeta.pack(fill="x", padx=20, pady=6)
            ctk.CTkLabel(tarjeta, text=opcion, font=fuente(13, "bold"), text_color=ACENTO, anchor="w").pack(
                fill="x", padx=14, pady=(10, 4))
            caja = ctk.CTkTextbox(tarjeta, height=70, corner_radius=10, border_width=1, border_color=BORDE,
                                  fg_color=FONDO, text_color=TEXTO, font=fuente(13), wrap="word")
            caja.pack(fill="x", padx=14)
            caja.insert("1.0", datos.get("indicaciones", ""))
            pregunta = ctk.CTkEntry(tarjeta, placeholder_text="Pregunta solo para esta opción (opcional), "
                                    "p. ej. ¿Cuál examen necesita?", **estilo)
            pregunta.pack(fill="x", padx=14, pady=(6, 0))
            pregunta.insert(0, datos.get("pregunta", ""))
            etiqueta_pregunta = ctk.CTkEntry(tarjeta, placeholder_text="Nombre de esa respuesta, p. ej. Examen solicitado",
                                             **estilo)
            etiqueta_pregunta.pack(fill="x", padx=14, pady=(6, 0))
            etiqueta_pregunta.insert(0, datos.get("etiqueta", ""))
            fila = ctk.CTkFrame(tarjeta, fg_color="transparent")
            fila.pack(fill="x", padx=14, pady=(6, 10))
            etiqueta_imagen = ctk.CTkLabel(fila, text="", font=fuente(12), text_color=TEXTO_SUAVE, anchor="w")
            etiqueta_imagen.pack(side="left", fill="x", expand=True)
            ctk.CTkButton(fila, text="Quitar", width=70, height=30, corner_radius=15, font=fuente(12),
                          fg_color="transparent", hover_color="#3A1F1F", text_color=legible("#F97066"), border_width=1,
                          border_color="#7A2E2A",
                          command=lambda d=datos, e=etiqueta_imagen: self.quitar_imagen(d, e)).pack(side="right")
            ctk.CTkButton(fila, text="🖼️ Elegir imagen…", width=140, height=30, corner_radius=15, font=fuente(12, "bold"),
                          fg_color=SELECCION, hover_color="#17504A", text_color=ACENTO,
                          command=lambda d=datos, e=etiqueta_imagen: self.elegir_imagen(d, e)).pack(side="right", padx=6)
            self.mostrar_imagen(datos, etiqueta_imagen)
            self.campos[opcion] = (caja, pregunta, etiqueta_pregunta, datos)

        titulo("Pregunta adicional (opcional)",
               "Se hace después de elegir la opción, p. ej. \"¿Qué día tiene programado el viaje?\". "
               "La respuesta aparece en el resumen con el nombre que indique.")
        self.adicional = ctk.CTkTextbox(cuerpo, height=56, corner_radius=10, border_width=1, border_color=BORDE,
                                        fg_color=PANEL, text_color=TEXTO, font=fuente(13), wrap="word")
        self.adicional.pack(fill="x", padx=20, pady=(6, 4))
        self.adicional.insert("1.0", self.servicio.get("pregunta_adicional", ""))
        self.etiqueta_adicional = ctk.CTkEntry(cuerpo, placeholder_text="Nombre del dato, p. ej. Fecha de viaje", **estilo)
        self.etiqueta_adicional.pack(fill="x", padx=20, pady=(0, 16))
        self.etiqueta_adicional.insert(0, self.servicio.get("etiqueta_adicional", ""))

        pie = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0)
        pie.grid(row=1, column=0, sticky="ew")
        ctk.CTkLabel(pie, text="Después pulse Guardar en la ventana del menú.", font=fuente(12),
                     text_color=TEXTO_SUAVE).pack(side="left", padx=20, pady=12)
        ctk.CTkButton(pie, text="Aplicar", width=110, height=36, corner_radius=18, font=fuente(13, "bold"),
                      fg_color=RELLENO, hover_color=RELLENO_HOVER, command=self.aplicar).pack(side="right", padx=20)

    @staticmethod
    def mostrar_imagen(datos: dict, etiqueta: ctk.CTkLabel):
        ruta = datos.get("imagen", "")
        if not ruta:
            etiqueta.configure(text="Sin imagen", text_color=TEXTO_SUAVE)
        elif Imagen(ruta).archivo.exists():
            etiqueta.configure(text=f"🖼️ {Path(ruta).name}", text_color=TEXTO)
        else:
            etiqueta.configure(text=f"⚠️ Falta el archivo {Path(ruta).name}", text_color=legible("#FDB022"))

    def elegir_imagen(self, datos: dict, etiqueta: ctk.CTkLabel):
        origen = filedialog.askopenfilename(parent=self, title="Elegir imagen",
                                            filetypes=[("Imágenes", "*.jpg *.jpeg *.png *.webp"), ("Todos", "*.*")])
        if not origen:
            return
        destino = CARPETA / "imagenes" / Path(origen).name
        destino.parent.mkdir(exist_ok=True)
        if Path(origen).resolve() != destino.resolve():
            shutil.copyfile(origen, destino)  # copia dentro del asistente, por si se mueve o borra el original
        datos["imagen"] = f"imagenes/{destino.name}"
        self.mostrar_imagen(datos, etiqueta)

    def quitar_imagen(self, datos: dict, etiqueta: ctk.CTkLabel):
        datos.pop("imagen", None)
        self.mostrar_imagen(datos, etiqueta)

    def aplicar(self):
        self.servicio["pregunta_opciones"] = self.pregunta.get().strip()
        self.servicio["etiqueta_opciones"] = self.etiqueta.get().strip()
        detalles = {}
        for opcion, (caja, pregunta, etiqueta, datos) in self.campos.items():
            datos["indicaciones"] = caja.get("1.0", "end").strip()
            datos["pregunta"] = pregunta.get().strip()
            datos["etiqueta"] = etiqueta.get().strip()
            detalles[opcion] = {k: v for k, v in datos.items() if v}
        self.servicio["solo_cedula"] = bool(self.solo_cedula.get())
        self.servicio["preguntar_control"] = bool(self.control.get())
        self.servicio["preguntar_particular"] = bool(self.particular.get())
        preguntas = []
        for linea in self.propias.get("1.0", "end").splitlines():
            pregunta, _, etiqueta = linea.partition("|")
            if pregunta.strip():
                preguntas.append({"pregunta": pregunta.strip().replace(" ⏎ ", "\n").replace("⏎", "\n"),
                                  "etiqueta": etiqueta.strip() or pregunta.strip()[:30]})
        self.servicio["preguntas"] = preguntas
        self.servicio["detalles"] = detalles
        self.servicio["pregunta_adicional"] = self.adicional.get("1.0", "end").strip()
        self.servicio["etiqueta_adicional"] = self.etiqueta_adicional.get().strip()
        self.destroy()


def una_sola_instancia() -> bool:
    """Evita abrir dos copias a la vez: ambas usarían la misma sesión de WhatsApp."""
    import socket

    global _candado
    _candado = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _candado.bind(("127.0.0.1", 47613))
        return True
    except OSError:
        return False


def main():
    if "--comprobar" in sys.argv:  # para probar el instalador: confirma que todo carga, sin abrir WhatsApp
        import magic
        from neonize._binder import gocode  # noqa: F401 - carga la librería de WhatsApp (.dll)
        (CARPETA / "comprobacion.txt").write_text(f"ok {magic.from_buffer(b'%PDF-1.4')}", encoding="utf-8")
        return
    raiz = ctk.CTk()
    icono = CARPETA / "icono.ico"
    if icono.exists():  # customtkinter pone su propio ícono al iniciar: se reemplaza justo después
        raiz.after(300, lambda: raiz.iconbitmap(str(icono)))
    if not una_sola_instancia():
        raiz.withdraw()
        messagebox.showinfo("Asistente WhatsApp", "El asistente ya está abierto.")
        return
    global GEMINI_API_KEY
    if not GEMINI_API_KEY or GEMINI_API_KEY == "pega_aqui_tu_clave":
        # Sin clave (p. ej. no se escribió en el instalador): se pide aquí y se guarda en .env.
        raiz.withdraw()
        clave = ctk.CTkInputDialog(
            title="Clave de Google Gemini",
            text="Pegue la clave API de Gemini para empezar.\n\nSi no tiene una, créela gratis en\n"
                 "https://aistudio.google.com/apikey").get_input()
        if not clave or not clave.strip():
            messagebox.showerror("Falta la clave de Gemini", "El asistente necesita la clave para funcionar. "
                                 "Vuelva a abrirlo cuando la tenga.")
            return
        GEMINI_API_KEY = clave.strip()
        guardar_en_env("GEMINI_API_KEY", GEMINI_API_KEY)
        raiz.deiconify()
    app = App(raiz)
    raiz.mainloop()
    # neonize deja su conexión en un hilo que no termina solo: sin esto el proceso queda vivo en segundo
    # plano y al abrir de nuevo el asistente diría que "ya está abierto".
    app.guardar_chats_ahora()  # por si quedó un guardado pendiente
    app.recepcion.guardar_ahora()
    app.puente.detener()
    logging.shutdown()
    os._exit(0)


if __name__ == "__main__":
    main()
