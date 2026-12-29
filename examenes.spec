# App de los doctores: genera dist\ExamenesVet\ExamenesVet.exe (no necesita Python instalado).
# Uso:  .venv\Scripts\python.exe -m PyInstaller examenes.spec --noconfirm
from PyInstaller.utils.hooks import collect_all

datos, binarios, ocultos = collect_all("customtkinter")
datos += [("icono.ico", ".")]

a = Analysis(
    ["examenes_doctores.py"],
    binaries=binarios,
    datas=datos,
    hiddenimports=ocultos,
    excludes=["matplotlib", "numpy", "pandas", "pytest", "neonize", "google", "PIL.ImageQt"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="ExamenesVet", console=False, icon="icono.ico")
coll = COLLECT(exe, a.binaries, a.datas, name="ExamenesVet")
