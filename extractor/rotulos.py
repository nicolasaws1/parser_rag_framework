# -*- coding: utf-8 -*-
"""Rótulo de layout de cada bloco: o que o leitor da página disse que ele é.

O Chandra marca cada bloco com `data-label` ("Section-Header", "Page-Header",
"Text"...), o Docling com `DocItemLabel` ("section_header", "page_header",
"text"...) e o YOLO (DocLayout) com a classe da região ("title", "plain_text",
"abandon"...). Até 11/12/2026 a extração usava isso só para separar tabela e
figura e jogava o resto fora: todo bloco de texto saía como `texto`, e o
chunker tinha de adivinhar o título de seção pela forma da linha (curta, sem
ponto final, caixa alta...). Na checagem desse dia, isso deu cerca de 15%
de títulos falsos ("RESEARCH ARTICLE", "ISSN 2311-5904", lista de autores) e
perdeu os títulos em letra normal sem número ("Análisis estadístico").

Agora cada bloco guarda dois campos a mais, sem mudar nenhum dos que existiam:

    rotulo          o vocabulário comum abaixo, igual para os três leitores
    rotulo_origem   quem disse e com que nome: "chandra:Section-Header",
                    "docling:section_header", "yolo:title"

Bloco sem `rotulo` quer dizer que ninguém rotulou (extração antiga, ou trecho
que só o PyMuPDF achou fora de qualquer região do YOLO). Quem lê não deve
tratar isso como "texto": é "não se sabe".

O `tipo` do bloco (texto, tabela, grafico, foto, formula) continua sendo o que
manda no resto do sistema. O rótulo é informação a mais, não substitui o tipo.

Sem dependência nenhuma: os dois extratores importam este arquivo, e o teste
roda sem GPU.
"""
from __future__ import annotations

import re

# vocabulário comum
TITULO = "titulo"                    # título de seção ou subseção
TITULO_DOCUMENTO = "titulo_documento"
CABECALHO = "cabecalho"              # cabeçalho corrido da página
RODAPE = "rodape"                    # rodapé corrido da página
MARGEM = "margem"                    # cabeçalho, rodapé ou número de página (o YOLO não separa)
LEGENDA = "legenda"
NOTA = "nota"                        # nota de rodapé, nota de tabela
LISTA = "lista"
FORMULA = "formula"
SUMARIO = "sumario"
REFERENCIAS = "referencias"
TEXTO = "texto"
TABELA = "tabela"
FIGURA = "figura"
QUIMICA = "quimica"                  # estrutura química desenhada
CODIGO = "codigo"
FORMULARIO = "formulario"
OUTRO = "outro"                      # rótulo que veio, mas não está no mapa

TITULOS = (TITULO, TITULO_DOCUMENTO)


def _chave(nome) -> str:
    """"Section-Header", "section_header" e "SectionHeader" viram a mesma chave."""
    return re.sub(r"[^a-z]", "", str(getattr(nome, "value", nome) or "").lower())


# Chandra (prompt ocr_layout, datalab-to/chandra, chandra/prompts.py) e Docling
# (docling_core DocItemLabel) não têm nome em comum que signifique coisas
# diferentes, então dividem o mesmo mapa. "title" só existe no Docling, e lá é o
# título do documento.
_LEITORES = {
    # Chandra
    "sectionheader": TITULO, "pageheader": CABECALHO, "pagefooter": RODAPE,
    "caption": LEGENDA, "footnote": NOTA, "listgroup": LISTA,
    "equationblock": FORMULA, "tableofcontents": SUMARIO, "bibliography": REFERENCIAS,
    "text": TEXTO, "table": TABELA, "image": FIGURA, "figure": FIGURA, "diagram": FIGURA,
    "chemicalblock": QUIMICA, "codeblock": CODIGO, "form": FORMULARIO,
    # Docling (os que o Chandra não tem)
    "title": TITULO_DOCUMENTO, "listitem": LISTA, "formula": FORMULA,
    "documentindex": SUMARIO, "reference": REFERENCIAS, "paragraph": TEXTO,
    "picture": FIGURA, "chart": FIGURA, "code": CODIGO, "keyvalueregion": FORMULARIO,
    "checkboxselected": FORMULARIO, "checkboxunselected": FORMULARIO,
    "handwrittentext": TEXTO,
}

# DocLayout-YOLO (DocStructBench). "title" aqui é qualquer título, de seção ou do
# documento; "abandon" é o que fica na margem: cabeçalho, rodapé, número de página.
_YOLO = {
    "title": TITULO, "plaintext": TEXTO, "abandon": MARGEM, "figure": FIGURA,
    "figurecaption": LEGENDA, "table": TABELA, "tablecaption": LEGENDA,
    "tablefootnote": NOTA, "isolateformula": FORMULA, "formulacaption": LEGENDA,
}


def rotular(leitor: str, nome) -> dict:
    """Campos a juntar no bloco. `leitor` é "chandra" ou "docling"; `nome` é o
    rótulo como ele deu (texto ou DocItemLabel). Sem rótulo, devolve {}."""
    bruto = str(getattr(nome, "value", nome) or "").strip()
    if not bruto:
        return {}
    mapa = _YOLO if leitor == "yolo" else _LEITORES
    return {"rotulo": mapa.get(_chave(bruto), OUTRO), "rotulo_origem": f"{leitor}:{bruto}"}


def _area(b) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def pela_regiao_yolo(bbox, regioes, classes: dict, minimo: float = 0.5) -> dict:
    """Para o bloco que nenhum leitor rotulou (a rede de segurança do PyMuPDF):
    a classe da região do YOLO que contém a maior parte dele. Precisa cobrir pelo
    menos `minimo` da área do bloco; senão devolve {} em vez de chutar.

    `classes` é o CLASSES_YOLO do extrator (id -> nome)."""
    if not bbox or not regioes:
        return {}
    a = _area(bbox)
    if a <= 0:
        return {}
    melhor, fracao = None, 0.0
    for r in regioes:
        rb = r.get("bbox")
        if not rb:
            continue
        inter = [max(bbox[0], rb[0]), max(bbox[1], rb[1]), min(bbox[2], rb[2]), min(bbox[3], rb[3])]
        f = _area(inter) / a if inter[2] > inter[0] and inter[3] > inter[1] else 0.0
        if f > fracao:
            melhor, fracao = r, f
    if melhor is None or fracao < minimo:
        return {}
    return rotular("yolo", classes.get(melhor.get("classe_id"), ""))


def eh_titulo(bloco: dict) -> bool | None:
    """True/False quando o bloco tem rótulo; None quando ninguém rotulou (aí quem
    chama decide, por exemplo com a heurística de forma do chunker)."""
    r = (bloco or {}).get("rotulo")
    if not r:
        return None
    return r in TITULOS
