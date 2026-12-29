# -*- coding: utf-8 -*-
"""Redis do site: os pais (seções dos artigos) e as imagens, para o RAG.

Duas coisas com regras diferentes moram no mesmo Redis:

    pais      o Redis é a casa deles. Gravados quando o site monta o pacote, antes
              de existir qualquer filho no Qdrant. Nunca vencem nem são
              descartados por falta de memória
    imagens   só uma cópia rápida do bucket `images` do Supabase, que continua
              sendo a origem. Se a memória apertar, saem as menos usadas
              (volatile-lru), e a próxima leitura busca no bucket de novo

Chaves:

    pai:<parentchunk_id>               JSON do pai (chunker.gerar_pais + id, colecao, pdf_id)
    pais:<colecao>:<pdf_id>    zset dos parentchunk_id do documento; a nota é quando foi gravado
    img:<caminho no bucket>    hash: b (os bytes), ct (tipo), etag (a do bucket)
    pag:<pdf_id>:<n>           caminho no bucket da imagem da página n
    ragchaves                  hash: sha256 da chave de acesso -> para quem, quem criou
    ragchaves:uso              hash: sha256 -> quando foi usada pela última vez

O `volatile-lru` só descarta chave com prazo. Por isso imagem tem prazo e pai não
tem: é o prazo que diz ao Redis o que pode sair.

O Redis fica na rede interna do compose, sem porta publicada. Quem está fora (o
agente, no Colab) lê pelas rotas /api/rag/*, com uma chave gerada na aba Vetorização.

Sem REDIS_URL o site funciona como antes: imagem vem do bucket, e só as coleções
com pai e filho recusam pacote.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

BUCKET = "images"
PASTAS = ("pages", "figuras")
PRAZO_IMAGEM = 90 * 86400            # renovado a cada leitura
# pai sem filho só é podado depois disto: pode ser de um pacote que ainda está na GPU
CARENCIA_PAI = 7 * 86400
MAX_PAIS_POR_PEDIDO = 200

_CAMINHO = re.compile(r"^[^/\\]+/(pages|figuras)/[^/\\]+\.(jpe?g|png)$", re.I)
_ID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


class RedisFora(Exception):
    """O Redis não está configurado ou não respondeu. A API devolve 503."""


_cliente = None
_trava = threading.Lock()


def configurado() -> bool:
    return bool(os.environ.get("REDIS_URL", "").strip())


def _r():
    global _cliente
    if _cliente is None:
        if not configurado():
            raise RedisFora("o Redis não está configurado (REDIS_URL)")
        try:
            import redis
        except ImportError:
            raise RedisFora("falta o pacote redis (requirements.txt)")
        with _trava:
            if _cliente is None:
                _cliente = redis.Redis.from_url(
                    os.environ["REDIS_URL"].strip(), socket_timeout=10,
                    socket_connect_timeout=2, health_check_interval=30)
    return _cliente


def _protegido(f):
    """Erro do Redis vira RedisFora: quem chama não precisa conhecer a biblioteca."""
    import functools

    @functools.wraps(f)
    def g(*a, **k):
        try:
            return f(*a, **k)
        except RedisFora:
            raise
        except Exception as e:
            if type(e).__module__.split(".")[0] == "redis":
                raise RedisFora(f"o Redis não respondeu: {e}") from e
            raise
    return g


def _glob(t: str) -> str:
    return re.sub(r"([\[\]*?\\])", r"\\\1", t)


# ─────────────────────────────── pais ───────────────────────────────────────

@_protegido
def gravar_pais(colecao: str, pdf_id: str, pais: list[dict]) -> int:
    """Tudo ou nada: ou o documento fica com todos os pais, ou com nenhum novo."""
    if not pais:
        return 0
    agora = time.time()
    with _r().pipeline(transaction=True) as p:
        for x in pais:
            p.set(f"pai:{x['id']}", json.dumps(x, ensure_ascii=False).encode("utf-8", "replace"))
        p.zadd(f"pais:{colecao}:{pdf_id}", {x["id"]: agora for x in pais})
        p.execute()
    return len(pais)


@_protegido
def ler_pais(ids: list[str]) -> dict[str, dict | None]:
    """id -> pai, ou None para o que não existe."""
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    return {i: (json.loads(v) if v else None)
            for i, v in zip(ids, _r().mget([f"pai:{i}" for i in ids]))}


@_protegido
def faltando(ids) -> set[str]:
    """Dos ids pedidos, os que não têm pai no Redis."""
    ids = sorted(set(ids))
    with _r().pipeline(transaction=False) as p:
        for i in ids:
            p.exists(f"pai:{i}")
        return {i for i, tem in zip(ids, p.execute()) if not tem}


@_protegido
def podar_pais(colecao: str, pdf_id: str, usados: set[str]) -> int:
    """Apaga os pais que nenhum filho usa (texto corrigido e vetorizado de novo).
    Os recentes ficam: podem ser de um pacote que ainda não voltou da GPU."""
    ch = f"pais:{colecao}:{pdf_id}"
    limite = time.time() - CARENCIA_PAI
    velhos = [i.decode() for i, quando in _r().zrange(ch, 0, -1, withscores=True)
              if i.decode() not in usados and quando < limite]
    if velhos:
        with _r().pipeline(transaction=True) as p:
            p.unlink(*[f"pai:{i}" for i in velhos])
            p.zrem(ch, *velhos)
            p.execute()
    return len(velhos)


@_protegido
def apagar_pais(colecao: str | None = None, pdf_id: str | None = None) -> int:
    """Os pais de uma coleção, de um documento, ou de um documento numa coleção."""
    if not colecao and not pdf_id:
        raise ValueError("diga a coleção ou o documento")
    n = 0
    padrao = f"pais:{_glob(colecao) if colecao else '*'}:{_glob(pdf_id) if pdf_id else '*'}"
    for ch in list(_r().scan_iter(match=padrao, count=1000)):
        ids = [i.decode() for i in _r().zrange(ch, 0, -1)]
        with _r().pipeline(transaction=True) as p:
            for i in range(0, len(ids), 500):
                p.unlink(*[f"pai:{x}" for x in ids[i:i + 500]])
            p.unlink(ch)
            p.execute()
        n += len(ids)
    return n


@_protegido
def documentos_com_pais() -> list[tuple[str, str, int]]:
    """(coleção, pdf_id, quantos) de tudo que tem pai gravado."""
    fora = []
    for ch in _r().scan_iter(match="pais:*", count=1000):
        _, col, pid = ch.decode().split(":", 2)
        fora.append((col, pid, _r().zcard(ch)))
    return sorted(fora)


# ────────────────────────────── imagens ─────────────────────────────────────

def caminho_valido(caminho: str) -> bool:
    return bool(_CAMINHO.match(caminho or "")) and not caminho.startswith(".")


def _tipo(caminho: str) -> str:
    return "image/png" if caminho.lower().endswith(".png") else "image/jpeg"


@_protegido
def guardar_imagem(caminho: str, dados: bytes, etag: str = "") -> None:
    with _r().pipeline(transaction=True) as p:
        p.hset(f"img:{caminho}", mapping={"b": dados, "ct": _tipo(caminho), "etag": etag})
        p.expire(f"img:{caminho}", PRAZO_IMAGEM)
        p.execute()


@_protegido
def _do_redis(caminho: str) -> bytes | None:
    with _r().pipeline(transaction=False) as p:
        p.hget(f"img:{caminho}", "b")
        p.expire(f"img:{caminho}", PRAZO_IMAGEM)
        return p.execute()[0]


def imagem(caminho: str, baixar) -> tuple[bytes, str, bool]:
    """(bytes, tipo, veio do Redis). `baixar(caminho)` busca no bucket quando a
    imagem não está aqui, e ela fica guardada para a próxima. Com o Redis fora do
    ar, devolve a do bucket do mesmo jeito: só fica mais lento."""
    if not caminho_valido(caminho):
        raise ValueError("caminho de imagem fora do formato <documento>/pages|figuras/<arquivo>")
    try:
        dados = _do_redis(caminho)
        if dados:
            return dados, _tipo(caminho), True
    except RedisFora:
        pass
    dados = baixar(caminho)
    try:
        guardar_imagem(caminho, dados)
    except RedisFora:
        pass
    return dados, _tipo(caminho), False


def caminho_da_pagina(sb, pdf_id: str, n: int) -> str | None:
    """Onde está a imagem da página, sem perguntar ao banco toda vez."""
    ch = f"pag:{pdf_id}:{int(n)}"
    try:
        v = _protegido(lambda: _r().get(ch))()
        if v:
            return v.decode()
    except RedisFora:
        pass
    r = (sb.table("page_images").select("image_file").eq("pdf_id", pdf_id)
         .eq("page_number", int(n)).limit(1).execute().data)
    if not r or not r[0].get("image_file"):
        return None
    try:
        _protegido(lambda: _r().set(ch, r[0]["image_file"], ex=PRAZO_IMAGEM))()
    except RedisFora:
        pass
    return r[0]["image_file"]


@_protegido
def esquecer_imagens(slug: str, pdf_id: str | None = None) -> int:
    """Tira do Redis as imagens de um documento (removido ou extraído de novo)."""
    ch = list(_r().scan_iter(match=f"img:{_glob(slug)}/*", count=1000))
    if pdf_id:
        ch += list(_r().scan_iter(match=f"pag:{_glob(pdf_id)}:*", count=1000))
    for i in range(0, len(ch), 500):
        _r().unlink(*ch[i:i + 500])
    return len(ch)


def no_bucket(sb, slug: str) -> dict[str, dict]:
    """caminho -> {etag, bytes} de todas as imagens do documento no bucket."""
    fora, st = {}, sb.storage.from_(BUCKET)
    for pasta in PASTAS:
        inicio = 0
        while True:
            lote = st.list(f"{slug}/{pasta}", {"limit": 1000, "offset": inicio})
            for x in lote:
                m = x.get("metadata") or {}
                c = f"{slug}/{pasta}/{x.get('name')}"
                if x.get("id") and caminho_valido(c):
                    fora[c] = {"etag": str(m.get("eTag") or ""), "bytes": int(m.get("size") or 0)}
            if len(lote) < 1000:
                break
            inicio += 1000
    return fora


def carregar_imagens(sb, slug: str, existentes: dict[str, dict] | None = None) -> dict:
    """Deixa o Redis igual ao bucket para um documento: baixa só o que falta ou
    mudou (pela etag) e tira o que não existe mais."""
    la = no_bucket(sb, slug) if existentes is None else existentes

    @_protegido
    def tags() -> dict[str, str]:
        ch = list(_r().scan_iter(match=f"img:{_glob(slug)}/*", count=1000))
        with _r().pipeline(transaction=False) as p:
            for c in ch:
                p.hget(c, "etag")
            return {c.decode()[4:]: (v or b"").decode() for c, v in zip(ch, p.execute())}

    aqui = tags()
    sobra = [c for c in aqui if c not in la]
    if sobra:
        _protegido(lambda: _r().unlink(*[f"img:{c}" for c in sobra]))()
    buscar = [c for c, m in la.items() if not m["etag"] or aqui.get(c) != m["etag"]]
    st = sb.storage.from_(BUCKET)

    def uma(c: str) -> int | str:
        for vez in range(3):
            try:
                dados = st.download(c)
                break
            except Exception as e:
                if vez == 2:
                    return f"{c}: {e}"
                time.sleep(1 + vez)
        guardar_imagem(c, dados, la[c]["etag"])
        return len(dados)

    with ThreadPoolExecutor(6) as ex:
        r = list(ex.map(uma, buscar))
    return {"no_bucket": len(la), "baixadas": sum(isinstance(x, int) for x in r),
            "ja_estavam": len(la) - len(buscar), "retiradas": len(sobra),
            "bytes": sum(x for x in r if isinstance(x, int)),
            "falhas": [x for x in r if isinstance(x, str)]}


def documento_mudou(sb, slug: str, pdf_id: str | None = None) -> None:
    """Depois de gravar uma extração: some com as imagens antigas e carrega as
    novas em segundo plano. Nunca atrapalha a gravação, que já terminou."""
    if not configurado():
        return
    try:
        esquecer_imagens(slug, pdf_id)
    except RedisFora as e:
        print(f"[redis] {slug}: {e}. As imagens antigas podem seguir lá; rode "
              "scripts/carregar_redis.py imagens")
        return

    def correr():
        try:
            r = carregar_imagens(sb, slug)
            if r["falhas"]:
                print(f"[redis] {slug}: {len(r['falhas'])} imagem(ns) não carregada(s)")
        except Exception as e:
            print(f"[redis] {slug}: {e}")
    threading.Thread(target=correr, daemon=True).start()


# ─────────────────────── chaves de acesso à leitura ─────────────────────────
# Uma por pessoa ou sistema, para poder revogar uma sem derrubar as outras. Aqui
# só fica o sha256: a chave inteira aparece uma vez, na tela de quem gerou.

MAX_CHAVES = 50


def _sha(chave: str) -> str:
    return hashlib.sha256(chave.encode("utf-8", "replace")).hexdigest()


@_protegido
def criar_chave(nome: str, quem: str) -> dict:
    nome = " ".join((nome or "").split())
    if not 3 <= len(nome) <= 80:
        raise ValueError("diga para quem é a chave (3 a 80 caracteres)")
    if _r().hlen("ragchaves") >= MAX_CHAVES:
        raise ValueError(f"já há {MAX_CHAVES} chaves: revogue as que não são mais usadas")
    chave = "sb100_" + secrets.token_urlsafe(32)
    h = _sha(chave)
    info = {"nome": nome, "criada_por": quem, "final": chave[-4:],
            "criada_em": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _r().hset("ragchaves", h, json.dumps(info, ensure_ascii=False))
    return {"id": h[:16], "chave": chave, **info}


@_protegido
def chave_valida(chave: str) -> bool:
    h = _sha(chave)
    if not _r().hexists("ragchaves", h):
        return False
    _r().hset("ragchaves:uso", h, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return True


@_protegido
def listar_chaves() -> list[dict]:
    uso = _r().hgetall("ragchaves:uso")
    fora = [{"id": h.decode()[:16], **json.loads(v),
             "ultimo_uso": uso[h].decode() if h in uso else None}
            for h, v in _r().hgetall("ragchaves").items()]
    return sorted(fora, key=lambda c: c["criada_em"], reverse=True)


@_protegido
def revogar_chave(id_: str) -> dict | None:
    """Para de valer no pedido seguinte. Devolve de quem era, ou None."""
    for h, v in _r().hgetall("ragchaves").items():
        if len(id_) == 16 and h.decode().startswith(id_):
            _r().hdel("ragchaves", h)
            _r().hdel("ragchaves:uso", h)
            return json.loads(v)
    return None


# ────────────────────────────── situação ────────────────────────────────────

def vivo() -> str:
    """ok, fora ou desligado. Para o /api/health: não levanta erro."""
    if not configurado():
        return "desligado"
    try:
        return "ok" if _protegido(lambda: _r().ping())() else "fora"
    except RedisFora:
        return "fora"


@_protegido
def situacao() -> dict:
    i = _r().info()
    n = {"pai": 0, "pais": 0, "img": 0, "pag": 0}
    exemplo = {}                 # chaves que existem mesmo, para a tela testar e mostrar
    for ch in _r().scan_iter(count=2000):
        k, _, resto = ch.decode(errors="replace").partition(":")
        if k in n:
            n[k] += 1
        if k == "img" and "/figuras/" in resto:
            exemplo.setdefault("imagem", resto)
        elif k == "pai" and "parentchunk_id" not in exemplo:
            x = json.loads(_r().get(ch) or b"{}")
            if x.get("paginas"):
                exemplo |= {"parentchunk_id": resto, "pdf_id": x["pdf_id"], "pagina": x["paginas"][0]}
    return {"exemplo": exemplo,
            "pais": n["pai"], "documentos_com_pais": n["pais"], "imagens": n["img"],
            "memoria_mb": round(i.get("used_memory", 0) / 2**20, 1),
            "memoria_maxima_mb": round(i.get("maxmemory", 0) / 2**20, 1),
            "politica": i.get("maxmemory_policy"), "descartadas": i.get("evicted_keys", 0)}
