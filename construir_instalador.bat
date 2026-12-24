@echo off
rem Genera salida_instalador\Instalar_AsistenteVet_x.x.x.exe (necesita Inno Setup 6 instalado).
cd /d "%~dp0"
set "TRABAJO=%LOCALAPPDATA%\Temp\asistente_build"

if not exist ".venv\Scripts\python.exe" (
    python -m venv .venv
    ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt pyinstaller
)

echo [1/2] Armando el programa (.exe)...
".venv\Scripts\python.exe" -m PyInstaller asistente.spec --noconfirm --distpath "%TRABAJO%\dist" --workpath "%TRABAJO%\work" || goto error

set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
    echo No se encontro Inno Setup 6. Instalelo con: winget install JRSoftware.InnoSetup
    goto error
)

echo [2/2] Armando el instalador...
"%ISCC%" /Q "/DDist=%TRABAJO%\dist\AsistenteVet" instalador.iss || goto error

echo.
echo Listo: el instalador esta en la carpeta salida_instalador
pause
exit /b 0

:error
echo.
echo Hubo un error al generar el instalador.
pause
exit /b 1
