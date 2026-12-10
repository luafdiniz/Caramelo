"""Pure tests for insumo cost stats (lib/sheets.get_custo_insumo) and the
consultar_custo_insumo read tool. Stubs the sheet reads; computes for real.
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


HISTORY = [
    {"id": "C-001", "data": "2026-11-01", "produto_id": "FOR-002", "fornecedor_id": "FORN-001", "marca": "", "preco_unitario": 6.33},
    {"id": "C-002", "data": "2026-12-01", "produto_id": "FOR-002", "fornecedor_id": "FORN-002", "marca": "", "preco_unitario": 5.90},
    {"id": "C-003", "data": "2026-12-05", "produto_id": "FOR-002", "fornecedor_id": "FORN-001", "marca": "", "preco_unitario": 6.50},
]
sheets.get_service = lambda: object()
sheets.get_compras_by_produto = lambda sid, pid, service=None: (HISTORY if pid == "FOR-002" else [])
sheets.get_fornecedores = lambda sid, service=None: [
    {"id": "FORN-001", "nome": "Maria Chocolate"},
    {"id": "FORN-002", "nome": "Apoio Mineiro"},
]
sheets.get_produtos = lambda sid, service=None: [
    {"id": "FOR-002", "nome": "FORMA PUDIM FAMÍLIA 1,1L"},
]

print("test_get_custo_insumo (stats from Compras):")
c = sheets.get_custo_insumo("X", "FOR-002")
check("found", c is not None)
check("nome resolved", c["nome"] == "FORMA PUDIM FAMÍLIA 1,1L")
check("n_compras = 3", c["n_compras"] == 3)
check("ultimo = 6.50 (most recent)", c["ultimo"] == 6.5)
check("ultima_loja = Maria Chocolate", c["ultima_loja"] == "Maria Chocolate")
check("menor = 5.90", c["menor"] == 5.9)
check("maior = 6.50", c["maior"] == 6.5)
check("media = 6.24", c["media"] == round((6.33 + 5.90 + 6.50) / 3, 2))
check("melhor_loja = Apoio Mineiro (cheapest)", c["melhor_loja"] == "Apoio Mineiro")
check("melhor_preco = 5.90", c["melhor_preco"] == 5.9)

print("test_no_purchases → None:")
check("unknown produto → None", sheets.get_custo_insumo("X", "ALI-999") is None)

print("test_read_tool consultar_custo_insumo:")
r = agent._run_read_tool("consultar_custo_insumo", {"produto_id": "FOR-002"})
check("tool returns custo", "custo" in r and r["custo"]["melhor_loja"] == "Apoio Mineiro")
r2 = agent._run_read_tool("consultar_custo_insumo", {"produto_id": "ALI-999"})
check("no-compras → erro (not silent)", "erro" in r2)
r3 = agent._run_read_tool("consultar_custo_insumo", {})
check("no id/desc → erro", "erro" in r3)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
