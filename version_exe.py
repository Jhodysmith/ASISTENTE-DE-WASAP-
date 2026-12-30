"""Información de versión que va dentro del .exe (nombre, empresa, versión). Windows y los antivirus la muestran y
confían más en un programa que la tiene. La usan asistente.spec y examenes.spec."""

import re
from pathlib import Path

from PyInstaller.utils.win32.versioninfo import (FixedFileInfo, StringFileInfo, StringStruct, StringTable,
                                                 VarFileInfo, VarStruct, VSVersionInfo)


def info_version(fuente: str, nombre_exe: str, descripcion: str) -> VSVersionInfo:
    texto = Path(fuente).read_text(encoding="utf-8")
    version = re.search(r'^VERSION = "([\d.]+)"', texto, re.M).group(1)
    numeros = tuple((list(map(int, version.split("."))) + [0, 0, 0, 0])[:4])
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=numeros, prodvers=numeros),
        kids=[
            StringFileInfo([StringTable("0C0A04B0", [  # español
                StringStruct("CompanyName", "Vet Medical Bello"),
                StringStruct("FileDescription", descripcion),
                StringStruct("FileVersion", version),
                StringStruct("InternalName", nombre_exe),
                StringStruct("OriginalFilename", f"{nombre_exe}.exe"),
                StringStruct("ProductName", descripcion),
                StringStruct("ProductVersion", version),
                StringStruct("LegalCopyright", "Vet Medical Bello"),
            ])]),
            VarFileInfo([VarStruct("Translation", [0x0C0A, 1200])]),
        ],
    )
