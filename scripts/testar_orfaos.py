"""
Testa o limpar_orfaos.py sem rede e sem banco: o que fica e o que sai do bucket.

    python scripts/testar_orfaos.py

Banco e bucket são simulados em memória. Sai com código 1 se uma regra falhar.
"""
import contextlib
import io
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import limpar_orfaos as L  # noqa: E402

feitas = 0
SORTE = random.Random(5)


def ok(nome, cond, extra=""):
    global feitas
    if not cond:
        print(f"FALHOU: {nome} {extra}"); sys.exit(1)
    feitas += 1


class Consulta:
    def __init__(self, linhas): self.l, self.o, self.r = list(linhas), None, None
    def select(self, campos):
        if "fig:layout->>fig" in campos:
            self.l = [{"id": x["id"], "pdf_id": x["pdf_id"], "fig": x["layout"].get("fig")} for x in self.l]
        return self

    @property
    def not_(self): return self
    def is_(self, *_): self.l = [x for x in self.l if x["fig"] is not None]; return self
    def order(self, k): self.o = k; return self
    def range(self, a, b): self.r = (a, b); return self

    def execute(self):
        if self.o:
            self.l.sort(key=lambda x: str(x[self.o]))
        else:                                # como o PostgREST: sem order, a ordem muda
            SORTE.shuffle(self.l)
        return type("R", (), {"data": self.l[self.r[0]:min(self.r[1] + 1, self.r[0] + 1000)]})


class Banco:
    def __init__(self, tabelas, arquivos):
        self.t, self.a = tabelas, dict(arquivos)
        self.storage = type("S", (), {"from_": lambda s, n: self})()

    def table(self, t): return Consulta(self.t.get(t, []))
    def remove(self, cs): [self.a.pop(c) for c in cs]

    def list(self, pre, op):
        nomes = {}
        for c, quando in self.a.items():
            if c.startswith(pre + "/") or not pre:
                resto = c[len(pre) + 1:] if pre else c
                n = resto.split("/")[0]
                nomes[n] = {"name": n, "metadata": None} if "/" in resto else \
                           {"name": n, "metadata": {"size": 1000}, "updated_at": quando}
        return [nomes[n] for n in sorted(nomes)][op["offset"]:op["offset"] + op["limit"]]


def ha(horas): return (datetime.now(timezone.utc) - timedelta(hours=horas)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


VELHO = ha(24 * 60)
paginas = [f"artigo/pages/p{n:04}.jpg" for n in range(1, 1501)]      # mais de uma página do PostgREST
recortes = [f"artigo/figuras/p{n}-b0.jpg" for n in range(1, 1201)]
FICAM = {c: VELHO for c in paginas + recortes} | {
    "artigo/figuras/p9-b7.jpg": VELHO,                # só uma edição cita, com o caminho antigo
    "artigo/figuras/p9-b8.jpg": VELHO,                # só uma edição cita, com o caminho do bucket
    "em-extracao/figuras/p1-b1.jpg": ha(1)}           # subiu agora, o bloco ainda não existe
SAEM = {"renomeado/pages/p001.jpg": VELHO, "renomeado/figuras/p1-b1.jpg": VELHO,
        "artigo/figuras/p5000-b0.jpg": VELHO}         # recorte de uma extração anterior
TABELAS = {
    "page_images": [{"id": f"i{k}", "pdf_id": "A", "image_file": c} for k, c in enumerate(paginas)],
    "page_blocks": [{"id": f"b{k}", "pdf_id": "A", "layout": {"fig": c}} for k, c in enumerate(recortes)]
                   + [{"id": "t1", "pdf_id": "A", "layout": {"md": "texto sem figura"}}],
    "document_edits": [{"pdf_id": "A", "layout": [{"n": 9, "blocos": [
        {"id": "p9-b7", "fig": "figures/p9-b7.jpg"}, {"id": "p9-b8", "fig": "artigo/figuras/p9-b8.jpg"},
        {"id": "p9-b9", "md": "texto"}]}]}, {"pdf_id": "B", "layout": None}],
}


def rodar(banco, **k):
    saida = io.StringIO()
    with contextlib.redirect_stdout(saida):
        L.main(banco, **k)
    return saida.getvalue()


b = Banco(TABELAS, FICAM | SAEM)
texto = rodar(b)
ok("sem --apagar nada sai", set(b.a) == set(FICAM | SAEM))
ok("lista só os órfãos", "órfãos: 3 objetos" in texto, texto)
ok("avisa do recente sem citação", "1 sem citação, mas mexidos há menos de 24 h" in texto, texto)

rodar(b, apagar=True)
ok("recorte citado no bloco fica", set(recortes) <= set(b.a), len(set(recortes) - set(b.a)))
ok("página citada fica", set(paginas) <= set(b.a), len(set(paginas) - set(b.a)))
ok("recorte citado só na edição fica", {"artigo/figuras/p9-b7.jpg", "artigo/figuras/p9-b8.jpg"} <= set(b.a))
ok("recorte de extração em andamento fica", "em-extracao/figuras/p1-b1.jpg" in b.a)
ok("órfão de verdade sai", not set(SAEM) & set(b.a), set(SAEM) & set(b.a))
ok("segunda rodada não acha mais nada", "nenhum órfão" in rodar(b))

for vazia in ("page_images", "page_blocks"):
    b = Banco(TABELAS | {vazia: []}, FICAM | SAEM)
    try:
        rodar(b, apagar=True); parou = False
    except SystemExit as e:
        parou = bool(e.code)
    ok(f"{vazia} vazia: para sem apagar", parou and set(b.a) == set(FICAM | SAEM))

ok("arquivo sem data fica", L._recente(""))
print(f"{feitas} verificações passaram")
