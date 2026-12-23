---
id: limitations_file_types
title: "Wie viele Dateien kann ich anhängen und welche Formate werden unterstützt?"
category: limitations
keywords:
- Datei
- Upload
- Bild
- PDF
- Dateityp
- Größenlimit
- Formate
- Anhang
- Textdatei
- Codedatei
- "maximale Anzahl Anhänge"
- "wie viele Dateien"
- "Limit pro Nachricht"
- "Textdateien"
- "TXT"
- "maximale Dateigröße"
- "Bilder"
- "PDF-Seiten"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: de
base_source_hash: 0149629119749ffba4bb82df20fd4d76a3db4b6916fcd18c57ea87980e7179aa
---

## Kurzantwort

Sie können **bis zu 16 Anhänge pro Nachricht** senden. Innerhalb dieser Grenze sind höchstens **10 unterschiedliche Text- oder Codedateien, 10 Bilder und 3 PDFs** erlaubt. Zum Beispiel belegen 10 TXT-Dateien, 3 Bilder und 3 PDFs alle 16 Plätze.

## Hinweise

- **Text und Code.** Bis zu 2 MiB pro Datei. Unterstützt werden unter anderem TXT, Markdown, CSV, JSON, XML, HTML, Python, JavaScript, TypeScript, CSS, SQL, YAML, Konfigurationsdateien, Protokolle und Shellskripte. Ab 5.000 auf einmal eingefügten Zeichen entsteht eine TXT-Datei, die für beide Grenzen zählt. Identischer Text zählt im Entwurf nur einmal.
- **Bilder.** Jeweils bis zu 20 MiB und 50 Megapixel vor der Verarbeitung. Sie können Bilder direkt einfügen. Kann Aurvek ein Bild nicht auf das Limit des Anbieters verkleinern, wird es abgelehnt.
- **PDFs.** Jeweils bis zu 25 MiB und insgesamt 1.000 Seiten einschließlich früherer PDFs, die noch im Kontext enthalten sind. Wählen Sie bei Bedarf einen Seitenbereich aus. Anbieter können niedrigere Grenzen setzen.
- Word-Dokumente, Office-Tabellen, Audio, Videos und Archive werden nicht unterstützt.
- Bei xAI (Grok) wird WebP in JPEG umgewandelt. PDF-Anfragen mit GPT oder xAI laufen über OpenRouter.
- Konto und Chat müssen Anhänge erlauben und das Modell muss das Format unterstützen. Bei fehlender Schaltfläche hilft die Administration. Multi-AI und GranSabio unterstützen nur Text.

## Verwandte Artikel

- limitations_unsupported_features
- limitations_free_models
- file_uploads
