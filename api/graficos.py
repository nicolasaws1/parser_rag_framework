# -*- coding: utf-8 -*-
"""Gráficos na vetorização: o que entra, o que é recusado e por quê.

Um gráfico chega à vetorização como bloco de figura de um documento extraído:
tipo `grafico` no `page_blocks` ou na edição manual da tela Analisar. Não há
outra porta de entrada. O site monta o pacote, a GPU fatia e calcula os
vetores, o site (ou o próprio script, com --enviar) grava no Qdrant.

Gráfico, no SB100, é dado plotado (linha, barra, dispersão, pizza, boxplot),
esquema, diagrama ou fluxograma. Fotografia, micrografia, gel e imagem sem dado
são `foto`, e seguem a regra antiga: este arquivo não as toca.

Formatos aceitos (o mesmo texto está no README, seção "Figuras e gráficos"):

    com recorte   bloco `grafico` com id pN-bM e recorte JPEG ou PNG no bucket
                  `images`, em <pasta do documento>/figuras/pN-bM.<jpg|jpeg|png>,
                  com o mesmo pN-bM do bloco. Legenda e descrição são opcionais
    sem recorte   bloco `grafico` com id pN-bM e legenda ou descrição: o Chandra
                  achou a figura sem o YOLO ter marcado a região. Entra com
                  `figura: null` no payload

Tudo o que não cabe nisso é recusado com um código fixo (CODIGOS), para a tela,
o terminal e o log dizerem a mesma coisa. Gráfico recusado não vira ponto.

Só biblioteca padrão: o servidor do site e o script da GPU importam este
arquivo, como importam o chunker.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

TIPO = "grafico"
EXTENSOES = (".jpg", ".jpeg", ".png")
PASTA_RECORTES = "figuras"          # <pasta do documento>/figuras/pN-bM.jpg

_ID = re.compile(r"^p(\d+)-b(\d+)$")

# código -> motivo. O código não muda depois de publicado: é por ele que se
# filtra o log (evento grafico_recusado) e que a tela explica o que fazer.
CODIGOS = {
    "GRAFICO_SEM_ID": "o bloco não tem id no formato pN-bM; o ponto não teria como "
                      "voltar ao bloco de origem",
    "GRAFICO_ID_PAGINA": "o id do bloco é de outra página",
    "GRAFICO_VAZIO": "sem recorte, sem legenda e sem descrição: não há o que vetorizar",
    "GRAFICO_RECORTE_LOCAL": "o recorte aponta para a pasta local da extração "
                             "(figures/...), que não existe no bucket. Rode "
                             "scripts/gerar_figuras.py --aplicar",
    "GRAFICO_RECORTE_FORMATO": "o recorte não é JPEG nem PNG",
    "GRAFICO_RECORTE_CAMINHO": "o recorte não está em <pasta do documento>/figuras/",
    "GRAFICO_RECORTE_OUTRO_BLOCO": "o nome do recorte é de outro bloco: a imagem "
                                   "seria de outra figura. Rode scripts/gerar_figuras.py "
                                   "--refazer --aplicar --doc <documento>",
}

# os que a regra antiga já pulava sem avisar: não reservam índice no chunker
SEM_TRECHO = ("GRAFICO_VAZIO",)


def _erro(codigo: str, bloco: dict, pagina) -> dict:
    return {"codigo": codigo, "motivo": CODIGOS[codigo],
            "bloco": bloco.get("id"), "pagina": pagina,
            "figura": bloco.get("fig") or None}


def _texto(bloco: dict) -> bool:
    return bool((bloco.get("caption") or "").strip() or (bloco.get("md") or "").strip())


def validar(bloco: dict, pagina: int | None = None) -> dict | None:
    """None se o gráfico pode entrar; senão {codigo, motivo, bloco, pagina, figura}.

    `bloco` é o do `layout.json` / `blocos.json` (id, tipo, md, caption, fig).
    Bloco que não é `grafico` não é assunto daqui e passa sempre.
    """
    if (bloco.get("tipo") or "") != TIPO:
        return None
    bid = str(bloco.get("id") or "")
    m = _ID.match(bid)
    if not m:
        return _erro("GRAFICO_SEM_ID", bloco, pagina)
    if pagina is not None and int(m.group(1)) != int(pagina):
        return _erro("GRAFICO_ID_PAGINA", bloco, pagina)

    fig = str(bloco.get("fig") or "").strip()
    if not fig:
        return None if _texto(bloco) else _erro("GRAFICO_VAZIO", bloco, pagina)

    caminho = PurePosixPath(fig.replace("\\", "/"))
    if caminho.parts and caminho.parts[0] == "figures":
        return _erro("GRAFICO_RECORTE_LOCAL", bloco, pagina)
    if caminho.suffix.lower() not in EXTENSOES:
        return _erro("GRAFICO_RECORTE_FORMATO", bloco, pagina)
    if len(caminho.parts) < 3 or caminho.parts[-2] != PASTA_RECORTES:
        return _erro("GRAFICO_RECORTE_CAMINHO", bloco, pagina)
    if caminho.stem != bid:
        return _erro("GRAFICO_RECORTE_OUTRO_BLOCO", bloco, pagina)
    return None


def conferir(paginas: list[dict]) -> dict:
    """Os gráficos de um documento (formato do blocos.json): quais entram e
    quais são recusados. Não olha texto, tabela nem foto."""
    aceitos, recusados = [], []
    for pg in paginas:
        for b in pg.get("blocos") or []:
            if (b.get("tipo") or "") != TIPO:
                continue
            e = validar(b, pg.get("n"))
            if e:
                recusados.append(e)
            else:
                aceitos.append(b.get("id"))
    return {"aceitos": aceitos, "recusados": recusados}


def linha(erro: dict) -> str:
    """Uma linha para o terminal: 'p3-b2 (pág. 3) GRAFICO_VAZIO: motivo'."""
    return f"{erro.get('bloco') or '?'} (pág. {erro.get('pagina')}) {erro['codigo']}: {erro['motivo']}"
