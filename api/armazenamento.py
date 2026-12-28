"""
Ponte entre quem está fora do servidor e o Storage do Supabase local.

Com o Supabase Cloud, a URL assinada de uma imagem apontava para o domínio do
Supabase, que o navegador e o Colab alcançam. Com o Supabase no servidor, ela
nasce apontando para `http://supabase:8000`, um nome que só existe na rede
interna do compose. Duas peças resolvem isso sem abrir porta nova:

1. `publica()` troca o começo da URL pelo endereço público do site
   (`SUPABASE_URL_PUBLICA`), mantendo caminho e token.
2. As rotas daqui recebem esse pedido no site e repassam ao Storage interno.
   Só os dois caminhos assinados passam: baixar (`object/sign`) e subir
   (`object/upload/sign`). Quem decide se pode é o próprio Storage, pelo token
   que vai na URL: sem token válido para aquele arquivo, ele recusa.

Sem `SUPABASE_URL_PUBLICA` (o Supabase ainda na nuvem), nada disto atua:
`publica()` devolve a URL como veio e as rotas respondem 404.
"""
from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

INTERNA = os.environ.get("SUPABASE_URL", "").rstrip("/")
PUBLICA = os.environ.get("SUPABASE_URL_PUBLICA", "").rstrip("/")
BUCKETS = {"images", "pdfs"}
LIMITE_ENVIO = 100 * 2**20          # o Cloudflare corta em 100 MB de qualquer jeito

_BAIXAR = "/storage/v1/object/sign/"
_SUBIR = "/storage/v1/object/upload/sign/"
_PASSA_PEDIDO = ("range", "if-range", "if-none-match", "if-modified-since")
# content-encoding junto: o corpo vai cru (aiter_raw), e se o Storage
# comprimir mesmo pedindo identity, o navegador precisa saber
_PASSA_RESPOSTA = ("content-type", "content-length", "content-encoding", "content-range",
                   "accept-ranges", "etag", "last-modified", "cache-control", "content-disposition")

router = APIRouter(include_in_schema=False)
_cli: httpx.AsyncClient | None = None


def onde() -> str:
    """"nuvem" ou "local", para o /api/health contar de onde o site lê."""
    host = (urlsplit(INTERNA).hostname or "").lower()
    return "nuvem" if host.endswith(".supabase.co") else "local"


def publica(url: str | None) -> str | None:
    """URL assinada do Storage interno -> a mesma URL pelo endereço do site."""
    if not url or not PUBLICA or not INTERNA:
        return url
    u, base = urlsplit(url), urlsplit(INTERNA)
    if (u.scheme, u.netloc) != (base.scheme, base.netloc) or not u.path.startswith("/storage/v1/"):
        return url
    return PUBLICA + u.path + (f"?{u.query}" if u.query else "")


def _cliente() -> httpx.AsyncClient:
    global _cli
    if _cli is None:
        _cli = httpx.AsyncClient(base_url=INTERNA, follow_redirects=False,
                                 timeout=httpx.Timeout(60, read=180))
    return _cli


def _alvo(pedido: Request, prefixo: str) -> str:
    """Caminho e consulta exatamente como chegaram, depois de conferidos.

    Repassa o caminho CRU, sem decodificar e codificar de novo: o token do
    Storage foi assinado sobre o nome do arquivo, e recodificar `+`, `,` ou `(`
    de outro jeito faria a assinatura não bater."""
    if not PUBLICA:
        raise HTTPException(404, "Not Found")
    bruto = (pedido.scope.get("raw_path") or pedido.url.path.encode()).decode("latin-1")
    if not bruto.startswith(prefixo):
        raise HTTPException(404, "Not Found")
    resto = bruto[len(prefixo):]
    if any(x in resto.lower() for x in ("%2f", "%5c", "%00", "%2e")):
        raise HTTPException(400, "caminho inválido")
    partes = unquote(resto).split("/")
    if (len(partes) < 2 or partes[0] not in BUCKETS
            or any(p in ("", ".", "..") or "\\" in p or "\x00" in p for p in partes)):
        raise HTTPException(400, "caminho inválido")
    consulta = pedido.scope.get("query_string", b"").decode("latin-1")
    if "token=" not in consulta:
        raise HTTPException(400, "falta o token da URL assinada")
    return f"{bruto}?{consulta}"


@router.api_route(_BAIXAR + "{resto:path}", methods=["GET", "HEAD"])
async def baixar_assinado(resto: str, pedido: Request):
    alvo = _alvo(pedido, _BAIXAR)
    cab = {k: pedido.headers[k] for k in _PASSA_PEDIDO if k in pedido.headers}
    cab["accept-encoding"] = "identity"     # repassa os bytes como estão
    cli = _cliente()
    try:
        r = await cli.send(cli.build_request(pedido.method, alvo, headers=cab), stream=True)
    except httpx.HTTPError:
        raise HTTPException(502, "o armazenamento não respondeu")
    cab_resp = {k: r.headers[k] for k in _PASSA_RESPOSTA if k in r.headers}
    if pedido.method == "HEAD":
        await r.aclose()
        return Response(status_code=r.status_code, headers=cab_resp)
    return StreamingResponse(r.aiter_raw(), status_code=r.status_code, headers=cab_resp,
                             background=BackgroundTask(r.aclose))


@router.put(_SUBIR + "{resto:path}")
async def subir_assinado(resto: str, pedido: Request):
    alvo = _alvo(pedido, _SUBIR)
    tam = pedido.headers.get("content-length")
    if tam is not None and (not tam.isdigit() or int(tam) > LIMITE_ENVIO):
        raise HTTPException(413, f"arquivo acima de {LIMITE_ENVIO // 2**20} MB")
    cab = {k: pedido.headers[k] for k in ("content-type", "content-length", "x-upsert",
                                          "cache-control") if k in pedido.headers}
    try:
        r = await _cliente().request("PUT", alvo, headers=cab, content=pedido.stream())
    except httpx.HTTPError:
        raise HTTPException(502, "o armazenamento não respondeu")
    return Response(r.content, status_code=r.status_code,
                    media_type=r.headers.get("content-type"))
