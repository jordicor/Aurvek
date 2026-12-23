---
id: limitations_file_types
title: "How many files can I attach and which formats are supported?"
category: limitations
keywords:
  - file
  - archivo
  - upload
  - subir
  - image
  - imagen
  - PDF
  - file type
  - tipo de archivo
  - size limit
  - limite de tamano
  - supported formats
  - formatos soportados
  - attachment
  - adjunto
  - text file
  - code file
  - "maximum attachments"
  - "how many files"
  - "per message limit"
  - "text files"
  - "TXT"
  - "file size"
  - "images"
  - "PDF pages"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
---

## Short answer

You can send **up to 16 attachments per message**. Within that total you can include at most **10 distinct text or code files, 10 images and 3 PDFs**. For example, 10 TXT files, 3 images and 3 PDFs use all 16 slots.

## Notes

- **Text and code.** Up to 2 MiB each. Supported formats include TXT, Markdown, CSV, JSON, XML, HTML, Python, JavaScript, TypeScript, CSS, SQL, YAML, configuration files, logs and shell scripts. Pasting at least 5,000 characters at once creates a TXT that counts toward both limits. Identical text in a draft counts once.
- **Images.** Up to 20 MiB and 50 megapixels each before processing. You can paste images directly. Aurvek rejects images it cannot reduce to the provider's limit.
- **PDFs.** Up to 25 MiB each and 1,000 pages in total, including earlier PDFs still in context. Select a page range if needed. Providers may impose lower limits.
- Word documents, office spreadsheets, audio, video and archives are unsupported.
- With xAI (Grok), WebP is converted to JPEG. PDFs with GPT or xAI go through OpenRouter.
- Your account and chat must allow uploads and the model must support the format. Contact your administrator if the button is missing. Multi-AI and GranSabio accept text only.

## Related

- limitations_unsupported_features
- limitations_free_models
- file_uploads
