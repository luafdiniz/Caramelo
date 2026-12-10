"""Pure tests for the pudim production-cost reader (lib/sheets.get_custo_producao)
and the consultar_custo_producao tool. Stubs the Ficha_Tecnica read.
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


FICHA_ROWS = [
    ["FICHA TÉCNICA — Médio 500g"],
    ["Custo Alimento/Unid", "R$ 4,46"],
    ["Custo Embalagem/Unid", "R$ 5,35"],
    ["CUSTO TOTAL/UNID", "R$ 9,80"],
    ["Preço de Venda", "R$ 40,00"],
    ["Margem", "75,5%"],
    [],
    ["FICHA TÉCNICA — Grande 1Kg"],
    ["CUSTO TOTAL/UNID", "R$ 19,73"],
    ["Margem", "78,1%"],
    [],
    ["FICHA TÉCNICA — Quadrado 200g"],
    ["CUSTO TOTAL/UNID", "R$ 4,97"],
    ["Preço de Venda", "A DEFINIR"],
]


class _Exec:
    def __init__(self, v): self.v = v
    def execute(self): return {"values": self.v}


class _Values:
    def __init__(self, v): self.v = v
    def get(self, spreadsheetId, range): return _Exec(self.v)


class _Svc:
    def __init__(self, v):
        vals = _Values(v)
        self._ss = type("SS", (), {"values": lambda self: vals})()

    def spreadsheets(self): return self._ss


sheets.get_service = lambda: _Svc(FICHA_ROWS)

print("test_get_custo_producao:")
f500 = sheets.get_custo_producao("X", "500gr")  # "500gr" must normalize to 500g
check("500g found", f500 is not None)
check("500g custo total", f500["custo_total"] == "R$ 9,80")
check("500g alimento", f500["custo_alimento"] == "R$ 4,46")
check("500g embalagem", f500["custo_embalagem"] == "R$ 5,35")
check("500g margem", f500["margem"] == "75,5%")

f1k = sheets.get_custo_producao("X", "1kg")
check("1kg custo total 19,73", f1k and f1k["custo_total"] == "R$ 19,73")

f200 = sheets.get_custo_producao("X", "200g")
check("200g custo total 4,97", f200 and f200["custo_total"] == "R$ 4,97")
check("200g preço A DEFINIR", f200 and f200["preco_venda"] == "A DEFINIR")

check("40g (no ficha) → None", sheets.get_custo_producao("X", "40g") is None)

print("test_consultar_custo_producao tool:")
r = agent._run_read_tool("consultar_custo_producao", {"tamanho": "500g"})
check("tool returns custo_producao", "custo_producao" in r and r["custo_producao"]["custo_total"] == "R$ 9,80")
r2 = agent._run_read_tool("consultar_custo_producao", {"tamanho": "40g"})
check("missing size → erro (not silent)", "erro" in r2)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
