"""Exámenes pendientes compartidos entre el asistente principal y la app de los doctores.

Los datos viven en una base de datos Firebase Realtime Database (plan gratuito), dentro de la "sala" que abre el
código de conexión: /c/<CÓDIGO>/examenes/<id>. Quien no tiene el código no puede leer ni escribir nada.
Cada cambio sube /c/<CÓDIGO>/version: los equipos consultan solo ese número cada pocos segundos y descargan la
lista únicamente cuando cambió (así casi no se gastan datos).
"""

from __future__ import annotations

import json
import os
import secrets
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

# Dirección de la base de datos de la clínica. Se completa al crear el proyecto de Firebase; DOCTORES_URL la
# reemplaza (pruebas, o si algún día se cambia de base de datos sin reinstalar).
URL_NUBE_CLINICA = ""
URL_PWA = "https://jhodysmith.github.io/ASISTENTE-DE-WASAP-/examenes/"  # versión para celular


def url_nube() -> str:
    return (os.environ.get("DOCTORES_URL") or URL_NUBE_CLINICA).strip().rstrip("/")


ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sin 0/O ni 1/I/L, que se confunden al dictarlos
TIPOS_EXAMEN = ["Prequirúrgico", "Coprológico", "Ecografía", "Hemograma", "Química sanguínea", "Citología",
                "Patología", "Otro"]
LARGOS = ("citolog", "patolog", "biops", "histopat")  # resultados que tardan: se recuerdan a los 10 días


def normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFD", texto.lower())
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
    c = "".join(ch for ch in codigo.upper() if ch.isalnum())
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


class ErrorNube(Exception):
    pass


class Nube:
    """Cliente mínimo de la API REST de Firebase Realtime Database (solo la biblioteca estándar)."""

    def __init__(self, codigo: str, url: str | None = None):
        self.url = (url or url_nube()).rstrip("/")
        self.codigo = limpiar_codigo(codigo)
        if not self.url:
            raise ErrorNube("La conexión con los doctores aún no está configurada.")
        if not self.codigo:
            raise ErrorNube("El código no es válido. Debe tener 8 letras y números, por ejemplo K7P2-Q9XM.")
        self.sala = f"{self.url}/c/{self.codigo.replace('-', '')}"

    def _pedir(self, metodo: str, ruta: str, datos=None, espera: float = 12):
        cuerpo = None if datos is None else json.dumps(datos, ensure_ascii=False).encode("utf-8")
        pedido = urllib.request.Request(f"{self.sala}/{ruta}.json", data=cuerpo, method=metodo,
                                        headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(pedido, timeout=espera) as r:
                texto = r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise ErrorNube("La base de datos rechazó el acceso (revise las reglas de Firebase).") from e
            raise ErrorNube(f"Error del servidor ({e.code}).") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ErrorNube("Sin conexión a internet.") from e
        return json.loads(texto) if texto else None

    # ---- lectura
    def version(self) -> int | None:
        v = self._pedir("GET", "version")
        return int(v) if isinstance(v, (int, float)) else None

    def existe(self) -> bool:
        return self.version() is not None

    def examenes(self) -> dict[str, dict]:
        datos = self._pedir("GET", "examenes") or {}
        return {k: v for k, v in datos.items() if isinstance(v, dict)}

    # ---- escritura
    def tocar(self):
        self._pedir("PUT", "version", int(time.time() * 1000))

    def crear_sala(self, negocio: str):
        self._pedir("PATCH", "", {"negocio": negocio, "creada": datetime.now().isoformat(timespec="seconds")})
        self.tocar()

    def agregar(self, paciente: str, examen: str, fecha_muestra: str, autor: str, propietario: str = "",
                nota: str = "") -> str:
        examen = examen.strip()
        datos = {"paciente": paciente.strip(), "examen": examen, "propietario": propietario.strip(),
                 "nota": nota.strip(), "fecha_muestra": fecha_muestra, "recordar": fecha_recordar(examen, fecha_muestra),
                 "estado": "pendiente", "creado_por": autor, "creado": int(time.time() * 1000)}
        nuevo = self._pedir("POST", "examenes", datos)["name"]
        self.tocar()
        return nuevo

    def marcar_leido(self, id_examen: str, autor: str):
        self._pedir("PATCH", f"examenes/{id_examen}", {"estado": "leido", "leido_por": autor,
                                                       "leido_en": int(time.time() * 1000)})
        self.tocar()

    def borrar(self, id_examen: str):
        self._pedir("DELETE", f"examenes/{id_examen}")
        self.tocar()

    def limpiar_leidos(self, dias: int = 30):
        """Los exámenes leídos se guardan 30 días para consultarlos; luego se borran."""
        limite = (time.time() - dias * 86400) * 1000
        viejos = {f"examenes/{k}": None for k, e in self.examenes().items()
                  if e.get("estado") == "leido" and e.get("leido_en", 0) < limite}
        if viejos:
            self._pedir("PATCH", "", viejos)
            self.tocar()


def por_leer_hoy(examenes: dict[str, dict], hoy: str | None = None) -> list[tuple[str, dict]]:
    """Pendientes cuyo día de lectura ya llegó (los más antiguos primero)."""
    hoy = hoy or date.today().isoformat()
    lista = [(k, e) for k, e in examenes.items() if e.get("estado") != "leido" and e.get("recordar", "") <= hoy]
    return sorted(lista, key=lambda x: (x[1].get("recordar", ""), x[1].get("creado", 0)))


def proximos(examenes: dict[str, dict], hoy: str | None = None) -> list[tuple[str, dict]]:
    """Pendientes que aún no toca leer (resultado en camino)."""
    hoy = hoy or date.today().isoformat()
    lista = [(k, e) for k, e in examenes.items() if e.get("estado") != "leido" and e.get("recordar", "") > hoy]
    return sorted(lista, key=lambda x: (x[1].get("recordar", ""), x[1].get("creado", 0)))


def leidos(examenes: dict[str, dict]) -> list[tuple[str, dict]]:
    lista = [(k, e) for k, e in examenes.items() if e.get("estado") == "leido"]
    return sorted(lista, key=lambda x: -x[1].get("leido_en", 0))


class Vigia:
    """Consulta la sala cada `cada` segundos en un hilo y entrega la lista cuando cambia (o un error)."""

    def __init__(self, nube: Nube, al_cambiar, al_error=None, cada: float = 15):
        import threading

        self.nube, self.al_cambiar, self.al_error, self.cada = nube, al_cambiar, al_error, cada
        self._version = object()
        self._activo = True
        self._despertar = threading.Event()
        threading.Thread(target=self._bucle, daemon=True, name="vigia-examenes").start()

    def ahora(self):
        """Consulta enseguida (p. ej. después de escribir algo)."""
        self._version = object()
        self._despertar.set()

    def detener(self):
        self._activo = False
        self._despertar.set()

    def _bucle(self):
        while self._activo:
            try:
                v = self.nube.version()
                if v != self._version:
                    lista = self.nube.examenes()
                    self._version = v
                    self.al_cambiar(lista)
            except ErrorNube as e:
                if self.al_error:
                    self.al_error(str(e))
            except Exception as e:  # noqa: BLE001 - el hilo nunca debe morir
                if self.al_error:
                    self.al_error(str(e) or e.__class__.__name__)
            self._despertar.wait(self.cada)
            self._despertar.clear()
