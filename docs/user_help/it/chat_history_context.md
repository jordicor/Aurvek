---
id: chat_history_context
title: "Quale parte della cronologia della chat vede l’IA e quali date riceve?"
category: chat
keywords:
  - "cronologia chat"
  - "contesto temporale"
  - "memoria disattivata"
  - "vecchie conversazioni"
  - "60 giorni"
  - "token"
  - "fuso orario"
  - "date e orari"
  - "allegati ripetuti"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: it
base_source_hash: 463c18fe2ec758d43d624ef488f1b411d7ba6ca60216dc2c05fa3d5aa6e27fd9
---

## Risposta breve

Senza un fornitore di memoria esterna, Aurvek usa la cronologia della chat attuale. Invia gli ultimi messaggi consecutivi che rientrano nel contesto. Non c’è una scadenza fissa di 60 giorni. Puoi riprendere una chat di un anno fa, mentre in una chat molto attiva potrebbe esserci spazio solo per gli ultimi messaggi.

## Note

- I messaggi precedenti restano visibili e ricercabili. Se manca un dettaglio importante, ricordalo all’IA nel prossimo messaggio. La cronologia della chat non include altre conversazioni o riassunti dei messaggi esclusi.
- Lo spazio dipende dal modello, dalle istruzioni, dagli strumenti, dagli allegati e dallo spazio riservato alla risposta. L’amministratore può limitare i token riservati alla cronologia della chat. Un limite per utente può solo ridurre il valore applicabile. Zero esclude la cronologia.
- Se alleghi più volte lo stesso file, l’IA riceve la copia più recente e una nota al posto delle precedenti. I messaggi originali restano intatti.
- In **Impostazioni → Memoria → Contesto temporale della conversazione** puoi disattivare l’invio di date e orari della cronologia all’IA. L’opzione è attiva per impostazione predefinita. Segnala i cambi di giorno e le pause di almeno due ore nel fuso orario del profilo o in UTC se non impostato.
- Le date visualizzate nella chat seguono l’ora locale del browser e restano visibili anche se disattivi l’opzione.

## Articoli correlati

- chat_search
- file_uploads
- settings_profile
