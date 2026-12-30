; Instalador de la app de los doctores "Exámenes Vet" (Inno Setup 6).
; Se genera con publicar_examenes.ps1, que primero arma el .exe con PyInstaller.

#ifndef Dist
  #define Dist "dist\ExamenesVet"
#endif
#define Version "1.4.0"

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

[Languages]
Name: "es"; MessagesFile: "compiler:Languages\Spanish.isl"

[Tasks]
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
