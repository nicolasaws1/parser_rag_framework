"""
Prepara o .env para o MySQL e escolhe em que banco o site lê e grava as tabelas.
Roda no servidor, na pasta do repositório:

    python3 deploy/mysql/ambiente.py preparar        # uma vez, antes de subir o MySQL
    python3 deploy/mysql/ambiente.py usar mysql      # na troca, depois da cópia
    python3 deploy/mysql/ambiente.py usar postgres   # para voltar

`preparar` acrescenta ao .env (e nunca mostra os valores na tela):
    MYSQL_ROOT_SENHA   administração e backup, só de dentro do contêiner
    MYSQL_SITE_SENHA   o usuário do site: lê e grava, não cria nem apaga tabela
    MYSQL_COPIA_SENHA  o usuário de scripts/copiar_banco.py
    BANCO=postgres     o site segue no Postgres até a troca
e liga os perfis `mysql` e `postgrest` em COMPOSE_PROFILES. Não troca o que já
existe: as senhas valem na primeira subida do MySQL, com o volume vazio.

`usar` muda BANCO e o perfil `postgrest` (o PostgREST só serve ao Postgres). Quem
aplica é o `docker compose`: a ordem dos comandos está em docs/mysql.md.

Antes de mexer, guarda uma cópia do .env em .env.antes-da-troca-<data>.
Só biblioteca padrão: roda com o python3 do Ubuntu, fora do Docker.
"""
from __future__ import annotations

import argparse
import secrets
import shutil
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
SENHAS = ("MYSQL_ROOT_SENHA", "MYSQL_SITE_SENHA", "MYSQL_COPIA_SENHA")


def _chave(linha: str) -> str | None:
    s = linha.strip()
    if not s or s.startswith("#") or "=" not in s:
        return None
    return s.split("=", 1)[0].strip()


def valores(linhas: list[str]) -> dict[str, str]:
    return {k: linha.split("=", 1)[1].strip() for linha in linhas if (k := _chave(linha))}


def _por(linhas: list[str], nome: str, valor: str) -> list[str]:
    """Troca a linha que existe; se não existir, acrescenta no fim."""
    achou = [i for i, linha in enumerate(linhas) if _chave(linha) == nome]
    if len(achou) > 1:
        raise SystemExit(f"o .env tem {len(achou)} linhas {nome}=: deixe uma só. Nada foi mudado.")
    novas = list(linhas)
    if achou:
        novas[achou[0]] = f"{nome}={valor}"
    else:
        novas.append(f"{nome}={valor}")
    return novas


def _perfis(linhas: list[str], liga: tuple[str, ...] = (), desliga: tuple[str, ...] = ()) -> list[str]:
    atuais = [p.strip() for p in valores(linhas).get("COMPOSE_PROFILES", "").split(",") if p.strip()]
    novos = [p for p in atuais if p not in desliga] + [p for p in liga if p not in atuais]
    return _por(linhas, "COMPOSE_PROFILES", ",".join(novos))


def preparar(linhas: list[str]) -> list[str]:
    v = valores(linhas)
    ja = [n for n in SENHAS + ("BANCO",) if n in v]
    if ja:
        raise SystemExit(f"o .env já tem {', '.join(ja)}: nada foi mudado.")
    if "supabase" not in v.get("COMPOSE_PROFILES", ""):
        raise SystemExit("COMPOSE_PROFILES não tem `supabase`: o Supabase local vem antes "
                         "(docs/supabase-local.md). Nada foi mudado.")
    while linhas and not linhas[-1].strip():
        linhas = linhas[:-1]
    # só hex: a senha entra em SQL entre aspas
    novas = linhas + ["", f"# ── MySQL (gerado em {time.strftime('%Y-%m-%d')} por deploy/mysql/ambiente.py) ──",
                      "# As senhas não mudam depois da primeira subida: ver docs/mysql.md"]
    novas += [f"{n}={secrets.token_hex(24)}" for n in SENHAS]
    novas += ["# onde o site lê e grava as tabelas: postgres ou mysql", "BANCO=postgres"]
    return _perfis(novas, liga=("mysql", "postgrest"))


def usar(linhas: list[str], banco: str) -> list[str]:
    v = valores(linhas)
    falta = [n for n in SENHAS + ("BANCO",) if not v.get(n)]
    if falta:
        raise SystemExit(f"faltam no .env: {', '.join(falta)} (rode `ambiente.py preparar`)")
    if v["BANCO"] == banco:
        raise SystemExit(f"o .env já está com BANCO={banco}: nada foi mudado.")
    linhas = _por(linhas, "BANCO", banco)
    return _perfis(linhas, desliga=("postgrest",)) if banco == "mysql" \
        else _perfis(linhas, liga=("postgrest",))


def aplicar(env: Path, muda) -> Path:
    bruto = env.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in bruto else "\n"
    novas = muda(bruto.rstrip("\r\n").split(nl))
    copia = env.with_name(f".env.antes-da-troca-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(env, copia)
    env.write_bytes((nl.join(novas) + nl).encode("utf-8"))
    return copia


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--env", default=str(RAIZ / ".env"))
    s = p.add_subparsers(dest="acao", required=True)
    s.add_parser("preparar")
    s.add_parser("usar").add_argument("banco", choices=["mysql", "postgres"])
    a = p.parse_args()
    env = Path(a.env)
    if not env.exists():
        raise SystemExit(f"não achei {env}")
    copia = aplicar(env, preparar if a.acao == "preparar" else lambda ls: usar(ls, a.banco))
    v = valores(env.read_text(encoding="utf-8").splitlines())
    print(f"BANCO={v['BANCO']}  COMPOSE_PROFILES={v['COMPOSE_PROFILES']}")
    print(f"cópia do .env de antes: {copia}")
    if a.acao == "preparar":
        print("As três senhas foram geradas e não aparecem aqui de propósito.")


if __name__ == "__main__":
    sys.exit(main())
