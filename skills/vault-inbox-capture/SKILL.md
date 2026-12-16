---
name: vault-inbox-capture
description: >-
  Captura notas rápidas en Inbox/ cuando el usuario quiere volcar una idea,
  un enlace o un pendiente sin clasificarlo. Usar ante pedidos de capturar,
  anotar en la bandeja o dejar una nota rápida en el espacio de notas.
metadata:
  version: "0.1.0"
  author: obsidian-okf-assistant
---

# Captura en Inbox

Usar cuando el usuario trae una idea suelta, un enlace o un pendiente y todavía no corresponde archivarlo en el grafo.

## Cuándo capturar

- Pide anotar, capturar o dejar algo en la bandeja.
- El destino dentro del vault no está definido.
- No hay que modificar notas que ya existen.

## Cómo

1. Crear una nota nueva únicamente bajo `Inbox/`.
2. No mutar rutas fuera de `Inbox/`.
3. No inicializar Git ni correr comandos `git` en el vault.

La escritura la hace código determinista de `okf-vault` (escritura atómica). Esta skill solo decide que el lugar es `Inbox/`.
