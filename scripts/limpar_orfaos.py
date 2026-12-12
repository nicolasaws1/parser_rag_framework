"""
Acha e remove imagens no bucket que nada no banco cita.

    python scripts/limpar_orfaos.py            # só lista (padrão)
    python scripts/limpar_orfaos.py --apagar   # remove

Órfão aparece quando um documento é re-extraído sob outro slug, ou renomeado: as
imagens antigas continuam no bucket sem ninguém apontando para elas. Foi o caso do
Boletim 100, que tinha duas pastas de 511 páginas — 116 MB, 13% do bucket.

Três lugares citam imagem, e faltar um deles apaga arquivo em uso:
  page_images.image_file   as páginas
  page_blocks.layout.fig   os recortes de figura
  document_edits.layout    os recortes nas páginas editadas na curadoria

A conferência é por caminho exato, não por prefixo: um prefixo pode estar
referenciado e ainda assim ter arquivos soltos dentro dele.

Arquivo mexido há menos de HORAS_RECENTE fica: a extração sobe o recorte antes de
gravar o bloco que o cita. Mesmo assim, não use --apagar com extração rodando.
"""
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.extracao import recorte_no_bucket  # noqa: E402

BUCKET = "images"
HORAS_RECENTE = 24


def _linhas(consulta, ordem: str = "id") -> list[dict]:
    """Todas as linhas. Pagina: o PostgREST corta em 1000. Com .order: sem ele falta
    linha entre as páginas, e imagem em uso passa por órfã."""
    fora, off = [], 0
    while True:
        lote = consulta().order(ordem).range(off, off + 999).execute().data
        fora += lote
        if len(lote) < 1000:
            return fora
        off += 1000


def referenciados(sb) -> dict[str, set[str]]:
    """Caminhos citados no banco, por origem."""
    paginas, slug = set(), {}
    for r in _linhas(lambda: sb.table("page_images").select("id,pdf_id,image_file")):
        if r.get("image_file"):
            c = r["image_file"].lstrip("/")
            paginas.add(c)
            slug[r["pdf_id"]] = c.split("/")[0]

    recortes = {recorte_no_bucket(r["fig"], slug.get(r["pdf_id"]))
                for r in _linhas(lambda: sb.table("page_blocks").select("id,pdf_id,fig:layout->>fig")
                                 .not_.is_("layout->>fig", "null")) if r.get("fig")}

    edicoes = set()
    for e in _linhas(lambda: sb.table("document_edits").select("pdf_id,layout"), ordem="pdf_id"):
        for pg in e.get("layout") or []:
            for b in (pg.get("blocos") or []) if isinstance(pg, dict) else []:
                if b.get("fig"):
                    edicoes.add(recorte_no_bucket(b["fig"], slug.get(e["pdf_id"])))
    return {"páginas": paginas, "recortes de figura": recortes, "recortes em edições": edicoes}


def no_bucket(sb) -> dict[str, tuple[int, str]]:
    """caminho -> (bytes, última mudança). Desce em toda subpasta."""
    fora: dict[str, tuple[int, str]] = {}
    pendentes = [""]
    while pendentes:
        pre = pendentes.pop()
        off = 0
        while True:
            lote = sb.storage.from_(BUCKET).list(pre, {"limit": 100, "offset": off})
            if not lote:
                break
            for o in lote:
                caminho = f"{pre}/{o['name']}".lstrip("/")
                meta = o.get("metadata") or {}
                if meta.get("size") is not None:
                    fora[caminho] = (meta["size"], o.get("updated_at") or o.get("created_at") or "")
                else:
                    pendentes.append(caminho)
            off += 100
    return fora


def _recente(quando: str) -> bool:
    if not quando:
        return True               # sem data não dá para saber: fica
    t = datetime.fromisoformat(quando.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - t < timedelta(hours=HORAS_RECENTE)


def separar(arquivos: dict[str, tuple[int, str]], refs: set[str]) -> tuple[dict[str, int], list[str]]:
    """(órfãos com o tamanho, sem citação mas recentes)."""
    soltos = {c: v for c, v in arquivos.items() if c not in refs}
    recentes = sorted(c for c, (_, quando) in soltos.items() if _recente(quando))
    return {c: b for c, (b, _) in soltos.items() if c not in set(recentes)}, recentes


def main(sb, apagar: bool = False) -> None:
    print("lendo o que o banco cita...")
    origens = referenciados(sb)
    for nome, cs in origens.items():
        print(f"  {len(cs):>5} {nome}")
    # chave errada no .env volta lista vazia, sem erro (RLS): tudo pareceria órfão
    if not origens["páginas"] or not origens["recortes de figura"]:
        sys.exit("o banco não devolveu páginas ou recortes; confira a chave do .env. Nada foi apagado.")
    refs = set().union(*origens.values())
    print("varrendo o bucket...")
    arquivos = no_bucket(sb)
    print(f"  {len(arquivos)} objetos, {sum(b for b, _ in arquivos.values())/1024/1024:.0f} MB\n")

    orfaos, recentes = separar(arquivos, refs)
    if recentes:
        print(f"{len(recentes)} sem citação, mas mexidos há menos de {HORAS_RECENTE} h: ficam")
    if not orfaos:
        print("nenhum órfão")
        return

    por_pasta: dict[str, list[int]] = defaultdict(list)
    for c, b in orfaos.items():
        por_pasta[c.split("/")[0]].append(b)
    print(f"órfãos: {len(orfaos)} objetos, {sum(orfaos.values())/1024/1024:.1f} MB")
    for pasta, tamanhos in sorted(por_pasta.items(), key=lambda kv: -sum(kv[1])):
        vivos = sum(1 for c in arquivos if c.split("/")[0] == pasta and c in refs)
        nota = f"  (atenção: {vivos} arquivos VIVOS na mesma pasta)" if vivos else ""
        print(f"   {pasta[:52]:<54} {len(tamanhos):>4} obj  {sum(tamanhos)/1024/1024:>6.1f} MB{nota}")

    if not apagar:
        print("\n(--apagar para remover)")
        return

    alvos = sorted(orfaos)
    print(f"\nremovendo {len(alvos)}...")
    apagados = liberado = 0
    for i in range(0, len(alvos), 100):          # a API do Storage aceita lote
        lote = alvos[i:i + 100]
        try:
            sb.storage.from_(BUCKET).remove(lote)
            apagados += len(lote)
            liberado += sum(orfaos[c] for c in lote)
            print(f"  {apagados}/{len(alvos)}")
        except Exception as e:
            print(f"  ERRO no lote {i}: {str(e)[:70]}")
    print(f"\nremovidos {apagados}, {liberado/1024/1024:.1f} MB liberados")


if __name__ == "__main__":
    from dotenv import load_dotenv
    from supabase import create_client

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    main(create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"]),
         apagar="--apagar" in sys.argv)
