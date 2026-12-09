# Sessão 2026-12-09 — Pedidos (encomendas de Natal) no bot

Fornada de Natal: a Luiza precisava registrar pedidos (nome, endereço, qtde,
pagamento, entrega/retirada, dia + faixa de horário) mandando pro bot.

## Decisões
- **Fluxo conversacional** (não formulário rígido): o bot entende o recado,
  pergunta o que falta, e **confirma antes de gravar** (pedido é importante).
- **Modelo: `gemini-2.5-pro`** (só pro parser de pedido; os outros fluxos seguem
  no Flash). A Luiza pediu Pro "pela privacidade" — corrigido: privacidade vem
  de **ligar billing** (tier pago), não do modelo; vale pra Flash ou Pro igual.
  Ela vai ligar o billing (passo dela na conta Google).
- **Custo**: no volume dela a fornada inteira custa ~R$2-3; controle = alerta
  nativo de budget no Google Cloud (R$20). Auto-decair de modelo foi descartado
  como over-engineering (opção A).

## O que foi construído
- `bot/lib/pedido.py` — camada de dados da aba `Pedidos` (create/get/set_status,
  ensure), + puros: `missing_fields` (endereço só obrigatório se entrega),
  `compute_valor` (soma pelos preços da aba Tamanhos), `get_tamanho_precos`,
  `_norm_size`.
- `bot/lib/gemini.py` — `parse_pedido()` em `PEDIDO_MODEL = gemini-2.5-pro`
  (texto / áudio transcrito / imagem; resolve datas relativas).
- `bot/lib/pedido_flow.py` — orquestração conversacional: rascunho em `_BotState`
  (flow="pedido"), merge (fill-blank na coleta, overwrite na correção), pergunta
  campo faltante, card de confirmação, callbacks `pconf`/`pedit`/`pcancel`,
  `/pedidos` lista abertos.
- `bot/api/webhook.py` — roteamento: rascunho de pedido captura texto/áudio/foto
  (antes de compra); NL "pedido…" inicia; comandos `/pedido` `/pedidos`;
  `/cancel` e callbacks ligados.
- `bot/tests/test_pedido.py` — 17 checks (puros).

## Esquema aba `Pedidos` (auto-criada)
id | data_pedido | cliente_nome | contato | itens | qtde_total | valor_total |
forma_pagamento | pago | tipo | endereco | data_entrega | faixa_horario |
status | notas

## Status
- Testes: pedido 17/17, feira 31/31, frete 25/25, nfe 32/32, scanner 18/18.
- Aba Pedidos criada na planilha; preços lidos (500g=45, 1kg=90; 200g/40g sem
  preço — avisar a Luiza se for vender esses no Natal).
- Deploy: push na main → Vercel redeploya o webhook.

## Pendências / notas
- **Billing**: a Luiza precisa ligar o tier pago na key do Gemini (privacidade +
  tira limite). Sem billing, o Pro pode bater limite do free tier e dar erro.
- Foto só entra em pedido se já houver rascunho aberto (foto "solta" continua
  sendo nota de compra). Decisão de escopo.
- 200g e 40g sem preço em Tamanhos → valor fica parcial e o card avisa.
