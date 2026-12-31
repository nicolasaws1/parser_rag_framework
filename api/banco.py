# -*- coding: utf-8 -*-
"""O banco do site: as tabelas no MySQL, com os comandos que o código já usava.

O código inteiro fala com o banco pela biblioteca do Supabase:

    sb.table("pdfs").select("id,pdf_file").eq("extracted", True).execute().data

`cliente()` devolve um objeto que aceita esses mesmos comandos. A variável BANCO
do .env decide quem responde:

    BANCO=mysql      as tabelas vêm do MySQL; contas (`sb.auth`) e arquivos
                     (`sb.storage`) continuam no Supabase, que só funciona com
                     Postgres
    BANCO=postgres   tudo pelo Supabase, como era até dezembro de 2026

Só existe aqui o que o código usa. Um comando novo da biblioteca do Supabase
levanta erro na hora, em vez de responder errado.

O que é diferente no MySQL e fica resolvido neste arquivo:
  - datas: guardadas em UTC e devolvidas no formato do PostgREST;
  - booleano: o MySQL guarda 0 e 1, e aqui volta True e False;
  - JSON: entra e sai como dict e list;
  - ordem: vazios na ponta em que o Postgres os punha, e desempate pela ordem de
    gravação (a coluna oculta `seq`);
  - `in_` com lista vazia devolve vazio (no MySQL, `IN ()` é erro).

As tabelas estão em mysql/001_esquema.sql. O catálogo abaixo tem de bater com
elas: scripts/testar_banco.py e scripts/copiar_banco.py conferem.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from queue import Empty, LifoQueue

# ── catálogo: coluna -> tipo ─────────────────────────────────────────────────
# "!" = nunca vazia. `data` não tem fuso; `instante` tem, e é sempre UTC.
_C = {
    "pdfs": """id:uuid! pdf_file:texto! markdown:texto total_pages:int approved:bool approved_at:data
        extracted:bool extracted_at:data vectorized:bool vectorized_at:data extraction_time_ms:int
        pipeline:texto created_at:data extraction_requested_at:instante extraction_requested_by:texto
        curation_status:texto document_url:texto""",
    "page_images": """id:uuid! pdf_id:uuid page_number:int image_file:texto route:texto page_type:texto
        width:int height:int""",
    "page_blocks": """id:uuid! pdf_id:uuid page_number:int block_type:texto markdown_text:texto bbox:json
        layout:json""",
    "article_metadata": """id:uuid! pdf_id:uuid title:texto authors:texto journal:texto year:int doi:texto
        abstract:texto keywords:texto publisher:texto institution:texto location:texto volume:texto
        issue:texto pages:texto category:texto document_type:texto nutrients:texto crops:texto tools:texto
        raw:json api_id:texto synced_at:instante""",
    "profiles": "id:uuid! name:texto role:texto",
    "document_edits": "pdf_id:uuid! layout:json markdown:texto edited_at:instante! edited_by:texto",
    "audit_log": """id:int! evento:texto! ator:texto alvo:texto detalhe:json ip:texto
        criado_em:instante!""",
    "vectorizations": """pdf_id:uuid! collection:texto! dense_model:texto dense_dim:int sparse_model:texto
        chunk_size:int chunk_overlap:int chunks:int pontos:int origem_texto:texto started_at:instante
        finished_at:instante ok:bool erro:texto""",
    "figure_reviews": """id:uuid! pdf_id:uuid! arquivo:texto! bloco:texto! pagina:int! tipo:texto
        avaliador_id:uuid! avaliador_nome:texto! avaliador_email:texto! veredito:texto! nota:int
        feedback:texto! descricao:texto! criado_em:instante! atualizado_em:instante!""",
    "document_block_counts": "pdf_id:uuid blocos:int! tabelas:int! figuras:int! formulas:int!",
}
CATALOGO: dict[str, dict[str, str]] = {
    t: dict(c.split(":") for c in cols.split()) for t, cols in _C.items()}
CHAVE = {"document_edits": ("pdf_id",), "vectorizations": ("pdf_id", "collection")}
VIEWS = {"document_block_counts"}
# tabelas em que o banco cria o id quando ele não vem
ID_NOVO = {"pdfs", "page_images", "page_blocks", "article_metadata", "figure_reviews"}
SEM_SEQ = VIEWS | {"audit_log"}          # audit_log já é numerada na ordem


class ErroBanco(Exception):
    """Pedido que o banco recusaria (coluna que não existe, valor do tipo errado)."""


class BancoFora(ErroBanco):
    """Não deu para falar com o MySQL."""


def em_uso() -> str:
    b = os.environ.get("BANCO", "postgres").strip().lower() or "postgres"
    if b not in ("mysql", "postgres"):
        raise SystemExit(f"\n  BANCO={b} no .env: use mysql ou postgres.\n")
    return b


# ── valores: do Python para o MySQL e de volta ───────────────────────────────

def _tipo(tabela: str, coluna: str) -> str:
    try:
        return CATALOGO[tabela][coluna].rstrip("!")
    except KeyError:
        raise ErroBanco(f"não existe {tabela}.{coluna}" if tabela in CATALOGO
                        else f"não existe a tabela {tabela}") from None


def _momento(v) -> datetime:
    if isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))


def _json(v) -> str:
    return json.dumps(v, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def para_mysql(tabela: str, coluna: str, v):
    """O valor no formato do MySQL. Recusa o que o Postgres recusaria, para um
    dado errado parar aqui e não ficar gravado."""
    tipo = _tipo(tabela, coluna)
    if v is None:
        return None
    try:
        if tipo == "uuid":
            return str(uuid.UUID(str(v)))
        if tipo == "json":
            v = _json(v)
        elif tipo == "bool":
            if isinstance(v, bool):
                return int(v)
            return {"true": 1, "t": 1, "false": 0, "f": 0}[str(v).strip().lower()]
        elif tipo == "int":
            if isinstance(v, (bool, float)):       # o Postgres também recusa 12.0
                raise ValueError
            return int(v)
        elif tipo == "data":               # sem fuso: o Postgres ignora o que vier
            return _momento(v).replace(tzinfo=None)
        elif tipo == "instante":           # com fuso: sem fuso no texto, vale UTC
            m = _momento(v)
            return (m.astimezone(timezone.utc) if m.tzinfo else m).replace(tzinfo=None)
        elif isinstance(v, bool):
            v = "true" if v else "false"
        elif isinstance(v, (dict, list)):
            v = _json(v)
        else:
            v = str(v)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ErroBanco(f"valor inválido para {tabela}.{coluna} ({tipo}): {str(v)[:60]!r}") from None
    if "\x00" in v or (tipo == "json" and re.search(r"(?<!\\)(?:\\\\)*\\u0000", v)):
        raise ErroBanco(f"{tabela}.{coluna} tem um caractere nulo (\\u0000)")
    return v


def _data_texto(m: datetime, fuso: str) -> str:
    """Como o PostgREST escreve: 2026-12-28T19:17:00.12+00:00, sem zeros à direita."""
    t = m.isoformat(timespec="microseconds").rstrip("0").rstrip(".") if m.microsecond \
        else m.isoformat(timespec="seconds")
    return t + fuso


def do_mysql(tipo: str, v):
    if v is None:
        return None
    if tipo == "bool":
        return bool(v)
    if tipo == "json":
        return json.loads(v)
    if tipo == "data":
        return _data_texto(v, "")
    if tipo == "instante":
        return _data_texto(v, "+00:00")
    if tipo == "int":
        return int(v)
    return v.decode("utf-8") if isinstance(v, bytes) else str(v) if isinstance(v, Decimal) else v


# ── conexões ─────────────────────────────────────────────────────────────────

_PERDIDA = {1053, 1927, 2003, 2006, 2013, 2014, 2055, 4031}    # caiu, reiniciou ou não respondeu
_REPETIR = {1205, 1213}                        # trava disputada: o MySQL desfez a transação
OCIOSA_S = 30


class Conexoes:
    """Até MYSQL_CONEXOES (padrão 10) conexões abertas, reaproveitadas."""

    def __init__(self, **cfg):
        self.cfg = cfg
        self.max = int(os.environ.get("MYSQL_CONEXOES", "10"))
        self._livres: LifoQueue = LifoQueue()
        self._vagas = threading.BoundedSemaphore(self.max)

    def _abrir(self):
        import pymysql
        return pymysql.connect(
            charset="utf8mb4", autocommit=True, connect_timeout=5, read_timeout=120,
            write_timeout=120, max_allowed_packet=128 * 2**20,
            # o MySQL só aceita a senha por conexão cifrada; o certificado é o que
            # ele mesmo gera, e os dois estão na rede interna do compose
            ssl={"check_hostname": False, "verify_mode": False},
            init_command="SET time_zone='+00:00', sql_mode='STRICT_ALL_TABLES,"
                         "NO_ZERO_DATE,NO_ZERO_IN_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION'",
            **self.cfg)

    @contextmanager
    def uma(self, nova: bool = False):
        """Empresta uma conexão. Se der erro no uso, ela é fechada, não devolvida."""
        if not self._vagas.acquire(timeout=20):
            raise BancoFora("MySQL ocupado: nenhuma conexão livre em 20 s")
        con = None
        try:
            while not nova and con is None:
                try:
                    con, quando = self._livres.get_nowait()
                except Empty:
                    break
                if time.monotonic() - quando > OCIOSA_S:
                    try:
                        con.ping(reconnect=False)
                    except Exception:
                        self._fechar(con)
                        con = None
            con = con or self._abrir()
            yield con
            self._livres.put((con, time.monotonic()))
            con = None
        finally:
            if con is not None:
                self._fechar(con)
            self._vagas.release()

    @staticmethod
    def _fechar(con) -> None:
        try:
            con.close()
        except Exception:
            pass

    def rodar(self, fazer, escrita: bool):
        """Chama fazer(cursor). Escrita vai numa transação: entra tudo ou nada.

        Repete sozinho só quando é seguro: a leitura; a escrita que nem começou;
        e a que o MySQL desfez por trava. Conexão perdida no meio de uma escrita
        vira erro, porque não dá para saber se ela entrou."""
        import pymysql
        for vez in range(4):
            comecou = False
            try:
                with self.uma(nova=vez > 0) as con:
                    if not escrita:
                        with con.cursor() as cur:
                            return fazer(cur)
                    con.begin()
                    comecou = True
                    try:
                        with con.cursor() as cur:
                            r = fazer(cur)
                        con.commit()
                        return r
                    except BaseException:
                        try:
                            con.rollback()
                        except Exception:
                            pass
                        raise
            except pymysql.MySQLError as e:
                num = e.args[0] if e.args and isinstance(e.args[0], int) else 0
                perdida = num in _PERDIDA or isinstance(e, pymysql.InterfaceError)
                if vez < 3 and (num in _REPETIR or (perdida and not comecou)):
                    time.sleep(0.2 * (vez + 1))
                    continue
                if perdida:
                    raise BancoFora(f"MySQL fora do ar: {e}") from e
                raise ErroBanco(f"MySQL recusou: {e}") from e


# ── comandos ─────────────────────────────────────────────────────────────────

class Resposta:
    __slots__ = ("data", "count")

    def __init__(self, data: list[dict], count: int | None = None):
        self.data, self.count = data, count


_JSON_TEXTO = re.compile(r"^(\w+)->>(\w+)$")


class Consulta:
    """Um comando em montagem, como o `sb.table(...)` do Supabase."""

    def __init__(self, conexoes: Conexoes, tabela: str):
        if tabela not in CATALOGO:
            raise ErroBanco(f"não existe a tabela {tabela}")
        self._con, self._t = conexoes, tabela
        self._acao = None
        self._saida: list[tuple[str, str, str]] = []       # (nome na resposta, SQL, tipo)
        self._onde: list[str] = []
        self._args: list = []
        self._ordem: list[tuple[str, bool]] = []
        self._limite: tuple[int, int] | None = None        # (quantas, a partir de)
        self._contar = False
        self._linhas: list[dict] = []
        self._conflito: tuple[str, ...] = ()
        self._negar = False

    # -- o que fazer
    def _agir(self, acao: str) -> "Consulta":
        if self._acao:
            raise ErroBanco(f"{self._acao} e {acao} no mesmo comando")
        if acao != "select" and self._t in VIEWS:
            raise ErroBanco(f"{self._t} é uma view: não se grava nela")
        self._acao = acao
        return self

    def _coluna(self, expr: str) -> tuple[str, str]:
        """SQL e tipo de `coluna` ou `coluna_json->>campo`."""
        m = _JSON_TEXTO.match(expr)
        if not m:
            return f"`{expr}`", _tipo(self._t, expr)
        col, campo = m.groups()
        if _tipo(self._t, col) != "json":
            raise ErroBanco(f"{self._t}.{col} não é JSON")
        # um null dentro do JSON vira a palavra "null" no ->> do MySQL; no
        # Postgres é vazio, e scripts/limpar_orfaos.py conta com isso
        alvo = f"JSON_EXTRACT(`{col}`, '$.\"{campo}\"')"
        return f"IF(JSON_TYPE({alvo})='NULL', NULL, JSON_UNQUOTE({alvo}))", "texto"

    def select(self, colunas: str = "*", count: str | None = None) -> "Consulta":
        self._agir("select")
        if count not in (None, "exact"):
            raise ErroBanco(f"count={count!r} não é aceito")
        self._contar = count == "exact"
        for c in (x.strip() for x in colunas.split(",")):
            if c == "*":
                self._saida += [(n, f"`{n}`", t.rstrip("!")) for n, t in CATALOGO[self._t].items()]
                continue
            nome, _, expr = c.rpartition(":")
            self._saida.append((nome or expr, *self._coluna(expr)))
        return self

    def _receber(self, dados) -> list[dict]:
        linhas = [dados] if isinstance(dados, dict) else list(dados)
        for linha in linhas:
            for c in linha:
                _tipo(self._t, c)
        return linhas

    def insert(self, dados) -> "Consulta":
        self._linhas = self._receber(dados)
        return self._agir("insert")

    def upsert(self, dados, on_conflict: str = "") -> "Consulta":
        self._linhas = self._receber(dados)
        self._conflito = tuple(c.strip() for c in on_conflict.split(",") if c.strip()) \
            or CHAVE.get(self._t, ("id",))
        for c in self._conflito:
            _tipo(self._t, c)
        return self._agir("upsert")

    def update(self, dados: dict) -> "Consulta":
        self._linhas = self._receber(dados)
        return self._agir("update")

    def delete(self) -> "Consulta":
        return self._agir("delete")

    # -- em quais linhas
    def _filtro(self, sql: str, *args) -> "Consulta":
        self._onde.append(f"NOT ({sql})" if self._negar else sql)
        self._args += args
        self._negar = False
        return self

    @property
    def not_(self) -> "Consulta":
        self._negar = True
        return self

    def eq(self, coluna: str, v) -> "Consulta":
        if v is None:
            raise ErroBanco(f"eq({coluna!r}, None): para vazio, use is_({coluna!r}, 'null')")
        return self._filtro(f"`{coluna}` = %s", para_mysql(self._t, coluna, v))

    def in_(self, coluna: str, valores) -> "Consulta":
        vs = [para_mysql(self._t, coluna, v) for v in valores]
        _tipo(self._t, coluna)
        if not vs:
            return self._filtro("FALSE")
        return self._filtro(f"`{coluna}` IN ({', '.join(['%s'] * len(vs))})", *vs)

    def ilike(self, coluna: str, padrao: str) -> "Consulta":
        if _tipo(self._t, coluna) != "texto":
            raise ErroBanco(f"ilike em {self._t}.{coluna}, que não é texto")
        return self._filtro(f"LOWER(`{coluna}`) LIKE LOWER(%s)", padrao)

    def is_(self, coluna: str, v) -> "Consulta":
        if v is not None and str(v).lower() != "null":
            raise ErroBanco(f"is_ só aceita 'null', veio {v!r}")
        return self._filtro(f"{self._coluna(coluna)[0]} IS NULL")

    # -- em que ordem e quantas
    def order(self, coluna: str, desc: bool = False) -> "Consulta":
        _tipo(self._t, coluna)
        self._ordem.append((coluna, desc))
        return self

    def limit(self, n: int) -> "Consulta":
        self._limite = (int(n), self._limite[1] if self._limite else 0)
        return self

    def range(self, inicio: int, fim: int) -> "Consulta":
        self._limite = (int(fim) - int(inicio) + 1, int(inicio))
        return self

    # -- SQL
    def _where(self) -> str:
        return " WHERE " + " AND ".join(self._onde) if self._onde else ""

    def _order_by(self) -> str:
        partes = []
        for c, desc in self._ordem:
            # no Postgres o vazio é o maior valor: fim na crescente, início na
            # decrescente. No MySQL é o contrário
            if not CATALOGO[self._t][c].endswith("!"):
                partes.append(f"(`{c}` IS NULL)" + (" DESC" if desc else ""))
            partes.append(f"`{c}`" + (" DESC" if desc else ""))
        if self._t not in SEM_SEQ:
            partes.append("`seq`")
        elif self._t == "audit_log" and "id" not in dict(self._ordem):
            partes.append("`id`")
        return " ORDER BY " + ", ".join(partes) if partes else ""

    def _ler(self, cur, resto: str, args, colunas=None) -> list[dict]:
        colunas = colunas or [(n, f"`{n}`", t.rstrip("!")) for n, t in CATALOGO[self._t].items()]
        cur.execute(f"SELECT {', '.join(c[1] for c in colunas)} FROM `{self._t}`{resto}", args)
        nomes = [(n, t) for n, _, t in colunas]
        return [{n: do_mysql(t, v) for (n, t), v in zip(nomes, linha)} for linha in cur.fetchall()]

    def _select(self, cur) -> Resposta:
        total = None
        if self._contar:
            cur.execute(f"SELECT COUNT(*) FROM `{self._t}`{self._where()}", self._args)
            total = int(cur.fetchone()[0])
        lim = " LIMIT %d OFFSET %d" % self._limite if self._limite else ""
        return Resposta(self._ler(cur, self._where() + self._order_by() + lim, self._args,
                                  self._saida), total)

    def _gravar(self, cur) -> Resposta:
        if not self._linhas:
            return Resposta([])
        # como o PostgREST: as colunas são a união das linhas; a que falta vai vazia
        cols = list(dict.fromkeys(c for linha in self._linhas for c in linha))
        cria_id = self._t in ID_NOVO and "id" not in cols
        numerada = self._t == "audit_log" and "id" not in cols
        if not cols:
            raise ErroBanco(f"gravação vazia em {self._t}")
        valores = [[para_mysql(self._t, c, linha.get(c)) for c in cols] for linha in self._linhas]
        if cria_id:
            valores = [[str(uuid.uuid4()), *v] for v in valores]
            cols = ["id", *cols]
        sql = (f"INSERT INTO `{self._t}` ({', '.join(f'`{c}`' for c in cols)}) "
               f"VALUES ({', '.join(['%s'] * len(cols))})")
        chave = self._conflito if self._acao == "upsert" else CHAVE.get(self._t, ("id",))
        if self._acao == "upsert":
            faltam = [c for c in chave if c not in cols]
            if faltam:
                raise ErroBanco(f"upsert em {self._t} sem {', '.join(faltam)}")
            # o id da linha que já existe não muda: só entra se vier no pedido
            muda = [c for c in cols if c not in chave and not (c == "id" and cria_id)] or [chave[0]]
            sql += " AS nova ON DUPLICATE KEY UPDATE " + ", ".join(f"`{c}` = nova.`{c}`" for c in muda)
        if numerada:
            saida = []
            for v in valores:
                cur.execute(sql, v)
                saida += self._ler(cur, " WHERE `id` = %s", (cur.lastrowid,))
            return Resposta(saida)
        cur.executemany(sql, valores)
        return Resposta(self._reler(cur, chave, [[v[cols.index(c)] for c in chave] for v in valores]))

    def _reler(self, cur, chave, chaves: list) -> list[dict]:
        """As linhas gravadas, na ordem do pedido, como ficaram no banco."""
        if not chaves:
            return []
        marca = f"({', '.join(['%s'] * len(chave))})"
        lidas = self._ler(cur, f" WHERE ({', '.join(f'`{c}`' for c in chave)}) IN "
                               f"({', '.join([marca] * len(chaves))})", [x for k in chaves for x in k])
        por = {tuple(para_mysql(self._t, c, r[c]) for c in chave): r for r in lidas}
        return [por[tuple(k)] for k in chaves if tuple(k) in por]

    def _alterar(self, cur) -> Resposta:
        if not self._onde:
            raise ErroBanco(f"{self._acao} em {self._t} sem filtro: mexeria na tabela inteira")
        chave = CHAVE.get(self._t, ("id",))
        nomes = ", ".join(f"`{c}`" for c in chave)
        cur.execute(f"SELECT {nomes} FROM `{self._t}`{self._where()} FOR UPDATE", self._args)
        chaves = [list(x) for x in cur.fetchall()]
        if not chaves:
            return Resposta([])
        if self._acao == "delete":
            cur.execute(f"DELETE FROM `{self._t}`{self._where()}", self._args)
            return Resposta([dict(zip(chave, k)) for k in chaves])
        novo = self._linhas[0]
        if not novo:
            raise ErroBanco(f"update vazio em {self._t}")
        cur.execute(f"UPDATE `{self._t}` SET {', '.join(f'`{c}` = %s' for c in novo)}{self._where()}",
                    [para_mysql(self._t, c, v) for c, v in novo.items()] + self._args)
        if any(c in novo for c in chave):
            chaves = [[para_mysql(self._t, c, novo[c]) if c in novo else x
                       for c, x in zip(chave, k)] for k in chaves]
        return Resposta(self._reler(cur, chave, chaves))

    def execute(self) -> Resposta:
        if not self._acao:
            raise ErroBanco(f"comando sem ação em {self._t}")
        if self._negar:
            raise ErroBanco("not_ sem filtro depois")
        fazer = {"select": self._select, "insert": self._gravar, "upsert": self._gravar,
                 "update": self._alterar, "delete": self._alterar}[self._acao]
        return self._con.rodar(fazer, escrita=self._acao != "select")


# ── o cliente ────────────────────────────────────────────────────────────────

def conexoes_do_ambiente(usuario: str | None = None, senha: str | None = None) -> Conexoes:
    senha = senha or os.environ.get("MYSQL_SITE_SENHA", "")
    if not senha:
        raise SystemExit("\n  BANCO=mysql, mas falta MYSQL_SITE_SENHA no .env "
                         "(ver docs/mysql.md).\n")
    return Conexoes(host=os.environ.get("MYSQL_HOST", "mysql"),
                    port=int(os.environ.get("MYSQL_PORTA", "3306")),
                    user=usuario or os.environ.get("MYSQL_SITE_USUARIO", "site"),
                    password=senha, database=os.environ.get("MYSQL_BANCO", "sb100"))


class Cliente:
    """Tabelas no MySQL; contas e arquivos no Supabase.

    Só repassa `auth` e `storage`. Um `sb.rpc(...)` ou `sb.from_(...)` iria ao
    Postgres sem ninguém notar, então não existe aqui."""

    def __init__(self, supabase, conexoes: Conexoes):
        self._supabase, self.conexoes = supabase, conexoes

    def table(self, nome: str) -> Consulta:
        return Consulta(self.conexoes, nome)

    @property
    def auth(self):
        return self._supabase.auth

    @property
    def storage(self):
        return self._supabase.storage


def cliente():
    """O `sb` da API e dos scripts, conforme BANCO no .env."""
    from supabase import create_client
    onde = em_uso()
    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    return Cliente(sb, conexoes_do_ambiente()) if onde == "mysql" else sb
