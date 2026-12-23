---
id: limitations_file_types
title: "Quanti file posso allegare e quali formati sono supportati?"
category: limitations
keywords:
  - "file"
  - "caricare"
  - "immagine"
  - "PDF"
  - "tipo di file"
  - "limite dimensione"
  - "formati supportati"
  - "allegato"
  - "file di testo"
  - "file di codice"
  - "numero massimo di allegati"
  - "quanti file"
  - "limite per messaggio"
  - "TXT"
  - "dimensione massima dei file"
  - "immagini"
  - "pagine PDF"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: it
base_source_hash: 0149629119749ffba4bb82df20fd4d76a3db4b6916fcd18c57ea87980e7179aa
---

## Risposta breve

Puoi inviare **fino a 16 allegati per messaggio**. Entro questo totale puoi includere al massimo **10 file distinti di testo o di codice, 10 immagini e 3 PDF**. Ad esempio, 10 TXT, 3 immagini e 3 PDF occupano tutti e 16 i posti.

## Note

- **Testo e codice.** Fino a 2 MiB per file. Sono supportati TXT, Markdown, CSV, JSON, XML, HTML, Python, JavaScript, TypeScript, CSS, SQL, YAML, configurazioni, registri e script di shell, tra gli altri. Incollando almeno 5.000 caratteri in una volta crei un TXT che conta per entrambi i limiti. Un testo identico conta una sola volta nella bozza.
- **Immagini.** Fino a 20 MiB e 50 megapixel ciascuna prima dell’elaborazione. Puoi incollarle direttamente. Aurvek rifiuta quelle che non riesce a ridurre al limite del fornitore.
- **PDF.** Fino a 25 MiB ciascuno e 1.000 pagine in totale, inclusi i PDF precedenti ancora nel contesto. Se necessario, seleziona un intervallo di pagine. Il fornitore può imporre limiti inferiori.
- Documenti Word, fogli di calcolo da ufficio, audio, video e archivi compressi non sono supportati.
- Con xAI (Grok) le immagini WebP vengono convertite in JPEG. I PDF con GPT o xAI passano da OpenRouter.
- L’account e la chat devono consentire gli allegati e il modello deve supportare il formato. Se manca il pulsante, contatta l’amministratore. Multi-IA e GranSabio accettano solo testo.

## Articoli correlati

- limitations_unsupported_features
- limitations_free_models
- file_uploads
