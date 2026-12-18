---
name: vault-inbox-capture
description: >-
  Guarda lo que la persona quiere anotar. Usar ante un pedido de capturar,
  anotar o dejar una nota. Python elige la carpeta.
metadata:
  version: "0.2.0"
  author: obsidian-okf-assistant
---

# Captura de notas

Usar `capture_note` con el texto limpio de la persona. No inventes frontmatter, rutas ni wikilinks.

## Cómo

1. Llamar a `capture_note(content=..., title_hint=...)` con lo que dijo, sin armar el archivo.
2. Decir en una frase dónde quedó (`source_path`).
3. Si `new_tags` no está vacío, avisar: `Agregué el tag nuevo `#tag`; si querés fijarlo sumalo a `_meta/schema.md`.

`create_inbox_note` queda para una nota que ya está armada y va directo a `Inbox/`. No edites una nota existente: eso lo resuelve la tarjeta.
