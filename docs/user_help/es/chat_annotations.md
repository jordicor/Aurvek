---
id: chat_annotations
title: "Anotaciones inline en mensajes (Añadir al chat)"
category: chat
keywords:
  - "anotaciones"
  - "anotar"
  - "anotaciones inline"
  - "añadir al chat"
  - "anadir al chat"
  - "seleccionar texto"
  - "subrayar texto"
  - "comentar fragmento"
  - "citar texto"
  - "múltiples anotaciones"
  - "pin numerado"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-16
locale: es
base_source_hash: 20d6a072a725039dd4147d82a3f812fb5ac8adec83a0a5875f5c05cdc3057c6a
---

## Respuesta breve

Las anotaciones inline te permiten subrayar uno o varios fragmentos de mensajes ya completados, añadir comentarios opcionales y enviarlos a la IA sin copiar ni pegar. Puedes enviarlas solas o acompañadas de un mensaje o archivos adjuntos, y la IA puede responder citándolas con enlaces interactivos **Anotación N**.

## Pasos

1. Selecciona texto dentro de cualquier mensaje completado (tuyo o del asistente) y pulsa **Añadir al chat** en la barra flotante.
2. En el cuadro emergente sobre el fragmento resaltado, escribe un comentario opcional y pulsa **Enter** (o el botón de confirmación). Usa **Shift+Enter** para salto de línea o **Esc** para cancelar. El texto queda marcado con un pin numerado (`1`, `2`…) y aparece en la píldora **N anotaciones** sobre el compositor.
3. Repite para añadir más fragmentos (hasta 20 por mensaje). Pasa el cursor o haz clic en la píldora para revisar, editar (**Guardar**, **Cancelar** o **Eliminar**) o borrar anotaciones sueltas (el resto se renumera automáticamente), o pulsa **×** para borrarlas todas.
4. Pulsa **Enter** o **Enviar** para enviarlas sin añadir nada más, o escribe antes una instrucción adicional (o adjunta archivos) en el campo de mensaje.
5. Los mensajes enviados muestran una insignia **N anotaciones** interactiva; cuando la IA las cita, pasa el cursor o pulsa en **Anotación N** para ver el fragmento y tu comentario.

## Notas

- Funciona en chats estándar, Multi-IA, Cajón de sastre (un hilo cada vez: envía o borra las pendientes antes de anotar otro hilo) y chat embebido en los 13 temas.
- No está disponible mientras la respuesta se genera en streaming, en vista de solo lectura o administración, ni en chats bloqueados.
- Límites: hasta 20 anotaciones por mensaje, 4.000 caracteres por fragmento o comentario y 60.000 caracteres en total.
- Las anotaciones se indexan en la búsqueda global y se incluyen al exportar a PDF o MP3.

## Relacionado

- chat_bookmarks
- chat_search
- chat_multi_ai
- chat_scratchpad
- chat_export_pdf
