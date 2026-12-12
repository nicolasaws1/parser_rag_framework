"""
Testa a gravação de uma extração que para no meio, sem rede e sem banco.

    python scripts/testar_extracao.py

Repete a gravação parando em cada operação (envio de imagem ou mudança no banco),
uma de cada vez. Em nenhuma o documento pode ficar "extraído" e incompleto: foi o
que aconteceu com um artigo em 02/09/2026, que saiu da fila com 0 blocos.
Sai com código 1 se uma regra falhar.
"""
import json
import sys
import tempfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api import extracao  # noqa: E402

feitas = 0


def ok(nome, cond, extra=""):
    global feitas
    if not cond:
        print(f"FALHOU: {nome} {extra}"); sys.exit(1)
    feitas += 1


class Caiu(Exception):
    pass


class Consulta:
    def __init__(self, banco, t): self.b, self.t, self.f = banco, t, None
    def update(self, v): self.op = ("update", v); return self
    def delete(self): self.op = ("delete", None); return self
    def insert(self, v): self.op = ("insert", v); return self
    def eq(self, k, v): self.f = (k, v); return self

    def execute(self):
        op, v = self.op
        self.b.passo(f"{op} {self.t}")
        ls = self.b.t[self.t]
        acha = [x for x in ls if self.f and x[self.f[0]] == self.f[1]]
        if op == "update":
            [x.update(v) for x in acha]
        elif op == "delete":
            self.b.t[self.t] = [x for x in ls if x not in acha]
        else:
            ls.extend(v)


class Banco:
    """Para na operação de número `cai_em` (None: vai até o fim)."""
    def __init__(self, ja_extraido, cai_em=None):
        velho = [{"pdf_id": "A", "markdown_text": f"antigo {k}"} for k in range(4 if ja_extraido else 0)]
        self.t = {"pdfs": [{"id": "A", "extracted": ja_extraido, "markdown": "antigo" if ja_extraido else None}],
                  "page_blocks": velho, "page_images": [{"pdf_id": "A", "n": k} for k in range(2 if ja_extraido else 0)]}
        self.cai_em, self.feitos, self.storage = cai_em, [], self

    def passo(self, nome):
        if len(self.feitos) == self.cai_em:
            raise Caiu(nome)
        self.feitos.append(nome)

    def table(self, t): return Consulta(self, t)
    def from_(self, _): return self
    def upload(self, caminho, *_): self.passo(f"sobe {caminho}")

    def estado(self):
        return (self.t["pdfs"][0]["extracted"], [b["markdown_text"] for b in self.t["page_blocks"]],
                len(self.t["page_images"]), self.t["pdfs"][0]["markdown"])


pasta = Path(tempfile.mkdtemp())
for sub in ("pages", "figures"):
    (pasta / "doc" / sub).mkdir(parents=True)
(pasta / "doc/document.md").write_text("novo", encoding="utf-8")
(pasta / "doc/figures/p1-b1.jpg").write_bytes(b"x")
blocos = {n: [{"id": f"p{n}-b0", "tipo": "texto", "md": f"novo {n}"}] for n in (1, 2, 3)}
blocos[1].append({"id": "p1-b1", "tipo": "grafico", "md": "novo gráfico", "fig": "figures/p1-b1.jpg"})
for n in blocos:
    (pasta / f"doc/pages/p00{n}.jpg").write_bytes(b"x")
(pasta / "doc/layout.json").write_text(json.dumps({"n_paginas": 3, "tempo_s": 1, "paginas": [
    {"n": n, "img": f"pages/p00{n}.jpg", "blocos": bs} for n, bs in blocos.items()]}), encoding="utf-8")
NOVO = (True, ["novo 1", "novo gráfico", "novo 2", "novo 3"], 3, "novo")

for nome, ja in (("documento novo", False), ("re-extração", True)):
    b = Banco(ja)
    antes = b.estado()
    r = extracao.ingerir_um(b, pasta, "doc", "A")
    ok(f"{nome}: grava inteiro", b.estado() == NOVO and r["blocos"] == 4 and r["paginas"] == 3, b.estado())
    ok(f"{nome}: o recorte aponta para o bucket",
       b.t["page_blocks"][1]["layout"]["fig"] == "doc/figuras/p1-b1.jpg")
    passos = b.feitos
    ok(f"{nome}: \"extraído\" é a última coisa gravada", passos[-1] == "update pdfs", passos)

    for k, onde in enumerate(passos):
        b = Banco(ja, cai_em=k)
        try:
            extracao.ingerir_um(b, pasta, "doc", "A"); caiu = False
        except Caiu:
            caiu = True
        ok(f"{nome}: parou em \"{onde}\" e não ficou extraído pela metade",
           caiu and (b.estado() == antes or b.estado()[0] is False), b.estado())
        if onde.startswith("sobe doc/pages"):
            ok(f"{nome}: parou nas páginas e o conteúdo antigo segue inteiro", b.estado() == antes, b.estado())
        b.cai_em = None
        extracao.ingerir_um(b, pasta, "doc", "A")
        ok(f"{nome}: de novo, depois de parar em \"{onde}\", grava inteiro", b.estado() == NOVO, b.estado())

print(f"{feitas} verificações passaram")
