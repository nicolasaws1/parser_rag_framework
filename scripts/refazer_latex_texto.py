"""Tira o LaTeX cru dos blocos de texto e das descrições de figura que já estão no banco.

    python scripts/refazer_latex_texto.py              # só simula: diz o que mudaria
    python scripts/refazer_latex_texto.py --aplicar    # grava, com cópia de segurança antes

O defeito: o Chandra marca o LaTeX do texto corrido com <math>, e o extrator jogava a
marca fora (get_text do BeautifulSoup), deixando o código solto na frase:
"mínimo de 8 \\text{ mmol}_c \\text{ dm}^{-3} .", "( P \\leq 0.05 )", "R^2 = 0.73".
Na descrição de figura o LaTeX vem entre $...$ e algumas unidades em <sup>/<sub>.
Em 02/12/2026: cerca de 1.600 blocos em 128 documentos.

A conversão é a texto_legivel de extractor/tabela_html.py, a mesma das células de
tabela e do extrator (que daqui para frente já sai certo): unidade, símbolo e
química viram texto ("mmolc dm⁻³", "P ≤ 0.05", "R²", "KNO₃"); a equação que é um
bloco sozinho com fração, raiz ou somatório fica em LaTeX entre $...$.
Rodar de novo é seguro: só entra o que muda.

Para cada bloco que muda (texto, gráfico, foto):
  page_blocks.markdown_text e layout.md (e layout.caption, a legenda copiada na figura)
  pdfs.markdown: o trecho do bloco no documento inteiro (ver scripts/documento_md.py)
Edições manuais (document_edits) não são tocadas: o script só avisa. No fim, lista
os documentos que precisam ser vetorizados de novo.
"""
import json
import os
import random
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from supabase import create_client

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "extractor"))
sys.path.insert(0, str(RAIZ / "scripts"))
load_dotenv(RAIZ / ".env")
import documento_md as D  # noqa: E402
import tabela_html as T  # noqa: E402

sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
BACKUPS = RAIZ.parent / "backups"
TIPOS = ("texto", "grafico", "foto")


def todos(tabela: str, colunas: str, **filtros) -> list[dict]:
    fora, off = [], 0
    while True:
        q = sb.table(tabela).select(colunas)
        for k, v in filtros.items():
            q = q.eq(k, v)
        lote = q.order("id").range(off, off + 999).execute().data
        if not lote:
            return fora
        fora += lote
        off += 1000


def pares(m: dict) -> list[tuple[str, str]]:
    """Formas do bloco no documento inteiro. A figura leva a legenda na frente da descrição;
    quando a legenda foi associada depois (scripts/associar_legendas.py), o documento ficou
    só com a descrição: aí troca só ela."""
    p = [(D.no_documento(m["antigo"]), D.no_documento(m["novo"]))]
    cap = ((m["b"]["layout"] or {}).get("caption") or "").strip()
    if cap and m["b"]["block_type"] != "texto" and m["antigo"].strip().startswith(cap):
        desc = m["antigo"].strip()[len(cap):].strip()
        if desc:
            p.append((D.no_documento(desc), D.no_documento(T.texto_legivel(desc))))
    return p


def trecho(antes: str, depois: str, larg: int = 110) -> tuple[str, str]:
    i = next((k for k in range(min(len(antes), len(depois))) if antes[k] != depois[k]), 0)
    return antes[max(0, i - 30):i + larg], depois[max(0, i - 30):i + larg]


def main() -> None:
    aplicar = "--aplicar" in sys.argv
    blocos = []
    for tipo in TIPOS:
        blocos += todos("page_blocks", "id,pdf_id,page_number,block_type,markdown_text,layout", block_type=tipo)
    nomes = {d["id"]: d["pdf_file"] for d in todos("pdfs", "id,pdf_file")}

    T.DESCONHECIDOS.clear()
    mudam = []
    for b in blocos:
        lay = b.get("layout") or {}
        antigo = b.get("markdown_text") or ""
        novo = T.texto_legivel(antigo, bloco_inteiro=(b["block_type"] == "texto"))
        cap = lay.get("caption")
        cap_novo = T.texto_legivel(cap) if cap else cap
        if novo != antigo or cap_novo != cap:
            mudam.append({"b": b, "antigo": antigo, "novo": novo, "caption": cap_novo})

    por_doc = defaultdict(list)
    for m in mudam:
        por_doc[m["b"]["pdf_id"]].append(m)
    print(f"blocos de texto/figura no acervo: {len(blocos)} | com LaTeX a converter: {len(mudam)} "
          f"({dict(Counter(m['b']['block_type'] for m in mudam))}) em {len(por_doc)} documentos")
    formulas = [m for m in mudam if m["b"]["block_type"] == "texto" and m["novo"].count("$") >= 2
                and "$" not in m["antigo"]]
    print(f"equações sozinhas num bloco, mantidas em LaTeX entre $...$: {len(formulas)}")
    if T.DESCONHECIDOS:
        print("comandos LaTeX que o conversor não conhece (ficaram como estão):",
              sorted(T.DESCONHECIDOS.items(), key=lambda kv: -kv[1]))
    resto = Counter()
    for m in mudam:
        resto.update(re.findall(r"\\[A-Za-z]+", re.sub(r"\$[^$\n]+\$", "", m["novo"])))
    if resto:
        print("comandos que sobraram fora de $...$:", resto.most_common(10))

    # edições manuais que contêm bloco afetado: não mexo, só aviso
    ids_afetados = {(m["b"]["pdf_id"], (m["b"]["layout"] or {}).get("id")) for m in mudam}
    for e in sb.table("document_edits").select("pdf_id,layout").execute().data:
        n = sum(1 for pg in e.get("layout") or [] for bl in (pg or {}).get("blocos") or []
                if (e["pdf_id"], bl.get("id")) in ids_afetados)
        if n:
            print(f"  aviso: {nomes.get(e['pdf_id'])} tem edição manual com {n} bloco(s) afetado(s); "
                  "a edição não é alterada (a curadoria decide)")

    # documento inteiro (pdfs.markdown): o trecho de cada bloco, procurado na página dele
    docs_md = {}
    for pid, ms in por_doc.items():
        md = (sb.table("pdfs").select("markdown").eq("id", pid).execute().data or [{}])[0].get("markdown") or ""
        trocas = [{"pagina": m["b"]["page_number"], "ordem": D.ordem((m["b"]["layout"] or {}).get("id")),
                   "id": m["b"]["id"], "pares": pares(m)} for m in ms if m["novo"] != m["antigo"]]
        novo_doc, achou, faltam = D.trocar(md, trocas)
        docs_md[pid] = (md, novo_doc, achou, len(faltam))

    for pid, ms in sorted(por_doc.items(), key=lambda kv: -len(kv[1]))[:12]:
        falhou = docs_md[pid][3]
        print(f"  {len(ms):4d} bloco(s)  {nomes.get(pid, pid)[:60]}"
              + (f"  (documento inteiro: {falhou} trecho(s) não achado(s))" if falhou else ""))
    if len(por_doc) > 12:
        print(f"  ... e mais {len(por_doc) - 12} documentos")
    achados = sum(v[2] for v in docs_md.values())
    faltando = sum(v[3] for v in docs_md.values())
    print(f"documento inteiro: {achados} trecho(s) trocado(s), {faltando} não achado(s) "
          "(o bloco é gravado do mesmo jeito)")

    random.seed(1)
    print("\nexemplos:")
    for m in random.sample(mudam, min(8, len(mudam))):
        a, d = trecho(m["antigo"], m["novo"])
        print(f"  {m['b']['block_type']}, {nomes.get(m['b']['pdf_id'], '')[:40]}, p{m['b']['page_number']}")
        print("    antes :", repr(a))
        print("    depois:", repr(d))
    for m in formulas[:3]:
        print(f"  equação, {nomes.get(m['b']['pdf_id'], '')[:40]}, p{m['b']['page_number']}:", repr(m["novo"][:120]))

    docs_mudam = [pid for pid, v in docs_md.items() if v[1] != v[0]]
    revetorizar = sorted(por_doc)
    if not aplicar:
        print("\nsimulação: nada foi gravado. Para gravar: python scripts/refazer_latex_texto.py --aplicar")
        return

    agora = f"{datetime.now():%Y%m%d-%H%M%S}"
    copia = BACKUPS / f"texto_latex_antes_{agora}.json"
    copia.parent.mkdir(parents=True, exist_ok=True)
    copia.write_text(json.dumps({
        "blocos": [{"id": m["b"]["id"], "markdown_text": m["b"]["markdown_text"], "layout": m["b"]["layout"]} for m in mudam],
        "pdfs": [{"id": pid, "markdown": docs_md[pid][0]} for pid in docs_mudam]}, ensure_ascii=False), encoding="utf-8")
    print(f"\ncópia de segurança: {copia}")

    for k, m in enumerate(mudam, 1):
        lay = dict(m["b"]["layout"] or {})
        lay["md"] = m["novo"]
        if m["caption"] is not None:
            lay["caption"] = m["caption"]
        sb.table("page_blocks").update({"markdown_text": m["novo"], "layout": lay}).eq("id", m["b"]["id"]).execute()
        if k % 200 == 0:
            print(f"  {k}/{len(mudam)} blocos gravados")
    for pid in docs_mudam:
        sb.table("pdfs").update({"markdown": docs_md[pid][1]}).eq("id", pid).execute()
    print(f"gravado: {len(mudam)} blocos e o documento inteiro de {len(docs_mudam)} documentos")
    lista = BACKUPS / f"revetorizar_texto_latex_{agora}.txt"
    lista.write_text(",".join(revetorizar), encoding="utf-8")
    print(f"\nvetorizar de novo (substituindo) {len(revetorizar)} documentos; lista em {lista}:")
    print(",".join(revetorizar))


if __name__ == "__main__":
    main()
