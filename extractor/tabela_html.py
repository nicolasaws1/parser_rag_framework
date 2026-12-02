# -*- coding: utf-8 -*-
"""Tabela em HTML (a que o Chandra devolve) -> cabeçalho + linhas -> Markdown,
sem perder célula.

A conversão antiga usava a 1ª linha do HTML como cabeçalho e escrevia só as
colunas que existiam nela. Com cabeçalho mesclado (`colspan`), a 1ª linha tem
menos células que as linhas de dados, e tudo o que passava dessa largura sumia
do Markdown: em 02/12/2026, 403 das 663 tabelas do acervo (61%) tinham perdido
células assim, embora o HTML guardado no banco estivesse completo.

Aqui o HTML vira uma grade: `colspan` e `rowspan` são expandidos, as linhas de
cabeçalho (só `<th>`) viram nomes compostos ("N foliar (g kg-1) / < 23") e toda
linha de dados sai com a largura cheia. Usado pelos dois extratores e pelo
scripts/refazer_tabelas.py, que conserta o que já está no banco: os três têm de
produzir exatamente o mesmo texto.
"""
from __future__ import annotations

from bs4 import BeautifulSoup


def _texto(cel) -> str:
    """Texto da célula. Quebra de linha (<br>) vira espaço; sub/sobrescrito e
    fórmula colam no vizinho, como antes ("N-P2O5-K2O", "(t ha-1)")."""
    for br in cel.find_all("br"):
        br.replace_with(" ")
    return " ".join(cel.get_text("").split())


def _num(v, padrao=1) -> int:
    try:
        return max(1, int(str(v).strip()))
    except (TypeError, ValueError):
        return padrao


def grade(html: str) -> list[tuple[bool, list[str]]]:
    """Linhas (é_cabeçalho, células) com colspan e rowspan expandidos.

    No cabeçalho, o texto mesclado vale para todas as colunas que ele cobre (é o
    nome do grupo). Nos dados, uma célula com colspan (faixa como "--- kg ha-1
    ---") fica só na primeira coluna; com rowspan, o valor se repete nas linhas
    de baixo, para cada linha ficar completa sozinha."""
    linhas: list[tuple[bool, list[str]]] = []
    pend: dict[int, tuple[str, int]] = {}            # coluna -> (texto, linhas que faltam)
    for tr in BeautifulSoup(html or "", "html.parser").find_all("tr"):
        cels = tr.find_all(["th", "td"])
        cab = bool(cels) and all(c.name == "th" for c in cels)
        out: list[str] = []

        def encher():
            while len(out) in pend:
                t, n = pend[len(out)]
                if n <= 1:
                    del pend[len(out)]
                else:
                    pend[len(out)] = (t, n - 1)
                out.append(t)

        for c in cels:
            encher()
            t = _texto(c)
            cs, rs = _num(c.get("colspan")), _num(c.get("rowspan"))
            for k in range(cs):
                v = t if (k == 0 or cab) else ""
                if rs > 1:
                    pend[len(out)] = (v, rs - 1)
                out.append(v)
        encher()
        linhas.append((cab, out))
    largura = max((len(l) for _, l in linhas), default=0)
    return [(cab, l + [""] * (largura - len(l))) for cab, l in linhas]


def cabecalho_e_linhas(html: str) -> tuple[list[str], list[list[str]]]:
    """Nomes das colunas (únicos) e linhas de dados, todas com a mesma largura."""
    g = grade(html)
    if not g:
        return [], []
    n_cab = 0
    while n_cab < len(g) and g[n_cab][0]:
        n_cab += 1
    if n_cab == 0 or n_cab == len(g):
        n_cab = 1                     # sem <th> (ou só <th>): a 1ª linha é o cabeçalho, como antes
    nomes = []
    for j in range(len(g[0][1])):
        partes: list[str] = []
        for _, linha in g[:n_cab]:
            t = linha[j]
            if t and t not in partes:
                partes.append(t)
        nomes.append(" / ".join(partes))
    vistos: dict[str, int] = {}
    unicos = []
    for i, n in enumerate(nomes):
        n = n or f"col{i + 1}"
        vistos[n] = vistos.get(n, 0) + 1
        unicos.append(n if vistos[n] == 1 else f"{n} ({vistos[n]})")
    dados = [l for _, l in g[n_cab:] if any(c for c in l)]
    return unicos, dados


def regs_de_html(html: str) -> tuple[list[str], list[dict]]:
    """O formato que os extratores usam: cabeçalho + uma dict por linha."""
    heads, dados = cabecalho_e_linhas(html)
    return heads, [dict(zip(heads, l)) for l in dados]


def resumo(titulo: str, heads: list[str], regs: list[dict]) -> str:
    idc = heads[0] if heads else ""
    itens = ", ".join(str(r.get(idc, "")) for r in regs[:8])
    return ((titulo + " ") if titulo else "") + \
        f"Tabela com {len(regs)} linhas e {len(heads)} colunas ({', '.join(heads)}). {idc}: {itens}."


def md_tabela(heads: list[str], regs: list[dict]) -> str:
    if not heads:
        return ""
    esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ").strip()
    linhas = ["| " + " | ".join(esc(h) for h in heads) + " |",
              "| " + " | ".join("---" for _ in heads) + " |"]
    for r in regs:
        linhas.append("| " + " | ".join(esc(r.get(k, "")) for k in heads) + " |")
    return "\n".join(linhas)


def campos_do_bloco(html: str) -> dict:
    """Os campos de texto de um bloco de tabela, iguais aos do bloco_tabela dos extratores."""
    heads, regs = regs_de_html(html)
    res = resumo("", heads, regs) if heads else ""
    tbl = md_tabela(heads, regs)
    return {"md": "\n\n".join(x for x in [res, tbl] if x) or "[tabela]",
            "tabela_colunas": heads, "tabela_json": regs, "tabela_resumo": res}


def celulas(html: str) -> int:
    """Quantas células com texto o HTML tem (cada célula conta uma vez, mesmo mesclada)."""
    return sum(1 for c in BeautifulSoup(html or "", "html.parser").find_all(["th", "td"]) if _texto(c))
