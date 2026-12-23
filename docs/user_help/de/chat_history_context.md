---
id: chat_history_context
title: "Wie viel vom Chatverlauf und welche Zeitangaben sieht die KI?"
category: chat
keywords:
  - "Chatverlauf"
  - "zeitlicher Kontext"
  - "Gedächtnis deaktiviert"
  - "alte Unterhaltungen"
  - "60 Tage"
  - "Token"
  - "Zeitzone"
  - "Datum und Uhrzeit"
  - "wiederholte Anhänge"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: de
base_source_hash: 463c18fe2ec758d43d624ef488f1b411d7ba6ca60216dc2c05fa3d5aa6e27fd9
---

## Kurzantwort

Ohne externen Gedächtnisanbieter nutzt Aurvek den aktuellen Chatverlauf. Die KI erhält die jüngsten aufeinanderfolgenden Nachrichten, die in den Kontext passen. Es gibt keine feste Grenze von 60 Tagen. Sie können einen ein Jahr alten Chat fortsetzen. In einem sehr aktiven Chat finden womöglich nur die letzten Nachrichten Platz.

## Hinweise

- Ältere Nachrichten bleiben sichtbar und durchsuchbar. Wiederholen Sie wichtige Details bei Bedarf in Ihrer nächsten Nachricht. Der lokale Chatverlauf greift weder auf andere Chats zu noch fasst er ausgelassene Nachrichten zusammen.
- Modell, Anweisungen, Werkzeuge, Anhänge und der Platz für die Antwort bestimmen den verfügbaren Umfang. Die Administration kann die Token für den Chatverlauf begrenzen. Ein Benutzerlimit kann diesen Wert nur senken. Null schließt den Verlauf aus.
- Bei wiederholtem Anhängen derselben Datei erhält die KI die neueste Kopie und einen Hinweis anstelle früherer Kopien. Die ursprünglichen Nachrichten bleiben erhalten.
- Unter **Einstellungen → Gedächtnis → Zeitlicher Kontext der Unterhaltung** können Sie die Übermittlung von Datum und Uhrzeit aus dem Verlauf ausschalten. Diese Option ist standardmäßig aktiv. Sie markiert Tageswechsel und Pausen ab zwei Stunden in der Zeitzone Ihres Profils oder in UTC, falls keine festgelegt ist.
- Die Datumsüberschriften im Chat folgen der Ortszeit des Browsers und bleiben auch bei ausgeschalteter Option sichtbar.

## Verwandte Artikel

- chat_search
- file_uploads
- settings_profile
