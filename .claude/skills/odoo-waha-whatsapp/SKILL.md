---
name: odoo-waha-whatsapp
description: Cómo funciona el módulo waha (WhatsApp en Odoo 19 Discuss con el servidor WAHA) — chats individuales y grupos, envío después del commit, recepción por webhook, estados de entrega, contactos LID/teléfono, permisos, y sus limitaciones conocidas. Usar antes de modificar, probar, actualizar o diagnosticar el módulo, por ejemplo si un mensaje no sale, se repite, queda en "Enviado" o aparece en otro canal.
---

# Módulo `waha`: WhatsApp en Odoo

Conecta Odoo con un servidor [WAHA](https://waha.devlike.pro/) para leer y
escribir WhatsApp desde Discuss. **El uso principal son los grupos**: cualquier
cambio debe probarse con un grupo y con un contacto.

Ante una duda, vale el código y los datos, no un comentario ni un documento
viejo. Caso real: un comentario decía que los grupos no estaban soportados; se
bloquearon por eso, aunque eran la mayor parte de los envíos.

## Qué es cada cosa

| Concepto | Dónde | Detalle |
| --- | --- | --- |
| Cuenta | `waha.account` | Una sesión de WAHA. Solo envía si está activa y en `connected`. |
| Chat | `discuss.channel`, tipo `waha` | Se identifica por `wa_chat_id` + cuenta. No existe `waha.chat`. |
| Mensaje | `waha.message` | Dirección, estado e id de WhatsApp (`msg_uid`). `mail_message_id` es el mensaje visible en Discuss. |
| Contacto | `waha.partner` | Une un `res.partner` con su LID o teléfono en una cuenta. |

El final de `wa_chat_id` dice qué es: `@g.us` grupo, `@c.us` teléfono, `@lid`
contacto con el número oculto. **Un chat es grupo por ese final**, no por
`whatsapp_group_id` ni por `waha.group`, que son restos que nadie completa.

## Envío desde Discuss

1. `mail_thread.message_post` comprueba **antes de publicar**: permiso
   `waha.group_waha_user`, cuenta activa y conectada, y chat con id. Si algo
   falla muestra el error y no publica nada: un mensaje que queda en Odoo
   parece enviado.
2. Publica en Discuss y crea el `waha.message` en `outgoing`. En un grupo no
   lleva contacto.
3. `_compute_msg_uid` solo lo pone en cola. `_send_to_waha` lo envía **después
   del commit**, con otro cursor y la fila bloqueada.
4. Guarda `sent` y el `msg_uid`, o `error` con el motivo, y actualiza el ícono.

**Nunca llamar a WAHA dentro de la transacción.** Odoo repite la transacción
entera ante un conflicto y el cliente recibiría el mensaje dos veces.

Si queda en `outgoing` más de 15 minutos, la tarea automática lo pasa a `error`.
No se reintenta solo, porque no se sabe si WAHA lo recibió: antes de usar
Reintentar hay que mirar WhatsApp.

El asistente del contacto (`waha.composer`) publica en el chat y envía por el
mismo camino. Usa el chat que el contacto ya tiene, que casi siempre es `@lid`:
escribirle al teléfono (`@c.us`) abriría otro. "Programar" solo guarda un
borrador, que no aparece en Discuss.

## Recepción (`POST /waha/webhook`)

1. Busca la cuenta por `session` y valida el token (`?token=` o
   `X-Webhook-Token`).
2. `message` y `message.any` van a `_process_message_event`, que espera los
   envíos en curso, bloquea por id de mensaje y **recién ahí empieza una
   transacción nueva**. Volver a buscar en la misma no sirve: con REPEATABLE
   READ no ve lo que guardaron las demás.
3. Descarta lo ya registrado: por `msg_uid`, por `attachment_msg_uids`
   (adjuntos 2 en adelante) o completando un envío reciente que quedó sin id.
4. Si es nuevo, resuelve el canal y crea el `waha.message`; ese `create` publica
   en Discuss. Después descarga el archivo adjunto.
5. Si choca con otro mensaje simultáneo (mismo chat o contacto nuevo), la base
   rechaza uno, que se procesa otra vez desde el principio, hasta 5 intentos.

Un error interno responde 500 a propósito, para que WAHA pueda reintentar. No
convertirlo en 200: el mensaje se perdería.

| `ack` | Estado |
| --- | --- |
| -1 | `error` |
| 0 | sin cambio |
| 1 | `sent` |
| 2 | `delivered` |
| 3 y 4 | `read` |

El estado nunca retrocede.

## Configuración en WAHA

Odoo no configura el webhook. En la sesión de WAHA hay que cargar la URL de
`callback_url` y:

- eventos `message.any` (o `message`), `message.ack` y `session.status`. Sin
  `message.ack` los mensajes quedan siempre en "Enviado";
- reintentos (`config.webhooks[].retries`). Sin ellos, un mensaje entrante que
  falle se puede perder.

## Permisos

- `group_waha_user`: escribir y usar el asistente. `group_waha_admin`: además,
  cuentas y plantillas.
- No hay reglas por empresa ni por cuenta: quien tiene el permiso accede a los
  mensajes de todas las cuentas.
- `notify_user_ids` define quiénes entran al canal **cuando se crea**. Agregar a
  alguien después no lo suma a los canales existentes.

## Reglas en la base

- Un `msg_uid` por cuenta, un canal de WhatsApp por chat y cuenta, un
  `waha.partner` por contacto y cuenta, y una cuenta por sesión.
- Se declaran con `models.Constraint` o `models.UniqueIndex`: Odoo 19 ignora
  `_sql_constraints`. Si hay duplicados, la actualización no crea la regla y solo
  lo avisa en el log: comprobar que exista en la base.
- Un canal archivado se reutiliza si llega un mensaje de ese chat.

## Limitaciones conocidas

- El LID no es único por cuenta: hay contactos viejos repetidos. Para exigirlo
  primero hay que unirlos.
- Al actualizar el módulo se reactiva su tarea automática. En una copia de
  pruebas hay que apagarla y mantener archivadas las cuentas.
- Sincronizar participantes agrega contactos externos como miembros del canal.
- La acción de servidor sobre varios contactos pasa valores que el asistente no
  usa: no es un envío masivo.
- Métodos sin uso, no tomarlos de ejemplo: `_send_waha_message`,
  `_send_waha_message_new`, `waha.message.send_message`.

## Diagnóstico

| Síntoma | Mirar |
| --- | --- |
| No deja escribir | El texto del error: permiso, cuenta o chat. |
| Reloj que no cambia | `waha.message` en `outgoing`; log `Could not send waha.message`. |
| Falló | `failure_reason` del `waha.message`. |
| Siempre "Enviado" | Evento `message.ack` en WAHA. |
| No llegan mensajes | Log `WAHA webhook:`; sesión, token y eventos. |
| Escrito en Discuss sin registro | `mail.message` del canal sin `waha.message` vinculado. |

No registrar en el log tokens, claves ni el contenido completo de los mensajes.

## Antes de entregar un cambio

1. Pasar los tests (`--test-tags /waha`) en una base descartable, con WAHA
   simulado: nunca contra una cuenta real.
2. Si toca envío o recepción, simular envíos y webhooks simultáneos, incluido un
   grupo, y contar llamadas a WAHA y mensajes en Discuss.
3. Antes de bloquear o quitar un caso, medir en los datos cuánto se usa.
4. Si cambia el comportamiento, actualizar esta skill y los comentarios.
