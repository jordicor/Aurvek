---
id: chat_annotations
title: "Inline-Anmerkungen in Nachrichten (Zum Chat hinzufügen)"
category: chat
keywords:
  - "Anmerkungen"
  - "anmerken"
  - "Inline-Anmerkungen"
  - "Zum Chat hinzufügen"
  - "Text markieren"
  - "Textstelle kommentieren"
  - "zitieren"
  - "mehrere Anmerkungen"
  - "Nummerierter Pin"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-16
locale: de
base_source_hash: 20d6a072a725039dd4147d82a3f812fb5ac8adec83a0a5875f5c05cdc3057c6a
---

## Kurzantwort

Mit Inline-Anmerkungen markieren Sie eine oder mehrere Textstellen in abgeschlossenen Chatnachrichten, fügen optionale Kommentare hinzu und senden sie ohne Kopieren und Einfügen an die KI. Sie lassen sich allein oder zusammen mit eigenem Text oder Anhängen senden, und die KI kann über anklickbare **Anmerkung N**-Badges auf sie verweisen.

## Schritte

1. Markieren Sie Text in einer abgeschlossenen Nutzer- oder Assistentennachricht und klicken Sie auf **Zum Chat hinzufügen**.
2. Geben Sie im Popover über der Markierung einen optionalen Kommentar ein und drücken Sie **Enter** (oder das Häkchen) zum Bestätigen. **Shift+Enter** fügt einen Zeilenumbruch ein, **Esc** bricht ab. Die Stelle erhält einen nummerierten Pin (`1`, `2`, …) und erscheint als Pill **N Anmerkungen** über dem Eingabefeld.
3. Wiederholen Sie dies für weitere Stellen (bis zu 20 pro Nachricht). Per Hover oder Klick auf die Pill lassen sich Einträge prüfen, bearbeiten (**Speichern**, **Abbrechen**, **Löschen**) oder einzeln entfernen (die übrigen nummerieren sich automatisch neu); **×** löscht alle.
4. Drücken Sie **Enter** oder **Senden**, um nur die Anmerkungen zu senden, oder schreiben Sie vorher eine zusätzliche Anweisung (bzw. hängen Sie Dateien an).
5. Gesendete Nachrichten zeigen ein **N Anmerkungen**-Badge zum Prüfen; in KI-Antworten zeigen Hover oder Klick auf **Anmerkung N** Textstelle und Kommentar.

## Hinweise

- Funktioniert in Standard-Chats, Multi-KI, Scratchpad (ein Thread gleichzeitig: erst senden oder löschen, bevor ein anderer Thread annotiert wird) und im eingebetteten Webchat in allen 13 Designs.
- Nicht verfügbar während laufendem Streaming, in Schreibschutz-/Admin-Ansichten oder gesperrten Chats.
- Limits: bis zu 20 Anmerkungen pro Nachricht, 4.000 Zeichen je Auswahl oder Kommentar, 60.000 Zeichen gesamt.
- Anmerkungen sind in der globalen Nachrichtensuche sowie in PDF- und MP3-Exporten enthalten.

## Verwandte Artikel

- chat_bookmarks
- chat_search
- chat_multi_ai
- chat_scratchpad
- chat_export_pdf
