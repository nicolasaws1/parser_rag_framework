"""
Copia as tabelas do Postgres (Supabase) para o MySQL e confere campo por campo.

No servidor, em ~/parser_rag_framework (ver docs/mysql.md):

    sudo docker compose run --rm --no-deps api python scripts/copiar_banco.py
    sudo docker compose run --rm --no-deps api python scripts/copiar_banco.py --conferir
    sudo docker compose run --rm --no-deps -T api python scripts/copiar_banco.py --volta > volta.sql

(sem opção)  esvazia o MySQL, copia tudo e confere. Uma transação só: se algo
             falhar, o MySQL fica como estava. Recusa com BANCO=mysql, porque aí
             o MySQL é o banco do site e seria apagado.
--conferir   só compara os dois bancos, linha por linha e campo por campo.
--volta      o caminho contrário: escreve na saída o SQL que deixa as tabelas do
             Postgres iguais às do MySQL. Só com BANCO=mysql.

O Postgres é lido pela API do Supabase, a mesma que o site usa, e nunca é
alterado por este script.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from api import banco  # noqa: E402

# pdfs primeiro: as outras apontam para ela. Ao apagar, a ordem é a contrária.
TABELAS = ("pdfs", "article_metadata", "page_images", "page_blocks", "document_edits",
           "vectorizations", "figure_reviews", "profiles", "audit_log")
# documentos inteiros e layouts são grandes: poucas linhas por pedido
POR_PEDIDO = {"pdfs": 50, "document_edits": 10}


def chave(t: str) -> tuple[str, ...]:
    return banco.CHAVE.get(t, ("id",))


def _pagina(sb, t: str, off: int, n: int) -> list[dict]:
    for vez in range(4):
        try:
            q = sb.table(t).select("*")
            for c in chave(t):
                q = q.order(c)
            return q.range(off, off + n - 1).execute().data
        except Exception:
            if vez == 3:
                raise
            time.sleep(1 + vez)


def ler(sb, t: str) -> list[dict]:
    """A tabela inteira. Confere a contagem antes e depois: se alguém gravou no
    meio, a leitura por páginas pode pular linha, e aí lê de novo."""
    n = POR_PEDIDO.get(t, 1000)
    for _ in range(3):
        antes = sb.table(t).select("*", count="exact").limit(1).execute().count
        with ThreadPoolExecutor(4) as ex:
            linhas = [r for p in ex.map(lambda o: _pagina(sb, t, o, n), range(0, antes, n)) for r in p]
        depois = sb.table(t).select("*", count="exact").limit(1).execute().count
        if antes == depois == len(linhas) == len({tuple(r[c] for c in chave(t)) for r in linhas}):
            return linhas
        time.sleep(1)
    raise SystemExit(f"{t}: o número de linhas mudou durante a leitura, três vezes. "
                     "Pare a API e rode de novo.")


def conferir_colunas(t: str, linhas: list[dict]) -> None:
    """Coluna que existe no Postgres e não aqui ficaria para trás sem aviso."""
    if linhas and set(linhas[0]) != set(banco.CATALOGO[t]):
        a, b = set(linhas[0]), set(banco.CATALOGO[t])
        raise SystemExit(f"{t}: colunas diferentes. Só no Postgres: {sorted(a - b)}; só no MySQL: {sorted(b - a)}")


def em_ordem(t: str, linhas: list[dict], ordem_pdf: dict[str, int]) -> list[dict]:
    """A ordem em que entram no MySQL, que vira a ordem das leituras sem `order`."""
    def bloco(r):
        m = re.search(r"-b(\d+)$", str((r.get("layout") or {}).get("id") or ""))
        return int(m[1]) if m else 10**6
    pdf = lambda r: ordem_pdf.get(r["pdf_id"], 10**9)  # noqa: E731
    por = {
        "pdfs": lambda r: (r["created_at"] or "", r["id"]),
        "page_images": lambda r: (pdf(r), r["page_number"] or 0, r["id"]),
        "page_blocks": lambda r: (pdf(r), r["page_number"] or 0, bloco(r), r["id"]),
        "article_metadata": lambda r: (pdf(r), r["id"]),
        "document_edits": lambda r: (r["edited_at"], r["pdf_id"]),
        "vectorizations": lambda r: (r["finished_at"] or "", r["collection"], pdf(r)),
        "figure_reviews": lambda r: (r["criado_em"], r["id"]),
        "audit_log": lambda r: r["id"],
    }.get(t)
    return sorted(linhas, key=por) if por else linhas


def igual(a, b) -> bool:
    """Igual no valor e no tipo: 1, 1.0 e True são coisas diferentes."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(igual(v, b[k]) for k, v in a.items())
    if isinstance(a, list):
        return len(a) == len(b) and all(map(igual, a, b))
    return a == b


def comparar(t: str, pg: list[dict], my: list[dict]) -> list[str]:
    k = lambda r: tuple(r[c] for c in chave(t))  # noqa: E731
    a, b = {k(r): r for r in pg}, {k(r): r for r in my}
    dif = [f"{t} {'/'.join(map(str, x))}: só no Postgres" for x in a.keys() - b.keys()]
    dif += [f"{t} {'/'.join(map(str, x))}: só no MySQL" for x in b.keys() - a.keys()]
    for x in a.keys() & b.keys():
        ruins = [c for c in a[x].keys() | b[x].keys() if not igual(a[x].get(c), b[x].get(c))]
        if ruins:
            dif.append(f"{t} {'/'.join(map(str, x))}: diferente em {', '.join(sorted(ruins))}")
    return dif


def conferir_esquema(con: banco.Conexoes) -> list[str]:
    """O catálogo de api/banco.py contra as tabelas que existem no MySQL."""
    def ver(cur):
        cur.execute("""SELECT table_name, column_name, column_type, is_nullable FROM information_schema.columns
                        WHERE table_schema = DATABASE() AND extra NOT LIKE '%%INVISIBLE%%'
                        ORDER BY table_name, ordinal_position""", ())
        return cur.fetchall()
    real: dict[str, dict[str, tuple[str, bool]]] = {}
    for t, c, tipo, vazia in con.rodar(ver, escrita=False):
        tipo = tipo.decode() if isinstance(tipo, bytes) else tipo
        base = ("uuid" if tipo == "char(36)" else "bool" if tipo == "tinyint(1)" else "json" if tipo == "json"
                else "momento" if tipo.startswith("datetime(6)") else "int" if "int" in tipo else "texto")
        real.setdefault(t, {})[c] = (base, vazia == "NO")
    dif = [f"tabela {t}: falta no MySQL" for t in banco.CATALOGO.keys() - real.keys()]
    dif += [f"tabela {t}: existe no MySQL e não em api/banco.py" for t in real.keys() - banco.CATALOGO.keys()]
    for t in banco.CATALOGO.keys() & real.keys():
        quer = {c: ("momento" if (b := x.rstrip("!")) in ("data", "instante") else b, x.endswith("!"))
                for c, x in banco.CATALOGO[t].items()}
        dif += [f"{t}.{c}: api/banco.py diz {quer.get(c)}, o MySQL tem {real[t].get(c)}"
                for c in quer.keys() | real[t].keys() if quer.get(c) != real[t].get(c)]
    return dif


def sobras(supa, perfis: list[dict]) -> list[str]:
    """Perfil sem conta e conta sem perfil: não há mais chave estrangeira entre os dois."""
    contas, pagina = set(), 1
    while lote := supa.auth.admin.list_users(page=pagina, per_page=200):
        contas |= {u.id for u in lote}
        if len(lote) < 200:
            break
        pagina += 1
    ids = {p["id"] for p in perfis}
    return [f"perfil sem conta de login: {x}" for x in ids - contas] + \
           [f"conta de login sem perfil: {x}" for x in contas - ids]


def copiar(supa, con: banco.Conexoes) -> list[str]:
    t0 = time.time()
    dados = {}
    for t in TABELAS:
        dados[t] = ler(supa, t)
        conferir_colunas(t, dados[t])
        print(f"   lida  {t:<18}{len(dados[t]):>8} linhas", flush=True)
    ordem_pdf = {r["id"]: i for i, r in enumerate(em_ordem("pdfs", dados["pdfs"], {}))}
    print(f"   leitura do Postgres: {time.time() - t0:.0f} s", flush=True)
    t1 = time.time()

    def gravar(cur):
        cur.execute("SET @copiando = 1")            # o gatilho mantém o edited_at original
        for t in reversed(TABELAS):
            cur.execute(f"DELETE FROM `{t}`")
        for t in TABELAS:
            cols = list(banco.CATALOGO[t])
            linhas = em_ordem(t, dados[t], ordem_pdf)
            sql = (f"INSERT INTO `{t}` ({', '.join(f'`{c}`' for c in cols)}) "
                   f"VALUES ({', '.join(['%s'] * len(cols))})")
            for i in range(0, len(linhas), 500):
                cur.executemany(sql, [[banco.para_mysql(t, c, r[c]) for c in cols] for r in linhas[i:i + 500]])
        cur.execute("SET @copiando = NULL")
    con.rodar(gravar, escrita=True)
    print(f"   gravação no MySQL: {time.time() - t1:.0f} s", flush=True)
    return conferir(supa, con, dados)


def conferir(supa, con: banco.Conexoes, dados: dict | None = None) -> list[str]:
    dif = conferir_esquema(con)
    my = banco.Cliente(supa, con)
    print(f"\n   {'tabela':<24}{'Postgres':>10}{'MySQL':>10}   resultado")
    for t in TABELAS:
        pg = dados[t] if dados else ler(supa, t)
        conferir_colunas(t, pg)
        m = ler(my, t)
        d = comparar(t, pg, m)
        dif += d
        print(f"   {t:<24}{len(pg):>10}{len(m):>10}   {'igual' if not d else f'{len(d)} diferença(s)'}", flush=True)
        if t == "profiles":
            dif += sobras(supa, m)
    # a view não tem chave nem ordem garantida: compara pelo pdf_id
    v = [sorted(_view(x), key=lambda r: r["pdf_id"]) for x in (supa, my)]
    ok = igual(*v)
    print(f"   {'document_block_counts':<24}{len(v[0]):>10}{len(v[1]):>10}   {'igual' if ok else 'diferente'}")
    return dif + ([] if ok else ["a view document_block_counts dá contagens diferentes"])


def _view(sb) -> list[dict]:
    fora, off = [], 0
    while lote := sb.table("document_block_counts").select("*").order("pdf_id").range(off, off + 999).execute().data:
        fora += lote
        off += 1000
    return fora


def volta(my: banco.Cliente, saida) -> None:
    """SQL para o psql, como supabase_admin. `replica` desliga o gatilho do
    edited_at e as chaves estrangeiras durante a carga; tudo numa transação."""
    marca = f"$c{secrets.token_hex(8)}$"
    w = lambda s: saida.write(s + "\n")  # noqa: E731
    w("\\set ON_ERROR_STOP on\nbegin;\nset local session_replication_role = replica;")
    for t in reversed(TABELAS):
        w(f"delete from public.{t};")
    for t in TABELAS:
        linhas = ler(my, t)
        cols = ", ".join(f'"{c}"' for c in banco.CATALOGO[t])
        n = POR_PEDIDO.get(t, 500)
        for i in range(0, len(linhas), n):
            corpo = json.dumps(linhas[i:i + n], ensure_ascii=False)
            w(f"insert into public.{t} ({cols}) select {cols} from "
              f"json_populate_recordset(null::public.{t}, {marca}{corpo}{marca});")
        w(f"do $d$ begin if (select count(*) from public.{t}) <> {len(linhas)} then "
          f"raise exception '{t}: contagem errada'; end if; end $d$;")
        print(f"   {t:<24}{len(linhas):>10} linhas", file=sys.stderr)
    w("select setval(pg_get_serial_sequence('public.audit_log', 'id'), "
      "(select coalesce(max(id), 1) from public.audit_log));\ncommit;")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--conferir", action="store_true")
    g.add_argument("--volta", action="store_true")
    a = p.parse_args()
    from dotenv import load_dotenv
    from supabase import create_client
    load_dotenv()
    em_uso = banco.em_uso()
    if a.volta and em_uso != "mysql":
        raise SystemExit("BANCO=postgres: o site já grava no Postgres, e a volta apagaria o que há de novo nele.")
    if not a.volta and not a.conferir and em_uso == "mysql":
        raise SystemExit("BANCO=mysql: o MySQL é o banco do site agora, e copiar por cima apagaria o que há de novo.\n"
                         "Para comparar, use --conferir. Para voltar ao Postgres, ver docs/mysql.md.")
    supa = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    if a.volta:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        volta(banco.Cliente(supa, banco.conexoes_do_ambiente()), sys.stdout)
        return 0
    con = banco.conexoes_do_ambiente("copia", os.environ.get("MYSQL_COPIA_SENHA") or
                                     sys.exit("falta MYSQL_COPIA_SENHA no .env"))
    t0 = time.time()
    dif = conferir(supa, con) if a.conferir else copiar(supa, con)
    print(f"\n   tempo total: {time.time() - t0:.0f} s")
    if dif:
        print(f"\nDIFERENTE em {len(dif)} ponto(s). Os primeiros:")
        print("\n".join("   " + x for x in dif[:20]))
        return 1
    print("\nOS DOIS BANCOS ESTÃO IGUAIS: mesmas linhas, mesmos campos, mesmos tipos.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
