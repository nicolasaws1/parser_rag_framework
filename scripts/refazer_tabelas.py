"""Refaz o texto das tabelas que a conversão antiga cortou, a partir do HTML que o
Chandra devolveu (guardado intacto em page_blocks.layout.tabela_html).

    python scripts/refazer_tabelas.py              # só simula: diz o que mudaria
    python scripts/refazer_tabelas.py --aplicar    # grava, com cópia de segurança antes

O defeito: a conversão usava a 1ª linha do HTML como cabeçalho e escrevia no
Markdown só as colunas que existiam nela. Com cabeçalho mesclado (colspan) a 1ª
linha é mais curta e o resto das colunas sumia; com rowspan nos dados, os
valores escorregavam para a coluna da esquerda. O site mostra e o vetorizador
usa esse Markdown. A conversão nova está em extractor/tabela_html.py.

Só entra a tabela cujo Markdown muda de verdade (comparação sem espaços, então
"P-resina(mg dm-3)" x "P-resina (mg dm-3)" não conta). Para cada uma:
  page_blocks.markdown_text e layout.md / tabela_colunas / tabela_json / tabela_resumo
  pdfs.markdown: o trecho da tabela no documento inteiro, quando aparece uma vez só
O tabela_html não muda. Edições manuais (document_edits) não são tocadas: o
script só avisa quais contêm tabela afetada. No fim, lista os documentos que
precisam ser vetorizados de novo.
"""
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from supabase import create_client

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "extractor"))
load_dotenv(RAIZ / ".env")
import tabela_html as T  # noqa: E402

sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])

# o document.md leva cada bloco por para_llm (extrator): sobrescrito/subscrito unicode -> LaTeX
_SUP_INV = {'⁰': '0', '¹': '1', '²': '2', '³': '3', '⁴': '4', '⁵': '5', '⁶': '6', '⁷': '7', '⁸': '8', '⁹': '9',
            '⁺': '+', '⁻': '-', '⁽': '(', '⁾': ')', 'ⁿ': 'n', 'ⁱ': 'i'}
_SUB_INV = {'₀': '0', '₁': '1', '₂': '2', '₃': '3', '₄': '4', '₅': '5', '₆': '6', '₇': '7', '₈': '8', '₉': '9',
            '₊': '+', '₋': '-', '₍': '(', '₎': ')'}
_RE_SUP = re.compile('[' + re.escape(''.join(_SUP_INV)) + ']+')
_RE_SUB = re.compile('[' + re.escape(''.join(_SUB_INV)) + ']+')


def para_llm(t: str) -> str:
    if not t:
        return t
    t = _RE_SUP.sub(lambda m: '^{' + ''.join(_SUP_INV[c] for c in m.group()) + '}', t)
    return _RE_SUB.sub(lambda m: '_{' + ''.join(_SUB_INV[c] for c in m.group()) + '}', t)


def linhas_da_tabela(md: str) -> list[str]:
    """As linhas da tabela Markdown, sem espaço nenhum: só o conteúdo conta."""
    return [re.sub(r"\s+", "", l) for l in (md or "").splitlines() if l.strip().startswith("|")]


def todos(tabela: str, colunas: str, **filtros) -> list[dict]:
    fora, off = [], 0
    while True:
        q = sb.table(tabela).select(colunas)
        for k, v in filtros.items():
            q = q.eq(k, v)
        lote = q.range(off, off + 999).execute().data
        if not lote:
            return fora
        fora += lote
        off += 1000


def main() -> None:
    aplicar = "--aplicar" in sys.argv
    blocos = todos("page_blocks", "id,pdf_id,page_number,markdown_text,layout", block_type="tabela")
    nomes = {d["id"]: d["pdf_file"] for d in todos("pdfs", "id,pdf_file")}

    mudam = []
    for b in blocos:
        lay = b.get("layout") or {}
        html = lay.get("tabela_html")
        if not html:
            continue
        novo = T.campos_do_bloco(html)
        antigo = b.get("markdown_text") or lay.get("md") or ""
        if linhas_da_tabela(novo["md"]) == linhas_da_tabela(antigo):
            continue
        cel_antes = sum(len([c for c in l.split("|") if c and set(c) != {"-"}]) for l in linhas_da_tabela(antigo))
        cel_depois = sum(len([c for c in l.split("|") if c and set(c) != {"-"}]) for l in linhas_da_tabela(novo["md"]))
        mudam.append({"b": b, "novo": novo, "antigo": antigo, "ganho": cel_depois - cel_antes})

    por_doc = defaultdict(list)
    for m in mudam:
        por_doc[m["b"]["pdf_id"]].append(m)
    print(f"tabelas no acervo: {len(blocos)} | com o Markdown diferente do HTML: {len(mudam)} "
          f"em {len(por_doc)} documentos | células recuperadas: {sum(max(0, m['ganho']) for m in mudam)}")

    # edições manuais que contêm tabela afetada: não mexo, só aviso
    ids_afetados = {(m["b"]["pdf_id"], (m["b"]["layout"] or {}).get("id")) for m in mudam}
    for e in sb.table("document_edits").select("pdf_id,layout").execute().data:
        for pg in e.get("layout") or []:
            for bl in (pg or {}).get("blocos") or []:
                if (e["pdf_id"], bl.get("id")) in ids_afetados:
                    print(f"  aviso: {nomes.get(e['pdf_id'])} tem edição manual com a tabela {bl.get('id')}; "
                          "a edição não é alterada (a curadoria decide)")

    # documento inteiro (pdfs.markdown): o trecho de cada tabela, se aparecer uma vez só
    docs_md = {}
    for pid in por_doc:
        md = (sb.table("pdfs").select("markdown").eq("id", pid).execute().data or [{}])[0].get("markdown") or ""
        novo_doc, achou, falhou = md, 0, 0
        for m in por_doc[pid]:
            velho, trocado = para_llm(m["antigo"].strip()), para_llm(m["novo"]["md"].strip())
            if velho and novo_doc.count(velho) == 1:
                novo_doc = novo_doc.replace(velho, trocado); achou += 1
            else:
                falhou += 1
        docs_md[pid] = (md, novo_doc, achou, falhou)

    for pid, ms in sorted(por_doc.items(), key=lambda kv: -len(kv[1]))[:12]:
        _, _, achou, falhou = docs_md[pid]
        print(f"  {len(ms):3d} tabela(s), +{sum(max(0, m['ganho']) for m in ms):4d} células  {nomes.get(pid, pid)[:58]}"
              + (f"  (documento inteiro: {falhou} trecho(s) não achado(s))" if falhou else ""))
    if len(por_doc) > 12:
        print(f"  ... e mais {len(por_doc) - 12} documentos")

    ex = max(mudam, key=lambda m: m["ganho"], default=None)
    if ex:
        print(f"\nexemplo ({nomes.get(ex['b']['pdf_id'], '')[:40]}, p{ex['b']['page_number']}, +{ex['ganho']} células):")
        print("  antes :", [l for l in ex["antigo"].splitlines() if l.startswith("|")][2:4])
        print("  depois:", [l for l in ex["novo"]["md"].splitlines() if l.startswith("|")][2:4])

    if not aplicar:
        print("\nsimulação: nada foi gravado. Para gravar: python scripts/refazer_tabelas.py --aplicar")
        return

    copia = RAIZ.parent / "backups" / f"tabelas_antes_{datetime.now():%Y%m%d-%H%M%S}.json"
    copia.parent.mkdir(parents=True, exist_ok=True)
    copia.write_text(json.dumps({
        "blocos": [{"id": m["b"]["id"], "markdown_text": m["b"]["markdown_text"], "layout": m["b"]["layout"]} for m in mudam],
        "pdfs": [{"id": pid, "markdown": docs_md[pid][0]} for pid in por_doc]}, ensure_ascii=False), encoding="utf-8")
    print(f"\ncópia de segurança: {copia}")

    for k, m in enumerate(mudam, 1):
        lay = dict(m["b"]["layout"] or {})
        lay.update(md=m["novo"]["md"], tabela_colunas=m["novo"]["tabela_colunas"],
                   tabela_json=m["novo"]["tabela_json"], tabela_resumo=m["novo"]["tabela_resumo"])
        sb.table("page_blocks").update({"markdown_text": m["novo"]["md"], "layout": lay}).eq("id", m["b"]["id"]).execute()
        if k % 50 == 0:
            print(f"  {k}/{len(mudam)} tabelas gravadas")
    for pid, (velho, novo_doc, achou, _) in docs_md.items():
        if achou and novo_doc != velho:
            sb.table("pdfs").update({"markdown": novo_doc}).eq("id", pid).execute()
    print(f"gravado: {len(mudam)} tabelas e o documento inteiro de "
          f"{sum(1 for v in docs_md.values() if v[2])} documentos")
    print("\nvetorizar de novo (substituindo) estes documentos:")
    print(",".join(sorted(por_doc)))


if __name__ == "__main__":
    main()
