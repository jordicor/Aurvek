---
id: chat_history_context
title: "Quelle partie de l’historique du chat et quelles dates l’IA reçoit-elle ?"
category: chat
keywords:
  - "historique du chat"
  - "contexte temporel"
  - "mémoire désactivée"
  - "anciennes conversations"
  - "60 jours"
  - "tokens"
  - "fuseau horaire"
  - "dates et heures"
  - "pièces jointes répétées"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: fr
base_source_hash: 463c18fe2ec758d43d624ef488f1b411d7ba6ca60216dc2c05fa3d5aa6e27fd9
---

## Réponse courte

Sans fournisseur de mémoire externe, Aurvek utilise l’historique du chat en cours. L’IA reçoit les messages les plus récents qui tiennent dans le contexte, sans en sauter. Il n’y a pas de seuil fixe de 60 jours. Vous pouvez reprendre un chat vieux d’un an, alors que dans un chat très actif seuls les derniers messages peuvent tenir.

## Remarques

- Les anciens messages restent visibles et accessibles par la recherche. Rappelez à l’IA les détails importants si nécessaire. L’historique du chat ne contient ni extraits des autres chats ni résumé des messages omis.
- Le modèle, les instructions, les outils, les pièces jointes et la place réservée à la réponse déterminent l’espace disponible. L’administrateur peut limiter le nombre de tokens réservés à l’historique du chat. Une limite par utilisateur ne peut que réduire ce plafond. Zéro exclut tout l’historique.
- Si vous joignez plusieurs fois le même fichier, l’IA reçoit la dernière copie et une note à la place des précédentes. Les messages d’origine sont conservés.
- Dans **Paramètres → Mémoire → Contexte temporel de la conversation**, vous pouvez désactiver l’envoi des dates et heures de l’historique à l’IA. Cette option est activée par défaut. Elle signale les changements de jour et les pauses d’au moins deux heures selon le fuseau du profil ou UTC à défaut.
- Les dates affichées dans le chat suivent l’heure locale du navigateur et restent visibles même si vous désactivez cette option.

## Articles associés

- chat_search
- file_uploads
- settings_profile
