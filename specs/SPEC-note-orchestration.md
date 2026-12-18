# SPEC-note-orchestration

Estado: aprobada. Tres decisiones quedan cerradas:

1. Dos niveles por área. Al aprobar `onboarding_commit`, y al arrancar si `_meta/schema.md` ya existe, Python crea `<AreaFolder>/` y `<AreaFolder>/_index.md`. Las subcarpetas `Proyectos/`, `Referencias/`, `Reuniones/`, `Decisiones/` y `Notas/` aparecen recién cuando entra una nota de ese tipo.
2. Un tag que no está en `_meta/schema.md` se normaliza, se acepta en la nota y se avisa. El aviso nombra el tag y dice que, si se quiere fijar, hay que sumarlo al esquema.
3. `/organize` emite una `ApprovalCard` por cada nota accionable (`move` o `merge`). No hay tarjeta grupal. `shared/fixtures/*.json` no cambia.

No hay taxonomía nueva, ni aristas nuevas, ni `tag_pending`. El modelo no inventa wikilinks ni rutas. Python filtra.

## Catálogo

`SchemaCatalog.load` lee `_meta/schema.md`. Entiende el formato que escribe el alta (`type: index`, `tags`, `## <área>`, líneas `#tag`) y una edición manual del mismo estilo. Si el archivo no está, el catálogo queda vacío y toda captura nueva cae en `Inbox/`.

`folder_name` sale de la etiqueta del área. No lleva `/`, `..`, `#`, `@` ni un punto al inicio. Se puede leer en español (`Trabajo`, `Personal`). El `id` es el slug de esa etiqueta.

`materialize_area_scaffolding` crea la carpeta y, si no existe, `_index.md` con `type: index`, `title`, `scope` y los marcadores `<!-- assistant:index:start -->` / `<!-- assistant:index:end -->`. No pisa un índice que ya está.

`refresh_area_index` reescribe solo lo que está entre esos marcadores. Agrupa `[[concept_id|Título]]` por subcarpeta. El texto de afuera queda igual. La escritura pasa por `ValidationEngine`, es atómica y no crea `.assistant/backups/`.

## Ruteo

Antes de escribir, `retrieve_candidates` consulta `MemoryEngine` en el namespace `vault` y devuelve hasta cinco notas distintas, sin la que se está clasificando.

`classify_note` hace una llamada JSON (`NoteRoutePlan`). Si no parsea, hay un reintento. Si tampoco, el plan es `create` con `confidence=low` y `note_type=note`.

Después Python recorta el plan:

- `target_concept_id` tiene que estar entre los candidatos. Si no, la acción pasa a `create`.
- `related_concepts` es la intersección con los candidatos.
- `area_id` tiene que estar en el catálogo. Si no, queda vacío y la confianza baja a `low`.
- Los tags se normalizan con `normalize_slug`. Todos entran en la nota. `new_tags` son los que no están en el catálogo.

`confidence=high` con área válida escribe en `<AreaFolder>/<Tipo>/<slug>.md`. `low`, o sin área, escribe en `Inbox/<slug>.md`. Una colisión suma `-2`, `-3`, y no pisa el archivo.

`append` arma `## YYYY-MM-DD — <title>` al final y deja el frontmatter como estaba. Siempre sale una `ApprovalCard` con diff. No se edita una nota existente sin esa tarjeta.

En `conservative` y `agile` (`inbox` libre), un `create` se escribe directo y se refresca el índice del área. En `strict` (`approval_gated`), el `create` también espera tarjeta.

La tool es `capture_note(content, title_hint=None)`. `create_inbox_note` sigue existiendo. La skill `vault-inbox-capture` manda a usar `capture_note` con el texto de la persona, sin frontmatter, rutas ni wikilinks inventados, y a avisar dónde quedó y qué tags son nuevos.

## `/organize`

Hasta diez `.md` de `Inbox/`. Cada una se clasifica otra vez.

- Confianza baja, o un alta sin área: se queda en `Inbox/` y no hay tarjeta.
- Alta con confianza alta: una tarjeta `move` hacia `<Area>/<Tipo>/<slug>.md`.
- Anexo a una nota existente: una tarjeta `merge`.

Aprobar un `move` verifica el hash del origen, escribe el destino, confirma que el archivo está, archiva el origen (`backup` en `.assistant/backups/{command_id}/` y `.trash/`), refresca el índice y marca `dirty`. Un `merge` verifica los dos hashes, actualiza el destino, archiva el origen y refresca el índice. Si el origen cambió, no se escribe. Rechazar no toca `Inbox/`.

`assistant organize [--dry-run] [--limit N]` muestra el plan. Sin `--dry-run` crea las tarjetas. En Telegram, `/organize` es determinista: no llama al chat del modelo. Inbox vacío responde `Inbox está vacío, no hay notas para ordenar.` Si hay notas, manda una tarjeta `ap:`/`rj:` por cada accionable.

## Fuera de esta spec

- No se cambia `concept_id`, `chunk_id` ni `shared/fixtures`.
- No se inicializa Git en el vault.
- El prefijo estático sigue igual entre un turno y el siguiente.
