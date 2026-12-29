; Instalador de la app de los doctores "Exámenes Vet" (Inno Setup 6).
; Se genera con publicar_examenes.ps1, que primero arma el .exe con PyInstaller.

#ifndef Dist
  #define Dist "dist\ExamenesVet"
#endif
#define Version "1.0.1"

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
Name: "inicio"; Description: "Abrir al encender el computador (para que los recordatorios salgan solos)"

[Files]
Source: "{#Dist}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Exámenes Vet"; Filename: "{app}\ExamenesVet.exe"
Name: "{autodesktop}\Exámenes Vet"; Filename: "{app}\ExamenesVet.exe"; Tasks: escritorio
Name: "{userstartup}\Exámenes Vet"; Filename: "{app}\ExamenesVet.exe"; Parameters: "--minimizado"; Tasks: inicio

[Run]
Filename: "{app}\ExamenesVet.exe"; Description: "Abrir Exámenes Vet ahora"; Flags: postinstall nowait skipifsilent
