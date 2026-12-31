"""
Testa a mudança do Supabase para o servidor, sem rede e sem Docker.

    python scripts/testar_supabase_local.py

Cobre: os segredos gerados (gerar_segredos.py), a troca do .env e a volta
(trocar.py), a ponte do Storage no site (api/armazenamento.py) com um Storage
falso atrás, as URLs assinadas que a API entrega e a cópia dos buckets
(migrar_storage.py) entre dois Supabase em memória.

O script do banco (migrar_banco.sh) precisa de bash e é testado à parte, com um
docker falso; o resto só roda de verdade no ensaio no servidor
(docs/supabase-local.md).
"""
import asyncio
import base64
import contextlib
import hashlib
import hmac
import importlib
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
sys.path.insert(0, str(RAIZ / "deploy" / "supabase"))
sys.path.insert(0, str(RAIZ / "scripts"))

TMP = Path(tempfile.mkdtemp())
INTERNA, SITE = "http://supabase:8000", "https://site.exemplo.br"
os.environ.update(SUPABASE_URL=INTERNA, SUPABASE_ANON_KEY="x", SUPABASE_SERVICE_ROLE_KEY="x",
                  SUPABASE_URL_PUBLICA=SITE, QDRANT_URL_EXTERNO="http://127.0.0.1:9",
                  QDRANT_URL="http://127.0.0.1:9", QDRANT_API_KEY="x", WORKER_TOKEN="",
                  REDIS_URL="redis://127.0.0.1:9/0", SB100_DIR=str(TMP))

feitas = 0


def ok(nome, cond, extra=""):
    global feitas
    if not cond:
        print(f"FALHOU: {nome} {extra}")
        sys.exit(1)
    feitas += 1


def levanta(nome, f, trecho=""):
    try:
        f()
    except SystemExit as e:
        ok(nome, trecho in str(e), repr(str(e)))
        return
    ok(nome, False, "não levantou")


def calado(f, *a):
    """Roda f e devolve o que ela imprimiu."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        f(*a)
    return buf.getvalue()


def de_b64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ───────────────────────────── gerar_segredos ───────────────────────────────
import gerar_segredos as G  # noqa: E402

env = TMP / "env1"
original = "SUPABASE_URL=https://abcd.supabase.co\nWORKER_TOKEN=w\nDOMINIO=x"   # sem \n no fim
env.write_text(original, encoding="utf-8")
saida = calado(lambda: (sys.argv.__setitem__(slice(None), ["g", "--env", str(env)]), G.main()))
v = G.valores(env.read_text(encoding="utf-8"))
ok("acrescenta as cinco e o perfil", all(n in v for n in G.NOMES) and v["COMPOSE_PROFILES"] == "supabase")
ok("o que havia continua igual, no começo", env.read_text(encoding="utf-8").startswith(original + "\n"))
ok("nenhum valor aparece na tela", not any(v[n] in saida for n in G.NOMES[:4]), saida)
ok("senha do banco só hex (entra em URL postgres://)", all(c in "0123456789abcdef" for c in v["SUPA_DB_SENHA"])
   and len(v["SUPA_DB_SENHA"]) == 48)
ok("segredo do JWT longo e sem caractere de shell", len(v["SUPA_JWT_SECRET"]) >= 60
   and all(c.isalnum() or c in "-_" for c in v["SUPA_JWT_SECRET"]))
for nome, papel in (("SUPA_ANON_KEY", "anon"), ("SUPA_SERVICE_KEY", "service_role")):
    cab, corpo, ass = v[nome].split(".")
    certa = hmac.new(v["SUPA_JWT_SECRET"].encode(), f"{cab}.{corpo}".encode(), hashlib.sha256).digest()
    carga = json.loads(de_b64(corpo))
    ok(f"{nome}: assinatura confere com o segredo", hmac.compare_digest(de_b64(ass), certa))
    ok(f"{nome}: papel {papel}, HS256, 10 anos", carga["role"] == papel
       and json.loads(de_b64(cab))["alg"] == "HS256"
       and abs(carga["exp"] - carga["iat"] - G.DEZ_ANOS) < 5 and abs(carga["iat"] - time.time()) < 60)
ok("site padrão é o domínio de produção", v["SUPA_SITE_URL"] == "https://sb100extracao.optin.com.br")
antes = env.read_bytes()
levanta("não gera de novo por cima", lambda: G.gerar(env, SITE), "já tem")
ok("e o arquivo fica intacto", env.read_bytes() == antes)
env2 = TMP / "env2"
env2.write_bytes(b"A=1\r\nCOMPOSE_PROFILES=tunel\r\nB=2\r\n")
G.gerar(env2, SITE + "/")
t2 = env2.read_bytes()
ok("perfil que já existia ganha o supabase no lugar", b"COMPOSE_PROFILES=tunel,supabase\r\n" in t2
   and t2.count(b"COMPOSE_PROFILES") == 1)
ok("respeita CRLF", b"\n" not in t2.replace(b"\r\n", b""))
ok("site sem a barra do fim", G.valores(t2.decode())["SUPA_SITE_URL"] == SITE)
ok("perfil já ligado não duplica", G.perfis_com_supabase("supabase,tunel") == "supabase,tunel")

# ─────────────────────────────── trocar ─────────────────────────────────────
import trocar as T  # noqa: E402

base = ("# comentario\nSUPABASE_URL=https://abcd.supabase.co\nSUPABASE_ANON_KEY=sb_publishable_AAA\n"
        "SUPABASE_SERVICE_ROLE_KEY=sb_secret_BBB\nWORKER_TOKEN=w\n\n")
env3 = TMP / "env3"
env3.write_text(base, encoding="utf-8")
G.gerar(env3, SITE)
com_segredos = env3.read_bytes()
loc = G.valores(com_segredos.decode())
saida = calado(lambda: (sys.argv.__setitem__(slice(None), ["t", "local", "--env", str(env3)]), T.main()))
d = T.valores(env3.read_text(encoding="utf-8").split("\n"))
ok("SUPABASE_URL vira o portão interno", d["SUPABASE_URL"] == INTERNA)
ok("as chaves viram as locais", d["SUPABASE_ANON_KEY"] == loc["SUPA_ANON_KEY"]
   and d["SUPABASE_SERVICE_ROLE_KEY"] == loc["SUPA_SERVICE_KEY"])
ok("as da nuvem ficam guardadas", (d["NUVEM_SUPABASE_URL"], d["NUVEM_SUPABASE_ANON_KEY"],
   d["NUVEM_SUPABASE_SERVICE_ROLE_KEY"]) == ("https://abcd.supabase.co", "sb_publishable_AAA", "sb_secret_BBB"))
ok("URL pública vem do SUPA_SITE_URL", d["SUPABASE_URL_PUBLICA"] == SITE)
ok("lotes já baixados continuam válidos", d["LOTE_SEGREDO"] == "sb_secret_BBB")
ok("nada de segredo na tela", not any(s in saida for s in ("sb_secret_BBB", "sb_publishable_AAA",
                                                          loc["SUPA_SERVICE_KEY"])), saida)
copias = sorted(TMP.glob(".env.antes-da-troca-*"))
ok("guardou cópia do .env de antes", len(copias) == 1 and copias[0].read_bytes() == com_segredos)
levanta("trocar para local duas vezes é recusado", lambda: T.aplicar(env3, "local"), "já não aponta")
time.sleep(1.1)     # a cópia leva o segundo no nome
T.aplicar(env3, "nuvem")
ok("voltar deixa o .env byte a byte como antes", env3.read_bytes() == com_segredos)
levanta("voltar sem ter trocado é recusado", lambda: T.aplicar(env3, "nuvem"), "não tem o bloco")
env4 = TMP / "env4"
env4.write_bytes(base.replace("\n", "\r\n").encode() + b"LOTE_SEGREDO=meu\r\n")
G.gerar(env4, SITE)
antes4 = env4.read_bytes()
T.aplicar(env4, "local")
d4 = T.valores(env4.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n"))
ok("LOTE_SEGREDO que já existia não é trocado", d4["LOTE_SEGREDO"] == "meu"
   and env4.read_text(encoding="utf-8").count("LOTE_SEGREDO=") == 1)
ok("CRLF continua CRLF", b"\n" not in env4.read_bytes().replace(b"\r\n", b""))
time.sleep(1.1)
T.aplicar(env4, "nuvem")
ok("ida e volta com CRLF e LOTE_SEGREDO", env4.read_bytes() == antes4)
env5 = TMP / "env5"
env5.write_text(base, encoding="utf-8")
levanta("sem os SUPA_* não troca", lambda: T.aplicar(env5, "local"), "SUPA_ANON_KEY")

# ───────────────────────────── armazenamento ────────────────────────────────
import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from api import armazenamento as A  # noqa: E402

ok("lido do ambiente", (A.INTERNA, A.PUBLICA) == (INTERNA, SITE))
u = f"{INTERNA}/storage/v1/object/sign/images/doc/pages/p001.jpg?token=abc.def"
ok("publica troca só o começo", A.publica(u) == f"{SITE}/storage/v1/object/sign/images/doc/pages/p001.jpg?token=abc.def")
ok("publica deixa URL da nuvem como está", A.publica("https://abcd.supabase.co/storage/v1/object/sign/x?token=1")
   == "https://abcd.supabase.co/storage/v1/object/sign/x?token=1")
ok("publica não mexe em outro caminho do portão", A.publica(f"{INTERNA}/rest/v1/pdfs") == f"{INTERNA}/rest/v1/pdfs")
ok("publica aceita None", A.publica(None) is None)
ok("onde: local", A.onde() == "local")
A.INTERNA = "https://abcd.supabase.co"
ok("onde: nuvem", A.onde() == "nuvem")
A.INTERNA = INTERNA

pedidos = []


class Fluxo(httpx.AsyncByteStream):
    """Corpo em fluxo, como o de um Storage de verdade (o `content=` do httpx
    nasce já lido, e aí o aiter_raw da ponte nem roda)."""
    def __init__(self, b): self.b = b

    async def __aiter__(self):
        for i in range(0, len(self.b), 1000):
            yield self.b[i:i + 1000]


def resposta(status, dados, cab):
    return httpx.Response(status, stream=Fluxo(dados), headers={**cab, "content-length": str(len(dados))})


async def storage_falso(req: httpx.Request):
    corpo = await req.aread()
    pedidos.append({"metodo": req.method, "alvo": req.url.raw_path.decode(), "cab": dict(req.headers),
                    "corpo": corpo, "host": req.url.host})
    if req.method == "PUT":
        return httpx.Response(200, json={"Key": "images/x"}, headers={"server": "storage"})
    if "vencido" in req.url.raw_path.decode():
        return resposta(400, b'{"error":"InvalidJWT","message":"jwt expired"}',
                        {"content-type": "application/json"})
    dados = b"\xff\xd8" + b"j" * 5000
    if req.headers.get("range") == "bytes=0-9":
        return resposta(206, dados[:10], {
            "content-type": "image/jpeg", "content-range": f"bytes 0-9/{len(dados)}", "accept-ranges": "bytes",
            "set-cookie": "nao=passa", "server": "storage", "x-interno": "1"})
    if req.method == "HEAD":
        return httpx.Response(200, headers={"content-type": "image/jpeg", "content-length": str(len(dados))})
    return resposta(200, dados, {"content-type": "image/jpeg", "etag": '"e1"', "cache-control": "max-age=3600"})

A._cli = httpx.AsyncClient(transport=httpx.MockTransport(storage_falso), base_url=INTERNA)
app = FastAPI()
app.include_router(A.router)
c = TestClient(app)

cam = "/storage/v1/object/sign/images/doc%20a/pages/p%2B1%28x%29.jpg"
r = c.get(cam + "?token=abc.def&download=p.jpg", headers={"Range": "bytes=0-9", "Cookie": "sessao=1",
                                                          "Authorization": "Bearer usuario"})
p = pedidos[-1]
ok("baixa: repassa 206 com o pedaço", r.status_code == 206 and len(r.content) == 10
   and r.headers["content-range"] == "bytes 0-9/5002")
ok("baixa: caminho CRU, sem recodificar (+ ( ) e espaço)", p["alvo"] == cam + "?token=abc.def&download=p.jpg", p["alvo"])
ok("baixa: vai ao Storage interno", p["host"] == "supabase")
ok("baixa: leva o Range, não leva cookie nem login do site", p["cab"].get("range") == "bytes=0-9"
   and "cookie" not in p["cab"] and "authorization" not in p["cab"])
ok("baixa: pede sem compressão", p["cab"].get("accept-encoding") == "identity")
ok("baixa: não devolve cabeçalho interno", "set-cookie" not in r.headers and "x-interno" not in r.headers
   and r.headers.get("server") != "storage")
r = c.get(cam + "?token=t")
ok("baixa: inteiro, com etag e cache", r.status_code == 200 and len(r.content) == 5002
   and r.headers["etag"] == '"e1"' and r.headers["cache-control"] == "max-age=3600")
r = c.head(cam + "?token=t")
ok("HEAD: sem corpo, com o tamanho", r.status_code == 200 and r.content == b""
   and r.headers.get("content-length") == "5002" and pedidos[-1]["metodo"] == "HEAD", dict(r.headers))
r = c.get("/storage/v1/object/sign/images/vencido.jpg?token=t")
ok("token recusado pelo Storage volta como veio", r.status_code == 400 and r.json()["error"] == "InvalidJWT")
n = len(pedidos)
for rotulo, url in [
        ("bucket desconhecido", "/storage/v1/object/sign/segredos/a.jpg?token=t"),
        ("subir pasta com ..", "/storage/v1/object/sign/images/../../rest/v1/pdfs?token=t"),
        ("subir pasta codificada", "/storage/v1/object/sign/images/%2e%2e/%2E%2E/rest?token=t"),
        ("barra codificada", "/storage/v1/object/sign/images/a%2Fb.jpg?token=t"),
        ("barra invertida", "/storage/v1/object/sign/images/a%5Cb.jpg?token=t"),
        ("byte nulo", "/storage/v1/object/sign/images/a%00.jpg?token=t"),
        ("só o bucket", "/storage/v1/object/sign/images?token=t"),
        ("pasta vazia no meio", "/storage/v1/object/sign/images//a.jpg?token=t"),
        ("sem token", "/storage/v1/object/sign/images/a.jpg"),
        ("token só no caminho", "/storage/v1/object/sign/images/token=a.jpg")]:
    r = c.get(url)
    ok(f"recusa {rotulo}", r.status_code in (400, 404), f"{r.status_code} {url}")
ok("nada recusado chegou ao Storage", len(pedidos) == n)
ok("POST e DELETE não existem", c.post(cam + "?token=t").status_code == 405
   and c.delete(cam + "?token=t").status_code == 405)
ok("outros caminhos do Storage não passam",
   c.get("/storage/v1/object/images/a.jpg?token=t").status_code == 404
   and c.get("/storage/v1/bucket?token=t").status_code == 404 and len(pedidos) == n)

sub = "/storage/v1/object/upload/sign/images/doc/pages/p001.jpg?token=up.tk"
r = c.put(sub, content=b"\xff\xd8imagem", headers={"Content-Type": "image/jpeg", "x-upsert": "true",
                                                    "Cookie": "s=1"})
p = pedidos[-1]
ok("sobe: repassa corpo, tipo e upsert", r.status_code == 200 and p["metodo"] == "PUT"
   and p["corpo"] == b"\xff\xd8imagem" and p["cab"]["content-type"] == "image/jpeg"
   and p["cab"]["x-upsert"] == "true" and "cookie" not in p["cab"] and p["alvo"] == sub)
ok("sobe: devolve a resposta do Storage", r.json() == {"Key": "images/x"})
n = len(pedidos)
r = c.put(sub, content=b"x", headers={"Content-Length": str(A.LIMITE_ENVIO + 1)})
ok("sobe: acima de 100 MB é recusado antes", r.status_code == 413 and len(pedidos) == n)
ok("sobe: bucket desconhecido", c.put("/storage/v1/object/upload/sign/outro/a.jpg?token=t",
                                      content=b"x").status_code == 400 and len(pedidos) == n)
ok("sobe: GET no caminho de subir não existe", c.get(sub).status_code in (404, 405) and len(pedidos) == n)


async def caiu(req):
    raise httpx.ConnectError("recusado")

A._cli = httpx.AsyncClient(transport=httpx.MockTransport(caiu), base_url=INTERNA)
ok("Storage fora do ar vira 502", c.get(cam + "?token=t").status_code == 502
   and c.put(sub, content=b"x").status_code == 502)
A.PUBLICA = ""
ok("sem SUPABASE_URL_PUBLICA (nuvem) as rotas não existem", c.get(cam + "?token=t").status_code == 404
   and c.put(sub, content=b"x").status_code == 404)
ok("e publica não mexe", A.publica(u) == u)
A.PUBLICA = SITE

# ───────────────────── as URLs que a API entrega ────────────────────────────


class Balde:
    def __init__(self, nome): self.nome = nome

    def create_signed_url(self, c, _):
        return {"signedURL": f"{INTERNA}/storage/v1/object/sign/{self.nome}/{c}?token=t1"}

    def create_signed_urls(self, cs, _):
        return [{"path": c, "signedURL": f"{INTERNA}/storage/v1/object/sign/{self.nome}/{c}?token=t2"} for c in cs]

    def create_signed_upload_url(self, c, _):
        return {"signed_url": f"{INTERNA}/storage/v1/object/upload/sign/{self.nome}/{c}?token=t3"}


class Consulta:
    def __init__(self, linhas): self.linhas = linhas

    def __getattr__(self, _): return lambda *a, **k: self

    def execute(self): return type("R", (), {"data": self.linhas})


class SupabaseFalso:
    storage = type("S", (), {"from_": staticmethod(lambda n: Balde(n))})()

    def table(self, t): return Consulta([{"pdf_file": "doc a.pdf", "id": "1"}])


from api import auth, extracao, main as M, redis_rag  # noqa: E402

M.sb = SupabaseFalso()
# o Storage falso ainda é o que "caiu": 502 prova que o pedido chegou à ponte
ok("a API de verdade leva /storage/v1 à ponte",
   TestClient(M.app).get(cam + "?token=t").status_code == 502)
ok("imagem: URL pelo site", M._signed("doc/pages/p001.jpg")
   == f"{SITE}/storage/v1/object/sign/images/doc/pages/p001.jpg?token=t1")
ok("imagens em lote: URL pelo site", M._signed_lote(["a.jpg", "b.jpg"])
   == {"a.jpg": f"{SITE}/storage/v1/object/sign/images/a.jpg?token=t2",
       "b.jpg": f"{SITE}/storage/v1/object/sign/images/b.jpg?token=t2"})
urls = extracao.urls_de_envio(M.sb, "doc", ["pages/p001.jpg", "figures/p3-b2.jpg"])
ok("envio do Colab: URL pelo site", urls == {
   "pages/p001.jpg": f"{SITE}/storage/v1/object/upload/sign/images/doc/pages/p001.jpg?token=t3",
   "figures/p3-b2.jpg": f"{SITE}/storage/v1/object/upload/sign/images/doc/figuras/p3-b2.jpg?token=t3"})
auth.usuario_do = lambda pedido, _: ({"id": "1", "email": "a@b", "nome": "a", "cargo": "admin"}
                                     if "X-Cargo" in pedido.headers else None)
redis_rag.vivo = lambda: "ok"
cm = TestClient(M.app)
r = cm.get("/api/document/00000000-0000-4000-8000-000000000001/pdf", headers={"X-Cargo": "admin"})
ok("PDF: URL pelo site", r.status_code == 200
   and r.json()["url"] == f"{SITE}/storage/v1/object/sign/pdfs/doc a.pdf?token=t1", r.text)
r = cm.get("/api/health")
ok("health diz que o Supabase é o local", r.status_code == 200 and r.json()["supabase_onde"] == "local", r.text)

# ──────────────────────────── migrar_storage ────────────────────────────────
import migrar_storage as MS  # noqa: E402


class LadoFalso:
    def __init__(self, rotulo, baldes=None, opcoes=None):
        self.rotulo = rotulo
        self.a = baldes or {}            # bucket -> nome -> (bytes, tipo, cache)
        self.op = opcoes or {b: {"public": False} for b in self.a}
        self.subidas, self.baixadas, self.apagadas = 0, 0, []

    def buckets(self): return {b: dict(o) for b, o in self.op.items()}

    def garantir_bucket(self, nome, opcoes, existentes):
        estado = "criado" if nome not in existentes else ("ajustado" if existentes[nome] != opcoes else "igual")
        self.op[nome] = dict(opcoes)
        self.a.setdefault(nome, {})
        return estado

    def listar(self, b):
        return {n: MS.Arquivo(n, len(d), t, c) for n, (d, t, c) in self.a.get(b, {}).items()}

    def baixar(self, b, n):
        self.baixadas += 1
        if n.endswith("quebra.jpg"):
            raise RuntimeError("timeout")
        if n in getattr(self, "cai_uma_vez", set()):
            self.cai_uma_vez.discard(n)
            raise RuntimeError("Server disconnected")
        return self.a[b][n][0]

    def subir(self, b, arq, dados):
        self.subidas += 1
        self.a[b][arq.nome] = (dados, arq.tipo, arq.cache)

    def apagar(self, b, nomes):
        self.apagadas += nomes
        for n in nomes:
            self.a[b].pop(n)


def acervo():
    imgs = {f"doc{i}/pages/p{j:03}.jpg": (f"img {i} {j}".encode() * 50, "image/jpeg", "3600")
            for i in range(30) for j in range(1, 8)}
    imgs["doc0/figuras/p1-b2.jpg"] = (b"recorte", "image/jpeg", "3600")
    pdfs = {f"doc{i}.pdf": (b"%PDF" + bytes([i]) * 900, "application/pdf", "3600") for i in range(30)}
    return {"images": imgs, "pdfs": pdfs}


orig = LadoFalso("nuvem", acervo(), {"images": {"public": False}, "pdfs": {"public": False, "file_size_limit": 52428800}})
dest = LadoFalso("local", {})
dest.op = {}
saida = calado(lambda: ok("primeira cópia bate", MS.rodar(orig, dest, amostra=10)))
ok("criou os dois buckets com as opções da origem", dest.op == orig.op, dest.op)
ok("copiou tudo com tipo e cache", dest.a == orig.a)
ok("contou o que copiou", "a copiar: 211" in saida and "a copiar: 30" in saida, saida)
dest.subidas = 0
saida = calado(lambda: ok("segunda rodada bate", MS.rodar(orig, dest, amostra=0)))
ok("segunda rodada não sobe nada", dest.subidas == 0 and "a copiar: 0" in saida)
orig.a["images"]["doc1/pages/p001.jpg"] = (b"refeito, maior que antes " * 99, "image/jpeg", "3600")
orig.a["images"]["doc99/pages/p001.jpg"] = (b"novo", "image/jpeg", "3600")
saiu = orig.a["images"].pop("doc2/pages/p002.jpg")
saida = calado(lambda: ok("sobra no destino: não bate sem --apagar-sobras", not MS.rodar(orig, dest, amostra=0)))
ok("subiu só o novo e o que mudou de tamanho", dest.subidas == 2 and "a copiar: 2" in saida, saida)
ok("e mostra o que sobra", "sobram: doc2/pages/p002.jpg" in saida)
saida = calado(lambda: ok("com --apagar-sobras bate", MS.rodar(orig, dest, apagar_sobras=True, amostra=0)))
ok("apagou só a sobra", dest.apagadas == ["doc2/pages/p002.jpg"] and dest.a == orig.a)
dest.subidas, dest.baixadas = 0, 0
dest.a["pdfs"]["doc3.pdf"] = (b"%PDF" + b"x" * 900, "application/pdf", "3600")    # mesmo tamanho, outro conteúdo
saida = calado(lambda: ok("--conferir com conteúdo trocado não bate", not MS.rodar(orig, dest, so_conferir=True, amostra=500)))
ok("--conferir não escreve nada", dest.subidas == 0 and dest.apagadas == ["doc2/pages/p002.jpg"])
ok("a amostra byte a byte acha o arquivo trocado", "DIFERENTES: doc3.pdf" in saida, saida)
dest.a["pdfs"]["doc3.pdf"] = orig.a["pdfs"]["doc3.pdf"]
MS.ESPERA = 0
orig.a["images"]["doc5/pages/quebra.jpg"] = (b"x", "image/jpeg", "3600")
antes = orig.baixadas
saida = calado(lambda: ok("erro de download aparece e não bate", not MS.rodar(orig, dest, amostra=0)))
ok("lista o arquivo que falhou e segue", "ERRO doc5/pages/quebra.jpg: timeout" in saida, saida)
ok("tentou 3 vezes antes de desistir", orig.baixadas - antes == MS.TENTATIVAS)
del orig.a["images"]["doc5/pages/quebra.jpg"]
orig.a["images"]["doc6/pages/p001.jpg"] = (b"cai", "image/jpeg", "3600")
orig.cai_uma_vez = {"doc6/pages/p001.jpg"}
saida = calado(lambda: ok("conexão que cai uma vez: copia na segunda tentativa", MS.rodar(orig, dest, amostra=0)))
ok("e não lista como erro", "ERRO" not in saida and dest.a["images"]["doc6/pages/p001.jpg"][0] == b"cai", saida)
dest.op["pdfs"] = {"public": True}
calado(lambda: MS.rodar(orig, dest, amostra=0))
ok("bucket com opção diferente é ajustado", dest.op["pdfs"] == orig.op["pdfs"])

# o Lado de verdade, com o cliente do Supabase substituído


class ApiBucket:
    def __init__(self, arvore): self.arvore, self.listagens = arvore, []

    def list(self, pasta, op):
        self.listagens.append((pasta, op["offset"]))
        filhos = sorted({k[len(pasta) + 1 if pasta else 0:].split("/")[0] for k in self.arvore
                         if (k.startswith(pasta + "/") if pasta else True)})
        itens = []
        for nome in filhos:
            cheio = f"{pasta}/{nome}" if pasta else nome
            if cheio in self.arvore:
                itens.append({"id": "u", "name": nome, "metadata": {
                    "size": len(self.arvore[cheio]), "mimetype": "image/jpeg", "cacheControl": "max-age=600"}})
            else:
                itens.append({"id": None, "name": nome, "metadata": None})
        return itens[op["offset"]:op["offset"] + op["limit"]]


arvore = {f"d{i}/pages/p{j:04}.jpg": b"x" * (j % 7) for i in range(3) for j in range(2500 if i == 0 else 3)}
arvore["solto.txt"] = b"abc"
ab = ApiBucket(arvore)
lado = MS.Lado.__new__(MS.Lado)
lado.sb = type("C", (), {"storage": type("S", (), {"from_": staticmethod(lambda b: ab)})()})()
lista = lado.listar("images")
ok("lista desce nas pastas e pagina de 1000 em 1000", set(lista) == set(arvore)
   and ("d0/pages", 2000) in ab.listagens, len(lista))
ok("tamanho, tipo e cache em segundos", lista["d0/pages/p0006.jpg"] == MS.Arquivo("d0/pages/p0006.jpg", 6, "image/jpeg", "600"))
subidos = []
lado.sb.storage.from_ = staticmethod(lambda b: type("B", (), {"upload": lambda s, *a: subidos.append(a)})())
lado.subir("images", MS.Arquivo("a.jpg", 1, "image/png", "600"), b"z")
ok("sobe com tipo, cache e upsert", subidos == [("a.jpg", b"z", {"content-type": "image/png",
                                                                 "cache-control": "600", "upsert": "true"})])
ok("cache: max-age=3600 vira 3600; vazio vira 3600", MS._cache_em_segundos("max-age=3600") == "3600"
   and MS._cache_em_segundos(None) == "3600" and MS._cache_em_segundos("no-cache") == "3600")
bks = [type("B", (), {"id": "images", "public": False, "file_size_limit": None, "allowed_mime_types": None})(),
       type("B", (), {"id": "pdfs", "public": True, "file_size_limit": 10, "allowed_mime_types": ["application/pdf"]})()]
lado.sb.storage.list_buckets = lambda: bks
ok("buckets sem os campos vazios", lado.buckets() == {"images": {"public": False}, "pdfs": {
   "public": True, "file_size_limit": 10, "allowed_mime_types": ["application/pdf"]}})

nuvem = {"SUPABASE_URL": "https://abcd.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "sb_secret_X",
         "SUPA_SERVICE_KEY": "jwt.local"}
ok("antes da troca: origem é SUPABASE_*", MS.lados_do_ambiente(nuvem)
   == ("https://abcd.supabase.co", "sb_secret_X", INTERNA, "jwt.local"))
depois = {"SUPABASE_URL": INTERNA, "SUPABASE_SERVICE_ROLE_KEY": "jwt.local", "SUPA_SERVICE_KEY": "jwt.local",
          "NUVEM_SUPABASE_URL": "https://abcd.supabase.co", "NUVEM_SUPABASE_SERVICE_ROLE_KEY": "sb_secret_X"}
ok("depois da troca: origem é NUVEM_*", MS.lados_do_ambiente(depois)[:2] == ("https://abcd.supabase.co", "sb_secret_X"))
levanta("depois da troca sem NUVEM_*: recusa copiar do local para o local",
        lambda: MS.lados_do_ambiente({**depois, "NUVEM_SUPABASE_URL": ""}), "mesmo endereço")
levanta("origem que não é a nuvem é recusada",
        lambda: MS.lados_do_ambiente({**nuvem, "SUPABASE_URL": "http://outro:8000"}), "não é o Supabase Cloud")
levanta("sem a chave do destino", lambda: MS.lados_do_ambiente({**nuvem, "SUPA_SERVICE_KEY": ""}), "SUPA_SERVICE_KEY")

# ── init do banco: ALTER em papel que não existe derruba a primeira subida ──
import re  # noqa: E402
USADOS = {"authenticator", "supabase_auth_admin", "supabase_storage_admin"}
dentro_do_if, soltos, protegidos = False, set(), set()
for linha in (RAIZ / "deploy/supabase/db/roles.sql").read_text(encoding="utf-8").splitlines():
    linha = linha.strip()
    if linha.startswith("\\if"):
        dentro_do_if = True
    elif linha.startswith("\\endif"):
        dentro_do_if = False
    elif (m := re.match(r"ALTER USER (\w+)", linha)):
        (protegidos if dentro_do_if else soltos).add(m.group(1))
ok("roles.sql: sem condição só os três papéis que o compose sobe", soltos == USADOS, str(soltos))
ok("roles.sql: pgbouncer e funções só se existirem",
   protegidos == {"pgbouncer", "supabase_functions_admin"}, str(protegidos))
ok("roles.sql: cada \\if com seu \\endif", not dentro_do_if)

asyncio.run(A._cli.aclose())
print(f"OK: {feitas} conferências")
