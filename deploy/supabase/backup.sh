#!/usr/bin/env bash
# Backup do site: tabelas (MySQL), contas e arquivos dos buckets (Supabase local).
#
#   bash deploy/supabase/backup.sh
#
# Como o seu usuário, sem sudo: o script chama `sudo -n docker` quando o docker
# não aceita o usuário (no servidor o sudo só libera o docker, e sem senha).
# Grava em ../sb100-backups/AAAA-MM-DD_HHMM/ (fora do repositório, chmod 700):
#   esquema.sql, dados.sql, contagens.txt  o formato que migrar_banco.sh --de lê
#   storage.tar                            os arquivos do volume do Storage
#   mysql.sql, contagens_mysql.txt         as tabelas do site (com BANCO=mysql)
# e apaga os backups com mais de MANTER dias (padrão 14).
#
# Todo dia às 3h30, no cron do seu usuário. Para instalar (não duplica):
#   crontab -l 2>/dev/null | grep -q 'deploy/supabase/backup.sh' || ( crontab -l 2>/dev/null; echo '30 3 * * * cd "$HOME/parser_rag_framework" && bash deploy/supabase/backup.sh >> "$HOME/sb100-backups/backup.log" 2>&1' ) | crontab -
#
# Backup no mesmo disco não protege do disco. Copie de vez em quando para fora:
#   scp -r USUARIO@SERVIDOR:sb100-backups/<pasta> .
#
# Para restaurar (num Supabase local zerado, ver docs/supabase-local.md):
#   bash deploy/supabase/migrar_banco.sh --de ../sb100-backups/<pasta>
#   sudo docker compose stop supabase-storage
#   sudo docker compose run --rm --no-deps -v "$PWD/../sb100-backups/<pasta>:/b:ro" \
#        --entrypoint sh supabase-storage -c 'tar -xf /b/storage.tar -C /var/lib/storage'
#   sudo docker compose up -d supabase-storage
# Para restaurar as tabelas do MySQL (apaga as que estiverem lá): docs/mysql.md
set -euo pipefail
# no log do cron, um backup que falhou tem de dizer onde
trap 'echo "$(date "+%F %T") ERRO: o backup falhou na linha $LINENO" >&2' ERR
cd "$(dirname "$0")/../.."
RAIZ=$(pwd)
# -n: no cron não há quem digite senha; melhor falhar no log do que esperar
if docker info > /dev/null 2>&1; then DC=(docker compose); else DC=(sudo -n docker compose); fi
DESTINO="${SB100_BACKUPS:-$(dirname "$RAIZ")/sb100-backups}"
MANTER="${MANTER:-14}"
PASTA="$DESTINO/$(date +%Y-%m-%d_%H%M)"

mkdir -p "$PASTA"; chmod 700 "$DESTINO" "$PASTA"; umask 077
dump() { "${DC[@]}" exec -T supabase-db pg_dump -h 127.0.0.1 -U supabase_admin -d postgres "$@"; }
sql() { "${DC[@]}" exec -T supabase-db psql -h 127.0.0.1 -U supabase_admin -d postgres -X -q -v ON_ERROR_STOP=1 "$@"; }

echo "$(date '+%F %T') backup em $PASTA"
dump --schema-only --schema=public --quote-all-identifiers --no-publications \
  --no-subscriptions --no-security-labels > "$PASTA/esquema_bruto.sql"
sed -E 's/^CREATE SCHEMA "public";/CREATE SCHEMA IF NOT EXISTS "public";/' \
  "$PASTA/esquema_bruto.sql" > "$PASTA/esquema.sql"
# storage.* vem junto (menos o registro de migrações, que o Storage refaz ao
# subir): as linhas de objects casam com os arquivos do storage.tar
dump --data-only --quote-all-identifiers --no-publications --no-subscriptions \
  --table='public.*' --table=auth.users --table=auth.identities \
  --table='storage.*' --exclude-table=storage.migrations > "$PASTA/dados.sql"
sql -At -c "set row_security = off;
select n.nspname || '.' || c.relname || '|' ||
       (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I',
              n.nspname, c.relname), false, true, '')))[1]::text
  from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where c.relkind in ('r', 'p')
   and (n.nspname = 'public'
        or (n.nspname = 'auth' and c.relname in ('users', 'identities'))
        or (n.nspname = 'storage' and c.relname in ('buckets', 'objects')))
 order by 1;" > "$PASTA/contagens.txt"
"${DC[@]}" exec -T supabase-storage tar -C /var/lib/storage -cf - . > "$PASTA/storage.tar"

# com BANCO=mysql, um MySQL parado tem de derrubar o backup, não passar calado
TABELAS_NO=$(sed -n 's/^BANCO=//p' .env | tail -n 1 | tr -d '\r')
LIGADOS=$("${DC[@]}" ps --services --status running)
if [ "$TABELAS_NO" = mysql ] || grep -x mysql <<< "$LIGADOS" > /dev/null; then
  # a senha vem do ambiente do contêiner: não passa pela linha de comando
  # shellcheck disable=SC2016
  "${DC[@]}" exec -T mysql sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump -uroot \
    --single-transaction --quick --triggers --no-tablespaces --set-gtid-purged=OFF \
    --hex-blob --default-character-set=utf8mb4 --databases sb100' > "$PASTA/mysql.sql"
  # o mysqldump só escreve esta linha se foi até o fim
  tail -n 1 "$PASTA/mysql.sql" | grep '^-- Dump completed' > /dev/null
  # shellcheck disable=SC2016
  "${DC[@]}" exec -T mysql sh -c 'for t in $(MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -N -B \
      -e "select table_name from information_schema.tables where table_schema=\"sb100\" and table_type=\"BASE TABLE\" order by 1"); do
    MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -N -B -e "select concat(\"$t\", \"|\", count(*)) from sb100.$t" || exit 1
  done' > "$PASTA/contagens_mysql.txt"
  [ "$(wc -l < "$PASTA/contagens_mysql.txt")" -ge 9 ]
fi

echo "$(date '+%F %T') pronto: $(du -sh "$PASTA" | cut -f1), $(cat "$PASTA"/contagens*.txt | wc -l) tabelas"
find "$DESTINO" -mindepth 1 -maxdepth 1 -type d -name '20[0-9][0-9]-*' -mtime "+$MANTER" \
  -print -exec rm -rf {} +
