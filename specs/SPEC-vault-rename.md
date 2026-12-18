# SPEC-vault-rename

Estado: aprobada. Dos decisiones quedan cerradas:

1. El renombre cubre rutas, wikilinks, links Markdown, frontmatter `scope` y `tags`, `_meta/schema.md`, `<Area>/_index.md`, secciones `## <scope>` y etiquetas `[<scope>]`. En `_meta/tareas.md` y `_meta/recordatorios.md` también reemplaza la mención por palabra completa, sin distinguir mayúsculas, con límites de palabra Unicode. `hip` no toca `hipótesis` ni `chip`. La prosa libre del cuerpo de una nota normal no se reescribe.
2. No se toca `voice.py` ni se agrega `initial_prompt` a Whisper.

Un renombre es una sola `ApprovalCard`. No se arma con `propose_write` más `propose_delete`.

## Resolución

`propose_rename(old_name, new_name, kind="auto")` es `HIGH` y siempre prepara tarjeta. `kind` es `auto`, `area`, `note` o `tag`.

En `auto`, Python busca en este orden:

1. Área: id, etiqueta o carpeta de primer nivel con `_index.md` (`hip` encuentra `HIP/`).
2. Nota: `source_path`, `concept_id` o `stem` único. Se ignoran directorios que empiezan con `.` y `_meta/`.
3. Tag: está en `_meta/schema.md` o en `tags:` de alguna nota.

Si no hay coincidencia, o hay más de un candidato, no hay tarjeta. La observación lista los candidatos.

`new_name` vacío, con `..`, `#`, `@`, prefijo `.`, o un destino bajo `.assistant/`, `.trash/`, `.obsidian/` o `_meta/`, se rechaza. Un destino que ya existe se rechaza, salvo un cambio solo de mayúsculas del mismo objeto.

## Impacto

| Modo | Qué se mueve | Qué más cambia |
|---|---|---|
| `area` | Todos los `.md` de `HIP/` a `AGIP/` | `scope` y tag homónimo, wikilinks y links Markdown que apuntan a `HIP/`, índice nuevo, esquema, tareas, recordatorios, `scope` de la memoria de sesión y de `pending_reminders` |
| `note` | Esa nota al path nuevo | Wikilinks por path o por `stem` único, links Markdown, índice del área si corresponde, mención por palabra completa en tareas y recordatorios. El `title` del frontmatter cambia solo si era el título derivado del stem viejo |
| `tag` | Nada | `tags:` de las notas, `_meta/schema.md`, y la mención por palabra completa en tareas y recordatorios |

Los wikilinks conservan `#ancla` y `|alias`. Los links Markdown se resuelven desde la nota y se reescriben si el destino está en el vault. Los bloques cercados con ` ``` ` o `~~~` no se tocan.

Un directorio de área que todavía tenga un archivo que no es `.md` (por ejemplo `HIP/doc.pdf`) no se borra.

`build_rename_plan` valida cada texto nuevo con `ValidationEngine` y no escribe el vault. El plan trae el diff consolidado y un resumen.

## Tarjeta

Una sola tarjeta `operation="rename"`, `PREPARED`, con `approved_payload_hash` del plan canónico. La tarea queda `WAITING`.

Al aprobar:

1. Se revalida el TTL, el hash, el consumo único y que ningún path del plan esté bloqueado por una mutación `DISPATCHED`, `UNCERTAIN` o `MANUAL_REVIEW`.
2. Se verifica el `expected_sha256` de cada archivo del plan y que el destino no exista, salvo un cambio solo de mayúsculas. Si uno no cierra, `VaultConflictError` y el disco del vault no se toca.
3. Se copia cada original a `.assistant/backups/{command_id}/<ruta>` con `fsync` y se verifica el SHA-256.
4. Se escriben los destinos y las actualizaciones, se borran los paths viejos ya movidos y se limpian directorios vacíos del área vieja. Si hay `scope_rename`, se actualiza el `scope` de `passages` y `semantic_facts` de la sesión, y el de `pending_reminders`. El ledger no se reescribe.
5. Si la escritura falla, se restaura el backup y se borran los destinos nuevos. Si el rollback cierra, se registra `TOOL_FAILED` y la mutación no queda incierta. Si el rollback falla, la mutación queda `UNCERTAIN`.
6. Al cerrar bien, `sync_vault()` y `SUCCEEDED`.

`shared/fixtures` no cambia. El prefijo estático sigue igual entre un turno y el siguiente.
