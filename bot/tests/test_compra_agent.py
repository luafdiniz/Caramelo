"""Pure tests for the conversational compra path in lib/agent.py.

Stubs the catalog (get_produtos/get_fornecedores) and the write (append_compra /
distribute_frete_desconto / get_service), but uses the REAL matcher against the
stub catalog. No network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SPREADSHEET_ID", "TEST")

from lib import agent, sheets  # noqa: E402

PASS = FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}")


# --- stub catalog (real matcher runs against this) ---
PRODUTOS = [
    {"id": "ALI-001", "nome": "LEITE CONDENSADO 395G", "marca_padrao": "CEMIL"},
    {"id": "ALI-002", "nome": "AÇÚCAR REFINADO DOÇUCAR 1KG", "marca_padrao": "UNIÃO"},
]
FORNECEDORES = [{"id": "FORN-007", "nome": "Apoio Mineiro"}]

sheets.get_produtos = lambda sid, service=None: PRODUTOS
sheets.get_fornecedores = lambda sid, service=None: FORNECEDORES

print("test_compra_pending_and_confirm:")
args = {
    "itens": [
        {"descricao": "leite condensado", "qtde_embalagens": 2, "preco_total": 13.00},
        {"descricao": "treco desconhecido xyz", "qtde_embalagens": 1, "preco_total": 5},
    ],
    "fornecedor": "apoio",
    "frete": 0,
    "desconto": 0,
}
pend, msg = agent._compra_pending_and_confirm(args)
check("pending built", pend is not None)
check("exactly 1 matched", pend and len(pend["matched"]) == 1)
check("matched item is ALI-001", pend and pend["matched"][0]["produto_id"] == "ALI-001")
check("marca_padrao filled from catalog", pend and pend["matched"][0]["marca"] == "CEMIL")
check("fornecedor matched to FORN-007", pend and pend["forn_id"] == "FORN-007")
check("confirm shows product name", "LEITE CONDENSADO 395G" in msg)
check("confirm shows price in BRL", "R$ 13,00" in msg)
check("unmatched item flagged", "Fora do catálogo" in msg)
check("asks for sim", "sim" in msg.lower())

print("test_commit_compra (writes one row per matched item, with rateio):")
calls = []
sheets.get_service = lambda: object()
sheets.append_compra = lambda *a, **k: (calls.append(k) or f"C-{len(calls):03d}")
ids = agent._commit_compra(pend)
check("one row written", len(ids) == 1)
check("Compra_ID returned", ids == ["C-001"])
check("produto_id passed through", calls[0]["produto_id"] == "ALI-001")
check("preco_total passed through", calls[0]["preco_total"] == 13.0)
check("fornecedor_id passed through", calls[0]["fornecedor_id"] == "FORN-007")

print("test_frete_rateio (frete split across 2 items):")
sheets.get_produtos = lambda sid, service=None: PRODUTOS
args2 = {
    "itens": [
        {"descricao": "leite condensado", "qtde_embalagens": 1, "preco_total": 6.00},
        {"descricao": "açúcar doçucar", "qtde_embalagens": 1, "preco_total": 6.00},
    ],
    "fornecedor": "apoio", "frete": 4, "desconto": 0,
}
pend2, _ = agent._compra_pending_and_confirm(args2)
check("2 matched", pend2 and len(pend2["matched"]) == 2)
calls2 = []
sheets.append_compra = lambda *a, **k: (calls2.append(k) or f"C-{len(calls2):03d}")
# real distribute_frete_desconto runs (pure function)
ids2 = agent._commit_compra(pend2)
check("two rows written", len(ids2) == 2)
total_efetivo = round(sum(c["preco_total"] for c in calls2), 2)
check("rateio: 6+6+4 frete = 16 total", total_efetivo == 16.00)
check("frete stored on each row", all(c["frete"] == 4 for c in calls2))

print("test_no_match_returns_none:")
pend3, msg3 = agent._compra_pending_and_confirm(
    {"itens": [{"descricao": "zzz nada a ver", "qtde_embalagens": 1, "preco_total": 1}]}
)
check("no match → pending None", pend3 is None)
check("message explains", "catálogo" in msg3.lower())

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
