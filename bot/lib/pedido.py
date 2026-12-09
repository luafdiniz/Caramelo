"""Pedidos (encomendas) — order intake for the Christmas batch and beyond.

A customer order: who, what, how they pay, delivery or pickup, and when they
want it. Stored in a dedicated `Pedidos Natal` tab, one row per order. Customer
name and address are free text (no cliente cadastro) so an order can be taken
from a single WhatsApp message with zero setup — same philosophy as Modo Feira.

Tab `Pedidos Natal`:
    A id | B data_pedido | C cliente_nome | D contato | E itens | F qtde_total
    G valor_total | H forma_pagamento | I pago | J tipo | K endereco
    L data_entrega | M faixa_horario | N status | O notas

- itens: free text as the customer said it ("2x 1kg, 1x 500g")
- tipo: "entrega" | "retirada"
- forma_pagamento: pix | dinheiro | cartao | ""
- pago: TRUE/FALSE
- status: pendente | confirmado | pronto | entregue | cancelado
"""

import os
from datetime import datetime

from . import sheets


PEDIDOS_SHEET = "Pedidos Natal"
PEDIDOS_HEADER = [
    "id", "data_pedido", "cliente_nome", "contato", "itens", "qtde_total",
    "valor_total", "forma_pagamento", "pago", "tipo", "endereco",
    "data_entrega", "faixa_horario", "status", "notas",
]


def _spreadsheet_id() -> str:
    return os.environ["SPREADSHEET_ID"]


def ensure_pedidos_sheet(spreadsheet_id: str, service=None) -> None:
    """Create the Pedidos tab (with header) if it doesn't exist."""
    service = service or sheets.get_service()
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    titles = [s["properties"]["title"] for s in meta["sheets"]]
    if PEDIDOS_SHEET in titles:
        return
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": PEDIDOS_SHEET}}}]},
    ).execute()
    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id, range=f"{PEDIDOS_SHEET}!A1",
        valueInputOption="RAW", body={"values": [PEDIDOS_HEADER]},
    ).execute()


def _row_to_pedido(r: list) -> dict:
    g = lambda i: r[i] if len(r) > i else ""
    return {
        "id": g(0), "data_pedido": g(1), "cliente_nome": g(2), "contato": g(3),
        "itens": g(4), "qtde_total": g(5), "valor_total": g(6),
        "forma_pagamento": g(7), "pago": str(g(8)).upper() == "TRUE",
        "tipo": g(9), "endereco": g(10), "data_entrega": g(11),
        "faixa_horario": g(12), "status": g(13), "notas": g(14),
    }


def create_pedido(
    spreadsheet_id: str,
    cliente_nome: str,
    itens: str,
    tipo: str,
    data_entrega: str,
    faixa_horario: str,
    contato: str = "",
    qtde_total="",
    valor_total="",
    forma_pagamento: str = "",
    pago: bool = False,
    endereco: str = "",
    notas: str = "",
    status: str = "confirmado",
    service=None,
) -> str:
    """Append a pedido. Returns the PED-NNN id."""
    service = service or sheets.get_service()
    ensure_pedidos_sheet(spreadsheet_id, service=service)
    new_id = sheets._next_id_for_prefix(spreadsheet_id, f"{PEDIDOS_SHEET}!A:A", "PED", service=service)
    data_pedido = datetime.now().strftime("%Y-%m-%d")
    row = [
        new_id, data_pedido, cliente_nome or "", contato or "",
        itens or "", qtde_total, valor_total, forma_pagamento or "",
        "TRUE" if pago else "FALSE", tipo or "", endereco or "",
        data_entrega or "", faixa_horario or "", status or "confirmado", notas or "",
    ]
    resp = service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id, range=f"{PEDIDOS_SHEET}!A:O",
        valueInputOption="USER_ENTERED", body={"values": [row]},
    ).execute()
    # Heal a duplicate ID if a concurrent write grabbed the same PED-NNN.
    return sheets.heal_duplicate_id(service, spreadsheet_id, PEDIDOS_SHEET, resp, new_id, "PED")


def get_pedidos(spreadsheet_id: str, service=None, apenas_abertos=False) -> list[dict]:
    """Return all pedidos (newest row last). apenas_abertos drops entregue/cancelado."""
    service = service or sheets.get_service()
    ensure_pedidos_sheet(spreadsheet_id, service=service)
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=f"{PEDIDOS_SHEET}!A2:O"
    ).execute()
    out = []
    for r in result.get("values", []):
        if not r or not r[0]:
            continue
        p = _row_to_pedido(r)
        if apenas_abertos and p["status"] in ("entregue", "cancelado"):
            continue
        out.append(p)
    return out


def _pedido_row_number(spreadsheet_id: str, pedido_id: str, service=None):
    service = service or sheets.get_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=f"{PEDIDOS_SHEET}!A:A"
    ).execute()
    for i, r in enumerate(result.get("values", [])):
        if r and r[0] == pedido_id:
            return i + 1
    return None


def set_status(spreadsheet_id: str, pedido_id: str, status: str, service=None) -> bool:
    """Update a pedido's status (col N). Used for cancel/entregue/pronto."""
    service = service or sheets.get_service()
    row = _pedido_row_number(spreadsheet_id, pedido_id, service=service)
    if not row:
        return False
    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id, range=f"{PEDIDOS_SHEET}!N{row}",
        valueInputOption="USER_ENTERED", body={"values": [[status]]},
    ).execute()
    return True


# ============================================================================
# Pure helpers — completeness check (no I/O, testable)
# ============================================================================

# Fields a pedido needs before it can be saved. endereco is required only for
# entrega; checked separately in missing_fields.
REQUIRED = ["cliente_nome", "itens", "tipo", "data_entrega", "faixa_horario"]

_LABELS = {
    "cliente_nome": "nome do cliente",
    "itens": "o que ele pediu (quantos e qual tamanho)",
    "tipo": "entrega ou retirada",
    "endereco": "endereço da entrega",
    "data_entrega": "dia pra receber",
    "faixa_horario": "faixa de horário",
}


def missing_fields(p: dict) -> list[str]:
    """Return the list of required fields still missing from a parsed pedido.

    `endereco` becomes required only when tipo == 'entrega'. Returns field keys;
    use field_label() for the human prompt."""
    miss = [f for f in REQUIRED if not str(p.get(f) or "").strip()]
    if str(p.get("tipo") or "").strip() == "entrega" and not str(p.get("endereco") or "").strip():
        miss.append("endereco")
    return miss


def field_label(field: str) -> str:
    return _LABELS.get(field, field)


# ============================================================================
# Valor — compute order total from the Tamanhos price list
# ============================================================================

import re as _re


def _norm_size(s) -> str:
    """'Grande 1Kg' / '1 kg' / '500G' -> '1kg' / '500g'.

    The premium Christmas 1kg (priced apart from the normal 1kg) normalizes to
    '1kg especial' when the name says "especial" or "natal" — e.g. '1Kg Especial',
    '1kg Natal', or a bare 'natal'. '' if no size found."""
    txt = str(s or "")
    especial = bool(_re.search(r"especial|natal", txt, _re.IGNORECASE))
    m = _re.search(r"(\d+[.,]?\d*)\s*(kg|g)", txt, _re.IGNORECASE)
    if not m:
        return "1kg especial" if especial else ""
    num = m.group(1).replace(",", ".").rstrip("0").rstrip(".") if "." in m.group(1) else m.group(1)
    size = f"{num}{m.group(2).lower()}"
    if size == "1kg" and especial:
        return "1kg especial"
    return size


def get_tamanho_precos(spreadsheet_id: str, service=None) -> dict:
    """Return {size_token: price} from the Tamanhos tab (e.g. {'500g':45.0,'1kg':90.0}).
    Sizes without a price are omitted."""
    service = service or sheets.get_service()
    rows = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range="Tamanhos!A2:G"
    ).execute().get("values", [])
    out = {}
    for r in rows:
        nome = r[1] if len(r) > 1 else ""
        preco_raw = r[6] if len(r) > 6 else ""
        size = _norm_size(nome)
        if not size:
            continue
        p = str(preco_raw).replace("R$", "").replace(" ", "").replace(".", "").replace(",", ".")
        try:
            preco = float(p)
        except ValueError:
            continue
        if preco > 0:
            out[size] = preco
    return out


def compute_valor(tamanhos: list, precos: dict) -> tuple:
    """Given [{'tamanho':'1kg','qtde':2},...] and a {size:price} map, return
    (valor_total, qtde_total, sem_preco) where sem_preco lists sizes with no
    known price (so the flow can ask instead of guessing)."""
    valor = 0.0
    qtde = 0
    sem_preco = []
    for it in tamanhos or []:
        size = _norm_size(it.get("tamanho"))
        q = it.get("qtde") or 0
        try:
            q = int(float(q))
        except (ValueError, TypeError):
            q = 0
        qtde += q
        if size in precos:
            valor += precos[size] * q
        elif size and size not in sem_preco:
            sem_preco.append(size)
    return round(valor, 2), qtde, sem_preco
