---
id: chat_scratchpad
title: "Rascunho (perguntas rápidas isoladas)"
category: chat
keywords:
  - "rascunho"
  - "scratchpad"
  - "perguntas rápidas"
  - "tópicos"
  - "contexto isolado"
  - "extrair para chat"
  - "backspace"
  - "atividade recente"
  - "ordem de criação"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-09
locale: pt
base_source_hash: 1c272d8066766e735e2bc68f33377fa48962bc7ab8c3f690abba2d44362f839f
---

## Resposta breve

O **Rascunho** é um espaço persistente no topo da barra lateral para perguntas rápidas e isoladas sem encher a lista de chats. Cada nova pergunta começa sem histórico prévio, as respostas ficam num tópico indentado de 1 nível e pode extrair qualquer tópico para uma conversa normal.

## Passos

1. Clique em **Rascunho** no topo da barra lateral. Ao abrir ou regressar, nenhum tópico fica selecionado para iniciar logo uma nova pergunta.
2. Envie a mensagem. Quando a resposta terminar, o compositor fixa-se automaticamente nesse tópico (barra com `#ID`, pré-visualização esbatida e **X**) para continuar no mesmo tópico.
3. Para iniciar uma nova pergunta, clique em **X** na barra ou prima **Backspace** duas vezes com o campo vazio (a primeira mostra o aviso de confirmação; a segunda desvincula).
4. Clique em **Continuar tópico** num tópico ou mensagem anterior para o retomar.
5. Alterne a ordenação no cabeçalho entre **Atividade recente** (predefinição: responder move o tópico para o fim) e **Ordem de criação**. Cada mensagem mantém a hora real.
6. Clique em **Extrair para chat** para mover o tópico (com ficheiros e multimédia) para um chat normal, deixando uma ligação clicável. **Eliminar tópico** remove o tópico ou ligação individual.

## Notas

- Se mencionar uma pergunta anterior do rascunho, os modelos com ferramentas podem pesquisar automaticamente tópicos anteriores do rascunho sem ler os chats normais.
- O rascunho fica excluído da memória entre conversas (Atagia/Mem0) até extrair o tópico para um chat normal; aparece na pesquisa global e nos marcadores.
- Indisponível em vistas incorporadas. Multi-AI, GranSabio, chamadas de voz/telefone, pastas, ramificação/retrocesso clássicos e WhatsApp/Telegram/dispositivos não são suportados.

## Relacionado

- chat_incognito
- chat_branching
- chat_search
- chat_bookmarks
