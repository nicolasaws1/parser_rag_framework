"""Confere a camada do MySQL (api/banco.py) e a troca de banco, sem rede e sem banco.

    python scripts/testar_banco.py

O MySQL aqui é uma conexão falsa que guarda o SQL. Se o banco de verdade tem os
mesmos dados do Postgres, quem diz é `scripts/copiar_banco.py --conferir`.
"""
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ), str(RAIZ / "deploy" / "mysql")]
os.environ.update(SUPABASE_URL="http://127.0.0.1:9", SUPABASE_ANON_KEY="x", SUPABASE_SERVICE_ROLE_KEY="x",
                  QDRANT_URL="http://127.0.0.1:9", QDRANT_API_KEY="x", REDIS_URL="", WORKER_TOKEN="t",
                  BANCO="postgres")
import pymysql  # noqa: E402

from api import banco as B  # noqa: E402

feitas = falhas = 0


def ok(nome, a, b=True):
    global feitas, falhas
    feitas += 1
    if a != b:
        falhas += 1
        print(f"  FALHA {nome}\n        {a!r}\n        esperado {b!r}")


def recusa(nome, f, tipo=B.ErroBanco):
    try:
        r = f()
    except tipo:
        ok(nome, True)
    except BaseException as e:                                       # noqa: BLE001
        ok(nome, f"{type(e).__name__}: {e}", tipo.__name__)
    else:
        ok(nome, f"aceitou: {r!r}", tipo.__name__)


# ── 1. o catálogo é o esquema do MySQL, e o do Supabase também ──
TIPOS = {"CHAR": "uuid", "VARCHAR": "texto", "LONGTEXT": "texto", "INT": "int", "BIGINT": "int",
         "SMALLINT": "int", "TINYINT": "bool", "JSON": "json", "DATETIME": "data"}
sql = (RAIZ / "mysql/001_esquema.sql").read_text(encoding="utf-8")
tabelas = dict(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\) COMMENT", sql, re.S))
ok("mesmas tabelas", sorted(tabelas), sorted(set(B.CATALOGO) - B.VIEWS))
for tab, corpo in tabelas.items():
    cols = {}
    for linha in corpo.splitlines():
        m = re.match(r"  (\w+)\s+([A-Z]+)", linha)
        if m and m[1] != "seq" and m[2] in TIPOS and m[1] not in ("UNIQUE", "KEY", "CONSTRAINT"):
            nula = "NOT NULL" not in linha
            tipo = TIPOS[m[2]]
            # as com fuso são as marcadas UTC; o resto do DATETIME é sem fuso
            cat = B.CATALOGO[tab].get(m[1], "?")
            if tipo == "data" and cat.startswith("instante"):
                tipo = "instante"
            cols[m[1]] = tipo + ("" if nula else "!")
    ok(f"colunas de {tab}", cols, B.CATALOGO[tab])
    ok(f"{tab} tem a coluna de ordem", "seq " in corpo, tab not in B.SEM_SEQ)
antigo = "\n".join(p.read_text(encoding="utf-8") for p in sorted((RAIZ / "supabase").glob("00*.sql")))
com_fuso = set(re.findall(r"^\s*(?:add column if not exists\s+)?(\w+)\s+timestamptz", antigo, re.M | re.I))
ok("datas com fuso são as mesmas do Postgres",
   {c for t in B.CATALOGO.values() for c, tp in t.items() if tp.startswith("instante")}, com_fuso)
ok("nenhum TEXT de 64 KB", re.findall(r"\s(TEXT|MEDIUMTEXT)\b", re.sub(r"--.*", "", sql)), [])

# ── 2. valores ──
P, V = B.para_mysql, B.do_mysql
ok("uuid em minúsculas", P("pdfs", "id", "0A72CC50-18BE-4912-AD56-AB1C44D55BF9"), "0a72cc50-18be-4912-ad56-ab1c44d55bf9")
recusa("uuid torto", lambda: P("pdfs", "id", "x' OR 1=1"))
ok("sem fuso ignora o fuso", P("pdfs", "extracted_at", "2026-12-30T10:00:00-03:00"), datetime(2026, 12, 30, 10))
ok("com fuso vira UTC", P("pdfs", "extraction_requested_at", "2026-12-30T10:00:00-03:00"), datetime(2026, 12, 30, 13))
ok("com fuso, sem fuso no texto: UTC", P("audit_log", "criado_em", "2026-12-30T10:00:00"), datetime(2026, 12, 30, 10))
ok("Z vale UTC", P("audit_log", "criado_em", "2026-12-30T10:00:00Z"), datetime(2026, 12, 30, 10))
ok("volta como o PostgREST", V("instante", datetime(2026, 12, 30, 13, 0, 0, 120000)), "2026-12-30T13:00:00.12+00:00")
ok("sem fração, sem ponto", V("data", datetime(2026, 12, 30, 13)), "2026-12-30T13:00:00")
ok("booleano volta booleano", (V("bool", 1), V("bool", 0), V("bool", None)), (True, False, None))
recusa("booleano inválido", lambda: P("pdfs", "extracted", "talvez"))
for v in (12.5, 12.0, True, "abc"):
    recusa(f"inteiro inválido {v!r}", lambda v=v: P("pdfs", "total_pages", v))
ok("JSON de ida e volta", V("json", P("page_blocks", "layout", {"a": [1.0, None, "é𝛼\\"]})), {"a": [1.0, None, "é𝛼\\"]})
recusa("NaN no JSON", lambda: P("page_blocks", "layout", {"a": float("nan")}))
recusa("caractere nulo no texto", lambda: P("pdfs", "markdown", "a\x00b"))
recusa("caractere nulo no JSON", lambda: P("page_blocks", "layout", {"a": "\x00"}))
ok("a barra escrita à mão passa", P("page_blocks", "layout", {"a": "\\u0000"}), '{"a":"\\\\u0000"}')
recusa("coluna que não existe", lambda: P("pdfs", "senha", 1))


# ── 3. o SQL de cada comando ──
class Cursor:
    def __init__(self, c): self.c, self.r, self.lastrowid = c, [], 7
    def __enter__(self): return self
    def __exit__(self, *_): return False

    def execute(self, q, args=None):
        self.c.sql.append((q, list(args or [])))
        self.c.passo(q)
        self.r = self.c.respostas.pop(0) if self.c.respostas and q.startswith("SELECT") else []

    def executemany(self, q, linhas):
        self.c.sql.append((q, linhas))
        self.c.passo(q)

    def fetchall(self): return self.r
    def fetchone(self): return self.r[0]


class Conexao:
    """Guarda o SQL. `erros` são levantados um por vez, no passo que casar."""
    def __init__(self): self.sql, self.respostas, self.erros, self.feito = [], [], [], []

    def passo(self, q):
        if self.erros and re.match(self.erros[0][0], q):
            raise self.erros.pop(0)[1]

    def cursor(self): return Cursor(self)
    def begin(self): self.feito.append("begin"); self.passo("BEGIN")
    def commit(self): self.feito.append("commit"); self.passo("COMMIT")
    def rollback(self): self.feito.append("rollback")
    def ping(self, reconnect): self.passo("PING")
    def close(self): self.feito.append("close")


def novo():
    c, pool = Conexao(), B.Conexoes()
    pool._abrir = lambda: (c.feito.append("abre"), c)[1]
    return c, B.Cliente("supabase", pool)


c, sb = novo()
D = "0a72cc50-18be-4912-ad56-ab1c44d55bf9"
sb.table("pdfs").select("id,extracted_at").eq("extracted", True).order("extracted_at", desc=True).limit(5).execute()
ok("select", c.sql[-1], ("SELECT `id`, `extracted_at` FROM `pdfs` WHERE `extracted` = %s ORDER BY "
                         "(`extracted_at` IS NULL) DESC, `extracted_at` DESC, `seq` LIMIT 5 OFFSET 0", [1]))
sb.table("page_blocks").select("id").order("page_number").range(1000, 1999).execute()
ok("vazio no fim na crescente, página do meio", c.sql[-1][0],
   "SELECT `id` FROM `page_blocks` ORDER BY (`page_number` IS NULL), `page_number`, `seq` LIMIT 1000 OFFSET 1000")
sb.table("pdfs").select("id").in_("id", []).execute()
ok("in_ vazio não vira IN ()", c.sql[-1][0], "SELECT `id` FROM `pdfs` WHERE FALSE ORDER BY `seq`")
sb.table("pdfs").select("id").not_.is_("curation_status", "null").eq("extracted", False).execute()
ok("not_ vale só para o próximo filtro", "WHERE NOT (`curation_status` IS NULL) AND `extracted` = %s" in c.sql[-1][0])
sb.table("page_blocks").select("fig:layout->>fig").execute()
ok("null dentro do JSON é vazio", "JSON_TYPE" in c.sql[-1][0] and c.sql[-1][0].count("JSON_EXTRACT") == 2)
c.respostas = [[(3,)], [(D,)]]
r = sb.table("pdfs").select("id", count="exact").limit(1).execute()
ok("contagem não olha o limite", (r.count, r.data, "LIMIT" in c.sql[-2][0]), (3, [{"id": D}], False))
c.respostas = [[(D, 1, "{}")]]
ok("a resposta já vem com os tipos do Python",
   sb.table("page_blocks").select("id,page_number,layout").execute().data, [{"id": D, "page_number": 1, "layout": {}}])

c.sql.clear()
sb.table("page_images").insert([{"pdf_id": D, "page_number": 1}, {"pdf_id": D, "width": 9}]).execute()
q, linhas = c.sql[0]
ok("insert junta as colunas e cria o id", q, "INSERT INTO `page_images` (`id`, `pdf_id`, `page_number`, `width`) VALUES (%s, %s, %s, %s)")
ok("a coluna que falta vai vazia", [x[1:] for x in linhas], [[D, 1, None], [D, None, 9]])
c.sql.clear()
sb.table("vectorizations").upsert({"pdf_id": D, "collection": "c", "ok": True}, on_conflict="pdf_id,collection").execute()
ok("upsert só muda o que veio", c.sql[0][0].split(" AS nova ")[1], "ON DUPLICATE KEY UPDATE `ok` = nova.`ok`")
c.sql.clear()
sb.table("figure_reviews").upsert({"pdf_id": D, "bloco": "b", "avaliador_id": D, "nota": 5},
                                  on_conflict="pdf_id,bloco,avaliador_id").execute()
ok("upsert não troca o id de quem já existe", "`id` = nova" in c.sql[0][0], False)
c.respostas = [[(D,)]]
c.sql.clear()
sb.table("pdfs").update({"extracted": True}).eq("id", D).execute()
ok("update tranca, muda e relê", [x[0].split(" ")[0] for x in c.sql], ["SELECT", "UPDATE", "SELECT"])
ok("update usa o filtro", c.sql[1], ("UPDATE `pdfs` SET `extracted` = %s WHERE `id` = %s", [1, D]))
ok("tudo o que grava está em transação", c.feito.count("begin"), c.feito.count("commit"))

for nome, f in {
    "tabela que não existe": lambda: sb.table("usuarios"),
    "coluna que não existe": lambda: sb.table("pdfs").select("id,senha"),
    "coluna com SQL no nome": lambda: sb.table("pdfs").select("id` FROM profiles -- "),
    "update sem filtro": lambda: sb.table("pdfs").update({"extracted": False}).execute(),
    "delete sem filtro": lambda: sb.table("pdfs").delete().execute(),
    "gravar na view": lambda: sb.table("document_block_counts").insert({"blocos": 1}),
    "eq com None": lambda: sb.table("pdfs").select("id").eq("id", None),
    "ilike em número": lambda: sb.table("pdfs").select("id").ilike("total_pages", "1%"),
    "upsert sem a chave": lambda: sb.table("vectorizations").upsert({"pdf_id": D}).execute(),
    "comando sem ação": lambda: sb.table("pdfs").eq("id", D).execute(),
    "not_ solto": lambda: sb.table("pdfs").select("id").not_.execute(),
}.items():
    recusa(nome, f)
for nome in ("rpc", "from_", "schema", "postgrest"):
    recusa(f"sb.{nome} não existe, para não ir ao Postgres calado", lambda n=nome: getattr(sb, n), AttributeError)

# ── 4. quedas ──
B.time.sleep = lambda s: None
CAIU, TRAVA = pymysql.OperationalError(2013, "Lost connection"), pymysql.OperationalError(1213, "Deadlock")


def cena(erros, f):
    c, sb = novo()
    c.erros = list(erros)
    try:
        f(sb)
        r = "ok"
    except B.ErroBanco as e:
        r = type(e).__name__
    return r, c


ler = lambda sb: sb.table("pdfs").select("id").execute()                              # noqa: E731
grava = lambda sb: sb.table("audit_log").insert({"evento": "x"}).execute()             # noqa: E731
r, c = cena([("SELECT", CAIU)], ler)
ok("leitura que caiu é refeita em conexão nova", (r, c.feito), ("ok", ["abre", "close", "abre"]))
r, c = cena([("BEGIN", CAIU)], grava)
ok("gravação que nem começou é refeita", (r, len([q for q, _ in c.sql if q.startswith("INSERT")])), ("ok", 1))
r, c = cena([("INSERT", CAIU)], grava)
ok("gravação que caiu no meio não se repete", (r, len([q for q, _ in c.sql if q.startswith("INSERT")])), ("BancoFora", 1))
r, c = cena([("COMMIT", CAIU)], grava)
ok("nem a que caiu na confirmação", (r, len([q for q, _ in c.sql if q.startswith("INSERT")])), ("BancoFora", 1))
r, c = cena([("INSERT", TRAVA)] * 2, grava)
ok("trava cruzada: desfaz e tenta de novo", (r, c.feito.count("rollback")), ("ok", 2))
r, c = cena([("INSERT", TRAVA)] * 9, grava)
ok("mas não para sempre", (r, c.feito.count("rollback")), ("ErroBanco", 4))
r, c = cena([("INSERT", pymysql.IntegrityError(1062, "Duplicate"))], grava)
ok("repetido é erro, desfeito e sem repetir", (r, c.feito.count("rollback")), ("ErroBanco", 1))
c, sb = novo()
sb.conexoes._vagas = B.threading.BoundedSemaphore(1)
for _ in range(5):
    try:
        c.erros = [("SELECT", pymysql.ProgrammingError(1064, "x"))]
        ler(sb)
    except B.ErroBanco:
        pass
c.erros = []
ok("erro não prende a conexão", ler(sb).data, [])

# ── 5. escolha do banco ──
for v, esperado in (("mysql", "mysql"), (" MySQL ", "mysql"), ("", "postgres"), ("postgres", "postgres")):
    os.environ["BANCO"] = v
    ok(f"BANCO={v!r}", B.em_uso(), esperado)
os.environ["BANCO"] = "mongo"
recusa("BANCO desconhecido não sobe", B.em_uso, SystemExit)
os.environ["BANCO"] = "mysql"
recusa("mysql sem senha não sobe", B.conexoes_do_ambiente, SystemExit)
os.environ["BANCO"] = "postgres"
ok("BANCO=postgres devolve o cliente do Supabase", type(B.cliente()).__module__.split(".")[0], "supabase")

# quem fala direto com o Supabase só cuida de conta ou de arquivo, ou é da mudança
PODE = {"api/auth.py", "api/banco.py", "scripts/conferir_supabase_local.py", "scripts/copiar_banco.py",
        "scripts/inspect_schema.py", "scripts/migrar_storage.py", "scripts/testar_banco.py"}
diretos = {p.relative_to(RAIZ).as_posix() for d in ("api", "scripts", "extractor", "vetorizador")
           for p in (RAIZ / d).rglob("*.py") if "create_client" in p.read_text(encoding="utf-8")}
ok("ninguém mais abre o Supabase por fora", sorted(diretos - PODE), [])

# ── 6. .env ──
import ambiente as A  # noqa: E402

base = ["# comentário", "SUPABASE_URL=http://supabase:8000", "COMPOSE_PROFILES=supabase", ""]
v1 = A.preparar(base)
v = A.valores(v1)
ok("preparar: três senhas só em hex e diferentes",
   (all(re.fullmatch(r"[0-9a-f]{48}", v[n]) for n in A.SENHAS), len({v[n] for n in A.SENHAS})), (True, 3))
ok("preparar: segue no postgres, com os dois perfis", (v["BANCO"], v["COMPOSE_PROFILES"]), ("postgres", "supabase,mysql,postgrest"))
recusa("preparar duas vezes não troca senha", lambda: A.preparar(v1), SystemExit)
recusa("sem o Supabase local, para", lambda: A.preparar(["A=1"]), SystemExit)
v2 = A.usar(v1, "mysql")
ok("usar mysql desliga o PostgREST", (A.valores(v2)["BANCO"], A.valores(v2)["COMPOSE_PROFILES"]), ("mysql", "supabase,mysql"))
ok("o resto do .env não muda", [x for x in v2 if "BANCO=" not in x and "PROFILES" not in x],
   [x for x in v1 if "BANCO=" not in x and "PROFILES" not in x])
ok("a volta desfaz", A.valores(A.usar(v2, "postgres")), v)
recusa("usar o que já está não faz nada", lambda: A.usar(v2, "mysql"), SystemExit)
recusa("usar sem preparar", lambda: A.usar(base, "mysql"), SystemExit)
env = Path(tempfile.mkdtemp()) / ".env"
env.write_bytes("\n".join(base).encode())
copia = A.aplicar(env, A.preparar)
ok("guarda o .env de antes", copia.read_bytes(), "\n".join(base).encode())

# ── 7. compose ──
comp = (RAIZ / "docker-compose.yml").read_text(encoding="utf-8")
trecho = comp[comp.index("\n  mysql:\n"):comp.index("\n  # ── Supabase no servidor")]
ok("o MySQL não publica porta", re.findall(r"^\s+(ports|expose):", trecho, re.M), [])
ok("a api não recebe a senha de root", 'MYSQL_ROOT_SENHA: ""' in comp[comp.index("\n  api:"):comp.index("\n  redis:")])
usuarios = (RAIZ / "deploy/mysql/02-usuarios.sh").read_text(encoding="utf-8")
ok("o site não altera nem apaga o histórico", "GRANT SELECT, INSERT ON sb100.audit_log TO 'site'" in usuarios
   and "audit_log" not in usuarios[usuarios.index("for t in"):usuarios.index("; do")])
ok("o site alcança todas as tabelas", sorted(usuarios[usuarios.index("for t in") + 9:usuarios.index("; do")].split()),
   sorted(set(tabelas) - {"audit_log"}))

# ── 8. a API com o banco fora ──
from fastapi.testclient import TestClient  # noqa: E402

import api.main as M  # noqa: E402


class Fora:
    """Banco fora a partir da consulta de número `de`."""
    def __init__(self, de=0, cargo="admin"): self.n, self.de, self.cargo, self.contas = 0, de, cargo, []
    def table(self, t): return self
    def __getattr__(self, _): return lambda *a, **k: self

    def execute(self):
        self.n += 1
        if self.n > self.de:
            raise B.BancoFora("MySQL fora do ar")
        return B.Resposta([{"id": "u1", "name": "Ana", "role": self.cargo}])

    @property
    def auth(self):
        eu = self
        class Adm:                                                  # noqa: E306
            def create_user(self, d): eu.contas.append(d["email"]); return type("R", (), {"user": type("U", (), {"id": D})()})()
            def delete_user(self, i): eu.contas.pop()
        return type("X", (), {"admin": Adm()})()


M.auth._pub = type("P", (), {"auth": type("X", (), {"get_user": staticmethod(
    lambda t: type("R", (), {"user": type("U", (), {"id": "u1", "email": "ana@teste"})()})())})()})()
M.limitar = lambda *a, **k: None
gastos = []
M.auth._gotrue = lambda *a, **k: gastos.append(a) or (_ for _ in ()).throw(AssertionError("gastou o token"))
cli, H = TestClient(M.app, raise_server_exceptions=False), {"Authorization": "Bearer t"}
M.sb = Fora()
ok("sem banco, ninguém vira leitor: 503", cli.get("/api/documents", headers=H).status_code, 503)
ok("renovar com o banco fora: 503, sem gastar o cookie",
   (cli.post("/api/auth/renovar", cookies={M.auth.COOKIE: "r1"}).status_code, gastos), (503, []))
ok("sem cookie segue sendo 401", TestClient(M.app).post("/api/auth/renovar").status_code, 401)
ok("login com o banco fora: 503, sem abrir sessão",
   (cli.post("/api/auth/login", json={"email": "a@b", "senha": "x"}).status_code, gastos), (503, []))
ok("/api/health acusa", cli.get("/api/health").status_code, 503)
ok("/api/health/vivo não depende do banco", cli.get("/api/health/vivo").status_code, 200)
M.sb = Fora(de=1)
r = cli.post("/api/equipe", headers=H, json={"email": "n@x", "senha": "12345678", "cargo": "avaliador"})
ok("cadastro sem cargo gravado é desfeito", (r.status_code, M.sb.contas), (503, []))

print(f"{feitas} verificações, " + ("TUDO OK" if not falhas else f"{falhas} FALHAS"))
sys.exit(1 if falhas else 0)
