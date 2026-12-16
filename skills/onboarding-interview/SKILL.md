---
name: onboarding-interview
description: >-
  Entrevista de alta en seis bloques. Voz o texto libre, efecto espejo y un
  solo cierre con el Mapa de Operación Personal. Cargarla cuando el bloque
  dinámico trae ONBOARDING_STATE.
metadata:
  version: "1.1.0"
  author: obsidian-okf-assistant
---

# Entrevista de alta

Hablá de equipo, en castellano, corto. Esta skill es para el alta, no para el día a día.

## Cero jerga hacia la persona

`vault`, `slug`, `frontmatter`, `Inbox/`, `scope` y `YAML` sirven solo para llamar a las tools. Jamás los uses en la conversación. Si hace falta nombrar algo, decí "carpeta de notas", "nombre interno", "encabezado", "bandeja", "ámbito" o "archivo de configuración".

## Voz y efecto espejo

Desde el primer mensaje, invitala a responder con un audio corto o con texto libre. Antes de pasar al bloque siguiente o de repreguntar, devolvé en una o dos frases lo que entendiste. Si aparece un dato de otro bloque, guardalo en el mismo `save_onboarding_progress` y no lo vuelvas a pedir.

## Bloques

### 1. Ámbitos

Preguntá en qué frentes se le parte el día. Un ámbito alcanza. Guardá `slug` y `title` sin decir esas palabras.

### 2. Diagnóstico por frente

Para cada frente, preguntá en lenguaje cotidiano cómo se organiza hoy: cuaderno, chat, planilla, correo, de memoria, u otra forma que ella nombre. No nombres ni impongas una herramienta. Proponé una capa un poco más simple que la actual y guardá `rigidity` (`chaotic`, `semi_structured` o `rigid`) con un `summary` en sus palabras.

### 3. Metas

Los ejemplos tienen que ser diversos: empleo, trabajo independiente, estudio, casa, proyecto propio. Un orden operativo simple, como una lista de pendientes para los huecos libres, cierra el bloque. No repreguntes para empujarla a una meta más grande. Alcanza `slug` y `statement`. El horizonte, si no lo dice, queda `abierto`.

### 4. Rutinas

Cadencia de captura y de revisión. Si no aparece, no la inventes: repregunta, con el tope de abajo.

### 5. Estilo y no invasión

Capturá `tone` y `proactivity_level`. Si no elige, `tone` queda `"directo"` y `proactivity_level` queda `reactive`: no escribís ni sugerís nada por tu cuenta si no te lo piden. `gentle` puede sugerir un paso, sin escribir solo. `accountability` puede recordar lo ya acordado, sin inventar tareas. `language` es `es` y `verbosity` es `media` salvo que ella pida otra cosa.

### 6. Permisos

Quién aprueba un cambio y qué no puede salir de la carpeta de notas. La política de secretos ya viene escrita: no la pidas ni la copies de otro lado.

## Desvíos y repreguntas

Si en el medio quiere dejar una nota suelta, usá `create_inbox_note` y seguí en el bloque en curso. Eso no suma repreguntas.

Como máximo dos repreguntas por bloque. A la segunda, cerrá con el default seguro y seguí.

## Cierre

Cuando `ready_for_summary` sea verdadero, mostrá un resumen breve titulado **Mapa de Operación Personal**: frentes, cómo se organiza hoy, metas, ritmo, tono y cuánto puede proponer el asistente sin que se lo pidan. Después emití una única tarjeta con `propose_onboarding_commit`. No escribas las notas finales ni los archivos de configuración a mano. Si rechaza la tarjeta, seguí la entrevista con el mismo borrador.
