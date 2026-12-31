"""
Testa pai e filho, o Redis e a API de recuperação, do pacote à leitura, sem rede.

    pip install fakeredis langchain-text-splitters
    python scripts/testar_pais.py

Redis, Qdrant e Supabase são simulados em memória; o chunker, o LangChain, a
montagem do pacote, o rodar_vetorizacao.py (com um modelo falso no lugar do
Qwen), a importação, a confirmação e as rotas são os de verdade.
"""
import io
import json
import os
import random
import re
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

TMP = Path(tempfile.mkdtemp())
# antes do load_dotenv do api.main, que não sobrescreve o que já existe: nenhum
# endereço real chega a ser usado
os.environ.update(SUPABASE_URL="http://127.0.0.1:9", SUPABASE_ANON_KEY="x",
                  SUPABASE_SERVICE_ROLE_KEY="x", QDRANT_URL_EXTERNO="http://127.0.0.1:9",
                  QDRANT_URL="http://127.0.0.1:9", QDRANT_API_KEY="x", WORKER_TOKEN="",
                  REDIS_URL="redis://127.0.0.1:9/0", SB100_DIR=str(TMP), SB100_EMBEDDER=str(TMP / "emb.py"))
(TMP / "emb.py").write_text('''
import array, base64, hashlib
class Embedder:
    modelos = {"denso": "Qwen/Qwen3-Embedding-0.6B",
               "esparso": "opensearch-project/opensearch-neural-sparse-encoding-doc-v2-distill"}
    def __init__(self, lote=32): pass
    def _v(self, t):
        d = hashlib.sha256(t.encode()).digest()
        return [(d[i % 32] + 1) / 256 for i in range(1024)]
    def denso(self, ts): return [base64.b64encode(array.array("f", self._v(t)).tobytes()).decode() for t in ts]
    def esparso(self, ts): return [{"indices": [1], "values": [1.0]} for _ in ts]
    def matriz(self, ts):
        import numpy as np
        return np.array([self._v(t) for t in ts], "float32")
''', encoding="utf-8")

import fakeredis  # noqa: E402

from api import chunker, redis_rag, remocao, vetorizacao as V  # noqa: E402

feitas = 0


def ok(nome, cond, extra=""):
    global feitas
    if not cond:
        print(f"FALHOU: {nome} {extra}"); sys.exit(1)
    feitas += 1


def levanta(nome, tipo, f, trecho=""):
    try:
        f()
    except tipo as e:
        ok(nome, trecho in str(e), repr(str(e)))
        return
    ok(nome, False, "não levantou erro")


# ───────────────────────── serviços simulados ───────────────────────────────

class Redis:
    servidor = fakeredis.FakeServer()
    r = fakeredis.FakeRedis(server=servidor)

    @classmethod
    def ligado(cls, sim):
        cls.servidor.connected = sim


Redis.r.info = lambda: {"used_memory": 12 * 2**20, "maxmemory": 2 * 2**30}     # o fakeredis não tem INFO
redis_rag._cliente = Redis.r


class NaHora:                            # a carga em segundo plano roda na hora
    def __init__(self, target, daemon): self.start = target


redis_rag.threading = type("threading", (), {"Thread": NaHora})


class Qdrant:
    def __init__(self):
        self.c = {}

    def _passa(self, pl, f):
        um = lambda c: (pl.get(c["key"]) == c["match"]["value"] if "value" in c["match"]  # noqa: E731
                        else pl.get(c["key"]) in c["match"]["any"])
        return (all(map(um, f.get("must", []))) and (not f.get("should") or any(map(um, f["should"]))))

    def req(self, metodo, caminho, json=None, **_):
        p = caminho.strip("/").split("/")
        if len(p) == 1:
            return {"result": {"collections": [{"name": n} for n in self.c]}}
        nome, resto = p[1], "/".join(p[2:])
        if metodo == "PUT" and not resto:
            self.c[nome] = {"params": json, "meta": {}, "pts": {}}
            return {}
        if nome not in self.c:
            raise RuntimeError("Qdrant 404: não existe")
        c = self.c[nome]
        if metodo == "PATCH":
            c["meta"].update(json["metadata"]); return {}
        if metodo == "GET":
            return {"result": {"points_count": len(c["pts"]), "config": {
                "metadata": c["meta"], "params": {"vectors": c["params"]["vectors"],
                                                  "sparse_vectors": c["params"]["sparse_vectors"]}}}}
        if resto == "index":
            return {}
        if resto == "points":
            for x in json["points"]:
                assert len(x["vector"][V.NOME_DENSO]) == V.DIM
                c["pts"][x["id"]] = x["payload"]
            return {}
        acha = {i: pl for i, pl in c["pts"].items() if self._passa(pl, (json or {}).get("filter") or {})}
        if resto == "points/count":
            return {"result": {"count": len(acha)}}
        if resto == "points/delete":
            for i in acha:
                del c["pts"][i]
            return {}
        if resto == "points/scroll":
            ini, n = json.get("offset") or 0, json["limit"]
            l = list(acha.items())
            return {"result": {"points": [{"id": i, "payload": pl} for i, pl in l[ini:ini + n]],
                               "next_page_offset": ini + n if ini + n < len(l) else None}}
        raise AssertionError((metodo, caminho))


SORTE = random.Random(5)


class Consulta:
    def __init__(self, banco, t):
        self.b, self.t, self.f, self.op, self.r = banco, t, [], ("select", None), None
        self.o, self.pag = [], False

    def select(self, *_, **__): return self
    def order(self, k, **_): self.o.append(k); return self
    def limit(self, n): self.r = (0, n - 1); return self
    def range(self, a, b): self.r, self.pag = (a, b), True; return self
    def eq(self, k, v): self.f.append(lambda x: x.get(k) == v); return self
    def in_(self, k, v): self.f.append(lambda x: x.get(k) in v); return self
    def update(self, v): self.op = ("update", v); return self
    def delete(self): self.op = ("delete", None); return self
    def insert(self, v): self.b.setdefault(self.t, []).append(v); return self
    def upsert(self, v, **_): self.op = ("upsert", v); return self

    def execute(self):
        ls = self.b.setdefault(self.t, [])
        acha = [x for x in ls if all(f(x) for f in self.f)]
        if self.op[0] == "update":
            [x.update(self.op[1]) for x in acha]
        elif self.op[0] == "delete":
            self.b[self.t] = [x for x in ls if x not in acha]
        elif self.op[0] == "upsert":
            v = self.op[1]
            ls[:] = [x for x in ls if (x["pdf_id"], x.get("collection")) != (v["pdf_id"], v.get("collection"))] + [v]
        n = len(acha)
        for k in reversed(self.o):
            acha.sort(key=lambda x: str(x.get(k) or ""))
        if self.pag and not self.o:      # como o PostgREST: sem order, cada página vem numa ordem
            SORTE.shuffle(acha)
        if self.r:
            acha = acha[self.r[0]:self.r[1] + 1]
        return type("R", (), {"data": json.loads(json.dumps(acha)), "count": n})


class Balde:
    def __init__(self): self.a, self.lidas = {}, 0

    def list(self, pasta, op):
        l = [{"id": "x", "name": c.split("/")[-1], "metadata": {"size": len(d), "eTag": str(hash(d))}}
             for c, d in sorted(self.a.items()) if c.rsplit("/", 1)[0] == pasta]
        return l[op["offset"]:op["offset"] + op["limit"]]

    def download(self, c):
        if c not in self.a:
            raise Exception("{'statusCode': 404, 'error': 'not_found', 'message': 'Object not found'}")
        self.lidas += 1
        return self.a[c]

    def remove(self, cs): [self.a.pop(c, None) for c in cs]

    def create_signed_urls(self, cs, _):
        return [{"path": c, "signedURL": f"https://assinada/{c}" if c in self.a else None} for c in cs]


class Supabase:
    def __init__(self):
        self.b, self.baldes = {}, {"images": Balde(), "pdfs": Balde()}
        self.storage = type("S", (), {"from_": lambda s, n: self.baldes[n]})()

    def table(self, t): return Consulta(self.b, t)


Q, sb = Qdrant(), Supabase()
V._req = Q.req
IMG = sb.baldes["images"]

# ───────────────────────────── documentos ───────────────────────────────────

FRASE = "O nitrogênio aplicado na dose {} aumentou a produção de frutos em relação à testemunha. "


def corpo(i, n):
    return "".join(FRASE.format(i * 100 + k) for k in range(n)).strip()


def documento(pasta, rotulos=True):
    """9 blocos numa página, 6 noutra: título, resumo curto, duas seções, tabela,
    gráfico bom, gráfico recusado, cabeçalho da revista no meio da seção."""
    t = lambda i, pg, md, rot, **k: {"id": f"p{pg}-b{i}", "tipo": "texto", "md": md,       # noqa: E731
                                     **({"rotulo": rot} if rotulos and rot else {}), **k}
    return {1: [t(0, 1, "Adubação nitrogenada em laranjeiras", "titulo"),
                t(1, 1, "Fulano de Tal e Beltrana de Souza", "texto"),
                t(2, 1, "RESUMO", "titulo"), t(3, 1, corpo(1, 6), "texto"),
                t(4, 1, "2 MATERIAL E MÉTODOS", "titulo"), t(5, 1, "2.1 Área experimental", "titulo"),
                t(6, 1, corpo(2, 8), "texto"),
                {"id": "p1-b7", "tipo": "tabela", "md": "<table><tr><td>Dose</td><td>t/ha</td></tr>"
                                                        "<tr><td>100</td><td>32</td></tr></table>"},
                t(8, 1, "Revista Brasileira de Fruticultura 12", "margem")],
            2: [t(0, 2, corpo(3, 10), "texto"), t(1, 2, "RESULTADOS E DISCUSSÃO", "titulo"),
                *[t(k, 2, corpo(k + 3, 14), "texto") for k in range(2, 8)],
                {"id": "p2-b8", "tipo": "grafico", "md": "Line chart of yield by dose", "caption": "Figura 1",
                 "fig": f"{pasta}/figuras/p2-b8.jpg"},
                {"id": "p2-b9", "tipo": "grafico", "md": "Bar chart", "fig": "figures/p2-b9.jpg"},
                t(10, 2, "Conclusões", "titulo"), t(11, 2, corpo(20, 2), "texto")]}


def cadastrar(pasta, rotulos=True):
    pid = str(uuid.uuid4())
    sb.b.setdefault("pdfs", []).append({"id": pid, "pdf_file": f"{pasta}.pdf", "total_pages": 2, "extracted": True,
                                        "document_url": f"{pasta}.pdf"})
    sb.b.setdefault("article_metadata", []).append({"pdf_id": pid, "title": f"Título de {pasta}"})
    for n, bs in documento(pasta, rotulos).items():
        for b in bs:
            sb.b.setdefault("page_blocks", []).append({"id": str(uuid.uuid4()), "pdf_id": pid, "page_number": n,
                                                       "block_type": b["tipo"], "markdown_text": b["md"], "layout": b})
        c = f"{pasta}/pages/p00{n}.jpg"
        sb.b.setdefault("page_images", []).append({"pdf_id": pid, "page_number": n, "image_file": c})
        IMG.a[c] = b"\xff\xd8pagina" + c.encode()
    IMG.a[f"{pasta}/figuras/p2-b8.jpg"] = b"\xff\xd8figura" + pasta.encode()
    return pid


A, B = cadastrar("artigo-a"), cadastrar("artigo-b", rotulos=False)

# ─────────────────────────────── divisão ────────────────────────────────────

pgs = V.paginas_do_documento(sb, A)[0]
pais = chunker.gerar_pais(pgs)
ok("pais entre o mínimo e o máximo", all(chunker.PAI_MIN <= len(p["texto"]) + 2 and
                                         len(p["texto"]) <= chunker.PAI_MAX + chunker.PAI_MIN for p in pais),
   [len(p["texto"]) for p in pais])
ok("texto do cabeçalho da revista fica fora", not any("Revista Brasileira" in p["texto"] for p in pais))
juntos = "\n\n".join(p["texto"] for p in pais)
ok("nenhum outro bloco se perde", all(chunker._limpo(b["md"]) in juntos for pg in pgs for b in pg["blocos"]
                                      if b["tipo"] == "texto" and b.get("rotulo") != "margem"))
ok("título com subtítulo não vira pai sozinho",
   [p for p in pais if "2 MATERIAL E MÉTODOS" in p["titulos"]][0]["titulos"][:2]
   == ["2 MATERIAL E MÉTODOS", "2.1 Área experimental"])
res = [p for p in pais if p["secao"] == "RESULTADOS E DISCUSSÃO"]
ok("seção longa é dividida e mantém o nome", len(res) >= 2)
ok("conclusão curta fica com a seção de trás", "Conclusões" in pais[-1]["titulos"] and pais[-1]["secao"] != "Conclusões")
metodos = [p for p in pais if p["tabelas"]]
ok("tabela vai para a seção onde aparece", len(metodos) == 1 and metodos[0]["secao"].startswith("2"))
figs = [f for p in pais for f in p["figuras"]]
ok("gráfico aceito leva o caminho da imagem; o recusado não entra",
   [f["imagem"] for f in figs] == ["artigo-a/figuras/p2-b8.jpg"])
ok("sem rótulo, a forma do bloco acha as seções",
   {p["secao"] for p in chunker.gerar_pais(V.paginas_do_documento(sb, B)[0])} >= {"RESULTADOS E DISCUSSÃO"})
for est in chunker.ESTRATEGIAS:
    emb = None
    if est == "semantic":
        sys.path.insert(0, str(TMP)); import emb as _e; emb = _e.Embedder().matriz
    for tam in chunker.TAMANHOS:
        fs = chunker.gerar_chunks(pgs, tam, chunker.sobreposicao_de(tam, 20), est, emb, pais="secao")
        ok(f"{est}/{tam}: todo filho cabe no seu pai",
           all(c["pai"] is not None and (c["tipo"] != "texto" or c["texto"] in pais[c["pai"]]["texto"]) for c in fs))
levanta("coleção antiga não aceita pai e filho", ValueError, lambda: chunker.gerar_chunks(pgs, pais="secao"))
ok("documento vazio não tem pai", chunker.gerar_pais([]) == [] and chunker.gerar_chunks([], 1024, 205, "recursive", pais="secao") == [])
so_fig = [{"n": 1, "blocos": [{"id": "p1-b0", "tipo": "foto", "md": "a photo", "fig": "x/figuras/p1-b0.jpg"}]}]
ok("documento só de figura: filho sem pai, sem erro",
   chunker.gerar_chunks(so_fig, 1024, 205, "recursive", pais="secao")[0]["pai"] is None)

# o que já existe não muda: ids congelados
ok("id dos pontos das coleções antigas", chunker.id_do_ponto("sb100", "pdf", 3)
   == str(uuid.uuid5(chunker._NS, "sb100|pdf|3|sb100-chunker-1")))
ok("id dos pontos das coleções do LangChain", chunker.id_do_ponto("c", "pdf", 3, "struct")
   == str(uuid.uuid5(chunker._NS, "c|pdf|3|sb100-chunker-2-struct")))

# ─────────────────────── pacote: o pai nasce antes ──────────────────────────

V.criar_colecao("pais_teste", "coleção de teste com pai e filho", "eu", "recursive", 1024, 20, "secao")
V.criar_colecao("sem_pais", "coleção de teste sem pai e filho", "eu", "recursive", 1024, 20, "")
V.criar_colecao("padrao", "coleção criada sem escolher")
ok("o pai e filho fica no metadado da coleção", Q.c["pais_teste"]["meta"]["pais"] == "secao"
   and "pais" not in Q.c["sem_pais"]["meta"])
ok("coleção criada sem escolher nasce com pai e filho", Q.c.pop("padrao")["meta"].get("pais") == "secao")
levanta("tipo de pai desconhecido", ValueError, lambda: V.criar_colecao("outra", "descrição qualquer", pais="pagina"))

Redis.ligado(False)
levanta("Redis fora: não sai pacote com pai e filho", redis_rag.RedisFora,
        lambda: V.montar_pacote(sb, "pais_teste", [A], "eu"))
levanta("Redis fora: não cria coleção com pai e filho", ValueError,
        lambda: V.criar_colecao("outra", "descrição qualquer", pais="secao"), "Redis")
ok("Redis fora: coleção comum segue funcionando", V.montar_pacote(sb, "sem_pais", [A], "eu")[1]["documentos"] == 1)
Redis.ligado(True)

dados, resumo = V.montar_pacote(sb, "pais_teste", [A, B], "eu")
ok("os pais estão no Redis e nenhum filho existe ainda",
   len(list(Redis.r.scan_iter("pai:*"))) == resumo["pais"] > 0 and not Q.c["pais_teste"]["pts"])
ok("pai não tem prazo (não pode ser descartado)", all(Redis.r.ttl(k) == -1 for k in Redis.r.scan_iter("pai*")))

# ───────────────────────── GPU: script de verdade ───────────────────────────

sys.argv = ["x"]
from vetorizador import rodar_vetorizacao as G  # noqa: E402

G.Qdrant.__init__ = lambda s, url, chave: None
G.Qdrant.req = lambda s, m, c, **k: Q.req(m, c, **k)


def gpu(dados, *args) -> Path:
    z = TMP / f"pacote_{uuid.uuid4().hex[:6]}.zip"
    z.write_bytes(dados)
    sys.argv = ["rodar_vetorizacao.py", str(z), *args]
    tela, sys.stdout = sys.stdout, io.StringIO()
    try:
        G.main()
    finally:
        sys.stdout = tela
    return TMP / f"vetores_{json.loads(zipfile.ZipFile(z).read('pacote.json'))['pacote']}.zip"


def importar(zipado, **k):
    with tempfile.TemporaryDirectory() as t:
        return V.importar_vetores(sb, V.abrir_vetores(zipado.read_bytes(), Path(t)), **k)


def filhos(col, pid):
    return [p for p in Q.c[col]["pts"].values() if p["pdf_id"] == pid]


def todos_resolvem(col, pid):
    fs = filhos(col, pid)
    ps = redis_rag.ler_pais([f["parentchunk_id"] for f in fs])
    return bool(fs) and all(ps[f["parentchunk_id"]] and (f["tipo"] != "texto" or f["content"] in ps[f["parentchunk_id"]]["texto"])
                            for f in fs)


levanta("outra coleção no lugar da do pacote é recusada", SystemExit,
        lambda: gpu(dados, "--enviar", "--colecao", "sem_pais"), "pais são da coleção")
zA = gpu(dados)                      # sem --enviar: volta pelo site
ok("o zip devolve os pais", "pais.jsonl" in zipfile.ZipFile(zA).namelist())
rel = importar(zA)
ok("importou os dois", len(rel["gravados"]) == 2 and not rel["falhas"], rel)
ok("todo filho acha o pai, e o texto dele está lá", todos_resolvem("pais_teste", A) and todos_resolvem("pais_teste", B))
f = [x for x in filhos("pais_teste", A) if x["tipo"] == "figura"][0]
ok("a figura também aponta para a seção", redis_rag.ler_pais([f["parentchunk_id"]])[f["parentchunk_id"]]["figuras"][0]["imagem"] == f["figura"])

comum = V.montar_pacote(sb, "sem_pais", [A], "eu")[0]
ok("pacote comum não leva pai", not any("pais" in n for n in zipfile.ZipFile(io.BytesIO(comum)).namelist()))
importar(gpu(comum))
ok("coleção comum não ganha parentchunk_id", filhos("sem_pais", A) and not any("parentchunk_id" in x for x in filhos("sem_pais", A)))
levanta("vetores comuns não entram na coleção com pai e filho", ValueError,
        lambda: importar(gpu(comum), colecao="pais_teste"), "pai e filho")

# ─────────────────────── Redis perdeu os pais ───────────────────────────────

Redis.r.flushall()
rel = importar(zA, substituir=True)
ok("os pais voltam pelo zip", len(rel["gravados"]) == 2 and todos_resolvem("pais_teste", A))

with tempfile.TemporaryDirectory() as t:         # zip com o texto de um pai trocado
    pasta = V.abrir_vetores(zA.read_bytes(), Path(t))
    ls = [json.loads(x) for x in open(pasta / "pais.jsonl", encoding="utf-8")]
    ls[0]["texto"] = "texto trocado à mão"
    (pasta / "pais.jsonl").write_text("\n".join(map(json.dumps, ls)), encoding="utf-8")
    Redis.r.flushall()
    V.importar_vetores(sb, pasta, substituir=True)
ok("pai adulterado no zip é ignorado e refeito dos blocos", todos_resolvem("pais_teste", A))

# ──────────────── envio direto da GPU, confirmação e edição ─────────────────

antes = {f["parentchunk_id"] for f in filhos("pais_teste", A)}
bloco = next(b for b in sb.b["page_blocks"] if b["pdf_id"] == A and b["layout"]["id"] == "p1-b3")
original = bloco["layout"]["md"]
bloco["layout"]["md"] = original + " Frase corrigida pela curadoria."
novo, _ = V.montar_pacote(sb, "pais_teste", [A], "eu")
ok("corrigir o texto não troca o pai dos filhos que já existem", todos_resolvem("pais_teste", A)
   and antes == {f["parentchunk_id"] for f in filhos("pais_teste", A)})
time.sleep(1.1)                       # a confirmação compara horários com precisão de segundo
gpu(novo, "--enviar", "--substituir")
depois = {f["parentchunk_id"] for f in filhos("pais_teste", A)}
ok("vetorizado de novo, aponta para os pais novos", depois != antes and todos_resolvem("pais_teste", A))
rel = V.confirmar(sb, "pais_teste", [A])
ok("confirmou", len(rel["confirmados"]) == 1, rel)
ok("pai recente sem filho fica (pode ser de outro pacote)", not redis_rag.faltando(antes))
for i in antes | depois:
    Redis.r.zadd(f"pais:pais_teste:{A}", {i: time.time() - 8 * 86400})
redis_rag.podar_pais("pais_teste", A, depois)
ok("pai velho sem filho sai; os usados ficam",
   redis_rag.faltando(antes | depois) == antes - depois and antes - depois)

Redis.r.flushall()
ok("sumiram do Redis: refaz dos blocos", V.refazer_pais(sb, "pais_teste", A, redis_rag.faltando(depois)) == set()
   and todos_resolvem("pais_teste", A))
sb.b["vectorizations"] = []
Redis.r.flushall()
bloco["layout"]["md"] = original
rel = V.confirmar(sb, "pais_teste", [A])
ok("sumiram e o texto mudou: não confirma", not rel["confirmados"] and "vetorize de novo" in rel["recusados"][0]["motivo"], rel)

# código da GPU diferente do site
velho = chunker.PAI_MAX
pac, _ = V.montar_pacote(sb, "pais_teste", [A], "eu")
chunker.PAI_MAX = 2000
levanta("GPU com outra versão do corte é barrada", SystemExit, lambda: gpu(pac), "versões diferentes")
chunker.PAI_MAX = velho

# ─────────────────────────────── imagens ────────────────────────────────────

baixar = IMG.download
fig, IMG.lidas = "artigo-a/figuras/p2-b8.jpg", 0
um, dois = redis_rag.imagem(fig, baixar), redis_rag.imagem(fig, baixar)
ok("primeira leitura vem do bucket, a segunda do Redis", (um[2], dois[2], IMG.lidas) == (False, True, 1)
   and um[0] == dois[0] == IMG.a[fig] and dois[1] == "image/jpeg")
ok("imagem tem prazo (pode ser descartada)", 0 < Redis.r.ttl(f"img:{fig}") <= redis_rag.PRAZO_IMAGEM)
for ruim in ("../segredo/pages/a.jpg", "a/outra/b.jpg", "a/pages/../../b.jpg", "a/pages/b.txt", "", "a\\pages\\b.jpg"):
    levanta(f"caminho recusado: {ruim!r}", ValueError, lambda r=ruim: redis_rag.imagem(r, baixar))
Redis.ligado(False)
ok("Redis fora: a imagem vem do bucket", redis_rag.imagem(fig, baixar)[0] == IMG.a[fig])
ok("Redis fora: a página também", redis_rag.caminho_da_pagina(sb, A, 2) == "artigo-a/pages/p002.jpg")
Redis.ligado(True)

Redis.r.delete(*Redis.r.scan_iter("img:*"))
r = redis_rag.carregar_imagens(sb, "artigo-a")
ok("carga do documento", r["baixadas"] == 3 and not r["falhas"], r)
# sem ler nenhuma: a leitura renova o prazo e esconderia a falta dele
ok("imagem carregada e nunca lida também tem prazo", all(Redis.r.ttl(k) > 0 for k in Redis.r.scan_iter("img:*")))
r = redis_rag.carregar_imagens(sb, "artigo-a")
ok("repetir não baixa nada", (r["baixadas"], r["ja_estavam"]) == (0, 3), r)
IMG.a[fig] = b"\xff\xd8recorte refeito"
saiu = IMG.a.pop("artigo-a/pages/p001.jpg")
r = redis_rag.carregar_imagens(sb, "artigo-a")
ok("só a que mudou é baixada e a que saiu é retirada", (r["baixadas"], r["retiradas"]) == (1, 1), r)
ok("e a nova é a que sai", redis_rag.imagem(fig, baixar) == (IMG.a[fig], "image/jpeg", True))
redis_rag.carregar_imagens(sb, "artigo-b")
IMG.a["artigo-a/pages/p001.jpg"] = saiu        # a extração nova traz a página de volta
IMG.a[fig] = b"\xff\xd8extraido de novo"
redis_rag.documento_mudou(sb, "artigo-a", A)
ok("extração nova troca as imagens sozinha", redis_rag.imagem(fig, baixar)[::2] == (IMG.a[fig], True))

# ──────────────────────────────── rotas ─────────────────────────────────────

from fastapi.testclient import TestClient  # noqa: E402

from api import auth, main as M  # noqa: E402

ok("e pela rota do site também", M.NovaColecao(nome="x").pais == "secao")

M.sb = sb
auth.usuario_do = lambda pedido, _: ({"id": "1", "email": "a@b", "nome": "a", "cargo": pedido.headers["X-Cargo"]}
                                     if "X-Cargo" in pedido.headers else None)
V.montar_pacote(sb, "pais_teste", [A], "eu")
cli, adm = TestClient(M.app), {"X-Cargo": "admin"}

for cargo in ("leitor", "curador", auth.SO_AVALIACAO):
    ok(f"{cargo} não gera, não lista e não revoga chave",
       {cli.post("/api/rag/chaves", headers={"X-Cargo": cargo}, json={"nome": "alguém"}).status_code,
        cli.get("/api/rag/chaves", headers={"X-Cargo": cargo}).status_code,
        cli.delete("/api/rag/chaves/x", headers={"X-Cargo": cargo}).status_code} == {403})
ok("chave sem dono é recusada", cli.post("/api/rag/chaves", headers=adm, json={"nome": " "}).status_code == 400)
nova = cli.post("/api/rag/chaves", headers=adm, json={"nome": "equipe de recuperação"}).json()
outra = cli.post("/api/rag/chaves", headers=adm, json={"nome": "outra pessoa"}).json()
tk = {"X-RAG-Token": nova["chave"]}
lista = cli.get("/api/rag/chaves", headers=adm)
ok("a lista não mostra a chave inteira", len(lista.json()) == 2 and nova["chave"] not in lista.text
   and {c["ultimo_uso"] for c in lista.json()} == {None})
ok("o Redis também não guarda a chave inteira", not any(
   nova["chave"].encode() in k + v for k, v in Redis.r.hgetall("ragchaves").items()))
ok("chave não tem prazo", Redis.r.ttl("ragchaves") == -1)
ok("a auditoria registra quem gerou, sem a chave", any(x["evento"] == "chave_rag_criada" for x in sb.b["audit_log"])
   and nova["chave"] not in json.dumps(sb.b["audit_log"]))
pid_pai = next(k.decode()[4:] for k in Redis.r.scan_iter("pai:*"))
rotas = [f"/api/rag/pai/{pid_pai}", f"/api/rag/imagem/{fig}", f"/api/rag/pagina/{A}/2"]
for rota in rotas:
    ok(f"{rota[:14]} sem credencial", cli.get(rota).status_code == 401)
    ok(f"{rota[:14]} token errado", cli.get(rota, headers={"X-RAG-Token": "outro"}).status_code == 401)
    ok(f"{rota[:14]} token certo", cli.get(rota, headers=tk).status_code == 200)
    ok(f"{rota[:14]} com login", cli.get(rota, headers={"X-Cargo": "leitor"}).status_code == 200)
    ok(f"{rota[:14]} avaliador não entra", cli.get(rota, headers={"X-Cargo": auth.SO_AVALIACAO}).status_code == 403)
ok("cabeçalho vazio não abre", cli.get(rotas[0], headers={"X-RAG-Token": ""}).status_code == 401)
ok("a chave só abre a leitura", {cli.get(u, headers=tk).status_code for u in
   ("/api/rag/situacao", "/api/rag/chaves", "/api/vetorizacao/colecoes", "/api/documents")} == {401})
ok("o último uso aparece", next(c for c in cli.get("/api/rag/chaves", headers=adm).json()
                                if c["id"] == nova["id"])["ultimo_uso"])
ex = cli.get("/api/rag/situacao", headers={"X-Cargo": "leitor"}).json()["exemplo"]
ok("os exemplos da tela funcionam", all(cli.get(u, headers=tk).status_code == 200 for u in
   (f"/api/rag/pai/{ex['parentchunk_id']}", f"/api/rag/imagem/{ex['imagem']}", f"/api/rag/pagina/{ex['pdf_id']}/{ex['pagina']}")))
ok("revogar", cli.delete(f"/api/rag/chaves/{outra['id']}", headers=adm).json() == {"revogada": "outra pessoa"})
ok("revogada para na hora, e só ela", cli.get(rotas[0], headers={"X-RAG-Token": outra["chave"]}).status_code == 401
   and cli.get(rotas[0], headers=tk).status_code == 200)
ok("revogar de novo: não existe", cli.delete(f"/api/rag/chaves/{outra['id']}", headers=adm).status_code == 404)
r = cli.get(rotas[1], headers=tk)
ok("a rota devolve só a imagem", r.content == IMG.a[fig] and r.headers["content-type"] == "image/jpeg"
   and r.headers["x-origem"] == "redis")
r = cli.post("/api/rag/pais", headers=tk, json={"ids": [pid_pai, pid_pai, "nao-existe"]}).json()["pais"]
ok("vários pais de uma vez", r[pid_pai]["texto"] and r["nao-existe"] is None and len(r) == 2)
ok("pedido grande demais", cli.post("/api/rag/pais", headers=tk, json={"ids": ["x"] * 201}).status_code == 422)
ok("imagem que não existe", cli.get("/api/rag/imagem/artigo-a/figuras/nada.jpg", headers=tk).status_code == 404)
ok("página que não existe", cli.get(f"/api/rag/pagina/{A}/99", headers=tk).status_code == 404)
ok("saúde mostra o Redis", cli.get("/api/health").json()["redis"] == "ok")
Redis.ligado(False)
ok("Redis fora: responde 503, não 401", {cli.get(u, headers=tk).status_code for u in rotas} == {503})
ok("Redis fora: com login, a imagem ainda sai, do bucket",
   cli.get(rotas[1], headers={"X-Cargo": "leitor"}).headers["x-origem"] == "bucket")
ok("Redis fora: a chave não entra no Qdrant, o login entra",
   cli.get("/api/qdrant/collections", headers=tk).status_code == 503)
s = cli.get("/api/health")
ok("Redis fora: o site continua saudável", s.status_code == 200 and s.json()["redis"] == "fora")
Redis.ligado(True)

# ───────────────────── Qdrant só para leitura, com a chave do site ──────────

CHAVE_QD = "chave-mestra-do-qdrant"
os.environ["QDRANT_API_KEY"] = CHAVE_QD


class Leitor:                            # no lugar do httpx.Client: anota o que chegaria ao Qdrant
    pedidos, status, corpo = [], 200, {"result": {"ok": 1}}

    def request(self, metodo, url, headers, params, json):
        self.pedidos.append((metodo, url.removeprefix("http://127.0.0.1:9"), headers, params, json))
        if self.status is None:
            raise V.httpx.ConnectError("sem rede")
        return V.httpx.Response(self.status, json=self.corpo)


V._leitor = L = Leitor()
ak = {"api-key": nova["chave"]}          # é assim que o qdrant-client manda
C = "/api/qdrant/collections"
abertas = [("GET", "/api/qdrant"), ("GET", "/api/qdrant/"), ("GET", C), ("GET", f"{C}/sb100"), ("GET", f"{C}/sb100/exists"),
           ("GET", f"{C}/sb100/points/{uuid.uuid4()}"), ("POST", f"{C}/sb100/points"), ("POST", f"{C}/sb100/facet")] + [
    ("POST", f"{C}/sb100/points/{x}") for x in ("scroll", "count", "query", "query/batch", "query/groups",
                                               "search", "search/batch", "search/groups")]
for m, u in abertas:
    ok(f"leitura: {m} {u}", cli.request(m, u, headers=ak).status_code == 200)
ok("todas chegaram ao Qdrant, com a chave do site e não a de quem pediu",
   len(L.pedidos) == len(abertas) and {p[2]["api-key"] for p in L.pedidos} == {CHAVE_QD})
L.pedidos.clear()
fechadas = [("PUT", f"{C}/nova"), ("PATCH", f"{C}/sb100"), ("DELETE", f"{C}/sb100"), ("PUT", f"{C}/sb100/points"),
            ("PUT", f"{C}/sb100/index"), ("DELETE", f"{C}/sb100/index/pdf_id"), ("POST", C), ("POST", f"{C}/sb100"),
            ("POST", f"{C}/aliases"), ("GET", "/api/qdrant/telemetry"), ("GET", "/api/qdrant/metrics"),
            ("POST", "/api/qdrant/snapshots"), ("GET", f"{C}/sb100/snapshots"), ("POST", f"{C}/sb100/snapshots"),
            ("DELETE", "/api/qdrant/"), ("POST", f"{C}/sb100/points/scroll/../delete"),
            ("POST", f"{C}/sb100%2Fpoints%2Fdelete"), ("POST", f"{C}/sb100/points/delete%3Fx=/scroll"),
            ("POST", f"{C}/sb100/points/delete%0A"), ("GET", f"{C}/..%2Ftelemetry")] + [
    ("POST", f"{C}/sb100/points/{x}") for x in ("delete", "batch", "payload", "payload/delete", "payload/clear",
                                               "vectors", "vectors/delete")]
for m, u in fechadas:
    ok(f"gravação recusada: {m} {u}", cli.request(m, u, headers=ak, json={} if m != "GET" else None).status_code in (403, 404))
    ok(f"nem com login de admin: {m} {u}", cli.request(m, u, headers=adm, json={} if m != "GET" else None).status_code in (403, 404))
ok("nenhuma gravação chegou ao Qdrant", not L.pedidos, L.pedidos)

ok("sem chave não entra", cli.get(C).status_code == 401)
ok("chave errada não entra", cli.get(C, headers={"api-key": "sb100_errada"}).status_code == 401)
ok("nem a chave do próprio Qdrant", cli.get(C, headers={"api-key": CHAVE_QD}).status_code == 401)
ok("chave revogada não entra", cli.get(C, headers={"api-key": outra["chave"]}).status_code == 401)
ok("avaliador não entra", cli.get(C, headers={"X-Cargo": auth.SO_AVALIACAO}).status_code == 403)
ok("leitor entra", cli.get(C, headers={"X-Cargo": "leitor"}).status_code == 200)

busca = {"query": {"fusion": "rrf"}, "limit": 5, "prefetch": [{"query": [0.1] * 1024, "using": "vetor_denso", "limit": 50}]}
L.pedidos.clear()
cli.post(f"{C}/sb100/points/query?timeout=30&api-key=x", headers=ak, json=busca)
ok("a consulta passa inteira, e só os parâmetros conhecidos", L.pedidos[0][4] == busca and L.pedidos[0][3] == {"timeout": "30"})
for nome, corpo_ in {"limite": {"limit": 1001}, "limite no prefetch": {"limit": 5, "prefetch": [{"limit": 10**6}]},
                     "limite no lote": {"searches": [{"limit": 5}, {"limit": 5000}]}, "ids demais": {"ids": [1] * 1001},
                     "grupo enorme": {"limit": 5, "group_size": 9999}}.items():
    ok(f"pedido grande demais: {nome}", cli.post(f"{C}/sb100/points/query", headers=ak, json=corpo_).status_code == 422)
L.corpo = {"result": {"config": {"metadata": {"descricao": "d", "criada_por": "a@b", "descricao_editada_por": "a@b"}}}}
ok("os e-mails da equipe não saem", cli.get(f"{C}/sb100", headers=ak).json()["result"]["config"]["metadata"] == {"descricao": "d"})
for st, esperado in ((404, 404), (400, 400), (401, 502), (403, 502), (500, 502), (None, 502)):
    L.status = st
    r = cli.get(f"{C}/sb100", headers=ak)
    ok(f"Qdrant responde {st}: sai {esperado}", r.status_code == esperado and CHAVE_QD not in r.text)
L.status = 200

u = "/api/vetorizacao/qdrant/chave"
ok("a chave do Qdrant é só para admin", [cli.post(u, headers=h).status_code for h in
   ({}, ak, {"X-Cargo": "leitor"}, {"X-Cargo": "curador"}, {"X-Cargo": auth.SO_AVALIACAO})] == [401, 401, 403, 403, 403])
r = cli.post(u, headers=adm)
ok("o admin vê o endereço e a chave, sem cache", r.json() == {"url": "http://127.0.0.1:9", "chave": CHAVE_QD}
   and r.headers["cache-control"] == "no-store")
ok("e fica no histórico, sem a chave", sum(x["evento"] == "chave_qdrant_vista" for x in sb.b["audit_log"]) == 1
   and CHAVE_QD not in json.dumps(sb.b["audit_log"]))

# ─────────────────────────────── remoção ────────────────────────────────────

V._CACHE.clear()
V.montar_pacote(sb, "pais_teste", [B], "eu")
redis_rag.carregar_imagens(sb, "artigo-a"); redis_rag.carregar_imagens(sb, "artigo-b")
remocao.remover(sb, A)
restam = [k.decode() for k in Redis.r.scan_iter("*")]
ok("remover o documento leva os pais e as imagens dele", not any(A in k or "artigo-a" in k for k in restam), restam)
ok("e não toca no outro", any(B in k for k in restam) and any("artigo-b/" in k for k in restam)
   and todos_resolvem("pais_teste", B))
V.montar_pacote(sb, "pais_teste", [B], "eu")
redis_rag.apagar_pais("pais_teste")
ok("apagar por coleção", not redis_rag.documentos_com_pais() and not list(Redis.r.scan_iter("pai:*")))

# ───────────────────── figura em página editada na curadoria ────────────────
# edição antiga guarda o caminho do extrator (figures/...) e a tela devolve, ao
# salvar, a URL assinada que recebeu: ela vence, e a figura aparecia quebrada

E = cadastrar("artigo-e")
certo = "artigo-e/figuras/p2-b8.jpg"
original = [b["layout"] for b in sb.b["page_blocks"] if b["pdf_id"] == E and b["page_number"] == 2]
antiga = [{**b, "fig": "figures/p2-b8.jpg"} if b["id"] == "p2-b8" else b for b in original]
figura = lambda bs: next(b for b in bs if b["id"] == "p2-b8")                              # noqa: E731
sb.b["document_edits"] = [{"pdf_id": E, "layout": [{"n": 2, "blocos": antiga}]}]
url_doc = f"/api/document/{E}"
for nome, extra_ in (("sem URL guardada", {}), ("com URL vencida guardada", {"fig_url": "https://vencida"})):
    figura(antiga).update(extra_)
    b = figura(cli.get(f"{url_doc}/pagina/2", headers=adm).json()["blocos"])
    ok(f"página editada, {nome}: figura com URL nova", b["fig"] == certo and b["fig_url"] == f"https://assinada/{certo}", b)
pgs, origem = V.paginas_do_documento(sb, E)
b = figura(pgs[1]["blocos"])
ok("vetorização: a edição vale, com o recorte do bucket e sem URL", origem == "edicao" and b["fig"] == certo and "fig_url" not in b, b)
from api import figuras as _figuras  # noqa: E402
f = [x for x in _figuras.listar(sb, usar_cache=False) if x["pdf_id"] == E and x["bloco"] == "p2-b8"]
ok("aba Figuras: idem", len(f) == 1 and f[0]["editado"] and f[0]["figura"] == certo, f)

vinda = cli.get(f"{url_doc}/pagina/2", headers=adm).json()["blocos"]
vinda[0]["md"] = "corrigido"
r = cli.put(f"{url_doc}/edicao", headers=adm, json={"layout": [{"n": 2, "blocos": vinda}]})
guardada = next(e for e in sb.b["document_edits"] if e["pdf_id"] == E)["layout"][0]["blocos"]
ok("salvar a edição não guarda URL assinada", r.status_code == 200 and guardada[0]["md"] == "corrigido"
   and not any("fig_url" in b for b in guardada) and figura(guardada)["fig"] == certo, r.text[:200])
ok("página sem edição segue igual", "fig_url" not in cli.get(f"{url_doc}/pagina/1", headers=adm).json()["blocos"][0])

# ───────────────────── documento com mais de 1.000 blocos ───────────────────
# o PostgREST devolve 1.000 linhas por vez: sem ordem, o Boletim 100 (5.074 blocos)
# voltava com blocos repetidos e faltando

GRANDE = str(uuid.uuid4())
sb.b["pdfs"].append({"id": GRANDE, "pdf_file": "boletim.pdf", "total_pages": 50, "extracted": True})
todos_ids = {f"p{n}-b{k}" for n in range(1, 51) for k in range(50)}
sb.b["page_blocks"] += [{"id": str(uuid.uuid4()), "pdf_id": GRANDE, "page_number": int(i[1:].split("-")[0]),
                         "block_type": "texto", "markdown_text": f"bloco {i}",
                         "layout": {"id": i, "tipo": "texto", "md": f"bloco {i}"}} for i in sorted(todos_ids)]
lidos = [b["id"] for pg in V.paginas_do_documento(sb, GRANDE)[0] for b in pg["blocos"]]
ok("documento grande: nenhum bloco repetido ou faltando", len(lidos) == len(todos_ids) and set(lidos) == todos_ids,
   f"{len(set(lidos))} distintos de {len(todos_ids)}")
linhas = _figuras._tudo(sb, "page_blocks", "*", pdf_id=GRANDE)
ok("aba Figuras: leitura paginada completa", len({b["id"] for b in linhas}) == len(linhas) == len(todos_ids))

# toda leitura em páginas do projeto precisa de ordem: sem ela, perde linha sem avisar
sem_ordem = []
for arq in [*RAIZ.glob("api/*.py"), *RAIZ.glob("scripts/*.py"), *RAIZ.glob("extractor/*.py")]:
    fonte = arq.read_text(encoding="utf-8")
    if arq.name == Path(__file__).name:
        continue
    for m in re.finditer(r"\.range\(", fonte):
        if ".order(" not in fonte[max(0, m.start() - 350):m.start()]:
            sem_ordem.append(f"{arq.parent.name}/{arq.name}:{fonte.count(chr(10), 0, m.start()) + 1}")
ok("nenhuma leitura paginada sem .order()", not sem_ordem, sem_ordem)

print(f"{feitas} verificações passaram")
