"""Refaz o texto das tabelas que a conversão antiga cortou, a partir do HTML que o
Chandra devolveu (guardado intacto em page_blocks.layout.tabela_html).

    python scripts/refazer_tabelas.py              # só simula: diz o que mudaria
    python scripts/refazer_tabelas.py --aplicar    # grava, com cópia de segurança antes

Os defeitos:
  1. a conversão usava a 1ª linha do HTML como cabeçalho e escrevia no Markdown só
     as colunas que existiam nela. Com cabeçalho mesclado (colspan) a 1ª linha é
     mais curta e o resto das colunas sumia; com rowspan nos dados, os valores
     escorregavam para a coluna da esquerda (rodado em 02/12/2026: 479 tabelas);
  2. o LaTeX que o Chandra põe na célula (<math>\\text{g kg}^{-1}</math>) saía cru,
     e <sup>/<sub> saíam colados ("kg ha-1"). Agora: "g kg⁻¹", "± 0,9", "P₂O₅".
O site mostra e o vetorizador usa esse Markdown. A conversão está em
extractor/tabela_html.py; rodar de novo é seguro, só entra o que muda.

Só entra a tabela cujo Markdown muda de verdade (comparação sem espaços, então
"P-resina(mg dm-3)" x "P-resina (mg dm-3)" não conta). Para cada uma:
  page_blocks.markdown_text e layout.md / tabela_colunas / tabela_json / tabela_resumo
  pdfs.markdown: o trecho da tabela no documento inteiro (ver scripts/documento_md.py)
Também acerta o documento inteiro onde uma rodada anterior gravou a tabela nova no
bloco mas não achou o trecho no documento (o texto velho sai das cópias de
segurança em ../backups/tabelas_antes_*.json): foi o caso de 25 tabelas do Boletim 100.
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
sys.path.insert(0, str(RAIZ / "scripts"))
load_dotenv(RAIZ / ".env")
import documento_md as D  # noqa: E402
import tabela_html as T  # noqa: E402

sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
BACKUPS = RAIZ.parent / "backups"


def versoes_antigas() -> dict[str, list[str]]:
    """id do bloco -> textos que a tabela já teve (da cópia mais nova para a mais velha)."""
    v: dict[str, list[str]] = defaultdict(list)
    for arq in sorted(BACKUPS.glob("tabelas_antes_*.json"), reverse=True):
        for b in json.loads(arq.read_text(encoding="utf-8")).get("blocos", []):
            if b.get("markdown_text") and b["markdown_text"] not in v[b["id"]]:
                v[b["id"]].append(b["markdown_text"])
    return v


def linhas_da_tabela(md: str) -> list[str]:
    """As linhas da tabela Markdown, sem espaço nenhum: só o conteúdo conta."""
    return [re.sub(r"\s+", "", l) for l in (md or "").splitlines() if l.strip().startswith("|")]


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

    # documento inteiro (pdfs.markdown): o trecho de cada tabela, procurado na página dela.
    # Entram também as tabelas que uma rodada anterior gravou no bloco sem achar no documento.
    antigas = versoes_antigas()
    por_id = {b["id"]: b for b in blocos}
    mudam_ids = {m["b"]["id"] for m in mudam}
    trocas = defaultdict(list)
    for m in mudam:
        b = m["b"]
        novo = D.no_documento(m["novo"]["md"])
        trocas[b["pdf_id"]].append({
            "pagina": b["page_number"], "ordem": D.ordem((b["layout"] or {}).get("id")), "id": b["id"],
            "pares": [(D.no_documento(v), novo) for v in [m["antigo"]] + antigas.get(b["id"], [])]})
    atrasadas = {}                                       # pdf_id -> [ids] (corrigidas só no documento)
    for bid, vers in antigas.items():
        b = por_id.get(bid)
        if b is None or bid in mudam_ids:
            continue
        atual = D.no_documento(b["markdown_text"])
        trocas[b["pdf_id"]].append({
            "pagina": b["page_number"], "ordem": D.ordem((b["layout"] or {}).get("id")), "id": bid,
            "pares": [(D.no_documento(v), atual) for v in [b["markdown_text"]] + vers]})
    docs_md = {}
    for pid, lista in trocas.items():
        md = (sb.table("pdfs").select("markdown").eq("id", pid).execute().data or [{}])[0].get("markdown") or ""
        novo_doc, achou, faltam = D.trocar(md, lista)
        # trocar() com velho == novo não muda nada: é a tabela que já estava certa no documento
        docs_md[pid] = (md, novo_doc, achou, len(faltam))
        if novo_doc != md:
            velhas = {t["id"] for t in lista if t["id"] not in mudam_ids
                      and D.no_documento(por_id[t["id"]]["markdown_text"]) not in md}
            consertadas = len(velhas - {t["id"] for t in faltam})
            if consertadas:
                atrasadas[pid] = consertadas

    for pid, ms in sorted(por_doc.items(), key=lambda kv: -len(kv[1]))[:12]:
        _, _, _, falhou = docs_md[pid]
        print(f"  {len(ms):3d} tabela(s), +{sum(max(0, m['ganho']) for m in ms):4d} células  {nomes.get(pid, pid)[:58]}"
              + (f"  (documento inteiro: {falhou} trecho(s) não achado(s))" if falhou else ""))
    if len(por_doc) > 12:
        print(f"  ... e mais {len(por_doc) - 12} documentos")
    for pid, n in atrasadas.items():
        print(f"  documento inteiro com {n} tabela(s) velha(s) de rodada anterior, acertadas agora: {nomes.get(pid, pid)[:58]}")
    nao_achados = sum(v[3] for pid, v in docs_md.items() if pid in por_doc)
    if nao_achados:
        print(f"  trechos não achados no documento inteiro: {nao_achados} (o bloco é gravado do mesmo jeito)")

    ex = max(mudam, key=lambda m: m["ganho"], default=None)
    if ex and ex["ganho"] > 0:
        print(f"\nexemplo ({nomes.get(ex['b']['pdf_id'], '')[:40]}, p{ex['b']['page_number']}, +{ex['ganho']} células):")
        print("  antes :", [l for l in ex["antigo"].splitlines() if l.startswith("|")][2:4])
        print("  depois:", [l for l in ex["novo"]["md"].splitlines() if l.startswith("|")][2:4])
    latex = [m for m in mudam if "\\" in m["antigo"]]
    print(f"\ncom LaTeX cru no texto antigo: {len(latex)} tabela(s)")
    if latex:
        m = max(latex, key=lambda m: m["antigo"].count("\\"))
        print(f"exemplo ({nomes.get(m['b']['pdf_id'], '')[:40]}, p{m['b']['page_number']}):")
        print("  antes :", [l for l in m["antigo"].splitlines() if l.startswith("|")][0][:160])
        print("  depois:", [l for l in m["novo"]["md"].splitlines() if l.startswith("|")][0][:160])

    docs_mudam = [pid for pid, v in docs_md.items() if v[1] != v[0]]
    revetorizar = sorted(set(por_doc) | set(docs_mudam))
    print(f"\ndocumento inteiro muda em {len(docs_mudam)} documento(s); vetorizar de novo: {len(revetorizar)}")
    if not aplicar:
        print("\nsimulação: nada foi gravado. Para gravar: python scripts/refazer_tabelas.py --aplicar")
        return

    copia = BACKUPS / f"tabelas_antes_{datetime.now():%Y%m%d-%H%M%S}.json"
    copia.parent.mkdir(parents=True, exist_ok=True)
    copia.write_text(json.dumps({
        "blocos": [{"id": m["b"]["id"], "markdown_text": m["b"]["markdown_text"], "layout": m["b"]["layout"]} for m in mudam],
        "pdfs": [{"id": pid, "markdown": docs_md[pid][0]} for pid in docs_mudam]}, ensure_ascii=False), encoding="utf-8")
    print(f"\ncópia de segurança: {copia}")

    for k, m in enumerate(mudam, 1):
        lay = dict(m["b"]["layout"] or {})
        lay.update(md=m["novo"]["md"], tabela_colunas=m["novo"]["tabela_colunas"],
                   tabela_json=m["novo"]["tabela_json"], tabela_resumo=m["novo"]["tabela_resumo"])
        sb.table("page_blocks").update({"markdown_text": m["novo"]["md"], "layout": lay}).eq("id", m["b"]["id"]).execute()
        if k % 50 == 0:
            print(f"  {k}/{len(mudam)} tabelas gravadas")
    for pid in docs_mudam:
        sb.table("pdfs").update({"markdown": docs_md[pid][1]}).eq("id", pid).execute()
    print(f"gravado: {len(mudam)} tabelas e o documento inteiro de {len(docs_mudam)} documentos")
    print("\nvetorizar de novo (substituindo) estes documentos:")
    print(",".join(revetorizar))


if __name__ == "__main__":
    main()
