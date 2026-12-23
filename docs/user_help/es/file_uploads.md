---
id: file_uploads
title: "Cómo adjuntar archivos y pegar texto largo en el chat"
category: chat
keywords:
  - "subir"
  - "adjuntar"
  - "archivo"
  - "imagen"
  - "PDF"
  - "pegar"
  - "archivo de texto"
  - "archivo de código"
  - "pegar texto largo"
  - "texto pegado"
  - "TXT"
  - "5000 caracteres"
  - "portapapeles"
  - "arrastrar"
  - "duplicados"
  - "recuperar borrador"
  - "fallo de envío"
  - "reintentar"
prerequisites:
  - "Las subidas deben estar activadas y el modelo o modo seleccionado debe admitir el tipo de adjunto"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: es
base_source_hash: d12d313cb86fa9d88489ad67ed58fabe45ca101c3e6a2051dc43267b5650d452
---

## Respuesta breve

Si pegas **5.000 caracteres o más de una sola vez** en un chat que admite archivos, Aurvek crea un TXT numerado, por ejemplo `pasted-text-1.txt`. Si pegas menos caracteres o el chat solo admite texto, el contenido se queda en el cuadro de mensaje.

## Pasos

1. Pega el texto o una imagen con Ctrl+V o Cmd+V. Para adjuntar un PDF, una imagen o un archivo de texto o código, usa **+ → Adjuntar archivos** o arrástralo al chat.
2. Pulsa el nombre del TXT para leerlo como texto plano. Pulsa la **X** para quitar un adjunto antes de enviarlo.
3. Añade una instrucción si quieres y envía el mensaje.

## Notas

- Cada TXT cuenta para el límite de **10 archivos de texto o código distintos** por mensaje, de hasta **2 MiB** cada uno. El máximo total es de **16 adjuntos**. Si superas un límite, reparte los archivos entre varios mensajes o divide el texto.
- Si vuelves a pegar, arrastrar o seleccionar un texto idéntico en el mismo borrador, se resalta el original aunque el nombre sea distinto. Solo cuenta una vez.
- Si el envío falla antes de confirmarse, mantén la página abierta. Se recuperan el borrador y los adjuntos junto con lo que hayas añadido mientras esperabas. Puedes copiar una respuesta parcial. Si se cortó la conexión, comprueba si el mensaje ya aparece antes de reenviarlo. Al recargar se pierde el borrador recuperado.
- Multi-IA y GranSabio solo admiten texto. La conversión automática a TXT tampoco está disponible en chats con suscripción de ChatGPT.

## Relacionado

- plus_menu_overview
- limitations_file_types
