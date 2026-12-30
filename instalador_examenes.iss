; Instalador de la app de los doctores "Exámenes Vet" (Inno Setup 6).
; Se genera con publicar_examenes.ps1, que primero arma el .exe con PyInstaller.

#ifndef Dist
  #define Dist "dist\ExamenesVet"
#endif
#define Version "1.4.3"

[Setup]
AppId={{9B3D27A1-5C8E-4F61-A2D4-7E19C0B84F55}
AppName=Exámenes Vet
AppVersion={#Version}
AppPublisher=Vet Medical Bello
DefaultDirName={localappdata}\Programs\ExamenesVet
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
OutputDir=salida_instalador
OutputBaseFilename=Instalar_ExamenesVet_{#Version}
SetupIconFile=icono.ico
UninstallDisplayIcon={app}\ExamenesVet.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
; Requisitos: Windows 10 u 11 de 64 bits (con un mensaje claro si el equipo no los cumple).
MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
VersionInfoVersion={#Version}
VersionInfoCompany=Vet Medical Bello
VersionInfoProductVersion={#Version}
VersionInfoDescription=Exámenes Vet (app de los doctores)

[Languages]
Name: "es"; MessagesFile: "compiler:Languages\Spanish.isl"

[Tasks]
Name: "firewall"; Description: "Permitir la conexión entre el asistente y los doctores en el firewall de Windows (recomendado; Windows pedirá permiso)"
Name: "escritorio"; Description: "Crear un acceso directo en el escritorio"

[Files]
Source: "{#Dist}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Exámenes Vet"; Filename: "{app}\ExamenesVet.exe"
Name: "{autodesktop}\Exámenes Vet"; Filename: "{app}\ExamenesVet.exe"; Tasks: escritorio

[Registry]
; Abre sola al encender el PC (minimizada: solo aparece la alerta si hay exámenes pendientes).
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "ExamenesVet"; ValueData: """{app}\ExamenesVet.exe"" --minimizado"; Flags: uninsdeletevalue

[InstallDelete]
; (versiones anteriores usaban un acceso directo en Inicio; ahora va en el registro)
Type: files; Name: "{userstartup}\Exámenes Vet.lnk"

[Run]
Filename: "{app}\ExamenesVet.exe"; Description: "Abrir Exámenes Vet ahora"; Flags: postinstall nowait skipifsilent
Filename: "{app}\ExamenesVet.exe"; Flags: nowait; Check: AbrirTrasActualizar

[Code]
function AbrirTrasActualizar: Boolean;
begin
  { La app se actualiza sola con /SILENT /ABRIR=1: al terminar se vuelve a abrir. }
  Result := WizardSilent and (ExpandConstant('{param:ABRIR|0}') = '1');
end;

procedure PermitirEnFirewall(Nombre, Programa: String);
var
  Codigo: Integer;
  Orden: String;
begin
  { Regla de entrada del firewall de Windows para que el asistente y los doctores se encuentren en el Wi-Fi. Antes
    se quitan las reglas que lo bloquean (Windows las crea si se cierra su aviso sin tocar "Permitir"). Se usa
    PowerShell: netsh a veces se quedaba colgado. Windows pide permiso (UAC); si se rechaza, la instalación sigue. }
  Orden :=
      'Get-NetFirewallApplicationFilter -Program ''' + Programa + ''' -ErrorAction SilentlyContinue | Get-NetFirewallRule | Where-Object { $_.Direction -eq ''Inbound'' } | Remove-NetFirewallRule -ErrorAction SilentlyContinue' +
      '; Remove-NetFirewallRule -DisplayName ''' + Nombre + ''',''' + Nombre + ' (puertos TCP)'',''' + Nombre + ' (puertos UDP)'' -ErrorAction SilentlyContinue' +
      '; New-NetFirewallRule -DisplayName ''' + Nombre + ''' -Direction Inbound -Action Allow -Program ''' + Programa + ''' -Profile Any' +
      '';
  ShellExec('runas', 'powershell.exe', '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "' + Orden + '"',
    '', SW_HIDE, ewWaitUntilTerminated, Codigo);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if (not WizardSilent) and WizardIsTaskSelected('firewall') then
      PermitirEnFirewall('Examenes Vet', ExpandConstant('{app}\ExamenesVet.exe'));
  end;
end;
