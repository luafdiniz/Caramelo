"""Pedidos — conversational order intake on the Telegram bot (Gemini 2.5 Pro).

She forwards/types/voices an order; the bot understands it, asks for whatever
is missing (address, day, time window...), then shows a confirmation card and
only writes to the Pedidos tab after she taps ✅. A draft lives in the hidden
_BotState tab (flow="pedido") so the conversation can span several messages.

Routing: a pedido draft, while open, captures the chat's messages (text / audio
transcript / image) the same way an open feira does — handled in webhook before
the compra/feira-opening paths.
"""

import os
from datetime import date

from . import pedido, gemini, state, sheets, telegram_client as tg


def _sid() -> str:
    return os.environ["SPREADSHEET_ID"]


def _esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _brl(v) -> str:
    try:
        return f"R$ {float(v):.2f}".replace(".", ",")
    except (ValueError, TypeError):
        return "—"


# ============================================================================
# Draft state (in _BotState, flow="pedido")
# ============================================================================

def get_draft(chat_id: int, service=None):
    """Return (state_id, payload) for an open pedido draft, or (None, None)."""
    service = service or sheets.get_service()
    sid = state.find_latest_active_state_id(_sid(), chat_id, service=service)
    if not sid:
        return None, None
    payload = state.load_state(_sid(), sid, service=service)
    if payload and payload.get("flow") == "pedido":
        return sid, payload
    return None, None


def has_active_draft(chat_id: int) -> bool:
    return get_draft(chat_id)[0] is not None


def _save(chat_id: int, payload: dict, old_sid=None, service=None) -> str:
    service = service or sheets.get_service()
    if old_sid:
        state.delete_state(_sid(), old_sid, service=service)
    return state.save_state(_sid(), payload, chat_id=chat_id, service=service)


# ============================================================================
# Building / merging the pedido dict
# ============================================================================

def _build_itens_text(tamanhos: list) -> str:
    parts = []
    for it in tamanhos or []:
        t = pedido._norm_size(it.get("tamanho")) or (it.get("tamanho") or "")
        q = it.get("qtde")
        parts.append(f"{q}× {t}" if q else t)
    return ", ".join([p for p in parts if p])


def _from_parsed(parsed: dict) -> dict:
    tamanhos = parsed.get("tamanhos") or []
    itens = (parsed.get("itens_texto") or "").strip() or _build_itens_text(tamanhos)
    return {
        "cliente_nome": (parsed.get("cliente_nome") or "").strip(),
        "contato": (parsed.get("contato") or "").strip(),
        "tamanhos": tamanhos,
        "itens": itens,
        "tipo": (parsed.get("tipo") or "").strip().lower(),
        "endereco": (parsed.get("endereco") or "").strip(),
        "data_entrega": (parsed.get("data_entrega") or "").strip(),
        "faixa_horario": (parsed.get("faixa_horario") or "").strip(),
        "forma_pagamento": (parsed.get("forma_pagamento") or "").strip().lower(),
        "pago": bool(parsed.get("pago")),
        "notas": (parsed.get("notas") or "").strip(),
    }


def _merge(ped: dict, parsed: dict, overwrite: bool) -> None:
    """Fill fields from a follow-up parse. overwrite=False only fills blanks
    (collection phase); True replaces whatever came back (correction phase)."""
    new = _from_parsed(parsed)
    for k, v in new.items():
        if k == "pago":
            if overwrite and parsed.get("pago"):
                ped["pago"] = True
            continue
        if k == "tamanhos":
            if v and (overwrite or not ped.get("tamanhos")):
                ped["tamanhos"] = v
                ped["itens"] = new["itens"]
            continue
        if v and (overwrite or not ped.get(k)):
            ped[k] = v


# ============================================================================
# Entry points
# ============================================================================

def try_start_from_text(chat_id: int, text: str) -> bool:
    """Start a pedido from a free-text message that looks like one. Returns True
    if consumed. Guarded by a keyword so normal messages fall through."""
    if has_active_draft(chat_id):
        return False
    low = text.lower()
    if "pedido" not in low and "encomenda" not in low and "encomend" not in low:
        return False
    try:
        parsed = gemini.parse_pedido(text, _sizes(), today=date.today().isoformat())
    except Exception:
        return False
    if not parsed.get("is_pedido"):
        return False
    return _start(chat_id, parsed)


def start_command(chat_id: int, args: str) -> None:
    """/pedido [texto] — start an order; if no text, prompt for it."""
    if has_active_draft(chat_id):
        tg.send_message(chat_id, "✍️ Já tem um pedido em andamento. Manda os dados que faltam, ou /cancel pra descartar.")
        return
    if not args.strip():
        tg.send_message(
            chat_id,
            "🎄 <b>Novo pedido</b>\n\nMe conta o pedido num recado só, ex:\n"
            "<i>pedido da dona maria, 2 de 1kg e 1 de 500g, entrega na rua X 10, "
            "dia 23 à tarde, paga no pix</i>\n\nPode ser por texto ou áudio. "
            "O que faltar eu pergunto.",
        )
        return
    try:
        parsed = gemini.parse_pedido(args, _sizes(), today=date.today().isoformat())
    except Exception as e:
        tg.send_message(chat_id, f"❌ Não consegui interpretar: <code>{_esc(e)}</code>")
        return
    _start(chat_id, parsed)


def handle_text(chat_id: int, text: str) -> bool:
    """Continue an open pedido draft with a follow-up message. Returns True if
    a draft was active and consumed the message."""
    sid, payload = get_draft(chat_id)
    if not payload:
        return False
    try:
        parsed = gemini.parse_pedido(text, _sizes(), today=date.today().isoformat())
    except Exception as e:
        tg.send_message(chat_id, f"❌ Não consegui interpretar: <code>{_esc(e)}</code>")
        return True
    corrigindo = bool(payload.get("corrigindo"))
    _merge(payload["pedido"], parsed, overwrite=corrigindo)
    aw = payload.get("awaiting_field")
    if aw and not str(payload["pedido"].get(aw) or "").strip():
        payload["pedido"][aw] = text.strip()  # raw reply answers the asked field
    payload.pop("awaiting_field", None)
    payload.pop("corrigindo", None)
    _advance(chat_id, sid, payload)
    return True


def handle_image(chat_id: int, image_bytes: bytes) -> bool:
    """A photo while a pedido draft is open (print of a WhatsApp order)."""
    sid, payload = get_draft(chat_id)
    if not payload:
        return False
    try:
        parsed = gemini.parse_pedido("", _sizes(), today=date.today().isoformat(), image_bytes=image_bytes)
    except Exception as e:
        tg.send_message(chat_id, f"❌ Não consegui ler a imagem: <code>{_esc(e)}</code>")
        return True
    _merge(payload["pedido"], parsed, overwrite=bool(payload.get("corrigindo")))
    payload.pop("awaiting_field", None)
    payload.pop("corrigindo", None)
    _advance(chat_id, sid, payload)
    return True


def _start(chat_id: int, parsed: dict) -> bool:
    payload = {"flow": "pedido", "pedido": _from_parsed(parsed), "step": "coletando"}
    sid = _save(chat_id, payload)
    _advance(chat_id, sid, payload)
    return True


# ============================================================================
# Conversation driver
# ============================================================================

def _advance(chat_id: int, sid: str, payload: dict) -> None:
    ped = payload["pedido"]
    miss = pedido.missing_fields(ped)
    if miss:
        field = miss[0]
        payload["step"] = "coletando"
        payload["awaiting_field"] = field
        new_sid = _save(chat_id, payload, old_sid=sid)
        tg.send_message(chat_id, f"✍️ Falta <b>{pedido.field_label(field)}</b>. Me diz?")
        return
    payload["step"] = "confirmando"
    new_sid = _save(chat_id, payload, old_sid=sid)
    _show_confirm(chat_id, new_sid, payload)


def _show_confirm(chat_id: int, sid: str, payload: dict) -> None:
    ped = payload["pedido"]
    precos = _precos()
    valor, qtde, sem_preco = pedido.compute_valor(ped.get("tamanhos"), precos)
    payload["_valor"] = valor
    payload["_qtde"] = qtde
    _save(chat_id, payload, old_sid=sid)  # persist computed totals for save step
    sid2, payload = get_draft(chat_id)  # reload sid after save

    linhas = [
        "🎄 <b>Confere o pedido?</b>",
        f"👤 {_esc(ped['cliente_nome'])}" + (f" · {_esc(ped['contato'])}" if ped.get("contato") else ""),
        f"🍮 {_esc(ped['itens'])}" + (f" ({qtde} un)" if qtde else ""),
    ]
    if ped.get("tipo") == "entrega":
        linhas.append(f"🚚 Entrega — {_esc(ped.get('endereco') or '?')}")
    else:
        linhas.append("🏠 Retirada")
    linhas.append(f"📅 {_esc(ped.get('data_entrega') or '?')} · {_esc(ped.get('faixa_horario') or '?')}")
    pg = ped.get("forma_pagamento") or "a combinar"
    linhas.append(f"💳 {_esc(pg)}" + (" · já pago ✅" if ped.get("pago") else ""))
    if valor:
        aviso = " <i>(falta preço de " + ", ".join(sem_preco) + ")</i>" if sem_preco else ""
        linhas.append(f"💰 <b>{_brl(valor)}</b>{aviso}")
    elif sem_preco:
        linhas.append(f"💰 <i>sem preço cadastrado pra {', '.join(sem_preco)}</i>")
    if ped.get("notas"):
        linhas.append(f"📝 {_esc(ped['notas'])}")

    buttons = [
        [{"text": "✅ Confirmar pedido", "callback_data": f"pconf:{sid2}"}],
        [{"text": "✏️ Corrigir", "callback_data": f"pedit:{sid2}"}],
        [{"text": "❌ Cancelar", "callback_data": f"pcancel:{sid2}"}],
    ]
    tg.send_message_with_buttons(chat_id, "\n".join(linhas), buttons)


# ============================================================================
# Callbacks
# ============================================================================

def handle_callback(chat_id: int, message_id: int, parts: list, callback_query_id: str) -> bool:
    action = parts[0]
    service = sheets.get_service()
    sid = parts[1] if len(parts) > 1 else ""
    payload = state.load_state(_sid(), sid, service=service)
    if not payload or payload.get("flow") != "pedido":
        tg.answer_callback_query(callback_query_id, "Esse pedido já não está ativo.")
        tg.edit_message_text(chat_id, message_id, "⏱ Pedido não está mais ativo.", reply_markup=None)
        return True

    if action == "pcancel":
        state.delete_state(_sid(), sid, service=service)
        tg.answer_callback_query(callback_query_id, "Cancelado")
        tg.edit_message_text(chat_id, message_id, "❌ Pedido descartado, nada foi salvo.", reply_markup=None)
        return True

    if action == "pedit":
        payload["corrigindo"] = True
        payload["step"] = "coletando"
        _save(chat_id, payload, old_sid=sid, service=service)
        tg.answer_callback_query(callback_query_id, "")
        tg.edit_message_text(
            chat_id, message_id,
            "✏️ Me manda a correção (ex: <i>muda pra retirada</i>, <i>o endereço é rua Y 20</i>, "
            "<i>na verdade é dia 24</i>).",
            reply_markup=None,
        )
        return True

    if action == "pconf":
        ped = payload["pedido"]
        try:
            pid = pedido.create_pedido(
                _sid(),
                cliente_nome=ped["cliente_nome"],
                itens=ped["itens"],
                tipo=ped.get("tipo") or "retirada",
                data_entrega=ped.get("data_entrega") or "",
                faixa_horario=ped.get("faixa_horario") or "",
                contato=ped.get("contato") or "",
                qtde_total=payload.get("_qtde") or "",
                valor_total=payload.get("_valor") or "",
                forma_pagamento=ped.get("forma_pagamento") or "",
                pago=bool(ped.get("pago")),
                endereco=ped.get("endereco") or "",
                notas=ped.get("notas") or "",
                service=service,
            )
        except Exception as e:
            tg.answer_callback_query(callback_query_id, "Erro ao salvar")
            tg.edit_message_text(chat_id, message_id, f"❌ Erro ao salvar: <code>{_esc(e)}</code>", reply_markup=None)
            return True
        state.delete_state(_sid(), sid, service=service)
        tg.answer_callback_query(callback_query_id, "Salvo")
        tg.edit_message_text(
            chat_id, message_id,
            f"✅ Pedido <b>{pid}</b> salvo!\n{_esc(ped['cliente_nome'])} · {_esc(ped['itens'])} · "
            f"{_esc(ped.get('data_entrega') or '?')}",
            reply_markup=None,
        )
        return True
    return False


# ============================================================================
# Commands
# ============================================================================

def list_command(chat_id: int) -> None:
    pedidos = pedido.get_pedidos(_sid(), apenas_abertos=True)
    if not pedidos:
        tg.send_message(chat_id, "Nenhum pedido em aberto. 🎄")
        return
    pedidos.sort(key=lambda p: p.get("data_entrega") or "")
    lines = [f"🎄 <b>Pedidos em aberto ({len(pedidos)})</b>", ""]
    for p in pedidos:
        tipo = "🚚" if p.get("tipo") == "entrega" else "🏠"
        pago = "✅" if p.get("pago") else "🔴"
        lines.append(
            f"<b>{_esc(p['id'])}</b> · {_esc(p['cliente_nome'])}\n"
            f"   {tipo} {_esc(p.get('itens') or '')} · {_esc(p.get('data_entrega') or '?')} "
            f"{_esc(p.get('faixa_horario') or '')} · {pago} {_brl(p.get('valor_total'))}"
        )
    tg.send_message(chat_id, "\n".join(lines))


def cancel_draft(chat_id: int) -> bool:
    sid, payload = get_draft(chat_id)
    if not payload:
        return False
    state.delete_state(_sid(), sid)
    tg.send_message(chat_id, "🚫 Pedido em andamento descartado.")
    return True


# ============================================================================
# helpers
# ============================================================================

def _precos() -> dict:
    try:
        return pedido.get_tamanho_precos(_sid())
    except Exception:
        return {}


def _sizes() -> list:
    s = list(_precos().keys())
    return s or ["200g", "500g", "1kg", "40g"]
