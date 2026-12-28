"""
Aponta o site para o Supabase local, ou de volta para o Supabase Cloud.

    python3 deploy/supabase/trocar.py local     # depois da cópia dos dados
    python3 deploy/supabase/trocar.py nuvem     # para voltar, se algo der errado

e em seguida `sudo docker compose up -d --force-recreate api` para a API ler o
.env novo.

`local` faz, no .env:
  - SUPABASE_URL vira http://supabase:8000 (o portão interno do compose);
  - SUPABASE_ANON_KEY e SUPABASE_SERVICE_ROLE_KEY recebem SUPA_ANON_KEY e
    SUPA_SERVICE_KEY;
  - as três da nuvem ficam guardadas como NUVEM_SUPABASE_*, para a volta;
  - SUPABASE_URL_PUBLICA recebe SUPA_SITE_URL: é por ele que as URLs assinadas
    saem para o navegador e o Colab (api/armazenamento.py);
  - se não houver LOTE_SEGREDO, ele recebe a service key da NUVEM. O ticket do
    lote de extração é assinado com ela; sem isso, todo lote baixado antes da
    troca seria recusado pelo site.

`nuvem` desfaz exatamente isso. Antes de mexer, as duas guardam uma cópia do
.env em .env.antes-da-troca-<data>. Nenhum valor aparece na tela.

ATENÇÃO à volta: o que for gravado no Supabase local depois da troca (edições,
extrações, contas) NÃO está na nuvem. Voltar é para as primeiras horas.

Só biblioteca padrão: roda com o python3 do Ubuntu, fora do Docker.
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

RAIZ = Path(__file__).resolve().parents[2]
INTERNA = "http://supabase:8000"
TRIO = ("SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SERVICE_ROLE_KEY")
INICIO = "# ── troca para o Supabase local (deploy/supabase/trocar.py) ──"
FIM = "# ── fim da troca ──"


def _chave(linha: str) -> str | None:
    s = linha.strip()
    if not s or s.startswith("#") or "=" not in s:
        return None
    return s.split("=", 1)[0].strip()


def valores(linhas: list[str]) -> dict[str, str]:
    return {k: l.split("=", 1)[1] for l in linhas if (k := _chave(l))}


def na_nuvem(url: str) -> bool:
    return (urlsplit(url.strip().strip("'\"")).hostname or "").endswith(".supabase.co")


def _troca_valor(linhas: list[str], nome: str, valor: str) -> None:
    achou = [i for i, l in enumerate(linhas) if _chave(l) == nome]
    if len(achou) != 1:
        raise SystemExit(f"esperava UMA linha {nome}= no .env, achei {len(achou)}")
    linhas[achou[0]] = f"{nome}={valor}"


def para_local(linhas: list[str]) -> list[str]:
    v = valores(linhas)
    falta = [n for n in ("SUPA_ANON_KEY", "SUPA_SERVICE_KEY", "SUPA_SITE_URL") + TRIO
             if not v.get(n)]
    if falta:
        raise SystemExit(f"faltam no .env: {', '.join(falta)} "
                         "(rodou deploy/supabase/gerar_segredos.py?)")
    if INICIO in linhas or not na_nuvem(v["SUPABASE_URL"]):
        raise SystemExit("o .env já não aponta para o Supabase Cloud: nada foi mudado.")
    if any(n in v for n in ("SUPABASE_URL_PUBLICA",) + tuple("NUVEM_" + t for t in TRIO)):
        raise SystemExit("o .env já tem SUPABASE_URL_PUBLICA ou NUVEM_SUPABASE_*: "
                         "confira à mão antes de trocar.")
    novas = list(linhas)
    _troca_valor(novas, "SUPABASE_URL", INTERNA)
    _troca_valor(novas, "SUPABASE_ANON_KEY", v["SUPA_ANON_KEY"])
    _troca_valor(novas, "SUPABASE_SERVICE_ROLE_KEY", v["SUPA_SERVICE_KEY"])
    bloco = ["", INICIO,
             "# as três de antes, para `trocar.py nuvem` desfazer"]
    bloco += [f"NUVEM_{t}={v[t]}" for t in TRIO]
    bloco += ["# por onde as URLs assinadas saem para o navegador e o Colab",
              f"SUPABASE_URL_PUBLICA={v['SUPA_SITE_URL'].rstrip('/')}"]
    if "LOTE_SEGREDO" not in v:
        bloco += ["# o ticket dos lotes já baixados foi assinado com a service key da nuvem",
                  f"LOTE_SEGREDO={v['SUPABASE_SERVICE_ROLE_KEY']}"]
    bloco.append(FIM)
    while novas and not novas[-1].strip():
        novas.pop()
    return novas + bloco


def para_nuvem(linhas: list[str]) -> list[str]:
    if INICIO not in linhas or FIM not in linhas:
        raise SystemExit("o .env não tem o bloco da troca: nada foi mudado.")
    i, f = linhas.index(INICIO), linhas.index(FIM)
    bloco = valores(linhas[i:f + 1])
    falta = [t for t in TRIO if not bloco.get("NUVEM_" + t)]
    if falta:
        raise SystemExit(f"o bloco da troca não tem NUVEM_{', NUVEM_'.join(falta)}")
    inicio = i - 1 if i > 0 and not linhas[i - 1].strip() else i
    novas = linhas[:inicio] + linhas[f + 1:]
    for t in TRIO:
        _troca_valor(novas, t, bloco["NUVEM_" + t])
    return novas


def aplicar(env: Path, destino: str) -> Path:
    bruto = env.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in bruto else "\n"
    linhas = bruto.split(nl)
    final = linhas[-1] == ""
    if final:
        linhas = linhas[:-1]
    novas = para_local(linhas) if destino == "local" else para_nuvem(linhas)
    copia = env.with_name(f".env.antes-da-troca-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(env, copia)
    env.write_bytes((nl.join(novas) + (nl if final else "")).encode("utf-8"))
    return copia


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("destino", choices=["local", "nuvem"])
    p.add_argument("--env", default=str(RAIZ / ".env"))
    a = p.parse_args()
    env = Path(a.env)
    copia = aplicar(env, a.destino)
    print(f"{env}: agora aponta para o Supabase {'local (http://supabase:8000)' if a.destino == 'local' else 'Cloud'}")
    print(f"cópia do .env de antes: {copia}")
    print("Para valer: sudo docker compose up -d --force-recreate api")


if __name__ == "__main__":
    sys.exit(main())
