# WAHA Messaging

WhatsApp en Odoo 19 usando un servidor [WAHA](https://waha.devlike.pro/).

## Qué hace

- Recibe y envía mensajes de grupos y contactos desde Discuss, con imágenes,
  videos, audios y documentos.
- Muestra también lo que se escribe desde el teléfono.
- Muestra el estado de cada envío: enviando, enviado, entregado, leído o fallido.
- Permite escribir desde un contacto, con plantillas (`{{variable}}`).
- Admite varias cuentas.

## Requisitos

- Un servidor WAHA que Odoo pueda alcanzar, y que pueda alcanzar a Odoo.
- Python: `phonenumbers` y `requests`.
- `ffmpeg`, para escuchar los audios en cualquier navegador. Sin él se conserva
  el audio original.

## Configuración

1. En **WhatsApp → Configuración → Cuentas**, crear la cuenta con la URL de
   WAHA, el nombre de la sesión, la clave de API y las personas que la atienden.
2. Conectar y escanear el código QR desde el teléfono (Dispositivos vinculados).
3. En WAHA, configurar el webhook de la sesión. **Odoo no lo hace solo:**
   - la URL que muestra la cuenta, que incluye el token;
   - los eventos `message.any`, `message.ack` y `session.status`;
   - los reintentos (`config.webhooks[].retries`).
4. Dar el permiso de usuario de WAHA a quienes van a escribir.

## Uso

- **Discuss:** los chats están en la categoría WhatsApp. Si el mensaje no se
  puede enviar, aparece el motivo y no se publica.
- **Contacto → Enviar WhatsApp:** abre un asistente. El mensaje aparece en el
  chat de ese contacto en Discuss, que ven quienes atienden la cuenta.

## Problemas frecuentes

| Problema | Qué revisar |
| --- | --- |
| "No tenés permiso para escribir por WhatsApp" | Permiso de usuario de WAHA. |
| "La cuenta no está conectada" | Estado de la cuenta; reconectar si hace falta. |
| Los mensajes quedan en "Enviado" | Evento `message.ack` en WAHA. |
| No llegan mensajes | URL, token y eventos del webhook. |
| "No se confirmó el envío" | Mirar WhatsApp antes de reintentar: pudo haber salido. |

Licencia: LGPL-3.
