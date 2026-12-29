"""Confere se o card de metadados da aba Extração lista os campos que vão ao Qdrant.

    python scripts/testar_metadados.py

Compara EXT_META, no front/index.html, com chunker.montar_payload. Quem criar ou
tirar um campo do payload e esquecer o card vê o erro aqui. Não usa rede.
"""
import re
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
from api import chunker  # noqa: E402

html = (RAIZ / "front" / "index.html").read_text(encoding="utf-8")
bloco = re.search(r"var EXT_META=\[(.*?)\n\];", html, re.S).group(1)
grupos = {m[1]: re.findall(r'\["(\w+)","', m[2])
          for m in re.finditer(r'\{nome:"([^"]+)".*?campos:\[(.*?)\]\]\}', bloco, re.S)}
tela = [c for g in grupos.values() for c in g]

doc = {"pdf_id": "x", "metadados": {}}
base = {"texto": "t", "indice": 0, "secao": "s", "parentchunk_id": "p", "pai": 0, "tabela_html": "<table>"}


def campos(tipo, pais="secao"):
    return set(chunker.montar_payload({**base, "tipo": tipo}, doc, "c", {}, "", pais=pais))


texto, tabela, figura = campos("texto"), campos("tabela"), campos("figura")
falhas = 0


def ok(nome, a, b):
    global falhas
    falhas += a != b
    dif = sorted(a ^ b) if isinstance(a, set) else [a, b]
    print(("  ok    " if a == b else "  FALHA ") + nome + ("" if a == b else f"  {dif}"))


ok("a tela lista todos os campos do payload, e nenhum a mais", set(tela), texto | tabela | figura)
ok("nenhum campo repetido", {c for c in tela if tela.count(c) > 1}, set())
ok("o grupo de tabela ou figura está certo", set(grupos["Só em tabela ou figura"]), (tabela | figura) - texto)
ok("parentchunk_id e parentchunk_indice só com pai e filho", texto - campos("texto", None), {"parentchunk_id", "parentchunk_indice"})


def valor(campo, **meta):
    return chunker.montar_payload({**base, "tipo": "texto"}, {**doc, "metadados": meta}, "c", {}, "")[campo]


# "N/A" da curadoria vai vazio
ok("páginas na revista", [valor("paginas_publicacao", pages=x) for x in ("456-462", "N/A", None)], ["456-462", "", ""])
print("TUDO OK" if not falhas else f"{falhas} FALHA(S)")
sys.exit(bool(falhas))
