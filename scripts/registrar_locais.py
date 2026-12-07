"""
Cadastra PDFs que estão na sua máquina, com os metadados de um JSON, como "a extrair".

É o caminho para artigos que a curadoria ainda não aprovou nem tem o PDF anexado
(o botão "Cadastrar" do site só aceita aprovado com PDF na curadoria). Quando acha
o artigo na curadoria (pelo DOI ou pelo título), o documento entra com o status
dela ("Pendente", por exemplo), guarda o id em `article_metadata.api_id` e o
registro em `raw`. O site mostra esse status nas abas de extração e vetorização,
sem impedir nenhuma das duas. Fora da curadoria, entra sem status.

Cada PDF é casado com o seu metadado pelo DOI escrito nas duas primeiras páginas
(ou no nome do arquivo). PDF sem casamento único fica de fora e é avisado.

    python scripts/registrar_locais.py --pasta <pasta dos PDFs> --metadados <arquivo.json>
    python scripts/registrar_locais.py --pasta ... --metadados ... --aplicar

Sem --aplicar só mostra o que faria. Com --aplicar: sobe o PDF para o bucket
`pdfs`, cria a linha em `pdfs` e em `article_metadata`, registra no audit_log e
já marca o pedido de extração (como o botão "Solicitar extração"), para o lote do
site trazer esses primeiro. `--sem-pedido` cadastra sem pedir extração.

O JSON é uma lista com as chaves "Título", "Autores", "Ano", "Periódico",
"Volume", "Número", "Páginas", "DOI", "Afiliações", "Resumo", "Palavras-chave",
"Idioma" e "Tipo de Documento".
"""
import argparse
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import fitz
from dotenv import load_dotenv
from supabase import create_client

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")
BACKUPS = ROOT.parent / "backups"


def sem_acento(s: str) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


def compacto(s: str) -> str:
    """Só letras e números, minúsculo: para comparar DOI e título."""
    return re.sub(r"[^a-z0-9]", "", sem_acento(s).lower())


def slug(m: dict) -> str:
    """sobrenome-ano-titulo, até 60 caracteres, sem traço no fim."""
    autor = (m.get("Autores") or "").split(";")[0].split(",")[0]
    base = f"{autor} {m.get('Ano') or ''} {m.get('Título') or ''}"
    s = re.sub(r"[^a-z0-9]+", "-", sem_acento(base).lower()).strip("-")
    if len(s) > 60:
        s = s[:61].rsplit("-", 1)[0]
    return s.strip("-") + ".pdf"


def texto_inicial(pdf: Path) -> tuple[str, int]:
    doc = fitz.open(pdf)
    try:
        return " ".join(doc[i].get_text() for i in range(min(2, doc.page_count))), doc.page_count
    finally:
        doc.close()


def casar(pdfs: list[Path], metas: list[dict]) -> tuple[list[tuple[Path, dict, int]], list[str]]:
    """(pdf, metadado, páginas) para cada casamento único pelo DOI."""
    pares, avisos, usados = [], [], {}
    for pdf in pdfs:
        try:
            texto, paginas = texto_inicial(pdf)
        except Exception as e:
            avisos.append(f"{pdf.name}: não abre ({e})")
            continue
        alvo = compacto(texto) + compacto(pdf.stem)
        achados = [m for m in metas if m.get("DOI") and compacto(m["DOI"]) in alvo]
        if len(achados) != 1:
            avisos.append(f"{pdf.name}: {len(achados)} metadados com o DOI no PDF; fica de fora")
            continue
        doi = achados[0]["DOI"]
        if doi in usados:
            avisos.append(f"{pdf.name}: mesmo DOI de {usados[doi]}; fica de fora")
            continue
        usados[doi] = pdf.name
        pares.append((pdf, achados[0], paginas))
    sem_pdf = [m["DOI"] for m in metas if m.get("DOI") not in usados]
    if sem_pdf:
        avisos.append(f"metadados sem PDF: {', '.join(sem_pdf)}")
    return pares, avisos


def inicio_titulo(t: str) -> str:
    """60 primeiros caracteres do título compacto, sem tag HTML. A curadoria às
    vezes guarda o preprint, com o título quase igual ("responses" no lugar de
    "response", nome de espécie em <i>) e outro DOI."""
    return compacto(re.sub(r"<[^>]+>", "", t or ""))[:60]


def da_curadoria(metas: list[dict]) -> dict[str, dict]:
    """DOI do JSON -> registro da curadoria (pelo DOI, senão pelo início do título)."""
    from api import curadoria as C
    try:
        artigos = C.baixar()
    except Exception as e:
        print(f"  (curadoria fora do ar, sigo só com o JSON: {e})")
        return {}
    por_doi = {compacto(C.texto(a.get("doi"))): a for a in artigos if C.texto(a.get("doi"))}
    por_titulo = {inicio_titulo(C.texto(a.get("title"))): a for a in artigos if C.texto(a.get("title"))}
    saida = {}
    for m in metas:
        a = por_doi.get(compacto(m.get("DOI"))) or por_titulo.get(inicio_titulo(m.get("Título")))
        if a:
            saida[m["DOI"]] = a
    return saida


def linha_metadados(m: dict, a: dict | None, arquivo: str, pdf_id: str, agora: str) -> dict:
    from api.curadoria import texto
    a = a or {}

    def campo(chave_json: str, chave_api: str = "") -> str:
        return (m.get(chave_json) or "").strip() or (texto(a.get(chave_api)) if chave_api else "")

    try:
        ano = int(str(m.get("Ano") or texto(a.get("year")))[:4])
    except ValueError:
        ano = None
    # registro do preprint (casado pelo título): a editora é a do servidor de preprint
    mesmo_doi = compacto(texto(a.get("doi"))) == compacto(m.get("DOI"))
    return {
        "pdf_id": pdf_id,
        "title": campo("Título", "title"),
        "authors": campo("Autores", "authors"),
        "journal": campo("Periódico", "journalTitle"),
        "year": ano,
        "doi": campo("DOI", "doi"),
        "abstract": campo("Resumo", "abstract"),
        "keywords": campo("Palavras-chave", "keywords"),
        "volume": campo("Volume", "volume"),
        "issue": campo("Número", "issue"),
        "pages": campo("Páginas", "pages"),
        "institution": campo("Afiliações", "institution"),
        "document_type": campo("Tipo de Documento", "documentType"),
        "publisher": texto(a.get("publisher")) if mesmo_doi else "",
        "location": texto(a.get("location")),
        "category": texto(a.get("category")),
        "nutrients": texto(a.get("nutrients")),
        "crops": texto(a.get("cropsPresent")),
        "tools": texto(a.get("toolsAndTechniques")),
        "api_id": texto(a.get("_id")),
        "raw": {"origem": "registrar_locais.py", "arquivo": arquivo,
                "metadados": m, "curadoria": a or None},
        "synced_at": agora,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--pasta", required=True, type=Path)
    ap.add_argument("--metadados", required=True, type=Path)
    ap.add_argument("--aplicar", action="store_true")
    ap.add_argument("--sem-pedido", action="store_true")
    args = ap.parse_args()

    metas = json.loads(args.metadados.read_text(encoding="utf-8"))
    pdfs = sorted(args.pasta.glob("*.pdf"))
    print(f"{len(pdfs)} PDFs em {args.pasta}, {len(metas)} metadados em {args.metadados.name}\n")

    pares, avisos = casar(pdfs, metas)
    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    no_banco = sb.table("pdfs").select("id,pdf_file,document_url").execute().data
    arquivos = {p["pdf_file"] for p in no_banco} | {p["document_url"] for p in no_banco if p["document_url"]}
    dois = {compacto(x["doi"]) for x in sb.table("article_metadata").select("doi").execute().data
            if x.get("doi")}
    cur = da_curadoria([m for _, m, _ in pares])

    plano, slugs = [], set()
    for pdf, m, paginas in pares:
        s = slug(m)
        if compacto(m["DOI"]) in dois:
            avisos.append(f"{pdf.name}: DOI {m['DOI']} já está no banco; fica de fora")
            continue
        if s in arquivos or pdf.name in arquivos or s in slugs:
            avisos.append(f"{pdf.name}: o nome {s} já existe; fica de fora")
            continue
        slugs.add(s)
        a = cur.get(m["DOI"])
        plano.append((pdf, m, paginas, s, a))
        st = f"curadoria {a.get('_id')} ({a.get('status')})" if a else "fora da curadoria"
        if a and compacto(str(a.get("doi") or "")) != compacto(m["DOI"]):
            st += f", pelo título; lá o DOI é {a.get('doi')}"
        print(f"  {pdf.name:36} -> {s}")
        print(f"  {'':36}    {paginas} pág. | {m['DOI']} | {st}")
    print(f"\n{len(plano)} para cadastrar, {sum(p[2] for p in plano)} páginas")
    for av in avisos:
        print("  AVISO:", av)
    if not args.aplicar:
        print("\nNada gravado. Rode de novo com --aplicar para cadastrar.")
        return

    agora = datetime.now(timezone.utc).isoformat(timespec="seconds")
    feitos = []
    for pdf, m, paginas, s, a in plano:
        sb.storage.from_("pdfs").upload(s, pdf.read_bytes(),
                                        {"content-type": "application/pdf", "upsert": "false"})
        linha = {"pdf_file": s, "total_pages": paginas, "approved": True, "approved_at": agora,
                 "extracted": False, "vectorized": False, "document_url": pdf.name,
                 "curation_status": str((a or {}).get("status") or "").strip() or None}
        if not args.sem_pedido:
            linha |= {"extraction_requested_at": agora,
                      "extraction_requested_by": "registrar_locais.py"}
        pdf_id = sb.table("pdfs").insert(linha).execute().data[0]["id"]
        sb.table("article_metadata").insert(linha_metadados(m, a, pdf.name, pdf_id, agora)).execute()
        try:
            sb.table("audit_log").insert({
                "evento": "pdf_ingerido", "ator": "registrar_locais.py", "alvo": pdf_id,
                "detalhe": {"origem": "arquivo local", "arquivo": pdf.name, "slug": s,
                            "paginas": paginas, "doi": m["DOI"],
                            "api_id": (a or {}).get("_id"),
                            "pedido_extracao": not args.sem_pedido}}).execute()
        except Exception as e:
            print(f"    (auditoria não gravou: {e})")
        feitos.append({"pdf_id": pdf_id, "pdf_file": s, "arquivo": pdf.name, "doi": m["DOI"]})
        print(f"  cadastrado: {s}  ({pdf_id})")

    BACKUPS.mkdir(exist_ok=True)
    saida = BACKUPS / f"registrados_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    saida.write_text(json.dumps(feitos, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{len(feitos)} cadastrados. Lista com os ids em {saida}")


if __name__ == "__main__":
    main()
