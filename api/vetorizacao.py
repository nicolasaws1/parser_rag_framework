# -*- coding: utf-8 -*-
"""Vetorização: o lado do site.

Mesmo desenho da extração. O computador que calcula os embeddings (GPU no Colab
ou na nuvem) não recebe chave nenhuma:

    site --pacote_....zip--> GPU --rodar_vetorizacao.py--> vetores_....zip --upload--> site --> Qdrant

O pacote leva os blocos de cada documento (já com as edições manuais aplicadas),
o .md legível e os metadados da curadoria. Quem fatia e calcula os vetores é o
script; quem grava no Qdrant é o site, que tem a chave.

Escolher a coleção é parte do pedido, não detalhe: um documento pode estar em
uma coleção e não em outra, e a pergunta "já foi vetorizado?" só faz sentido
dentro de uma coleção. A resposta vem do próprio Qdrant, por dois caminhos:

    pontos novos   payload.pdf_id
    pontos antigos payload.file  (os scripts de antes gravavam só o nome do
                                  arquivo da curadoria, sem id)

Sem o segundo, o site mandaria revetorizar os 17 mil pontos que já existem.

Só HTTP, sem qdrant-client nem numpy: a CPU do servidor anuncia apenas SSE2, e
um import que exige instrução que a máquina não tem derrubaria o site inteiro.
"""
from __future__ import annotations

import array
import base64
import io
import json
import os
import re
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from api import chunker, extracao, graficos, redis_rag

MODELO_DENSO = "Qwen/Qwen3-Embedding-0.6B"
MODELO_ESPARSO = "opensearch-project/opensearch-neural-sparse-encoding-doc-v2-distill"
DIM = 1024
NOME_DENSO = "vetor_denso"
NOME_ESPARSO = "vetor_esparso"
MODELOS = {"denso": MODELO_DENSO, "esparso": MODELO_ESPARSO}

MAX_PACOTE = 200            # documentos por pacote: só texto (111 deram 3,7 MB), mas montar
                            # leva ~0,3 s por documento e o Cloudflare corta resposta em 100 s
TAMANHO_MAXIMO = 600 * 2**20
LOTE_UPSERT = 64
_NOME_OK = re.compile(r"^[a-z0-9][a-z0-9_]{2,62}$")


# ─────────────────────────────── Qdrant ─────────────────────────────────────

def _qd() -> tuple[str, dict]:
    # dentro do contêiner, localhost é o próprio contêiner: o QDRANT_URL antigo
    # (http://localhost:6333) não alcança o Qdrant. O externo funciona dos dois lados.
    url = (os.environ.get("QDRANT_URL_EXTERNO") or os.environ.get("QDRANT_URL") or "").rstrip("/")
    if not url:
        raise RuntimeError("QDRANT_URL_EXTERNO não está no .env")
    return url, {"api-key": os.environ.get("QDRANT_API_KEY", "")}


def _req(metodo: str, caminho: str, **kw) -> dict:
    url, h = _qd()
    r = httpx.request(metodo, url + caminho, headers=h, timeout=kw.pop("timeout", 60), **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"Qdrant {r.status_code}: {r.text[:200]}")
    return r.json()


# Leitura para quem está fora. O Qdrant daqui tem uma chave só, que lê, grava e
# apaga qualquer coleção: ela não sai do site. Quem recupera entra com a chave do
# site e alcança apenas o que está nesta lista. O que não está é recusado,
# inclusive rota que uma versão nova do Qdrant venha a ter.
_COLECAO = r"collections/[A-Za-z0-9_-]{1,255}"
LEITURA = {"GET": re.compile(rf"(collections)?|{_COLECAO}(/exists|/points/[0-9a-fA-F-]{{1,36}})?"),
           "POST": re.compile(rf"{_COLECAO}/(facet|points(/scroll|/count|/(query|search)(/batch|/groups)?)?)")}
LEITURA_MAX = 1000
_leitor = httpx.Client(timeout=60)       # conexão reaproveitada: a busca não paga o TLS toda vez


def _maior_pedido(x) -> int:
    """O maior `limit`, `group_size` ou lista de `ids`, em qualquer nível da consulta."""
    if isinstance(x, list):
        return max((_maior_pedido(v) for v in x if isinstance(v, (dict, list))), default=0)
    if not isinstance(x, dict):
        return 0
    return max([v for k, v in x.items() if k in ("limit", "group_size") and isinstance(v, int)]
               + [len(v) for k, v in x.items() if k == "ids" and isinstance(v, list)]
               + [_maior_pedido(v) for v in x.values()], default=0)


def ler(metodo: str, caminho: str, corpo: dict | None = None,
        params: dict | None = None) -> tuple[int, bytes]:
    """Repassa uma consulta ao Qdrant e devolve (status, JSON em bytes)."""
    caminho = caminho.strip("/")
    if metodo not in LEITURA or not LEITURA[metodo].fullmatch(caminho):
        raise PermissionError(f"{metodo} /{caminho}: por aqui o Qdrant é só leitura")
    if _maior_pedido(corpo) > LEITURA_MAX:
        raise ValueError(f"no máximo {LEITURA_MAX} pontos por pedido; use o offset para continuar")
    url, h = _qd()
    params = {k: v for k, v in (params or {}).items() if k in ("timeout", "consistency")}
    try:
        r = _leitor.request(metodo, f"{url}/{caminho}", headers=h, params=params,
                            json=(corpo or {}) if metodo == "POST" else None)
    except httpx.HTTPError as e:
        raise RuntimeError(f"sem resposta ({type(e).__name__})")
    if r.status_code in (401, 403) or r.status_code >= 500:
        raise RuntimeError(f"Qdrant {r.status_code}")      # a chave do site, não a de quem pediu
    if metodo == "GET" and r.status_code == 200 and re.fullmatch(_COLECAO, caminho):
        j = r.json()             # quem criou e quem editou são e-mails da equipe
        meta = (j["result"].get("config") or {}).get("metadata") or {}
        for k in ("criada_por", "descricao_editada_por"):
            meta.pop(k, None)
        return 200, json.dumps(j, ensure_ascii=False).encode()
    return r.status_code, r.content


def acesso_direto() -> dict:
    """Endereço e chave do Qdrant, para o notebook que grava os vetores."""
    url, h = _qd()
    if not h["api-key"]:
        raise RuntimeError("QDRANT_API_KEY não está no .env")
    return {"url": url, "chave": h["api-key"]}


def compativel(info: dict) -> tuple[bool, str]:
    p = (info.get("config") or {}).get("params") or {}
    v = (p.get("vectors") or {}).get(NOME_DENSO) or {}
    if v.get("size") != DIM:
        return False, f"sem {NOME_DENSO} de {DIM} dimensões"
    if str(v.get("distance", "")).lower() != "cosine":
        return False, "distância não é cosseno"
    if NOME_ESPARSO not in (p.get("sparse_vectors") or {}):
        return False, f"sem {NOME_ESPARSO}"
    return True, ""


def listar_colecoes() -> list[dict]:
    nomes = [c["name"] for c in _req("GET", "/collections")["result"]["collections"]]
    fora = []
    for n in sorted(nomes):
        info = _req("GET", f"/collections/{n}")["result"]
        ok, motivo = compativel(info)
        meta = (info.get("config") or {}).get("metadata") or {}
        fora.append({"nome": n, "pontos": info.get("points_count") or 0,
                     "compativel": ok, "motivo": motivo,
                     "teste": n.startswith("teste_"), "info": meta})
    return fora


DESCRICAO_MAX = 2000


def _descricao(texto: str) -> str:
    texto = (texto or "").strip()
    if len(texto) < 10:
        raise ValueError("escreva uma descrição para a coleção (pelo menos 10 caracteres)")
    if len(texto) > DESCRICAO_MAX:
        raise ValueError(f"descrição longa demais (máximo {DESCRICAO_MAX} caracteres)")
    return texto


def criar_colecao(nome: str, descricao: str = "", quem: str = "",
                  estrategia: str = "recursive", tamanho: int = chunker.TAMANHO,
                  sobreposicao_pct: int = 20, pais: str = "secao") -> dict:
    """Cria a coleção e grava nela, como metadado do próprio Qdrant, a descrição
    escrita por quem criou e o que já se sabe na hora: data, autor, modelos e
    fatiamento. Fica junto da coleção, para quem a consultar de outro lugar.

    A estratégia de chunking (do LangChain), o tamanho dos trechos e a
    sobreposição são escolhidos aqui e não mudam depois: todo pacote desta
    coleção sai com eles, então os trechos nunca se misturam.

    `pais="secao"`, o padrão, liga o pai e filho: os trechos são cortados dentro
    das seções do artigo e cada um aponta para a sua, guardada no Redis. Com
    `pais=""` a coleção sai sem isso, e não dá para ligar depois."""
    if not _NOME_OK.match(nome or ""):
        raise ValueError("nome: 3 a 63 caracteres, só minúsculas, números e _")
    descricao = _descricao(descricao)
    estrategia = (estrategia or "").strip().lower()
    if estrategia not in chunker.ESTRATEGIAS:
        raise ValueError(f"estratégia de chunking: escolha {', '.join(chunker.ESTRATEGIAS)}")
    if tamanho not in chunker.TAMANHOS:
        raise ValueError(f"tamanho dos trechos: escolha {', '.join(map(str, chunker.TAMANHOS))}")
    if sobreposicao_pct not in chunker.SOBREPOSICOES_PCT:
        raise ValueError("sobreposição: escolha "
                         + ", ".join(f"{p}%" for p in chunker.SOBREPOSICOES_PCT))
    pais = chunker.normalizar_pais(pais)
    if pais and redis_rag.vivo() != "ok":
        raise ValueError("pai e filho precisa do Redis, e ele não está respondendo neste servidor")
    existentes = {c["name"] for c in _req("GET", "/collections")["result"]["collections"]}
    if nome in existentes:
        raise ValueError(f"a coleção {nome} já existe")
    _req("PUT", f"/collections/{nome}", json={
        "vectors": {NOME_DENSO: {"size": DIM, "distance": "Cosine"}},
        "sparse_vectors": {NOME_ESPARSO: {}},
    })
    _indices(nome)
    if pais:                     # agrupar a busca por pai pede índice
        _req("PUT", f"/collections/{nome}/index", params={"wait": "true"},
             json={"field_name": "parentchunk_id", "field_schema": "keyword"})
    info = {"descricao": descricao,
            "criada_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "criada_por": quem, "modelo_denso": MODELO_DENSO, "modelo_esparso": MODELO_ESPARSO,
            "chunk": tamanho, "sobreposicao": chunker.sobreposicao_de(tamanho, sobreposicao_pct),
            "sobreposicao_pct": sobreposicao_pct, "chunk_unidade": "caracteres",
            "estrategia": estrategia, "chunk_biblioteca": "langchain-text-splitters",
            "versao_chunker": chunker.versao(estrategia, pais)}
    if pais:
        info |= {"pais": pais, "pai_min": chunker.PAI_MIN, "pai_max": chunker.PAI_MAX}
    _req("PATCH", f"/collections/{nome}", json={"metadata": info})
    return {"nome": nome, "pontos": 0, "compativel": True, "motivo": "",
            "teste": nome.startswith("teste_"), "info": info}


def descrever_colecao(nome: str, descricao: str, quem: str = "") -> dict:
    """Troca a descrição. O Qdrant junta o metadado novo com o que já havia,
    então data de criação e modelos continuam lá."""
    descricao = _descricao(descricao)
    existentes = {c["name"] for c in _req("GET", "/collections")["result"]["collections"]}
    if nome not in existentes:
        raise ValueError(f"a coleção {nome} não existe")
    _req("PATCH", f"/collections/{nome}", json={"metadata": {
        "descricao": descricao, "descricao_editada_por": quem,
        "descricao_editada_em": datetime.now(timezone.utc).isoformat(timespec="seconds")}})
    return (_req("GET", f"/collections/{nome}")["result"].get("config") or {}).get("metadata") or {}


def _indices(colecao: str) -> None:
    """Índice de payload em pdf_id e file: filtrar e apagar por documento fica
    instantâneo. Idempotente; nas coleções antigas é criado na primeira vez."""
    for campo in ("pdf_id", "file"):
        try:
            _req("PUT", f"/collections/{colecao}/index", params={"wait": "true"},
                 json={"field_name": campo, "field_schema": "keyword"})
        except RuntimeError:
            pass


def remover_colecao(nome: str) -> None:
    _req("DELETE", f"/collections/{nome}")


# ─────────────────── quem já está em cada coleção ──────────────────────────

_CACHE: dict[str, tuple[float, dict]] = {}
# coleção -> pdf_id -> os valores de `file` exatamente como estão nos pontos
# antigos. Apagar precisa do valor exato (o filtro do Qdrant não normaliza), e
# os scripts de antes gravaram ora "X.pdf", ora "X.md".
_ARQUIVOS: dict[str, dict[str, set[str]]] = {}
# coleção -> pdf_id -> resumo dos pontos que têm pdf_id (gravados pelo site ou
# direto pelo script da GPU): quantos, maior índice, fatiamento, modelos, quando
_NOVOS: dict[str, dict[str, dict]] = {}
_CAMPOS_NOVOS = ["pdf_id", "file", "chunk_index", "config_chunk", "config_overlap",
                 "modelo_denso", "modelo_esparso", "origem_texto", "ingestao"]


def _chave_arquivo(nome: str) -> str:
    """Normaliza o `file` dos pontos antigos e o `document_url` do banco para a
    mesma forma: os scripts antigos gravavam ora o .pdf, ora o .md."""
    base = re.sub(r"\.(pdf|md)$", "", (nome or "").strip(), flags=re.I)
    return re.sub(r"\s+", " ", base).lower()


def pontos_por_documento(sb, colecao: str, usar_cache: bool = True) -> dict[str, int]:
    """pdf_id -> quantos pontos ele tem nesta coleção (novos e antigos)."""
    agora = time.time()
    if usar_cache and colecao in _CACHE and agora - _CACHE[colecao][0] < 60:
        return _CACHE[colecao][1]

    docs = sb.table("pdfs").select("id,pdf_file,document_url").execute().data
    por_arquivo: dict[str, str] = {}
    for d in docs:
        for nome in (d.get("document_url"), d.get("pdf_file")):
            if nome:
                por_arquivo[_chave_arquivo(nome)] = d["id"]

    contagem: dict[str, int] = {}
    arquivos: dict[str, set[str]] = {}
    novos: dict[str, dict] = {}
    oferta = None
    while True:
        corpo = {"limit": 1000, "with_payload": _CAMPOS_NOVOS, "with_vector": False}
        if oferta is not None:
            corpo["offset"] = oferta
        r = _req("POST", f"/collections/{colecao}/points/scroll", json=corpo, timeout=120)["result"]
        for p in r["points"]:
            pl = p.get("payload") or {}
            pid = pl.get("pdf_id") or por_arquivo.get(_chave_arquivo(pl.get("file") or ""))
            if pid:
                contagem[pid] = contagem.get(pid, 0) + 1
                if not pl.get("pdf_id") and pl.get("file"):
                    arquivos.setdefault(pid, set()).add(pl["file"])
                elif pl.get("pdf_id"):
                    nv = novos.setdefault(pid, {"pontos": 0, "max_indice": -1, "ingestao": ""})
                    nv["pontos"] += 1
                    nv["max_indice"] = max(nv["max_indice"], int(pl.get("chunk_index") or 0))
                    nv["ingestao"] = max(nv["ingestao"], pl.get("ingestao") or "")
                    for k in ("config_chunk", "config_overlap", "modelo_denso",
                              "modelo_esparso", "origem_texto"):
                        nv.setdefault(k, pl.get(k))
        oferta = r.get("next_page_offset")
        if oferta is None:
            break
    _CACHE[colecao] = (agora, contagem)
    _ARQUIVOS[colecao] = arquivos
    _NOVOS[colecao] = novos
    return contagem


def _falta_confirmar(registro: dict | None, novo: dict | None) -> bool:
    """Pontos novos que o registro do banco ainda não conhece: gravados direto
    pelo script da GPU, ou regravados depois do último registro."""
    if not novo:
        return False
    if not registro or not registro.get("ok"):
        return True
    return (registro.get("pontos") != novo["pontos"]
            or (registro.get("finished_at") or "")[:19] < novo["ingestao"][:19])


def config_da_colecao(colecao: str) -> dict | None:
    """Fatiamento dos pontos que já estão lá, para avisar quando misturar."""
    r = _req("POST", f"/collections/{colecao}/points/scroll",
             json={"limit": 1, "with_payload": ["config_chunk", "config_overlap",
                                                 "chunk_type", "versao_chunker",
                                                 "estrategia_chunk"],
                   "with_vector": False})["result"]["points"]
    return (r[0].get("payload") or {}) if r else None


def status_documentos(sb, colecao: str) -> list[dict]:
    """Documentos extraídos e a situação de cada um NESTA coleção."""
    pontos = pontos_por_documento(sb, colecao)
    novos = _NOVOS.get(colecao, {})
    from api.curadoria import nao_aprovado
    # todos os extraídos: o que a curadoria não aprovou aparece marcado
    pdfs = (sb.table("pdfs").select("id,pdf_file,total_pages,extracted,document_url,curation_status")
            .eq("extracted", True).execute().data)
    ids = [p["id"] for p in pdfs]
    metas = {m["pdf_id"]: m for m in sb.table("article_metadata")
             .select("pdf_id,title,year,category").in_("pdf_id", ids).execute().data}
    try:
        reg = {v["pdf_id"]: v for v in sb.table("vectorizations").select("*")
               .eq("collection", colecao).execute().data}
    except Exception:
        reg = {}
    try:
        editados = {e["pdf_id"] for e in sb.table("document_edits").select("pdf_id").execute().data}
    except Exception:
        editados = set()
    fora = []
    for p in pdfs:
        n = pontos.get(p["id"], 0)
        r = reg.get(p["id"])
        if _falta_confirmar(r, novos.get(p["id"])):
            r = None
        fora.append({
            "pdf_id": p["id"], "arquivo": p["pdf_file"], "paginas": p["total_pages"],
            "titulo": (metas.get(p["id"]) or {}).get("title"),
            "ano": (metas.get(p["id"]) or {}).get("year"),
            "vetorizado": n > 0, "pontos": n,
            "quando": (r or {}).get("finished_at"),
            "como": ({"chunk": r.get("chunk_size"), "overlap": r.get("chunk_overlap"),
                      "denso": r.get("dense_model"), "origem": r.get("origem_texto")}
                     if r else ({"pendente": True} if p["id"] in novos
                                else {"legado": True} if n else None)),
            "editado": p["id"] in editados,
            "curadoria": p.get("curation_status") or "",
            "aprovado": not nao_aprovado(p.get("curation_status")),
        })
    fora.sort(key=lambda d: (d["vetorizado"], (d["titulo"] or d["arquivo"]).lower()))
    return fora


# ─────────────────────────── pacote de ida ──────────────────────────────────

def paginas_do_documento(sb, pdf_id: str) -> tuple[list[dict], str]:
    """Blocos na forma do layout.json, com a edição manual aplicada por cima.

    A curadoria corrige o texto na tela de Analisar; vetorizar a extração crua
    jogaria fora essa correção. Devolve também de onde veio o texto.
    """
    # com .order: sem ele, cada página de 1.000 linhas pode vir numa ordem, e documento
    # grande (Boletim 100, 5.074 blocos) volta com blocos repetidos e outros faltando
    bl, off = [], 0
    while True:
        lote = (sb.table("page_blocks").select("page_number,block_type,markdown_text,bbox,layout")
                .eq("pdf_id", pdf_id).order("id").range(off, off + 999).execute().data)
        if not lote:
            break
        bl += lote
        off += 1000
    por_pag: dict[int, list] = {}
    for b in bl:
        lay = dict(b.get("layout") or {})
        # a coluna é o que a reclassificação corrige; o layout guarda o que a extração disse
        lay["tipo"] = b.get("block_type") or lay.get("tipo")
        lay.setdefault("md", b.get("markdown_text"))
        lay.setdefault("bbox", b.get("bbox"))
        por_pag.setdefault(b["page_number"], []).append(lay)

    origem = "extracao"
    try:
        ed = (sb.table("document_edits").select("layout").eq("pdf_id", pdf_id)
              .execute().data)
    except Exception:
        ed = []
    for pg in ((ed[0].get("layout") if ed else None) or []):
        if isinstance(pg, dict) and pg.get("n") is not None and pg.get("blocos") is not None:
            por_pag[pg["n"]] = extracao.blocos_da_edicao(sb, pdf_id, pg["blocos"])
            origem = "edicao"
    return [{"n": n, "blocos": v} for n, v in sorted(por_pag.items())], origem


def _md(paginas: list[dict], titulo: str) -> str:
    linhas = [f"# {titulo}\n"]
    for pg in paginas:
        linhas.append(f"\n---\n\n## Página {pg['n']}\n")
        for b in sorted(pg["blocos"], key=chunker._ordem):
            if b.get("md"):
                linhas.append(b["md"].strip() + "\n")
    return "\n".join(linhas)


def artigo(sb, pdf_id: str) -> dict | None:
    """O artigo inteiro para mostrar a quem pesquisou: None se o documento não existe,
    `markdown` vazio se ainda não foi extraído.

    Sai dos mesmos blocos que viram trecho, com a edição manual por cima. O
    `pdfs.markdown` não serve: ele guarda a extração original, e em documento
    corrigido na tela o artigo mostrado seria diferente do trecho encontrado."""
    p = sb.table("pdfs").select("id,pdf_file,total_pages").eq("id", pdf_id).execute().data
    if not p:
        return None
    m = (sb.table("article_metadata").select("title,authors,year,doi,journal")
         .eq("pdf_id", pdf_id).execute().data or [{}])[0]
    paginas, origem = paginas_do_documento(sb, pdf_id)
    titulo = m.get("title") or p[0]["pdf_file"].removesuffix(".pdf")
    figuras = [{"pagina": pg["n"], "tipo": b.get("tipo"), "legenda": b.get("caption") or None,
                "imagem": b["fig"]}
               for pg in paginas for b in sorted(pg["blocos"], key=chunker._ordem)
               if b.get("tipo") in chunker.TIPOS_FIGURA and b.get("fig")]
    return {"pdf_id": pdf_id, "arquivo": p[0]["pdf_file"], "titulo": titulo,
            "autores": m.get("authors") or "", "ano": str(m.get("year") or ""),
            "doi": m.get("doi") or "", "periodico": m.get("journal") or "",
            "total_paginas": p[0]["total_pages"], "origem_texto": origem,
            "markdown": _md(paginas, titulo) if paginas else "", "figuras": figuras}


def _utc(quando: str | None) -> str:
    """extracted_at é "timestamp" sem fuso, gravado em UTC pelo servidor: diz isso no texto."""
    if not quando:
        return ""
    return quando if quando.endswith("Z") or quando[-6:-5] in "+-" else quando + "+00:00"


def estrategia_da_colecao(colecao: str) -> str:
    """A estratégia gravada no metadado da coleção. Coleção criada antes da
    escolha existir não tem: segue com a `blocos`, a de sempre, para os pontos
    novos não se misturarem com os que já estão lá."""
    return fatiamento_da_colecao(colecao)["estrategia"]


def fatiamento_da_colecao(colecao: str) -> dict:
    """Estratégia, tamanho e sobreposição gravados no metadado da coleção.
    Coleção sem eles (criada antes da escolha) segue com 1024/205, os de sempre."""
    meta = (_req("GET", f"/collections/{colecao}")["result"].get("config") or {}).get("metadata") or {}
    tamanho = int(meta.get("chunk") or chunker.TAMANHO)
    sobre = meta.get("sobreposicao")
    sobre = int(sobre) if sobre is not None else chunker.SOBREPOSICAO
    return {"estrategia": chunker.normalizar_estrategia(meta.get("estrategia")),
            "tamanho": tamanho, "sobreposicao": sobre,
            "pais": chunker.normalizar_pais(meta.get("pais"))}


# ────────────────────────────── pai e filho ─────────────────────────────────

def pais_do_documento(colecao: str, pdf_id: str, arquivo: str, titulo: str,
                      paginas: list[dict], estrategia: str, pais: str) -> list[dict]:
    """Os pais prontos para o Redis, com o id que os filhos vão levar."""
    fora = []
    for x in chunker.gerar_pais(paginas, estrategia, pais):
        fora.append({"id": chunker.id_do_pai(colecao, pdf_id, x, estrategia),
                     "colecao": colecao, "pdf_id": pdf_id, "arquivo": arquivo,
                     "documento": titulo, **x})
    return fora


def pais_dos_filhos(colecao: str, pdf_id: str) -> tuple[set[str], int]:
    """Os parentchunk_id que os pontos do documento usam, e quantos trechos de texto
    estão sem pai (tabela e figura de documento sem texto não têm mesmo)."""
    usados, sem, oferta = set(), 0, None
    while True:
        corpo = {"limit": 1000, "with_payload": ["parentchunk_id", "tipo"], "with_vector": False,
                 "filter": {"must": [{"key": "pdf_id", "match": {"value": pdf_id}}]}}
        if oferta is not None:
            corpo["offset"] = oferta
        r = _req("POST", f"/collections/{colecao}/points/scroll", json=corpo, timeout=120)["result"]
        for p in r["points"]:
            pl = p.get("payload") or {}
            if pl.get("parentchunk_id"):
                usados.add(pl["parentchunk_id"])
            elif pl.get("tipo") == "texto":
                sem += 1
        oferta = r.get("next_page_offset")
        if oferta is None:
            return usados, sem


def refazer_pais(sb, colecao: str, pdf_id: str, faltam: set[str], gravar: bool = True) -> set[str]:
    """Recria a partir dos blocos os pais que sumiram do Redis. O id sai do
    conteúdo: se o texto mudou desde a vetorização, o pai não volta igual e
    segue na lista devolvida, a dos que continuam faltando."""
    if not faltam:
        return set()
    p = sb.table("pdfs").select("pdf_file").eq("id", pdf_id).execute().data
    if not p:
        return set(faltam)
    m = (sb.table("article_metadata").select("title").eq("pdf_id", pdf_id).execute().data or [{}])[0]
    fat = fatiamento_da_colecao(colecao)
    paginas, _ = paginas_do_documento(sb, pdf_id)
    todos = pais_do_documento(colecao, pdf_id, p[0]["pdf_file"], m.get("title") or "",
                              paginas, fat["estrategia"], fat["pais"])
    achados = [x for x in todos if x["id"] in faltam]
    if gravar:
        redis_rag.gravar_pais(colecao, pdf_id, achados)
    return set(faltam) - {x["id"] for x in achados}


def montar_pacote(sb, colecao: str, ids: list[str], quem: str) -> tuple[bytes, dict]:
    if not ids:
        raise ValueError("escolha ao menos um documento")
    if len(ids) > MAX_PACOTE:
        raise ValueError(f"no máximo {MAX_PACOTE} documentos por pacote")
    pdfs = (sb.table("pdfs").select("id,pdf_file,total_pages,extracted,extracted_at,document_url")
            .in_("id", ids).execute().data)
    nao = [p["pdf_file"] for p in pdfs if not p["extracted"]]
    if nao:
        raise ValueError(f"{len(nao)} ainda não extraído(s): {nao[0]}")
    metas = {m["pdf_id"]: m for m in sb.table("article_metadata").select("*")
             .in_("pdf_id", ids).execute().data}

    fat = fatiamento_da_colecao(colecao)
    estrategia, pais = fat["estrategia"], fat["pais"]
    total_pais = 0
    pacote = datetime.now().strftime("%Y%m%d-%H%M") + "-" + uuid.uuid4().hex[:6]
    man = {"pacote": pacote, "colecao": colecao, "criado_por": quem,
           "criado_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "chunk": {"tamanho": fat["tamanho"], "sobreposicao": fat["sobreposicao"],
                     "estrategia": estrategia, "versao": chunker.versao(estrategia, pais),
                     **({"pais": pais} if pais else {})},
           "modelos": MODELOS, "documentos": [],
           # só a URL: a chave quem tem é quem roda, e ela não viaja no pacote
           "qdrant_url": _qd()[0]}
    buf = io.BytesIO()
    aceitos, recusados = 0, []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in pdfs:
            paginas, origem = paginas_do_documento(sb, p["id"])
            m = {k: v for k, v in (metas.get(p["id"]) or {}).items()
                 if k not in ("raw", "pdf_id", "id")}
            slug = p["pdf_file"].removesuffix(".pdf")
            z.writestr(f"docs/{slug}/blocos.json", json.dumps(paginas, ensure_ascii=False))
            z.writestr(f"docs/{slug}/{slug}.md", _md(paginas, m.get("title") or slug))
            if pais:
                # o pai nasce antes do filho: está no Redis quando o pacote sai. Se o
                # Redis não responder, RedisFora sobe daqui e nenhum pacote é entregue
                lista = pais_do_documento(colecao, p["id"], p["pdf_file"], m.get("title") or "",
                                          paginas, estrategia, pais)
                redis_rag.gravar_pais(colecao, p["id"], lista)
                total_pais += len(lista)
                z.writestr(f"docs/{slug}/pais.json", json.dumps(lista, ensure_ascii=False))
            # o pacote leva todos os blocos; a GPU recusa os mesmos gráficos que
            # este relatório aponta, pela mesma regra (chunker -> graficos)
            g = graficos.conferir(paginas)
            aceitos += len(g["aceitos"])
            recusados += [{**e, "pdf_id": p["id"], "arquivo": p["pdf_file"]} for e in g["recusados"]]
            man["documentos"].append({
                "pdf_id": p["id"], "pdf_file": p["pdf_file"], "slug": slug,
                "file": p.get("document_url") or p["pdf_file"],
                "paginas": p["total_pages"], "origem_texto": origem, "metadados": m,
                "extraido_em": _utc(p.get("extracted_at")),
                "graficos": {"aceitos": len(g["aceitos"]), "recusados": g["recusados"]}})
        z.writestr("pacote.json", json.dumps(man, ensure_ascii=False, indent=1))
    return buf.getvalue(), {"pacote": pacote, "documentos": len(man["documentos"]),
                            "colecao": colecao, "estrategia": estrategia,
                            **({"pais": total_pais} if pais else {}),
                            "graficos_aceitos": aceitos, "graficos_recusados": recusados}


def conferir_graficos(sb, ids: list[str]) -> dict:
    """Os gráficos dos documentos escolhidos: quais entram na vetorização e
    quais são recusados, com o código. Só lê; é a mesma regra do pacote."""
    if not ids:
        raise ValueError("escolha ao menos um documento")
    if len(ids) > MAX_PACOTE:
        raise ValueError(f"no máximo {MAX_PACOTE} documentos por consulta")
    pdfs = {p["id"]: p for p in sb.table("pdfs").select("id,pdf_file,extracted")
            .in_("id", ids).execute().data}
    docs, aceitos, recusados = [], 0, 0
    for pid in ids:
        p = pdfs.get(pid)
        if not p:
            docs.append({"pdf_id": pid, "erro": "documento não encontrado"})
            continue
        if not p["extracted"]:
            docs.append({"pdf_id": pid, "arquivo": p["pdf_file"], "erro": "ainda não extraído"})
            continue
        g = graficos.conferir(paginas_do_documento(sb, pid)[0])
        aceitos += len(g["aceitos"])
        recusados += len(g["recusados"])
        docs.append({"pdf_id": pid, "arquivo": p["pdf_file"], **g})
    return {"documentos": docs, "aceitos": aceitos, "recusados": recusados,
            "codigos": graficos.CODIGOS}


# ───────────────────────── vetores de volta ─────────────────────────────────

def decodificar_denso(b64: str) -> list[float]:
    a = array.array("f")
    a.frombytes(base64.b64decode(b64))
    return a.tolist()


def abrir_vetores(dados: bytes, destino: Path) -> Path:
    if len(dados) > TAMANHO_MAXIMO:
        raise ValueError("pacote acima de 600 MB")
    try:
        z = zipfile.ZipFile(io.BytesIO(dados))
    except zipfile.BadZipFile:
        raise ValueError("não é um arquivo .zip válido")
    for nome in z.namelist():
        alvo = (destino / nome).resolve()
        if not str(alvo).startswith(str(destino.resolve())):
            raise ValueError(f"caminho suspeito no zip: {nome}")
    z.extractall(destino)
    for cand in [destino] + sorted(p.parent for p in destino.glob("*/vetores.jsonl")):
        if (cand / "vetores.jsonl").exists() and (cand / "pacote.json").exists():
            return cand
    raise ValueError("faltam vetores.jsonl e pacote.json: é a saída do rodar_vetorizacao?")


def _ler(pasta: Path) -> tuple[dict, dict[str, list[dict]]]:
    man = json.loads((pasta / "pacote.json").read_text(encoding="utf-8"))
    por_doc: dict[str, list[dict]] = {}
    with open(pasta / "vetores.jsonl", encoding="utf-8") as f:
        for n, linha in enumerate(f, 1):
            if not linha.strip():
                continue
            try:
                p = json.loads(linha)
            except Exception:
                raise ValueError(f"vetores.jsonl, linha {n}: JSON inválido")
            por_doc.setdefault(p.get("pdf_id"), []).append(p)
    return man, por_doc


def conferir_vetores(sb, pasta: Path, colecao: str | None = None) -> dict:
    man, por_doc = _ler(pasta)
    col = colecao or man.get("colecao")
    cols = {c["nome"]: c for c in listar_colecoes()}
    if col not in cols:
        raise ValueError(f"a coleção {col} não existe no Qdrant")
    if not cols[col]["compativel"]:
        raise ValueError(f"a coleção {col} não aceita estes vetores: {cols[col]['motivo']}")

    avisos = []
    atual = config_da_colecao(col)
    # coleções antigas sem config_chunk no payload não dizem como foram fatiadas:
    # nesse caso não há com o que comparar
    if atual and atual.get("config_chunk") is not None and (
            str(atual.get("config_chunk")) != str(man["chunk"]["tamanho"])
            or str(atual.get("config_overlap")) != str(man["chunk"]["sobreposicao"])):
        avisos.append(f"a coleção já tem trechos de {atual.get('config_chunk')} com sobreposição "
                      f"{atual.get('config_overlap')}; este pacote usa {man['chunk']['tamanho']}/"
                      f"{man['chunk']['sobreposicao']}. Misturar fatiamentos atrapalha a busca.")
    # o pacote sai com a estratégia da coleção; diferente só se o zip foi mandado
    # para outra coleção (--colecao) ou feito antes da escolha existir
    est_pacote = chunker.normalizar_estrategia(man["chunk"].get("estrategia"))
    est_col = chunker.normalizar_estrategia(
        (cols[col].get("info") or {}).get("estrategia")
        or (atual or {}).get("estrategia_chunk"))
    if atual and est_col != est_pacote:
        avisos.append(f"a coleção usa o chunking {est_col}; este pacote foi fatiado com "
                      f"{est_pacote}. Misturar estratégias atrapalha a busca.")
    # aqui não é aviso: filho sem pai (ou pai de outra coleção) deixa a busca quebrada
    pais_col = chunker.normalizar_pais((cols[col].get("info") or {}).get("pais"))
    pais_pac = chunker.normalizar_pais(man["chunk"].get("pais"))
    if pais_col != pais_pac:
        raise ValueError(f"a coleção {col} {'usa' if pais_col else 'não usa'} pai e filho e este "
                         f"pacote {'foi' if pais_pac else 'não foi'} feito assim: baixe um pacote para {col}")
    if pais_pac and col != man.get("colecao"):
        raise ValueError(f"os pais deste pacote são da coleção {man.get('colecao')}: "
                         f"baixe um pacote para {col}")

    pontos = pontos_por_documento(sb, col, usar_cache=False)
    itens = []
    for d in man.get("documentos", []):
        pts = por_doc.get(d["pdf_id"], [])
        it = {"pdf_id": d["pdf_id"], "arquivo": d["pdf_file"], "trechos": len(pts),
              "titulo": (d.get("metadados") or {}).get("title")}
        existe = sb.table("pdfs").select("id").eq("id", d["pdf_id"]).execute().data
        if not existe:
            it.update(situacao="desconhecido", motivo="o documento saiu do acervo")
        elif not pts:
            it.update(situacao="invalido", motivo="nenhum vetor para este documento")
        elif any(len(decodificar_denso(p["denso"])) != DIM for p in pts[:3]):
            it.update(situacao="invalido", motivo=f"vetor denso sem {DIM} dimensões")
        elif pontos.get(d["pdf_id"]):
            it.update(situacao="ja_vetorizado",
                      motivo=f"já tem {pontos[d['pdf_id']]} pontos em {col}")
        else:
            it.update(situacao="novo")
        itens.append(it)
    return {"colecao": col, "pacote": man.get("pacote"), "avisos": avisos, "itens": itens,
            "chunk": man.get("chunk"), "modelos": man.get("modelos"),
            "graficos_recusados": graficos_recusados_do_pacote(man)}


def _podar(colecao: str, pdf_id: str, usados: set[str]) -> None:
    """Faxina: se falhar, sobra um pai sem filho, que não atrapalha a busca."""
    try:
        redis_rag.podar_pais(colecao, pdf_id, usados)
    except redis_rag.RedisFora as e:
        print(f"[redis] {pdf_id} em {colecao}: não deu para podar os pais antigos: {e}")


def graficos_recusados_do_pacote(man: dict) -> list[dict]:
    """Os gráficos que ficaram fora, como a GPU os relatou (ou, em pacote de
    script antigo, como o site os apontou ao montar)."""
    fora = []
    for d in man.get("documentos", []):
        lista = d.get("graficos_recusados")
        if lista is None:
            lista = (d.get("graficos") or {}).get("recusados") or []
        fora += [{**e, "pdf_id": d.get("pdf_id"), "arquivo": d.get("pdf_file")} for e in lista]
    return fora


def _pais_do_zip(pasta: Path, colecao: str, estrategia: str) -> dict[str, list[dict]]:
    """Os pais que voltaram no zip, por documento. Só entra o que confere com o
    próprio id: um zip mexido à mão não troca o texto de um pai."""
    arq, fora = pasta / "pais.jsonl", {}
    if arq.exists():
        for linha in open(arq, encoding="utf-8"):
            x = json.loads(linha) if linha.strip() else None
            if x and x.get("colecao") == colecao and \
                    chunker.id_do_pai(colecao, x.get("pdf_id"), x, estrategia) == x.get("id"):
                fora.setdefault(x["pdf_id"], []).append(x)
    return fora


def _garantir_pais(sb, colecao: str, pdf_id: str, usados: set[str],
                   do_zip: list[dict] | None = None) -> None:
    """Todo pai que os filhos usam está no Redis, ou erro. Normalmente já está,
    desde a montagem do pacote; se sumiu, volta do zip ou dos blocos."""
    faltam = redis_rag.faltando(usados)
    if faltam and do_zip:
        redis_rag.gravar_pais(colecao, pdf_id, [x for x in do_zip if x["id"] in faltam])
        faltam = redis_rag.faltando(usados)
    faltam = refazer_pais(sb, colecao, pdf_id, faltam)
    if faltam:
        raise ValueError(f"{len(faltam)} pai(s) destes trechos não estão no Redis e o texto do "
                         "documento mudou desde o pacote: baixe um pacote novo e vetorize de novo")


def importar_vetores(sb, pasta: Path, substituir: bool = False,
                     colecao: str | None = None) -> dict:
    rel = conferir_vetores(sb, pasta, colecao)
    col = rel["colecao"]
    man, por_doc = _ler(pasta)
    pais = chunker.normalizar_pais(man["chunk"].get("pais"))
    do_zip = _pais_do_zip(pasta, col, man["chunk"].get("estrategia")) if pais else {}
    docs = {d["pdf_id"]: d for d in man["documentos"]}
    _indices(col)
    gravados, pulados, falhas = [], [], []
    agora = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for it in rel["itens"]:
        if it["situacao"] == "ja_vetorizado" and not substituir:
            pulados.append(it); continue
        if it["situacao"] in ("invalido", "desconhecido"):
            falhas.append(it); continue
        d = docs[it["pdf_id"]]
        inicio = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            if pais:              # antes de apagar ou gravar qualquer ponto
                textos = [x["payload"] for x in por_doc[d["pdf_id"]]]
                if any(x.get("tipo") == "texto" and not x.get("parentchunk_id") for x in textos):
                    raise ValueError("há trechos de texto sem pai: rode de novo com o script atual")
                usados = {x["parentchunk_id"] for x in textos if x.get("parentchunk_id")}
                _garantir_pais(sb, col, d["pdf_id"], usados, do_zip.get(d["pdf_id"]))
            if it["situacao"] == "ja_vetorizado":
                # tira os pontos dele, novos e antigos, antes de gravar os de agora
                filtro = [{"key": "pdf_id", "match": {"value": d["pdf_id"]}}]
                antigos = sorted(_ARQUIVOS.get(col, {}).get(d["pdf_id"], ()))
                if antigos:
                    filtro.append({"key": "file", "match": {"any": antigos}})
                _req("POST", f"/collections/{col}/points/delete", params={"wait": "true"},
                     json={"filter": {"should": filtro}})
            pts = por_doc[d["pdf_id"]]
            for i in range(0, len(pts), LOTE_UPSERT):
                corpo = [{"id": p["id"], "payload": p["payload"],
                          "vector": {NOME_DENSO: decodificar_denso(p["denso"]),
                                     NOME_ESPARSO: p["esparso"]}}
                         for p in pts[i:i + LOTE_UPSERT]]
                _req("PUT", f"/collections/{col}/points", params={"wait": "true"},
                     json={"points": corpo}, timeout=180)
            linha = {"pdf_id": d["pdf_id"], "collection": col, "dense_model": man["modelos"]["denso"],
                     "dense_dim": DIM, "sparse_model": man["modelos"]["esparso"],
                     "chunk_size": man["chunk"]["tamanho"], "chunk_overlap": man["chunk"]["sobreposicao"],
                     "chunks": len(pts), "pontos": len(pts), "origem_texto": d.get("origem_texto"),
                     "started_at": inicio, "finished_at": agora, "ok": True, "erro": None}
            sb.table("vectorizations").upsert(linha, on_conflict="pdf_id,collection").execute()
            sb.table("pdfs").update({"vectorized": True, "vectorized_at": agora[:19]}) \
                .eq("id", d["pdf_id"]).execute()
            gravados.append({**it, "pontos": len(pts)})
            if pais:
                _podar(col, d["pdf_id"], usados)
        except Exception as e:
            falhas.append({**it, "situacao": "erro", "motivo": str(e)[:160]})
            try:
                sb.table("vectorizations").upsert(
                    {"pdf_id": d["pdf_id"], "collection": col, "ok": False, "erro": str(e)[:300],
                     "started_at": inicio, "finished_at": agora},
                    on_conflict="pdf_id,collection").execute()
            except Exception:
                pass
    _CACHE.pop(col, None)
    return {"colecao": col, "gravados": gravados, "pulados": pulados, "falhas": falhas,
            "avisos": rel["avisos"], "graficos_recusados": rel["graficos_recusados"]}


# ─────────────── gravados direto pela GPU: confirmar no site ─────────────────

def pendentes(sb, colecao: str) -> list[dict]:
    """Documentos que o script da GPU gravou direto no Qdrant e o banco ainda
    não registrou. `completo` diz se os índices dos trechos não têm buraco
    (um envio interrompido no meio deixaria)."""
    pontos_por_documento(sb, colecao, usar_cache=False)
    novos = _NOVOS.get(colecao, {})
    if not novos:
        return []
    reg = {v["pdf_id"]: v for v in sb.table("vectorizations").select("*")
           .eq("collection", colecao).in_("pdf_id", list(novos)).execute().data}
    faltam = {pid: nv for pid, nv in novos.items() if _falta_confirmar(reg.get(pid), nv)}
    if not faltam:
        return []
    pdfs = {p["id"]: p for p in sb.table("pdfs").select("id,pdf_file")
            .in_("id", list(faltam)).execute().data}
    metas = {m["pdf_id"]: m for m in sb.table("article_metadata").select("pdf_id,title")
             .in_("pdf_id", list(faltam)).execute().data}
    fora = []
    for pid, nv in faltam.items():
        fora.append({"pdf_id": pid, "arquivo": (pdfs.get(pid) or {}).get("pdf_file"),
                     "titulo": (metas.get(pid) or {}).get("title"),
                     "no_acervo": pid in pdfs, "pontos": nv["pontos"],
                     "completo": nv["pontos"] == nv["max_indice"] + 1,
                     "ingestao": nv["ingestao"], "chunk": nv.get("config_chunk"),
                     "overlap": nv.get("config_overlap"), "ja_registrado": pid in reg})
    fora.sort(key=lambda d: d["ingestao"], reverse=True)
    return fora


def confirmar(sb, colecao: str, ids: list[str]) -> dict:
    """Registra no banco o que o Qdrant mostra. Não confia no navegador: conta
    os pontos de novo e recusa documento incompleto ou fora do acervo."""
    lista = {d["pdf_id"]: d for d in pendentes(sb, colecao)}
    novos = _NOVOS.get(colecao, {})
    pais = fatiamento_da_colecao(colecao)["pais"] if lista else None
    confirmados, recusados = [], []
    for pid in ids:
        d = lista.get(pid)
        if not d:
            recusados.append({"pdf_id": pid, "motivo": "nada pendente para ele nesta coleção"})
            continue
        if not d["no_acervo"]:
            recusados.append({**d, "motivo": "o documento saiu do acervo"}); continue
        if not d["completo"]:
            recusados.append({**d, "motivo": "faltam trechos: o envio parou no meio? rode de novo "
                                             "com o mesmo pacote"}); continue
        if pais:
            usados, sem = pais_dos_filhos(colecao, pid)
            if sem:
                recusados.append({**d, "motivo": f"{sem} trecho(s) sem pai: baixe um pacote novo e "
                                                 "rode com o script atual e --substituir"}); continue
            try:
                _garantir_pais(sb, colecao, pid, usados)
            except ValueError as e:
                recusados.append({**d, "motivo": str(e)}); continue
        nv = novos[pid]
        sb.table("vectorizations").upsert({
            "pdf_id": pid, "collection": colecao,
            "dense_model": nv.get("modelo_denso"), "dense_dim": DIM,
            "sparse_model": nv.get("modelo_esparso"),
            "chunk_size": nv.get("config_chunk"), "chunk_overlap": nv.get("config_overlap"),
            "chunks": nv["pontos"], "pontos": nv["pontos"], "origem_texto": nv.get("origem_texto"),
            "started_at": nv["ingestao"], "finished_at": nv["ingestao"], "ok": True, "erro": None,
        }, on_conflict="pdf_id,collection").execute()
        sb.table("pdfs").update({"vectorized": True, "vectorized_at": nv["ingestao"][:19]})             .eq("id", pid).execute()
        confirmados.append(d)
        if pais:
            _podar(colecao, pid, usados)
    _CACHE.pop(colecao, None)
    return {"colecao": colecao, "confirmados": confirmados, "recusados": recusados}


# ──────────────────────── vetorizar no próprio site ──────────────────────────

def capacidade() -> dict:
    """O servidor consegue calcular embeddings? Sondado num processo à parte.

    Importar torch numa CPU sem as instruções que ele exige termina em
    "Illegal instruction" e mata o processo que importou. Se fosse a API, o site
    cairia. Num subprocesso, o pior que acontece é este relatório dizer não.
    """
    import subprocess
    import sys
    flags = set()
    try:
        for linha in open("/proc/cpuinfo"):
            if linha.startswith("flags"):
                flags = set(linha.split(":", 1)[1].split())
                break
    except Exception:
        pass
    cpu = {"avx": "avx" in flags, "avx2": "avx2" in flags, "fma": "fma" in flags,
           "conhecida": bool(flags)}
    if flags and not cpu["avx"]:
        return {"pode": False, "cpu": cpu,
                "motivo": "a CPU deste servidor não tem AVX (máquina virtual com modelo de "
                          "CPU genérico). Calcular embeddings aqui seria inviável. Use o pacote "
                          "para GPU, ou peça a quem administra para expor a CPU real à VM."}
    try:
        r = subprocess.run(
            [sys.executable, "-c",
             "import torch, sentence_transformers, transformers;"
             "print(torch.backends.cpu.get_cpu_capability())"],
            capture_output=True, text=True, timeout=180)
    except Exception as e:
        return {"pode": False, "cpu": cpu, "motivo": f"sondagem falhou: {e}"}
    if r.returncode != 0:
        morte = "instrução ilegal" if r.returncode in (-4, 132) else (r.stderr.strip().splitlines() or ["?"])[-1][:140]
        return {"pode": False, "cpu": cpu,
                "motivo": f"as bibliotecas de embedding não carregam aqui ({morte}). "
                          f"Instale requirements-vetorizador.txt num servidor com AVX."}
    return {"pode": True, "cpu": cpu, "torch_cpu": r.stdout.strip(), "motivo": ""}
