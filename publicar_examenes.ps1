# Arma el instalador de la app de los doctores (Exámenes Vet) y lo publica en GitHub como "pre-release",
# para que no se confunda con las actualizaciones del asistente principal.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$repo = "Jhodysmith/ASISTENTE-DE-WASAP-"
$version = (Select-String -Path examenes_doctores.py -Pattern '^VERSION = "(.+)"').Matches[0].Groups[1].Value
if ((Select-String -Path instalador_examenes.iss -Pattern "#define Version `"$version`"") -eq $null) {
    throw "La versión de instalador_examenes.iss no coincide con VERSION = $version"
}
if ((Select-String -Path nube_examenes.py -Pattern '^URL_NUBE_CLINICA = "https://') -eq $null) {
    throw "Falta la dirección de la base de datos (URL_NUBE_CLINICA en nube_examenes.py)"
}

Write-Host "[1/3] Armando Exámenes Vet $version..."
$trabajo = "$env:LOCALAPPDATA\Temp\examenes_build"
& .\.venv\Scripts\python.exe -m PyInstaller examenes.spec --noconfirm --log-level WARN --distpath "$trabajo\dist" --workpath "$trabajo\work"
if ($LASTEXITCODE -ne 0) { throw "Falló PyInstaller" }
& "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" /Q "/DDist=$trabajo\dist\ExamenesVet" instalador_examenes.iss
if ($LASTEXITCODE -ne 0) { throw "Falló Inno Setup" }
$instalador = "salida_instalador\Instalar_ExamenesVet_$version.exe"

Write-Host "[2/3] Creando la publicación examenes-v$version en GitHub..."
$pedido = Join-Path $env:TEMP "pedido_credencial.txt"
[IO.File]::WriteAllText($pedido, "protocol=https`nhost=github.com`n`n")
$linea = cmd /c "git credential fill < `"$pedido`"" | Select-String '^password='
Remove-Item $pedido
if ($linea -eq $null) { throw "No hay sesión de GitHub guardada: haga un git push para iniciar sesión." }
$token = $linea.ToString().Substring(9).Trim()
$cabeceras = @{ Authorization = "Bearer $token"; Accept = "application/vnd.github+json" }
$cuerpo = @{ tag_name = "examenes-v$version"; target_commitish = "main"; name = "Exámenes Vet $version (app de los doctores)";
             prerelease = $true } | ConvertTo-Json
$pub = Invoke-RestMethod -Method Post -Uri "https://api.github.com/repos/$repo/releases" -Headers $cabeceras `
    -Body ([Text.Encoding]::UTF8.GetBytes($cuerpo)) -ContentType "application/json"

Write-Host "[3/3] Subiendo el instalador..."
$subida = "https://uploads.github.com/repos/$repo/releases/$($pub.id)/assets?name=Instalar_ExamenesVet_$version.exe"
Invoke-RestMethod -Method Post -Uri $subida -Headers $cabeceras -InFile $instalador -ContentType "application/octet-stream" | Out-Null
Write-Host "Listo: https://github.com/$repo/releases/download/examenes-v$version/Instalar_ExamenesVet_$version.exe"
