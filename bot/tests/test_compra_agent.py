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
check("unmatched item flagged", "vou pular" in msg)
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

print("test_model_produto_id_wins (semantic pick overrides fuzzy):")
sheets.get_produtos = lambda sid, service=None: PRODUTOS
# descricao 'leite' would fuzzy-match ALI-001, but the model picked ALI-002
pend4, _ = agent._compra_pending_and_confirm({
    "itens": [{"produto_id": "ali-002", "descricao": "leite", "qtde_embalagens": 1, "preco_total": 6}],
    "fornecedor": "apoio",
})
check("model's produto_id used (ALI-002)", pend4 and pend4["matched"][0]["produto_id"] == "ALI-002")
check("confidence alta on model pick", pend4 and pend4["matched"][0]["confidence"] == "alta")
# bogus produto_id falls back to fuzzy on the descricao
pend5, _ = agent._compra_pending_and_confirm({
    "itens": [{"produto_id": "ZZZ-999", "descricao": "leite condensado", "qtde_embalagens": 1, "preco_total": 6}],
})
check("bogus id → fuzzy fallback (ALI-001)", pend5 and pend5["matched"][0]["produto_id"] == "ALI-001")


print("test_cadastro_insumo_novo:")
sheets.get_produtos = lambda sid, service=None: PRODUTOS
created = []
sheets.create_produto = lambda sid, nome, categoria, service=None: (
    created.append((nome, categoria)) or "EMB-099"
)
args_n = {
    "itens": [
        {"descricao": "sacola kraft", "categoria": "EMB", "qtde_embalagens": 1, "preco_total": 2.0},
        {"produto_id": "ALI-001", "descricao": "leite condensado", "qtde_embalagens": 1, "preco_total": 6.0},
    ],
    "fornecedor": "apoio",
}
pendN, msgN = agent._compra_pending_and_confirm(args_n)
check("novo item detected", pendN and len(pendN["novos"]) == 1)
check("matched also present", pendN and len(pendN["matched"]) == 1)
check("confirm shows 🆕", "🆕" in msgN)
check("confirm mentions cadastro", "cadastrad" in msgN.lower())
callsN = []
sheets.append_compra = lambda *a, **k: (callsN.append(k) or f"C-{len(callsN):03d}")
idsN = agent._commit_compra(pendN)
check("create_produto called once (EMB)", len(created) == 1 and created[0][1] == "EMB")
check("two rows written (matched + novo)", len(callsN) == 2)
check("novo row uses new id EMB-099", any(c["produto_id"] == "EMB-099" for c in callsN))

print("test_unmatched_without_categoria_still_skipped:")
sheets.get_produtos = lambda sid, service=None: PRODUTOS
pendS, _ = agent._compra_pending_and_confirm({
    "itens": [
        {"produto_id": "ALI-001", "descricao": "leite condensado", "qtde_embalagens": 1, "preco_total": 6.0},
        {"descricao": "treco misterioso", "qtde_embalagens": 1, "preco_total": 1.0},
    ],
})
check("no-categoria item not created", pendS and not pendS.get("novos"))
check("matched still there", pendS and len(pendS["matched"]) == 1)


print("test_heal_duplicate_id:")


class _Exec:
    def __init__(self, v): self.v = v
    def execute(self): return self.v


class _Values:
    def __init__(self, col, updates): self.col = col; self.updates = updates
    def get(self, spreadsheetId, range): return _Exec({"values": [[c] for c in self.col]})
    def update(self, spreadsheetId, range, valueInputOption, body):
        self.updates.append((range, body["values"][0][0])); return _Exec({})


class _Svc:
    def __init__(self, col):
        self.updates = []
        self._v = _Values(col, self.updates)

    def spreadsheets(self):
        v = self._v
        return type("SS", (), {"values": lambda self: v})()


RESP = lambda row: {"updates": {"updatedRange": f"Pedidos!A{row}:O{row}"}}

s1 = _Svc(["id", "PED-001", "PED-002"])
r1 = sheets.heal_duplicate_id(s1, "X", "Pedidos", RESP(3), "PED-002", "PED")
check("unique id kept", r1 == "PED-002" and not s1.updates)

s2 = _Svc(["id", "PED-002", "PED-002"])  # dup; my row (3) is the later one
r2 = sheets.heal_duplicate_id(s2, "X", "Pedidos", RESP(3), "PED-002", "PED")
check("later duplicate renumbered to PED-003", r2 == "PED-003")
check("renumber wrote to my row A3", s2.updates == [("Pedidos!A3", "PED-003")])

s3 = _Svc(["id", "PED-002", "PED-002"])  # dup; my row (2) is the earliest → keep
r3 = sheets.heal_duplicate_id(s3, "X", "Pedidos", RESP(2), "PED-002", "PED")
check("earliest occurrence keeps id", r3 == "PED-002" and not s3.updates)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
