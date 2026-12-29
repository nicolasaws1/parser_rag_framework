# -*- coding: utf-8 -*-
"""Recebe o resultado de uma extração feita fora daqui e grava no banco.

A extração roda onde há GPU (Colab, ou um servidor com placa). O que ela produz
é uma pasta por documento com `layout.json`, `document.md` e `pages/`. Este
módulo é o caminho de entrada desse material, e serve três consumidores:

    scripts/ingerir_extracao.py   quem roda o extrator ingere direto
    POST /api/extracao/upload     quem rodou no Colab envia o zip pelo site
    POST /api/extracao/direto/*   o rodar_lote.py manda cada documento ao terminar
                                  (imagens direto no bucket; ver o fim do arquivo)

O segundo existe porque nem sempre quem extrai tem as chaves do banco à mão:
baixa o notebook, roda, e manda o zip pela tela. Uma coisa a menos para
configurar errado.

Antes de gravar qualquer coisa, o pacote é conferido inteiro: estrutura,
documentos que não existem no acervo, e documentos **já extraídos**. Duplicata é
recusada por padrão — regravar por engano apaga páginas e blocos de uma extração
que pode ter sido curada à mão.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import fitz

from api import legendas

PIPELINE = "hibrido: DocLayout-YOLO + Chandra OCR 2 + Docling + PyMuPDF"

# o único formato aceito no upload: é o que a célula final do notebook produz
EXTENSOES = (".zip",)
TAMANHO_MAXIMO = 600 * 1024 * 1024        # 600 MB

ESCALA_FIGURA = 2.4      # ~2600 px numa A4; recorte típico passa de 1200 px
MARGEM_FIGURA = 0.012    # fração da página, para não cortar rótulo de eixo
TIPOS_FIGURA = ("grafico", "foto")


def limpar(v: Any) -> Any:
    """O Postgres recusa \\u0000 em text e jsonb."""
    if isinstance(v, str):
        return v.replace("\u0000", "")
    if isinstance(v, list):
        return [limpar(x) for x in v]
    if isinstance(v, dict):
        return {k: limpar(x) for k, x in v.items()}
    return v


# ─────────────────────────── achar o documento ──────────────────────────────

def achar_documento(sb, slug: str) -> str:
    """id do documento a partir do slug do extrator.

    O nome no banco vem do `slug_de` da curadoria, que corta em 60 caracteres e
    às vezes deixa um traço no fim. O `slugify` do extrator faz `.strip('-')` e
    devolve um nome sem ele: cinco dos 230 divergem por esse traço, e a busca
    exata não acha nenhum deles.
    """
    exato = sb.table("pdfs").select("id").eq("pdf_file", f"{slug}.pdf").execute().data
    if exato:
        return exato[0]["id"]
    cand = (sb.table("pdfs").select("id,pdf_file")
            .ilike("pdf_file", f"{slug}%").execute().data)
    alvo = slug.rstrip("-")
    iguais = [c for c in cand if c["pdf_file"].removesuffix(".pdf").rstrip("-") == alvo]
    if len(iguais) == 1:
        return iguais[0]["id"]
    if len(iguais) > 1:
        raise ValueError(f"{len(iguais)} documentos do acervo batem com este nome")
    raise ValueError("não está no acervo; sincronize a curadoria antes")


# ───────────────────────── lote de ida ──────────────────────────────────────
# O computador com GPU não precisa de chave nenhuma do banco: baixa um lote pelo
# site, extrai, e devolve o zip pelo site. O lote leva os PDFs, os metadados da
# curadoria e um `lote.json` com o pdf_id de cada arquivo, que volta junto no zip
# de resposta. É por esse id que a volta casa — não pelo nome do arquivo, que o
# extrator reescreve (o slugify tira o traço final, e um documento já se perdeu
# assim).

import re
import uuid

MAX_LOTE = 50


def slugify(nome: str) -> str:
    """O MESMO do extrator. Se divergir, o lote.json deixa de casar."""
    return re.sub(r"[^a-z0-9]+", "-", Path(nome).stem.lower()).strip("-")[:60]


# chaves que o extrator procura em metadados_api.json (meta_do)
_META = {"title": "Título", "authors": "Autor(es)", "year": "Ano",
         "journal": "Título do periódico", "volume": "Volume", "doi": "DOI",
         "category": "CATEGORIA", "document_type": "Tipo de documento",
         "keywords": "Palavras-chave"}


def escolher_lote(sb, quantos: int, menores: bool = True,
                  ids: list[str] | None = None, so_solicitados: bool = False) -> list[dict]:
    """Documentos ainda não extraídos. Os pedidos em "Solicitar extração" vêm
    antes; com `ids`, só esses; com `so_solicitados`, só os pedidos."""
    try:
        cand = (sb.table("pdfs")
                .select("id,pdf_file,total_pages,extraction_requested_at,curation_status")
                .eq("extracted", False).execute().data)
    except Exception:
        cand = (sb.table("pdfs").select("id,pdf_file,total_pages")
                .eq("extracted", False).execute().data)
    from api.curadoria import nao_aprovado, rejeitado
    if ids:
        # escolhidos a dedo: vale qualquer status de curadoria
        quer = set(ids)
        cand = [c for c in cand if c["id"] in quer]
    else:
        # escolha automática: o rejeitado na curadoria só vai se alguém marcar
        cand = [c for c in cand if not rejeitado(c.get("curation_status"))]
    if so_solicitados:
        cand = [c for c in cand if c.get("extraction_requested_at")]
    # pedidos primeiro, depois os aprovados na curadoria; sem páginas conhecidas
    # vai para o fim nos dois sentidos
    cand.sort(key=lambda d: (not d.get("extraction_requested_at"),
                             nao_aprovado(d.get("curation_status")),
                             (d.get("total_pages") or 10**6) if menores
                             else -(d.get("total_pages") or -1)))
    return cand[: max(1, min(quantos, MAX_LOTE))]


def montar_lote(sb, docs: list[dict], quem: str, site: str | None = None) -> tuple[bytes, dict]:
    """zip com pdfs/, metadados_api.json e lote.json. Devolve (bytes, resumo).

    Com `site`, o lote.json leva também o endereço do site e o ticket do envio
    direto (ver "envio direto do notebook", abaixo).
    """
    ids = [d["id"] for d in docs]
    metas = {m["pdf_id"]: m for m in
             sb.table("article_metadata").select("*").in_("pdf_id", ids).execute().data}

    lote_id = datetime.now().strftime("%Y%m%d-%H%M") + "-" + uuid.uuid4().hex[:6]
    manifesto = {"lote": lote_id, "criado_em": datetime.now().isoformat(timespec="seconds"),
                 "criado_por": quem, "documentos": []}
    if site:
        ticket, ate = ticket_do_lote(lote_id, ids, quem)
        manifesto["envio"] = {"site": site, "ticket": ticket, "valido_ate": ate}
    meta_extrator: dict[str, dict] = {}
    buf = io.BytesIO()
    faltaram = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for d in docs:
            try:
                dados = sb.storage.from_("pdfs").download(d["pdf_file"])
            except Exception:
                faltaram.append(d["pdf_file"]); continue
            z.writestr(f"pdfs/{d['pdf_file']}", dados)
            m = metas.get(d["id"], {})
            meta_extrator[d["pdf_file"]] = {v: m.get(k) for k, v in _META.items() if m.get(k)}
            manifesto["documentos"].append({
                "pdf_id": d["id"], "arquivo": d["pdf_file"],
                "slug": slugify(d["pdf_file"]), "paginas": d.get("total_pages"),
                "titulo": m.get("title"), "autores": m.get("authors"),
                "ano": m.get("year"), "doi": m.get("doi"), "categoria": m.get("category"),
            })
        z.writestr("metadados_api.json", json.dumps(meta_extrator, ensure_ascii=False, indent=1))
        z.writestr("lote.json", json.dumps(manifesto, ensure_ascii=False, indent=1))
    return buf.getvalue(), {"lote": lote_id, "documentos": len(manifesto["documentos"]),
                            "paginas": sum(x["paginas"] or 0 for x in manifesto["documentos"]),
                            "sem_binario": faltaram}


def _mapa_do_lote(pasta: Path) -> dict[str, str]:
    """slug -> pdf_id, se o pacote de volta trouxer o lote.json."""
    f = pasta / "lote.json"
    if not f.exists():
        return {}
    try:
        man = json.loads(f.read_text(encoding="utf-8"))
        return {x["slug"]: x["pdf_id"] for x in man.get("documentos", [])
                if x.get("slug") and x.get("pdf_id")}
    except Exception:
        return {}


# ───────────────────────────── conferir ─────────────────────────────────────

ARQUIVOS_OBRIGATORIOS = ("layout.json", "document.md")


def conferir(sb, pasta: Path) -> list[dict]:
    """Olha o pacote inteiro ANTES de gravar e diz o que fazer com cada item.

    Situações: `novo`, `ja_extraido` (duplicata), `invalido`, `desconhecido`.
    """
    idx = pasta / "index.json"
    if not idx.exists():
        raise ValueError("o pacote não tem index.json: não parece saída do extrator")
    try:
        entradas = json.loads(idx.read_text(encoding="utf-8"))
    except Exception as e:
        raise ValueError(f"index.json ilegível: {e}")
    if not isinstance(entradas, list) or not entradas:
        raise ValueError("index.json vazio")

    mapa = _mapa_do_lote(pasta)
    fora = []
    for e in entradas:
        slug = (e or {}).get("slug")
        item: dict[str, Any] = {"slug": slug, "paginas": e.get("n_paginas")}
        if not slug:
            item.update(situacao="invalido", motivo="entrada sem slug")
            fora.append(item); continue

        faltando = [a for a in ARQUIVOS_OBRIGATORIOS if not (pasta / slug / a).exists()]
        if faltando:
            item.update(situacao="invalido", motivo=f"falta {', '.join(faltando)}")
            fora.append(item); continue

        pdf_id = mapa.get(slug)
        if not pdf_id:
            try:
                pdf_id = achar_documento(sb, slug)
            except ValueError as err:
                item.update(situacao="desconhecido", motivo=str(err))
                fora.append(item); continue

        achado = (sb.table("pdfs").select("pdf_file,extracted,extracted_at")
                  .eq("id", pdf_id).execute().data)
        if not achado:
            item.update(situacao="desconhecido", motivo="o documento do lote saiu do acervo")
            fora.append(item); continue
        linha = achado[0]
        item["pdf_id"] = pdf_id
        item["arquivo"] = linha["pdf_file"]
        if linha.get("extracted"):
            item.update(situacao="ja_extraido",
                        motivo=f"extraído em {str(linha.get('extracted_at'))[:16]}")
        else:
            item.update(situacao="novo")
        fora.append(item)
    return fora


# ───────────────────────────── gravar ───────────────────────────────────────

def _nada(**_):
    pass


def ingerir_um(sb, pasta: Path, slug: str, pdf_id: str, avisar=_nada,
               recortes_no_bucket: set[str] | None = None) -> dict:
    """Atualiza o documento no lugar. Não encosta em `article_metadata`.

    Apagar e recriar a linha de `pdfs` levaria junto, por cascata, os metadados
    vindos da API de curadoria — título, autores, DOI. Quem extrai não tem de
    onde repor isso.

    Os recortes de figura do extrator (`figures/`) sobem para
    `images/<slug>/figuras/`, e o bloco passa a apontar para eles.
    `recortes_no_bucket` são os que o notebook já subiu direto.

    A ordem importa, porque a rede cai e o servidor reinicia no meio: as páginas
    sobem antes de o banco mudar; o documento deixa de ser "extraído" antes de
    perder o conteúdo antigo e só volta a ser depois do último bloco. Parou no
    meio, ele volta para a fila, em vez de ficar "extraído" e vazio.
    """
    lay = json.loads((pasta / slug / "layout.json").read_text(encoding="utf-8"))
    md = (pasta / slug / "document.md").read_text(encoding="utf-8")
    paginas = lay.get("paginas", [])

    imgs = []
    for k, pg in enumerate(paginas, 1):
        avisar(etapa="imagens das páginas", feito=k, total=len(paginas))
        local = pasta / slug / pg["img"]
        remoto = f"{slug}/{pg['img']}"
        if local.exists():
            sb.storage.from_("images").upload(
                remoto, local.read_bytes(),
                {"content-type": "image/jpeg", "upsert": "true"})
        imgs.append({"pdf_id": pdf_id, "page_number": pg["n"], "image_file": remoto,
                     "route": pg.get("rota"), "page_type": pg.get("tipo"),
                     "width": pg.get("w"), "height": pg.get("h")})

    # antes dos recortes: o nome deles é o do bloco, e o novo p3-b2.jpg pode cair
    # por cima do de outra figura da extração antiga
    sb.table("pdfs").update({"extracted": False}).eq("id", pdf_id).execute()

    recortes = set(recortes_no_bucket or ())
    locais = sorted((pasta / slug / "figures").glob("*.jpg"))
    for k, f in enumerate(locais, 1):
        avisar(etapa="recortes de figura", feito=k, total=len(locais))
        sb.storage.from_("images").upload(
            f"{slug}/figuras/{f.name}", f.read_bytes(),
            {"content-type": "image/jpeg", "upsert": "true"})
        recortes.add(f.name)
    n_recortes = usar_recortes(lay, slug, recortes)

    # re-extração não pode acumular
    sb.table("page_blocks").delete().eq("pdf_id", pdf_id).execute()
    sb.table("page_images").delete().eq("pdf_id", pdf_id).execute()

    for i in range(0, len(imgs), 500):
        sb.table("page_images").insert(imgs[i:i + 500]).execute()

    for pg in paginas:
        legendas.aplicar_na_pagina(pg.get("blocos") or [])
    blocos = [{"pdf_id": pdf_id, "page_number": pg["n"], "block_type": b.get("tipo"),
               "markdown_text": limpar(b.get("md")), "bbox": b.get("bbox"),
               "layout": limpar(b)}
              for pg in paginas for b in pg.get("blocos", [])]
    avisar(etapa="blocos de texto", feito=0, total=len(blocos))
    for i in range(0, len(blocos), 500):
        sb.table("page_blocks").insert(blocos[i:i + 500]).execute()

    # por último: só agora o documento está inteiro
    sb.table("pdfs").update({
        "markdown": limpar(md),
        "total_pages": lay.get("n_paginas"),
        "extracted": True, "extracted_at": datetime.now().isoformat(timespec="seconds"),
        "extraction_time_ms": int(round((lay.get("tempo_s") or 0) * 1000)) or None,
        # o extrator híbrido diz qual layout o Docling usou (heron ou rt-doclayout)
        "pipeline": str(lay.get("pipeline") or PIPELINE)[:200],
    }).eq("id", pdf_id).execute()

    return {"paginas": len(imgs), "blocos": len(blocos),
            "recortes_do_extrator": n_recortes}


# ─────────────────────── recortes de figura ────────────────────────────────
# Dois caminhos, e o primeiro tem preferência:
#   1. o recorte que o extrator fez (230 DPI), que vem no mesmo pacote do
#      layout.json: mesma corrida, então o nome `p3-b2.jpg` é deste bloco;
#   2. sem ele, `gerar_figuras` recorta do PDF do bucket pela bbox do banco.
# O que não pode é casar por nome um recorte de OUTRA corrida: a numeração dos
# blocos muda entre corridas e a figura de um bloco iria parar em outro.

def usar_recortes(lay: dict, slug: str, recortes: set[str]) -> int:
    """Aponta o `fig` de cada bloco para o recorte do extrator no bucket."""
    n = 0
    for pg in lay.get("paginas", []):
        for b in pg.get("blocos") or []:
            f = b.get("fig") or ""
            if f.startswith("figures/") and f.split("/", 1)[1] in recortes:
                b["fig"] = f"{slug}/figuras/{f.split('/', 1)[1]}"
                n += 1
    return n

def prefixo_do_documento(sb, pdf_id: str) -> str | None:
    """A pasta que as páginas já usam no bucket. As figuras vão ao lado delas, e
    não pelo `pdf_file`: o Boletim foi renomeado e os dois divergem."""
    r = (sb.table("page_images").select("image_file")
         .eq("pdf_id", pdf_id).limit(1).execute().data)
    if not r or not r[0].get("image_file"):
        return None
    return r[0]["image_file"].split("/")[0]


def recorte_no_bucket(fig: str, prefixo: str | None) -> str:
    """O caminho do recorte no bucket. Edição antiga guarda o do extrator:
    `figures/p3-b0.jpg` é `<prefixo>/figuras/p3-b0.jpg`."""
    fig = fig.lstrip("/")
    if prefixo and fig.startswith("figures/"):
        return f"{prefixo}/figuras/{fig.split('/', 1)[1]}"
    return fig


def blocos_da_edicao(sb, pdf_id: str, blocos: list) -> list:
    """Os blocos de uma página editada, com o recorte no caminho do bucket e sem
    `fig_url`: a tela manda de volta a URL assinada que recebeu, e ela vence."""
    prefixo, fora = None, []
    for b in blocos:
        if isinstance(b, dict) and (b.get("fig") or "fig_url" in b):
            b = {k: v for k, v in b.items() if k != "fig_url"}
            if b.get("fig"):
                if prefixo is None and b["fig"].lstrip("/").startswith("figures/"):
                    prefixo = prefixo_do_documento(sb, pdf_id)
                b["fig"] = recorte_no_bucket(b["fig"], prefixo)
        fora.append(b)
    return fora


# o MuPDF não foi feito para várias threads, e o FastAPI atende cada pedido numa
_mupdf = threading.Lock()


def pagina_do_pdf(dados: bytes, n: int) -> bytes:
    """Só a página `n` (a partir de 1), como PDF: é a página original, com o texto
    selecionável, não uma imagem dela. IndexError se o PDF não tem essa página;
    ValueError se ele não abre."""
    with _mupdf:
        try:
            pdf = fitz.open(stream=dados, filetype="pdf")
        except Exception as e:
            raise ValueError(f"o arquivo não abre como PDF: {e}") from e
        with pdf, fitz.open() as so:
            if pdf.needs_pass:
                raise ValueError("o PDF tem senha")
            if not 1 <= n <= pdf.page_count:
                raise IndexError(f"o documento tem {pdf.page_count} página(s)")
            so.insert_pdf(pdf, from_page=n - 1, to_page=n - 1)
            return so.tobytes(garbage=4, deflate=True)


def recortar(pagina: fitz.Page, bbox: list[float]) -> bytes:
    x0, y0, x1, y1 = bbox
    r = pagina.rect
    caixa = fitz.Rect(
        max(r.x0, r.x0 + (x0 - MARGEM_FIGURA) * r.width),
        max(r.y0, r.y0 + (y0 - MARGEM_FIGURA) * r.height),
        min(r.x1, r.x0 + (x1 + MARGEM_FIGURA) * r.width),
        min(r.y1, r.y0 + (y1 + MARGEM_FIGURA) * r.height),
    )
    with _mupdf:
        pix = pagina.get_pixmap(matrix=fitz.Matrix(ESCALA_FIGURA, ESCALA_FIGURA), clip=caixa)
        # tobytes e não pil_save: pil_save exige o Pillow, que a imagem do site não tem
        return pix.tobytes("jpeg", jpg_quality=88)


def gerar_figuras(sb, pdf_id: str, pdf_file: str, refazer: bool = False,
                  avisar=_nada) -> int:
    """Recorta cada figura do PDF do bucket, pela bbox do próprio banco.

    Não vem da pasta da extração de propósito: a numeração dos blocos muda entre
    corridas, então casar por nome de arquivo cola o recorte de uma figura no
    bloco de outra sem nada denunciar. Aqui as duas pontas saem da mesma fonte.
    """
    prefixo = prefixo_do_documento(sb, pdf_id)
    if not prefixo:
        return 0
    blocos = (sb.table("page_blocks").select("id,page_number,bbox,layout")
              .eq("pdf_id", pdf_id).in_("block_type", list(TIPOS_FIGURA)).execute().data)
    blocos = [b for b in blocos if b.get("bbox") and len(b["bbox"]) == 4]
    if not refazer:
        blocos = [b for b in blocos
                  if "/figuras/" not in ((b["layout"] or {}).get("fig") or "")]
    if not blocos:
        return 0

    pdf = fitz.open(stream=sb.storage.from_("pdfs").download(pdf_file), filetype="pdf")
    feitas = 0
    try:
        for k, b in enumerate(blocos, 1):
            avisar(etapa="recortes de figura", feito=k, total=len(blocos))
            n = b["page_number"]
            if not (1 <= n <= pdf.page_count):
                continue
            lay = b["layout"] or {}
            nome = (lay.get("id") or f"p{n}-{b['id'][:6]}") + ".jpg"
            destino = f"{prefixo}/figuras/{nome}"
            sb.storage.from_("images").upload(
                destino, recortar(pdf[n - 1], b["bbox"]),
                {"content-type": "image/jpeg", "upsert": "true"})
            sb.table("page_blocks").update({"layout": {**lay, "fig": destino}}) \
                .eq("id", b["id"]).execute()
            feitas += 1
    finally:
        pdf.close()
    return feitas


# ──────────────────────── o pacote inteiro ──────────────────────────────────

def abrir_pacote(dados: bytes, destino: Path) -> Path:
    """Descompacta e devolve a pasta que contém o index.json.

    O zip pode vir com a pasta da corrida por fora, conforme quem compactou.
    """
    if len(dados) > TAMANHO_MAXIMO:
        raise ValueError(f"pacote de {len(dados)/2**20:.0f} MB; o limite é "
                         f"{TAMANHO_MAXIMO/2**20:.0f} MB")
    try:
        z = zipfile.ZipFile(io.BytesIO(dados))
    except zipfile.BadZipFile:
        raise ValueError("não é um arquivo .zip válido")

    for nome in z.namelist():
        # zip com caminho para fora da pasta escreveria onde não deve
        alvo = (destino / nome).resolve()
        if not str(alvo).startswith(str(destino.resolve())):
            raise ValueError(f"caminho suspeito no zip: {nome}")
    z.extractall(destino)

    if (destino / "index.json").exists():
        return destino
    achados = sorted(destino.glob("*/index.json"))
    if achados:
        return achados[0].parent
    raise ValueError("não achei index.json no pacote; é a saída do extrator?")


def processar(sb, pasta: Path, substituir: bool = False, avisar=_nada) -> dict:
    """Confere, grava o que pode, e devolve o relatório do que fez e não fez.

    `avisar(**campos)` recebe o andamento (documento atual, etapa, quanto falta),
    para a tela mostrar o progresso enquanto grava.
    """
    itens = conferir(sb, pasta)
    gravados, pulados, falhas = [], [], []
    vao = [it for it in itens if it["situacao"] == "novo"
           or (it["situacao"] == "ja_extraido" and substituir)]

    for it in itens:
        if it["situacao"] == "ja_extraido" and not substituir:
            pulados.append(it); continue
        if it["situacao"] in ("invalido", "desconhecido"):
            falhas.append(it); continue
        avisar(documento=vao.index(it) + 1, documentos=len(vao),
               arquivo=it.get("arquivo") or it["slug"], etapa="começando", feito=0, total=0)
        try:
            r = ingerir_um(sb, pasta, it["slug"], it["pdf_id"], avisar)
            try:
                r["figuras"] = gerar_figuras(sb, it["pdf_id"], it["arquivo"], avisar=avisar)
            except Exception as e:
                r["figuras"] = 0
                r["aviso_figuras"] = str(e)[:120]
            gravados.append({**it, **r})
        except Exception as e:
            falhas.append({**it, "situacao": "erro", "motivo": str(e)[:160]})

    return {"gravados": gravados, "pulados": pulados, "falhas": falhas,
            "total": len(itens)}


# ─────────────────── envio direto do notebook, por documento ────────────────
# O zip inteiro de um lote passa fácil dos 100 MB que o Cloudflare deixa num
# envio. Por isso o lote leva um ticket assinado pelo site, e o notebook, assim
# que um documento termina:
#   1. pede URLs assinadas e sobe as imagens (páginas e recortes de figura)
#      DIRETO no bucket `images` do Supabase, sem passar pelo site;
#   2. manda ao site só o texto (layout.json e document.md, poucos MB), e o site
#      confere que as imagens chegaram e grava como no upload do zip.
# O notebook continua sem chave nenhuma do banco: o ticket só vale para os
# documentos daquele lote, só enquanto não foram extraídos, e vence.

VALIDADE_TICKET_H = 72
LIMITE_TEXTO = 64 * 1024 * 1024          # layout.json + document.md de um documento
_ARQ_DIRETO = re.compile(r"^(pages|figures)/[A-Za-z0-9][A-Za-z0-9_-]*\.jpg$")


def _segredo() -> bytes:
    """Chave do ticket. Sai da chave de serviço, que só o servidor tem, para
    não exigir variável nova no deploy; LOTE_SEGREDO, se existir, manda."""
    base = os.environ.get("LOTE_SEGREDO") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not base:
        raise RuntimeError("sem LOTE_SEGREDO nem SUPABASE_SERVICE_ROLE_KEY para assinar o lote")
    return hashlib.sha256(b"sb100-lote:" + base.encode()).digest()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _de_b64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def ticket_do_lote(lote: str, ids: list[str], quem: str,
                   horas: int = VALIDADE_TICKET_H) -> tuple[str, str]:
    """(ticket, válido até). O ticket diz quais documentos o lote pode gravar."""
    exp = int(time.time()) + horas * 3600
    corpo = json.dumps({"lote": lote, "ids": list(ids), "por": quem, "exp": exp},
                       separators=(",", ":")).encode()
    assinatura = hmac.new(_segredo(), corpo, hashlib.sha256).digest()
    return (_b64(corpo) + "." + _b64(assinatura),
            datetime.fromtimestamp(exp).isoformat(timespec="minutes"))


def conferir_ticket(ticket: str, pdf_id: str | None = None) -> dict:
    """O conteúdo do ticket, se ele vale (e vale para `pdf_id`, quando dado);
    senão PermissionError."""
    try:
        corpo_b64, assinatura_b64 = (ticket or "").split(".")
        corpo, assinatura = _de_b64(corpo_b64), _de_b64(assinatura_b64)
    except Exception:
        raise PermissionError("ticket do lote ilegível")
    if not hmac.compare_digest(hmac.new(_segredo(), corpo, hashlib.sha256).digest(), assinatura):
        raise PermissionError("ticket do lote não confere")
    t = json.loads(corpo)
    if t.get("exp", 0) < time.time():
        raise PermissionError("o ticket deste lote venceu: envie o zip pela aba Extração")
    if pdf_id is not None and pdf_id not in t.get("ids", []):
        raise PermissionError("este documento não é deste lote")
    return t


def caminho_no_bucket(slug: str, arquivo: str) -> str:
    """`pages/p001.jpg` -> `<slug>/pages/p001.jpg`; `figures/p3-b2.jpg` ->
    `<slug>/figuras/p3-b2.jpg`, onde o site já guarda os recortes."""
    if not _ARQ_DIRETO.match(arquivo or ""):
        raise ValueError(f"arquivo fora do formato do extrator: {arquivo!r}")
    pasta, nome = arquivo.split("/")
    return f"{slug}/{'pages' if pasta == 'pages' else 'figuras'}/{nome}"


def urls_de_envio(sb, slug: str, arquivos: list[str]) -> dict[str, str]:
    """Uma URL assinada de upload por arquivo. Sobrescreve: se a sessão do Colab
    caiu no meio de um documento, a nova rodada sobe tudo de novo por cima."""
    from concurrent.futures import ThreadPoolExecutor
    from storage3.types import CreateSignedUploadUrlOptions
    from api.armazenamento import publica
    caminhos = {a: caminho_no_bucket(slug, a) for a in arquivos}   # valida antes de assinar
    bucket = sb.storage.from_("images")
    opcoes = CreateSignedUploadUrlOptions(upsert="true")

    def assinar(a: str) -> tuple[str, str]:
        # com o Supabase no servidor, a URL sai pelo site (api/armazenamento.py)
        return a, publica(bucket.create_signed_upload_url(caminhos[a], opcoes)["signed_url"])

    with ThreadPoolExecutor(8) as ex:
        return dict(ex.map(assinar, arquivos))


def _no_bucket(sb, pasta: str) -> set[str]:
    nomes, inicio = set(), 0
    while True:
        r = sb.storage.from_("images").list(pasta, {"limit": 1000, "offset": inicio})
        nomes |= {x["name"] for x in r if x.get("name")}
        if len(r) < 1000:
            return nomes
        inicio += 1000


def abrir_texto(dados: bytes, slug: str, destino: Path) -> Path:
    """Monta, a partir do zip só com layout.json e document.md, a mesma pasta
    que um pacote de upload teria. Devolve a pasta do documento."""
    if len(dados) > LIMITE_TEXTO:
        raise ValueError(f"texto de {len(dados)/2**20:.0f} MB; o limite é "
                         f"{LIMITE_TEXTO // 2**20} MB")
    try:
        z = zipfile.ZipFile(io.BytesIO(dados))
    except zipfile.BadZipFile:
        raise ValueError("não é um arquivo .zip válido")
    doc = destino / slug
    doc.mkdir(parents=True)
    for nome in ARQUIVOS_OBRIGATORIOS:
        try:
            info = z.getinfo(nome)
        except KeyError:
            raise ValueError(f"falta {nome}")
        if info.file_size > LIMITE_TEXTO:
            raise ValueError(f"{nome} grande demais")
        (doc / nome).write_bytes(z.read(info))
    lay = json.loads((doc / "layout.json").read_text(encoding="utf-8"))
    if lay.get("slug") != slug:
        raise ValueError(f"o layout.json é de {lay.get('slug')!r}, não de {slug!r}")
    return doc


def gravar_direto(sb, pasta: Path, slug: str, pdf_id: str, pdf_file: str,
                  enviados: list[str]) -> dict:
    """Grava um documento cujas imagens o notebook já subiu.

    Confere no bucket: toda página do layout.json precisa estar lá E ter sido
    enviada nesta rodada (`enviados`, a lista do notebook). Recorte de figura
    só vale se também foi desta rodada: um de rodada anterior, com outra
    numeração, cairia no bloco errado.
    """
    lay = json.loads((pasta / slug / "layout.json").read_text(encoding="utf-8"))
    mandados = set(enviados)
    paginas = _no_bucket(sb, f"{slug}/pages")
    faltam = [pg.get("img") for pg in lay.get("paginas", [])
              if not pg.get("img") or pg["img"] not in mandados
              or pg["img"].split("/")[-1] not in paginas]
    if faltam:
        raise ValueError(f"{len(faltam)} imagem(ns) de página não chegaram ao bucket "
                         f"(a primeira: {faltam[0]}); nada gravado")
    recortes = {a.split("/", 1)[1] for a in mandados if a.startswith("figures/")}
    recortes &= _no_bucket(sb, f"{slug}/figuras")
    r = ingerir_um(sb, pasta, slug, pdf_id, recortes_no_bucket=recortes)
    try:
        r["recortes_do_pdf"] = gerar_figuras(sb, pdf_id, pdf_file)
    except Exception as e:
        r["recortes_do_pdf"] = 0
        r["aviso_figuras"] = str(e)[:120]
    return r
