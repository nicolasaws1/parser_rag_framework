#!/bin/bash
# Usuários do MySQL. Roda uma vez, na primeira subida, depois do esquema.
#   site    a API e os scripts: lê e grava, mas não cria nem apaga tabela, e no
#           histórico (audit_log) só lê e acrescenta
#   copia   só para scripts/copiar_banco.py: esvazia e enche as tabelas
# O root só entra de dentro do contêiner (MYSQL_ROOT_HOST=localhost).
#
# Entre parênteses porque, sem a permissão de execução, o entrypoint da imagem
# carrega este arquivo dentro dele mesmo, e o `set` daqui valeria para o resto.
(
set -euo pipefail
: "${MYSQL_SITE_SENHA:?}" "${MYSQL_COPIA_SENHA:?}"
[[ $MYSQL_SITE_SENHA$MYSQL_COPIA_SENHA =~ ^[0-9a-f]+$ ]] || { echo "senha fora do formato de deploy/mysql/ambiente.py" >&2; exit 1; }
sql() { MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot --socket=/var/run/mysqld/mysqld.sock "$@"; }
{
  echo "CREATE USER IF NOT EXISTS 'site'@'%' IDENTIFIED BY '$MYSQL_SITE_SENHA' REQUIRE SSL;"
  echo "CREATE USER IF NOT EXISTS 'copia'@'%' IDENTIFIED BY '$MYSQL_COPIA_SENHA' REQUIRE SSL;"
  for t in pdfs page_images page_blocks article_metadata profiles document_edits vectorizations figure_reviews; do
    echo "GRANT SELECT, INSERT, UPDATE, DELETE ON sb100.$t TO 'site'@'%';"
  done
  echo "GRANT SELECT, INSERT ON sb100.audit_log TO 'site'@'%';"
  echo "GRANT SELECT ON sb100.document_block_counts TO 'site'@'%';"
  echo "GRANT SELECT, INSERT, UPDATE, DELETE ON sb100.* TO 'copia'@'%';"
} | sql
)
