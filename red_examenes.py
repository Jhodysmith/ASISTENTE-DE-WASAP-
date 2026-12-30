"""Exámenes pendientes compartidos por la red Wi-Fi de la clínica, sin internet ni base de datos.

El asistente principal guarda la lista en su propio PC (como la agenda) y la ofrece en la red local. La app de
los doctores lo encuentra sola en la misma red con el código de conexión y se queda escuchando: cada cambio
(examen nuevo, examen leído) le llega al instante.

- Descubrir: la app de los doctores pregunta por difusión UDP "¿quién tiene este código?" y el asistente responde.
- API HTTP (siempre con el código en la cabecera X-Codigo):
    GET  /api/hola              comprueba el código
    GET  /api/estado?desde=N   espera hasta 25 s a que haya algo nuevo y devuelve la lista
    POST /api/examenes          registra un examen
    POST /api/leido             marca un examen como leído
    POST /api/borrar            quita un examen
- GET / sirve la versión para celular (página web), para abrirla desde el navegador del celular en el mismo Wi-Fi.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PUERTO = int(os.environ.get("EXAMENES_PUERTO", "47820"))  # HTTP (si está ocupado se prueban los siguientes)
PUERTO_DESCUBRIR = int(os.environ.get("EXAMENES_PUERTO_UDP", "47821"))
PREGUNTA, RESPUESTA = b"VETEXAMENES?", b"VETEXAMENES!"

ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sin 0/O ni 1/I/L, que se confunden al dictarlos
TIPOS_EXAMEN = ["Prequirúrgico", "Coprológico", "Ecografía", "Hemograma", "Química sanguínea", "Citología",
                "Patología", "Otro"]
LARGOS = ("citolog", "patolog", "biops", "histopat")  # resultados que tardan: se recuerdan a los 10 días
EXAMEN_WHATSAPP = "Lectura de resultado"  # solicitudes que llegan del menú de WhatsApp
HORAS_LABORATORIO = 7  # "Aún no lo recoge el laboratorio": se recuerda a las 7 horas (y al día siguiente, prioritario)

# ---- seguridad
MAX_CUERPO = 100_000          # bytes por petición
MAX_EXAMENES = 5000           # tope de la lista (evita que alguien llene el disco)
MAX_CONEXIONES = 120          # conexiones simultáneas en total
MAX_CONEXIONES_IP = 24        # ... y por cada equipo
CODIGOS_ERRADOS = 12          # códigos distintos equivocados que un equipo puede probar ...
VENTANA_ERRORES = 600         # ... en 10 minutos; si los supera queda bloqueado
BLOQUEO = 900                 # 15 minutos
ID_VALIDO = re.compile(r"^[A-Za-z0-9_-]{1,24}$")


def ip_local(ip: str) -> bool:
    """Solo se atienden equipos de la red local (Wi-Fi/cable de la clínica) o de este mismo PC."""
    try:
        d = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if getattr(d, "ipv4_mapped", None):
        d = d.ipv4_mapped
    return d.is_private or d.is_loopback or d.is_link_local


def host_valido(host: str) -> bool:
    """Defensa contra "DNS rebinding" (una página web maliciosa que se hace pasar por el asistente): solo se aceptan
    direcciones IP, localhost o nombres de equipo de la red local, nunca dominios de internet."""
    h = (host or "").strip().lower()
    if h.startswith("["):
        h = h[1:h.find("]")] if "]" in h else h
    elif h.count(":") == 1:
        h = h.split(":")[0]
    if not h:
        return True
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    return h == "localhost" or "." not in h or h.endswith((".local", ".lan", ".home", ".localdomain"))


class Guardia:
    """Frena a quien intente adivinar el código: si un equipo prueba demasiados códigos distintos, queda bloqueado
    un rato. Repetir siempre el mismo código viejo (una app que quedó con el código anterior) no cuenta como ataque."""

    def __init__(self):
        self._candado = threading.Lock()
        self._errores: dict[str, dict[str, float]] = {}
        self._bloqueados: dict[str, float] = {}

    def bloqueado(self, ip: str) -> bool:
        with self._candado:
            hasta = self._bloqueados.get(ip, 0)
            if hasta and hasta < time.time():
                self._bloqueados.pop(ip, None)
                return False
            return bool(hasta)

    def fallo(self, ip: str, codigo: str):
        ahora = time.time()
        with self._candado:
            vistos = self._errores.setdefault(ip, {})
            for c in [c for c, t in vistos.items() if t < ahora - VENTANA_ERRORES]:
                del vistos[c]
            vistos[codigo[:16]] = ahora
            if len(vistos) >= CODIGOS_ERRADOS:
                self._bloqueados[ip] = ahora + BLOQUEO
                vistos.clear()
            if len(self._errores) > 5000:  # (memoria acotada)
                self._errores = {ip: vistos}

    def acierto(self, ip: str):
        with self._candado:
            self._errores.pop(ip, None)


def normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFD", (texto or "").lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


def dias_para_recordar(examen: str) -> int:
    """Ecografías, prequirúrgicos, coprológicos y demás salen en máximo 24 horas: se recuerdan al día siguiente.
    Citologías y patologías tardan más: a los 10 días."""
    return 10 if any(k in normalizar(examen) for k in LARGOS) else 1


def fecha_recordar(examen: str, desde: str | None = None) -> str:
    """Día en que se recuerda la lectura, contado desde el día en que se sube el examen (hoy, si no se indica)."""
    base = date.fromisoformat(desde) if desde else date.today()
    return (base + timedelta(days=dias_para_recordar(examen))).isoformat()


HORA_RECORDAR = 9  # los exámenes programados aparecen a las 9 a. m. del día que les toca


def texto_recordar(iso: str) -> str:
    """'mañana a las 9 a. m.', 'el lunes 04/01/2027 a las 9 a. m.'"""
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    corta = fecha_corta(iso)
    dia = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")[d.weekday()]
    cuando = corta if corta in ("hoy", "mañana") else f"el {dia} {d:%d/%m/%Y}"
    return f"{cuando} a las {HORA_RECORDAR} a. m."


DIAS_MIN, DIAS_MAX = 1, 10  # tiempo que el doctor puede elegir para que se le recuerde la lectura


def dias_validos(valor) -> int | None:
    """Días elegidos a mano (1 a 10), o None si no se eligieron o no son válidos."""
    if isinstance(valor, bool):
        return None
    try:
        n = int(valor)
    except (TypeError, ValueError):
        return None
    return n if DIAS_MIN <= n <= DIAS_MAX else None


def dias_examen(e: dict) -> int:
    """Días para recordar este examen: los elegidos a mano o, si no, los de su tipo."""
    return dias_validos(e.get("dias_recordar")) or dias_para_recordar(e.get("examen", ""))


def nuevo_codigo() -> str:
    c = "".join(secrets.choice(ALFABETO) for _ in range(8))
    return f"{c[:4]}-{c[4:]}"


def limpiar_codigo(codigo: str) -> str:
    """'k7p2 q9xm' → 'K7P2-Q9XM'. Devuelve '' si no tiene la forma de un código."""
    c = "".join(ch for ch in (codigo or "").upper() if ch.isalnum())
    return f"{c[:4]}-{c[4:]}" if len(c) == 8 and all(ch in ALFABETO for ch in c) else ""


def fecha_corta(iso: str) -> str:
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    hoy = date.today()
    if d == hoy:
        return "hoy"
    if d == hoy + timedelta(days=1):
        return "mañana"
    if d == hoy - timedelta(days=1):
        return "ayer"
    return d.strftime("%d/%m")


def nuevo_examen(paciente: str, examen: str, fecha_muestra: str, autor: str, propietario: str = "",
                 nota: str = "", dias_recordar=None, **extra) -> dict:
    """Si se eligen `dias_recordar` (1 a 10), la lectura se recuerda esos días después de registrarlo (hoy);
    si no, según el tipo de examen y la fecha de la muestra."""
    examen = (examen or "").strip()
    datos = {"id": secrets.token_hex(6), "paciente": (paciente or "").strip(), "examen": examen,
             "propietario": (propietario or "").strip(), "nota": (nota or "").strip(), "fecha_muestra": fecha_muestra,
             "recordar": fecha_recordar(examen), "estado": "pendiente", "creado_por": autor,
             "creado": int(time.time() * 1000)}
    datos.update({k: v for k, v in extra.items() if v not in (None, "")})
    dias = dias_validos(dias_recordar)
    if dias:
        datos["dias_recordar"] = dias
        datos["recordar"] = (date.today() + timedelta(days=dias)).isoformat()
    return datos


def ahora_ms() -> int:
    return int(time.time() * 1000)


def sin_recoger(e: dict) -> bool:
    """El laboratorio aún no se ha llevado la muestra."""
    return bool(e.get("sin_recoger")) and e.get("estado") != "leido"


def prioritario(e: dict, hoy: str | None = None) -> bool:
    """Se marcó "aún no lo recoge el laboratorio", pasaron las 7 horas y sigue sin reportarse al otro día."""
    hoy = hoy or date.today().isoformat()
    return sin_recoger(e) and str(e.get("sin_recoger_desde", hoy)) < hoy


def urgente(e: dict) -> bool:
    """Examen marcado como URGENTE: sale de inmediato y de primero, con su propio color."""
    return bool(e.get("urgente")) and e.get("estado") != "leido"


def toca_hoy(e: dict, hoy: str | None = None, ahora: int | None = None) -> bool:
    if e.get("estado") == "leido":
        return False
    if urgente(e) and not sin_recoger(e):
        return True
    if sin_recoger(e):  # a las 7 horas de registrarlo (el mismo día) y desde entonces
        return (ahora or ahora_ms()) >= int(e.get("aviso_laboratorio", 0)) or prioritario(e, hoy)
    hoy = hoy or date.today().isoformat()
    recordar = e.get("recordar", "")
    if recordar < hoy:  # días anteriores sin reportar: no se olvidan, salen siempre
        return True
    if recordar > hoy:
        return False
    # El día que le toca: desde las 9 a. m. (un examen subido a las 9 p. m. sale al otro día a las 9 a. m.).
    # Las solicitudes que llegan por WhatsApp (el cliente está esperando) salen de inmediato.
    if e.get("origen") == "whatsapp":
        return True
    momento = datetime.fromtimestamp((ahora or ahora_ms()) / 1000)
    return momento.date().isoformat() > hoy or momento.hour >= HORA_RECORDAR


def _orden(hoy: str):
    return lambda x: (not urgente(x[1]), not prioritario(x[1], hoy), x[1].get("recordar", ""), x[1].get("creado", 0))


def por_leer_hoy(examenes: dict[str, dict], hoy: str | None = None, ahora: int | None = None) -> list[tuple[str, dict]]:
    """Pendientes cuyo momento ya llegó: primero los prioritarios, luego los más antiguos."""
    hoy = hoy or date.today().isoformat()
    lista = [(k, e) for k, e in examenes.items() if toca_hoy(e, hoy, ahora)]
    return sorted(lista, key=_orden(hoy))


def proximos(examenes: dict[str, dict], hoy: str | None = None, ahora: int | None = None) -> list[tuple[str, dict]]:
    hoy = hoy or date.today().isoformat()
    lista = [(k, e) for k, e in examenes.items() if e.get("estado") != "leido" and not toca_hoy(e, hoy, ahora)]
    return sorted(lista, key=lambda x: (not sin_recoger(x[1]), x[1].get("aviso_laboratorio", 0),
                                        x[1].get("recordar", ""), x[1].get("creado", 0)))


def marcar_sin_recoger(e: dict) -> dict:
    """Aún no lo recoge el laboratorio: aviso a las 7 horas; si sigue así al otro día, sale como prioritario."""
    e.update(sin_recoger=True, sin_recoger_desde=date.today().isoformat(),
             aviso_laboratorio=ahora_ms() + HORAS_LABORATORIO * 3600 * 1000)
    return e


def hora_corta(ms: int) -> str:
    try:
        d = datetime.fromtimestamp(int(ms) / 1000)
    except (TypeError, ValueError, OSError):
        return ""
    texto = d.strftime("%I:%M %p").lstrip("0").replace("AM", "a. m.").replace("PM", "p. m.")
    return texto if d.date() == date.today() else f"{fecha_corta(d.date().isoformat())} {texto}"


HORA_LIMPIEZA = 9  # a las 9 a. m. se borra el historial de leídos del día anterior


def corte_historial(ahora: datetime | None = None) -> int:
    """Momento (ms) desde el que se muestran los leídos: hoy a las 9 a. m. (o ayer, si aún no son las 9)."""
    ahora = ahora or datetime.now()
    corte = ahora.replace(hour=HORA_LIMPIEZA, minute=0, second=0, microsecond=0)
    if ahora < corte:
        corte -= timedelta(days=1)
    return int(corte.timestamp() * 1000)


def leidos(examenes: dict[str, dict], ahora: datetime | None = None) -> list[tuple[str, dict]]:
    corte = corte_historial(ahora)
    lista = [(k, e) for k, e in examenes.items() if e.get("estado") == "leido" and e.get("leido_en", 0) >= corte]
    return sorted(lista, key=lambda x: -x[1].get("leido_en", 0))


def ips_locales() -> list[str]:
    """Direcciones de este PC en la red local (para mostrarlas y para la difusión)."""
    ips, principal = set(), ""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))  # no envía nada: solo elige la interfaz de salida (la del Wi-Fi o cable)
            principal = s.getsockname()[0]
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    otras = sorted(ip for ip in ips - {principal} if not ip.startswith(("127.", "169.254.")))
    return ([principal] if principal and not principal.startswith(("127.", "169.254.")) else []) + otras


# ---------------------------------------------------------------- servidor (asistente principal)

class Servidor:
    """Guarda la lista en `archivo` y la ofrece en la red. `al_cambiar(lista)` se llama (desde otro hilo) en cada
    cambio; la interfaz debe pasarlo a su propio hilo."""

    def __init__(self, codigo: str, archivo: Path, carpeta_web: Path | None = None, negocio: str = "",
                 al_cambiar=None):
        self.codigo = limpiar_codigo(codigo)
        self.archivo, self.carpeta_web, self.negocio, self.al_cambiar = archivo, carpeta_web, negocio, al_cambiar
        self.cond = threading.Condition()
        try:
            self.examenes: dict[str, dict] = json.loads(archivo.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.examenes = {}
        self.version = int(time.time() * 1000)
        self.http: ThreadingHTTPServer | None = None
        self.udp: socket.socket | None = None
        self.puerto = 0
        self.activo = False
        self.guardia = Guardia()

    # ---- arranque
    def iniciar(self):
        servidor = self

        class Manejador(_Manejador):
            dueno = servidor

        for puerto in range(PUERTO, PUERTO + 10):
            try:
                self.http = _ServidorHTTP(("0.0.0.0", puerto), Manejador)
                self.http.guardia = self.guardia
                break
            except OSError:
                continue
        if self.http is None:
            raise OSError("No hay un puerto libre para compartir los exámenes en la red.")
        self.http.daemon_threads = True
        self.puerto = self.http.server_address[1]
        self.activo = True
        threading.Thread(target=self.http.serve_forever, daemon=True, name="examenes-http").start()
        threading.Thread(target=self._responder_descubrir, daemon=True, name="examenes-udp").start()
        self.limpiar_leidos()
        threading.Thread(target=self._limpieza_diaria, daemon=True, name="examenes-limpieza").start()

    def _limpieza_diaria(self):
        while self.activo:
            time.sleep(60)
            if self.activo:
                self.limpiar_leidos()

    def detener(self):
        self.activo = False
        if self.http:
            self.http.shutdown()
            self.http.server_close()
        if self.udp:
            try:
                self.udp.close()
            except OSError:
                pass
        with self.cond:
            self.cond.notify_all()

    def _responder_descubrir(self):
        try:
            s = self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", PUERTO_DESCUBRIR))
            if hasattr(socket, "SIO_UDP_CONNRESET"):
                # Windows: si un doctor ya cerró su búsqueda, la respuesta rebota y la siguiente lectura fallaría.
                s.ioctl(socket.SIO_UDP_CONNRESET, False)
        except OSError:
            return  # sin descubrimiento: los doctores pueden escribir la dirección del PC
        while self.activo:
            try:
                datos, origen = s.recvfrom(256)
            except ConnectionResetError:
                continue
            except OSError:
                if not self.activo:
                    return
                time.sleep(0.5)
                continue
            if not ip_local(origen[0]) or self.guardia.bloqueado(origen[0]) or not datos.startswith(PREGUNTA):
                continue
            if not hmac.compare_digest(datos, PREGUNTA + self.codigo.encode()):
                self.guardia.fallo(origen[0], datos[len(PREGUNTA):].decode(errors="ignore"))
                continue
            try:
                s.sendto(RESPUESTA + str(self.puerto).encode(), origen)
            except OSError:
                pass

    # ---- datos
    def lista(self) -> dict[str, dict]:
        with self.cond:
            return {k: dict(v) for k, v in self.examenes.items()}

    def _cambio(self):
        """(con el candado tomado) Guarda, despierta a los que esperan y avisa a la interfaz."""
        self.version = max(self.version + 1, int(time.time() * 1000))
        try:
            temporal = self.archivo.with_suffix(".tmp")
            temporal.write_text(json.dumps(self.examenes, ensure_ascii=False), encoding="utf-8")
            os.replace(temporal, self.archivo)
        except OSError:
            pass
        self.cond.notify_all()
        if self.al_cambiar:
            copia = {k: dict(v) for k, v in self.examenes.items()}
            threading.Thread(target=self.al_cambiar, args=(copia,), daemon=True).start()

    def agregar(self, examen: dict) -> str:
        with self.cond:
            if examen["id"] not in self.examenes and len(self.examenes) >= MAX_EXAMENES:
                raise OverflowError("La lista de exámenes está llena.")
            if examen["id"] not in self.examenes:  # (un reintento no lo duplica)
                self.examenes[examen["id"]] = examen
                self._cambio()
        return examen["id"]

    def marcar_leido(self, id_examen: str, autor: str) -> bool:
        with self.cond:
            e = self.examenes.get(id_examen)
            if not e or e.get("estado") == "leido":
                return False
            e.update(estado="leido", leido_por=autor, leido_en=int(time.time() * 1000))
            self._cambio()
            return True

    def marcar_recogido(self, id_examen: str, autor: str) -> bool:
        """El laboratorio ya se llevó la muestra: desde hoy cuenta el tiempo normal del resultado."""
        with self.cond:
            e = self.examenes.get(id_examen)
            if not e or not e.get("sin_recoger"):
                return False
            hoy = date.today().isoformat()
            e.update(sin_recoger=False, recogido_por=autor, recogido_en=ahora_ms(),
                     recordar=(date.today() + timedelta(days=dias_examen(e))).isoformat())
            self._cambio()
            return True

    def marcar_sin_recoger(self, id_examen: str, autor: str) -> bool:
        """El laboratorio aún no se lleva la muestra: se recuerda en 7 horas; al otro día sale como prioritario."""
        with self.cond:
            e = self.examenes.get(id_examen)
            if not e or e.get("estado") == "leido":
                return False
            marcar_sin_recoger(e)
            e["sin_recoger_por"] = autor
            self._cambio()
            return True

    def borrar(self, id_examen: str):
        with self.cond:
            if self.examenes.pop(id_examen, None) is not None:
                self._cambio()

    def limpiar_leidos(self, ahora: datetime | None = None):
        """Todos los días a las 9 a. m. se borra el historial de leídos: cada día empieza limpio."""
        limite = corte_historial(ahora)
        with self.cond:
            viejos = [k for k, e in self.examenes.items() if e.get("estado") == "leido" and e.get("leido_en", 0) < limite]
            for k in viejos:
                del self.examenes[k]
            if viejos:
                self._cambio()

    def esperar_cambio(self, desde: int, segundos: float = 25) -> tuple[int, dict]:
        with self.cond:
            self.cond.wait_for(lambda: self.version > desde or not self.activo, timeout=segundos)
            return self.version, {k: dict(v) for k, v in self.examenes.items()}


class _ServidorHTTP(ThreadingHTTPServer):
    """Atiende cada conexión en su hilo, con topes para que nadie pueda saturar el asistente."""
    guardia: Guardia
    request_queue_size = 64

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._cupo = threading.Semaphore(MAX_CONEXIONES)
        self._por_ip: dict[str, int] = {}
        self._candado_ip = threading.Lock()

    def verify_request(self, request, client_address):
        ip = client_address[0]
        if not ip_local(ip):  # (los bloqueados sí entran: reciben el aviso "espere 15 minutos")
            return False
        with self._candado_ip:
            if self._por_ip.get(ip, 0) >= MAX_CONEXIONES_IP:
                return False
        if not self._cupo.acquire(blocking=False):
            return False
        with self._candado_ip:
            self._por_ip[ip] = self._por_ip.get(ip, 0) + 1
        return True

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._candado_ip:
                n = self._por_ip.get(client_address[0], 1) - 1
                if n > 0:
                    self._por_ip[client_address[0]] = n
                else:
                    self._por_ip.pop(client_address[0], None)
            self._cupo.release()

    def handle_error(self, request, client_address):
        """Un celular que cierra la página a mitad de la espera no es un error: no se llena el registro."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class _Manejador(BaseHTTPRequestHandler):
    dueno: Servidor
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "AsistenteVet", ""  # no se revela qué programa ni qué versión de Python responde
    timeout = 60  # una conexión que no envía nada se cierra (la espera larga de /api/estado dura 25 s)
    SEGURIDAD = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
                 "Cross-Origin-Resource-Policy": "same-origin",
                 "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                                            "img-src 'self' data:; connect-src 'self'; manifest-src 'self'; "
                                            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"}
    TIPOS = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
             ".png": "image/png", ".webmanifest": "application/manifest+json", ".css": "text/css"}

    def log_message(self, *_a):
        pass

    def _responder(self, codigo: int, datos=None, cuerpo: bytes | None = None, tipo: str = "application/json"):
        if cuerpo is None:
            cuerpo = json.dumps(datos, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        for nombre, valor in self.SEGURIDAD.items():
            self.send_header(nombre, valor)
        self.end_headers()
        self.wfile.write(cuerpo)

    def _host_valido(self) -> bool:
        if host_valido(self.headers.get("Host", "")):
            return True
        self._responder(421, {"error": "Dirección no permitida"})
        return False

    def _autorizado(self) -> bool:
        """El código va solo en la cabecera X-Codigo (nunca en la dirección, que queda en historiales)."""
        ip = self.client_address[0]
        guardia = self.dueno.guardia
        if guardia.bloqueado(ip):
            self.close_connection = True
            self._responder(429, {"error": "Demasiados intentos con códigos equivocados. Espere 15 minutos."})
            return False
        recibido = limpiar_codigo(self.headers.get("X-Codigo", ""))
        if recibido and hmac.compare_digest(recibido, self.dueno.codigo):
            guardia.acierto(ip)
            return True
        guardia.fallo(ip, self.headers.get("X-Codigo", "") or "-")
        self._responder(403, {"error": "Código incorrecto"})
        return False

    def _cuerpo(self) -> dict | None:
        """Cuerpo JSON de la petición, o None (ya respondido con el error) si no es válido o es demasiado grande."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > MAX_CUERPO or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._responder(413 if n > MAX_CUERPO else 400, {"error": "Petición no válida"})
            return None
        try:
            datos = json.loads(self.rfile.read(n) or b"{}")
            return datos if isinstance(datos, dict) else {}
        except ValueError:
            return {}

    def do_GET(self):
        if not self._host_valido():
            return
        ruta = urllib.parse.urlparse(self.path)
        if ruta.path == "/api/hola":
            if self._autorizado():
                self._responder(200, {"negocio": self.dueno.negocio})
            return
        if ruta.path == "/api/estado":
            if not self._autorizado():
                return
            try:
                desde = int((urllib.parse.parse_qs(ruta.query).get("desde") or ["0"])[0])
            except ValueError:
                desde = 0
            version, lista = self.dueno.esperar_cambio(desde)
            self._responder(200, {"version": version, "examenes": lista, "negocio": self.dueno.negocio})
            return
        # Versión para celular (archivos de la página web)
        carpeta = self.dueno.carpeta_web
        nombre = ruta.path.lstrip("/") or "index.html"
        valido = re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", nombre) and ".." not in nombre
        archivo = (carpeta / nombre).resolve() if carpeta and valido else None
        if not archivo or carpeta.resolve() not in archivo.parents or not archivo.is_file() \
                or archivo.suffix not in self.TIPOS:
            self._responder(404, {"error": "No existe"})
            return
        self._responder(200, cuerpo=archivo.read_bytes(),
                        tipo=self.TIPOS.get(archivo.suffix, "application/octet-stream"))

    def do_POST(self):
        if not self._host_valido():
            return
        ruta = urllib.parse.urlparse(self.path).path
        if not self._autorizado():
            return
        d = self._cuerpo()
        if d is None:
            return
        autor = str(d.get("autor") or "Doctor")[:60]
        id_examen = str(d.get("id") or "")
        if id_examen and not ID_VALIDO.match(id_examen):
            self._responder(400, {"error": "Identificador no válido"})
            return
        if ruta == "/api/examenes":
            paciente, examen = str(d.get("paciente", "")).strip(), str(d.get("examen", "")).strip()
            try:
                fecha = date.fromisoformat(str(d.get("fecha_muestra") or date.today().isoformat())).isoformat()
            except ValueError:
                fecha = date.today().isoformat()
            if not paciente or not examen:
                self._responder(400, {"error": "Faltan el paciente o el examen"})
                return
            e = nuevo_examen(paciente[:80], examen[:80], fecha, autor, str(d.get("propietario", ""))[:80],
                             str(d.get("nota", ""))[:300], dias_recordar=dias_validos(d.get("dias_recordar")))
            if id_examen:
                e["id"] = id_examen
            if d.get("sin_recoger") is True:
                marcar_sin_recoger(e)
            if d.get("urgente") is True:
                e["urgente"] = True
            try:
                self._responder(200, {"id": self.dueno.agregar(e)})
            except OverflowError as error:
                self._responder(507, {"error": str(error)})
        elif ruta == "/api/leido":
            self._responder(200, {"ok": self.dueno.marcar_leido(id_examen, autor)})
        elif ruta == "/api/sin_recoger":
            self._responder(200, {"ok": self.dueno.marcar_sin_recoger(id_examen, autor)})
        elif ruta == "/api/recogido":
            self._responder(200, {"ok": self.dueno.marcar_recogido(id_examen, autor)})
        elif ruta == "/api/borrar":
            self.dueno.borrar(id_examen)
            self._responder(200, {"ok": True})
        else:
            self._responder(404, {"error": "No existe"})


# ---------------------------------------------------------------- cliente (app de los doctores)

class ErrorRed(Exception):
    pass


def descubrir(codigo: str, espera: float = 2.5) -> str:
    """Busca el asistente en la red con ese código. Devuelve 'ip:puerto' o ''."""
    codigo = limpiar_codigo(codigo)
    if not codigo:
        return ""
    destinos = {"255.255.255.255"}
    for ip in ips_locales():
        partes = ip.split(".")
        destinos.add(".".join(partes[:3] + ["255"]))  # la mayoría de redes Wi-Fi son /24
    destinos.add("127.0.0.1")  # (el asistente en este mismo PC)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.3)
        fin = time.time() + espera
        siguiente = 0.0
        while time.time() < fin:
            if time.time() >= siguiente:  # se repite la pregunta por si se perdió un paquete
                for destino in destinos:
                    try:
                        s.sendto(PREGUNTA + codigo.encode(), (destino, PUERTO_DESCUBRIR))
                    except OSError:
                        pass
                siguiente = time.time() + 0.8
            try:
                datos, (ip, _p) = s.recvfrom(64)
            except (socket.timeout, OSError):
                continue
            if datos.startswith(RESPUESTA):
                return f"{ip}:{datos[len(RESPUESTA):].decode(errors='ignore')}"
    # Si el firewall de Windows o el router bloquean la difusión, se recorre la red (conexiones normales, que
    # siempre están permitidas) buscando el asistente con ese código.
    return buscar_en_la_red(codigo)


def buscar_en_la_red(codigo: str, puertos: tuple[int, ...] | None = None) -> str:
    """Prueba cada equipo de la red local (/24) en el puerto del asistente. Devuelve 'ip:puerto' o ''."""
    from concurrent.futures import ThreadPoolExecutor

    puertos = puertos or (PUERTO, PUERTO + 1)
    redes = {ip.rsplit(".", 1)[0] for ip in ips_locales()}
    candidatos = [(f"{red}.{n}", p) for red in redes for n in range(1, 255) for p in puertos]

    def abierto(destino):
        try:
            with socket.create_connection(destino, timeout=0.6):
                return destino
        except OSError:
            return None

    if not candidatos:
        return ""
    with ThreadPoolExecutor(max_workers=128) as hilos:
        abiertos = [d for d in hilos.map(abierto, candidatos) if d]
    for ip, puerto in abiertos:
        try:
            Cliente(f"{ip}:{puerto}", codigo).hola(espera=3)
            return f"{ip}:{puerto}"
        except ErrorRed:
            continue
    return ""


def normalizar_direccion(direccion: str) -> str:
    d = (direccion or "").strip().removeprefix("http://").rstrip("/")
    if not d:
        return ""
    return d if ":" in d else f"{d}:{PUERTO}"


class Cliente:
    def __init__(self, direccion: str, codigo: str):
        self.direccion = normalizar_direccion(direccion)
        self.codigo = limpiar_codigo(codigo)

    def _pedir(self, metodo: str, ruta: str, datos=None, espera: float = 8):
        cuerpo = None if datos is None else json.dumps(datos, ensure_ascii=False).encode("utf-8")
        pedido = urllib.request.Request(f"http://{self.direccion}{ruta}", data=cuerpo, method=metodo,
                                        headers={"Content-Type": "application/json", "X-Codigo": self.codigo})
        try:
            with urllib.request.urlopen(pedido, timeout=espera) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raise ErrorRed("El código no coincide con el del asistente." if e.code == 403
                           else "Demasiados intentos con códigos equivocados: espere 15 minutos." if e.code == 429
                           else f"El asistente respondió con un error ({e.code}).") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ErrorRed("No se encuentra el asistente en la red (¿está encendido y en el mismo Wi-Fi?).") from e

    def hola(self, espera: float = 4) -> dict:
        """Comprueba que el asistente responde y que el código es el suyo."""
        return self._pedir("GET", "/api/hola", espera=espera)

    def estado(self, desde: int = 0, espera: float = 35) -> dict:
        return self._pedir("GET", f"/api/estado?desde={desde}", espera=espera)

    def agregar(self, paciente, examen, fecha_muestra, autor, propietario="", nota="", id_examen=None,
                sin_recoger=False, urgente=False, dias_recordar=None):
        return self._pedir("POST", "/api/examenes", {"paciente": paciente, "examen": examen, "fecha_muestra": fecha_muestra,
                                                     "autor": autor, "propietario": propietario, "nota": nota,
                                                     "id": id_examen, "sin_recoger": bool(sin_recoger),
                                                     "urgente": bool(urgente),
                                                     "dias_recordar": dias_validos(dias_recordar)})

    def marcar_recogido(self, id_examen: str, autor: str):
        return self._pedir("POST", "/api/recogido", {"id": id_examen, "autor": autor})

    def marcar_leido(self, id_examen: str, autor: str):
        return self._pedir("POST", "/api/leido", {"id": id_examen, "autor": autor})

    def marcar_sin_recoger(self, id_examen: str, autor: str):
        return self._pedir("POST", "/api/sin_recoger", {"id": id_examen, "autor": autor})

    def borrar(self, id_examen: str, autor: str):
        return self._pedir("POST", "/api/borrar", {"id": id_examen, "autor": autor})


class Vigia:
    """Se queda escuchando al asistente (espera larga): cada cambio llega al instante. Si se pierde la conexión
    (el PC se apagó, cambió de dirección en el Wi-Fi), lo vuelve a buscar con el código."""

    def __init__(self, codigo: str, direccion: str, al_cambiar, al_estado=None, al_direccion=None):
        self.codigo, self.direccion = limpiar_codigo(codigo), normalizar_direccion(direccion)
        self.al_cambiar, self.al_estado, self.al_direccion = al_cambiar, al_estado, al_direccion
        self.version = 0
        self.activo = True
        self._despertar = threading.Event()
        threading.Thread(target=self._bucle, daemon=True, name="vigia-examenes").start()

    def ahora(self):
        self.version = 0
        self._despertar.set()

    def detener(self):
        self.activo = False
        self._despertar.set()

    def cliente(self) -> Cliente:
        return Cliente(self.direccion, self.codigo)

    def _bucle(self):
        fallos = 0
        while self.activo:
            if not self.direccion or fallos >= 2:
                encontrada = descubrir(self.codigo)
                if encontrada:
                    if encontrada != self.direccion and self.al_direccion:
                        self.al_direccion(encontrada)
                    self.direccion, fallos = encontrada, 0
            if self.direccion:
                try:
                    r = Cliente(self.direccion, self.codigo).estado(self.version, espera=35)
                    fallos = 0
                    if self.al_estado:
                        self.al_estado(True, "")
                    if r["version"] != self.version:
                        self.version = r["version"]
                        self.al_cambiar(r.get("examenes") or {})
                    continue  # enseguida vuelve a esperar el siguiente cambio
                except ErrorRed as e:
                    fallos += 1
                    if self.al_estado:
                        self.al_estado(False, str(e))
                except Exception as e:  # noqa: BLE001 - el hilo nunca debe morir
                    fallos += 1
                    if self.al_estado:
                        self.al_estado(False, str(e) or e.__class__.__name__)
            elif self.al_estado:
                self.al_estado(False, "Buscando el asistente en la red Wi-Fi…")
            self._despertar.wait(4 if fallos < 5 else 15)
            self._despertar.clear()
