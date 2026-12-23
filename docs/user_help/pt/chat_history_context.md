---
id: chat_history_context
title: "Que parte do histórico do chat e que datas recebe a IA?"
category: chat
keywords:
  - "histórico do chat"
  - "contexto temporal"
  - "memória desativada"
  - "conversas antigas"
  - "60 dias"
  - "tokens"
  - "fuso horário"
  - "datas e horas"
  - "anexos repetidos"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: pt
base_source_hash: 463c18fe2ec758d43d624ef488f1b411d7ba6ca60216dc2c05fa3d5aa6e27fd9
---

## Resposta breve

Sem fornecedor de memória externa, o Aurvek usa o histórico do chat atual. Envia as mensagens consecutivas mais recentes que cabem no contexto. Não há um limite fixo de 60 dias. Pode retomar um chat de há um ano, embora num chat muito ativo possam caber apenas as últimas mensagens.

## Notas

- As mensagens anteriores continuam visíveis e pesquisáveis. Se faltar um pormenor importante, recorde-o à IA na próxima mensagem. O histórico do chat não inclui outros chats nem resumos das mensagens omitidas.
- O espaço disponível depende do modelo, instruções, ferramentas, anexos e espaço reservado para a resposta. O administrador pode limitar os tokens reservados ao histórico do chat. Um limite por utilizador apenas pode reduzir esse valor. Zero exclui o histórico.
- Se anexar o mesmo ficheiro várias vezes, a IA recebe a cópia mais recente e uma nota no lugar das anteriores. As mensagens originais são preservadas.
- Em **Definições → Memória → Contexto temporal da conversa**, pode desativar o envio das datas e horas do histórico à IA. A opção está ativa por predefinição. Assinala mudanças de dia e pausas de pelo menos duas horas no fuso horário do perfil ou em UTC se não estiver definido.
- As datas apresentadas no chat usam a hora local do navegador e continuam visíveis mesmo que desative a opção.

## Relacionado

- chat_search
- file_uploads
- settings_profile
