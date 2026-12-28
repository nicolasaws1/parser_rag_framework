# -*- coding: utf-8 -*-
"""Preenche o rótulo de layout (extractor/rotulos.py) nos documentos extraídos
antes de o extrator passar a guardá-lo (11/12/2026).

O rótulo do Chandra e do Docling não dá para recuperar sem extrair de novo. O do
YOLO dá: o extrator rodou o DocLayout-YOLO nas mesmas imagens de página de 150
DPI que estão no bucket `images`, então rodar o YOLO de novo nelas devolve as
mesmas regiões que ele viu. Cada bloco recebe a classe da região que contém a
maior parte dele, pela mesma regra que o extrator usa nos blocos do PyMuPDF
(rotulos.pela_regiao_yolo): `titulo`, `texto`, `margem`, `legenda`...

Três passos. O Colab não recebe chave nenhuma, só links temporários de leitura:

    1. python scripts/preencher_rotulos.py preparar
         gera ../rotulos_yolo/paginas_yolo.json: uma URL assinada (48 h) por
         imagem de página. Fica fora do repositório: as URLs dão acesso às imagens.
    2. no Colab: extractor/colab_rotulos_yolo.ipynb, com o paginas_yolo.json.
         Devolve regioes_yolo.jsonl (as regiões do YOLO de cada página).
    3. python scripts/preencher_rotulos.py rotular <regioes_yolo.jsonl>
         só simula: quantos blocos de cada rótulo, comparação com o detector de
         título do chunker, exemplos. Nada é gravado.
       python scripts/preencher_rotulos.py rotular <regioes_yolo.jsonl> --aplicar
         grava em page_blocks.layout (e nas edições manuais), com cópia de
         segurança antes em ../backups/rotulos_antes_*.json.

Só acrescenta `rotulo` e `rotulo_origem` ao layout do bloco. Nada mais muda:
nem `tipo`, nem `block_type`, nem o texto. Bloco que já tem rótulo (extraído
depois da mudança no extrator) não é tocado, então rodar de novo é seguro.
Bloco fora de qualquer região do YOLO fica sem rótulo em vez de um chute.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from supabase import create_client

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "extractor"))
sys.path.insert(0, str(RAIZ))
load_dotenv(RAIZ / ".env")
import rotulos as R  # noqa: E402
from api import chunker  # noqa: E402
from api.armazenamento import publica  # noqa: E402  (URL que o Colab alcança)

PASTA = RAIZ.parent / "rotulos_yolo"
BACKUPS = RAIZ.parent / "backups"
VALIDADE_H = 48
# o mesmo mapa do extrator (DocLayout-YOLO, DocStructBench)
CLASSES_YOLO = {0: 'title', 1: 'plain_text', 2: 'abandon', 3: 'figure', 4: 'figure_caption',
                5: 'table', 6: 'table_caption', 7: 'table_footnote', 8: 'isolate_formula', 9: 'formula_caption'}

_sb = None


def sb():
    global _sb
    if _sb is None:
        _sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    return _sb


def tudo(tabela: str, cols: str, ordem: tuple = ("id",), **filtros) -> list[dict]:
    """Todas as linhas, de 1000 em 1000. Com ordem fixa: sem ela o Postgres pode
    devolver as páginas em ordens diferentes e a paginação pula ou repete linhas."""
    fora, off = [], 0
    while True:
        q = sb().table(tabela).select(cols)
        for k, v in filtros.items():
            q = q.eq(k, v)
        for c in ordem:
            q = q.order(c)
        lote = q.range(off, off + 999).execute().data
        if not lote:
            break
        fora += lote
        off += 1000
    return fora


def extraidos() -> dict[str, str]:
    """pdf_id -> nome do arquivo, dos documentos extraídos."""
    return {p["id"]: p["pdf_file"] for p in tudo("pdfs", "id,pdf_file", extracted=True)}


# ───────────────────────────── 1. preparar ──────────────────────────────────

def preparar(saida: Path) -> None:
    docs = extraidos()
    pags = [p for p in tudo("page_images", "pdf_id,page_number,image_file", ordem=("pdf_id", "page_number")) if p["pdf_id"] in docs]
    pags.sort(key=lambda p: (p["pdf_id"], p["page_number"]))
    urls: dict[str, str] = {}
    caminhos = [p["image_file"] for p in pags]
    for i in range(0, len(caminhos), 200):
        res = sb().storage.from_("images").create_signed_urls(caminhos[i:i + 200], VALIDADE_H * 3600)
        for item in res or []:
            urls[(item.get("path") or "").lstrip("/")] = publica(item.get("signedURL") or item.get("signedUrl"))
    sem = [p for p in pags if not urls.get(p["image_file"].lstrip("/"))]
    agora = datetime.now(timezone.utc)
    corpo = {"criado_em": agora.isoformat(timespec="seconds"),
             "vence_em": (agora + timedelta(hours=VALIDADE_H)).isoformat(timespec="seconds"),
             "yolo": {"repo": "juliozhao/DocLayout-YOLO-DocStructBench",
                      "arquivo": "doclayout_yolo_docstructbench_imgsz1024.pt",
                      "imgsz": 1024, "conf": 0.40},
             "paginas": [{"pdf_id": p["pdf_id"], "page_number": p["page_number"],
                          "url": urls[p["image_file"].lstrip("/")]}
                         for p in pags if urls.get(p["image_file"].lstrip("/"))]}
    saida.mkdir(parents=True, exist_ok=True)
    arq = saida / "paginas_yolo.json"
    arq.write_text(json.dumps(corpo, ensure_ascii=False), encoding="utf-8")
    print(f"documentos extraídos: {len(docs)} | páginas: {len(corpo['paginas'])}"
          + (f" | sem imagem no bucket: {len(sem)}" if sem else ""))
    print(f"links valem {VALIDADE_H} h (até {corpo['vence_em']} UTC)")
    print(f"\nsuba este arquivo no Colab (extractor/colab_rotulos_yolo.ipynb):\n  {arq}")


# ───────────────────────────── 3. rotular ───────────────────────────────────

def ler_regioes(arq: Path) -> tuple[dict, list]:
    """(pdf_id, página) -> regiões. Página que deu erro e depois deu certo numa
    nova rodada da célula conta como feita."""
    regs, erros = {}, {}
    for linha in arq.read_text(encoding="utf-8").splitlines():
        if not linha.strip():
            continue
        r = json.loads(linha)
        chave = (r["pdf_id"], r["page_number"])
        if r.get("erro"):
            erros[chave] = r
        else:
            regs[chave] = r.get("regioes") or []
    return regs, [e for k, e in erros.items() if k not in regs]


def _limpo(md: str) -> str:
    return re.sub(r"[*_#]+", "", chunker._limpo(md or "")).strip()


def rotular(arq: Path, aplicar: bool) -> None:
    regs, erros = ler_regioes(arq)
    docs = extraidos()
    print(f"regiões do YOLO: {len(regs)} páginas" + (f" | {len(erros)} com erro no Colab" if erros else ""))
    blocos = [b for b in tudo("page_blocks", "id,pdf_id,page_number,block_type,bbox,layout")
              if b["pdf_id"] in docs]
    print(f"blocos dos {len(docs)} documentos extraídos: {len(blocos)}")

    mudam, ja, sem_pag, fora = [], 0, 0, 0
    por_rotulo, por_tipo = Counter(), defaultdict(Counter)
    for b in blocos:
        lay = b.get("layout") or {}
        if lay.get("rotulo"):
            ja += 1
            continue
        chave = (b["pdf_id"], b["page_number"])
        if chave not in regs:
            sem_pag += 1
            continue
        rot = R.pela_regiao_yolo(lay.get("bbox") or b.get("bbox"), regs[chave], CLASSES_YOLO)
        tipo = b.get("block_type") or lay.get("tipo") or "?"
        if not rot:
            fora += 1
            por_tipo[tipo]["(sem rótulo)"] += 1
            continue
        por_rotulo[rot["rotulo"]] += 1
        por_tipo[tipo][rot["rotulo"]] += 1
        mudam.append({"b": b, "rot": rot})

    print(f"\nrecebem rótulo: {len(mudam)} | já tinham: {ja} | página sem regiões: {sem_pag}"
          f" | fora de qualquer região (ficam sem): {fora}")
    print("por rótulo:", dict(por_rotulo.most_common()))
    for tipo, c in sorted(por_tipo.items(), key=lambda kv: -sum(kv[1].values())):
        tot = sum(c.values())
        print(f"  {tipo:8s} {tot:6d}  " + ", ".join(f"{k} {100*v/tot:.0f}%" for k, v in c.most_common(5)))

    # o que muda para quem procura título: YOLO x detector de forma do chunker
    textos = [m for m in mudam if (m["b"].get("block_type") or "texto") == "texto"]
    yolo_t = {m["b"]["id"] for m in textos if m["rot"]["rotulo"] == R.TITULO}
    heur_t = {m["b"]["id"] for m in textos if chunker.eh_titulo(m["b"]["layout"].get("md") or "")}
    md = {m["b"]["id"]: _limpo(m["b"]["layout"].get("md") or "") for m in textos}
    rot_de = {m["b"]["id"]: m["rot"]["rotulo"] for m in textos}
    print(f"\ntítulos (blocos de texto): YOLO {len(yolo_t)} | detector do chunker {len(heur_t)}"
          f" | os dois {len(yolo_t & heur_t)} | só YOLO {len(yolo_t - heur_t)} | só chunker {len(heur_t - yolo_t)}")
    random.seed(1)
    for nome, ids in (("só o YOLO chama de título", yolo_t - heur_t),
                      ("só o chunker chama de título (o YOLO diz o quê)", heur_t - yolo_t)):
        amostra = random.sample(sorted(ids), min(25, len(ids)))
        print(f"\n  {nome}, amostra de {len(amostra)}:")
        for i in amostra:
            extra = "" if i in yolo_t else f"  [{rot_de[i]}]"
            print(f"    {md[i][:80]!r}{extra}")
    margem = [md[m["b"]["id"]] for m in textos if m["rot"]["rotulo"] == R.MARGEM]
    print(f"\n  marcados como margem (cabeçalho, rodapé, nº de página), amostra:")
    for t in random.sample(margem, min(12, len(margem))):
        print(f"    {t[:80]!r}")

    # edições manuais: o bloco editado guarda o layout inteiro, então recebe também
    edicoes = [e for e in tudo("document_edits", "pdf_id,layout", ordem=("pdf_id",)) if e["pdf_id"] in docs and e.get("layout")]
    ed_mudam = []
    for e in edicoes:
        n_ed, novo = 0, []
        for pg in e["layout"]:
            if not isinstance(pg, dict) or pg.get("blocos") is None:
                novo.append(pg)
                continue
            bls = []
            for bl in pg["blocos"]:
                if isinstance(bl, dict) and not bl.get("rotulo") and (e["pdf_id"], pg.get("n")) in regs:
                    rot = R.pela_regiao_yolo(bl.get("bbox"), regs[(e["pdf_id"], pg.get("n"))], CLASSES_YOLO)
                    if rot:
                        bl = {**bl, **rot}
                        n_ed += 1
                bls.append(bl)
            novo.append({**pg, "blocos": bls})
        if n_ed:
            ed_mudam.append({"pdf_id": e["pdf_id"], "antes": e["layout"], "depois": novo, "n": n_ed})
    if ed_mudam:
        print(f"\nedições manuais: {len(ed_mudam)} documento(s), {sum(e['n'] for e in ed_mudam)} blocos editados recebem rótulo")

    if not aplicar:
        print(f"\nsimulação: nada foi gravado. Para gravar:\n"
              f"  python scripts/preencher_rotulos.py rotular \"{arq}\" --aplicar")
        return

    copia = BACKUPS / f"rotulos_antes_{datetime.now():%Y%m%d-%H%M%S}.json"
    copia.parent.mkdir(parents=True, exist_ok=True)
    copia.write_text(json.dumps({
        "blocos": [{"id": m["b"]["id"], "layout": m["b"]["layout"]} for m in mudam],
        "edicoes": [{"pdf_id": e["pdf_id"], "layout": e["antes"]} for e in ed_mudam]},
        ensure_ascii=False), encoding="utf-8")
    print(f"\ncópia de segurança: {copia}")

    feitos, falhas = 0, []

    def gravar(m):
        lay = {**(m["b"]["layout"] or {}), **m["rot"]}
        sb().table("page_blocks").update({"layout": lay}).eq("id", m["b"]["id"]).execute()

    with ThreadPoolExecutor(8) as ex:
        for m, r in zip(mudam, ex.map(lambda m: _tentar(gravar, m), mudam)):
            if r:
                falhas.append({"id": m["b"]["id"], "erro": r})
            else:
                feitos += 1
            if (feitos + len(falhas)) % 1000 == 0:
                print(f"  {feitos + len(falhas)}/{len(mudam)} blocos")
    for e in ed_mudam:
        sb().table("document_edits").update({"layout": e["depois"]}).eq("pdf_id", e["pdf_id"]).execute()
    print(f"gravado: {feitos} blocos e {len(ed_mudam)} edição(ões) manual(is)"
          + (f" | {len(falhas)} falharam (rode de novo: só os que faltam entram)" if falhas else ""))
    try:
        sb().table("audit_log").insert({
            "evento": "rotulos_preenchidos", "ator": "preencher_rotulos.py", "alvo": "acervo",
            "detalhe": {"blocos": feitos, "falhas": len(falhas), "edicoes": len(ed_mudam),
                        "por_rotulo": dict(por_rotulo), "regioes": str(arq.name),
                        "copia": copia.name}}).execute()
    except Exception as e:
        print(f"(auditoria não gravou: {e})")


def _tentar(f, m):
    for _ in range(3):
        try:
            f(m)
            return None
        except Exception as e:      # rede: tenta de novo
            erro = str(e)[:200]
    return erro


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("preparar", help="gera paginas_yolo.json com as URLs assinadas")
    p.add_argument("--saida", type=Path, default=PASTA)
    r = sub.add_parser("rotular", help="aplica as regiões do YOLO nos blocos (simula sem --aplicar)")
    r.add_argument("regioes", type=Path)
    r.add_argument("--aplicar", action="store_true")
    a = ap.parse_args()
    if a.cmd == "preparar":
        preparar(a.saida)
    else:
        rotular(a.regioes, a.aplicar)


if __name__ == "__main__":
    main()
