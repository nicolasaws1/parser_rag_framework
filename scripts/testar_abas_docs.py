"""Confere se as abas APIs e Banco de dados do site dizem a verdade.

    python scripts/testar_abas_docs.py

O texto das abas mora em api/documentacao/ (apis.json e banco.json), fora do git. Este teste
lê os dois e compara com o código, sem abrir conexão com nada:
  - toda rota da API está na aba, e toda rota da aba existe na API;
  - o acesso escrito na aba é o que a rota exige;
  - toda tabela e coluna das migrações está na aba, com o mesmo tipo, e vice-versa;
  - todo evento gravado em audit_log está explicado.
Quem criar uma rota ou uma coluna e esquecer a aba vê o erro aqui.
"""
import inspect
import json
import os
import re
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ), str(RAIZ / "scripts")]
os.chdir(RAIZ)
# valores de mentira: o módulo só precisa importar, ninguém conecta
for k, v in {"SUPABASE_URL": "http://127.0.0.1:9", "SUPABASE_SERVICE_ROLE_KEY": "x.y.z",
             "QDRANT_URL": "http://127.0.0.1:9", "QDRANT_API_KEY": "x"}.items():
    os.environ[k] = v

FALHAS = []


def ok(cond, nome, detalhe=""):
    print(("  ok    " if cond else "  FALHA ") + nome + ("" if cond else f"  {detalhe}"))
    if not cond:
        FALHAS.append(nome)


if not (RAIZ / "api" / "documentacao" / "apis.json").is_file():
    print("PULADO: api/documentacao/ não está aqui. A pasta não vai para o git; peça a quem cuida do site.")
    sys.exit(0)


def ler(nome):
    return json.loads((RAIZ / "api" / "documentacao" / f"{nome}.json").read_text(encoding="utf-8"))


API, BD = ler("apis"), ler("banco")

# ── rotas ────────────────────────────────────────────────────────────────────
print("Aba APIs")
from api.main import app                                              # noqa: E402
from portas import exigido                                            # noqa: E402

FORA = {"/", "/img/{nome}"}
# existem só para responder 403: a aba conta isso na observação do POST, sem uma linha para cada
RECUSA = {(m, "/api/qdrant/{caminho}") for m in ("PUT", "PATCH", "DELETE")}


def rotas_do_app(rotas):
    for r in rotas:
        dentro = getattr(r, "original_router", None)                  # include_router preguiçoso
        if dentro is not None:
            yield from rotas_do_app(dentro.routes)
        elif getattr(r, "methods", None):
            for m in r.methods - {"HEAD", "OPTIONS"}:
                yield m, re.sub(r":path\}", "}", r.path), r.endpoint


codigo = {(m, p): f for m, p, f in rotas_do_app(app.routes) if p not in FORA}
ok(RECUSA <= set(codigo), "as rotas que só recusam gravação continuam na API")
codigo = {k: f for k, f in codigo.items() if k not in RECUSA}
aba = {(r["m"], r["p"]): r for g in API["grupos"] for r in g["rotas"]}
ok(len(aba) == sum(len(g["rotas"]) for g in API["grupos"]), "nenhuma rota repetida na aba")
ok(not set(codigo) - set(aba), "toda rota da API está na aba", sorted(set(codigo) - set(aba)))
ok(not set(aba) - set(codigo), "toda rota da aba existe na API", sorted(set(aba) - set(codigo)))

fontes = {f["id"] for f in API["fontes"]}
acessos = {a["id"] for a in API["acessos"]}
ok(all(set(r["vem"]) <= fontes and r["vem"] for r in aba.values()), "toda origem citada existe")
ok({r["quem"] for r in aba.values()} == acessos, "todo acesso citado existe e é usado")
ok(all(r.get(c) for r in aba.values() for c in ("q", "de", "manda", "volta")), "nenhum campo vazio")


estranhas = {k: (exigido(codigo[k]), aba[k]["quem"]) for k in set(codigo) & set(aba)
             if exigido(codigo[k]) is not None and exigido(codigo[k]) != aba[k]["quem"]}
ok(not estranhas, "o acesso escrito é o que o código exige", estranhas)
print("        sem exigência direta no código (conferir à mão):",
      ", ".join(sorted(f"{m} {p} [{aba[(m, p)]['quem']}]" for (m, p) in set(codigo) & set(aba)
                       if exigido(codigo[(m, p)]) is None)))

# ── banco ────────────────────────────────────────────────────────────────────
print("Aba Banco de dados")
sql = "\n".join(p.read_text(encoding="utf-8") for p in sorted((RAIZ / "supabase").glob("0*.sql")))
sql = re.sub(r"--[^\n]*", "", sql)
TIPOS = {"timestamp with time zone": "timestamptz", "timestamp without time zone": "timestamp",
         "int": "integer", "int4": "integer", "int8": "bigint", "bool": "boolean", "bigserial": "bigint",
         "character varying": "text", "varchar": "text"}
RE_TIPO = (r"(timestamp with(?:out)? time zone|character varying|timestamptz|timestamp|uuid|text|"
           r"integer|smallint|bigint|bigserial|int4|int8|int|boolean|bool|jsonb)\b")


def corpo(texto, i):
    """O que está entre o parêntese aberto em i e o que o fecha."""
    n = 0
    for j in range(i, len(texto)):
        n += {"(": 1, ")": -1}.get(texto[j], 0)
        if n == 0:
            return texto[i + 1:j]
    raise ValueError("parêntese sem fim")


esquema = {}
for m in re.finditer(r"create table (?:if not exists )?(?:public\.)?(\w+)\s*\(", sql, re.I):
    cols = esquema.setdefault(m.group(1).lower(), {})
    for linha in re.split(r",\s*\n", corpo(sql, m.end() - 1)):
        c = re.match(r'\s*"?(\w+)"?\s+' + RE_TIPO, linha, re.I)
        if c and c.group(1).lower() not in ("constraint", "unique", "primary", "check", "foreign"):
            t = c.group(2).lower()
            cols[c.group(1).lower()] = TIPOS.get(t, t)
for m in re.finditer(r"alter table (?:if exists )?(?:only )?(?:public\.)?(\w+)([^;]*);", sql, re.I):
    for c in re.finditer(r"add column (?:if not exists )?(\w+)\s+" + RE_TIPO, m.group(2), re.I):
        t = c.group(2).lower()
        esquema.setdefault(m.group(1).lower(), {}).setdefault(c.group(1).lower(), TIPOS.get(t, t))
views = {v.lower() for v in re.findall(r"create (?:or replace )?view (?:public\.)?(\w+)", sql, re.I)}

doc = {t["nome"]: t for t in BD["tabelas"]}
ok({n for n, t in doc.items() if t["tipo"] == "tabela"} == set(esquema), "as tabelas são as das migrações",
   (sorted(doc), sorted(esquema)))
ok({n for n, t in doc.items() if t["tipo"] == "view"} == views, "as views são as das migrações", views)
for nome, cols in sorted(esquema.items()):
    na_aba = {c[0]: c[1] for c in doc.get(nome, {"colunas": []})["colunas"]}
    ok(na_aba == cols, f"{nome}: {len(cols)} colunas com o tipo certo",
       {"faltam": sorted(set(cols) - set(na_aba)), "sobram": sorted(set(na_aba) - set(cols)),
        "tipo": {c: (na_aba[c], cols[c]) for c in set(cols) & set(na_aba) if na_aba[c] != cols[c]}})
ok(all(len(c) == 6 and c[4] for t in doc.values() for c in t["colunas"]), "toda coluna tem explicação")
ok({t for p in BD["passos"] for t in p["tab"]} <= set(doc), "os passos só citam tabela que existe")
desenho = {c[0] for c in BD["desenho"]["caixas"]}
ok(desenho == set(doc), "o desenho tem todas as tabelas", desenho ^ set(doc))

# os exemplos de SQL rodam? num SQLite vazio com as mesmas tabelas: pega nome errado e erro de escrita
import sqlite3                                                       # noqa: E402
con = sqlite3.connect(":memory:")
for t in doc.values():
    con.execute(f"create table {t['nome']} ({', '.join(c[0] for c in t['colunas'])})")
for t in doc.values():
    try:
        assert t["sql"].lower().startswith("select")
        con.execute(t["sql"]).fetchall()
        erro = ""
    except (sqlite3.Error, AssertionError) as e:
        erro = str(e) or "não é select"
    ok(not erro, f"o exemplo de {t['nome']} roda", erro)

py = "\n".join(p.read_text(encoding="utf-8") for d in ("api", "scripts") for p in (RAIZ / d).glob("*.py")
               if not p.name.startswith("testar_"))
gravados = set(re.findall(r'(?:registrar|_registrar|auditar)\(\s*"(\w+)"', py)) | \
           set(re.findall(r'"evento":\s*"(\w+)"', py))
explicados = {e for c in doc["audit_log"]["json"]["campos"] for e in c[0].split(", ")}
ok(len(gravados) >= 15 and not gravados - explicados, f"os {len(gravados)} eventos gravados estão explicados",
   sorted(gravados - explicados))
print("        explicados que o código não grava com nome fixo:", ", ".join(sorted(explicados - gravados)) or "nenhum")

# ── texto ────────────────────────────────────────────────────────────────────
print("Texto")
tudo = json.dumps([API, BD], ensure_ascii=False)
ok("—" not in tudo and "–" not in tudo, "sem travessão")
ok(not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", tudo.replace("10.0.0.1", "")), "sem endereço de servidor")
ok(not re.search(r"eyJ[\w-]{10,}|sb_secret_|optin\.com", tudo), "sem chave nem endereço interno")

print("\nTUDO OK" if not FALHAS else f"\n{len(FALHAS)} FALHA(S): " + "; ".join(FALHAS))
sys.exit(bool(FALHAS))
