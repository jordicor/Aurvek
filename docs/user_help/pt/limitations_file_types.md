---
id: limitations_file_types
title: "Quantos ficheiros posso anexar e que formatos são aceites?"
category: limitations
keywords:
  - "ficheiro"
  - "carregar"
  - "imagem"
  - "PDF"
  - "tipo"
  - "limite"
  - "formatos suportados"
  - "anexo"
  - "texto"
  - "código"
  - "máximo de anexos"
  - "quantos ficheiros"
  - "limite por mensagem"
  - "ficheiros de texto"
  - "TXT"
  - "tamanho máximo dos ficheiros"
  - "imagens"
  - "páginas PDF"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: pt
base_source_hash: 0149629119749ffba4bb82df20fd4d76a3db4b6916fcd18c57ea87980e7179aa
---

## Resposta breve

Pode enviar **até 16 anexos por mensagem**. Dentro desse total pode incluir no máximo **10 ficheiros distintos de texto ou código, 10 imagens e 3 PDF**. Por exemplo, 10 TXT, 3 imagens e 3 PDF ocupam os 16 lugares.

## Notas

- **Texto e código.** Até 2 MiB por ficheiro. Os formatos aceites incluem TXT, Markdown, CSV, JSON, XML, HTML, Python, JavaScript, TypeScript, CSS, SQL, YAML, configurações, registos e scripts de shell. Colar pelo menos 5 000 caracteres de uma só vez cria um TXT que conta para ambos os limites. Um texto idêntico só conta uma vez no rascunho.
- **Imagens.** Até 20 MiB e 50 megapíxeis cada antes do processamento. Pode colá-las diretamente. O Aurvek rejeita as que não consegue reduzir ao limite do fornecedor.
- **PDF.** Até 25 MiB cada e 1 000 páginas no total, incluindo os PDF anteriores ainda no contexto. Se necessário, selecione um intervalo de páginas. O fornecedor pode impor um limite inferior.
- Documentos Word, folhas de cálculo de escritório, áudio, vídeo e ficheiros comprimidos não são aceites.
- Com a xAI (Grok), as imagens WebP são convertidas em JPEG. Os PDF com GPT ou xAI passam pelo OpenRouter.
- A conta e o chat devem permitir anexos e o modelo deve aceitar o formato. Se faltar o botão, contacte o administrador. Multi-IA e GranSabio só aceitam texto.

## Relacionado

- limitations_unsupported_features
- limitations_free_models
- file_uploads
