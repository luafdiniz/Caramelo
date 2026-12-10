"""
Google Sheets client using a service account.

Reads Produtos and Fornecedores (for matching) and appends rows to Compras.
"""

import os
import re
import json
from datetime import datetime, timedelta
from typing import Optional
from google.oauth2 import service_account
from googleapiclient.discovery import build


SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def get_service(credentials_json: Optional[str] = None):
    """Build Sheets API service from service account credentials."""
    creds_json = credentials_json or os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not creds_json:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON not configured")

    # Allow either inline JSON or file path
    if creds_json.startswith("{"):
        info = json.loads(creds_json)
    else:
        with open(creds_json) as f:
            info = json.load(f)

    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def get_produtos(spreadsheet_id: str, service=None) -> list[dict]:
    """Return list of products with optional relacionados + marca_padrao.

    Columns G (Preco_manual) and H (Preco_manual_data) are the manual price
    override added by `scripts/migrate_produtos_preco_manual.py`. They are
    optional — if the migration hasn't run, the dicts come back with empty
    string defaults and the cost layer falls back to the WAC of past compras.
    """
    service = service or get_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range="Produtos!A2:H"
    ).execute()
    rows = result.get("values", [])
    out = []
    for r in rows:
        if not r or not r[0]:
            continue
        relacionados_raw = r[4] if len(r) > 4 else ""
        relacionados = [x.strip() for x in (relacionados_raw or "").split(",") if x.strip()]
        out.append({
            "id": r[0],
            "nome": r[1] if len(r) > 1 else "",
            "unidade": r[2] if len(r) > 2 else "",
            "notas": r[3] if len(r) > 3 else "",
            "relacionados": relacionados,
            "marca_padrao": (r[5] if len(r) > 5 else "") or "",
            "preco_manual": (r[6] if len(r) > 6 else "") or "",
            "preco_manual_data": (r[7] if len(r) > 7 else "") or "",
        })
    return out


def get_fornecedores(spreadsheet_id: str, service=None) -> list[dict]:
    """Return list of suppliers."""
    service = service or get_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range="Fornecedores!A2:E"
    ).execute()
    rows = result.get("values", [])
    return [
        {
            "id": r[0] if len(r) > 0 else "",
            "nome": r[1] if len(r) > 1 else "",
            "tipo": r[2] if len(r) > 2 else "",
            "localizacao": r[3] if len(r) > 3 else "",
            "notas": r[4] if len(r) > 4 else "",
        }
        for r in rows if r and r[0]
    ]


def _next_id_for_prefix(spreadsheet_id: str, sheet_range: str, prefix: str, service=None) -> str:
    """Find next available ID like PREFIX-NNN by scanning column A of a range."""
    service = service or get_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=sheet_range
    ).execute()
    rows = result.get("values", [])
    max_n = 0
    for r in rows:
        if r and r[0].startswith(f"{prefix}-"):
            try:
                n = int(r[0].split("-")[1])
                max_n = max(max_n, n)
            except (ValueError, IndexError):
                continue
    return f"{prefix}-{max_n + 1:03d}"


def get_custo_insumo(spreadsheet_id: str, produto_id: str, service=None) -> Optional[dict]:
    """Cost stats for one insumo, computed from the Compras history (the source of
    truth — what was actually paid). Returns None if the produto has no purchases.

    {id, nome, n_compras, ultimo, ultima_loja, menor, maior, media,
     melhor_loja, melhor_preco} — prices are per-unit (Compras col J).
    """
    service = service or get_service()
    compras = get_compras_by_produto(spreadsheet_id, produto_id, service=service)
    precos = [c["preco_unitario"] for c in compras if c["preco_unitario"] > 0]
    if not precos:
        return None

    fornecedores = {f["id"]: f["nome"] for f in get_fornecedores(spreadsheet_id, service=service)}
    nome = next((p["nome"] for p in get_produtos(spreadsheet_id, service=service)
                 if p.get("id") == produto_id), produto_id)

    com_preco = [c for c in compras if c["preco_unitario"] > 0]
    ultimo = com_preco[-1]          # oldest→newest, so last = most recent
    cheapest = min(com_preco, key=lambda c: c["preco_unitario"])

    def loja(fid):
        return fornecedores.get(fid) or fid or "—"

    return {
        "id": produto_id,
        "nome": nome,
        "n_compras": len(precos),
        "ultimo": round(ultimo["preco_unitario"], 2),
        "ultima_loja": loja(ultimo["fornecedor_id"]),
        "menor": round(min(precos), 2),
        "maior": round(max(precos), 2),
        "media": round(sum(precos) / len(precos), 2),
        "melhor_loja": loja(cheapest["fornecedor_id"]),
        "melhor_preco": round(cheapest["preco_unitario"], 2),
    }


def _size_token(s) -> str:
    """'Médio 500g' / '500gr' -> '500g'; 'Grande 1Kg' -> '1kg'; keeps a trailing
    'especial'/'natal' 1kg distinct. '' if no size found. (Mirrors pedido._norm_size
    without the cross-import.)"""
    m = re.search(r"(\d+[.,]?\d*)\s*(kg|g)", str(s or ""), re.IGNORECASE)
    if not m:
        return ""
    num = m.group(1).replace(",", ".").rstrip("0").rstrip(".") if "." in m.group(1) else m.group(1)
    tok = f"{num}{m.group(2).lower()}"
    if tok == "1kg" and re.search(r"especial|natal", str(s), re.IGNORECASE):
        return "1kg especial"
    return tok


def get_custo_producao(spreadsheet_id: str, size_token: str, service=None) -> Optional[dict]:
    """Production cost of one pudim size, from the Ficha_Tecnica tab's RESUMO block
    (ingredientes + embalagem + total, plus selling price / margin). Returns
    {nome, custo_total, custo_alimento, custo_embalagem, preco_venda, margem} or
    None if there's no ficha for that size."""
    service = service or get_service()
    rows = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range="Ficha_Tecnica!A:B"
    ).execute().get("values", [])
    fichas, cur = {}, None
    for r in rows:
        a = (r[0] if len(r) > 0 else "").strip()
        b = (r[1] if len(r) > 1 else "").strip()
        if a.upper().startswith("FICHA TÉCNICA"):
            nome = a.split("—", 1)[1].strip() if "—" in a else a
            cur = _size_token(nome)
            fichas[cur] = {"nome": nome}
            continue
        if cur is None:
            continue
        f = fichas[cur]
        if a == "CUSTO TOTAL/UNID":
            f["custo_total"] = b
        elif a == "Custo Alimento/Unid":
            f["custo_alimento"] = b
        elif a == "Custo Embalagem/Unid":
            f["custo_embalagem"] = b
        elif a == "Preço de Venda":
            f["preco_venda"] = b
        elif a == "Margem":
            f["margem"] = b
    ficha = fichas.get(_size_token(size_token))
    if not ficha or not ficha.get("custo_total"):
        return None
    return ficha


def get_scanners_for_insumo(spreadsheet_id: str, insumo_id: str, service=None) -> list[dict]:
    """Scanner_Alertas rows for one insumo (an insumo can have several scanners,
    e.g. different sizes). Returns [{scanner_id, termo_busca, ativo}]."""
    service = service or get_service()
    rows = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range="Scanner_Alertas!A2:P"
    ).execute().get("values", [])
    iid = (insumo_id or "").strip().upper()
    out = []
    for r in rows:
        if len(r) < 2 or (r[1] or "").strip().upper() != iid:
            continue
        out.append({
            "scanner_id": r[0],
            "ativo": len(r) > 2 and str(r[2]).strip().upper() == "TRUE",
            "termo_busca": r[3] if len(r) > 3 else "",
        })
    return out


def _parse_ts(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "").strip())
    except (ValueError, TypeError):
        return None


def latest_scan_for_scanner(spreadsheet_id: str, scanner_id: str, service=None,
                            window_hours: int = 36) -> Optional[dict]:
    """The latest observed prices for one scanner_id (per site + cheapest), from
    Precos_Observados. Keeps only the most recent scan round (rows within
    `window_hours` of the newest). Returns {quando, por_site:{site:preco},
    melhor_site, melhor_preco} or None if there's no usable reading."""
    obs = get_precos_observados_by_scanner(spreadsheet_id, scanner_id, service=service)
    rows = []
    for o in obs:
        try:
            pu = float(str(o.get("preco_unidade") or "0").replace(",", "."))
        except ValueError:
            pu = 0.0
        dt = _parse_ts(o.get("timestamp"))
        disp = str(o.get("disponivel", "TRUE")).upper() != "FALSE"
        if pu > 0 and dt and disp:
            rows.append({"site": o.get("site") or "?", "preco": round(pu, 2), "dt": dt})
    if not rows:
        return None
    newest = max(r["dt"] for r in rows)
    recent = [r for r in rows if r["dt"] >= newest - timedelta(hours=window_hours)]
    por_site = {}
    for r in sorted(recent, key=lambda x: x["dt"]):  # most recent per site wins
        por_site[r["site"]] = r["preco"]
    melhor_site = min(por_site, key=por_site.get)
    return {
        "quando": newest.strftime("%d/%m %H:%M"),
        "por_site": por_site,
        "melhor_site": melhor_site,
        "melhor_preco": por_site[melhor_site],
    }


def heal_duplicate_id(service, spreadsheet_id, sheet_title, append_response,
                      written_id, prefix) -> str:
    """Best-effort safety net for exact-simultaneous writes.

    The ID is max+1, so two concurrent appends can pick the SAME id (on separate
    rows — append never loses a row). Right after writing, we re-check column A:
    if the id appears more than once, the LATER row (not the earliest occurrence)
    renumbers itself to a fresh unique id. Never raises — returns the final id.
    """
    try:
        updated = (append_response or {}).get("updates", {}).get("updatedRange", "")
        m = re.search(r"![A-Z]+(\d+)", updated)
        if not m:
            return written_id
        my_row = int(m.group(1))
        col = service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id, range=f"{sheet_title}!A:A"
        ).execute().get("values", [])
        rows_with_id = [i + 1 for i, r in enumerate(col) if r and r[0] == written_id]
        # Unique, or I'm the earliest occurrence → keep the id.
        if len(rows_with_id) <= 1 or my_row == min(rows_with_id):
            return written_id
        # I'm a later duplicate → take a fresh unique id.
        max_n = 0
        for r in col:
            if r and str(r[0]).startswith(f"{prefix}-"):
                try:
                    max_n = max(max_n, int(str(r[0]).split("-")[1]))
                except (ValueError, IndexError):
                    continue
        new_id = f"{prefix}-{max_n + 1:03d}"
        service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=f"{sheet_title}!A{my_row}",
            valueInputOption="RAW",
            body={"values": [[new_id]]},
        ).execute()
        return new_id
    except Exception:
        return written_id


def get_next_compra_id(spreadsheet_id: str, service=None) -> str:
    """Find the next available C-NNN ID."""
    return _next_id_for_prefix(spreadsheet_id, "Compras!A:A", "C", service=service)


def create_fornecedor(
    spreadsheet_id: str,
    nome: str,
    tipo: str = "Loja",
    localizacao: str = "",
    notas: str = "Cadastrado via bot",
    service=None,
) -> str:
    """Add a new fornecedor row. Returns the new FORN-NNN ID."""
    service = service or get_service()
    new_id = _next_id_for_prefix(spreadsheet_id, "Fornecedores!A:A", "FORN", service=service)

    # Find next empty row
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range="Fornecedores!A:A"
    ).execute()
    next_row = len(result.get("values", [])) + 1

    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"Fornecedores!A{next_row}",
        valueInputOption="USER_ENTERED",
        body={"values": [[new_id, nome, tipo, localizacao, notas]]},
    ).execute()
    return new_id


def create_produto(
    spreadsheet_id: str,
    nome: str,
    categoria: str,  # "ALI", "FOR", "EMB", "EQP"
    unidade: str = "UN",
    notas: str = "Cadastrado via bot",
    service=None,
) -> str:
    """Add a new produto row. Returns the new ID with category prefix."""
    if categoria not in ("ALI", "FOR", "EMB", "GRA", "EQP", "OPR"):
        raise ValueError(f"Invalid categoria: {categoria}")

    service = service or get_service()
    new_id = _next_id_for_prefix(spreadsheet_id, "Produtos!A:A", categoria, service=service)

    # Atomic append (concurrency-safe) + heal a colliding id, same as append_compra.
    resp = service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range="Produtos!A:D",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": [[new_id, nome, unidade, notas]]},
    ).execute()
    return heal_duplicate_id(service, spreadsheet_id, "Produtos", resp, new_id, categoria)


def append_compra(
    spreadsheet_id: str,
    data: str,
    produto_id: str,
    fornecedor_id: str,
    marca: str,
    qtde_embalagens: float,
    unidades_por_embalagem: float,
    preco_total: float,
    notas: str = "",
    frete: float = 0.0,
    desconto: float = 0.0,
    service=None,
) -> str:
    """
    Append a row to Compras. Returns the new C-NNN ID.

    `preco_total` MUST already include the share of frete/desconto for this
    item (the caller does the rateio — see orchestrator._finalize). The raw
    `frete` and `desconto` totals are stored in columns L/M of every row of
    the same Compra batch for audit.

    Total_Unidades (H) and Preco_Unitario (J) are computed in Python and written as
    values. We use the atomic `values.append` (INSERT_ROWS) rather than reading the
    length and updating a computed row — so two purchases written at the same time
    (e.g. Luiza and Fila at once) land on separate rows and never overwrite each
    other. (Formulas were dropped because they'd need the row number, which append
    doesn't know in advance; the computed values are equivalent.)
    """
    service = service or get_service()
    compra_id = get_next_compra_id(spreadsheet_id, service=service)

    try:
        total_unid = float(qtde_embalagens or 0) * float(unidades_por_embalagem or 0)
    except (TypeError, ValueError):
        total_unid = 0.0
    preco_unit = round(preco_total / total_unid, 4) if total_unid else 0

    row_data = [[
        compra_id,
        data,
        produto_id,
        fornecedor_id,
        marca or "",
        qtde_embalagens,
        unidades_por_embalagem,
        total_unid,       # H (= qtde × unid/emb), as a value
        preco_total,
        preco_unit,       # J (= preço_total / total_unid), as a value
        notas or "",
        frete if frete else "",
        desconto if desconto else "",
    ]]

    # Atomic append — Google places the row at the end of the table, serialized,
    # so concurrent appends can't collide on the same row.
    resp = service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range="Compras!A:M",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": row_data},
    ).execute()

    # Heal a duplicate ID if a concurrent write grabbed the same C-NNN.
    return heal_duplicate_id(service, spreadsheet_id, "Compras", resp, compra_id, "C")


def append_preco_observado(
    spreadsheet_id: str,
    timestamp: str,
    scanner_id: str,
    site: str,
    url: str,
    preco: float,
    preco_unidade: float,
    qtde_unidades: float,
    disponivel: bool,
    marca_detectada: str,
    titulo: str,
    frete: float = 0.0,
    preco_com_frete: float = 0.0,
    is_best: bool = True,
    service=None,
) -> None:
    """Append one scan observation. Uses APPEND so concurrent runs are safe.

    `preco_unidade` here is the *delivered* unit price (includes rateio of
    frete). Columns K/L store the raw frete value and total-with-frete for
    audit/debug.

    `is_best` (col M) marks whether this row was the cheapest-delivered site of
    the scan (the "winner"). Only winners feed the alert baseline
    (history._load_scans filters on it); the non-winning rows are stored purely
    so per-site price charts have data. Legacy rows (no col M) count as winners.
    """
    service = service or get_service()
    row = [[
        timestamp,
        scanner_id,
        site,
        url,
        preco,
        preco_unidade,
        qtde_unidades,
        "TRUE" if disponivel else "FALSE",
        marca_detectada or "",
        titulo or "",
        frete,
        preco_com_frete,
        "TRUE" if is_best else "FALSE",
    ]]
    # RAW so the timestamp stays as an ISO string and doesn't get coerced
    # into a Sheets date-serial (breaks history.py parsing).
    service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range="Precos_Observados!A:M",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": row},
    ).execute()


def update_scanner_row(
    spreadsheet_id: str,
    scanner_id: str,
    updates: dict,
    service=None,
) -> bool:
    """Patch selected columns of one Scanner_Alertas row identified by scanner_id.

    `updates` keys accepted: ultimo_preco, ultima_verif, status, snooze_ate.
    Returns True if row found and patched.
    """
    allowed = {
        "ultimo_preco": "J",
        "ultima_verif": "K",
        "status": "L",
        "snooze_ate": "M",
    }
    for k in updates:
        if k not in allowed:
            raise ValueError(f"update_scanner_row: unknown key {k!r}")

    service = service or get_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range="Scanner_Alertas!A:A"
    ).execute()
    rows = result.get("values", [])
    row_idx = None
    for i, r in enumerate(rows, start=1):
        if r and r[0] == scanner_id:
            row_idx = i
            break
    if row_idx is None:
        return False

    data = [
        {
            "range": f"Scanner_Alertas!{allowed[k]}{row_idx}",
            "values": [[updates[k] if updates[k] is not None else ""]],
        }
        for k in updates
    ]
    service.spreadsheets().values().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"valueInputOption": "USER_ENTERED", "data": data},
    ).execute()
    return True


def get_precos_observados_by_scanner(
    spreadsheet_id: str, scanner_id: str, service=None
) -> list[dict]:
    """Return all observations for one scanner_id, oldest first."""
    service = service or get_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range="Precos_Observados!A2:M"
    ).execute()
    rows = result.get("values", [])
    out = []
    for r in rows:
        if len(r) < 2 or r[1] != scanner_id:
            continue
        r = list(r) + [""] * (13 - len(r))
        try:
            preco = float(str(r[4] or "0").replace(",", "."))
            preco_unid = float(str(r[5] or "0").replace(",", "."))
            qtde = int(float(str(r[6] or "1").replace(",", ".")))
            frete = float(str(r[10] or "0").replace(",", "."))
            preco_com_frete = float(str(r[11] or "0").replace(",", "."))
        except ValueError:
            continue
        # Col M: winner flag. Legacy rows (blank) are winners by definition —
        # back then only the cheapest site was ever stored.
        is_best = str(r[12] or "TRUE").upper() != "FALSE"
        out.append({
            "timestamp": r[0],
            "scanner_id": r[1],
            "site": r[2],
            "url": r[3],
            "preco": preco,
            "preco_unidade": preco_unid,
            "qtde_unidades": qtde,
            "disponivel": str(r[7]).upper() == "TRUE",
            "marca_detectada": r[8],
            "titulo": r[9],
            "frete": frete,
            "preco_com_frete": preco_com_frete,
            "is_best": is_best,
        })
    return out


def get_compras_by_produto(spreadsheet_id: str, produto_id: str, service=None) -> list[dict]:
    """Return all Compras rows for one produto_id, ordered as stored (oldest→newest)."""
    service = service or get_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range="Compras!A2:M"
    ).execute()
    rows = result.get("values", [])
    out = []
    for r in rows:
        if len(r) < 3 or r[2] != produto_id:
            continue
        r = list(r) + [""] * (13 - len(r))
        try:
            preco_unitario = float(str(r[9] or "0").replace(",", "."))
        except ValueError:
            preco_unitario = 0.0
        out.append({
            "id": r[0],
            "data": r[1],
            "produto_id": r[2],
            "fornecedor_id": r[3],
            "marca": r[4],
            "preco_unitario": preco_unitario,
        })
    return out


def distribute_frete_desconto(
    items: list[dict], frete: float = 0.0, desconto: float = 0.0,
) -> list[float]:
    """
    Return one effective preco_total per item, with frete and desconto rateado
    proportionally to each item's raw preco_total.

    Formula: ajuste_item = (frete - desconto) × (item.preco_total / subtotal).
    Falls back to equal split when subtotal == 0. Raises ValueError if the
    desconto would push any item negative — the user must fix the input.

    Values are rounded to 2 decimal places (cents). Any rounding remainder
    is absorbed by the last item so that the sum of effectives still equals
    `subtotal + frete - desconto` to the cent.

    `items` is a list of dicts with at least a `preco_total` key (raw).
    """
    if not items:
        return []
    raws = [float(it.get("preco_total") or 0) for it in items]
    subtotal = sum(raws)
    n = len(items)
    ajuste_total = float(frete or 0) - float(desconto or 0)

    if subtotal > 0:
        pesos = [r / subtotal for r in raws]
    else:
        pesos = [1.0 / n] * n

    effectives = [raws[i] + ajuste_total * pesos[i] for i in range(n)]
    if any(e < 0 for e in effectives):
        raise ValueError(
            f"Desconto (R$ {desconto:.2f}) maior que o total da compra "
            f"(R$ {subtotal + (frete or 0):.2f}). Confere os valores."
        )

    # Snap to cents and absorb the rounding remainder on the last item so
    # the sum still equals subtotal + frete - desconto exactly.
    effectives = [round(e, 2) for e in effectives]
    expected_total = round(subtotal + ajuste_total, 2)
    actual_total = round(sum(effectives), 2)
    diff = round(expected_total - actual_total, 2)
    if abs(diff) >= 0.01 and effectives:
        effectives[-1] = round(effectives[-1] + diff, 2)
    return effectives
