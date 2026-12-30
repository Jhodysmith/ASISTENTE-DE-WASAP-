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

import json
import os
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


def normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFD", (texto or "").lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


def dias_para_recordar(examen: str) -> int:
    """Ecografías, prequirúrgicos, coprológicos y demás salen en máximo 24 horas: se recuerdan al día siguiente.
    Citologías y patologías tardan más: a los 10 días."""
    return 10 if any(k in normalizar(examen) for k in LARGOS) else 1


def fecha_recordar(examen: str, fecha_muestra: str) -> str:
    return (date.fromisoformat(fecha_muestra) + timedelta(days=dias_para_recordar(examen))).isoformat()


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
                 nota: str = "", **extra) -> dict:
    examen = (examen or "").strip()
    datos = {"id": secrets.token_hex(6), "paciente": (paciente or "").strip(), "examen": examen,
             "propietario": (propietario or "").strip(), "nota": (nota or "").strip(), "fecha_muestra": fecha_muestra,
             "recordar": fecha_recordar(examen, fecha_muestra), "estado": "pendiente", "creado_por": autor,
             "creado": int(time.time() * 1000)}
    datos.update({k: v for k, v in extra.items() if v not in (None, "")})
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
    return e.get("recordar", "") <= (hoy or date.today().isoformat())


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

    # ---- arranque
    def iniciar(self):
        servidor = self

        class Manejador(_Manejador):
            dueno = servidor

        for puerto in range(PUERTO, PUERTO + 10):
            try:
                self.http = _ServidorHTTP(("0.0.0.0", puerto), Manejador)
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
            if datos == PREGUNTA + self.codigo.encode():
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
                     recordar=fecha_recordar(e.get("examen", ""), hoy))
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
    def handle_error(self, request, client_address):
        """Un celular que cierra la página a mitad de la espera no es un error: no se llena el registro."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class _Manejador(BaseHTTPRequestHandler):
    dueno: Servidor
    protocol_version = "HTTP/1.1"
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
        self.end_headers()
        self.wfile.write(cuerpo)

    def _autorizado(self) -> bool:
        consulta = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        codigo = self.headers.get("X-Codigo") or (consulta.get("codigo") or [""])[0]
        if limpiar_codigo(codigo) == self.dueno.codigo:
            return True
        self._responder(403, {"error": "Código incorrecto"})
        return False

    def _cuerpo(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            datos = json.loads(self.rfile.read(min(n, 100_000)) or b"{}")
            return datos if isinstance(datos, dict) else {}
        except ValueError:
            return {}

    def do_GET(self):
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
        archivo = (carpeta / nombre).resolve() if carpeta else None
        if not archivo or carpeta.resolve() not in archivo.parents or not archivo.is_file():
            self._responder(404, {"error": "No existe"})
            return
        self._responder(200, cuerpo=archivo.read_bytes(),
                        tipo=self.TIPOS.get(archivo.suffix, "application/octet-stream"))

    def do_POST(self):
        ruta = urllib.parse.urlparse(self.path).path
        if not self._autorizado():
            return
        d = self._cuerpo()
        autor = str(d.get("autor") or "Doctor")[:60]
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
                             str(d.get("nota", ""))[:300])
            if d.get("id"):
                e["id"] = str(d["id"])[:24]
            if d.get("sin_recoger"):
                marcar_sin_recoger(e)
            if d.get("urgente"):
                e["urgente"] = True
            self._responder(200, {"id": self.dueno.agregar(e)})
        elif ruta == "/api/leido":
            self._responder(200, {"ok": self.dueno.marcar_leido(str(d.get("id", "")), autor)})
        elif ruta == "/api/sin_recoger":
            self._responder(200, {"ok": self.dueno.marcar_sin_recoger(str(d.get("id", "")), autor)})
        elif ruta == "/api/recogido":
            self._responder(200, {"ok": self.dueno.marcar_recogido(str(d.get("id", "")), autor)})
        elif ruta == "/api/borrar":
            self.dueno.borrar(str(d.get("id", "")))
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
                           else f"El asistente respondió con un error ({e.code}).") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ErrorRed("No se encuentra el asistente en la red (¿está encendido y en el mismo Wi-Fi?).") from e

    def hola(self, espera: float = 4) -> dict:
        """Comprueba que el asistente responde y que el código es el suyo."""
        return self._pedir("GET", "/api/hola", espera=espera)

    def estado(self, desde: int = 0, espera: float = 35) -> dict:
        return self._pedir("GET", f"/api/estado?desde={desde}", espera=espera)

    def agregar(self, paciente, examen, fecha_muestra, autor, propietario="", nota="", id_examen=None,
                sin_recoger=False, urgente=False):
        return self._pedir("POST", "/api/examenes", {"paciente": paciente, "examen": examen, "fecha_muestra": fecha_muestra,
                                                     "autor": autor, "propietario": propietario, "nota": nota,
                                                     "id": id_examen, "sin_recoger": bool(sin_recoger),
                                                     "urgente": bool(urgente)})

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
