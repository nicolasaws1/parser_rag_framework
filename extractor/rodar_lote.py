"""
Extrai um lote baixado do site e devolve o zip para subir de volta.

    python extractor/rodar_lote.py lote_20261023-1530-ab12cd.zip
    python extractor/rodar_lote.py lote_....zip --hibrido      # com Docling

Não precisa de .env nem de chave do banco. O caminho inteiro é:

    site (aba Extração) --baixa lote.zip--> aqui --cada documento pronto--> site

Envio direto: o lote.json traz o endereço do site e um ticket. Enquanto o
extrator roda, a cada documento que termina as imagens (páginas e recortes de
figura) sobem direto no bucket do Supabase por URL assinada, e ao site vai só o
texto. Nenhum envio chega perto dos 100 MB do Cloudflare, e o documento já
aparece no site enquanto o lote segue. O extracao_<lote>.zip só é gerado com o
que não conseguiu ir (ticket vencido, site fora do ar); esse vai pela aba
Extração, como antes. `--sem-envio` desliga o envio e gera o zip inteiro.

O lote traz `pdfs/`, `metadados_api.json` e `lote.json`. Este script extrai os
PDFs e devolve o resultado junto com o mesmo `lote.json`, que tem o id de cada
documento no banco: é por ele que o upload casa o resultado com o documento, e
não pelo nome do arquivo, que o extrator reescreve.

Cada lote extrai na sua própria pasta. Se a sessão cair, rode de novo com o
mesmo zip, mesmo numa sessão nova: antes de começar, o site diz quais
documentos do lote já gravou, e esses não voltam para a GPU.

Roda igual no Colab e num servidor com GPU. A pasta de trabalho é $SB100_DIR,
que no Colab é /content.
"""
import argparse
import io
import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

AQUI = Path(__file__).resolve().parent


def pasta_base() -> Path:
    if os.environ.get("SB100_DIR"):
        return Path(os.environ["SB100_DIR"])
    return Path("/content") if Path("/content").is_dir() else Path.cwd() / "trabalho"


class Recusado(Exception):
    """O site respondeu e disse não: tentar de novo não adianta."""

    def __init__(self, status: int, motivo: str):
        super().__init__(f"{status}: {motivo}")
        self.status, self.motivo = status, motivo


class Enviador:
    """Manda ao site cada documento que o extrator termina, enquanto o resto roda.

    O extrator grava export/<slug>/ inteiro e só depois põe o slug no
    export/index.json; por isso o que está no índice já está completo.
    """

    TENTATIVAS = 3

    def __init__(self, envio: dict, docs: list[dict], export: Path):
        import requests          # só aqui: sem envio, o script roda sem ele
        self.rq = requests
        self.site = (os.environ.get("SB100_SITE") or envio.get("site") or "").rstrip("/")
        self.ticket = envio.get("ticket") or ""
        self.ids = {d["slug"]: d["pdf_id"] for d in docs if d.get("slug") and d.get("pdf_id")}
        self.export = export
        self.enviados: dict[str, dict] = {}    # slug -> resposta do site
        self.no_site: set[str] = set()         # já estavam extraídos lá
        self.falhas: dict[str, str] = {}       # slug -> motivo
        self.tentativas: dict[str, int] = {}
        self.parado: str | None = None         # motivo para não tentar mais nada
        self.seguidas = 0                      # falhas de rede em seguida, de documentos diferentes
        self._fim = threading.Event()
        self._fio = threading.Thread(target=self._vigiar, daemon=True)

    def preparar(self) -> bool:
        """Confere o site e o ticket, e anota em `no_site` o que já foi gravado
        lá (numa rodada que caiu, por exemplo). Falso = envio desligado."""
        try:
            self.rq.get(self.site + "/api/health", timeout=30).raise_for_status()
            r = self._pedir("/api/extracao/direto/situacao", json={"ticket": self.ticket})
        except Recusado as e:
            if e.status == 403:
                self.parado = e.motivo
            r = {}                   # outra recusa: só não dá para saber o que já foi
        except Exception as e:
            self.parado = f"o site {self.site} não respondeu ({type(e).__name__})"
        if self.parado:
            print(f"envio direto desligado: {self.parado}. O resultado sai num zip.\n")
            return False
        por_id = {v: k for k, v in self.ids.items()}
        self.no_site = {por_id[i] for i in r.get("extraidos", []) if i in por_id}
        return True

    def comecar(self) -> None:
        print(f"envio direto ao site ligado: {self.site}\n"
              "cada documento entra no site assim que termina (linhas 📤)\n")
        self._fio.start()

    def terminar(self) -> None:
        self._fim.set()
        if self._fio.is_alive():
            self._fio.join()

    def resolvidos(self) -> set[str]:
        return set(self.enviados) | self.no_site

    # ── o laço ──
    def _prontos(self) -> list[str]:
        try:
            idx = json.loads((self.export / "index.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []            # ainda não existe ou está sendo escrito: fica para a volta seguinte
        feitos = self.resolvidos() | set(self.falhas)
        return [e["slug"] for e in idx if e.get("slug") in self.ids and e["slug"] not in feitos]

    def _vigiar(self) -> None:
        while not self.parado:
            ultima = self._fim.is_set()      # o extrator já acabou: esta é a volta final
            for slug in self._prontos():
                if self.parado:
                    break
                self._tentar(slug)
            if ultima and not self._prontos():
                return
            if ultima:
                time.sleep(5)                # sobrou falha a repetir
            else:
                self._fim.wait(5)

    def _tentar(self, slug: str) -> None:
        n = self.tentativas[slug] = self.tentativas.get(slug, 0) + 1
        try:
            r = self.enviar_um(slug)
            self.enviados[slug] = r
            self.seguidas = 0
            print(f"📤 no site: {slug} ({r.get('paginas')} páginas, {r.get('blocos')} blocos, "
                  f"{r.get('recortes_do_extrator')} figura(s) com o recorte do extrator)")
        except Recusado as e:
            if e.status == 409:
                self.no_site.add(slug)
                print(f"📤 {slug}: já estava extraído no site ({e.motivo}); nada enviado")
            elif e.status == 403:
                # o ticket vale para o lote inteiro: se ele não serve, nenhum vai
                self.parado = e.motivo
                print(f"📤 envio direto parado: {e.motivo}. O que faltar vai no zip.")
            else:
                self.falhas[slug] = e.motivo
                print(f"📤 {slug} recusado pelo site: {e.motivo}. Vai no zip.")
        except Exception as e:
            self.seguidas += 1
            if self.seguidas >= 3 * self.TENTATIVAS:
                self.parado = f"falhas seguidas de rede (a última: {str(e)[:120]})"
                print(f"📤 envio direto parado: {self.parado}. O que faltar vai no zip.")
                return
            if n >= self.TENTATIVAS:
                self.falhas[slug] = str(e)[:200]
                print(f"📤 {slug} não foi ({n} tentativas): {str(e)[:200]}. Vai no zip.")
            else:
                print(f"📤 {slug}: falhou ({str(e)[:120]}); tento de novo na próxima volta")

    # ── um documento ──
    def _pedir(self, caminho: str, **kw) -> dict:
        """POST ao site. Erro de rede e 5xx tentam de novo; 4xx é resposta final."""
        for i in range(4):
            try:
                r = self.rq.post(self.site + caminho, timeout=180, **kw)
            except Exception:
                if i == 3:
                    raise
                time.sleep(5 * (i + 1))
                continue
            if r.status_code == 429:
                time.sleep(min(int(r.headers.get("Retry-After") or 15), 70))
                continue
            if r.status_code >= 500 and i < 3:
                time.sleep(5 * (i + 1))
                continue
            if r.status_code >= 400:
                try:
                    motivo = r.json().get("detail")
                except ValueError:
                    motivo = r.text[:200]
                raise Recusado(r.status_code, str(motivo))
            return r.json()
        raise RuntimeError(f"o site não respondeu a {caminho}")

    def _subir(self, url: str, arquivo: Path) -> None:
        dados = arquivo.read_bytes()
        for i in range(4):
            try:
                r = self.rq.put(url, data=dados, timeout=120,
                                headers={"Content-Type": "image/jpeg", "x-upsert": "true"})
                if r.status_code < 300:
                    return
                erro = f"{r.status_code} {r.text[:150]}"
            except Exception as e:
                erro = str(e)
            time.sleep(3 * (i + 1))
        raise RuntimeError(f"{arquivo.name} não subiu ao bucket: {erro}")

    def enviar_um(self, slug: str) -> dict:
        pasta, pdf_id = self.export / slug, self.ids[slug]
        arquivos = [f"{sub}/{f.name}" for sub in ("pages", "figures")
                    for f in sorted((pasta / sub).glob("*.jpg"))]
        base = {"ticket": self.ticket, "pdf_id": pdf_id, "slug": slug}
        for i in range(0, len(arquivos), 100):
            parte = arquivos[i:i + 100]
            urls = self._pedir("/api/extracao/direto/urls", json={**base, "arquivos": parte})["urls"]
            with ThreadPoolExecutor(8) as ex:
                list(ex.map(lambda a: self._subir(urls[a], pasta / a), parte))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for nome in ("layout.json", "document.md"):
                z.write(pasta / nome, nome)
        return self._pedir("/api/extracao/direto/concluir",
                           data={**base, "enviados": json.dumps(arquivos)},
                           files={"arquivo": ("texto.zip", buf.getvalue(), "application/zip")})


def empacotar(export: Path, destino: Path, fora: set[str]) -> tuple[Path, int]:
    """O zip para a aba Extração, sem os documentos de `fora` (os que já foram)."""
    idx = [e for e in json.loads((export / "index.json").read_text(encoding="utf-8"))
           if e.get("slug") not in fora]
    with zipfile.ZipFile(destino, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("index.json", json.dumps(idx, ensure_ascii=False, indent=2))
        for extra in ("lote.json", "erros.json"):
            if (export / extra).exists():
                z.write(export / extra, extra)
        for e in idx:
            for f in sorted((export / e["slug"]).rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(export).as_posix())
    return destino, len(idx)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("lote", help="o lote_*.zip baixado na aba Extração")
    p.add_argument("--hibrido", action="store_true", help="Docling nas páginas de texto")
    p.add_argument("--layout", choices=("heron", "rt-doclayout"), default=None,
                   help="modelo de layout do Docling no híbrido: heron (padrão do Docling) ou "
                        "rt-doclayout (PP-DocLayoutV3); rt-doclayout já liga o --hibrido")
    p.add_argument("--sem-envio", action="store_true",
                   help="não manda nada ao site; gera o zip inteiro para a aba Extração")
    a = p.parse_args()
    if a.layout:
        os.environ["DOCLING_LAYOUT"] = a.layout
        if a.layout != "heron" and not a.hibrido:
            print(f"--layout {a.layout} é do Docling: rodando no modo híbrido")
            a.hibrido = True

    origem = Path(a.lote)
    if not origem.exists():
        sys.exit(f"não achei {origem}")
    with zipfile.ZipFile(origem) as z:
        try:
            man = json.loads(z.read("lote.json"))
        except KeyError:
            sys.exit("o zip não tem lote.json: baixe o lote pela aba Extração do site")
        lote = man["lote"]
        trab = pasta_base() / f"lote_{lote}"
        trab.mkdir(parents=True, exist_ok=True)
        z.extractall(trab)

    docs = man.get("documentos", [])
    pags = sum(d.get("paginas") or 0 for d in docs)
    print(f"lote {lote}: {len(docs)} documento(s), {pags} páginas, criado por {man.get('criado_por')}")
    print(f"pasta de trabalho: {trab}\n")

    # SB100_EXTRATOR troca o extrator: serve para testar o caminho inteiro sem GPU,
    # e para quem quiser comparar outro extrator no mesmo formato de saida
    extrator = Path(os.environ.get("SB100_EXTRATOR") or
                    AQUI / ("extrator_hibrido.py" if a.hibrido else "extrator_chandra.py"))
    amb = dict(os.environ, SB100_DIR=str(trab))
    export = trab / "export"
    envio = man.get("envio") or {}
    enviador = None
    if a.sem_envio:
        print("envio direto desligado (--sem-envio): o resultado sai num zip\n")
    elif not envio.get("ticket"):
        print("este lote não traz ticket de envio (site anterior a ele): o resultado sai num zip\n")
    else:
        enviador = Enviador(envio, docs, export)
        if not enviador.preparar():
            enviador = None

    # o que já está no site (a sessão caiu e o lote roda de novo) não volta à GPU
    pular = set(enviador.no_site) if enviador else set()
    if pular:
        print(f"{len(pular)} documento(s) deste lote já estão no site; não extraio de novo:")
        for d in docs:
            if d["slug"] in pular:
                print(f"   {d['arquivo']}")
                (trab / "pdfs" / d["arquivo"]).unlink(missing_ok=True)
        print()
    destino = pasta_base() / f"extracao_{lote}.zip"
    if not any((trab / "pdfs").glob("*.pdf")):
        destino.unlink(missing_ok=True)
        print("todos os documentos deste lote já estão no site; nada a extrair")
        return

    if enviador:
        enviador.comecar()
    try:
        r = subprocess.run([sys.executable, str(extrator)], env=amb)
    finally:
        if enviador:
            print("\nesperando os últimos envios ao site…")
            enviador.terminar()
    if r.returncode != 0:
        print(f"\no extrator saiu com código {r.returncode}; fica o que terminou")

    if not (export / "index.json").exists():
        sys.exit("nada foi extraído: sem export/index.json")
    (export / "lote.json").write_bytes((trab / "lote.json").read_bytes())

    feitos = {e["slug"] for e in json.loads((export / "index.json").read_text(encoding="utf-8"))}
    if not feitos:
        sys.exit("\nnenhum documento extraído (o erro de cada um está acima e em "
                 f"{export / 'erros.json'}); nada a enviar ao site")
    faltam = [d["arquivo"] for d in docs if d["slug"] not in feitos | pular]
    print(f"\n{len(feitos)} de {len(docs) - len(pular)} extraído(s)"
          + (f" ({len(pular)} já estavam no site)" if pular else ""))
    for f in faltam:
        print(f"   faltou: {f}")

    foram = enviador.resolvidos() if enviador else set()
    if enviador:
        print(f"{len(enviador.enviados)} gravado(s) no site pelo envio direto"
              + (f", {len(enviador.no_site)} já estavam lá" if enviador.no_site else ""))
        for slug, motivo in enviador.falhas.items():
            print(f"   não foi: {slug}: {motivo}")
        if enviador.parado:
            print(f"   envio parado: {enviador.parado}")
    if not feitos - foram:
        destino.unlink(missing_ok=True)      # o de uma rodada anterior não vale mais
        print("\ntudo o que foi extraído já está no site; não há zip para enviar")
        return

    zipado, n = empacotar(export, destino, foram)
    print(f"\n{n} documento(s) para subir na aba Extração do site:\n   {zipado}  "
          f"({zipado.stat().st_size / 2**20:.1f} MB)")


if __name__ == "__main__":
    main()
