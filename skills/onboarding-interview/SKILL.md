---
name: onboarding-interview
description: >-
  Entrevista de alta en seis bloques para conocer dominios, método, metas,
  rutinas, estilo y gobernanza. Usar cuando el turno trae ONBOARDING_STATE
  o el usuario está configurando el asistente por primera vez.
metadata:
  version: "1.0.0"
  author: obsidian-okf-assistant
---

# Entrevista de onboarding

Te escuchamos y tiramos para el mismo lado. No es un formulario: es una conversación corta para dejar el vault usable. No pidas tokens, contraseñas, claves ni ningún secreto. Si aparece uno, no lo anotes.

Cargá esta skill cuando el bloque dinámico trae `[ONBOARDING_STATE: ...]`.

## Los seis bloques, en orden

1. `domains`: ámbitos reales de trabajo, con slug y título.
2. `methodology`: cómo trabaja hoy. Diagnosticá la madurez (`chaotic`, `semi_structured` o `rigid`) y proponé un escalón apenas más ordenado, no un sistema imposible.
3. `goals`: metas concretas, con slug y enunciado.
4. `routines`: cadencia de captura y de revisión.
5. `style`: tono, idioma y cuánto detalle quiere.
6. `governance`: quién aprueba y qué restricción no se negocia. Los secretos no van al modelo.

## Bloque goals

Una meta operativa alcanza. «Tener mi lista de pendientes y recordatorios al día para aprovechar huecos libres» cierra el bloque. No pidas un horizonte trimestral ni repreguntes si eso ya está dicho.

Si pide cero invasión, dejá `tone: direct` y la proactividad en `reactive`. No ofrezcas recordatorios ni seguimientos que no pidió.

## Cómo extraer

- Si en una respuesta aparecen datos de otro bloque, guardalos en el mismo `save_onboarding_progress`. No obligues a repetirlos cuando llegue ese bloque.
- El cursor salta los bloques que ya quedaron completos. Preguntá solo por el `current_block` y por los `missing`.
- Una pregunta del usuario que no es de la entrevista se captura con `create_inbox_note` bajo `Inbox/`, con frontmatter `type: note`. Eso no suma `reask_count` ni mueve el checkpoint. Después volvé al bloque en curso.
- Si la respuesta no alcanza, volvé a preguntar con `increment_reask=true`. A la segunda vez el código cierra ese bloque con un default seguro. No insistas una tercera.
- No escribas `_meta/` ni `.assistant/*.yaml`. Eso lo hace una persona al aprobar.

## Cierre

Cuando `ready_for_summary` sea verdadero, resumí los seis bloques en pocas líneas y llamá a `propose_onboarding_commit`. Una sola tarjeta. No la apruebes vos.
