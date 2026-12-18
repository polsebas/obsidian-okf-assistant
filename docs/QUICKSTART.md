# Empezar

Esto es un asistente para tus notas. Vive en tu computadora. Podés hablarle por Telegram, con un audio corto o por texto, y las notas quedan en una carpeta que podés abrir después con Obsidian.

## Qué necesitás instalado

1. [Ollama](https://ollama.com/), con un modelo de chat. En una terminal:

   ```bash
   ollama pull qwen3:8b
   ```

   Si Ollama no está abierto, abrí la aplicación o corré `ollama serve`.

2. [uv](https://docs.astral.sh/uv/getting-started/installation/), que instala el programa. No hace falta saber Python.

## El bot de Telegram, en dos minutos

1. En Telegram, hablá con [@BotFather](https://t.me/BotFather).
2. Mandá `/newbot` y seguí las preguntas. Te da un token: es una clave larga. No la pases a nadie.
3. La primera vez que arranques, el programa pregunta si querés conectar Telegram. Pegá el token y, cuando te lo pida, escribinos desde el bot para anotar tu número. Solo vos vas a poder usarlo.

## Siempre el mismo comando

En la carpeta del proyecto:

```bash
./start.sh
```

La primera vez prepara lo que falta y te pregunta dónde van las notas. Si no tenés una carpeta, te crea una. Después queda escuchando Telegram y, en esta computadora, la conexión para Obsidian.

Para frenar: `Ctrl+C`. Para volver a empezar: otra vez `./start.sh`.

## El primer audio

Cuando el bot te salude, contale cómo se reparte tu semana. Podés mandar un audio corto. Nombrá cada trabajo o proyecto por separado, qué temas de casa querés aparte, y dos o tres cosas que solés anotar. Te muestra un esquema. Si te cierra, decí `listo` y aprobá la tarjeta.

## El día a día, por voz

- «Anotá que mañana llamo al cliente por el presupuesto.»
- «Recordame el viernes a las 9 que vence el trámite.»
- «Guardá esta idea: separar las notas de casa de las del trabajo.»
- `/organize` ordena lo que quedó suelto en la bandeja.
- «Cambiá hip a agip» corrige un nombre mal escrito y las menciones que lo acompañan. Te llega una tarjeta: nada se renombra hasta que la apruebes.

Otros comandos del bot: `/tasks`, `/done`, `/reminders`, `/cancel`, `/cards`, `/sync`, `/audit`.

## Ver las notas en Obsidian

No hace falta el primer día. Cuando quieras, abrí Obsidian y elegí como bóveda la carpeta de notas que te mostró el arranque. El programa tiene que estar corriendo (`./start.sh`) si vas a usar el plugin. Sin eso, las notas igual se leen: son archivos comunes.
