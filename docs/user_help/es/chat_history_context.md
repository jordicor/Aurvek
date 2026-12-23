---
id: chat_history_context
title: "Qué historial y qué fechas recibe la IA al retomar un chat"
category: chat
keywords:
  - "historial del chat"
  - "contexto temporal"
  - "memoria desactivada"
  - "conversaciones antiguas"
  - "60 días"
  - "tokens"
  - "zona horaria"
  - "fechas y horas"
  - "archivos repetidos"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: es
base_source_hash: 463c18fe2ec758d43d624ef488f1b411d7ba6ca60216dc2c05fa3d5aa6e27fd9
---

## Respuesta breve

Sin proveedor de memoria externa, Aurvek envía a la IA los mensajes consecutivos más recientes que caben en el contexto de la conversación actual. No hay un corte fijo de 60 días. Puedes retomar un chat de hace un año, aunque en un chat muy activo quizá solo quepan los últimos mensajes.

## Notas

- Los mensajes anteriores siguen visibles y se pueden buscar. Si falta un dato importante, recuérdaselo a la IA en tu próximo mensaje. El historial local no consulta otros chats ni resume lo que queda fuera.
- El espacio disponible depende del modelo, las instrucciones, las herramientas, los adjuntos y la respuesta prevista. El administrador puede limitar los tokens del historial. Un límite de usuario solo puede reducirlos y con cero se excluye el historial.
- Si adjuntas el mismo archivo varias veces, la IA recibe el contenido de la copia más reciente y una nota en las anteriores. Los mensajes originales se conservan.
- En **Ajustes → Memoria → Contexto temporal de la conversación** puedes desactivar las fechas y horas del historial que recibe la IA. La opción viene activada. Marca los cambios de día y las pausas de al menos dos horas según la zona horaria de tu perfil o UTC si no has elegido ninguna.
- Los separadores de fecha del chat usan la hora local del navegador y siguen visibles aunque desactives la opción.

## Relacionado

- chat_search
- file_uploads
- settings_profile
