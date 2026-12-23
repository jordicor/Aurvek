---
id: limitations_file_types
title: "Combien de fichiers peut-on joindre et quels formats sont acceptés ?"
category: limitations
keywords:
  - "fichier"
  - "téléverser"
  - "image"
  - "PDF"
  - "type de fichier"
  - "taille maximale"
  - "formats pris en charge"
  - "pièce jointe"
  - "fichier texte"
  - "fichier de code"
  - "nombre maximal de pièces jointes"
  - "combien de fichiers"
  - "limite par message"
  - "fichiers texte"
  - "TXT"
  - "taille maximale des fichiers"
  - "images"
  - "pages PDF"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: fr
base_source_hash: 0149629119749ffba4bb82df20fd4d76a3db4b6916fcd18c57ea87980e7179aa
---

## Réponse courte

Vous pouvez envoyer **16 pièces jointes par message** au maximum. Dans ce total, les limites sont de **10 fichiers texte ou de code distincts, 10 images et 3 PDF**. Par exemple, 10 TXT, 3 images et 3 PDF utilisent les 16 places.

## Remarques

- **Texte et code.** Jusqu’à 2 Mio par fichier. Les formats acceptés incluent TXT, Markdown, CSV, JSON, XML, HTML, Python, JavaScript, TypeScript, CSS, SQL, YAML, configurations, journaux et scripts shell. Coller au moins 5 000 caractères à la fois crée un TXT qui compte dans les deux limites. Un texte identique ne compte qu’une fois dans le brouillon.
- **Images.** Jusqu’à 20 Mio et 50 mégapixels chacune avant traitement. Vous pouvez les coller directement. Aurvek rejette celles qu’il ne peut pas réduire à la limite du fournisseur.
- **PDF.** Jusqu’à 25 Mio chacun et 1 000 pages au total, y compris les PDF précédents encore dans le contexte. Au besoin, sélectionnez une plage de pages. Le fournisseur peut imposer une limite inférieure.
- Les documents Word, feuilles de calcul bureautiques, fichiers audio et vidéo et archives ne sont pas pris en charge.
- Avec xAI (Grok), les images WebP sont converties en JPEG. Les PDF avec GPT ou xAI passent par OpenRouter.
- Le compte et le chat doivent autoriser les pièces jointes et le modèle doit accepter le format. Si le bouton manque, contactez l’administrateur. Multi-IA et GranSabio acceptent uniquement le texte.

## Articles associés

- limitations_unsupported_features
- limitations_free_models
- file_uploads
