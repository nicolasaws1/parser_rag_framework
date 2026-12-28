"""
Gera os segredos do Supabase local e acrescenta ao .env. Roda uma vez, no
servidor, na pasta do repositório:

    python3 deploy/supabase/gerar_segredos.py

Acrescenta ao .env (nunca mostra os valores na tela):
    SUPA_DB_SENHA     senha do Postgres e dos papéis dos serviços
    SUPA_JWT_SECRET   segredo que assina os logins e as duas chaves abaixo
    SUPA_ANON_KEY     chave anon (JWT, vale 10 anos)
    SUPA_SERVICE_KEY  chave service_role (JWT, vale 10 anos; ignora RLS)
    SUPA_SITE_URL     endereço público do site (padrão: o domínio de produção)
e liga o perfil `supabase` em COMPOSE_PROFILES.

Não troca o que já existe: trocar a senha do banco depois da primeira subida,
ou o segredo do JWT, quebra o Supabase local. Se precisar recomeçar do zero,
veja docs/supabase-local.md ("Começar de novo").

Só biblioteca padrão: roda com o python3 do Ubuntu, fora do Docker.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import secrets
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
NOMES = ("SUPA_DB_SENHA", "SUPA_JWT_SECRET", "SUPA_ANON_KEY", "SUPA_SERVICE_KEY",
         "SUPA_SITE_URL")
DEZ_ANOS = 10 * 365 * 24 * 3600


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt_hs256(carga: dict, segredo: str) -> str:
    cab = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    corpo = _b64(json.dumps(carga, separators=(",", ":")).encode())
    ass = hmac.new(segredo.encode(), f"{cab}.{corpo}".encode(), hashlib.sha256).digest()
    return f"{cab}.{corpo}.{_b64(ass)}"


def chave(papel: str, segredo: str, agora: int | None = None) -> str:
    agora = int(time.time()) if agora is None else agora
    return jwt_hs256({"role": papel, "iss": "supabase", "iat": agora,
                      "exp": agora + DEZ_ANOS}, segredo)


def ler(env: Path) -> tuple[str, str]:
    """Conteúdo e fim de linha do .env (o do servidor é LF; respeita o que houver)."""
    t = env.read_bytes().decode("utf-8")
    return t, ("\r\n" if "\r\n" in t else "\n")


def valores(texto: str) -> dict[str, str]:
    v = {}
    for linha in texto.splitlines():
        s = linha.strip()
        if s and not s.startswith("#") and "=" in s:
            k, _, val = s.partition("=")
            v[k.strip()] = val
    return v


def perfis_com_supabase(atual: str | None) -> str:
    itens = [p.strip() for p in (atual or "").split(",") if p.strip()]
    return ",".join(itens if "supabase" in itens else itens + ["supabase"])


def gerar(env: Path, site: str) -> list[str]:
    """Acrescenta ao .env o que falta. Devolve os nomes acrescentados."""
    texto, nl = ler(env)
    tem = valores(texto)
    ja = [n for n in NOMES[:4] if n in tem]
    if ja:
        raise SystemExit(f"o .env já tem {', '.join(ja)}: nada foi mudado.\n"
                         "Para recomeçar do zero, veja docs/supabase-local.md.")
    segredo = secrets.token_urlsafe(48)
    novos = {
        "SUPA_DB_SENHA": secrets.token_hex(24),     # só hex: entra em URL postgres://
        "SUPA_JWT_SECRET": segredo,
        "SUPA_ANON_KEY": chave("anon", segredo),
        "SUPA_SERVICE_KEY": chave("service_role", segredo),
    }
    if "SUPA_SITE_URL" not in tem:
        novos["SUPA_SITE_URL"] = site.rstrip("/")
    linhas = ["", f"# ── Supabase local (gerado em {time.strftime('%Y-%m-%d')} por "
                  "deploy/supabase/gerar_segredos.py) ──",
              "# Não troque depois da primeira subida: ver docs/supabase-local.md"]
    linhas += [f"{k}={v}" for k, v in novos.items()]
    perfis = perfis_com_supabase(tem.get("COMPOSE_PROFILES"))
    if "COMPOSE_PROFILES" in tem:
        # troca a linha existente no lugar, sem duplicar
        saida = []
        for linha in texto.splitlines():
            k = linha.split("=", 1)[0].strip() if "=" in linha and not linha.lstrip().startswith("#") else None
            saida.append(f"COMPOSE_PROFILES={perfis}" if k == "COMPOSE_PROFILES" else linha)
        texto = nl.join(saida) + (nl if texto.endswith(("\n", "\r\n")) else "")
    else:
        linhas.append(f"COMPOSE_PROFILES={perfis}")
    if texto and not texto.endswith(("\n", "\r\n")):
        texto += nl
    env.write_bytes((texto + nl.join(linhas) + nl).encode("utf-8"))
    return list(novos) + ["COMPOSE_PROFILES"]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--env", default=str(RAIZ / ".env"))
    p.add_argument("--site", default="https://sb100extracao.optin.com.br",
                   help="endereço público do site (vai em SUPA_SITE_URL)")
    a = p.parse_args()
    env = Path(a.env)
    if not env.exists():
        raise SystemExit(f"não achei {env}")
    nomes = gerar(env, a.site)
    print(f"acrescentado ao {env}: {', '.join(nomes)}")
    print("Os valores não aparecem aqui de propósito. Próximo passo: docs/supabase-local.md")


if __name__ == "__main__":
    sys.exit(main())
