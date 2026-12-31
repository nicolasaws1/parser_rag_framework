"""Tenta abrir todas as rotas da API sem login e com o cargo errado.

    python scripts/testar_portas.py

Não usa rede nem banco. Confere:
  - sem credencial, só respondem as rotas da lista ABERTAS;
  - avaliador, leitor e curador levam 403 em tudo o que não é do cargo deles;
  - /docs, /redoc e /openapi.json estão fechados;
  - o index.html, que abre sem login, não traz o texto das abas só de admin;
  - id que não é id responde 404 em toda rota de documento.
Rota nova sem conferência de acesso faz este teste falhar.
"""
import json
import os
import re
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ), str(RAIZ / "scripts")]
os.chdir(RAIZ)
os.environ.pop("API_DOCS", None)
os.environ.update(SUPABASE_URL="http://127.0.0.1:9", SUPABASE_ANON_KEY="x", SUPABASE_SERVICE_ROLE_KEY="x",
                  QDRANT_URL="http://127.0.0.1:9", QDRANT_API_KEY="x", REDIS_URL="redis://127.0.0.1:9/0",
                  WORKER_TOKEN="token-de-teste")
from fastapi.testclient import TestClient  # noqa: E402

import api.main as M  # noqa: E402

FALHAS, N = [], 0


def ok(cond, nome, detalhe=""):
    global N
    N += 1
    if not cond:
        FALHAS.append(nome)
        print(f"  FALHA {nome}  {detalhe}")


# não passam por login de propósito; qualquer outra tem de recusar
ABERTAS = {
    ("GET", "/"), ("GET", "/img/{nome}"),                       # a tela de login e os logos
    ("GET", "/api/health"), ("GET", "/api/health/vivo"),        # monitoramento
    ("POST", "/api/auth/login"), ("GET", "/api/auth/eu"),       # entrar, e saber se já entrou
    ("POST", "/api/auth/sair"),                                 # só apaga o cookie de quem pede
}
# o próprio link traz a assinatura, e quem confere é o Storage
ASSINADAS = {("GET", "/storage/v1/object/sign/{resto:path}"), ("PUT", "/storage/v1/object/upload/sign/{resto:path}")}


def rotas(rs):
    for r in rs:
        dentro = getattr(r, "original_router", None)
        if dentro is not None:
            yield from rotas(dentro.routes)
        elif getattr(r, "methods", None):
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                yield m, r.path


spec = M.app.openapi()


def valor(sc):
    """Um valor qualquer que passe na validação, para o pedido chegar até a conferência de acesso."""
    if "$ref" in sc:
        return valor(spec["components"]["schemas"][sc["$ref"].split("/")[-1]])
    if "anyOf" in sc:
        return valor(sc["anyOf"][0])
    if "enum" in sc:
        return sc["enum"][0]
    t = sc.get("type")
    if t == "object" or "properties" in sc:
        return {k: valor(v) for k, v in sc.get("properties", {}).items() if k in sc.get("required", [])}
    return {"string": "x", "integer": 1, "number": 1, "boolean": False, "array": []}.get(t, "x")


cli = TestClient(M.app, raise_server_exceptions=False)


def chamar(m, p):
    op = spec["paths"].get(re.sub(r":path\}", "}", p), {}).get(m.lower(), {})
    kw = {"params": {q["name"]: valor(q["schema"]) for q in op.get("parameters", [])
                     if q["in"] == "query" and q.get("required")}}
    corpo = op.get("requestBody", {}).get("content", {})
    if "application/json" in corpo:
        kw["json"] = valor(corpo["application/json"]["schema"])
    elif corpo:
        sc = next(iter(corpo.values()))["schema"]
        sc = spec["components"]["schemas"][sc["$ref"].split("/")[-1]] if "$ref" in sc else sc
        kw["data"], kw["files"] = {}, {}
        for k, v in sc.get("properties", {}).items():
            if v.get("format") == "binary" or v.get("contentMediaType"):
                kw["files"][k] = ("x.zip", b"PK\x03\x04", "application/zip")
            elif k in sc.get("required", []):
                kw["data"][k] = str(valor(v))
    url = re.sub(r"\{n\}", "1", p)
    url = re.sub(r"\{[^}]+\}", "x", url)
    return cli.request(m, url, **kw)


todas = sorted(set(rotas(M.app.routes)))
print(f"{len(todas)} rotas")

# ── 1. sem credencial nenhuma ──
for m, p in todas:
    if (m, p) in ABERTAS | ASSINADAS:
        continue
    r = chamar(m, p)
    ok(r.status_code in (401, 403), f"sem login: {m} {p}", f"respondeu {r.status_code} {r.text[:80]}")
ok(ABERTAS <= set(todas), "a lista de rotas abertas está em dia", ABERTAS - set(todas))
for p in ("/docs", "/redoc", "/openapi.json"):
    ok(cli.get(p).status_code == 404, f"{p} fechado")

# ── 2. com o cargo errado ──
from portas import exigido  # noqa: E402

PODE = {"admin": {"admin"}, "curador": {"admin", "curador"}, "login": {"admin", "curador", "leitor"},
        "rag": {"admin", "curador", "leitor"}, "fila": {"admin", "curador", "leitor"},
        "avaliador": {"admin", "curador", "leitor", "avaliador"}}
fn = {}
def funcoes(rs):                                                     # noqa: E302
    for r in rs:
        dentro = getattr(r, "original_router", None)
        if dentro is not None:
            funcoes(dentro.routes)
        elif getattr(r, "methods", None):
            for m in r.methods:
                fn[(m, r.path)] = r.endpoint
funcoes(M.app.routes)                                                # noqa: E305
original = M.auth.usuario_do
for cargo in ("avaliador", "leitor", "curador"):
    M.auth.usuario_do = lambda *_, c=cargo: {"id": "u", "email": "u@x", "nome": "u", "cargo": c}
    negadas = 0
    for m, p in todas:
        nivel = exigido(fn[(m, p)])
        if nivel in PODE and cargo not in PODE[nivel]:
            r = chamar(m, p)
            negadas += 1
            ok(r.status_code == 403, f"{cargo}: {m} {p}", f"respondeu {r.status_code} {r.text[:80]}")
    print(f"  {cargo}: {negadas} rotas recusadas")
    for aba in ("apis", "banco"):
        ok(cli.get(f"/api/documentacao/{aba}").status_code == 403, f"{cargo} não lê a aba {aba}")
M.auth.usuario_do = lambda *_: {"id": "u", "email": "u@x", "nome": "u", "cargo": "admin"}
TEXTO = (RAIZ / "api" / "documentacao" / "apis.json").is_file()       # fora do git: não existe num clone
for aba in ("apis", "banco"):
    r = cli.get(f"/api/documentacao/{aba}")
    if not TEXTO:
        ok(r.status_code == 503, f"sem o arquivo, a aba {aba} avisa")
        continue
    ok(r.status_code == 200 and r.json() and r.headers["cache-control"] == "no-store", f"admin lê a aba {aba}")
for ruim in ("x", "..%2f..%2f.env", "apis.json"):
    ok(cli.get(f"/api/documentacao/{ruim}").status_code == 404, f"nome fora da lista: {ruim}")
# id que não é id, em toda rota de documento: 404 com explicação, e não erro 500
for m, p in todas:
    if p.startswith("/api/document/{pdf_id}"):
        r = chamar(m, p)
        ok(r.status_code == 404 and "id válido" in r.text, f"id inválido: {m} {p}", f"respondeu {r.status_code} {r.text[:80]}")
for lim in ("0", "-1"):
    r = cli.get(f"/api/log?limite={lim}")
    ok(r.status_code == 422 and "SQL" not in r.text, f"histórico com limite {lim}", f"respondeu {r.status_code} {r.text[:80]}")
M.auth.usuario_do = original

# ── 3. a página que abre sem login ──
html = cli.get("/").text
for nome in ("apis", "banco") if TEXTO else ():
    d = json.loads((RAIZ / "api" / "documentacao" / f"{nome}.json").read_text(encoding="utf-8"))
    textos = [x for x in re.findall(r'"([^"\\]{40,})"', json.dumps(d, ensure_ascii=False))]
    ok(len(textos) > 50 and not [t for t in textos if t in html], f"o texto da aba {nome} não está na página",
       [t for t in textos if t in html][:2])
for t in ("page_blocks", "article_metadata", "document_edits", "vectorizations", "figure_reviews"):
    ok(t not in html, f"a página não cita a tabela {t}")
ok(not re.search(r"supabase\.co|\b(?:10|172|192)\.\d+\.\d+\.\d+|eyJ[\w-]{15,}|sb_secret_", html),
   "a página não traz endereço interno nem chave")

print(f"\n{N} verificações, " + ("TUDO OK" if not FALHAS else f"{len(FALHAS)} FALHA(S)"))
sys.exit(bool(FALHAS))
