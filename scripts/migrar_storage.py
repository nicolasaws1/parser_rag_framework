"""
Copia os arquivos dos buckets do Supabase Cloud para o Supabase local.

Roda no servidor, dentro da imagem da API (que já tem o cliente do Supabase):

    sudo docker compose run --rm api python scripts/migrar_storage.py
    sudo docker compose run --rm api python scripts/migrar_storage.py --apagar-sobras
    sudo docker compose run --rm api python scripts/migrar_storage.py --conferir

Origem: SUPABASE_URL e SUPABASE_SERVICE_ROLE_KEY do .env enquanto eles ainda
apontam para a nuvem; depois da troca, NUVEM_SUPABASE_URL e
NUVEM_SUPABASE_SERVICE_ROLE_KEY (deploy/supabase/trocar.py guarda as duas).
Destino: o portão interno, http://supabase:8000, com SUPA_SERVICE_KEY.

Na nuvem, só lê (lista e baixa). Pode interromper e rodar de novo: o que já
está no destino com o mesmo tamanho não sobe outra vez. Cria os buckets que
faltarem com as mesmas opções (privado, limite, tipos).

  --conferir        só compara os dois lados, não copia nada
  --apagar-sobras   apaga no DESTINO o que não existe mais na origem (o que o
                    site removeu entre o ensaio e a troca)
  --amostra N       baixa N arquivos dos dois lados e compara o conteúdo
                    (padrão 20; 0 desliga)

Sai com código 1 se, no fim, os dois lados não baterem.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

DESTINO_URL = "http://supabase:8000"
PAGINA = 1000


@dataclass(frozen=True)
class Arquivo:
    nome: str
    tamanho: int
    tipo: str
    cache: str


def _cache_em_segundos(valor) -> str:
    """'max-age=3600' -> '3600'. O cliente acrescenta o `max-age=` sozinho."""
    m = re.search(r"\d+", str(valor or ""))
    return m.group(0) if m else "3600"


class Lado:
    """Um Supabase (origem ou destino), pelo cliente oficial."""

    def __init__(self, url: str, chave: str, rotulo: str):
        from supabase import create_client
        self.url, self.rotulo = url.rstrip("/"), rotulo
        self.sb = create_client(self.url, chave)

    # ── buckets ──
    def buckets(self) -> dict[str, dict]:
        fora = {}
        for b in self.sb.storage.list_buckets():
            # sem os campos vazios: a API recusa limite nulo na criação, e a
            # comparação entre os lados fica igual a igual
            op = {"public": bool(b.public), "file_size_limit": b.file_size_limit,
                  "allowed_mime_types": b.allowed_mime_types}
            fora[b.id] = {k: v for k, v in op.items() if v is not None}
        return fora

    def garantir_bucket(self, nome: str, opcoes: dict, existentes: dict) -> str:
        if nome not in existentes:
            self.sb.storage.create_bucket(nome, options=opcoes)
            return "criado"
        if existentes[nome] != opcoes:
            self.sb.storage.update_bucket(nome, opcoes)
            return "ajustado"
        return "igual"

    # ── arquivos ──
    def listar(self, bucket: str, pasta: str = "") -> dict[str, Arquivo]:
        """Todos os arquivos do bucket, descendo nas pastas. Na API do Storage,
        pasta é a entrada sem `id`."""
        fora: dict[str, Arquivo] = {}
        pendentes = [pasta]
        api = self.sb.storage.from_(bucket)
        while pendentes:
            atual = pendentes.pop()
            inicio = 0
            while True:
                itens = api.list(atual, {"limit": PAGINA, "offset": inicio,
                                         "sortBy": {"column": "name", "order": "asc"}})
                for it in itens or []:
                    nome = f"{atual}/{it['name']}" if atual else it["name"]
                    if it.get("id") is None:
                        pendentes.append(nome)
                        continue
                    meta = it.get("metadata") or {}
                    fora[nome] = Arquivo(nome, int(meta.get("size") or 0),
                                         meta.get("mimetype") or "application/octet-stream",
                                         _cache_em_segundos(meta.get("cacheControl")))
                if len(itens or []) < PAGINA:
                    break
                inicio += PAGINA
        return fora

    def baixar(self, bucket: str, nome: str) -> bytes:
        return self.sb.storage.from_(bucket).download(nome)

    def subir(self, bucket: str, a: Arquivo, dados: bytes) -> None:
        self.sb.storage.from_(bucket).upload(
            a.nome, dados, {"content-type": a.tipo, "cache-control": a.cache, "upsert": "true"})

    def apagar(self, bucket: str, nomes: list[str]) -> None:
        for i in range(0, len(nomes), 100):
            self.sb.storage.from_(bucket).remove(nomes[i:i + 100])


def lados_do_ambiente(env=os.environ) -> tuple[str, str, str, str]:
    """(url_origem, chave_origem, url_destino, chave_destino), conferidos."""
    if env.get("NUVEM_SUPABASE_URL"):
        url_o, chave_o = env["NUVEM_SUPABASE_URL"], env.get("NUVEM_SUPABASE_SERVICE_ROLE_KEY", "")
    else:
        url_o, chave_o = env.get("SUPABASE_URL", ""), env.get("SUPABASE_SERVICE_ROLE_KEY", "")
    url_d, chave_d = env.get("SUPA_DESTINO_URL", DESTINO_URL), env.get("SUPA_SERVICE_KEY", "")
    if not (url_o and chave_o):
        raise SystemExit("sem a origem: SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY "
                         "(ou NUVEM_SUPABASE_* depois da troca)")
    if not chave_d:
        raise SystemExit("sem SUPA_SERVICE_KEY no .env (rodou deploy/supabase/gerar_segredos.py?)")
    ho, hd = urlsplit(url_o).netloc.lower(), urlsplit(url_d).netloc.lower()
    if ho == hd:
        raise SystemExit(f"origem e destino são o mesmo endereço ({ho}): nada a copiar")
    if not ho.endswith(".supabase.co"):
        raise SystemExit(f"a origem ({ho}) não é o Supabase Cloud: confira o .env")
    return url_o, chave_o, url_d, chave_d


def _mb(n: int) -> str:
    return f"{n / 2**20:,.1f} MB".replace(",", "X").replace(".", ",").replace("X", ".")


def comparar(o: dict[str, Arquivo], d: dict[str, Arquivo]) -> dict[str, list[str]]:
    return {"faltam": sorted(set(o) - set(d)),
            "diferem": sorted(n for n in set(o) & set(d) if o[n].tamanho != d[n].tamanho),
            "sobram": sorted(set(d) - set(o))}


# Uma conexão que cai no meio ("Server disconnected") é comum numa cópia de
# milhares de arquivos. Cada arquivo tenta de novo antes de entrar nos erros;
# subir de novo não duplica nada (upsert).
TENTATIVAS = 3
ESPERA = 2.0          # segundos, vezes o número da tentativa


def copiar(origem: Lado, destino: Lado, bucket: str, nomes: list[str],
           arqs: dict[str, Arquivo], paralelo: int) -> list[tuple[str, str]]:
    erros: list[tuple[str, str]] = []
    feitos, bytes_ = 0, 0
    t0 = time.time()

    def um(nome: str) -> int:
        for tentativa in range(1, TENTATIVAS + 1):
            try:
                dados = origem.baixar(bucket, nome)
                destino.subir(bucket, arqs[nome], dados)
                return len(dados)
            except Exception:
                if tentativa == TENTATIVAS:
                    raise
                time.sleep(ESPERA * tentativa)
        raise AssertionError("inalcançável")

    with ThreadPoolExecutor(paralelo) as ex:
        futuros = {ex.submit(um, n): n for n in nomes}
        for f in as_completed(futuros):
            nome = futuros[f]
            try:
                bytes_ += f.result()
                feitos += 1
            except Exception as e:                  # segue com o resto; lista no fim
                erros.append((nome, str(e)[:200]))
            if (feitos + len(erros)) % 100 == 0 or feitos + len(erros) == len(nomes):
                print(f"   {bucket}: {feitos + len(erros)}/{len(nomes)}  "
                      f"{_mb(bytes_)}  {time.time() - t0:,.0f} s", flush=True)
    return erros


def conferir_amostra(origem: Lado, destino: Lado, bucket: str, nomes: list[str],
                     n: int) -> list[str]:
    ruins = []
    for nome in random.sample(nomes, min(n, len(nomes))):
        a = hashlib.sha256(origem.baixar(bucket, nome)).hexdigest()
        b = hashlib.sha256(destino.baixar(bucket, nome)).hexdigest()
        if a != b:
            ruins.append(nome)
    return ruins


def rodar(origem: Lado, destino: Lado, so_conferir=False, apagar_sobras=False,
          amostra=20, paralelo=8) -> bool:
    print(f"origem:  {origem.rotulo}\ndestino: {destino.rotulo}\n")
    bks_o = origem.buckets()
    bks_d = destino.buckets()
    tudo_ok = True
    for bucket, opcoes in sorted(bks_o.items()):
        if not so_conferir:
            estado = destino.garantir_bucket(bucket, opcoes, bks_d)
            print(f"== bucket {bucket} ({'público' if opcoes['public'] else 'privado'}): {estado}")
        elif bucket not in bks_d:
            print(f"== bucket {bucket}: FALTA no destino")
            tudo_ok = False
            continue
        else:
            print(f"== bucket {bucket}")
        arq_o = origem.listar(bucket)
        arq_d = destino.listar(bucket)
        dif = comparar(arq_o, arq_d)
        a_copiar = dif["faltam"] + dif["diferem"]
        print(f"   origem {len(arq_o)} arquivos ({_mb(sum(a.tamanho for a in arq_o.values()))}); "
              f"no destino já: {len(arq_d) - len(dif['sobram']) - len(dif['diferem'])}; "
              f"a copiar: {len(a_copiar)}; sobrando no destino: {len(dif['sobram'])}")
        if not so_conferir:
            erros = copiar(origem, destino, bucket, a_copiar, arq_o, paralelo) if a_copiar else []
            for nome, msg in erros[:20]:
                print(f"   ERRO {nome}: {msg}")
            if len(erros) > 20:
                print(f"   ... e mais {len(erros) - 20} erros")
            if apagar_sobras and dif["sobram"]:
                destino.apagar(bucket, dif["sobram"])
                print(f"   apagados no destino: {len(dif['sobram'])} que não existem mais na origem")
            arq_d = destino.listar(bucket)
            dif = comparar(arq_o, arq_d)
        ok = not (dif["faltam"] or dif["diferem"] or dif["sobram"])
        if amostra and arq_o and not (dif["faltam"] or dif["diferem"]):
            ruins = conferir_amostra(origem, destino, bucket, sorted(arq_o), amostra)
            print(f"   amostra de {min(amostra, len(arq_o))} arquivos byte a byte: "
                  f"{'iguais' if not ruins else 'DIFERENTES: ' + ', '.join(ruins[:5])}")
            ok = ok and not ruins
        print(f"   resultado: {'BATE' if ok else 'NÃO BATE'} "
              f"(faltam {len(dif['faltam'])}, diferem {len(dif['diferem'])}, sobram {len(dif['sobram'])})")
        for chave in ("faltam", "diferem", "sobram"):
            for nome in dif[chave][:5]:
                print(f"     {chave}: {nome}")
        tudo_ok = tudo_ok and ok
    extras = sorted(set(bks_d) - set(bks_o))
    if extras:
        print(f"\nbuckets só no destino: {', '.join(extras)}")
    print("\ntudo bate." if tudo_ok else "\nOS DOIS LADOS NÃO BATEM (detalhes acima).")
    return tudo_ok


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--conferir", action="store_true")
    p.add_argument("--apagar-sobras", action="store_true")
    p.add_argument("--amostra", type=int, default=20)
    p.add_argument("--paralelo", type=int, default=8)
    a = p.parse_args()
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    url_o, chave_o, url_d, chave_d = lados_do_ambiente()
    origem = Lado(url_o, chave_o, f"Supabase Cloud ({urlsplit(url_o).netloc.split('.')[0][:4]}…)")
    destino = Lado(url_d, chave_d, f"Supabase local ({urlsplit(url_d).netloc})")
    return 0 if rodar(origem, destino, a.conferir, a.apagar_sobras, a.amostra, a.paralelo) else 1


if __name__ == "__main__":
    sys.exit(main())
