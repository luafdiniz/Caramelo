"""Conversational assistant for the Pudim Caramelo bot (Gemini Flash).

A real assistant instead of a button/flow chatbot: it reads an editable "brain"
(agent_brain.md) that tells it who it is, the business context, where things get
saved, and its limitations; it holds the recent conversation in memory; and it
decides on its own which tool to call. Writes are confirm-gated — a tool call to
register a pedido is NOT executed; the assistant shows a one-line summary and
only writes after the next message confirms ("sim").

Deliberately tool-limited (v1): registrar_pedido (gated), consultar_precos,
listar_pedidos. Compras (nota/`/compra`) and feira (`/feira`) stay on their own
flows — the brain tells the assistant to point the user there.

Serverless note: the Vercel webhook has a short timeout, so the loop runs at
most 2 model calls per message (converse, or one tool round-trip).
"""

from __future__ import annotations

import os
import json
import re as _re
from datetime import date

from google import genai
from google.genai import types

from . import pedido, state, sheets, gemini, maps, matcher, telegram_client as tg


# Same model as every other flow (see gemini.FLASH_MODEL). The 2.5 family was
# retired for new API users; swap models in one place there.
AGENT_MODEL = gemini.FLASH_MODEL
_BRAIN_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent_brain.md")
_MAX_HISTORY = 10  # user+model turns kept for context


def _sid() -> str:
    return os.environ["SPREADSHEET_ID"]


def _client() -> "genai.Client":
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not configured")
    return genai.Client(api_key=key)


# ============================================================================
# Brain (editable instructions + live prices)
# ============================================================================

def _load_brain() -> str:
    try:
        with open(_BRAIN_PATH, encoding="utf-8") as f:
            brain = f.read()
    except OSError:
        brain = (
            "Você é o assistente do Pudim Caramelo (negócio caseiro de pudim). "
            "Fale pt-BR, curto e humano. Você registra ENCOMENDAS (pedidos) via a "
            "ferramenta registrar_pedido — precisa de cliente, itens, entrega/retirada, "
            "dia e faixa de horário (endereço se entrega); pergunte o que faltar e "
            "SEMPRE confirme numa linha antes de gravar. Pode consultar preços e listar "
            "pedidos. Você NÃO registra compras de insumo (peça a foto da nota ou /compra) "
            "nem vendas de feira (use /feira). Não invente dados."
        )
    try:
        precos = pedido.get_tamanho_precos(_sid())
        if precos:
            linhas = "; ".join(f"{k} = R$ {v:.2f}" for k, v in precos.items())
            brain += f"\n\n## Preços atuais (da planilha)\n{linhas}\n(Tamanhos sem preço aqui: pergunte ou avise, não chute.)"
    except Exception:
        pass
    # Inject the insumos catalog so the model resolves purchase items itself
    # ("leite conde" → Leite Condensado) without hand-maintained aliases.
    try:
        prods = sheets.get_produtos(_sid())
        if prods:
            linhas = "; ".join(f"{p['id']}={p.get('nome', '')}" for p in prods if p.get("id"))
            brain += (
                "\n\n## Catálogo de insumos (para registrar_compra)\n" + linhas +
                "\nEntenda abreviações e erros de digitação com bom senso: 'leite conde' "
                "é Leite Condensado (não integral), 'açucar'/'açúcar' é o mesmo, etc. "
                "Ao registrar uma compra, preencha o campo **produto_id** de cada item "
                "com o código EXATO do catálogo acima. Se o item claramente não existir "
                "no catálogo, deixe produto_id vazio E preencha o campo **categoria** do "
                "item (ALI=ingrediente, EMB=embalagem, FOR=forma, GRA=impresso/adesivo, "
                "EQP=equipamento, OPR=operacional) — aí o sistema cadastra o insumo novo "
                "ao gravar, sem precisar de nada manual."
            )
    except Exception:
        pass
    brain += f"\n\nHoje é {date.today().isoformat()}."
    return brain


# ============================================================================
# Tools
# ============================================================================

def _tools() -> list:
    return [types.Tool(function_declarations=[
        types.FunctionDeclaration(
            name="registrar_pedido",
            description="Registra uma encomenda na planilha (aba Pedidos). Só precisa de cliente e itens pra gravar — o resto (entrega/retirada, dia, faixa de horário, endereço) é desejável mas NÃO obrigatório: se a dona não informar, registre assim mesmo com o que tem, não trave. O registro só é gravado após a dona confirmar.",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "cliente_nome": types.Schema(type="STRING"),
                    "contato": types.Schema(type="STRING"),
                    "itens": types.Schema(type="STRING", description="resumo legível, ex '2× 1kg, 1× 500g'"),
                    "tamanhos": types.Schema(
                        type="ARRAY",
                        description="itens estruturados pra calcular o valor",
                        items=types.Schema(type="OBJECT", properties={
                            "tamanho": types.Schema(type="STRING"),
                            "qtde": types.Schema(type="INTEGER"),
                        }),
                    ),
                    "tipo": types.Schema(type="STRING", description="entrega ou retirada"),
                    "endereco": types.Schema(type="STRING"),
                    "data_entrega": types.Schema(type="STRING", description="YYYY-MM-DD"),
                    "faixa_horario": types.Schema(type="STRING"),
                    "forma_pagamento": types.Schema(type="STRING", description="pix, dinheiro ou cartao"),
                    "pago": types.Schema(type="BOOLEAN"),
                    "notas": types.Schema(type="STRING"),
                },
                required=["cliente_nome", "itens"],
            ),
        ),
        types.FunctionDeclaration(
            name="consultar_precos",
            description="Retorna os tamanhos de pudim e seus preços atuais.",
            parameters=types.Schema(type="OBJECT", properties={}),
        ),
        types.FunctionDeclaration(
            name="listar_pedidos",
            description="Lista os pedidos em aberto (não entregues nem cancelados).",
            parameters=types.Schema(type="OBJECT", properties={}),
        ),
        types.FunctionDeclaration(
            name="consultar_custo_insumo",
            description="Consulta o CUSTO de um insumo (ingrediente, embalagem, forma, etc.) a partir das compras registradas: último preço pago, menor, maior, média e a loja mais barata. Isso é CUSTO de insumo, NÃO o preço de venda do pudim (pra pudim use consultar_precos). Use quando perguntarem quanto custa / quanto pagamos / qual a melhor loja de um insumo.",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "produto_id": types.Schema(type="STRING", description="código EXATO do catálogo, ex 'FOR-002', 'ALI-001'"),
                    "descricao": types.Schema(type="STRING", description="nome do insumo, caso não tenha o código"),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="consultar_custo_producao",
            description="Custo de PRODUÇÃO de um pudim por tamanho (a ficha técnica: ingredientes + embalagem + total por unidade, e a margem). Use pra 'quanto custa produzir / quanto sai o custo do pudim de 500g'. Diferente do preço de VENDA (consultar_precos) e do custo de um insumo avulso (consultar_custo_insumo).",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "tamanho": types.Schema(type="STRING", description="tamanho do pudim: 200g, 500g, 1kg…"),
                },
                required=["tamanho"],
            ),
        ),
        types.FunctionDeclaration(
            name="consultar_scanner",
            description="Consulta o ÚLTIMO scan de PREÇO DE MERCADO de um insumo monitorado: o preço observado em cada loja no último scan e a mais barata. É o preço que o insumo estava nos sites (NÃO é o que a gente pagou — pra isso use consultar_custo_insumo; NÃO é preço de venda do pudim). Não dispara um scan novo. Use pra 'quanto tá X no mercado / nas lojas agora'.",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "produto_id": types.Schema(type="STRING", description="código do catálogo, ex 'ALI-001'"),
                    "descricao": types.Schema(type="STRING", description="nome do insumo, caso não tenha o código"),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="consultar_distancia",
            description="Distância e tempo de carro do endereço base do Pudim Caramelo até um endereço de entrega. Use para ajudar a estimar o frete quando a dona informar um endereço.",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "endereco": types.Schema(type="STRING", description="endereço de destino, o mais completo possível (rua, número, bairro, cidade)"),
                },
                required=["endereco"],
            ),
        ),
        types.FunctionDeclaration(
            name="registrar_compra",
            description="Registra uma COMPRA de insumo (ingredientes, embalagens, etc.) na aba Compras, a partir do que a dona contar por texto. NÃO chame até ter os itens com quantidade e preço. O registro só é gravado após a dona confirmar. (Foto de nota fiscal NÃO usa esta ferramenta — nesse caso oriente a mandar a foto.)",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "itens": types.Schema(
                        type="ARRAY",
                        description="itens comprados",
                        items=types.Schema(type="OBJECT", properties={
                            "produto_id": types.Schema(type="STRING", description="código EXATO do catálogo de insumos (ex 'ALI-001') que corresponde a este item; deixe vazio só se não existir no catálogo"),
                            "descricao": types.Schema(type="STRING", description="nome do item como a dona falou, ex 'leite condensado'"),
                            "qtde_embalagens": types.Schema(type="NUMBER", description="quantas embalagens/unidades de venda, ex 2 latas = 2"),
                            "unidades_por_embalagem": types.Schema(type="NUMBER", description="itens por embalagem (ex pente de 30 ovos = 30; avulso = 1)"),
                            "preco_total": types.Schema(type="NUMBER", description="total pago nessa linha (qtde × preço unit)"),
                            "marca": types.Schema(type="STRING"),
                            "categoria": types.Schema(type="STRING", description="SÓ quando o item NÃO existe no catálogo (produto_id vazio): a categoria do insumo novo — ALI (ingrediente), EMB (embalagem), FOR (forma), GRA (impresso/adesivo), EQP (equipamento), OPR (operacional)"),
                        }),
                    ),
                    "fornecedor": types.Schema(type="STRING", description="onde comprou, ex 'Apoio Mineiro'"),
                    "data": types.Schema(type="STRING", description="YYYY-MM-DD; se não disser, hoje"),
                    "frete": types.Schema(type="NUMBER"),
                    "desconto": types.Schema(type="NUMBER"),
                },
                required=["itens"],
            ),
        ),
        types.FunctionDeclaration(
            name="montar_rota",
            description="Monta a rota de entrega otimizada (melhor ordem, saindo e voltando do endereço base) a partir dos pedidos de ENTREGA em aberto. Use quando a dona pedir pra montar/otimizar a rota das entregas, opcionalmente de um dia específico.",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "data": types.Schema(type="STRING", description="YYYY-MM-DD; opcional, filtra só as entregas desse dia"),
                },
            ),
        ),
    ])]


def _run_read_tool(name: str, args: dict) -> dict:
    """Execute a read-only tool and return a JSON-able result for the model."""
    if name == "consultar_precos":
        return {"precos": pedido.get_tamanho_precos(_sid())}
    if name == "listar_pedidos":
        ps = pedido.get_pedidos(_sid(), apenas_abertos=True)
        return {"pedidos": [
            {"id": p["id"], "cliente": p["cliente_nome"], "itens": p["itens"],
             "tipo": p["tipo"], "dia": p["data_entrega"], "horario": p["faixa_horario"],
             "pago": p["pago"], "valor": p["valor_total"]}
            for p in ps
        ]}
    if name == "consultar_custo_insumo":
        sid = _sid()
        pid = (args.get("produto_id") or "").strip().upper()
        if not pid and (args.get("descricao") or "").strip():
            m = matcher.match_produto(args["descricao"], sheets.get_produtos(sid))
            pid = m["id"] if m else ""
        if not pid:
            return {"erro": "não identifiquei qual insumo — me diz o nome ou o código."}
        custo = sheets.get_custo_insumo(sid, pid)
        if not custo:
            return {"erro": f"ainda não tenho compra registrada de {pid} — registra uma compra que eu passo a calcular o custo."}
        return {"custo": custo}
    if name == "consultar_custo_producao":
        ficha = sheets.get_custo_producao(_sid(), args.get("tamanho") or "")
        if not ficha:
            return {"erro": f"não achei ficha técnica do tamanho “{args.get('tamanho') or '?'}”. Tenho 500g, 1kg e 200g."}
        return {"custo_producao": ficha}
    if name == "consultar_scanner":
        sid = _sid()
        pid = (args.get("produto_id") or "").strip().upper()
        if not pid and (args.get("descricao") or "").strip():
            m = matcher.match_produto(args["descricao"], sheets.get_produtos(sid))
            pid = m["id"] if m else ""
        if not pid:
            return {"erro": "não identifiquei o insumo — me diz o nome ou o código."}
        scanners = [s for s in sheets.get_scanners_for_insumo(sid, pid) if s.get("ativo")]
        if not scanners:
            return {"erro": f"{pid} não está no monitor de preços (o scanner acompanha só alguns insumos). Não faço busca nova na internet por aqui."}
        resultados = []
        for s in scanners:
            latest = sheets.latest_scan_for_scanner(sid, s["scanner_id"])
            if latest:
                resultados.append({"busca": s.get("termo_busca") or "", **latest})
        if not resultados:
            return {"erro": "esse insumo está no scanner, mas ainda não tem leitura recente."}
        nome = next((p["nome"] for p in sheets.get_produtos(sid) if p.get("id") == pid), pid)
        return {"scanner": {"insumo": nome, "resultados": resultados}}
    if name == "consultar_distancia":
        try:
            return {"distancia": maps.distancia(args.get("endereco", ""))}
        except maps.MapsError as e:
            return {"erro": str(e)}
    return {"erro": f"ferramenta desconhecida: {name}"}


# ============================================================================
# Route optimization (montar_rota) — built in code, sent directly, so the long
# Google Maps link isn't paraphrased/broken by the model.
# ============================================================================

def _esc(s: str) -> str:
    """Escape the HTML-special chars for Telegram HTML parse mode."""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _md_to_html(s: str) -> str:
    """Prepare model text for Telegram HTML mode: escape HTML-special chars, then
    turn markdown **bold** into <b>. The model writes markdown, which HTML mode
    would otherwise show with literal asterisks."""
    out = _esc(s)
    out = _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out, flags=_re.S)
    return out


def _maps_dir_link(origem: str, enderecos_ordenados: list) -> str:
    """Google Maps directions URL: base → each stop in order → back to base."""
    from urllib.parse import quote
    url = (
        "https://www.google.com/maps/dir/?api=1"
        f"&origin={quote(origem)}&destination={quote(origem)}&travelmode=driving"
    )
    if enderecos_ordenados:
        url += "&waypoints=" + quote("|".join(enderecos_ordenados))
    return url


def _montar_rota_msg(args: dict) -> str:
    """Build the optimized-route message (ordered stops + totals + Maps link)."""
    data = (args.get("data") or "").strip()
    ps = pedido.get_pedidos(_sid(), apenas_abertos=True)
    entregas = [
        p for p in ps
        if (p.get("tipo", "").lower() == "entrega") and (p.get("endereco", "").strip())
    ]
    if data:
        entregas = [p for p in entregas if p.get("data_entrega") == data]

    if not entregas:
        quando = f" pro dia {data}" if data else " em aberto"
        return f"Não achei entregas com endereço{quando} pra montar rota. 🤔"

    enderecos = [p["endereco"] for p in entregas]
    try:
        r = maps.rota_otimizada(enderecos)
    except maps.MapsError as e:
        return f"❌ Não consegui montar a rota: <code>{_esc(e)}</code>"

    ordenados = [entregas[i] for i in r["ordem"] if 0 <= i < len(entregas)]
    linhas = [
        f"{n}. <b>{_esc(p['cliente_nome'])}</b> — {_esc(p['endereco'])}"
        for n, p in enumerate(ordenados, 1)
    ]
    link = _maps_dir_link(r["origem"], [p["endereco"] for p in ordenados])
    titulo = "🗺️ <b>Rota otimizada</b>" + (f" — {_esc(data)}" if data else "")
    return (
        f"{titulo}\n" + "\n".join(linhas) +
        f"\n\n~{r['km']} km, ~{r['minutos']} min de carro (ida e volta)."
        f"\n<a href=\"{link.replace('&', '&amp;')}\">Abrir no Google Maps</a>"
    )


# ============================================================================
# Memory (in _BotState, flow="agent")
# ============================================================================

def _load_mem(chat_id: int, service=None):
    """Return (state_id, payload) for this chat's agent memory, or (None, None)."""
    service = service or sheets.get_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=_sid(), range=f"{state.STATE_SHEET}!A:D"
    ).execute()
    chat_str = str(chat_id)
    for r in reversed(result.get("values", [])):
        if len(r) < 4 or r[3] != chat_str or not r[2] or r[2] == "CONSUMED":
            continue
        try:
            payload = json.loads(r[2])
        except (json.JSONDecodeError, ValueError):
            continue
        if payload.get("flow") == "agent":
            return r[0], payload
    return None, None


def _save_mem(chat_id: int, payload: dict, old_sid=None, service=None) -> str:
    service = service or sheets.get_service()
    if old_sid:
        state.delete_state(_sid(), old_sid, service=service)
    # cap history
    hist = payload.get("history", [])
    payload["history"] = hist[-_MAX_HISTORY:]
    return state.save_state(_sid(), payload, chat_id=chat_id, service=service)


def _history_to_contents(history: list) -> list:
    out = []
    for turn in history:
        role = turn.get("role")
        text = turn.get("text") or ""
        if role in ("user", "model") and text:
            out.append(types.Content(role=role, parts=[types.Part.from_text(text=text)]))
    return out


# ============================================================================
# Confirm-gated write
# ============================================================================

def _confirm_line(args: dict) -> str:
    tipo = (args.get("tipo") or "").lower()
    local = f"entrega em {args.get('endereco') or '?'}" if tipo == "entrega" else "retirada"
    valor, _, sem = pedido.compute_valor(args.get("tamanhos") or [], _safe_precos())
    valor_str = f" · R$ {valor:.2f}".replace(".", ",") if valor else ""
    pg = args.get("forma_pagamento") or "a combinar"
    pago = " (já pago)" if args.get("pago") else ""
    return (
        f"Fecho o pedido? 🎄\n"
        f"👤 {args.get('cliente_nome') or '?'}\n"
        f"🍮 {args.get('itens') or '?'}{valor_str}\n"
        f"📦 {local}\n"
        f"📅 {args.get('data_entrega') or '?'} · {args.get('faixa_horario') or '?'}\n"
        f"💳 {pg}{pago}\n\n"
        f"Responde <b>sim</b> pra gravar (ou diga o que corrigir)."
    )


def _safe_precos() -> dict:
    try:
        return pedido.get_tamanho_precos(_sid())
    except Exception:
        return {}


def _commit_pedido(args: dict) -> str:
    valor, qtde, _ = pedido.compute_valor(args.get("tamanhos") or [], _safe_precos())
    return pedido.create_pedido(
        _sid(),
        cliente_nome=args.get("cliente_nome") or "",
        itens=args.get("itens") or "",
        tipo=(args.get("tipo") or "retirada").lower(),
        data_entrega=args.get("data_entrega") or "",
        faixa_horario=args.get("faixa_horario") or "",
        contato=args.get("contato") or "",
        qtde_total=qtde or "",
        valor_total=valor or "",
        forma_pagamento=(args.get("forma_pagamento") or "").lower(),
        pago=bool(args.get("pago")),
        endereco=args.get("endereco") or "",
        notas=args.get("notas") or "",
    )


# ============================================================================
# Compra (insumo) — match catalog, confirm, write (mirrors _finalize in the
# orchestrator: rateio of frete/desconto, then one Compras row per item)
# ============================================================================

def _f(v, default=0.0) -> float:
    """Best-effort float (accepts '6,50', '', None)."""
    if v is None or v == "":
        return float(default)
    try:
        return float(str(v).replace(",", "."))
    except (ValueError, TypeError):
        return float(default)


def _brl(v) -> str:
    return ("R$ %.2f" % _f(v)).replace(".", ",")


def _qty(v) -> str:
    q = _f(v)
    return str(int(q)) if q == int(q) else ("%.2f" % q).replace(".", ",")


_VALID_CAT = {"ALI", "FOR", "EMB", "GRA", "EQP", "OPR"}


def _compra_pending_and_confirm(args: dict):
    """Match parsed purchase items to the Produtos catalog and build the confirm.

    Returns (pending, message). `pending` is None when nothing matched (the
    message explains why) — v1 does NOT create new products, it flags them."""
    sid = _sid()
    produtos = sheets.get_produtos(sid)
    fornecedores = sheets.get_fornecedores(sid)

    forn = matcher.match_fornecedor(args.get("fornecedor") or "", fornecedores)
    forn_id = forn["id"] if forn else ""
    forn_nome = forn["nome"] if forn else (args.get("fornecedor") or "—")

    by_id = {p["id"]: p for p in produtos if p.get("id")}
    matched, novos, unmatched = [], [], []
    for it in args.get("itens") or []:
        desc = (it.get("descricao") or "").strip()
        # 1) Trust the model's catalog pick (it resolves "leite conde" semantically),
        #    but only if the id is real. 2) Fall back to the fuzzy matcher.
        pid = (it.get("produto_id") or "").strip().upper()
        m = None
        if pid and pid in by_id:
            m = {**by_id[pid], "match_confidence": "alta"}
        if not m and desc:
            m = matcher.match_produto(desc, produtos)
        if m:
            matched.append({
                "produto_id": m["id"],
                "produto_nome": m.get("nome") or m["id"],
                "marca": it.get("marca") or m.get("marca_padrao") or "",
                "qtde_embalagens": _f(it.get("qtde_embalagens"), 0),
                "unidades_por_embalagem": _f(it.get("unidades_por_embalagem"), 1) or 1,
                "preco_total": _f(it.get("preco_total"), 0),
                "confidence": m.get("match_confidence", "media"),
            })
            continue
        # Not in the catalog. If the model classified it (categoria), cadastra it
        # on confirm; otherwise flag and skip (v1 behavior).
        cat = (it.get("categoria") or "").strip().upper()
        if cat == "OUTRO":
            cat = "ALI"
        if cat in _VALID_CAT and desc:
            novos.append({
                "nome": f"{desc} ({it['marca']})" if it.get("marca") else desc,
                "categoria": cat,
                "marca": it.get("marca") or "",
                "qtde_embalagens": _f(it.get("qtde_embalagens"), 0),
                "unidades_por_embalagem": _f(it.get("unidades_por_embalagem"), 1) or 1,
                "preco_total": _f(it.get("preco_total"), 0),
            })
        else:
            unmatched.append(desc or "?")

    frete = _f(args.get("frete"), 0)
    desconto = _f(args.get("desconto"), 0)
    data = (args.get("data") or "").strip() or date.today().isoformat()

    if not matched and not novos:
        msg = "Não consegui casar nenhum item com o catálogo (aba Produtos). "
        if unmatched:
            msg += "Não achei: " + ", ".join(_esc(u) for u in unmatched) + ". "
        msg += "Confere o nome, ou me diz que tipo de insumo é (ingrediente, embalagem…) que eu cadastro."
        return None, msg

    linhas, total, n = [], 0.0, 0
    for m in matched:
        n += 1
        total += m["preco_total"]
        flag = " ⚠️" if m["confidence"] != "alta" else ""
        linhas.append(f"{n}. <b>{_esc(m['produto_nome'])}</b>{flag} — {_qty(m['qtde_embalagens'])}× · {_brl(m['preco_total'])}")
    for nv in novos:
        n += 1
        total += nv["preco_total"]
        linhas.append(f"{n}. 🆕 <b>{_esc(nv['nome'])}</b> (novo · {nv['categoria']}) — {_qty(nv['qtde_embalagens'])}× · {_brl(nv['preco_total'])}")

    msg = f"🧾 Compra — {_esc(forn_nome)} · {data}\n" + "\n".join(linhas)
    extras = []
    if frete:
        extras.append(f"frete {_brl(frete)}")
    if desconto:
        extras.append(f"desconto {_brl(desconto)}")
    if extras:
        msg += "\n" + " · ".join(extras)
    msg += f"\nTotal itens: {_brl(total)}"
    if novos:
        msg += f"\n🆕 {len(novos)} insumo(s) novo(s) serão cadastrados no catálogo."
    if unmatched:
        msg += "\n⚠️ Não entendi (vou pular): " + ", ".join(_esc(u) for u in unmatched)
    if not forn and (args.get("fornecedor") or "").strip():
        msg += f"\n⚠️ Fornecedor “{_esc(forn_nome)}” não cadastrado — gravo sem ele."
    msg += "\n\nResponde <b>sim</b> pra gravar (ou corrige)."

    pending = {
        "tool": "registrar_compra",
        "matched": matched,
        "novos": novos,
        "forn_id": forn_id,
        "data": data,
        "frete": frete,
        "desconto": desconto,
    }
    return pending, msg


def _commit_compra(pending: dict) -> list:
    """Write the confirmed purchase: one Compras row per matched item, with
    frete/desconto rateio. Returns the list of new Compra_IDs."""
    sid = _sid()
    svc = sheets.get_service()
    matched = pending.get("matched") or []
    novos = pending.get("novos") or []
    frete = _f(pending.get("frete"), 0)
    desconto = _f(pending.get("desconto"), 0)
    data = pending.get("data") or date.today().isoformat()

    to_append = [{
        "produto_id": m["produto_id"],
        "marca": m["marca"],
        "qtde_embalagens": m["qtde_embalagens"],
        "unidades_por_embalagem": m["unidades_por_embalagem"],
        "preco_total": m["preco_total"],
    } for m in matched]

    # Cadastra os insumos novos primeiro, pra a compra cair com o Produto_ID real.
    for nv in novos:
        new_pid = sheets.create_produto(sid, nome=nv["nome"], categoria=nv["categoria"], service=svc)
        to_append.append({
            "produto_id": new_pid,
            "marca": nv["marca"],
            "qtde_embalagens": nv["qtde_embalagens"],
            "unidades_por_embalagem": nv["unidades_por_embalagem"],
            "preco_total": nv["preco_total"],
        })

    if frete or desconto:
        efetivos = sheets.distribute_frete_desconto(to_append, frete=frete, desconto=desconto)
    else:
        efetivos = [m["preco_total"] for m in to_append]

    ids = []
    for m, pe in zip(to_append, efetivos):
        cid = sheets.append_compra(
            sid,
            data=data,
            produto_id=m["produto_id"],
            fornecedor_id=pending.get("forn_id", ""),
            marca=m["marca"],
            qtde_embalagens=m["qtde_embalagens"],
            unidades_por_embalagem=m["unidades_por_embalagem"],
            preco_total=pe,
            notas="Via assistente",
            frete=frete,
            desconto=desconto,
            service=svc,
        )
        ids.append(cid)
    return ids


def _commit_pending(pending: dict) -> str:
    """Execute a confirmed write (pedido or compra) and return the reply."""
    try:
        if pending.get("tool") == "registrar_compra":
            ids = _commit_compra(pending)
            n = len(ids)
            item = "item" if n == 1 else "itens"
            return (f"✅ Compra gravada ({n} {item}): {', '.join(ids)}. "
                    "O custo nas fichas atualiza sozinho.")
        pid = _commit_pedido(pending["args"])
        return f"✅ Pedido <b>{pid}</b> gravado!"
    except Exception as e:
        return (f"❌ Deu erro pra gravar: <code>{_esc(e)}</code>. "
                "Tenta de novo; se persistir, me avisa pra olhar o código e o Vercel.")


_YES = {"sim", "s", "isso", "pode", "confirma", "confirmar", "fechado", "fecha", "ok", "pode gravar", "👍", "aham", "é isso"}


# ============================================================================
# Entry point
# ============================================================================

def handle(chat_id: int, text: str) -> None:
    """Handle one message as the conversational assistant."""
    service = sheets.get_service()
    sid, mem = _load_mem(chat_id, service=service)
    mem = mem or {"flow": "agent", "history": [], "pending": None}

    # Pending write awaiting confirmation?
    pending = mem.get("pending")
    if pending:
        low = text.strip().lower()
        if low in _YES or low.startswith("sim"):
            reply = _commit_pending(pending)
            mem["pending"] = None
            mem["history"] = mem.get("history", []) + [{"role": "user", "text": text}, {"role": "model", "text": reply}]
            _save_mem(chat_id, mem, old_sid=sid, service=service)
            tg.send_message(chat_id, reply)
            return
        # Not a yes → drop the pending and let the model handle the new message
        # (likely a correction); fall through.
        mem["pending"] = None

    # Build request
    contents = _history_to_contents(mem.get("history", []))
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=text)]))
    config = types.GenerateContentConfig(
        system_instruction=_load_brain(),
        tools=_tools(),
        temperature=0.3,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    client = _client()

    try:
        resp = client.models.generate_content(model=AGENT_MODEL, contents=contents, config=config)
    except Exception as e:
        tg.send_message(
            chat_id,
            f"❌ Tive um problema pra pensar aqui: <code>{_esc(e)}</code>. "
            "Tenta de novo; se continuar, me avisa pra olhar o código e o Vercel.",
        )
        return

    fc, pre_text = _extract_call(resp)

    # Write tool → gate (do NOT execute; confirm first)
    if fc and fc["name"] == "registrar_pedido":
        mem["pending"] = {"tool": "registrar_pedido", "args": fc["args"]}
        line = _confirm_line(fc["args"])
        mem["history"] = mem.get("history", []) + [{"role": "user", "text": text}, {"role": "model", "text": line}]
        _save_mem(chat_id, mem, old_sid=sid, service=service)
        tg.send_message(chat_id, line)
        return

    # Compra (insumo) → match catalog, confirm, gate (write only after "sim").
    if fc and fc["name"] == "registrar_compra":
        try:
            pend, line = _compra_pending_and_confirm(fc["args"])
        except Exception as e:  # never fail silently
            pend, line = None, (f"❌ Deu ruim preparando a compra: <code>{_esc(e)}</code>. "
                                "Tenta de novo; se persistir, me avisa pra olhar o código e o Vercel.")
        if pend is not None:
            mem["pending"] = pend
        mem["history"] = mem.get("history", []) + [{"role": "user", "text": text}, {"role": "model", "text": line}]
        _save_mem(chat_id, mem, old_sid=sid, service=service)
        tg.send_message(chat_id, line)
        return

    # Route tool → build the message (ordered stops + Maps link) in code and send
    # it directly, so the long URL isn't paraphrased/broken by the model.
    if fc and fc["name"] == "montar_rota":
        try:
            reply = _montar_rota_msg(fc["args"])
        except Exception as e:  # never fail silently
            reply = (f"❌ Deu ruim montando a rota: <code>{_esc(e)}</code>. "
                     "Tenta de novo; se persistir, me avisa pra olhar o código e o Vercel.")
        mem["history"] = mem.get("history", []) + [{"role": "user", "text": text}, {"role": "model", "text": "[rota enviada]"}]
        _save_mem(chat_id, mem, old_sid=sid, service=service)
        tg.send_message(chat_id, reply)
        return

    # Read tool → execute + one more call for the final answer.
    # Gemini 3 requires a thought_signature to replay a functionCall part in
    # history, which the old SDK (google.genai 0.3.0) drops → 400. So instead of
    # a formal function-response round-trip, we run the tool and feed its result
    # back as plain text, asking for a natural answer. The second call has NO
    # tools, so there's no function-call protocol (and no re-call loop).
    if fc:
        try:
            result = _run_read_tool(fc["name"], fc["args"])
        except Exception as e:  # never fail silently
            reply = (f"❌ Deu ruim ao consultar ({fc['name']}): <code>{_esc(e)}</code>. "
                     "Tenta de novo; se persistir, me avisa pra olhar o código e o Vercel.")
            mem["history"] = mem.get("history", []) + [{"role": "user", "text": text}, {"role": "model", "text": reply}]
            _save_mem(chat_id, mem, old_sid=sid, service=service)
            tg.send_message(chat_id, reply)
            return
        # A tool error is surfaced directly (with its suggestion) instead of being
        # paraphrased by the model, which could soften or hide it.
        if isinstance(result, dict) and result.get("erro"):
            reply = f"❌ {_esc(result['erro'])}"
            mem["history"] = mem.get("history", []) + [{"role": "user", "text": text}, {"role": "model", "text": reply}]
            _save_mem(chat_id, mem, old_sid=sid, service=service)
            tg.send_message(chat_id, reply)
            return
        try:
            contents.append(types.Content(role="user", parts=[types.Part.from_text(
                text=(
                    f"[dados da ferramenta {fc['name']}]:\n"
                    f"{json.dumps(result, ensure_ascii=False)}\n\n"
                    "Responda a última pergunta do usuário usando esses dados, "
                    "de forma natural e curta. Não mencione ferramentas nem JSON."
                )
            )]))
            config2 = types.GenerateContentConfig(
                system_instruction=_load_brain(),
                temperature=0.3,
            )
            resp2 = client.models.generate_content(model=AGENT_MODEL, contents=contents, config=config2)
            txt = _plain_text(resp2)
            reply = _md_to_html(txt) if txt else "Pronto."
        except Exception as e:
            reply = (f"❌ Erro ao responder: <code>{_esc(e)}</code>. "
                     "Tenta de novo; se persistir, me avisa pra olhar o código e o Vercel.")
        mem["history"] = mem.get("history", []) + [{"role": "user", "text": text}, {"role": "model", "text": reply}]
        _save_mem(chat_id, mem, old_sid=sid, service=service)
        tg.send_message(chat_id, reply)
        return

    # Plain conversational reply
    reply = _md_to_html(pre_text) if pre_text else "Não entendi direito — pode repetir?"
    mem["history"] = mem.get("history", []) + [{"role": "user", "text": text}, {"role": "model", "text": reply}]
    _save_mem(chat_id, mem, old_sid=sid, service=service)
    tg.send_message(chat_id, reply)


def reset(chat_id: int) -> None:
    """Forget the conversation (used by /cancel / /novo chat)."""
    sid, _ = _load_mem(chat_id)
    if sid:
        state.delete_state(_sid(), sid)


# ============================================================================
# Response parsing
# ============================================================================

def _extract_call(resp):
    """Return (function_call_dict|None, leading_text). function_call_dict is
    {'name','args'}."""
    try:
        parts = resp.candidates[0].content.parts or []
    except (AttributeError, IndexError, TypeError):
        return None, ""
    text_bits = []
    for p in parts:
        fc = getattr(p, "function_call", None)
        if fc and getattr(fc, "name", None):
            return {"name": fc.name, "args": dict(fc.args or {})}, " ".join(text_bits).strip()
        t = getattr(p, "text", None)
        if t:
            text_bits.append(t)
    return None, " ".join(text_bits).strip()


def _plain_text(resp) -> str:
    try:
        parts = resp.candidates[0].content.parts or []
    except (AttributeError, IndexError, TypeError):
        return ""
    return " ".join(getattr(p, "text", "") or "" for p in parts).strip()
