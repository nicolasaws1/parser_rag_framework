#!/usr/bin/env bash
# Copia o banco do Supabase Cloud para o Supabase local (serviço supabase-db).
#
#   bash deploy/supabase/migrar_banco.sh              # 1ª vez: esquema + dados
#   bash deploy/supabase/migrar_banco.sh --so-dados   # na troca: dados frescos
#   bash deploy/supabase/migrar_banco.sh --de PASTA   # restaurar um backup.sh
#   bash deploy/supabase/migrar_banco.sh --permissoes # só refaz os GRANTs da nuvem
#
# Rode como o seu usuário, sem sudo: no servidor o sudo só libera o docker, e o
# script chama `sudo docker` sozinho quando o docker não aceita o usuário.
#
# O que vai:
#   - o esquema `public` inteiro (tabelas, view, gatilhos, RLS, GRANTs). As
#     permissões ficam IGUAIS às da nuvem: a imagem do Supabase dá ALL a anon e
#     authenticated em toda tabela nova de public, e isso é desfeito aqui;
#   - os dados de todas as tabelas de `public`;
#   - auth.users e auth.identities: as contas, com o hash da senha. Ninguém
#     precisa trocar a senha; só entrar de novo, porque a sessão antiga não vale.
# O que NÃO vai, e por quê:
#   - storage.*: os arquivos sobem pela API do Storage (scripts/migrar_storage.py),
#     que grava as linhas de storage.objects junto;
#   - sessões, logs do GoTrue, realtime, cron: nada disso é usado pelo site.
#   O script avisa se a nuvem tiver gatilho, política ou esquema que ficaria de fora.
#
# Na nuvem, só LÊ (pg_dump e SELECT). A senha do banco é pedida sem eco e vai ao
# contêiner pela entrada padrão: não passa por argumento nem fica em arquivo.
#
# Tudo entra numa transação só: se algo falhar, o banco local fica como estava.
# Depois, conta as linhas dos dois lados e compara tabela por tabela.
#
# Os arquivos do pg_dump ficam em ../sb100-backups/migracao-<data>/ (fora do
# repositório, chmod 700): têm e-mails e hashes de senha. Guarde ou apague.
set -euo pipefail
# com `set -e`, um passo que falha sem mensagem própria derrubaria o script calado
trap 'echo "ERRO: o passo da linha $LINENO falhou (mande a saída acima)" >&2' ERR
cd "$(dirname "$0")/../.."
RAIZ=$(pwd)
if docker info > /dev/null 2>&1; then DC=(docker compose); else DC=(sudo docker compose); fi
DB=supabase-db

MODO=inicial; DE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --so-dados) MODO=dados ;;
    --de) DE="${2:?--de precisa da pasta}"; shift ;;
    --permissoes) MODO=permissoes ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "opção desconhecida: $1" >&2; exit 2 ;;
  esac
  shift
done

falha() { echo -e "\nERRO: $*" >&2; exit 1; }
passo() { echo -e "\n== $*"; }

# ── banco local ──────────────────────────────────────────────────────────────
# supabase_admin é o superusuário da imagem do Supabase (o `postgres` não é).
# A senha vem do PGPASSWORD que o compose põe no contêiner.
# `< /dev/null`: o exec repassa a entrada padrão ao contêiner, e não pode comer
# o que a pessoa digitar nos prompts. Só a restauração lê de um arquivo.
local_sql() {
  "${DC[@]}" exec -T "$DB" psql -h 127.0.0.1 -U supabase_admin -d postgres \
    -X -v ON_ERROR_STOP=1 "$@" < /dev/null
}
local_sql_arquivo() {
  local arquivo=$1; shift
  "${DC[@]}" exec -T "$DB" psql -h 127.0.0.1 -U supabase_admin -d postgres \
    -X -v ON_ERROR_STOP=1 "$@" < "$arquivo"
}
local_dump() {
  "${DC[@]}" exec -T "$DB" pg_dump -h 127.0.0.1 -U supabase_admin -d postgres "$@" < /dev/null
}

# ── banco da nuvem ───────────────────────────────────────────────────────────
# nuvem <pg_dump|psql> [args...]: roda o programa do contêiner contra a nuvem.
# A senha entra pela stdin e vira PGPASSWORD lá dentro; nunca é argumento.
nuvem() {
  local prog=$1; shift
  printf '%s\n' "$NUVEM_SENHA" | "${DC[@]}" exec -T -e PGSSLMODE=require "$DB" sh -c '
    IFS= read -r PGPASSWORD; export PGPASSWORD
    prog=$1; h=$2; p=$3; u=$4; shift 4
    exec "$prog" -h "$h" -p "$p" -U "$u" -d postgres "$@"' \
    _ "$prog" "$NUVEM_HOST" "$NUVEM_PORTA" "$NUVEM_USUARIO" "$@"
}

# Contagem por tabela, "esquema.tabela|linhas". Vão todas de public, mais as
# contas; com o argumento `storage`, também storage.buckets e objects, que só um
# backup.sh traz (na nuvem não se conta: os arquivos vão pelo migrar_storage.py).
# row_security = off: com RLS forçada, um papel sem BYPASSRLS ERRA aqui em vez
# de contar menos linhas calado.
sql_contagem() {
  local extra=""
  [[ ${1:-} == storage ]] && extra="or (n.nspname = 'storage' and c.relname in ('buckets', 'objects'))"
  echo "set row_security = off;
select n.nspname || '.' || c.relname || '|' ||
       (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I',
              n.nspname, c.relname), false, true, '')))[1]::text
  from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where c.relkind in ('r', 'p')
   and (n.nspname = 'public' or (n.nspname = 'auth' and c.relname in ('users', 'identities')) $extra)
 order by 1;"
}
# pg_dump do esquema sem as linhas que mudam a cada execução
normalizar() { grep -vE '^(--|\\restrict |\\unrestrict |$)' "$1" || true; }

# Permissões iguais às do esquema dado. A imagem do Supabase tem permissão
# padrão (ALTER DEFAULT PRIVILEGES de supabase_admin e postgres) que dá ALL a
# anon e authenticated em toda tabela, view e sequência criada em public. O
# pg_dump só escreve o que a nuvem TEM, e não manda tirar o que a imagem deu:
# sem isto, o local fica mais aberto que a nuvem (onde o 007_rls.sql revogou).
# Tira tudo dos papéis da API e reaplica os GRANT/REVOKE do dump. O mesmo para
# a permissão padrão (o que uma tabela NOVA ganha ao nascer): na nuvem, o
# 007_rls.sql fez as futuras tabelas nascerem fechadas; a imagem não.
sql_permissoes() {
  local papel tipo
  echo "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon, authenticated, service_role;"
  echo "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated, service_role;"
  echo "REVOKE ALL ON ALL ROUTINES IN SCHEMA public FROM anon, authenticated, service_role;"
  for papel in postgres supabase_admin; do
    for tipo in TABLES SEQUENCES FUNCTIONS; do
      echo "ALTER DEFAULT PRIVILEGES FOR ROLE $papel IN SCHEMA public REVOKE ALL ON $tipo FROM anon, authenticated, service_role;"
    done
  done
  grep -E '^(GRANT|REVOKE|ALTER DEFAULT PRIVILEGES) ' "$1" || true
}

# Compara o esquema local com o dado. Diferença de permissão ou de RLS é erro
# (retorna 1); o resto (dono, ordem) só é mostrado.
conferir_esquema() {
  local referencia=$1
  local_dump --schema-only --schema=public --quote-all-identifiers --no-publications \
    --no-subscriptions --no-security-labels > "$PASTA/esquema_local.sql"
  if diff <(normalizar "$referencia") <(normalizar "$PASTA/esquema_local.sql") \
       > "$PASTA/esquema.diff"; then
    echo "   esquema: igual ao da nuvem, permissões inclusive"
    return 0
  fi
  if grep -qE '^[<>] (GRANT|REVOKE|ALTER DEFAULT PRIVILEGES|CREATE POLICY|ALTER TABLE .*ROW LEVEL SECURITY)' \
       "$PASTA/esquema.diff"; then
    echo "   esquema: PERMISSÕES diferentes das da nuvem (primeiras linhas; inteiro em $PASTA/esquema.diff)"
    head -20 "$PASTA/esquema.diff" | sed 's/^/     /'
    return 1
  fi
  echo "   esquema: permissões iguais; outras diferenças (inteiro em $PASTA/esquema.diff):"
  head -20 "$PASTA/esquema.diff" | sed 's/^/     /'
}

# ── conferências antes de mexer ──────────────────────────────────────────────
passo "conferindo o Supabase local"
[[ -f .env ]] || falha "rode na pasta do repositório, onde fica o .env"
if grep -qE '^SUPABASE_URL=http://supabase:8000' .env && [[ $MODO == dados ]]; then
  falha "o site JÁ usa o Supabase local: --so-dados apagaria o que foi gravado aqui
depois da troca. Para voltar para a nuvem: python3 deploy/supabase/trocar.py nuvem"
fi
"${DC[@]}" exec -T "$DB" pg_isready -h 127.0.0.1 -q < /dev/null \
  || falha "o supabase-db não responde. Suba com: sudo docker compose up -d supabase-db supabase-auth supabase-rest supabase-storage supabase"
pronto=$(local_sql -At -c "select (to_regclass('auth.identities') is not null
                                  and to_regclass('storage.objects') is not null)::text")
[[ $pronto == true ]] || falha "o auth ou o storage local ainda não criaram as tabelas deles.
Espere o 'sudo docker compose ps' mostrar supabase-auth e supabase-storage (healthy)."
estado=$(local_sql -At -c "select (select count(*) from pg_tables where schemaname = 'public')
                                  || '|' || (select count(*) from auth.users)")
tabelas_locais=${estado%%|*}; contas_locais=${estado##*|}
if [[ $MODO == inicial && ( $tabelas_locais != 0 || $contas_locais != 0 ) ]]; then
  falha "o banco local já tem $tabelas_locais tabelas em public e $contas_locais contas.
Para recarregar só os dados: --so-dados. Para recomeçar do zero: docs/supabase-local.md"
fi
if [[ $MODO == dados && $tabelas_locais == 0 ]]; then
  falha "o banco local está vazio: rode primeiro sem --so-dados"
fi
echo "   ok ($tabelas_locais tabelas em public, $contas_locais contas)"

BASE="${SB100_BACKUPS:-$(dirname "$RAIZ")/sb100-backups}"

# ── só permissões: refaz os GRANTs da nuvem no banco local, sem conectar nela ──
if [[ $MODO == permissoes ]]; then
  [[ $tabelas_locais != 0 ]] || falha "o banco local está vazio: rode primeiro sem opção"
  REFERENCIA="$BASE/referencia/esquema_nuvem.sql"
  [[ -s $REFERENCIA ]] || falha "não achei $REFERENCIA (é gravado na primeira cópia)."
  PASTA="$BASE/permissoes-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$PASTA"; chmod 700 "$PASTA"; umask 077
  passo "permissões iguais às da nuvem (de $REFERENCIA)"
  sql_permissoes "$REFERENCIA" > "$PASTA/permissoes.sql"
  local_sql_arquivo "$PASTA/permissoes.sql" -q --single-transaction -f - \
    || falha "não aplicou (nada mudou: era uma transação só). O erro está acima."
  local_sql -q -c "NOTIFY pgrst, 'reload schema'" >/dev/null
  echo "   aplicado"
  conferir_esquema "$REFERENCIA" || falha "as permissões continuam diferentes. Mande a saída acima."
  echo
  echo "permissões iguais às da nuvem."
  exit 0
fi

# ── de onde vêm os dados ─────────────────────────────────────────────────────
if [[ -n $DE ]]; then
  PASTA=$(cd "$DE" && pwd)
  for f in esquema.sql dados.sql contagens.txt; do
    [[ -s $PASTA/$f ]] || falha "falta $f em $PASTA"
  done
  passo "restaurando de $PASTA"
else
  PASTA="$BASE/migracao-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$PASTA"; chmod 700 "$(dirname "$PASTA")" "$PASTA"; umask 077

  passo "conexão com o banco do Supabase Cloud"
  echo "   No painel: Connect > Session pooler > View parameters."
  echo "   (a senha é a do banco; se ninguém souber, Database > Settings > Reset password"
  echo "    não afeta o site, que usa as chaves da API, não a senha)"
  # padrões: o pooler do projeto e o usuário tirado do endereço no .env
  HOST_PADRAO=${NUVEM_POOLER:-aws-1-sa-east-1.pooler.supabase.com}
  # (`sed -n 1p` e não `head -1`: com pipefail, o head fechando cedo derrubaria o script)
  REF=$(sed -nE 's#^NUVEM_SUPABASE_URL=["'"'"']?https://([a-z0-9]+)\.supabase\.co.*#\1#p' .env | sed -n 1p)
  [[ -n $REF ]] || REF=$(sed -nE 's#^SUPABASE_URL=["'"'"']?https://([a-z0-9]+)\.supabase\.co.*#\1#p' .env | sed -n 1p)
  USUARIO_PADRAO=${REF:+postgres.$REF}
  read -rp "   host [$HOST_PADRAO]: " NUVEM_HOST; NUVEM_HOST=${NUVEM_HOST:-$HOST_PADRAO}
  read -rp "   porta [5432]: " NUVEM_PORTA; NUVEM_PORTA=${NUVEM_PORTA:-5432}
  read -rp "   usuário [${USUARIO_PADRAO:-postgres.<código do projeto>}]: " NUVEM_USUARIO
  NUVEM_USUARIO=${NUVEM_USUARIO:-$USUARIO_PADRAO}
  # antes de pedir a senha: uma senha digitada no lugar do host iria parar numa
  # consulta de DNS
  [[ $NUVEM_HOST =~ ^[A-Za-z0-9.-]+$ ]] \
    || falha "o host tem caracteres que um endereço não tem (foi a senha?). Nada foi enviado."
  [[ $NUVEM_PORTA =~ ^[0-9]+$ ]] || falha "a porta tem de ser um número (5432)."
  [[ -n $NUVEM_USUARIO ]] || falha "falta o usuário: postgres.<código do projeto>."
  [[ $NUVEM_USUARIO =~ ^[A-Za-z0-9._-]+$ ]] \
    || falha "o usuário tem caracteres que um usuário não tem (foi a senha?). Nada foi enviado."
  read -rsp "   senha do banco (não aparece): " NUVEM_SENHA; echo
  versao=$(nuvem psql -X -At -c "select current_setting('server_version')") \
    || falha "não conectou na nuvem. Confira host, porta (5432, não 6543), usuário e senha."
  echo "   conectado: Postgres $versao"

  passo "lendo a nuvem (só leitura)"
  nuvem psql -X -At -c "select extname || '|' || extnamespace::regnamespace
                        from pg_extension order by 1" > "$PASTA/extensoes.txt"
  nuvem pg_dump --schema-only --schema=public --quote-all-identifiers \
    --no-publications --no-subscriptions --no-security-labels > "$PASTA/esquema_nuvem.sql"
  nuvem pg_dump --data-only --quote-all-identifiers --no-publications --no-subscriptions \
    --table='public.*' --table=auth.users --table=auth.identities > "$PASTA/dados.sql"
  nuvem psql -X -q -At -c "$(sql_contagem)" > "$PASTA/contagens.txt"
  # o CREATE SCHEMA public do dump falharia: o esquema já existe no banco novo
  sed -E 's/^CREATE SCHEMA "public";/CREATE SCHEMA IF NOT EXISTS "public";/' \
    "$PASTA/esquema_nuvem.sql" > "$PASTA/esquema.sql"

  # o que existe lá e não vem junto: melhor saber agora que depois da troca
  nuvem psql -X -At -c "
    select 'gatilho em ' || tgrelid::regclass || ': ' || tgname from pg_trigger
     where not tgisinternal and tgrelid in ('auth.users'::regclass, 'auth.identities'::regclass,
                                           'storage.objects'::regclass, 'storage.buckets'::regclass)
    union all
    select 'política em storage.' || tablename || ': ' || policyname from pg_policies
     where schemaname = 'storage'
    union all
    select 'esquema com tabelas: ' || n.nspname from pg_namespace n
     where exists (select 1 from pg_class c where c.relnamespace = n.oid and c.relkind = 'r')
       and n.nspname not in ('public', 'auth', 'storage', 'extensions', 'graphql', 'realtime',
             'vault', 'pgsodium', 'net', 'supabase_functions', 'supabase_migrations', 'cron',
             'pg_catalog', 'information_schema', '_realtime', '_analytics', 'pgbouncer',
             'graphql_public', 'pgtle', 'tiger', 'topology')
    order by 1" > "$PASTA/nuvem_objetos.txt"
  local_sql -At -c "
    select 'gatilho em ' || tgrelid::regclass || ': ' || tgname from pg_trigger
     where not tgisinternal and tgrelid in ('auth.users'::regclass, 'auth.identities'::regclass,
                                           'storage.objects'::regclass, 'storage.buckets'::regclass)
    union all
    select 'política em storage.' || tablename || ': ' || policyname from pg_policies
     where schemaname = 'storage'
    order by 1" > "$PASTA/local_objetos.txt"
  so_na_nuvem=$(comm -23 <(sort "$PASTA/nuvem_objetos.txt") <(sort "$PASTA/local_objetos.txt") || true)
  if [[ -n $so_na_nuvem ]]; then
    echo "   ATENÇÃO, existe na nuvem e não vem na cópia:"
    sed 's/^/     - /' <<< "$so_na_nuvem"
    echo "   Mande esta lista antes de seguir com a troca."
  fi
  wc -l < "$PASTA/contagens.txt" | xargs printf "   %s tabelas, "
  du -h "$PASTA/dados.sql" | cut -f1 | xargs printf "dados: %s\n"
fi

# ── extensões que o esquema pode precisar ───────────────────────────────────
# Fora da transação e uma a uma: a nuvem tem extensões que o site não usa, e
# uma que falte aqui não pode derrubar o resto. Se o esquema depender de uma
# que falhou, a restauração abaixo para com o erro, e nada é gravado.
if [[ -s $PASTA/extensoes.txt && $MODO == inicial ]]; then
  passo "extensões"
  while IFS='|' read -r ext esq; do
    [[ -z $ext ]] && continue
    if [[ $(local_sql -At -c "select count(*) from pg_extension where extname = '$ext'") == 0 ]]; then
      if local_sql -q -c "create schema if not exists \"$esq\"; create extension if not exists \"$ext\" with schema \"$esq\"" >/dev/null 2>&1; then
        echo "   + $ext ($esq)"
      else
        echo "   - $ext não instalou aqui (só importa se o esquema usar)"
      fi
    fi
  done < "$PASTA/extensoes.txt"
fi

# ── a restauração, numa transação só ─────────────────────────────────────────
passo "gravando no Supabase local ($MODO)"
{
  # papéis citados no esquema que não existam aqui (no projeto, deveriam ser só
  # postgres, anon, authenticated e service_role, que a imagem já cria)
  if [[ $MODO == inicial ]]; then
    {
      grep -E '^(GRANT|ALTER DEFAULT PRIVILEGES .* GRANT) ' "$PASTA/esquema.sql" | grep -oE ' TO "[A-Za-z0-9_]+"' || true
      grep -E '^(REVOKE|ALTER DEFAULT PRIVILEGES .* REVOKE) ' "$PASTA/esquema.sql" | grep -oE ' FROM "[A-Za-z0-9_]+"' || true
      grep -oE '(OWNER TO|FOR ROLE) "[A-Za-z0-9_]+"' "$PASTA/esquema.sql" || true
      grep -E '^CREATE POLICY ' "$PASTA/esquema.sql" | grep -oE ' TO "[A-Za-z0-9_]+"' || true
    } | { grep -oE '"[A-Za-z0-9_]+"' || true; } | tr -d '"' | sort -u | while read -r papel; do
      echo "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$papel') THEN CREATE ROLE \"$papel\" NOLOGIN; RAISE NOTICE 'papel criado: $papel'; END IF; END \$\$;"
    done
  fi
  # sem gatilhos nem conferência de chave estrangeira durante a carga: a ordem
  # das tabelas no dump não importa, e o carimbo de "editado em" não muda
  echo "SET session_replication_role = replica;"
  if [[ $MODO == dados ]]; then
    cat <<'SQL'
DO $$
DECLARE t record;
BEGIN
  FOR t IN SELECT format('%I.%I', schemaname, tablename) AS nome
             FROM pg_tables WHERE schemaname = 'public' LOOP
    EXECUTE 'DELETE FROM ' || t.nome;
  END LOOP;
  DELETE FROM auth.identities;
  DELETE FROM auth.users;
  IF to_regclass('auth.sessions') IS NOT NULL THEN DELETE FROM auth.sessions; END IF;
  IF to_regclass('auth.refresh_tokens') IS NOT NULL THEN DELETE FROM auth.refresh_tokens; END IF;
END $$;
SQL
  else
    cat "$PASTA/esquema.sql"
  fi
  sql_permissoes "$PASTA/esquema.sql"
  cat "$PASTA/dados.sql"
} > "$PASTA/restaurar.sql"

# esquema da nuvem gravado na primeira cópia: é contra ele que --so-dados confere
REFERENCIA="$(dirname "$PASTA")/referencia/esquema_nuvem.sql"
if [[ $MODO == dados && -z $DE ]]; then
  # Só dados: o esquema local foi feito da nuvem na primeira cópia. Se a nuvem
  # mudou desde então (uma migração nova), a carga cairia torta ou deixaria de
  # fora uma função ou um índice. Compara nuvem com nuvem: comparar nuvem com
  # local acusaria diferenças de dono e de permissão padrão que não importam.
  [[ -s $REFERENCIA ]] || falha "não achei $REFERENCIA (é gravado na primeira cópia)."
  if ! diff <(normalizar "$REFERENCIA") <(normalizar "$PASTA/esquema_nuvem.sql") \
       > "$PASTA/esquema.diff"; then
    head -40 "$PASTA/esquema.diff"
    falha "o esquema da nuvem mudou desde a primeira cópia (diferença acima e em
$PASTA/esquema.diff). Recomece do zero: docs/supabase-local.md"
  fi
  echo "   esquema da nuvem igual ao da primeira cópia"
fi

local_sql_arquivo "$PASTA/restaurar.sql" -q --single-transaction -f - \
  || falha "a restauração parou (nada foi gravado: era uma transação só). O erro está acima."
local_sql -q -c "NOTIFY pgrst, 'reload schema'" -c "ANALYZE" >/dev/null
echo "   gravado"

# ── conferência ─────────────────────────────────────────────────────────────
passo "conferindo linha por linha (nuvem x local)"
local_sql -q -At -c "$(sql_contagem storage)" > "$PASTA/contagens_local.txt"
difere=0
printf "   %-34s %10s %10s\n" "tabela" "origem" "local"
while IFS='|' read -r tabela n_origem; do
  n_local=$(grep -E "^${tabela//./\\.}\|" "$PASTA/contagens_local.txt" | cut -d'|' -f2 || true)
  marca="ok"
  if [[ "$n_local" != "$n_origem" ]]; then marca="DIFERENTE"; difere=1; fi
  printf "   %-34s %10s %10s  %s\n" "$tabela" "$n_origem" "${n_local:-falta}" "$marca"
done < "$PASTA/contagens.txt"
extras=$(comm -13 <(cut -d'|' -f1 "$PASTA/contagens.txt" | sort) \
                  <(cut -d'|' -f1 "$PASTA/contagens_local.txt" | grep -v '^storage\.' | sort) || true)
[[ -n $extras ]] && { echo "   tabelas só no local: $extras"; difere=1; }

permissao_difere=0
if [[ -z $DE ]]; then
  conferir_esquema "$PASTA/esquema_nuvem.sql" || permissao_difere=1
  if [[ $MODO == inicial ]]; then
    mkdir -p "$(dirname "$REFERENCIA")"
    cp "$PASTA/esquema_nuvem.sql" "$REFERENCIA"
  fi
fi

echo
echo "pasta desta cópia: $PASTA"
if [[ $permissao_difere == 1 ]]; then
  echo "As PERMISSÕES do local não são as da nuvem: não faça a troca. Mande a saída."
  exit 1
fi
if [[ $difere == 1 ]]; then
  echo "Há diferença de linhas. No ensaio, com o site no ar, audit_log pode crescer"
  echo "entre a cópia e a contagem. Na troca, com a API parada, tudo tem de bater."
  exit 1
fi
echo "tudo bate."
