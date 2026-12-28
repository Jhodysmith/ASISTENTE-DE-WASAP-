# Arma el instalador de la versión que dice VERSION en asistente_whatsapp.py y la publica en GitHub Releases.
# Los asistentes instalados la verán con "Buscar actualizaciones" y se actualizarán con un clic.
# Antes: cambie VERSION en asistente_whatsapp.py y #define Version en instalador.iss, y suba el código (git push).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$repo = "Jhodysmith/ASISTENTE-DE-WASAP-"
$version = (Select-String -Path asistente_whatsapp.py -Pattern '^VERSION = "(.+)"').Matches[0].Groups[1].Value
if ((Select-String -Path instalador.iss -Pattern "#define Version `"$version`"") -eq $null) {
    throw "La versión de instalador.iss no coincide con VERSION = $version"
}

Write-Host "[1/3] Armando la versión $version..."
$trabajo = "$env:LOCALAPPDATA\Temp\asistente_build"
& .\.venv\Scripts\python.exe -m PyInstaller asistente.spec --noconfirm --log-level WARN --distpath "$trabajo\dist" --workpath "$trabajo\work"
if ($LASTEXITCODE -ne 0) { throw "Falló PyInstaller" }
& "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" /Q "/DDist=$trabajo\dist\AsistenteVet" instalador.iss
if ($LASTEXITCODE -ne 0) { throw "Falló Inno Setup" }
$instalador = "salida_instalador\Instalar_AsistenteVet_$version.exe"

Write-Host "[2/3] Creando la publicación v$version en GitHub..."
# Usa la sesión de GitHub que Git ya tiene guardada en este computador.
$pedido = Join-Path $env:TEMP "pedido_credencial.txt"
[IO.File]::WriteAllText($pedido, "protocol=https`nhost=github.com`n`n")
$linea = cmd /c "git credential fill < `"$pedido`"" | Select-String '^password='
Remove-Item $pedido
if ($linea -eq $null) { throw "No hay sesión de GitHub guardada: haga un git push para iniciar sesión." }
$token = $linea.ToString().Substring(9).Trim()
$cabeceras = @{ Authorization = "Bearer $token"; Accept = "application/vnd.github+json" }
$cuerpo = @{ tag_name = "v$version"; target_commitish = "main"; name = "Versión $version" } | ConvertTo-Json
$pub = Invoke-RestMethod -Method Post -Uri "https://api.github.com/repos/$repo/releases" -Headers $cabeceras `
    -Body ([Text.Encoding]::UTF8.GetBytes($cuerpo)) -ContentType "application/json"

Write-Host "[3/3] Subiendo el instalador..."
$subida = "https://uploads.github.com/repos/$repo/releases/$($pub.id)/assets?name=Instalar_AsistenteVet_$version.exe"
Invoke-RestMethod -Method Post -Uri $subida -Headers $cabeceras -InFile $instalador -ContentType "application/octet-stream" | Out-Null
Write-Host "Listo: los asistentes instalados ya pueden actualizarse a la versión $version."
