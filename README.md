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

## Instalación

1. Instala [Python 3.12 o superior](https://www.python.org/downloads/).
2. Copia `.env.example` como `.env` y pega tu clave gratuita de Gemini
   (<https://aistudio.google.com/apikey>) y los datos de la clínica.
3. Ejecuta `iniciar.bat`. La primera vez instala lo necesario.
4. Escanea el código QR desde WhatsApp › Dispositivos vinculados.

## Configuración

- `menu.json`: servicios del menú y sus textos (se edita desde la app: **Menú de bienvenida**).
- `respuestas.json`: respuestas guardadas y automáticas (desde la app: **Respuestas guardadas**).
- `imagenes/`: imágenes que envía el menú, p. ej. `esquema_vacunacion_perro.jpg` y `esquema_vacunacion_gato.jpg`.

La sesión de WhatsApp y las conversaciones se guardan en `%LOCALAPPDATA%\AsistenteWhatsApp`, fuera del proyecto.

> WhatsApp no autoriza oficialmente los clientes no oficiales: existe el riesgo de que cierre la sesión.
> Para un uso intensivo, considera la API oficial de WhatsApp Business.
