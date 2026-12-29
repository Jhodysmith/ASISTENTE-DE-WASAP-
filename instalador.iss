; Instalador de Windows del Asistente de WhatsApp (Inno Setup 6).
; Se genera con construir_instalador.bat, que primero arma el .exe con PyInstaller.

#ifndef Dist
  #define Dist "dist\AsistenteVet"
#endif
#define Version "1.10.0"

[Setup]
AppId={{6E0B5F4C-2C1A-4D38-9C7E-5A1F0B7D3E21}
AppName=Asistente WhatsApp Vet
AppVersion={#Version}
AppPublisher=Vet Medical Bello
; Se instala en la carpeta del usuario: no pide permisos de administrador y la app puede guardar su configuración.
DefaultDirName={localappdata}\Programs\AsistenteVet
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
OutputDir=salida_instalador
OutputBaseFilename=Instalar_AsistenteVet_{#Version}
SetupIconFile=icono.ico
UninstallDisplayIcon={app}\AsistenteVet.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "es"; MessagesFile: "compiler:Languages\Spanish.isl"

[Tasks]
Name: "escritorio"; Description: "Crear un acceso directo en el escritorio"
Name: "inicio"; Description: "Abrir el asistente al encender el computador"; Flags: unchecked

[Dirs]
Name: "{app}\imagenes"

[Files]
Source: "{#Dist}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "icono.ico"; DestDir: "{app}"; Flags: ignoreversion
; La configuración de la clínica solo se copia la primera vez: al actualizar se conserva la que ya tenga el equipo.
Source: ".env.example"; DestDir: "{app}"; DestName: ".env"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "menu.json"; DestDir: "{app}"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "respuestas.json"; DestDir: "{app}"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "imagenes\*"; DestDir: "{app}\imagenes"; Excludes: ".gitkeep"; Flags: onlyifdoesntexist skipifsourcedoesntexist uninsneveruninstall

[Icons]
Name: "{autoprograms}\Asistente WhatsApp Vet"; Filename: "{app}\AsistenteVet.exe"
Name: "{autodesktop}\Asistente WhatsApp Vet"; Filename: "{app}\AsistenteVet.exe"; Tasks: escritorio
Name: "{userstartup}\Asistente WhatsApp Vet"; Filename: "{app}\AsistenteVet.exe"; Tasks: inicio

[Run]
Filename: "{app}\AsistenteVet.exe"; Description: "Abrir el asistente ahora"; Flags: postinstall nowait skipifsilent
Filename: "{app}\AsistenteVet.exe"; Flags: nowait; Check: AbrirTrasActualizar

[Code]
function AbrirTrasActualizar: Boolean;
begin
  { La app se actualiza sola con /SILENT /ABRIR=1: al terminar se vuelve a abrir. }
  Result := WizardSilent and (ExpandConstant('{param:ABRIR|0}') = '1');
end;

var
  PaginaClave: TInputQueryWizardPage;

procedure InitializeWizard;
begin
  PaginaClave := CreateInputQueryPage(wpSelectDir,
    'Clave de Google Gemini',
    'El asistente usa la IA gratuita de Google Gemini para redactar las respuestas.',
    'Pegue su clave API de Gemini. Si no tiene una, créela gratis en:' + #13#10 +
    'https://aistudio.google.com/apikey' + #13#10#13#10 +
    'Si está actualizando el asistente en este equipo, puede dejarla vacía para conservar la que ya tenía.');
  PaginaClave.Add('Clave API:', False);
  // Para instalar sin escribirla: Instalar_AsistenteVet.exe /CLAVE=su_clave
  PaginaClave.Values[0] := ExpandConstant('{param:CLAVE|}');
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Clave: String;
begin
  Result := True;
  if CurPageID = PaginaClave.ID then
  begin
    Clave := Trim(PaginaClave.Values[0]);
    if (Clave = '') and not FileExists(ExpandConstant('{app}\.env')) then
    begin
      MsgBox('Pegue la clave API de Gemini para continuar.', mbError, MB_OK);
      Result := False;
    end
    else if (Clave <> '') and ((Length(Clave) < 20) or (Pos(' ', Clave) > 0)) then
    begin
      MsgBox('La clave parece incompleta o con espacios. Cópiela de nuevo desde https://aistudio.google.com/apikey',
        mbError, MB_OK);
      Result := False;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Clave: String;
begin
  // El asistente pasa la clave a su archivo .env al abrirse y borra este archivo.
  if CurStep = ssPostInstall then
  begin
    Clave := Trim(PaginaClave.Values[0]);
    if Clave <> '' then
      SaveStringToFile(ExpandConstant('{app}\clave_api.txt'), Clave, False);
  end;
end;
