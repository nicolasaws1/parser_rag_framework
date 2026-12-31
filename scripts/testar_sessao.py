"""Confere a sessão do site, o endereço de quem pede e a gravação da edição.

    python scripts/testar_sessao.py

Não usa rede nem banco: o login do Supabase e as tabelas são simulados.
"""
import os
import re
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
os.environ.update(SUPABASE_URL="http://127.0.0.1:9", SUPABASE_ANON_KEY="x", SUPABASE_SERVICE_ROLE_KEY="x",
                  QDRANT_URL="http://127.0.0.1:9", QDRANT_API_KEY="x", REDIS_URL="redis://127.0.0.1:9/0",
                  WORKER_TOKEN="t")
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware  # noqa: E402

import api.main as M  # noqa: E402

falhas = 0


def ok(nome, a, b=True):
    global falhas
    falhas += a != b
    print(("  ok    " if a == b else "  FALHA ") + nome + ("" if a == b else f"  {a!r} em vez de {b!r}"))


# ── login do Supabase simulado: token de renovação vale uma vez ──
ESTADO = {"validos": set(), "n": 0, "fora": False, "saidas": []}


def post(url, params=None, json=None, headers=None, timeout=None):
    if ESTADO["fora"]:
        raise httpx.ConnectError("fora do ar")
    pedido = httpx.Request("POST", url)
    if url.endswith("/logout"):
        ESTADO["saidas"].append((headers["Authorization"], params))
        return httpx.Response(204, request=pedido)
    certo = (json.get("password") == "senha-de-teste" if params["grant_type"] == "password"
             else json["refresh_token"] in ESTADO["validos"])
    if not certo:
        return httpx.Response(400, json={"error": "invalid_grant"}, request=pedido)
    ESTADO["validos"].discard(json.get("refresh_token"))
    ESTADO["n"] += 1
    novo = f"renova-{ESTADO['n']}"
    ESTADO["validos"].add(novo)
    return httpx.Response(200, request=pedido, json={
        "access_token": f"acesso-{ESTADO['n']}", "refresh_token": novo, "expires_in": 3600,
        "user": {"id": "u1", "email": "ana@teste"}})


M.auth.httpx = type("httpx", (), {"post": staticmethod(post), "HTTPError": httpx.HTTPError, "Response": httpx.Response})

DOC = "00000000-0000-4000-8000-0000000000d1"
BANCO = {"profiles": [{"id": "u1", "name": "Ana", "role": "curador"}], "pdfs": [{"id": DOC}], "document_edits": []}


class Tabela:
    def __init__(self, nome): self.nome, self.f, self.novo = nome, [], None
    def select(self, *_, **__): return self
    def limit(self, _): return self
    def eq(self, c, v): self.f.append((c, v)); return self
    def upsert(self, linha, **_): self.novo = linha; return self

    def execute(self):
        if self.novo:
            BANCO[self.nome] = [x for x in BANCO[self.nome] if x["pdf_id"] != self.novo["pdf_id"]] + [self.novo]
        return type("R", (), {"data": [x for x in BANCO[self.nome] if all(x.get(c) == v for c, v in self.f)]})


M.sb = type("SB", (), {"table": staticmethod(Tabela)})
EVENTOS = []
M.registrar = lambda *a, **k: EVENTOS.append(a[0])
M.LIMITES.update(edicao=100, sessao=100)

# ── entrar, renovar e sair ──
c = TestClient(M.app, base_url="https://site.teste")
r = c.post("/api/auth/login", json={"email": "ana@teste", "senha": "errada"})
ok("senha errada: 401, sem cookie", (r.status_code, "set-cookie" in r.headers), (401, False))
r = c.post("/api/auth/login", json={"email": "ana@teste", "senha": "senha-de-teste"})
cookie = r.headers["set-cookie"].lower()
ok("login devolve token e perfil", (r.json()["token"], r.json()["usuario"]["nome"], r.json()["usuario"]["cargo"]),
   ("acesso-1", "Ana", "curador"))
ok("o token de renovação não vai para a página", "renova" not in r.text)
ok("cookie fechado ao JavaScript, a outros sites e a HTTP",
   all(x in cookie for x in ("httponly", "samesite=strict", "secure", "path=/api/auth")))
ok("cookie acaba com o navegador", "max-age" not in cookie and "expires" not in cookie)
r = c.post("/api/auth/renovar")
ok("renovar devolve outro token", (r.status_code, r.json()["token"], r.json()["usuario"]["nome"]), (200, "acesso-2", "Ana"))
ok("e troca o cookie, porque o anterior não vale mais", c.post("/api/auth/renovar").json()["token"], "acesso-3")
ok("renovar não conta como entrada no histórico", EVENTOS, ["login"])
ESTADO["fora"] = True
ok("login do Supabase fora do ar: 503, não 'senha incorreta'",
   [c.post("/api/auth/renovar").status_code,
    c.post("/api/auth/login", json={"email": "ana@teste", "senha": "senha-de-teste"}).status_code], [503, 503])
ESTADO["fora"] = False
ok("e a sessão continua depois que ele volta", c.post("/api/auth/renovar").status_code, 200)
r = c.post("/api/auth/sair", headers={"Authorization": "Bearer acesso-4"})
ok("sair encerra só esta sessão", ESTADO["saidas"], [("Bearer acesso-4", {"scope": "local"})])
ok("sem cookie não renova", c.post("/api/auth/renovar").status_code, 401)
local = TestClient(M.app, base_url="http://localhost:8000")
r = local.post("/api/auth/login", json={"email": "ana@teste", "senha": "senha-de-teste"})
ok("em http local o cookie também funciona", local.post("/api/auth/renovar").status_code, 200)

# ── endereço de quem pede ──
FAIXAS = re.search(r'^ENV FORWARDED_ALLOW_IPS="([^"]+)"', (RAIZ / "Dockerfile").read_text(encoding="utf-8"), re.M)[1]


def endereco(xff, de="172.18.0.1"):
    import asyncio
    visto = {}

    async def app(escopo, *_): visto["ip"] = escopo["client"][0]
    asyncio.run(ProxyHeadersMiddleware(app, trusted_hosts=FAIXAS)(
        {"type": "http", "client": (de, 1), "scheme": "http",
         "headers": [(b"x-forwarded-for", xff.encode())]}, None, None))
    return visto["ip"]


ok("vale o endereço que o Cloudflare viu", endereco("200.1.1.1"), "200.1.1.1")
ok("e não o que quem pede escreveu", endereco("1.2.3.4, 200.1.1.1"), "200.1.1.1")
ok("com IPv6 e proxy interno no caminho", endereco("9.9.9.9, 2804:14c::1, 192.168.0.7"), "2804:14c::1")
ok("de fora da rede, o cabeçalho não vale nada", endereco("1.2.3.4", de="200.5.5.5"), "200.5.5.5")

# ── edição ──
M.auth.usuario_do = lambda *_: {"id": "u1", "email": "ana@teste", "nome": "Ana", "cargo": "curador"}


def gravar(*paginas):
    return c.put(f"/api/document/{DOC}/edicao", json={"layout": list(paginas)}).status_code


def guardado():
    return {p["n"]: p["blocos"] for e in BANCO["document_edits"] for p in e["layout"]}


b = [{"id": "p1-b0", "tipo": "texto", "md": "corrigido"}]
ok("página corrigida grava", (gravar({"n": 1, "blocos": b}), guardado()), (200, {1: b}))
ok("página que veio vazia é recusada", (gravar({"n": 1, "blocos": []}), gravar({"n": 3}), guardado()), (400, 400, {1: b}))
ok("vazia de propósito grava, e as outras ficam",
   (gravar({"n": 2, "blocos": [], "esvaziada": True}), guardado()), (200, {1: b, 2: []}))
ok("a marca não fica guardada", "esvaziada" not in str(BANCO["document_edits"]))

print("TUDO OK" if not falhas else f"{falhas} FALHA(S)")
sys.exit(bool(falhas))
