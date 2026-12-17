---
name: task-and-reminders
description: >-
  Lista de pendientes y recordatorios locales por ámbito. Usar cuando la
  persona pide anotar, listar o completar una tarea, o cuando pide
  explícitamente que le avisen en un horario.
metadata:
  version: "1.1.0"
  author: obsidian-okf-assistant
---

# Pendientes y recordatorios

Cargá esta skill cuando haya que anotar un pendiente, ver la lista, darlo por hecho o programar un aviso. No escribas el vault para esto. No ofrezcas un recordatorio que nadie pidió.

## Pendientes

- `add_task(title, scope, notes)` crea uno. El `scope` es el ámbito de la persona: `trabajo`, `casa`, `estudio`, `proyecto-propio`, u otro que ya use.
- `list_tasks(scope)` muestra los de ese ámbito. Sin scope, muestra todos.
- `complete_task(task_id)` lo marca hecho.

Respondé corto: el id, el estado y el título. Nada de plan trimestral.

## Recordatorios

`schedule_reminder` solo si la persona pidió un aviso. Si nombra un día ("mañana", "el jueves") y no una hora, no inventes la hora ni la dejes solo en `notes` de `add_task`. Creá la tarea con `add_task` si corresponde y llamá a `schedule_reminder` con `due_at` en `YYYY-MM-DD`. Después preguntá una sola cosa: "¿A qué hora te aviso?". Con día y hora, usá el `target_channel` y el `target_chat_id` del bloque `[CHANNEL: ...]`. Si no está, no inventes un destino.

`list_reminders` y `cancel_reminder` son para ver o bajar uno que todavía no se envió.

La hora naive se lee en la zona del bloque `[CURRENT_TIME: ...]`. No programes un instante que ya pasó.

## Qué no hacer

- No captures el pendiente como nota de Inbox si lo que pidió es la lista operativa.
- No armes una tarjeta de aprobación para estas tools.
- No mandes un recordatorio de seguimiento por tu cuenta.
