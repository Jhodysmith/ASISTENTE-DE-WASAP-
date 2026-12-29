# Empaquetado con PyInstaller: genera dist\AsistenteVet\AsistenteVet.exe (no necesita Python instalado).
# Uso:  .venv\Scripts\python.exe -m PyInstaller asistente.spec --noconfirm
from PyInstaller.utils.hooks import collect_all

datos, binarios, ocultos = [], [], []
# neonize trae su librería de WhatsApp (.dll); customtkinter, sus temas; magic, su libmagic.
for paquete in ("neonize", "customtkinter", "magic", "pywinstyles", "google.genai"):
    d, b, h = collect_all(paquete)
    datos += d
    binarios += b
    ocultos += h
datos += [("web_examenes", "web_examenes")]  # versión para celular de los exámenes (se abre en el Wi-Fi)

a = Analysis(
    ["asistente_whatsapp.py"],
    binaries=binarios,
    datas=datos,
    hiddenimports=ocultos,
    excludes=["matplotlib", "numpy", "pandas", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AsistenteVet",
    console=False,
    icon="icono.ico",
)
coll = COLLECT(exe, a.binaries, a.datas, name="AsistenteVet")
