"""
API de leitura do Squad 2 — serve o front e expõe os artefatos de extração.

Roda no servidor SEM GPU. As tabelas ficam no MySQL; as contas e os arquivos, no
Supabase (ver api/banco.py). Não faz extração nem vetorização.

Rodar:
    pip install -r requirements.txt
    uvicorn api.main:app --reload
    # http://localhost:8000
"""
import json
import os
import re
from pathlib import Path
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from dotenv import load_dotenv
from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

load_dotenv()

# Sem isto, faltar uma variável derruba o processo com `KeyError: 'SUPABASE_URL'`
# — e no contêiner isso vira reinício em laço, com a causa escondida no meio de
# um traceback. Quem sobe o servidor não escreveu este código: a mensagem tem de
# dizer o que fazer.
_FALTANDO = [v for v in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SERVICE_ROLE_KEY")
             if not os.environ.get(v)]
if _FALTANDO:
    raise SystemExit(
        "\n  Faltam variáveis de ambiente: " + ", ".join(_FALTANDO) +
        "\n  Copie .env.example para .env e preencha (ver docs/deploy.md).\n")

from api import banco  # noqa: E402  (precisa do load_dotenv acima)

sb = banco.cliente()

# no topo, não dentro de cada função: as guardas de acesso agora estão em quase
# todo endpoint, e um import local esquecido vira 500 em vez de 401 — falha
# aberta, do lado errado
from api import auth  # noqa: E402  (precisa do load_dotenv acima)
from api import armazenamento  # noqa: E402
from api import redis_rag  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "front"
IMG_BUCKET = "images"
URL_TTL = 3600  # segundos de validade das URLs assinadas

app = FastAPI(
    title="Squad 2 — Vetorização Cientométrica",
    description="API de leitura dos PDFs extraídos (extração + vetorização são do lado GPU).",
    version="0.1.0",
    # /docs, /redoc e /openapi.json listam todas as rotas para quem não fez login.
    # Fechados; para usar na sua máquina, suba a API com API_DOCS=1.
    **({} if os.environ.get("API_DOCS") == "1" else
       {"docs_url": None, "redoc_url": None, "openapi_url": None}),
)
# Supabase no servidor: as URLs assinadas saem pelo endereço do site e estas
# rotas as levam ao Storage interno. Com o Supabase na nuvem, respondem 404.
app.include_router(armazenamento.router)


@app.exception_handler(redis_rag.RedisFora)
def _redis_fora(_: Request, e: redis_rag.RedisFora):
    from fastapi.responses import JSONResponse
    return JSONResponse({"detail": str(e)}, status_code=503)


@app.middleware("http")
async def cabecalhos_de_seguranca(pedido: Request, adiante):
    """Na aplicação, não no proxy: com o túnel do Cloudflare o caddy sai do
    caminho, e esses cabeçalhos sumiriam junto sem ninguém notar. Aqui valem
    em qualquer topologia — atrás do caddy, atrás do túnel ou direto."""
    resp = await adiante(pedido)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return resp


def _signed(path: str) -> str | None:
    """URL temporária para um arquivo do bucket privado de imagens."""
    if not path:
        return None
    try:
        res = sb.storage.from_(IMG_BUCKET).create_signed_url(path, URL_TTL)
        return armazenamento.publica(res.get("signedURL") or res.get("signedUrl"))
    except Exception:
        return None


def _signed_lote(paths: list[str]) -> dict[str, str | None]:
    """Assina vários caminhos numa chamada só.

    Uma a uma custa ~96 ms (ida e volta à API do Storage): no Boletim 100, com
    511 páginas, eram 49 s só para montar as URLs — era ISSO que fazia o
    documento demorar, não a busca dos blocos. Em lote, as mesmas 511 saem em
    0,2 s.
    """
    limpos = [p for p in paths if p]
    if not limpos:
        return {}
    try:
        res = sb.storage.from_(IMG_BUCKET).create_signed_urls(limpos, URL_TTL)
    except Exception:
        return {p: _signed(p) for p in limpos}      # servidor sem o endpoint em lote
    fora = {}
    for item in res or []:
        caminho = (item.get("path") or "").lstrip("/")
        fora[caminho] = armazenamento.publica(item.get("signedURL") or item.get("signedUrl"))
    return {p: fora.get(p.lstrip("/")) for p in limpos}


def _contagens(ids: list[str]) -> dict[str, dict]:
    """Contadores por documento (tabelas/figuras/fórmulas) para a Home.

    Usa a view `document_block_counts`, que agrega no banco: uma ida e volta
    para todos os documentos. Sem ela, cai no caminho antigo: baixar todos os
    blocos e contar em Python, que levava ~4,9 s com 12 documentos e piora
    linearmente. Ver mysql/001_esquema.sql.
    """
    vazio = {"tabelas": 0, "figuras": 0, "formulas": 0}
    try:
        linhas = (sb.table("document_block_counts")
                  .select("pdf_id,tabelas,figuras,formulas")
                  .in_("pdf_id", ids).execute().data)
        fora = {i: dict(vazio) for i in ids}
        for l in linhas:
            fora[l["pdf_id"]] = {"tabelas": l["tabelas"] or 0,
                                 "figuras": l["figuras"] or 0,
                                 "formulas": l["formulas"] or 0}
        return fora
    except Exception:
        pass                              # migração 003 ainda não aplicada

    fora = {i: dict(vazio) for i in ids}
    passo, inicio = 1000, 0
    while True:
        lote = (sb.table("page_blocks").select("pdf_id,block_type")
                .in_("pdf_id", ids).order("id").range(inicio, inicio + passo - 1).execute().data)
        for b in lote:
            alvo = fora.get(b["pdf_id"])
            if alvo is None:
                continue
            t = b["block_type"]
            if t == "tabela":
                alvo["tabelas"] += 1
            elif t in ("grafico", "foto"):
                alvo["figuras"] += 1
            elif t == "formula":
                alvo["formulas"] += 1
        if len(lote) < passo:
            break
        inicio += passo
    return fora


@app.get("/api/documents", tags=["documentos"])
def listar_documentos(pedido: Request):
    """Catálogo para a Home: um item por PDF, com metadados e status do pipeline."""
    auth.exigir_usuario(pedido, sb)
    BASE = ("id,pdf_file,total_pages,approved,extracted,vectorized,"
            "approved_at,extracted_at,vectorized_at,extraction_time_ms,pipeline,created_at,"
            "curation_status")
    try:
        pdfs = (sb.table("pdfs").select(BASE + ",extraction_requested_at")
                .order("created_at", desc=True).execute().data)
    except Exception:
        # colunas da fila ainda não aplicadas (005_fila_extracao.sql). A Home não
        # pode cair por causa disso — antes desta guarda ela devolvia 500.
        pdfs = (sb.table("pdfs").select(BASE)
                .order("created_at", desc=True).execute().data)
    if not pdfs:
        return []

    ids = [p["id"] for p in pdfs]
    metas = (
        sb.table("article_metadata")
        .select("pdf_id,title,authors,journal,year,doi,category,document_type,keywords")
        .in_("pdf_id", ids)
        .execute()
        .data
    )
    por_pdf = {m["pdf_id"]: m for m in metas}

    # thumbnail = primeira página
    thumbs = (
        sb.table("page_images")
        .select("pdf_id,page_number,image_file")
        .in_("pdf_id", ids)
        .eq("page_number", 1)
        .execute()
        .data
    )
    por_thumb = {t["pdf_id"]: t["image_file"] for t in thumbs}

    agregados = _contagens(ids)

    thumbs_url = _signed_lote(list(por_thumb.values()))
    return [
        {
            **p,
            "meta": por_pdf.get(p["id"], {}),
            "thumbnail": thumbs_url.get(por_thumb.get(p["id"], "")),
            "resumo": agregados.get(p["id"], {}),
        }
        for p in pdfs
    ]


def _id_valido(pdf_id: str) -> None:
    """404 para o que não é id. Sem isto o banco recusava a consulta e a resposta era 500."""
    try:
        UUID(pdf_id)
    except ValueError:
        raise HTTPException(404, f"'{pdf_id}' não é um id válido. Use o campo 'id' de /api/documents.")


@app.get("/api/document/{pdf_id}", tags=["documentos"])
def obter_documento(pdf_id: str, pedido: Request):
    """Documento completo para a tela de Extração: páginas, imagens e blocos (bbox + markdown)."""
    auth.exigir_usuario(pedido, sb)
    limitar(pedido, "leitura", pdf_id)
    _id_valido(pdf_id)

    pdf = sb.table("pdfs").select("*").eq("id", pdf_id).execute().data
    if not pdf:
        raise HTTPException(status_code=404, detail="PDF não encontrado")
    pdf = pdf[0]

    meta = sb.table("article_metadata").select("*").eq("pdf_id", pdf_id).execute().data
    try:
        imgs = (
            sb.table("page_images")
            .select("page_number,image_file,route,page_type,width,height")
            .eq("pdf_id", pdf_id).order("page_number").execute().data
        )
    except Exception:
        # schema sem as colunas de metadados por página
        imgs = (
            sb.table("page_images").select("page_number,image_file")
            .eq("pdf_id", pdf_id).order("page_number").execute().data
        )
    # SÓ os contadores por página: `page_number, block_type` são colunas pequenas,
    # enquanto `markdown_text` e `layout` (jsonb) são o peso. Buscar o documento
    # inteiro com os blocos levava 42 s no Boletim 100 — os blocos agora vêm por
    # página, sob demanda, em /api/document/{id}/pagina/{n}.
    leves: list[dict] = []
    passo, inicio = 1000, 0
    while True:
        lote = (
            sb.table("page_blocks").select("page_number,block_type")
            .eq("pdf_id", pdf_id).order("id").range(inicio, inicio + passo - 1).execute().data
        )
        leves.extend(lote)
        if len(lote) < passo:
            break
        inicio += passo

    contagem: dict[int, dict] = {}
    for b in leves:
        c = contagem.setdefault(b["page_number"], {"tabelas": 0, "figuras": 0, "formulas": 0})
        t = b["block_type"]
        if t == "tabela":
            c["tabelas"] += 1
        elif t in ("grafico", "foto"):
            c["figuras"] += 1
        elif t == "formula":
            c["formulas"] += 1

    urls = _signed_lote([img["image_file"] for img in imgs])
    paginas = [
        {
            "n": img["page_number"],
            "img_url": urls.get(img["image_file"]),
            "rota": img.get("route"),
            "tipo": img.get("page_type"),
            "w": img.get("width"),
            "h": img.get("height"),
            "blocos": None,                    # carregado sob demanda
            "counts": contagem.get(img["page_number"], {"tabelas": 0, "figuras": 0, "formulas": 0}),
        }
        for img in imgs
    ]

    ed = _edicao_de(pdf_id)
    # página editada conta o que ficou na edição, que pode ter ganhado ou perdido blocos
    editadas = {p["n"]: p["blocos"] for p in ((ed or {}).get("layout") or [])
                if isinstance(p, dict) and "n" in p and p.get("blocos") is not None}
    for p in paginas:
        if p["n"] in editadas:
            tipos = [b.get("tipo") for b in editadas[p["n"]] if isinstance(b, dict)]
            p["counts"] = {"tabelas": tipos.count("tabela"), "formulas": tipos.count("formula"),
                           "figuras": tipos.count("grafico") + tipos.count("foto")}

    return {
        **pdf,
        "meta": meta[0] if meta else {},
        "paginas": paginas,
        "total_blocos": len(leves),
        "editado": bool(ed),
        "edited_at": (ed or {}).get("edited_at"),
        "markdown": (ed or {}).get("markdown") or pdf.get("markdown"),
    }


@app.get("/api/document/{pdf_id}/pagina/{n}", tags=["documentos"])
def obter_pagina(pdf_id: str, n: int, pedido: Request):
    """Blocos de UMA página: bbox, markdown e tipo.

    O documento inteiro do Boletim 100 são 5.074 blocos e levava 42 s para vir.
    Uma página traz ~10 blocos. Sem limite de leitura aqui: navegar página a
    página é uso normal, e o limite por documento (5/min) travaria a leitura.
    """
    auth.exigir_usuario(pedido, sb)
    _id_valido(pdf_id)
    blocos = (
        sb.table("page_blocks").select("page_number,block_type,markdown_text,bbox,layout")
        .eq("pdf_id", pdf_id).eq("page_number", n).execute().data
    )

    def _indice(b):
        m = re.search(r"-b(\d+)$", ((b.get("layout") or {}).get("id") or ""))
        return int(m.group(1)) if m else 10**6

    blocos.sort(key=_indice)      # o banco não garante ordem; o id carrega a posição
    saida = [b.get("layout") or {"tipo": b["block_type"], "md": b["markdown_text"],
                                 "bbox": b["bbox"]} for b in blocos]

    # a edição manual desta página, se houver, substitui o que a extração produziu.
    # Antes de assinar: a URL que veio junto quando a edição foi salva já venceu
    ed = _edicao_de(pdf_id)
    if ed and ed.get("layout"):
        from api import extracao
        for p in ed["layout"]:
            if isinstance(p, dict) and p.get("n") == n and p.get("blocos") is not None:
                saida = extracao.blocos_da_edicao(sb, pdf_id, p["blocos"])
                break

    # `fig` é caminho no bucket; o navegador precisa de URL assinada. Em lote,
    # que uma página com muitos gráficos custaria uma ida por figura.
    caminhos = [x["fig"] for x in saida if isinstance(x, dict) and x.get("fig")]
    if caminhos:
        urls = _signed_lote(caminhos)
        for x in saida:
            if isinstance(x, dict) and x.get("fig"):
                x["fig_url"] = urls.get(x["fig"])
    return {"n": n, "blocos": saida, "editado": bool(ed)}


# ── edição manual ────────────────────────────────────────────────────────────
# A extração original é imutável (pdfs.markdown, page_blocks). Cada documento tem
# NO MÁXIMO UMA linha em document_edits, sobrescrita a cada alteração — sem
# histórico e sem cópias novas, conforme decidido. `edited_at` diz quando foi a
# última. Ver mysql/001_esquema.sql.

class Edicao(BaseModel):
    """`layout` traz SÓ as páginas alteradas — o servidor funde no que já existe."""
    layout: list[dict[str, Any]] | None = None
    markdown: str | None = None
    edited_by: str | None = None


# Por (cliente, documento): 5 edições/min e 5 leituras/min. Segura engano (script
# em laço) e abuso. "sessao" (renovar e sair) é por endereço, não por documento.
# Em memória: com mais de um worker do uvicorn o limite vale por worker — quando
# for para produção com vários, trocar por Redis ou pelo rate limit do proxy.
LIMITES = {"edicao": 5, "leitura": 5, "sessao": 60}
_JANELA = 60.0
_marcas: dict[tuple, list[float]] = {}


def limitar(pedido: Request, chave: str, alvo: str) -> None:
    from time import monotonic
    quem = (pedido.client.host if pedido.client else "?", chave, alvo)
    agora = monotonic()
    marcas = [t for t in _marcas.get(quem, []) if agora - t < _JANELA]
    if len(marcas) >= LIMITES[chave]:
        espera = int(_JANELA - (agora - marcas[0])) + 1
        _marcas[quem] = marcas
        raise HTTPException(429, f"limite de {LIMITES[chave]} por minuto atingido "
                                 f"para este documento; tente em {espera}s",
                            headers={"Retry-After": str(espera)})
    marcas.append(agora)
    _marcas[quem] = marcas


def _edicao_de(pdf_id: str) -> dict | None:
    """Edição do documento, se houver. Devolve None se a tabela ainda não existe."""
    try:
        r = sb.table("document_edits").select("*").eq("pdf_id", pdf_id).execute().data
        return r[0] if r else None
    except Exception:
        return None            # migração 002 ainda não aplicada


@app.get("/api/document/{pdf_id}/pdf", tags=["documentos"])
def obter_pdf(pdf_id: str, pedido: Request):
    """URL temporária do PDF original, do bucket `pdfs`.

    O front reconstruía um PDF colando as imagens de página. Além de exigir
    baixar todas elas, o resultado saía sem camada de texto e maior que o
    original. Aqui devolve o arquivo que a curadoria aprovou.
    """
    auth.exigir_usuario(pedido, sb)
    _id_valido(pdf_id)
    limitar(pedido, "leitura", pdf_id)
    linha = sb.table("pdfs").select("pdf_file").eq("id", pdf_id).execute().data
    if not linha:
        raise HTTPException(404, "PDF não encontrado")
    nome = linha[0]["pdf_file"]
    try:
        res = sb.storage.from_("pdfs").create_signed_url(nome, URL_TTL)
    except Exception as e:
        raise HTTPException(404, f"o binário não está no bucket: {e}")
    return {"arquivo": nome,
            "url": armazenamento.publica(res.get("signedURL") or res.get("signedUrl"))}


@app.get("/api/document/{pdf_id}/edicao", tags=["edição"])
def obter_edicao(pdf_id: str, pedido: Request):
    """Metadados da edição: se existe e quando foi feita."""
    auth.exigir_usuario(pedido, sb)
    _id_valido(pdf_id)
    e = _edicao_de(pdf_id)
    if not e:
        return {"editado": False}
    return {"editado": True, "edited_at": e.get("edited_at"),
            "edited_by": e.get("edited_by"),
            "tem_layout": e.get("layout") is not None,
            "tem_markdown": e.get("markdown") is not None}


@app.put("/api/document/{pdf_id}/edicao", tags=["edição"])
def salvar_edicao(pdf_id: str, edicao: Edicao, pedido: Request):
    """Grava a edição, SOBRESCREVENDO a anterior. O original não é tocado.

    Continua sendo UMA linha por documento: as páginas recebidas são fundidas nas
    que já estavam guardadas, e `edited_at` passa a ser o momento desta gravação.
    """
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    _id_valido(pdf_id)
    if not sb.table("pdfs").select("id").eq("id", pdf_id).execute().data:
        raise HTTPException(404, "PDF não encontrado")
    limitar(pedido, "edicao", pdf_id)
    if edicao.layout is None and edicao.markdown is None:
        raise HTTPException(400, "envie 'layout' e/ou 'markdown'")
    # a autoria vem do token, não do corpo: `edited_by` é do cliente e qualquer
    # um poderia assinar a edição com o nome de outro
    autor = quem["email"]
    linha = {"pdf_id": pdf_id, "edited_by": autor}
    if edicao.layout is not None:
        from api import extracao
        anterior = _edicao_de(pdf_id) or {}
        paginas = {p["n"]: p for p in (anterior.get("layout") or []) if "n" in p}
        for p in edicao.layout:
            if "n" not in p:
                raise HTTPException(400, "cada página precisa do campo 'n'")
            if p.get("blocos"):
                p = {**p, "blocos": extracao.blocos_da_edicao(sb, pdf_id, p["blocos"])}
            elif not p.pop("esvaziada", False):
                # página que não chegou a carregar na tela vinha como vazia e apagava o
                # texto. Vazia de propósito, com todos os blocos excluídos, vem marcada
                raise HTTPException(400, f"a página {p['n']} veio sem blocos e não foi gravada; "
                                         f"recarregue o site e edite de novo")
            paginas[p["n"]] = {k: v for k, v in p.items() if k != "esvaziada"}
        linha["layout"] = [paginas[n] for n in sorted(paginas)]
    if edicao.markdown is not None:
        linha["markdown"] = edicao.markdown
    try:
        sb.table("document_edits").upsert(linha, on_conflict="pdf_id").execute()
    except Exception as e:
        raise HTTPException(503, f"tabela document_edits indisponível: {e}")
    _fig.esquecer()
    registrar("documento_editado", autor, pdf_id,
              {"paginas": [p.get("n") for p in (edicao.layout or [])],
               "markdown": edicao.markdown is not None},
              pedido.client.host if pedido.client else None)
    return obter_edicao(pdf_id, pedido)


@app.get("/api/document/{pdf_id}/remocao", tags=["documentos"])
def resumo_remocao(pdf_id: str, pedido: Request):
    """O que some se o documento for removido: páginas, blocos, imagens e vetores."""
    auth.exigir_cargo(pedido, sb, "admin")
    _id_valido(pdf_id)
    from api import remocao
    try:
        r = remocao.resumo(sb, pdf_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except RuntimeError as e:
        raise HTTPException(502, f"não deu para conferir o Qdrant: {e}")
    return {k: v for k, v in r.items() if not k.startswith("_")}


@app.delete("/api/document/{pdf_id}", tags=["documentos"])
def remover_documento(pdf_id: str, pedido: Request, vetores: bool = True, confirmacao: str = ""):
    """Tira o documento do acervo, com páginas, imagens e (com vetores=true) os
    pontos dele em todas as coleções. Só admin, e não tem volta: exige
    confirmacao=REMOVER, a mesma palavra que a tela pede para digitar."""
    quem = auth.exigir_cargo(pedido, sb, "admin")
    _id_valido(pdf_id)
    if confirmacao != "REMOVER":
        raise HTTPException(400, "para remover, envie confirmacao=REMOVER")
    limitar(pedido, "edicao", "remover-documento")
    from api import remocao
    try:
        r = remocao.remover(sb, pdf_id, vetores)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    _fig.esquecer()
    registrar("pdf_removido", quem["email"], pdf_id,
              {k: r[k] for k in ("arquivo", "titulo", "paginas", "blocos", "imagens",
                                 "vetores", "vetores_apagados")},
              pedido.client.host if pedido.client else None)
    return r


@app.delete("/api/document/{pdf_id}/edicao", tags=["edição"])
def descartar_edicao(pdf_id: str, pedido: Request):
    """Joga fora a edição e volta ao que a extração produziu."""
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    _id_valido(pdf_id)
    try:
        sb.table("document_edits").delete().eq("pdf_id", pdf_id).execute()
    except Exception as e:
        raise HTTPException(503, f"tabela document_edits indisponível: {e}")
    _fig.esquecer()
    registrar("edicao_descartada", quem["email"], pdf_id)
    return {"editado": False}


# ── auditoria ────────────────────────────────────────────────────────────────
# Registra entrada/saída, alteração de documento e o que entrou no acervo.
# Append-only: o app só insere e lê (ver mysql/001_esquema.sql).

class EventoLog(BaseModel):
    evento: str
    ator: str | None = None
    alvo: str | None = None
    detalhe: dict[str, Any] | None = None


EVENTOS = {"login", "logout", "documento_editado", "edicao_descartada",
           "pdf_ingerido", "pdf_removido", "extracao_solicitada",
           "worker_heartbeat", "metadados_sincronizados", "integrante_cadastrado",
           "integrante_alterado", "integrante_removido", "conta_alterada"}


def registrar(evento: str, ator=None, alvo=None, detalhe=None, ip=None) -> None:
    """Grava no log. Nunca levanta: auditoria não pode derrubar a operação."""
    try:
        sb.table("audit_log").insert({
            "evento": evento, "ator": ator, "alvo": alvo,
            "detalhe": detalhe, "ip": ip,
        }).execute()
    except Exception as e:
        print(f"[aviso] auditoria não gravou ({evento}): {e}")


@app.post("/api/log", tags=["auditoria"])
def anotar(ev: EventoLog, pedido: Request):
    """Usado pelo front para registrar login e logout."""
    quem = auth.exigir_usuario(pedido, sb, avaliador=True)
    if ev.evento not in EVENTOS:
        raise HTTPException(400, f"evento desconhecido; use um de {sorted(EVENTOS)}")
    # o ator vem do token: uma trilha de auditoria em que o cliente escolhe o
    # próprio nome não serve para auditar nada
    registrar(ev.evento, quem["email"], ev.alvo, ev.detalhe,
              pedido.client.host if pedido.client else None)
    return {"ok": True}


@app.get("/api/log", tags=["auditoria"])
def historico(pedido: Request, limite: int = Query(200, ge=1), evento: str | None = None,
              alvo: str | None = None):
    """Histórico, do mais recente para o mais antigo. Só admin: traz e-mail e
    IP de quem usou o site."""
    auth.exigir_cargo(pedido, sb, "admin")
    try:
        q = sb.table("audit_log").select("*").order("criado_em", desc=True).limit(min(limite, 1000))
        if evento:
            q = q.eq("evento", evento)
        if alvo:
            q = q.eq("alvo", alvo)
        return q.execute().data
    except Exception as e:
        raise HTTPException(503, f"tabela audit_log indisponível: {e}")


# ── fila de extração ─────────────────────────────────────────────────────────
# A extração roda no lado com GPU (hoje o notebook no Colab). ESTE servidor não
# extrai nada — ele registra o pedido, e o lado GPU consulta a fila. Ver
# mysql/001_esquema.sql.

class PedidoExtracao(BaseModel):
    solicitado_por: str | None = None


@app.post("/api/document/{pdf_id}/extrair", tags=["extração"])
def pedir_extracao(pdf_id: str, pedido_ext: PedidoExtracao, pedido: Request):
    """Coloca o documento na fila de extração. NÃO extrai aqui."""
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    _id_valido(pdf_id)
    linha = sb.table("pdfs").select("id,pdf_file,extracted,extraction_requested_at")         .eq("id", pdf_id).execute().data
    if not linha:
        raise HTTPException(404, "PDF não encontrado")
    if linha[0].get("extracted"):
        raise HTTPException(409, "este documento já foi extraído")
    limitar(pedido, "edicao", pdf_id)
    agora = datetime.now(timezone.utc).isoformat()
    try:
        sb.table("pdfs").update({"extraction_requested_at": agora,
                                 "extraction_requested_by": quem["email"]})             .eq("id", pdf_id).execute()
    except Exception as e:
        raise HTTPException(503, f"a fila de extração não respondeu: {e}")
    registrar("extracao_solicitada", quem["email"], pdf_id,
              {"arquivo": linha[0]["pdf_file"]},
              pedido.client.host if pedido.client else None)
    return {"na_fila": True, "solicitado_em": agora,
            "aviso": "A extração roda no lado com GPU; este servidor apenas registrou o pedido."}


@app.get("/api/fila", tags=["extração"])
def fila_extracao(pedido: Request):
    """O que está pedido e ainda não foi extraído. Lido pela GPU e pela tela de Extração."""
    auth.exigir_worker_ou_usuario(pedido, sb)
    try:
        return (sb.table("pdfs")
                .select("id,pdf_file,total_pages,extraction_requested_at,extraction_requested_by")
                .eq("extracted", False).not_.is_("extraction_requested_at", "null")
                .order("extraction_requested_at").execute().data)
    except Exception as e:
        raise HTTPException(503, f"a fila de extração não respondeu: {e}")


# ── estado do worker de extração ─────────────────────────────────────────────
# O lado com GPU reporta que está vivo e o que está fazendo. Guardado como evento
# no audit_log — não precisa de tabela nova, e o histórico do worker fica junto
# com o resto. O estado atual é o último heartbeat.

class Heartbeat(BaseModel):
    rodando: bool = False
    gpu: str | None = None
    documento: str | None = None      # o que está processando agora
    pagina: int | None = None
    total_paginas: int | None = None
    detalhe: dict[str, Any] | None = None


@app.post("/api/worker/heartbeat", tags=["extração"])
def worker_heartbeat(hb: Heartbeat, pedido: Request):
    """Chamado pelo lado GPU. Sem isso, o site mostra 'sem worker conectado'."""
    auth.exigir_worker(pedido)
    registrar("worker_heartbeat", "worker", None, hb.model_dump())
    return {"ok": True}


@app.get("/api/worker", tags=["extração"])
def worker_estado(pedido: Request):
    """Último heartbeat + há quanto tempo. É o que a página de Extração mostra."""
    auth.exigir_usuario(pedido, sb)   # quem lê é o site, não o worker
    try:
        r = (sb.table("audit_log").select("detalhe,criado_em")
             .eq("evento", "worker_heartbeat")
             .order("criado_em", desc=True).limit(1).execute().data)
    except Exception:
        return {"conectado": False, "motivo": "audit_log indisponível"}
    if not r:
        return {"conectado": False, "motivo": "nenhum heartbeat recebido"}
    visto = r[0]["criado_em"]
    try:
        idade = (datetime.now(timezone.utc) - datetime.fromisoformat(visto)).total_seconds()
        # o relógio do banco e o desta máquina não batem exatamente (medi ~163 s de
        # diferença); sem o piso em zero o "há quantos segundos" saía negativo
        idade = max(0.0, idade)
    except Exception:
        idade = None
    # 3 min sem sinal = considera fora do ar; o notebook reporta a cada página
    conectado = idade is not None and idade < 180
    return {"conectado": conectado, "visto_em": visto,
            "segundos_desde": int(idade) if idade is not None else None,
            "estado": r[0]["detalhe"] or {}}


# ── curadoria (Squad 1) ──────────────────────────────────────────────────────
# A consulta a' API e' SOB DEMANDA, por botao no site: bater nela a cada visita
# custaria ~250 registros por pageview sem necessidade. O resultado da ultima
# sincronizacao fica no audit_log, e e' o que o site mostra ao abrir.

# ── extração feita fora: upload do pacote ────────────────────────────────────
# Quem rodou o notebook no Colab baixa um zip e manda por aqui. A conferência
# acontece inteira antes de gravar: estrutura, documento fora do acervo e
# documento já extraído. Duplicata é recusada por padrão, porque regravar apaga
# páginas e blocos de uma extração que pode ter sido curada à mão.

# os dois notebooks vêm do repositório da organização, onde o site mora em 2026/parser_rag_framework
REPO_RAW = "https://raw.githubusercontent.com/CCDSB100/squad-2/main/2026/parser_rag_framework/"
NOTEBOOK_URL = REPO_RAW + "extractor/extrator_lote.ipynb"


@app.get("/api/extracao/notebook", tags=["extração"])
def extracao_notebook(pedido: Request):
    """Onde baixar o notebook e o que o upload aceita."""
    auth.exigir_usuario(pedido, sb)
    from api import extracao
    return {"notebook": NOTEBOOK_URL,
            "aceita": list(extracao.EXTENSOES),
            "limite_mb": extracao.TAMANHO_MAXIMO // 2**20}


def _receber_pacote(arquivo: UploadFile) -> bytes:
    from api import extracao
    nome = (arquivo.filename or "").lower()
    if not nome.endswith(extracao.EXTENSOES):
        raise HTTPException(415, f"só aceito {', '.join(extracao.EXTENSOES)}: é o "
                                 f"que a última célula do notebook gera")
    dados = arquivo.file.read(extracao.TAMANHO_MAXIMO + 1)
    if len(dados) > extracao.TAMANHO_MAXIMO:
        raise HTTPException(413, f"pacote acima de {extracao.TAMANHO_MAXIMO // 2**20} MB")
    if not dados.startswith(b"PK"):
        # extensão certa com conteúdo errado: renomearam outro arquivo para .zip
        raise HTTPException(415, "o arquivo tem extensão .zip mas não é um zip")
    return dados


@app.get("/api/extracao/lote", tags=["extração"])
def extracao_lote(pedido: Request, quantos: int = 5, menores: bool = True,
                  ids: str | None = None, solicitados: bool = False):
    """Zip com os PDFs ainda não extraídos e os metadados, para levar à GPU.

    O computador que extrai não recebe chave nenhuma do banco: baixa isto, roda
    `extractor/rodar_lote.py`, e devolve o resultado pelo upload desta aba.
    """
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    limitar(pedido, "leitura", "lote-extracao")
    from fastapi.responses import Response
    from api import extracao
    lista = [x for x in (ids or "").split(",") if x.strip()] or None
    docs = extracao.escolher_lote(sb, quantos, menores, lista, solicitados)
    if not docs:
        raise HTTPException(404, "nenhum pedido de extração em aberto" if solicitados and not lista
                            else "não há documento pendente de extração")
    dados, resumo = extracao.montar_lote(sb, docs, quem["email"], _endereco_do_site(pedido))
    registrar("extracao_solicitada", quem["email"], None,
              {"lote": resumo["lote"], "documentos": resumo["documentos"],
               "paginas": resumo["paginas"], "origem": "download de lote"},
              pedido.client.host if pedido.client else None)
    return Response(dados, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="lote_{resumo["lote"]}.zip"',
        "X-Lote-Documentos": str(resumo["documentos"]),
        "X-Lote-Paginas": str(resumo["paginas"]),
        "Access-Control-Expose-Headers": "X-Lote-Documentos, X-Lote-Paginas"})


@app.get("/api/extracao/notebook.ipynb", tags=["extração"])
def extracao_notebook_arquivo(pedido: Request):
    """O notebook do Chandra, como download.

    Vem do GitHub na hora, e não de uma cópia guardada aqui, para não haver
    duas versões: a imagem da API nem leva a pasta extractor/. Link direto para
    o raw.githubusercontent abriria o JSON como texto no navegador em vez de
    baixar, porque o atributo `download` não vale entre origens diferentes.
    """
    auth.exigir_usuario(pedido, sb)
    import httpx
    from fastapi.responses import Response
    try:
        r = httpx.get(NOTEBOOK_URL, timeout=30, follow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        raise HTTPException(502, f"não deu para buscar o notebook no GitHub: {e}")
    return Response(r.content, media_type="application/x-ipynb+json",
                    headers={"Content-Disposition":
                             'attachment; filename="extrator_lote.ipynb"'})


@app.post("/api/extracao/conferir", tags=["extração"])
def extracao_conferir(pedido: Request, arquivo: UploadFile = File(...)):
    """Só confere: o que é novo, o que já existe, o que está inválido. Não grava."""
    auth.exigir_cargo(pedido, sb, "admin", "curador")
    import tempfile
    from api import extracao
    dados = _receber_pacote(arquivo)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            pasta = extracao.abrir_pacote(dados, Path(tmp))
            itens = extracao.conferir(sb, pasta)
        except ValueError as e:
            raise HTTPException(422, str(e))
    return {"arquivo": arquivo.filename, "itens": itens}


@app.post("/api/extracao/upload", tags=["extração"])
def extracao_upload(pedido: Request, arquivo: UploadFile = File(...),
                    substituir: bool = Form(False), acompanhar: bool = Form(False)):
    """Confere e grava. Já extraído só é regravado com `substituir=true`.

    Com `acompanhar=true` (a tela usa assim), responde na hora com o id de uma
    tarefa e grava em segundo plano; o andamento sai em /api/extracao/tarefa/{id}.
    Sem ele, espera gravar tudo e devolve o relatório (o sb100.py usa assim).
    """
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    limitar(pedido, "edicao", "upload-extracao")
    import shutil, tempfile, threading, uuid as _uuid
    from api import extracao
    dados = _receber_pacote(arquivo)
    ip = pedido.client.host if pedido.client else None
    tmp = tempfile.mkdtemp()
    try:
        pasta = extracao.abrir_pacote(dados, Path(tmp))
    except ValueError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(422, str(e))

    def gravar(avisar=lambda **_: None) -> dict:
        try:
            rel = extracao.processar(sb, pasta, substituir=substituir, avisar=avisar)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            _fig.esquecer()          # as figuras novas aparecem já no próximo pedido da aba
        for g in rel["gravados"]:
            redis_rag.documento_mudou(sb, g["slug"], g.get("pdf_id"))
            registrar("pdf_ingerido", quem["email"], g.get("pdf_id"),
                      {"origem": "upload", "arquivo": arquivo.filename,
                       "paginas": g.get("paginas"), "blocos": g.get("blocos"),
                       "substituiu": g.get("situacao") == "ja_extraido"}, ip)
        return rel

    if not acompanhar:
        try:
            return gravar()
        except ValueError as e:
            raise HTTPException(422, str(e))

    tid = _uuid.uuid4().hex[:10]
    _TAREFAS[tid] = {"estado": "gravando", "por": quem["email"], "documento": 0,
                     "documentos": 0, "arquivo": "", "etapa": "conferindo", "feito": 0, "total": 0}

    def correr():
        t = _TAREFAS[tid]
        try:
            t["resultado"] = gravar(lambda **campos: t.update(campos))
            t["estado"] = "concluído"
        except Exception as e:
            t["estado"] = "falhou"
            t["erro"] = str(e)[:300]

    threading.Thread(target=correr, daemon=True).start()
    return {"tarefa": tid, **_TAREFAS[tid]}


@app.get("/api/extracao/tarefa/{tid}", tags=["extração"])
def extracao_tarefa(tid: str, pedido: Request):
    auth.exigir_usuario(pedido, sb)
    if tid not in _TAREFAS:
        raise HTTPException(404, "tarefa não encontrada (o servidor reiniciou?)")
    return _TAREFAS[tid]


# ── envio direto do notebook ─────────────────────────────────────────────────
# Cada documento entra no site assim que o notebook termina de extraí-lo: as
# imagens vão direto ao bucket por URL assinada, e por aqui passa só o texto.
# Não há login no notebook; vale o ticket do lote.json (api/extracao.py).

def _endereco_do_site(pedido: Request) -> str:
    """O endereço que o notebook usa para falar com o site, gravado no lote.json."""
    if os.environ.get("SB100_SITE"):
        return os.environ["SB100_SITE"].rstrip("/")
    host = (pedido.headers.get("x-forwarded-host") or pedido.headers.get("host") or "").split(",")[0].strip()
    local = host.split(":")[0] in ("localhost", "127.0.0.1")
    return f"{'http' if local else 'https'}://{host}"


def _documento_do_ticket(ticket: str, pdf_id: str, slug: str) -> tuple[dict, dict]:
    from api import extracao
    try:
        t = extracao.conferir_ticket(ticket, pdf_id)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    achado = (sb.table("pdfs").select("id,pdf_file,extracted,extracted_at")
              .eq("id", pdf_id).execute().data)
    if not achado:
        raise HTTPException(404, "o documento saiu do acervo")
    linha = achado[0]
    if extracao.slugify(linha["pdf_file"]) != slug:
        raise HTTPException(422, f"o slug {slug!r} não é o deste documento")
    if linha.get("extracted"):
        # duplicata é recusada como no upload do zip: regravar apagaria uma
        # extração que pode ter sido curada à mão
        raise HTTPException(409, f"já extraído em {str(linha.get('extracted_at'))[:16]}")
    return t, linha


class PedidoSituacao(BaseModel):
    ticket: str


@app.post("/api/extracao/direto/situacao", tags=["extração"])
def extracao_direto_situacao(p: PedidoSituacao, pedido: Request):
    """Quais documentos do lote já estão extraídos no site. O notebook pergunta
    antes de começar: se a sessão caiu e o lote roda de novo, não gasta GPU
    com o que já entrou."""
    from api import extracao
    try:
        t = extracao.conferir_ticket(p.ticket)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    limitar(pedido, "leitura", f"situacao-{t.get('lote')}")
    ids = t.get("ids") or []
    linhas = sb.table("pdfs").select("id,extracted").in_("id", ids).execute().data if ids else []
    return {"lote": t.get("lote"), "extraidos": [r["id"] for r in linhas if r.get("extracted")]}


class PedidoUrlsEnvio(BaseModel):
    ticket: str
    pdf_id: str
    slug: str
    arquivos: list[str]


@app.post("/api/extracao/direto/urls", tags=["extração"])
def extracao_direto_urls(p: PedidoUrlsEnvio, pedido: Request):
    """URLs assinadas para o notebook subir as imagens de UM documento direto
    no bucket `images` (até 200 por pedido)."""
    from api import extracao
    _documento_do_ticket(p.ticket, p.pdf_id, p.slug)
    limitar(pedido, "edicao", f"direto-{p.pdf_id}")
    if not 1 <= len(p.arquivos) <= 200:
        raise HTTPException(422, "mande de 1 a 200 arquivos por pedido")
    try:
        return {"urls": extracao.urls_de_envio(sb, p.slug, p.arquivos)}
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.post("/api/extracao/direto/concluir", tags=["extração"])
def extracao_direto_concluir(pedido: Request, ticket: str = Form(...), pdf_id: str = Form(...),
                             slug: str = Form(...), enviados: str = Form(...),
                             arquivo: UploadFile = File(...)):
    """Grava UM documento cujas imagens já estão no bucket. `arquivo` é um zip
    só com layout.json e document.md; `enviados`, a lista (JSON) do que o
    notebook subiu nesta rodada."""
    import shutil, tempfile
    from api import extracao
    t, linha = _documento_do_ticket(ticket, pdf_id, slug)
    limitar(pedido, "edicao", f"direto-{pdf_id}")
    try:
        lista = json.loads(enviados)
        assert isinstance(lista, list) and all(isinstance(x, str) for x in lista)
    except Exception:
        raise HTTPException(422, "`enviados` precisa ser uma lista JSON de caminhos")
    tmp = Path(tempfile.mkdtemp())
    try:
        extracao.abrir_texto(arquivo.file.read(extracao.LIMITE_TEXTO + 1), slug, tmp)
        rel = extracao.gravar_direto(sb, tmp, slug, pdf_id, linha["pdf_file"], lista)
    except ValueError as e:
        raise HTTPException(422, str(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    _fig.esquecer()
    redis_rag.documento_mudou(sb, slug, pdf_id)
    registrar("pdf_ingerido", t.get("por"), pdf_id,
              {"origem": "envio direto do notebook", "lote": t.get("lote"),
               "paginas": rel.get("paginas"), "blocos": rel.get("blocos"),
               "recortes_do_extrator": rel.get("recortes_do_extrator"),
               "recortes_do_pdf": rel.get("recortes_do_pdf")},
              pedido.client.host if pedido.client else None)
    return {"slug": slug, "pdf_id": pdf_id, **rel}


# ── vetorização ──────────────────────────────────────────────────────────────
# Mesmo desenho da extração: o site entrega um pacote, quem tem GPU devolve os
# vetores, o site grava no Qdrant. A coleção é escolhida a cada passo, porque
# "já vetorizado" só tem sentido dentro de uma coleção.

VET_NOTEBOOK_URL = REPO_RAW + "vetorizador/vetorizador_lote.ipynb"


class NovaColecao(BaseModel):
    nome: str
    descricao: str = ""
    estrategia: str = "recursive"      # chunking do LangChain: recursive, struct, semantic, fixed
    tamanho: int = 1024                # caracteres por trecho: 512, 1024 ou 2048
    sobreposicao_pct: int = 20         # 0, 10, 15, 20 ou 25% do tamanho
    pais: str = "secao"                # pai e filho, com o pai no Redis; "" cria sem


class DescricaoColecao(BaseModel):
    descricao: str


class PedidoPacote(BaseModel):
    colecao: str
    ids: list[str]


def _vet():
    from api import vetorizacao
    return vetorizacao


def _qdrant_ou_502(f, *a, **k):
    try:
        return f(*a, **k)
    except (RuntimeError, OSError) as e:
        if "Qdrant 404" in str(e):
            raise HTTPException(404, "essa coleção não existe no Qdrant")
        raise HTTPException(502, f"Qdrant indisponível: {e}")


@app.get("/api/vetorizacao/colecoes", tags=["vetorização"])
def vet_colecoes(pedido: Request):
    auth.exigir_usuario(pedido, sb)
    return _qdrant_ou_502(_vet().listar_colecoes)


@app.post("/api/vetorizacao/colecoes", tags=["vetorização"])
def vet_criar_colecao(nova: NovaColecao, pedido: Request):
    """Só admin: coleção nova é decisão de projeto, não de curadoria."""
    quem = auth.exigir_cargo(pedido, sb, "admin")
    try:
        c = _qdrant_ou_502(_vet().criar_colecao, nova.nome.strip(), nova.descricao, quem["email"],
                           nova.estrategia, nova.tamanho, nova.sobreposicao_pct, nova.pais)
    except ValueError as e:
        raise HTTPException(400, str(e))
    registrar("documento_editado", quem["email"], None,
              {"acao": "colecao_criada", "colecao": c["nome"], "descricao": c["info"]["descricao"],
               "estrategia": c["info"]["estrategia"], "tamanho": c["info"]["chunk"],
               "sobreposicao": c["info"]["sobreposicao"], "pais": c["info"].get("pais")},
              pedido.client.host if pedido.client else None)
    return c


@app.patch("/api/vetorizacao/colecoes/{nome}", tags=["vetorização"])
def vet_descrever_colecao(nome: str, d: DescricaoColecao, pedido: Request):
    """Só admin: troca a descrição da coleção (fica no próprio Qdrant)."""
    quem = auth.exigir_cargo(pedido, sb, "admin")
    try:
        info = _qdrant_ou_502(_vet().descrever_colecao, nome, d.descricao, quem["email"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    registrar("documento_editado", quem["email"], None,
              {"acao": "colecao_descrita", "colecao": nome, "descricao": info.get("descricao")},
              pedido.client.host if pedido.client else None)
    return {"nome": nome, "info": info}


@app.get("/api/vetorizacao/documentos", tags=["vetorização"])
def vet_documentos(colecao: str, pedido: Request):
    """Documentos extraídos e se cada um já está NESTA coleção, e como."""
    auth.exigir_usuario(pedido, sb)
    return _qdrant_ou_502(_vet().status_documentos, sb, colecao)


@app.post("/api/vetorizacao/pacote", tags=["vetorização"])
def vet_pacote(ped: PedidoPacote, pedido: Request):
    """Zip com blocos (com edições aplicadas), .md e metadados, para a GPU."""
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    limitar(pedido, "leitura", "pacote-vetorizacao")
    from fastapi.responses import Response
    try:
        dados, resumo = _vet().montar_pacote(sb, ped.colecao, ped.ids, quem["email"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    ip = pedido.client.host if pedido.client else None
    recusados = resumo.pop("graficos_recusados")
    registrar("extracao_solicitada", quem["email"], None,
              {"acao": "pacote_vetorizacao", **resumo, "graficos_recusados": len(recusados)}, ip)
    _registrar_recusados(recusados, quem["email"], resumo["colecao"], resumo["pacote"], ip)
    return Response(dados, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="pacote_{resumo["pacote"]}.zip"',
        "X-Pais": str(resumo.get("pais", "")),
        "X-Graficos-Aceitos": str(resumo["graficos_aceitos"]),
        "X-Graficos-Recusados": str(len(recusados)),
        "X-Graficos-Codigos": ",".join(sorted({e["codigo"] for e in recusados}))})


def _registrar_recusados(recusados: list[dict], ator, colecao, pacote, ip) -> None:
    """Um evento `grafico_recusado` por gráfico, com o código: é o registro
    para diagnóstico. Consulta: GET /api/log?evento=grafico_recusado."""
    for e in recusados:
        registrar("grafico_recusado", ator, e.get("pdf_id"),
                  {"colecao": colecao, "pacote": pacote, "arquivo": e.get("arquivo"),
                   "pagina": e.get("pagina"), "bloco": e.get("bloco"), "figura": e.get("figura"),
                   "codigo": e["codigo"], "motivo": e["motivo"]}, ip)


class PedidoGraficos(BaseModel):
    ids: list[str]


@app.post("/api/vetorizacao/graficos", tags=["vetorização"])
def vet_graficos(ped: PedidoGraficos, pedido: Request):
    """Confere os gráficos dos documentos antes de vetorizar: quais entram e
    quais são recusados, com código e motivo. Só lê. Mesma regra do pacote e
    da GPU (api/graficos.py)."""
    auth.exigir_usuario(pedido, sb)
    try:
        return _vet().conferir_graficos(sb, ped.ids)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/vetorizacao/notebook.ipynb", tags=["vetorização"])
def vet_notebook(pedido: Request):
    auth.exigir_usuario(pedido, sb)
    import httpx
    from fastapi.responses import Response
    try:
        r = httpx.get(VET_NOTEBOOK_URL, timeout=30, follow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        raise HTTPException(502, f"não deu para buscar o notebook no GitHub: {e}")
    return Response(r.content, media_type="application/x-ipynb+json", headers={
        "Content-Disposition": 'attachment; filename="vetorizador_lote.ipynb"'})


def _receber_vetores(arquivo: UploadFile) -> bytes:
    nome = (arquivo.filename or "").lower()
    if not nome.endswith(".zip"):
        raise HTTPException(415, "só aceito o vetores_….zip que o script gera")
    dados = arquivo.file.read(_vet().TAMANHO_MAXIMO + 1)
    if len(dados) > _vet().TAMANHO_MAXIMO:
        raise HTTPException(413, "pacote acima de 600 MB")
    if not dados.startswith(b"PK"):
        raise HTTPException(415, "o arquivo tem extensão .zip mas não é um zip")
    return dados


@app.post("/api/vetorizacao/conferir", tags=["vetorização"])
def vet_conferir(pedido: Request, arquivo: UploadFile = File(...),
                 colecao: str | None = Form(None)):
    auth.exigir_cargo(pedido, sb, "admin", "curador")
    import tempfile
    dados = _receber_vetores(arquivo)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            pasta = _vet().abrir_vetores(dados, Path(tmp))
            return _qdrant_ou_502(_vet().conferir_vetores, sb, pasta, colecao or None)
        except ValueError as e:
            raise HTTPException(422, str(e))


@app.post("/api/vetorizacao/upload", tags=["vetorização"])
def vet_upload(pedido: Request, arquivo: UploadFile = File(...),
               substituir: bool = Form(False), colecao: str | None = Form(None)):
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    limitar(pedido, "edicao", "upload-vetores")
    import tempfile
    dados = _receber_vetores(arquivo)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            pasta = _vet().abrir_vetores(dados, Path(tmp))
            rel = _qdrant_ou_502(_vet().importar_vetores, sb, pasta, substituir, colecao or None)
        except ValueError as e:
            raise HTTPException(422, str(e))
    for g in rel["gravados"]:
        registrar("documento_vetorizado", quem["email"], g["pdf_id"],
                  {"colecao": rel["colecao"], "pontos": g["pontos"], "origem": "upload"},
                  pedido.client.host if pedido.client else None)
    return rel


@app.get("/api/vetorizacao/pendentes", tags=["vetorização"])
def vet_pendentes(colecao: str, pedido: Request):
    """O que o script da GPU gravou direto no Qdrant e ainda não foi confirmado."""
    auth.exigir_usuario(pedido, sb)
    return _qdrant_ou_502(_vet().pendentes, sb, colecao)


@app.post("/api/vetorizacao/confirmar", tags=["vetorização"])
def vet_confirmar(ped: PedidoPacote, pedido: Request):
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    rel = _qdrant_ou_502(_vet().confirmar, sb, ped.colecao, ped.ids)
    for c in rel["confirmados"]:
        registrar("documento_vetorizado", quem["email"], c["pdf_id"],
                  {"colecao": rel["colecao"], "pontos": c["pontos"], "origem": "gpu_direto"},
                  pedido.client.host if pedido.client else None)
    return rel


_CAPACIDADE: dict = {}


@app.get("/api/vetorizacao/capacidade", tags=["vetorização"])
def vet_capacidade(pedido: Request, refazer: bool = False):
    """Este servidor consegue calcular embeddings? Sondado à parte e guardado
    por uma hora: a sondagem importa torch, o que pode levar minutos."""
    auth.exigir_usuario(pedido, sb)
    import time
    if refazer or not _CAPACIDADE or time.time() - _CAPACIDADE.get("_quando", 0) > 3600:
        _CAPACIDADE.clear()
        _CAPACIDADE.update(_vet().capacidade(), _quando=time.time())
    return {k: v for k, v in _CAPACIDADE.items() if not k.startswith("_")}


_TAREFAS: dict[str, dict] = {}


@app.post("/api/vetorizacao/no-site", tags=["vetorização"])
def vet_no_site(ped: PedidoPacote, pedido: Request):
    """Vetoriza aqui mesmo, num processo à parte. Recusa se a CPU não aguenta."""
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    cap = vet_capacidade(pedido)
    if not cap.get("pode"):
        raise HTTPException(409, cap.get("motivo") or "este servidor não calcula embeddings")
    import subprocess, sys, tempfile, threading, uuid as _uuid
    tid = _uuid.uuid4().hex[:10]
    _TAREFAS[tid] = {"estado": "montando pacote", "colecao": ped.colecao,
                     "documentos": len(ped.ids), "por": quem["email"]}
    ip = pedido.client.host if pedido.client else None

    def correr():
        t = _TAREFAS[tid]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dados, resumo = _vet().montar_pacote(sb, ped.colecao, ped.ids, quem["email"])
                recusados = resumo.pop("graficos_recusados")
                t["graficos"] = {"aceitos": resumo["graficos_aceitos"], "recusados": recusados}
                _registrar_recusados(recusados, quem["email"], ped.colecao, resumo["pacote"], ip)
                zp = Path(tmp) / "pacote.zip"
                zp.write_bytes(dados)
                t["estado"] = "calculando embeddings"
                r = subprocess.run([sys.executable, str(ROOT / "vetorizador" / "rodar_vetorizacao.py"),
                                    str(zp)], env={**os.environ, "SB100_DIR": tmp},
                                   capture_output=True, text=True, timeout=6 * 3600)
                if r.returncode != 0:
                    raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1][:200])
                saida = Path(tmp) / f"vet_{resumo['pacote']}" / "saida"
                t["estado"] = "gravando no Qdrant"
                t["resultado"] = _vet().importar_vetores(sb, saida, False, ped.colecao)
                t["estado"] = "concluído"
        except Exception as e:
            t["estado"] = "falhou"
            t["erro"] = str(e)[:300]
            # a tarefa vive só na memória; o log guarda a falha depois de um reinício
            print(f"[vetorizacao] tarefa {tid} falhou: {t['erro']}")
            registrar("vetorizacao_falhou", quem["email"], None,
                      {"tarefa": tid, "colecao": ped.colecao, "ids": ped.ids[:50],
                       "erro": t["erro"]}, ip)

    threading.Thread(target=correr, daemon=True).start()
    return {"tarefa": tid, **_TAREFAS[tid]}


@app.get("/api/vetorizacao/tarefa/{tid}", tags=["vetorização"])
def vet_tarefa(tid: str, pedido: Request):
    auth.exigir_usuario(pedido, sb)
    if tid not in _TAREFAS:
        raise HTTPException(404, "tarefa não encontrada (o servidor reiniciou?)")
    return _TAREFAS[tid]


# ── leitura para o RAG: pais e imagens do Redis, artigo do banco, PDF do bucket ──
# O agente busca os filhos no Qdrant e vem aqui com o que está no payload deles:
# parentchunk_id, figura e pdf_id + pagina_pdf. Entra com X-RAG-Token ou com login. A aba
# Vetorização mostra estas rotas prontas para enviar a quem vai recuperar.

class PedidoPais(BaseModel):
    ids: list[str]


@app.post("/api/rag/pais", tags=["rag"])
def rag_pais(ped: PedidoPais, pedido: Request):
    """As seções de vários trechos de uma vez, sem repetir a que veio em dois.
    `null` para o id que não existe."""
    auth.exigir_rag_ou_usuario(pedido, sb)
    if len(ped.ids) > redis_rag.MAX_PAIS_POR_PEDIDO:
        raise HTTPException(422, f"no máximo {redis_rag.MAX_PAIS_POR_PEDIDO} ids por pedido")
    return {"pais": redis_rag.ler_pais(ped.ids)}


@app.get("/api/rag/pai/{parentchunk_id}", tags=["rag"])
def rag_pai(parentchunk_id: str, pedido: Request):
    """Uma seção: texto corrido, tabelas, figuras (com o caminho da imagem) e páginas."""
    auth.exigir_rag_ou_usuario(pedido, sb)
    x = redis_rag.ler_pais([parentchunk_id]).get(parentchunk_id)
    if not x:
        raise HTTPException(404, "não há pai com esse id")
    return x


def _rag_imagem(caminho: str):
    from fastapi.responses import Response
    try:
        dados, tipo, do_redis = redis_rag.imagem(
            caminho, lambda c: sb.storage.from_(IMG_BUCKET).download(c))
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        if "not found" in str(e).lower() or "not_found" in str(e).lower():
            raise HTTPException(404, "não há imagem nesse caminho")
        raise HTTPException(502, f"o bucket não entregou a imagem: {e}")
    return Response(dados, media_type=tipo, headers={
        "X-Origem": "redis" if do_redis else "bucket", "Cache-Control": "private, max-age=3600"})


@app.get("/api/rag/imagem/{caminho:path}", tags=["rag"])
def rag_imagem(caminho: str, pedido: Request):
    """Só a imagem de uma figura ou gráfico. `caminho` é o `figura` do payload."""
    auth.exigir_rag_ou_usuario(pedido, sb)
    return _rag_imagem(caminho)


@app.get("/api/rag/pagina/{pdf_id}/{n}", tags=["rag"])
def rag_pagina(pdf_id: str, n: int, pedido: Request):
    """Só a imagem da página inteira (150 DPI)."""
    auth.exigir_rag_ou_usuario(pedido, sb)
    try:
        UUID(pdf_id)
    except ValueError:
        raise HTTPException(404, f"'{pdf_id}' não é um id de documento")
    caminho = redis_rag.caminho_da_pagina(sb, pdf_id, n)
    if not caminho:
        raise HTTPException(404, "não há imagem dessa página")
    return _rag_imagem(caminho)


def _rag_id(pdf_id: str) -> str:
    try:
        return str(UUID(pdf_id))
    except ValueError:
        raise HTTPException(404, f"'{pdf_id}' não é um id de documento")


@app.get("/api/rag/artigo/{pdf_id}", tags=["rag"])
def rag_artigo(pdf_id: str, pedido: Request):
    """O artigo inteiro em markdown, página a página, com o texto que foi vetorizado
    (a edição manual entra), os dados da referência e o caminho de cada figura."""
    auth.exigir_rag_ou_usuario(pedido, sb)
    x = _vet().artigo(sb, _rag_id(pdf_id))
    if not x:
        raise HTTPException(404, "documento não encontrado")
    if not x["markdown"]:
        raise HTTPException(404, "este documento ainda não foi extraído")
    return x


@app.get("/api/rag/pdf/{pdf_id}", tags=["rag"])
def rag_pdf(pdf_id: str, pedido: Request, pagina: int | None = None):
    """O PDF original. Com `?pagina=N` (o `pagina_pdf` do trecho), só aquela página."""
    from fastapi.responses import Response
    from urllib.parse import quote
    auth.exigir_rag_ou_usuario(pedido, sb)
    linha = sb.table("pdfs").select("pdf_file").eq("id", _rag_id(pdf_id)).execute().data
    if not linha:
        raise HTTPException(404, "documento não encontrado")
    nome = linha[0]["pdf_file"]
    try:
        dados = sb.storage.from_("pdfs").download(nome)
    except Exception as e:
        if "not found" in str(e).lower() or "not_found" in str(e).lower():
            raise HTTPException(404, "o PDF deste documento não está no bucket")
        raise HTTPException(502, f"o bucket não entregou o PDF: {e}")
    if pagina is not None:
        from api import extracao
        try:
            dados = extracao.pagina_do_pdf(dados, pagina)
        except IndexError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))
        nome = f"{nome.removesuffix('.pdf')}-p{pagina}.pdf"
    return Response(dados, media_type="application/pdf", headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(nome)}",
        "Cache-Control": "private, max-age=3600"})


@app.get("/api/rag/situacao", tags=["rag"])
def rag_situacao(pedido: Request):
    """Quanto há no Redis, quanta memória usa e um exemplo de cada coisa."""
    auth.exigir_usuario(pedido, sb)
    return redis_rag.situacao()


@app.get("/api/qdrant", tags=["rag"], include_in_schema=False)
@app.get("/api/qdrant/{caminho:path}", tags=["rag"])
@app.post("/api/qdrant/{caminho:path}", tags=["rag"])
@app.api_route("/api/qdrant/{caminho:path}", methods=["PUT", "PATCH", "DELETE"], include_in_schema=False)
def qdrant_leitura(pedido: Request, caminho: str = "", corpo: dict | None = Body(None)):
    """O Qdrant, só para consulta, com as mesmas rotas dele: o qdrant-client
    funciona apontado para cá. Entra com a chave de acesso do site, em `api-key`."""
    from fastapi.responses import Response
    auth.exigir_rag_ou_usuario(pedido, sb)
    try:
        status, dados = _vet().ler(pedido.method, caminho, corpo, dict(pedido.query_params))
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    except (RuntimeError, OSError) as e:
        raise HTTPException(502, f"Qdrant indisponível: {e}")
    return Response(dados, status_code=status, media_type="application/json")


@app.post("/api/vetorizacao/qdrant/chave", tags=["vetorização"])
def vet_chave_qdrant(pedido: Request):
    """Só admin: endereço e chave do Qdrant, que o notebook pede para gravar. Essa
    chave também apaga, então cada consulta fica no histórico."""
    from fastapi.responses import JSONResponse
    quem = auth.exigir_cargo(pedido, sb, "admin")
    acesso = _qdrant_ou_502(_vet().acesso_direto)
    registrar("chave_qdrant_vista", quem["email"], None, None,
              pedido.client.host if pedido.client else None)
    return JSONResponse(acesso, headers={"Cache-Control": "no-store"})


class NovaChave(BaseModel):
    nome: str                          # para quem é: aparece na lista e no histórico


@app.get("/api/rag/chaves", tags=["rag"])
def rag_chaves(pedido: Request):
    """As chaves de acesso que valem hoje. Nunca a chave inteira."""
    auth.exigir_cargo(pedido, sb, "admin")
    return redis_rag.listar_chaves()


@app.post("/api/rag/chaves", tags=["rag"])
def rag_criar_chave(nova: NovaChave, pedido: Request):
    """Gera uma chave de leitura. `chave` só aparece nesta resposta."""
    quem = auth.exigir_cargo(pedido, sb, "admin")
    try:
        c = redis_rag.criar_chave(nova.nome, quem["email"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    registrar("chave_rag_criada", quem["email"], None, {"nome": c["nome"], "final": c["final"]},
              pedido.client.host if pedido.client else None)
    return c


@app.delete("/api/rag/chaves/{id_}", tags=["rag"])
def rag_revogar_chave(id_: str, pedido: Request):
    quem = auth.exigir_cargo(pedido, sb, "admin")
    c = redis_rag.revogar_chave(id_)
    if not c:
        raise HTTPException(404, "essa chave não existe mais")
    registrar("chave_rag_revogada", quem["email"], None, {"nome": c["nome"], "final": c["final"]},
              pedido.client.host if pedido.client else None)
    return {"revogada": c["nome"]}


# ───────────────────────── figuras ─────────────────────────────────────────
from api import figuras as _fig  # noqa: E402


@app.get("/api/figuras", tags=["figuras"])
def figuras_listar(pedido: Request):
    """Todas as figuras extraídas, de qualquer documento, com o tipo lido da
    descrição do Chandra e a URL assinada do recorte."""
    quem = auth.exigir_usuario(pedido, sb)
    figs = _avf.anexar(_fig.listar(sb), _avf_lidas(), quem["cargo"] == "admin")
    urls = _signed_lote([f["figura"] for f in figs if f.get("figura")])
    return {"figuras": [{**f, "img_url": urls.get(f.get("figura"))} for f in figs],
            "tipos": _fig.contagem(figs), "documentos": len({f["pdf_id"] for f in figs}),
            "avaliadas": sum(1 for f in figs if (f.get("avaliacao") or {}).get("n"))}


class PedidoFiguras(BaseModel):
    q: str = ""
    subtipo: str = "todos"
    subtipos: list[str] = []          # seleção múltipla da tela; vazio = todos
    tipo: str = "todos"
    avaliacao: str = "todos"          # todos | avaliadas | sem | correta | parcial | incorreta


@app.post("/api/figuras/dataset", tags=["figuras"])
def figuras_dataset(ped: PedidoFiguras, pedido: Request):
    """Começa a montar o zip (imagens + figuras.csv + figuras.jsonl) com as
    figuras que passam nos filtros da tela. O site acompanha pela tarefa."""
    quem = auth.exigir_usuario(pedido, sb)
    if ped.avaliacao not in _fig.AVALIACOES:
        raise HTTPException(400, f"avaliacao deve ser um de {', '.join(_fig.AVALIACOES)}")
    figs = _avf.anexar(_fig.listar(sb), _avf_lidas(), quem["cargo"] == "admin")
    figs = _fig.filtrar(figs, ped.q, ped.subtipo, ped.tipo, ped.subtipos, ped.avaliacao)
    if not figs:
        raise HTTPException(400, "nenhuma figura com esses filtros")
    baixar = lambda caminho: sb.storage.from_(IMG_BUCKET).download(caminho)  # noqa: E731
    return _fig.iniciar_dataset(sb, baixar, figs, ped.model_dump(), quem.get("email") or "")


@app.get("/api/figuras/dataset/{tid}", tags=["figuras"])
def figuras_dataset_estado(tid: str, pedido: Request):
    auth.exigir_usuario(pedido, sb)
    t = _fig.tarefa(tid)
    if t is None:
        raise HTTPException(404, "tarefa não encontrada (o servidor reiniciou?)")
    return t


@app.get("/api/figuras/dataset/{tid}/zip", tags=["figuras"])
def figuras_dataset_zip(tid: str, pedido: Request):
    auth.exigir_usuario(pedido, sb)
    p = _fig.arquivo_da_tarefa(tid)
    if p is None:
        raise HTTPException(404, "o zip não está pronto ou expirou: gere de novo")
    nome = f"figuras_sb100_{datetime.now().strftime('%Y%m%d-%H%M')}.zip"
    return FileResponse(p, media_type="application/zip", filename=nome)


# ───────────────────────── análise de figuras ──────────────────────────────
# Cada pessoa avalia a descrição de uma figura por vez, vendo a página inteira
# do PDF; o painel com todas as avaliações e o nome de quem fez é só do admin.
# O cargo "avaliador" só entra nas rotas daqui marcadas com avaliador=True.
from api import avaliacao_figuras as _avf  # noqa: E402

_SEM_TABELA_AVF = "a tabela de avaliações não respondeu; tente de novo em instantes"


def _avf_todas() -> list[dict]:
    try:
        return _avf.todas(sb)
    except Exception:
        raise HTTPException(503, _SEM_TABELA_AVF)


def _avf_lidas() -> list[dict]:
    """Para a aba Figuras: sem a tabela (migração 008 não aplicada), sem avaliação."""
    try:
        return _avf.todas(sb)
    except Exception:
        return []


def _avf_id(pdf_id: str) -> None:
    try:
        UUID(pdf_id)
    except ValueError:
        raise HTTPException(404, f"'{pdf_id}' não é um id de documento")


def _avf_pagina(pdf_id: str, n: int) -> dict | None:
    try:
        r = (sb.table("page_images").select("page_number,image_file,width,height")
             .eq("pdf_id", pdf_id).eq("page_number", n).execute().data)
    except Exception:
        # schema sem as colunas de metadados por página
        r = (sb.table("page_images").select("page_number,image_file")
             .eq("pdf_id", pdf_id).eq("page_number", n).execute().data)
    if not r:
        return None
    p = r[0]
    return {"n": n, "img_url": _signed_lote([p["image_file"]]).get(p["image_file"]),
            "w": p.get("width"), "h": p.get("height")}


@app.get("/api/avaliacao-figuras/fila", tags=["análise de figuras"])
def avf_fila(pedido: Request):
    """As figuras na ordem de avaliar, com o que eu já disse de cada uma. Leve:
    sem descrição nem URL; cada figura vem inteira em /figura."""
    quem = auth.exigir_usuario(pedido, sb, avaliador=True)
    itens = _avf.fila(_fig.listar(sb), _avf_todas(), quem["id"])
    return {"figuras": itens, "total": len(itens),
            "minhas": sum(1 for x in itens if x["minha"]), "vereditos": _avf.VEREDITOS}


@app.get("/api/avaliacao-figuras/figura", tags=["análise de figuras"])
def avf_figura(pdf_id: str, bloco: str, pedido: Request):
    """Uma figura para avaliar: o recorte, a página do PDF onde ela está (com a
    caixa da figura), a legenda, a descrição e a minha avaliação, se houver."""
    quem = auth.exigir_usuario(pedido, sb, avaliador=True)
    _avf_id(pdf_id)
    f = _avf.achar(_fig.listar(sb), pdf_id, bloco)
    if not f:
        raise HTTPException(404, "figura não encontrada (o documento foi extraído de novo?)")
    total = sb.table("pdfs").select("total_pages").eq("id", pdf_id).execute().data
    try:
        minha = _avf.minha(sb, quem["id"], pdf_id, bloco)
    except Exception:
        minha = None                      # tabela ainda não criada: a tela avisa ao gravar
    return {**{k: f.get(k) for k in ("pdf_id", "bloco", "pagina", "tipo", "subtipo_rotulo", "titulo",
                                    "autores", "ano", "arquivo", "doi", "legenda", "descricao",
                                    "bbox", "editado")},
            "img_url": _signed_lote([f["figura"]]).get(f["figura"]) if f.get("figura") else None,
            "pagina_img": _avf_pagina(pdf_id, f["pagina"]),
            "total_paginas": total[0].get("total_pages") if total else None,
            "minha": minha}


@app.get("/api/avaliacao-figuras/pagina", tags=["análise de figuras"])
def avf_pagina(pdf_id: str, n: int, pedido: Request):
    """Outra página do mesmo PDF, para ler o contexto da figura (a legenda às
    vezes fica na página seguinte)."""
    auth.exigir_usuario(pedido, sb, avaliador=True)
    _avf_id(pdf_id)
    p = _avf_pagina(pdf_id, n)
    if not p:
        raise HTTPException(404, f"o documento não tem a página {n}")
    return p


class PedidoAvaliacaoFigura(BaseModel):
    pdf_id: str
    bloco: str
    veredito: str
    nota: int | None = None
    feedback: str = ""


@app.put("/api/avaliacao-figuras/minha", tags=["análise de figuras"])
def avf_gravar(p: PedidoAvaliacaoFigura, pedido: Request):
    """Grava a minha avaliação desta figura; se já havia uma, troca."""
    quem = auth.exigir_usuario(pedido, sb, avaliador=True)
    _avf_id(p.pdf_id)
    limitar(pedido, "edicao", f"avf-{p.pdf_id}-{p.bloco}")
    try:
        feedback = _avf.conferir(p.veredito, p.nota, p.feedback)
    except ValueError as e:
        raise HTTPException(422, str(e))
    f = _avf.achar(_fig.listar(sb), p.pdf_id, p.bloco)
    if not f:
        raise HTTPException(404, "figura não encontrada (o documento foi extraído de novo?)")
    try:
        return _avf.gravar(sb, quem, f, p.veredito, p.nota, feedback)
    except Exception:
        raise HTTPException(503, _SEM_TABELA_AVF)


@app.get("/api/avaliacao-figuras/pdf", tags=["análise de figuras"])
def avf_pdf(pdf_id: str, pedido: Request):
    """O PDF original, para quem avalia ler a figura no contexto. Só de documento
    com figura para avaliar: por aqui o avaliador não abre o resto do acervo."""
    auth.exigir_usuario(pedido, sb, avaliador=True)
    _avf_id(pdf_id)
    limitar(pedido, "leitura", pdf_id)
    if not any(f["pdf_id"] == pdf_id for f in _avf.avaliaveis(_fig.listar(sb))):
        raise HTTPException(404, "este documento não tem figura para avaliar")
    linha = sb.table("pdfs").select("pdf_file").eq("id", pdf_id).execute().data
    if not linha:
        raise HTTPException(404, "PDF não encontrado")
    try:
        res = sb.storage.from_("pdfs").create_signed_url(linha[0]["pdf_file"], URL_TTL)
    except Exception as e:
        raise HTTPException(404, f"o binário não está no bucket: {e}")
    return {"arquivo": linha[0]["pdf_file"],
            "url": armazenamento.publica(res.get("signedURL") or res.get("signedUrl"))}


@app.get("/api/avaliacao-figuras/todas", tags=["análise de figuras"])
def avf_todas(pedido: Request):
    """Painel do admin: todas as avaliações, com o nome de quem fez cada uma."""
    auth.exigir_cargo(pedido, sb, "admin")
    dados = _avf.painel(_avf_todas(), _fig.listar(sb))
    urls = _signed_lote(list({a["figura"] for a in dados["avaliacoes"] if a.get("figura")}))
    for a in dados["avaliacoes"]:
        a["img_url"] = urls.get(a["figura"]) if a.get("figura") else None
    return dados


@app.get("/api/curadoria/ultima", tags=["curadoria"])
def curadoria_ultima(pedido: Request):
    """Quando foi a última sincronização e o que ela achou."""
    auth.exigir_usuario(pedido, sb)
    try:
        r = (sb.table("audit_log").select("detalhe,criado_em,ator")
             .eq("evento", "metadados_sincronizados")
             .order("criado_em", desc=True).limit(1).execute().data)
    except Exception:
        return {"nunca": True}
    if not r:
        return {"nunca": True}
    return {"nunca": False, "quando": r[0]["criado_em"],
            "por": r[0].get("ator"), "resumo": r[0]["detalhe"] or {}}


@app.post("/api/curadoria/sincronizar", tags=["curadoria"])
def curadoria_sincronizar(pedido: Request, gravar: bool = True):
    """Consulta a API de curadoria e atualiza os metadados. Acionado pelo botão."""
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    limitar(pedido, "edicao", "curadoria")      # a API de fora nao aguenta laco
    try:
        from api import curadoria
        resumo = curadoria.sincronizar(sb, gravar=gravar)
    except Exception as e:
        raise HTTPException(502, f"não deu para falar com a API de curadoria: {e}")
    # o histórico guarda os números; as listas só interessam a quem clicou
    registrar("metadados_sincronizados", quem["email"], None,
              {k: v for k, v in resumo.items() if not isinstance(v, list)},
              pedido.client.host if pedido.client else None)
    return resumo


class NovoDaCuradoria(BaseModel):
    arquivo: str          # o documentUrl da curadoria


@app.post("/api/curadoria/registrar", tags=["curadoria"])
def curadoria_registrar(ped: NovoDaCuradoria, pedido: Request):
    """Cadastra um aprovado que faltava: o PDF vem da própria curadoria, e o
    documento entra como "a extrair". Quem clica não precisa ter o arquivo."""
    quem = auth.exigir_cargo(pedido, sb, "admin", "curador")
    limitar(pedido, "edicao", "curadoria-registrar")
    from api import curadoria
    try:
        r = curadoria.registrar_novo(sb, ped.arquivo)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(502, f"não deu para buscar na curadoria: {e}")
    registrar("pdf_ingerido", quem["email"], r["pdf_id"],
              {"origem": "curadoria", "arquivo": ped.arquivo, "paginas": r["paginas"]},
              pedido.client.host if pedido.client else None)
    return r


# ── equipe (login e cadastro interno) ────────────────────────────────────────
# Nao ha' auto-registro: quem entra e' quem ja' foi cadastrado por alguem de
# dentro. Ver api/auth.py.

class Credencial(BaseModel):
    email: str
    senha: str


class NovoIntegrante(BaseModel):
    email: str
    senha: str
    nome: str | None = None
    cargo: str = "curador"


def _exigir_banco() -> None:
    """Antes de abrir ou renovar a sessão. O token que renova vale uma vez só: se o
    banco falhasse depois de ele ser gasto, o cookie novo se perderia no erro e a
    pessoa cairia do login."""
    try:
        sb.table("profiles").select("id").limit(1).execute()
    except Exception as e:
        print(f"[aviso] banco fora na hora do login: {e}")
        raise HTTPException(503, "banco de dados indisponível; tente de novo em instantes")


def _abrir_sessao(r: dict, pedido: Request, resp: Response) -> dict:
    """Completa o usuário com o perfil e guarda no cookie o que renova a sessão: a
    página não recebe esse token."""
    auth.guardar_cookie(resp, pedido, r.pop("renovacao"))
    u = r["usuario"]
    perfil = sb.table("profiles").select("*").eq("id", u["id"]).execute().data
    u["nome"] = (perfil[0].get("name") if perfil else None) or (u["email"] or "").split("@")[0]
    u["cargo"] = (perfil[0].get("role") if perfil else None) or "leitor"
    return r


@app.post("/api/auth/login", tags=["equipe"])
def auth_login(cred: Credencial, pedido: Request, resp: Response):
    limitar(pedido, "edicao", "login")        # trava tentativa em laco
    _exigir_banco()
    r = _abrir_sessao(auth.entrar(cred.email, cred.senha), pedido, resp)
    registrar("login", r["usuario"]["nome"], None, {"email": cred.email},
              pedido.client.host if pedido.client else None)
    return r


@app.post("/api/auth/renovar", tags=["equipe"])
def auth_renovar(pedido: Request, resp: Response):
    """Mais uma hora de sessão, pelo cookie do login. É o que mantém a pessoa
    dentro depois de um F5 e quando o token vence."""
    limitar(pedido, "sessao", "renovar")
    if pedido.cookies.get(auth.COOKIE):       # sem cookie não há o que gastar: segue para o 401
        _exigir_banco()
    return _abrir_sessao(auth.renovar(pedido), pedido, resp)


@app.post("/api/auth/sair", tags=["equipe"])
def auth_sair(pedido: Request, resp: Response):
    """Encerra a sessão aqui e no Supabase. Sai mesmo que o Supabase não responda."""
    limitar(pedido, "sessao", "sair")
    auth.apagar_cookie(resp)
    try:
        auth.encerrar(pedido)
    except HTTPException:
        pass
    return {"saiu": True}


@app.get("/api/auth/eu", tags=["equipe"])
def auth_eu(pedido: Request):
    """Quem sou eu. O front usa para saber se a sessao ainda vale."""
    u = auth.usuario_do(pedido, sb)
    return {"autenticado": bool(u), "usuario": u}


@app.get("/api/equipe", tags=["equipe"])
def equipe_listar(pedido: Request):
    auth.exigir_usuario(pedido, sb)
    perfis = sb.table("profiles").select("*").execute().data
    return sorted(perfis, key=lambda p: (p.get("role") or "", p.get("name") or ""))


@app.post("/api/equipe", tags=["equipe"])
def equipe_criar(novo: NovoIntegrante, pedido: Request):
    """Cadastra um integrante. So' admin — e nunca por auto-registro."""
    quem = auth.exigir_cargo(pedido, sb, "admin")
    limitar(pedido, "edicao", "equipe")
    if novo.cargo not in auth.CARGOS:
        raise HTTPException(400, f"cargo deve ser um de {', '.join(auth.CARGOS)}")
    if len(novo.senha or "") < 8:
        raise HTTPException(400, "a senha precisa de pelo menos 8 caracteres")
    try:
        criado = sb.auth.admin.create_user({
            "email": novo.email, "password": novo.senha, "email_confirm": True})
    except Exception as e:
        raise HTTPException(400, f"não deu para criar: {str(e)[:160]}")
    uid = criado.user.id
    try:
        sb.table("profiles").upsert({"id": uid,
                                     "name": novo.nome or novo.email.split("@")[0],
                                     "role": novo.cargo}).execute()
    except Exception as e:
        # a conta e o cargo ficam em bancos diferentes: uma conta sem cargo entraria
        # como leitor, seja qual for o cargo pedido. Desfaz a conta
        print(f"[aviso] cargo de {uid} não gravado: {e}")
        try:
            sb.auth.admin.delete_user(uid)
        except Exception as e2:
            raise HTTPException(503, "o banco não gravou o cargo e a conta ficou no serviço de "
                                     f"contas; apague-a antes de tentar de novo: {str(e2)[:120]}")
        raise HTTPException(503, "o banco não gravou o cargo; o cadastro foi desfeito, tente de novo")
    registrar("integrante_cadastrado", quem["nome"], uid,
              {"email": novo.email, "cargo": novo.cargo},
              pedido.client.host if pedido.client else None)
    return {"id": uid, "email": novo.email,
            "nome": novo.nome or novo.email.split("@")[0], "cargo": novo.cargo,
            "criado_por": quem["nome"]}


class EdicaoIntegrante(BaseModel):
    nome: str | None = None
    cargo: str | None = None
    senha: str | None = None          # opcional: redefine a senha


def _admins_restantes(excluindo: str | None = None) -> int:
    perfis = sb.table("profiles").select("id,role").eq("role", "admin").execute().data
    return len([p for p in perfis if p["id"] != excluindo])


@app.patch("/api/equipe/{uid}", tags=["equipe"])
def equipe_editar(uid: str, mudanca: EdicaoIntegrante, pedido: Request):
    """Altera nome, cargo ou senha de um integrante. Só admin."""
    quem = auth.exigir_cargo(pedido, sb, "admin")
    limitar(pedido, "edicao", "equipe")

    atual = sb.table("profiles").select("*").eq("id", uid).execute().data
    if not atual:
        raise HTTPException(404, "integrante não encontrado")
    atual = atual[0]

    if mudanca.cargo is not None:
        if mudanca.cargo not in auth.CARGOS:
            raise HTTPException(400, f"cargo deve ser um de {', '.join(auth.CARGOS)}")
        # rebaixar o ultimo admin deixaria o sistema sem quem cadastra ou remove
        if atual.get("role") == "admin" and mudanca.cargo != "admin" \
                and _admins_restantes(excluindo=uid) == 0:
            raise HTTPException(409, "este é o último administrador; promova outro antes")

    if mudanca.senha is not None:
        if len(mudanca.senha) < 8:
            raise HTTPException(400, "a senha precisa de pelo menos 8 caracteres")
        try:
            sb.auth.admin.update_user_by_id(uid, {"password": mudanca.senha})
        except Exception as e:
            raise HTTPException(400, f"não deu para trocar a senha: {str(e)[:140]}")

    campos = {}
    if mudanca.nome is not None:
        campos["name"] = mudanca.nome.strip() or atual.get("name")
    if mudanca.cargo is not None:
        campos["role"] = mudanca.cargo
    if campos:
        sb.table("profiles").update(campos).eq("id", uid).execute()

    registrar("integrante_alterado", quem["nome"], uid,
              {"campos": sorted(set(list(campos) + (["senha"] if mudanca.senha else []))),
               "de": {"name": atual.get("name"), "role": atual.get("role")}},
              pedido.client.host if pedido.client else None)
    novo = sb.table("profiles").select("*").eq("id", uid).execute().data
    return novo[0] if novo else {}


@app.delete("/api/equipe/{uid}", tags=["equipe"])
def equipe_remover(uid: str, pedido: Request):
    """Remove um integrante. Só admin, e com duas travas.

    Não deixa remover a si mesmo nem o último administrador: nos dois casos
    ninguém mais conseguiria cadastrar ou remover ninguém, e a recuperação
    exigiria mexer no painel do Supabase.
    """
    quem = auth.exigir_cargo(pedido, sb, "admin")
    limitar(pedido, "edicao", "equipe")

    if uid == quem["id"]:
        raise HTTPException(409, "você não pode remover a si mesmo")
    alvo = sb.table("profiles").select("*").eq("id", uid).execute().data
    if not alvo:
        raise HTTPException(404, "integrante não encontrado")
    alvo = alvo[0]
    if alvo.get("role") == "admin" and _admins_restantes(excluindo=uid) == 0:
        raise HTTPException(409, "este é o último administrador; promova outro antes")

    # o perfil sai ANTES do usuário do Auth: profiles.id referencia auth.users, e
    # apagar o Auth primeiro devolve "Database error deleting user" por violar a
    # chave estrangeira
    sb.table("profiles").delete().eq("id", uid).execute()
    try:
        sb.auth.admin.delete_user(uid)
    except Exception as e:
        # o perfil já saiu: a pessoa perde o acesso ao site de qualquer forma,
        # mas a credencial fica órfã no Auth e precisa ser limpa no painel
        raise HTTPException(500, f"perfil removido, mas a credencial ficou no Auth: {str(e)[:120]}")
    registrar("integrante_removido", quem["nome"], uid,
              {"nome": alvo.get("name"), "cargo": alvo.get("role")},
              pedido.client.host if pedido.client else None)
    return {"removido": True, "nome": alvo.get("name")}


class MinhaConta(BaseModel):
    nome: str | None = None
    email: str | None = None
    senha_nova: str | None = None
    senha_atual: str | None = None      # exigida para trocar e-mail ou senha


@app.patch("/api/auth/eu", tags=["equipe"])
def auth_editar_eu(dados: MinhaConta, pedido: Request):
    """Cada um edita a propria conta.

    Trocar e-mail ou senha exige a senha ATUAL. E' o padrao de qualquer serviço
    sério: sem isso, um computador deixado aberto vira sequestro de conta.
    Trocar so' o nome nao exige, porque nao muda quem pode entrar.
    """
    eu = auth.exigir_usuario(pedido, sb, avaliador=True)
    limitar(pedido, "edicao", "conta")

    sensivel = bool(dados.email or dados.senha_nova)
    if sensivel:
        if not dados.senha_atual:
            raise HTTPException(400, "informe a senha atual para alterar e-mail ou senha")
        try:
            auth.entrar(eu["email"], dados.senha_atual)     # reautentica
        except HTTPException:
            raise HTTPException(403, "a senha atual está incorreta")

    mudou = []
    if dados.senha_nova:
        if len(dados.senha_nova) < 8:
            raise HTTPException(400, "a nova senha precisa de pelo menos 8 caracteres")
        if dados.senha_nova == dados.senha_atual:
            raise HTTPException(400, "a nova senha é igual à atual")
        try:
            sb.auth.admin.update_user_by_id(eu["id"], {"password": dados.senha_nova})
        except Exception as e:
            raise HTTPException(400, f"não deu para trocar a senha: {str(e)[:140]}")
        mudou.append("senha")

    if dados.email and dados.email.strip().lower() != (eu["email"] or "").lower():
        try:
            sb.auth.admin.update_user_by_id(
                eu["id"], {"email": dados.email.strip(), "email_confirm": True})
        except Exception as e:
            raise HTTPException(400, f"não deu para trocar o e-mail: {str(e)[:140]}")
        mudou.append("e-mail")

    if dados.nome is not None and dados.nome.strip():
        sb.table("profiles").update({"name": dados.nome.strip()}).eq("id", eu["id"]).execute()
        mudou.append("nome")

    if not mudou:
        raise HTTPException(400, "nada para alterar")

    registrar("conta_alterada", eu["nome"], eu["id"], {"campos": mudou},
              pedido.client.host if pedido.client else None)
    perfil = sb.table("profiles").select("*").eq("id", eu["id"]).execute().data
    novo_email = dados.email.strip() if "e-mail" in mudou else eu["email"]
    return {"alterado": mudou,
            "usuario": {"id": eu["id"], "email": novo_email,
                        "nome": (perfil[0].get("name") if perfil else eu["nome"]),
                        "cargo": (perfil[0].get("role") if perfil else eu["cargo"])},
            # trocar senha ou e-mail invalida a sessao no Supabase
            "refazer_login": "senha" in mudou or "e-mail" in mudou}


@app.get("/api/health/vivo", tags=["infra"])
def health_vivo():
    """O processo está de pé. Não fala com o Supabase — de propósito.

    É esta que o HEALTHCHECK do contêiner usa. Se ela dependesse do Supabase,
    uma indisponibilidade lá marcaria a API como doente, o `depends_on:
    service_healthy` nunca fecharia e o caddy não subiria: o site inteiro fora
    do ar porque o banco piscou. Estar vivo e ter tudo de que precisa são
    perguntas diferentes, e só a primeira decide reiniciar contêiner.
    """
    return {"vivo": True}


@app.get("/api/health", tags=["infra"])
def health():
    """Sonda completa: a API responde E o banco e o Supabase estão acessíveis."""
    try:
        sb.table("pdfs").select("id").limit(1).execute()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"banco indisponível: {e}")
    onde = banco.em_uso()
    if onde == "mysql":
        # as contas e os arquivos continuam no Supabase: sem ele ninguém entra
        try:
            auth.supabase_vivo()
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"Supabase indisponível: {e}")
    return {"status": "ok", "banco": onde, "supabase": "ok",
            # "local" depois da mudança para o servidor (docs/supabase-local.md)
            "supabase_onde": armazenamento.onde(),
            # visível de fora de propósito: enquanto WORKER_TOKEN não estiver
            # definido, /api/fila e o heartbeat aceitam qualquer um
            "worker_protegido": bool(auth.WORKER_TOKEN),
            # fora não derruba o site: só a vetorização com pai e filho para
            "redis": redis_rag.vivo()}


@app.get("/api/documentacao/{aba}", tags=["infra"])
def documentacao(aba: str, pedido: Request):
    """Só admin: o texto das abas APIs e Banco de dados. Vem por aqui, e não
    dentro do index.html, porque a página abre sem login."""
    auth.exigir_cargo(pedido, sb, "admin")
    if aba not in ("apis", "banco"):
        raise HTTPException(404, "aba não encontrada")
    arq = ROOT / "api" / "documentacao" / f"{aba}.json"
    if not arq.is_file():               # a pasta não vai para o git, que é público
        raise HTTPException(503, "o texto desta aba ainda não foi copiado para o servidor "
                                 f"(api/documentacao/{aba}.json)")
    return FileResponse(arq, media_type="application/json",
                        headers={"Cache-Control": "no-store"})


# ── front (SPA) ──────────────────────────────────────────────────────────────
@app.get("/", include_in_schema=False)
def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/img/{nome}", include_in_schema=False)
def imagem(nome: str):
    """Logos e ícone, de front/img. Só nome simples de imagem: nada de subir pasta."""
    arq = WEB_DIR / "img" / nome
    if "/" in nome or "\\" in nome or arq.suffix.lower() not in (".png", ".svg", ".ico") or not arq.is_file():
        raise HTTPException(404, "imagem não encontrada")
    return FileResponse(arq, headers={"Cache-Control": "public, max-age=86400"})


# o `/data` estático saiu junto com front/data: era a demo local de antes do
# Supabase, e o front não referenciava nada de lá desde que passou a ler da API
