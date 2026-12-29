"""
Testa as rotas que levam do trecho ao documento: a página do PDF e o artigo.

    python scripts/testar_documento_rag.py

Sem rede, sem banco e sem Redis: Supabase simulado em memória; o recorte do PDF,
a montagem do artigo, a leitura dos blocos e as rotas são os de verdade.
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# antes do load_dotenv do api.main, que não sobrescreve o que já existe
os.environ.update(SUPABASE_URL="http://127.0.0.1:9", SUPABASE_ANON_KEY="x", SUPABASE_SERVICE_ROLE_KEY="x",
                  QDRANT_URL_EXTERNO="http://127.0.0.1:9", QDRANT_URL="http://127.0.0.1:9",
                  QDRANT_API_KEY="x", WORKER_TOKEN="", REDIS_URL="")

import fitz  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from api import auth, extracao, main as M, redis_rag, vetorizacao as V  # noqa: E402

feitas = 0


def ok(nome, cond, extra=""):
    global feitas
    if not cond:
        print(f"FALHOU: {nome} {extra}"); sys.exit(1)
    feitas += 1


A, B, C, D, E = (f"{i}0000000-0000-4000-8000-000000000000" for i in range(1, 6))


def fazer_pdf(n, senha=None):
    d = fitz.open()
    for i in range(1, n + 1):
        d.new_page().insert_text((72, 72), f"conteudo da pagina {i}")
    k = {"encryption": fitz.PDF_ENCRYPT_AES_256, "user_pw": senha, "owner_pw": senha} if senha else {}
    return d.tobytes(**k)


def bloco(i, pag, tipo, md, **lay):
    return {"id": f"{i:03}", "pdf_id": A, "page_number": pag, "block_type": tipo, "markdown_text": md,
            "bbox": [0.1, 0.1 * i, 0.9, 0.1 * i + 0.05], "layout": {"id": f"p{pag}-b{i}", "tipo": tipo, "md": md, **lay}}


BANCO = {
    "pdfs": [{"id": A, "pdf_file": "adubação-citros.pdf", "total_pages": 3, "markdown": "EXTRAÇÃO ORIGINAL"},
             {"id": B, "pdf_file": "sem-extracao.pdf", "total_pages": 2, "markdown": None},
             {"id": C, "pdf_file": "sumiu.pdf", "total_pages": 1, "markdown": None},
             {"id": D, "pdf_file": "com-senha.pdf", "total_pages": 1, "markdown": None}],
    "article_metadata": [{"pdf_id": A, "title": "Adubação em citros", "authors": "Silva", "year": 2020, "doi": "10.1/x", "journal": "R"}],
    "page_blocks": [bloco(1, 1, "texto", "Texto da primeira."), bloco(2, 2, "texto", "Texto com erro."),
                    bloco(3, 2, "grafico", "descrição", fig="a/figuras/p2.jpg", caption="Figura 1. Dose")],
    "document_edits": [],
}
ARQ = {"adubação-citros.pdf": fazer_pdf(3), "sem-extracao.pdf": fazer_pdf(2), "com-senha.pdf": fazer_pdf(1, "x")}


class Consulta:
    def __init__(self, linhas): self.l, self.f = linhas, (0, 999)
    def select(self, *_): return self
    def order(self, *_): return self
    def eq(self, c, v): self.l = [x for x in self.l if x.get(c) == v]; return self
    def in_(self, c, v): self.l = [x for x in self.l if x.get(c) in v]; return self
    def range(self, a, b): self.f = (a, b); return self
    def execute(self): return type("R", (), {"data": self.l[self.f[0]:self.f[1] + 1]})()


class Balde:
    def download(self, nome):
        if nome == "cai.pdf":
            raise RuntimeError("tempo esgotado")
        if nome not in ARQ:
            raise RuntimeError("Object not found")
        return ARQ[nome]


sb = type("SB", (), {"table": lambda s, t: Consulta(BANCO[t]),
                     "storage": type("S", (), {"from_": lambda s, b: Balde()})()})()
M.sb = sb
auth.usuario_do = lambda pedido, _: ({"id": "1", "email": "a@b", "nome": "a", "cargo": pedido.headers["X-Cargo"]}
                                     if "X-Cargo" in pedido.headers else None)
redis_rag.chave_valida = lambda c: c == "boa"
cli, tk = TestClient(M.app), {"X-RAG-Token": "boa"}

# ── quem entra ──
for rota in (f"/api/rag/pdf/{A}", f"/api/rag/pdf/{A}?pagina=2", f"/api/rag/artigo/{A}"):
    ok(f"{rota} sem credencial", cli.get(rota).status_code == 401)
    ok(f"{rota} chave errada", cli.get(rota, headers={"X-RAG-Token": "ruim"}).status_code == 401)
    ok(f"{rota} chave certa", cli.get(rota, headers=tk).status_code == 200)
    ok(f"{rota} com login", cli.get(rota, headers={"X-Cargo": "leitor"}).status_code == 200)
    ok(f"{rota} avaliador não entra", cli.get(rota, headers={"X-Cargo": auth.SO_AVALIACAO}).status_code == 403)

# ── PDF ──
r = cli.get(f"/api/rag/pdf/{A}", headers=tk)
ok("o PDF inteiro sai igual ao do bucket", r.content == ARQ["adubação-citros.pdf"]
   and r.headers["content-type"] == "application/pdf")
ok("nome com acento no cabeçalho", "aduba%C3%A7%C3%A3o-citros.pdf" in r.headers["content-disposition"])


def texto(dados):
    d = fitz.open(stream=dados, filetype="pdf")
    return d.page_count, d[0].get_text().strip()


for n in (1, 2, 3):
    r = cli.get(f"/api/rag/pdf/{A}?pagina={n}", headers=tk)
    ok(f"página {n} é a página {n}", texto(r.content) == (1, f"conteudo da pagina {n}"), texto(r.content))
ok("o nome diz a página", "-p3.pdf" in r.headers["content-disposition"])
ok("página fora do documento", [cli.get(f"/api/rag/pdf/{A}?pagina={n}", headers=tk).status_code
                                for n in (0, -1, 4)] == [404] * 3)
ok("página que não é número", cli.get(f"/api/rag/pdf/{A}?pagina=x", headers=tk).status_code == 422)
ok("documento sem extração também tem PDF", cli.get(f"/api/rag/pdf/{B}?pagina=2", headers=tk).status_code == 200)
ok("PDF que não está no bucket", cli.get(f"/api/rag/pdf/{C}", headers=tk).status_code == 404)
ok("PDF com senha não derruba a rota", cli.get(f"/api/rag/pdf/{D}?pagina=1", headers=tk).status_code == 422)
ARQ["com-senha.pdf"] = b"isto nao e um pdf"
ok("arquivo estragado também não", cli.get(f"/api/rag/pdf/{D}?pagina=1", headers=tk).status_code == 422)
BANCO["pdfs"][3]["pdf_file"] = "cai.pdf"
ok("bucket fora do ar é 502, não 404", cli.get(f"/api/rag/pdf/{D}", headers=tk).status_code == 502)
ok("documento que não existe", {cli.get(f"/api/rag/{t}/{i}", headers=tk).status_code
                                for t in ("pdf", "artigo") for i in (E, "nao-e-id")} == {404})
with ThreadPoolExecutor(8) as ex:
    fora = list(ex.map(lambda i: texto(extracao.pagina_do_pdf(ARQ["adubação-citros.pdf"], i % 3 + 1)), range(200)))
ok("200 recortes ao mesmo tempo", fora == [(1, f"conteudo da pagina {i % 3 + 1}") for i in range(200)])

# ── artigo ──
j = cli.get(f"/api/rag/artigo/{A}", headers=tk).json()
ok("a referência vem junto", (j["titulo"], j["autores"], j["ano"], j["doi"], j["total_paginas"])
   == ("Adubação em citros", "Silva", "2020", "10.1/x", 3), j)
ok("o texto sai página a página", j["markdown"].index("## Página 1") < j["markdown"].index("Texto da primeira.")
   < j["markdown"].index("## Página 2") < j["markdown"].index("Texto com erro."))
ok("as figuras vêm com o caminho da imagem", j["figuras"] == [
    {"pagina": 2, "tipo": "grafico", "legenda": "Figura 1. Dose", "imagem": "a/figuras/p2.jpg"}], j["figuras"])
ok("sem edição, diz que é a extração", j["origem_texto"] == "extracao")
extracao.blocos_da_edicao = lambda sb, pid, bl: bl
BANCO["document_edits"] = [{"pdf_id": A, "layout": [{"n": 2, "blocos": [
    {"id": "p2-b2", "tipo": "texto", "md": "Texto corrigido.", "bbox": [0.1, 0.1, 0.9, 0.2]}]}]}]
j = cli.get(f"/api/rag/artigo/{A}", headers=tk).json()
ok("a correção feita na tela aparece", "Texto corrigido." in j["markdown"] and "Texto com erro." not in j["markdown"]
   and "EXTRAÇÃO ORIGINAL" not in j["markdown"] and j["origem_texto"] == "edicao")
ok("e é o mesmo texto que vira trecho", V._md(V.paginas_do_documento(sb, A)[0], j["titulo"]) == j["markdown"])
ok("sem extração não há artigo", "não foi extraído" in cli.get(f"/api/rag/artigo/{B}", headers=tk).json()["detail"])

print(f"{feitas} conferências, tudo certo")
