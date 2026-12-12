"""
Carrega e confere o Redis do site: imagens do bucket e pais da vetorização.

No servidor, em ~/parser_rag_framework (o Redis só é visível de dentro do compose):

    sudo docker compose exec api python scripts/carregar_redis.py situacao
    sudo docker compose exec api python scripts/carregar_redis.py imagens
    sudo docker compose exec api python scripts/carregar_redis.py imagens --doc boletim
    sudo docker compose exec api python scripts/carregar_redis.py pais            # só confere
    sudo docker compose exec api python scripts/carregar_redis.py pais --aplicar
    sudo docker compose exec api python scripts/carregar_redis.py limpar          # só lista
    sudo docker compose exec api python scripts/carregar_redis.py limpar --aplicar

imagens   deixa o Redis igual ao bucket `images`: baixa só o que falta ou mudou.
          Rode uma vez depois de subir o Redis, e depois de qualquer script que
          troque imagem no bucket pela sua máquina (gerar_figuras.py). Extração
          enviada pelo site já atualiza sozinha.
pais      para cada coleção com pai e filho, confere se todo pai que os filhos usam
          está no Redis. Com --aplicar, recria dos blocos os que sumiram.
limpar    pais de coleção que não existe mais ou de documento que saiu do acervo.

Só lê o Supabase e o Qdrant; tudo que escreve é no Redis.
"""
import argparse
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
load_dotenv(RAIZ / ".env")

from api import redis_rag, vetorizacao  # noqa: E402


def mb(b: float) -> str:
    return f"{b / 2**20:.0f} MB"


def documentos(sb) -> dict[str, str]:
    """pasta no bucket -> pdf_id. A pasta é a das páginas, não o nome do PDF."""
    fora, inicio = {}, 0
    while True:
        lote = (sb.table("page_images").select("id,pdf_id,image_file").order("id")
                .range(inicio, inicio + 999).execute().data)
        for x in lote:
            if x.get("image_file"):
                fora[x["image_file"].split("/")[0]] = x["pdf_id"]
        if len(lote) < 1000:
            return fora
        inicio += 1000


def situacao(sb, a) -> int:
    s = redis_rag.situacao()
    print(f"pais        {s['pais']} em {s['documentos_com_pais']} documento(s) por coleção")
    print(f"imagens     {s['imagens']}")
    print(f"memória     {s['memoria_mb']} MB de {s['memoria_maxima_mb']} MB ({s['politica']})")
    print(f"descartadas {s['descartadas']} chave(s) por falta de memória")
    return 0


def imagens(sb, a) -> int:
    docs = sorted(d for d in documentos(sb) if a.doc.lower() in d.lower())
    if not docs:
        print("nenhum documento com esse nome"); return 1
    print(f"{len(docs)} documento(s): conferindo o bucket…")
    no_bucket = {d: redis_rag.no_bucket(sb, d) for d in docs}
    total = sum(m["bytes"] for x in no_bucket.values() for m in x.values())
    maximo = redis_rag.situacao()["memoria_maxima_mb"] * 2**20
    print(f"{sum(map(len, no_bucket.values()))} imagem(ns), {mb(total)}; limite do Redis: {mb(maximo)}\n")
    if maximo and total > maximo * 0.9:
        print("AVISO: não cabe tudo no limite. As menos usadas vão sair e voltar do bucket quando\n"
              "alguém pedir. Para caber, aumente REDIS_MEMORIA no .env (se houver RAM livre).\n")
    t0, soma, falhas = time.time(), {"baixadas": 0, "ja_estavam": 0, "retiradas": 0, "bytes": 0}, []
    for i, d in enumerate(docs, 1):
        r = redis_rag.carregar_imagens(sb, d, no_bucket[d])
        for k in soma:
            soma[k] += r[k]
        falhas += r["falhas"]
        if r["baixadas"] or r["retiradas"] or r["falhas"]:
            print(f"  [{i}/{len(docs)}] {d[:56]:<58} {r['baixadas']:>3} nova(s), {mb(r['bytes'])}")
    print(f"\nbaixadas {soma['baixadas']} ({mb(soma['bytes'])}), já estavam {soma['ja_estavam']}, "
          f"retiradas {soma['retiradas']}, em {time.time() - t0:.0f}s")
    for f in falhas[:20]:
        print("  falhou:", f)
    if falhas:
        print(f"{len(falhas)} falha(s): rode de novo, só baixa o que falta")
    return 1 if falhas else 0


def pais(sb, a) -> int:
    cols = [c["nome"] for c in vetorizacao.listar_colecoes()
            if (c["info"] or {}).get("pais") and a.colecao in ("", c["nome"])]
    if not cols:
        print("nenhuma coleção com pai e filho"); return 0
    ruins = 0
    for col in cols:
        docs = vetorizacao.pontos_por_documento(sb, col, usar_cache=False)
        print(f"{col}: {len(docs)} documento(s)")
        for pid in docs:
            usados, sem = vetorizacao.pais_dos_filhos(col, pid)
            faltam = redis_rag.faltando(usados)
            perdidos = vetorizacao.refazer_pais(sb, col, pid, faltam, gravar=a.aplicar)
            if faltam:
                print(f"  {pid}: {len(faltam)} de {len(usados)} pai(s) fora do Redis; "
                      f"{len(faltam) - len(perdidos)} {'recriado(s)' if a.aplicar else 'dá(ão) para recriar'}"
                      + (f", {len(perdidos)} não (o texto mudou: vetorize de novo)" if perdidos else ""))
            if sem:
                print(f"  {pid}: {sem} trecho(s) de texto sem pai: vetorize de novo")
            ruins += bool(perdidos or sem or (faltam and not a.aplicar))
    print("\ntudo certo" if not ruins else f"\n{ruins} documento(s) com problema"
          + ("" if a.aplicar else "; --aplicar recria o que dá"))
    return 1 if ruins else 0


def limpar(sb, a) -> int:
    cols = {c["nome"] for c in vetorizacao.listar_colecoes()}
    ids, inicio = set(), 0
    while True:
        lote = sb.table("pdfs").select("id").order("id").range(inicio, inicio + 999).execute().data
        ids |= {x["id"] for x in lote}
        if len(lote) < 1000:
            break
        inicio += 1000
    n = 0
    for col, pid, q in redis_rag.documentos_com_pais():
        motivo = ("a coleção não existe mais" if col not in cols
                  else "o documento saiu do acervo" if pid not in ids else "")
        if motivo:
            n += q
            print(f"  {col} / {pid}: {q} pai(s), {motivo}")
            if a.aplicar:
                redis_rag.apagar_pais(col, pid)
    print(f"{n} pai(s) " + ("apagado(s)" if a.aplicar else "a apagar" + ("; use --aplicar" if n else "")))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="acao", required=True)
    s.add_parser("situacao")
    s.add_parser("imagens").add_argument("--doc", default="", help="parte do nome do documento")
    x = s.add_parser("pais")
    x.add_argument("--colecao", default="")
    x.add_argument("--aplicar", action="store_true")
    s.add_parser("limpar").add_argument("--aplicar", action="store_true")
    a = p.parse_args()
    from supabase import create_client
    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    try:
        return {"situacao": situacao, "imagens": imagens, "pais": pais, "limpar": limpar}[a.acao](sb, a)
    except redis_rag.RedisFora as e:
        print(e); return 1


if __name__ == "__main__":
    sys.exit(main())
