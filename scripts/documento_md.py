"""O documento inteiro (pdfs.markdown) e o texto dos blocos (page_blocks).

O extrator monta o documento juntando os blocos página a página, cada um passado
pelo para_llm (sobrescrito e subscrito unicode -> "^{-1}", "_{2}"), embaixo de um
cabeçalho "## Página N (rota)". Os scripts que consertam o texto dos blocos usam
`trocar` para levar a mesma mudança ao documento.

O jeito antigo (refazer_tabelas.py até 02/12/2026) só trocava o trecho que
aparecesse uma vez no documento inteiro. O Boletim 100 tem tabelas pequenas
idênticas em várias páginas ("Nutriente / N: Dose, kg ha-1, 60-100") e 25 delas
ficaram com o texto velho no documento. Aqui a busca é feita dentro da página do
bloco e na ordem dos blocos, que é a ordem do documento.
"""
from __future__ import annotations

import re
from collections import defaultdict

_SUP_INV = {'⁰': '0', '¹': '1', '²': '2', '³': '3', '⁴': '4', '⁵': '5', '⁶': '6', '⁷': '7', '⁸': '8', '⁹': '9',
            '⁺': '+', '⁻': '-', '⁽': '(', '⁾': ')', 'ⁿ': 'n', 'ⁱ': 'i'}
_SUB_INV = {'₀': '0', '₁': '1', '₂': '2', '₃': '3', '₄': '4', '₅': '5', '₆': '6', '₇': '7', '₈': '8', '₉': '9',
            '₊': '+', '₋': '-', '₍': '(', '₎': ')'}
_RE_SUP = re.compile('[' + re.escape(''.join(_SUP_INV)) + ']+')
_RE_SUB = re.compile('[' + re.escape(''.join(_SUB_INV)) + ']+')
_CABECALHO = re.compile(r"^## Página (\d+)\b[^\n]*$", re.M)


def para_llm(t: str) -> str:
    """Igual ao para_llm dos extratores: é assim que cada bloco entra no documento."""
    if not t:
        return t
    t = _RE_SUP.sub(lambda m: '^{' + ''.join(_SUP_INV[c] for c in m.group()) + '}', t)
    return _RE_SUB.sub(lambda m: '_{' + ''.join(_SUB_INV[c] for c in m.group()) + '}', t)


def no_documento(md_bloco: str) -> str:
    """O texto de um bloco como ele aparece no documento."""
    return para_llm((md_bloco or "").strip())


def ordem(bloco_id: str | None) -> int:
    """'p5-b3' -> 3: a posição do bloco na página."""
    m = re.search(r"-b(\d+)$", bloco_id or "")
    return int(m.group(1)) if m else 0


def paginas(md: str) -> dict[int, tuple[int, int]]:
    """Página -> (início, fim) da seção dela no documento."""
    cabs = list(_CABECALHO.finditer(md))
    faixas: dict[int, tuple[int, int]] = {}
    for k, m in enumerate(cabs):
        fim = cabs[k + 1].start() if k + 1 < len(cabs) else len(md)
        faixas.setdefault(int(m.group(1)), (m.end(), fim))
    return faixas


def trocar(md: str, trocas: list[dict]) -> tuple[str, int, list[dict]]:
    """Leva as trocas ao documento. Cada troca: {pagina, ordem, pares: [(velho, novo), ...]},
    com os textos já no formato do documento (no_documento). `pares` são as formas que o
    trecho pode ter no documento, da mais provável para a menos, cada uma com o texto que
    entra no lugar dela (uma tabela pode estar numa versão de rodada anterior; uma figura
    cuja legenda foi associada depois está no documento só com a descrição).

    A busca fica dentro da seção da página e anda na ordem dos blocos; se o trecho não
    estiver depois do anterior, procura na página toda um trecho que ainda não foi usado.
    Documento sem cabeçalho de página: a busca é no documento todo.
    Devolve (documento novo, trocas feitas, trocas não achadas)."""
    faixas = paginas(md)
    usados: list[tuple[int, int]] = []
    subs: list[tuple[int, int, str]] = []
    faltam: list[dict] = []
    por_pagina: dict[int, list[dict]] = defaultdict(list)
    for t in trocas:
        por_pagina[t["pagina"]].append(t)

    def livre(a: int, b: int) -> bool:
        return all(b <= x or a >= y for x, y in usados)

    for pag, lista in por_pagina.items():
        ini, fim = faixas.get(pag, (0, len(md)))
        cursor = ini
        for t in sorted(lista, key=lambda t: t["ordem"]):
            achou = None
            for velho, novo in t["pares"]:
                if not velho:
                    continue
                for comeco in (cursor, ini):
                    j = md.find(velho, comeco, fim)
                    while j >= 0 and not livre(j, j + len(velho)):
                        j = md.find(velho, j + 1, fim)
                    if j >= 0:
                        achou = (j, j + len(velho), novo)
                        break
                if achou:
                    break
            if not achou:
                faltam.append(t)
                continue
            usados.append(achou[:2])
            subs.append(achou)
            cursor = achou[1]
    for a, b, novo in sorted(subs, reverse=True):
        md = md[:a] + novo + md[b:]
    return md, len(subs), faltam
