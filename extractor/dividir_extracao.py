"""
Divide um extracao_*.zip em partes que passam no upload do site.

    python extractor/dividir_extracao.py extracao_20261121-1732-f8624f.zip

O site passa pelo Cloudflare, que recusa com 413 qualquer envio acima de
100 MiB (medido em 21/11/2026: 100 MiB passa, 101 MiB não). As partes saem ao
lado do zip original, com até 90 MiB cada, e cada uma leva o próprio
`index.json` e o `lote.json`, então é enviada sozinha na aba Extração.

Só é preciso quando o envio direto do rodar_lote.py não funcionou: com ele,
cada documento já vai ao site sozinho, assim que termina.

Cada documento vai inteiro numa parte, com a pasta `figures/`: o site guarda
esses recortes (230 DPI) para a busca por imagem. `--sem-figuras` tira essa
pasta; aí o site recorta as figuras do PDF (api/extracao.py, gerar_figuras).
Só usa a biblioteca padrão; roda em qualquer Python 3.9+.
"""
import argparse
import json
import posixpath
import sys
import zipfile
from pathlib import Path

LIMITE_MB = 90


def dividir(origem: Path, limite_mb: int = LIMITE_MB, sem_figuras: bool = False) -> list[Path]:
    with zipfile.ZipFile(origem) as zin:
        nomes = [n for n in zin.namelist() if not n.endswith("/")]
        idx = min((n for n in nomes if posixpath.basename(n) == "index.json"),
                  key=len, default=None)
        if idx is None:
            sys.exit(f"{origem.name} não tem index.json: não é saída do extrator")
        raiz = posixpath.dirname(idx)
        raiz = raiz + "/" if raiz else ""
        index = json.loads(zin.read(idx).decode("utf-8"))
        lote = zin.read(raiz + "lote.json") if raiz + "lote.json" in nomes else None
        if lote is None:
            print("aviso: o zip não tem lote.json; o site vai casar os documentos pelo nome")

        def arquivos(slug):
            pre = f"{raiz}{slug}/"
            return [n for n in nomes if n.startswith(pre)
                    and not (sem_figuras and "figures" in n[len(pre):].split("/"))]

        tamanho = {e["slug"]: sum(zin.getinfo(n).compress_size for n in arquivos(e["slug"]))
                   for e in index}
        limite = limite_mb * 2**20
        partes, atual, soma = [], [], 0
        for e in index:
            if atual and soma + tamanho[e["slug"]] > limite:
                partes.append(atual); atual, soma = [], 0
            atual.append(e); soma += tamanho[e["slug"]]
            if tamanho[e["slug"]] > limite:
                print(f"aviso: {e['slug']} sozinho tem {tamanho[e['slug']]/2**20:.0f} MB")
        if atual:
            partes.append(atual)

        saidas = []
        for i, parte in enumerate(partes, 1):
            destino = origem.with_name(f"{origem.stem}_parte{i}.zip")
            with zipfile.ZipFile(destino, "w", zipfile.ZIP_DEFLATED) as zout:
                zout.writestr("index.json", json.dumps(parte, ensure_ascii=False, indent=2))
                if lote is not None:
                    zout.writestr("lote.json", lote)
                for e in parte:
                    for n in arquivos(e["slug"]):
                        zout.writestr(n[len(raiz):], zin.read(n))
            mb = destino.stat().st_size / 2**20
            print(f"{destino}  {len(parte)} documento(s), {mb:.1f} MB")
            saidas.append(destino)
    return saidas


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("zip", help="o extracao_*.zip gerado pelo rodar_lote.py")
    p.add_argument("--limite-mb", type=int, default=LIMITE_MB)
    p.add_argument("--sem-figuras", action="store_true",
                   help="deixa de fora os recortes figures/; o site recorta do PDF")
    a = p.parse_args()
    origem = Path(a.zip)
    if not origem.exists():
        sys.exit(f"não achei {origem}")
    saidas = dividir(origem, a.limite_mb, a.sem_figuras)
    print(f"\n{len(saidas)} parte(s). Envie uma por vez na aba Extração do site.")


if __name__ == "__main__":
    main()
