"""Pure tests for the on-demand scanner read: latest_scan_for_scanner (recent-round
cheapest per site) and the consultar_scanner read tool. Stubs sheet reads.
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


# supernosso has an OLD reading (should drop out of the 36h window) and a recent
# one; apoio is the recent cheapest; ml row is 0 (skip).
OBS = [
    {"timestamp": "2026-12-01T10:00:00", "site": "supernosso", "preco_unidade": "6,99", "disponivel": "TRUE"},
    {"timestamp": "2026-12-05T10:00:00", "site": "supernosso", "preco_unidade": "6,50", "disponivel": "TRUE"},
    {"timestamp": "2026-12-05T10:05:00", "site": "apoio", "preco_unidade": "5,99", "disponivel": "TRUE"},
    {"timestamp": "2026-12-05T10:06:00", "site": "ml", "preco_unidade": "0", "disponivel": "TRUE"},
]
sheets.get_service = lambda: object()
sheets.get_precos_observados_by_scanner = lambda sid, scid, service=None: OBS

print("test_latest_scan_for_scanner:")
L = sheets.latest_scan_for_scanner("X", "SC-1")
check("found", L is not None)
check("two sites in recent round", set(L["por_site"]) == {"supernosso", "apoio"})
check("old supernosso 6.99 excluded by window", L["por_site"]["supernosso"] == 6.5)
check("ml (0) skipped", "ml" not in L["por_site"])
check("cheapest = apoio", L["melhor_site"] == "apoio")
check("cheapest price = 5.99", L["melhor_preco"] == 5.99)

print("test_consultar_scanner tool:")
sheets.get_scanners_for_insumo = lambda sid, iid, service=None: (
    [{"scanner_id": "SC-1", "ativo": True, "termo_busca": "leite condensado"}] if iid == "ALI-001" else []
)
sheets.get_produtos = lambda sid, service=None: [{"id": "ALI-001", "nome": "LEITE CONDENSADO 395G"}]

r = agent._run_read_tool("consultar_scanner", {"produto_id": "ALI-001"})
check("returns scanner data", "scanner" in r)
check("insumo name resolved", r.get("scanner", {}).get("insumo") == "LEITE CONDENSADO 395G")
check("result has cheapest apoio", r["scanner"]["resultados"][0]["melhor_site"] == "apoio")

r2 = agent._run_read_tool("consultar_scanner", {"produto_id": "ALI-999"})
check("not-monitored → erro (not silent)", "erro" in r2 and "monitor" in r2["erro"].lower())

r3 = agent._run_read_tool("consultar_scanner", {})
check("no id/desc → erro", "erro" in r3)

print("test_no_recent_reading:")
sheets.get_precos_observados_by_scanner = lambda sid, scid, service=None: []
r4 = agent._run_read_tool("consultar_scanner", {"produto_id": "ALI-001"})
check("scanner but no reading → erro", "erro" in r4)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
