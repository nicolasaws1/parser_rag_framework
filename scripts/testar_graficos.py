"""
Testa a entrada de gráficos na vetorização, sem rede e sem banco.

    python scripts/testar_graficos.py

Cobre o contrato de api/graficos.py e o efeito dele no chunker:

1. os formatos aceitos entram (recorte JPEG ou PNG, ou só texto);
2. cada formato recusado devolve o seu código;
3. gráfico recusado não vira trecho, e os outros trechos (texto, tabela, foto)
   saem iguais, com o mesmo índice, logo com o mesmo id no Qdrant;
4. o ponto de um gráfico aceito traz o que liga o resultado à entrada;
5. o relatório de recusas atravessa o pacote (site -> GPU -> site).

Sai com código 1 se alguma regra falhar.
"""
import copy
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from api import chunker, graficos  # noqa: E402

PASTA = "artigo-teste"
falhas: list[str] = []


def checar(nome: str, condicao: bool, detalhe: str = "") -> None:
    print(("  ok    " if condicao else "  FALHA ") + nome + (f"  ({detalhe})" if detalhe and not condicao else ""))
    if not condicao:
        falhas.append(nome)


def g(bid: str, fig: str | None = None, md: str = "", caption: str = "", tipo: str = "grafico") -> dict:
    b = {"id": bid, "tipo": tipo, "md": md, "caption": caption}
    if fig is not None:
        b["fig"] = fig
    return b


# ── 1 e 2. formatos aceitos e recusados ──────────────────────────────────────
print("1. Formatos aceitos")
aceitos = {
    "recorte JPEG com legenda": g("p3-b2", f"{PASTA}/figuras/p3-b2.jpg", "Figure 1: yield", "Figura 1. Produção"),
    "recorte .jpeg sem texto": g("p3-b2", f"{PASTA}/figuras/p3-b2.jpeg"),
    "recorte PNG": g("p3-b2", f"{PASTA}/figuras/p3-b2.PNG", "bar chart"),
    "sem recorte, só descrição": g("p3-b2", None, "Line chart of N uptake"),
    "sem recorte, só legenda": g("p3-b2", "", "", "Gráfico 2. Teor de K"),
}
for nome, b in aceitos.items():
    checar(nome, graficos.validar(b, 3) is None, str(graficos.validar(b, 3)))

print("2. Formatos recusados, cada um com o seu código")
recusados = {
    "GRAFICO_SEM_ID": g("bloco7", f"{PASTA}/figuras/p3-b2.jpg", "x"),
    "GRAFICO_ID_PAGINA": g("p4-b2", f"{PASTA}/figuras/p4-b2.jpg", "x"),
    "GRAFICO_VAZIO": g("p3-b2", None, "  ", ""),
    "GRAFICO_RECORTE_LOCAL": g("p3-b2", "figures/p3-b2.jpg", "x"),
    "GRAFICO_RECORTE_FORMATO": g("p3-b2", f"{PASTA}/figuras/p3-b2.tif", "x"),
    "GRAFICO_RECORTE_CAMINHO": g("p3-b2", f"{PASTA}/paginas/p3-b2.jpg", "x"),
    "GRAFICO_RECORTE_OUTRO_BLOCO": g("p3-b2", f"{PASTA}/figuras/p3-b5.jpg", "x"),
}
for codigo, b in recusados.items():
    e = graficos.validar(b, 3)
    checar(f"{codigo}", bool(e) and e["codigo"] == codigo and e["motivo"] == graficos.CODIGOS[codigo]
           and e["bloco"] == b["id"] and e["pagina"] == 3, str(e))
checar("todo código tem teste", set(recusados) == set(graficos.CODIGOS),
       str(set(graficos.CODIGOS) ^ set(recusados)))
foto_ruim = g("p3-b2", "figures/p3-b2.jpg", "", "", tipo="foto")
checar("foto não passa pela regra de gráfico", graficos.validar(foto_ruim, 3) is None)
checar("texto e tabela não passam pela regra", graficos.validar({"id": "x", "tipo": "texto"}) is None
       and graficos.validar({"id": "x", "tipo": "tabela"}) is None)


# ── 3. efeito no chunker ─────────────────────────────────────────────────────
TEXTO = ("A adubação nitrogenada em citros aumentou a produção de frutos em todas as "
         "doses testadas, com resposta linear até 200 kg/ha. ") * 12


def documento(fig_ruim: str) -> list[dict]:
    """Texto, tabela, foto, gráfico bom, o gráfico em teste e um gráfico vazio."""
    return [
        {"n": 1, "blocos": [
            {"id": "p1-b0", "tipo": "texto", "md": "# Introdução"},
            {"id": "p1-b1", "tipo": "texto", "md": TEXTO},
            {"id": "p1-b2", "tipo": "grafico", "md": "Bar chart of yield by dose",
             "caption": "Figura 1. Produção por dose de N", "fig": f"{PASTA}/figuras/p1-b2.jpg"},
            {"id": "p1-b3", "tipo": "texto", "md": TEXTO},
        ]},
        {"n": 2, "blocos": [
            {"id": "p2-b0", "tipo": "tabela", "md": "<table><tr><td>Dose</td><td>t/ha</td></tr>"
                                                    "<tr><td>0</td><td>30</td></tr></table>"},
            {"id": "p2-b1", "tipo": "grafico", "md": "Scatter plot of leaf N vs yield",
             "caption": "Figura 2. N foliar", "fig": fig_ruim},
            {"id": "p2-b2", "tipo": "texto", "md": TEXTO},
            {"id": "p2-b3", "tipo": "foto", "md": "Photo of orchard", "fig": "figures/p2-b3.jpg"},
            {"id": "p2-b4", "tipo": "grafico", "md": "", "caption": ""},       # vazio
            {"id": "p2-b5", "tipo": "texto", "md": TEXTO},
        ]},
    ]


print("3. Gráfico recusado fica fora e não mexe no resto")
estrategias = ["blocos"]
try:
    import langchain_text_splitters  # noqa: F401
    estrategias += ["fixed", "recursive", "struct"]
except ImportError:
    print("  (sem langchain-text-splitters: só a estratégia blocos)")

for est in estrategias:
    bom = chunker.gerar_chunks(documento(f"{PASTA}/figuras/p2-b1.jpg"), estrategia=est)
    rec: list[dict] = []
    ruim = chunker.gerar_chunks(documento("figures/p2-b1.jpg"), estrategia=est, recusados=rec)
    sem_o_grafico = [c for c in bom if c.get("blocos") != ["p2-b1"]]
    checar(f"[{est}] só o gráfico recusado some", ruim == sem_o_grafico,
           f"{len(ruim)} trechos contra {len(sem_o_grafico)}")
    checar(f"[{est}] recusas relatadas com código",
           [(e["bloco"], e["codigo"]) for e in rec]
           == [("p2-b1", "GRAFICO_RECORTE_LOCAL"), ("p2-b4", "GRAFICO_VAZIO")], str(rec))
    ids_bom = {c["indice"]: chunker.id_do_ponto("col", "pdf", c["indice"], est) for c in sem_o_grafico}
    ids_ruim = {c["indice"]: chunker.id_do_ponto("col", "pdf", c["indice"], est) for c in ruim}
    checar(f"[{est}] texto, tabela e foto com o mesmo id", ids_bom == ids_ruim)
    checar(f"[{est}] a foto com caminho antigo continua entrando",
           any(c.get("blocos") == ["p2-b3"] and c["tipo_figura"] == "foto" for c in ruim))
    sem_lista = chunker.gerar_chunks(documento("figures/p2-b1.jpg"), estrategia=est)
    checar(f"[{est}] sem a lista de recusas, mesmo resultado", sem_lista == ruim)

# documento sem nenhum gráfico recusado: idêntico com e sem a lista
d = documento(f"{PASTA}/figuras/p2-b1.jpg")
checar("documento válido sai igual com e sem a lista",
       chunker.gerar_chunks(copy.deepcopy(d)) == chunker.gerar_chunks(copy.deepcopy(d), recusados=[]))


# ── 4. o ponto do gráfico aceito ─────────────────────────────────────────────
print("4. Resultado no formato do projeto e ligado à entrada")
trechos = chunker.gerar_chunks(documento(f"{PASTA}/figuras/p2-b1.jpg"))
graf = [c for c in trechos if c["tipo"] == "figura" and c["tipo_figura"] == "grafico"]
checar("dois gráficos aceitos viram dois trechos", [c["blocos"] for c in graf] == [["p1-b2"], ["p2-b1"]])
doc = {"pdf_id": "11111111-2222-3333-4444-555555555555", "pdf_file": "artigo-teste.pdf",
       "metadados": {"title": "Artigo teste"}}
p = chunker.montar_payload(graf[1], doc, "col", {"denso": "d", "esparso": "e"}, "2026-12-11T00:00:00+00:00")
checar("payload: tipo figura, tipo_figura grafico",
       p["tipo"] == "figura" and p["tipo_figura"] == "grafico")
checar("payload: recorte e legenda separados",
       p["figura"] == f"{PASTA}/figuras/p2-b1.jpg" and p["legenda"] == "Figura 2. N foliar")
checar("payload: texto = legenda + descrição",
       p["content"] == "Figura 2. N foliar\n\nScatter plot of leaf N vs yield")
checar("payload: pdf_id, página e bloco de origem",
       p["pdf_id"] == doc["pdf_id"] and p["pagina_pdf"] == 2 and p["blocos"] == ["p2-b1"])
so_texto = chunker.gerar_chunks([{"n": 5, "blocos": [g("p5-b1", None, "Line chart", "")]}])
checar("gráfico sem recorte entra com figura nula",
       len(so_texto) == 1 and so_texto[0]["figura"] is None and so_texto[0]["tipo_figura"] == "grafico")


# ── 5. relatório de recusas pelo pacote ──────────────────────────────────────
print("5. Relatório de recusas atravessa o pacote")
conf = graficos.conferir(documento("figures/p2-b1.jpg"))
checar("conferir: aceitos e recusados do documento",
       conf["aceitos"] == ["p1-b2"] and [e["codigo"] for e in conf["recusados"]]
       == ["GRAFICO_RECORTE_LOCAL", "GRAFICO_VAZIO"])
checar("conferir e chunker recusam os mesmos blocos",
       [e["bloco"] for e in conf["recusados"]] == [e["bloco"] for e in rec])
try:
    from api.vetorizacao import graficos_recusados_do_pacote
except Exception as e:  # httpx ausente
    print(f"  (pulado: api.vetorizacao não importa aqui: {e})")
else:
    man_site = {"documentos": [{"pdf_id": "a", "pdf_file": "a.pdf", "graficos": {"aceitos": 1, "recusados": conf["recusados"]}}]}
    man_gpu = {"documentos": [{"pdf_id": "a", "pdf_file": "a.pdf", "graficos": {"aceitos": 1, "recusados": []},
                               "graficos_recusados": rec}]}
    checar("pacote do site: recusas lidas de graficos.recusados",
           [e["codigo"] for e in graficos_recusados_do_pacote(man_site)] == ["GRAFICO_RECORTE_LOCAL", "GRAFICO_VAZIO"])
    checar("saída da GPU: vale o que a GPU relatou",
           len(graficos_recusados_do_pacote(man_gpu)) == 2
           and all(e["arquivo"] == "a.pdf" for e in graficos_recusados_do_pacote(man_gpu)))

print()
if falhas:
    print(f"{len(falhas)} regra(s) falharam: {', '.join(falhas)}")
    sys.exit(1)
print("todas as regras passaram")
