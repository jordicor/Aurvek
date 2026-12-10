---
id: chat_scratchpad
title: "Cajón de sastre (preguntas rápidas aisladas)"
category: chat
keywords:
  - "cajón de sastre"
  - "cajon de sastre"
  - "scratchpad"
  - "preguntas rápidas"
  - "hilos"
  - "contexto aislado"
  - "extraer hilo"
  - "extraer a chat"
  - "doble backspace"
  - "actividad reciente"
  - "orden de creación"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-09
locale: es
base_source_hash: 1c272d8066766e735e2bc68f33377fa48962bc7ab8c3f690abba2d44362f839f
---

## Respuesta breve

El **Cajón de sastre** es un espacio persistente en la parte superior de la barra lateral para preguntas rápidas y aisladas sin llenar tu lista de chats. Cada pregunta nueva empieza sin historial previo, las réplicas se agrupan en un hilo de 1 nivel y puedes extraer cualquier hilo a un chat normal cuando crezca.

## Pasos

1. Pulsa **Cajón de sastre** arriba en la barra lateral. Al entrar o volver, nunca hay un hilo seleccionado para que puedas lanzar una pregunta nueva al instante.
2. Envía tu pregunta. Al terminar la respuesta, el compositor se ancla automáticamente a ese hilo (mostrando la barra superior con `#ID`, vista previa con difuminado y **X**) para que las repreguntas sigan dentro del mismo hilo indentado.
3. Para iniciar una pregunta nueva, pulsa **X** en la barra de respuesta o pulsa **Borrar** (`Backspace`) dos veces con el campo vacío (la primera muestra el aviso de confirmación y la segunda desancla).
4. Para retomar un tema anterior, pulsa **Continuar hilo** (icono de respuesta) en ese hilo o mensaje.
5. Alterna la ordenación en la cabecera entre **Actividad reciente** (por defecto; responder mueve el hilo al final) y **Orden de creación** (los hilos mantienen su posición original). Cada mensaje conserva su hora real.
6. Pulsa **Extraer a chat** para mover el hilo (con sus archivos y medios) a un chat normal del sidebar, dejando un enlace clicable en el cajón. Pulsa **Eliminar hilo** (o **X** en un enlace extraído) para borrarlo.

## Notas

- Si aludes a una duda anterior del cajón, los modelos con herramientas pueden buscar en hilos previos del cajón sin leer tus chats normales.
- El cajón queda excluido de la memoria larga entre chats (Atagia/Mem0) hasta que extraes un hilo a chat normal; sí aparece en búsqueda global y marcadores.
- No disponible en vistas embebidas. En el cajón no se admiten Multi-AI, GranSabio, voz/teléfono, carpetas, ramificación/retroceso clásicos ni WhatsApp, Telegram o dispositivos.

## Relacionado

- chat_incognito
- chat_branching
- chat_search
- chat_bookmarks
