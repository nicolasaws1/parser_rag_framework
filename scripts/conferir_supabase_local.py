"""
Confere o Supabase local e o banco das tabelas do jeito que o site usa: login,
tabelas, acesso fechado e arquivos.

Antes da troca (o site ainda na nuvem), com as chaves SUPA_* do .env:
    sudo docker compose run --rm api python scripts/conferir_supabase_local.py

Depois da troca, também pelo endereço público, o caminho do navegador e do Colab
(Cloudflare -> site -> api/armazenamento.py -> Storage):
    sudo docker compose exec api python scripts/conferir_supabase_local.py --pelo-site

Não precisa de senha de ninguém: o login é testado com uma conta que não existe
(tem de voltar "credenciais inválidas", não erro de servidor). Escreve um único
arquivo de teste em images/_conferencia/ e apaga em seguida.

Sai com código 1 se alguma conferência falhar.
"""
from __future__ import annotations

import argparse
import os
import random
import sys
import time
from pathlib import Path

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

INTERNA = "http://supabase:8000"
TABELAS = ["pdfs", "page_images", "page_blocks", "article_metadata", "profiles",
           "document_edits", "audit_log", "vectorizations", "document_block_counts",
           "figure_reviews"]
falhas: list[str] = []


def marca(ok: bool, texto: str) -> bool:
    print(f"  [{'ok' if ok else 'FALHOU'}] {texto}")
    if not ok:
        falhas.append(texto)
    return ok


def chaves(env=os.environ) -> tuple[str, str, str]:
    """(url, anon, service) do Supabase local, antes ou depois da troca."""
    if env.get("SUPABASE_URL", "").rstrip("/") == INTERNA:
        return INTERNA, env["SUPABASE_ANON_KEY"], env["SUPABASE_SERVICE_ROLE_KEY"]
    if not (env.get("SUPA_ANON_KEY") and env.get("SUPA_SERVICE_KEY")):
        raise SystemExit("sem SUPA_ANON_KEY/SUPA_SERVICE_KEY (rodou deploy/supabase/gerar_segredos.py?)")
    return INTERNA, env["SUPA_ANON_KEY"], env["SUPA_SERVICE_KEY"]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--pelo-site", action="store_true",
                   help="também pelo endereço público (depois da troca)")
    a = p.parse_args()
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    url, anon, service = chaves()
    h_srv = {"apikey": service, "Authorization": f"Bearer {service}"}
    h_anon = {"apikey": anon, "Authorization": f"Bearer {anon}"}
    cli = httpx.Client(timeout=60)

    print(f"Supabase local em {url}\n\nportão e serviços")
    try:
        marca(cli.get(f"{url}/saude").text.strip() == "ok", "portão interno responde")
    except httpx.HTTPError as e:
        marca(False, f"portão interno não responde: {e}")
        print("\nSuba o Supabase local antes: sudo docker compose up -d")
        return 1
    r = cli.get(f"{url}/auth/v1/health", headers={"apikey": anon})
    marca(r.status_code == 200, f"login (GoTrue) {r.json().get('version', '?') if r.status_code == 200 else r.status_code}")
    r = cli.get(f"{url}/storage/v1/status")
    marca(r.status_code == 200, "arquivos (Storage) responde")

    print("\ncontas")
    r = cli.get(f"{url}/auth/v1/admin/users", headers=h_srv, params={"per_page": 1000})
    usuarios = r.json().get("users", []) if r.status_code == 200 else []
    marca(r.status_code == 200 and len(usuarios) > 0, f"{len(usuarios)} contas copiadas")
    r = cli.post(f"{url}/auth/v1/token", params={"grant_type": "password"}, headers={"apikey": anon},
                 json={"email": f"ninguem-{int(time.time())}@conferencia.invalid", "password": "x" * 12})
    marca(r.status_code == 400, f"login com conta inexistente recusado como credencial inválida ({r.status_code})")
    r = cli.post(f"{url}/auth/v1/signup", headers={"apikey": anon},
                 json={"email": f"ninguem-{int(time.time())}@conferencia.invalid", "password": "x" * 12})
    marca(r.status_code in (400, 403, 422), f"cadastro por conta própria fechado ({r.status_code})")

    from api import banco
    no_mysql = banco.em_uso() == "mysql"
    if no_mysql:
        print("\ntabelas (no MySQL, com o usuário do site; o PostgREST tem de estar desligado)")
        tab = banco.Cliente(None, banco.conexoes_do_ambiente())
        for t in TABELAS:
            try:
                n = tab.table(t).select("*", count="exact").limit(1).execute().count
                marca(True, f"{t}: {n} linhas")
            except Exception as e:
                marca(False, f"{t}: {str(e)[:120]}")
        r = cli.get(f"{url}/rest/v1/pdfs", headers=h_srv, params={"select": "id", "limit": 1})
        marca(r.status_code >= 500 or r.status_code == 404,
              f"PostgREST {'desligado' if r.status_code >= 500 else 'RESPONDE'} ({r.status_code})")
    else:
        print("\ntabelas (service_role lê; anon não lê nada)")
    for t in [] if no_mysql else TABELAS:
        r = cli.get(f"{url}/rest/v1/{t}", headers={**h_srv, "Prefer": "count=exact", "Range": "0-0"},
                    params={"select": "*"})
        total = (r.headers.get("content-range") or "*/?").split("/")[-1]
        ra = cli.get(f"{url}/rest/v1/{t}", headers=h_anon, params={"select": "*", "limit": 1})
        # como na nuvem depois do 007_rls.sql: sem GRANT, o PostgREST responde
        # 401. Um 200 vazio NÃO serve: a RLS esconde as linhas, mas a view
        # document_block_counts não passa por ela, e tabela vazia hoje tem dados amanhã
        fechado = ra.status_code in (401, 403)
        marca(r.status_code in (200, 206) and fechado,
              f"{t}: {total} linhas; anon {'barrado' if fechado else 'LÊ (' + str(ra.status_code) + ')'}")

    print("\narquivos")
    from supabase import create_client
    sb = create_client(url, service)
    nomes = {b.id for b in sb.storage.list_buckets()}
    marca({"images", "pdfs"} <= nomes, f"buckets: {', '.join(sorted(nomes)) or 'nenhum'}")
    imgs = [i["image_file"] for i in ((tab if no_mysql else sb).table("page_images").select("image_file").limit(500)
                                      .execute().data or []) if i.get("image_file")]
    amostra = random.sample(imgs, min(3, len(imgs)))
    marca(bool(amostra), f"{len(imgs)} páginas na amostra de page_images")
    from api.armazenamento import publica
    caminhos = [("rede interna", lambda u: u)]
    if a.pelo_site:
        if not os.environ.get("SUPABASE_URL_PUBLICA"):
            marca(False, "--pelo-site precisa de SUPABASE_URL_PUBLICA (rode depois da troca)")
        else:
            caminhos.append((f"pelo site ({os.environ['SUPABASE_URL_PUBLICA']})", publica))
    for rotulo, via in caminhos:
        for cam in amostra:
            u = via(sb.storage.from_("images").create_signed_url(cam, 300)["signedURL"])
            r = cli.get(u)
            marca(r.status_code == 200 and r.headers.get("content-type", "").startswith("image/")
                  and len(r.content) > 0,
                  f"{rotulo}: baixa {cam} ({r.status_code}, {len(r.content):,} bytes)")
        teste = f"_conferencia/{int(time.time())}-{random.randrange(10**6)}.txt"
        corpo = f"conferencia {time.ctime()}".encode()
        from storage3.types import CreateSignedUploadUrlOptions
        envio = via(sb.storage.from_("images").create_signed_upload_url(
            teste, CreateSignedUploadUrlOptions(upsert="true"))["signed_url"])
        r = cli.put(envio, content=corpo, headers={"Content-Type": "text/plain", "x-upsert": "true"})
        voltou = sb.storage.from_("images").download(teste) if r.status_code < 300 else b""
        marca(r.status_code < 300 and voltou == corpo,
              f"{rotulo}: sobe por URL assinada como o Colab ({r.status_code})")
        try:
            sb.storage.from_("images").remove([teste])
        except Exception:
            pass

    print("\n" + ("tudo certo." if not falhas else f"{len(falhas)} conferência(s) falharam:"))
    for f in falhas:
        print(f"  - {f}")
    return 1 if falhas else 0


if __name__ == "__main__":
    sys.exit(main())
