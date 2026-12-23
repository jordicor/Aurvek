---
id: limitations_file_types
title: "Cuántos archivos se pueden adjuntar y qué formatos se admiten"
category: limitations
keywords:
  - "archivo"
  - "subir"
  - "imagen"
  - "PDF"
  - "tipo de archivo"
  - "límite de tamaño"
  - "formatos compatibles"
  - "adjunto"
  - "texto"
  - "código"
  - "máximo de adjuntos"
  - "cuántos archivos"
  - "límite por mensaje"
  - "archivos de texto"
  - "TXT"
  - "tamaño máximo"
  - "imágenes"
  - "páginas PDF"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: es
base_source_hash: 0149629119749ffba4bb82df20fd4d76a3db4b6916fcd18c57ea87980e7179aa
---

## Respuesta breve

Puedes enviar **hasta 16 adjuntos por mensaje**. Dentro de ese total caben como máximo **10 archivos de texto o código distintos, 10 imágenes y 3 PDF**. Por ejemplo, 10 TXT, 3 imágenes y 3 PDF ya ocupan las 16 plazas.

## Notas

- **Texto y código.** Hasta 2 MiB por archivo. Se admiten TXT, Markdown, CSV, JSON, XML, HTML, Python, JavaScript, TypeScript, CSS, SQL, YAML, configuraciones, registros y scripts de shell, entre otros. Si pegas al menos 5.000 caracteres de una sola vez, se crea un TXT que cuenta para ambos límites. Repetir el mismo contenido en el borrador solo cuenta una vez.
- **Imágenes.** Hasta 20 MiB y 50 megapíxeles por imagen antes del procesamiento. Puedes pegarlas directamente. Si Aurvek no logra reducirlas al límite del proveedor, las rechaza.
- **PDF.** Hasta 25 MiB por archivo y 1.000 páginas en total, incluidas las de los PDF anteriores que sigan en el contexto. Si te pasas, elige un intervalo de páginas. El proveedor puede imponer un límite menor.
- Word, hojas de cálculo ofimáticas, audio, vídeo y archivos comprimidos quedan fuera de los formatos admitidos.
- Con xAI (Grok), WebP se convierte en JPEG. Los PDF con GPT o xAI se procesan a través de OpenRouter.
- La cuenta y el chat deben permitir adjuntos y el modelo debe admitir el formato. Si falta el botón, consulta al administrador. Multi-IA y GranSabio solo admiten texto.

## Relacionado

- limitations_unsupported_features
- limitations_free_models
- file_uploads
