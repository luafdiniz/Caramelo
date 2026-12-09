"""Tests for the pure Pedidos logic (no network).

Standalone script, same convention as test_feira.py:
    bot/.venv/bin/python bot/tests/test_pedido.py

Covers: required-field detection (incl. endereco only for entrega), order-total
computation from the Tamanhos price map, size normalization, and the draft
merge rules (fill-blank vs overwrite).
"""

import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.pedido import missing_fields, compute_valor, _norm_size, field_label
from lib.pedido_flow import _merge, _build_itens_text, _from_parsed


_passed = 0
_failed = 0


def check(cond, label):
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed += 1
        print(f"  FAIL  {label}")


def test_missing_fields():
    full_retirada = {"cliente_nome": "Maria", "itens": "2x 1kg", "tipo": "retirada",
                     "data_entrega": "2026-12-23", "faixa_horario": "tarde"}
    check(missing_fields(full_retirada) == [], "retirada completo -> nada falta")
    entrega_sem_end = {**full_retirada, "tipo": "entrega", "endereco": ""}
    check(missing_fields(entrega_sem_end) == ["endereco"], "entrega sem endereço -> falta endereço")
    entrega_com_end = {**entrega_sem_end, "endereco": "Rua X 10"}
    check(missing_fields(entrega_com_end) == [], "entrega com endereço -> nada falta")
    vazio = {"cliente_nome": "", "itens": "", "tipo": "", "data_entrega": "", "faixa_horario": ""}
    check(missing_fields(vazio) == ["cliente_nome", "itens", "tipo", "data_entrega", "faixa_horario"],
          "vazio -> todos os obrigatórios (endereço não, sem tipo=entrega)")
    check("endereço" in field_label("endereco"), "field_label traduz")


def test_compute_valor():
    precos = {"500g": 45.0, "1kg": 90.0}
    check(compute_valor([{"tamanho": "1kg", "qtde": 2}, {"tamanho": "500g", "qtde": 1}], precos) == (225.0, 3, []),
          "2×1kg + 1×500g = R$225, 3 un")
    check(compute_valor([{"tamanho": "200g", "qtde": 5}], precos) == (0.0, 5, ["200g"]),
          "tamanho sem preço -> valor 0 e sem_preco lista 200g")
    check(compute_valor([], precos) == (0.0, 0, []), "vazio -> zero")
    # mixed: known + unknown
    v, q, sp = compute_valor([{"tamanho": "1kg", "qtde": 1}, {"tamanho": "200g", "qtde": 2}], precos)
    check(v == 90.0 and q == 3 and sp == ["200g"], "mix conta o conhecido e lista o sem preço")


def test_norm_size():
    check(_norm_size("Grande 1Kg") == "1kg", "'Grande 1Kg' -> 1kg")
    check(_norm_size("Médio 500g") == "500g", "'Médio 500g' -> 500g")
    check(_norm_size("1 kg") == "1kg", "'1 kg' -> 1kg")
    check(_norm_size("sem tamanho") == "", "texto sem tamanho -> ''")


def test_merge():
    # fill-blank (collection phase): only empty fields get filled
    ped = _from_parsed({"cliente_nome": "Maria", "tamanhos": [{"tamanho": "1kg", "qtde": 2}],
                        "tipo": "entrega"})
    _merge(ped, {"endereco": "Rua X 10", "cliente_nome": "OUTRA"}, overwrite=False)
    check(ped["endereco"] == "Rua X 10", "merge preenche branco (endereço)")
    check(ped["cliente_nome"] == "Maria", "merge NÃO sobrescreve no modo coleta")
    # overwrite (correction phase)
    _merge(ped, {"tipo": "retirada"}, overwrite=True)
    check(ped["tipo"] == "retirada", "merge sobrescreve no modo correção")


def test_build_itens():
    txt = _build_itens_text([{"tamanho": "1kg", "qtde": 2}, {"tamanho": "500g", "qtde": 1}])
    check(txt == "2× 1kg, 1× 500g", f"itens text montado ({txt!r})")


def main():
    print("=== test_pedido ===")
    for fn in [test_missing_fields, test_compute_valor, test_norm_size, test_merge, test_build_itens]:
        print(f"\n{fn.__name__}:")
        try:
            fn()
        except Exception:
            global _failed
            _failed += 1
            print(f"  FAIL  {fn.__name__} raised:")
            traceback.print_exc()
    print(f"\n{_passed} passed, {_failed} failed")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
