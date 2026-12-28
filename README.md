# Asistente de WhatsApp para clínica veterinaria

Asistente de escritorio (Windows) que atiende el WhatsApp de la clínica:

- **Menú de bienvenida automático**: saludo según la hora, lista de servicios, preguntas por servicio
  (especialidad, tipo de examen, tipo de viaje…), avisos de abono y recogida de datos del paciente.
  Incluye "0 · Volver atrás" en cada paso.
- **Respuestas automáticas** para preguntas frecuentes (ubicación, horarios y precios).
- **Borradores con IA** (Google Gemini, gratuito) que el personal revisa antes de enviar.
- **Modo manual por chat**: en cuanto una persona del equipo responde, ese chat deja de recibir mensajes automáticos.
- Ficha con los datos del cliente para copiar y crear la historia clínica sin transcribir.

Se conecta escaneando un código QR, como WhatsApp Web (librería [neonize](https://github.com/krypton-byte/neonize)).

## Instalación en un computador (recomendado)

1. Ejecuta `Instalar_AsistenteVet_1.0.0.exe`. No necesita Python ni permisos de administrador.
2. Durante la instalación pega la **clave API de Gemini** (gratis en <https://aistudio.google.com/apikey>).
3. Abre el asistente y escanea el código QR desde WhatsApp › Dispositivos vinculados.

La clave se puede cambiar después desde la app: **🔑 Cambiar clave de Gemini** (abajo a la izquierda).
Para instalar sin escribir la clave: `Instalar_AsistenteVet_1.0.0.exe /CLAVE=su_clave`.

> **Varios computadores con el mismo número de WhatsApp:** deja **Respuestas automáticas** encendido en
> **uno solo**. Si dos computadores responden solos, el cliente recibe el menú repetido.

### Generar el instalador

Con [Inno Setup 6](https://jrsoftware.org/isdl.php) instalado (`winget install JRSoftware.InnoSetup`), ejecuta
`construir_instalador.bat`. El instalador queda en `salida_instalador\`.

## Ejecutar desde el código (desarrollo)

1. Instala [Python 3.12 o superior](https://www.python.org/downloads/).
2. Copia `.env.example` como `.env` y pega tu clave de Gemini.
3. Ejecuta `iniciar.bat`. La primera vez instala lo necesario.

## Configuración

- `menu.json`: servicios del menú y sus textos (se edita desde la app: **Menú de bienvenida**).
- `respuestas.json`: respuestas guardadas y automáticas (desde la app: **Respuestas guardadas**).
- `imagenes/`: imágenes que envía el menú, p. ej. `esquema_vacunacion_perro.jpg` y `esquema_vacunacion_gato.jpg`.

La sesión de WhatsApp y las conversaciones se guardan en `%LOCALAPPDATA%\AsistenteWhatsApp`, fuera del proyecto.

> WhatsApp no autoriza oficialmente los clientes no oficiales: existe el riesgo de que cierre la sesión.
> Para un uso intensivo, considera la API oficial de WhatsApp Business.

## Actualizaciones

El asistente revisa al abrir (y cada 2 horas) si hay una versión nueva publicada en
[Releases](https://github.com/Jhodysmith/ASISTENTE-DE-WASAP-/releases). Si la hay, aparece un botón
naranja **"⬆ Actualizar a la versión X"**; también se puede tocar **"Buscar actualizaciones"** abajo a la izquierda.
Se descarga, se instala sola y el asistente se vuelve a abrir, conservando la clave, el menú, las respuestas
y el WhatsApp vinculado.

Para publicar una versión nueva: cambie `VERSION` en `asistente_whatsapp.py` y `#define Version` en
`instalador.iss`, suba el código y ejecute `publicar_version.ps1`.
