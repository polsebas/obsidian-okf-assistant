# Obsidian OKF Assistant

El plugin habla con la API local. No modifica ni borra notas del vault.

## Compilar

```bash
cd plugins/obsidian
npm ci
npm run typecheck
npm run test
npm run build
```

`npm run build` escribe `main.js` al lado de `manifest.json` y `styles.css`.

## Instalar en el vault

Copiá o enlazá estos tres archivos en `.obsidian/plugins/obsidian-okf-assistant/`:

- `manifest.json`
- `main.js`
- `styles.css`

En Obsidian: Ajustes → Plugins de la comunidad → activar **Obsidian OKF Assistant**.

## API local

Desde la raíz del repositorio, con el vault y Ollama configurados en `.env`:

```bash
uv run python -m obsidian_okf_assistant.channels.local_api
```

Por defecto escucha en `http://127.0.0.1:18421`. Si definís `ASSISTANT_API_TOKEN`, pegá el mismo valor en los ajustes del plugin. Si queda vacío, el plugin no manda el header.
