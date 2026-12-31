#!/bin/bash
# Prova que o MySQL do Dockerfile funciona nesta máquina, antes de o site depender dele.
#
#   bash deploy/mysql/testar_imagem.sh
#
# Monta a imagem, sobe um contêiner próprio (sem rede, sem porta, com banco vazio e
# senhas sorteadas), grava, lê, tenta gravar valor errado, reinicia e apaga o contêiner
# e os dados dele. Não encosta no site nem no compose. Rode de novo a cada versão nova.
set -uo pipefail
cd "$(dirname "$0")" || exit 1
ESQUEMA=../../mysql/001_esquema.sql
[ -f "$ESQUEMA" ] || ESQUEMA=001_esquema.sql
[ -f "$ESQUEMA" ] || { echo "não achei o 001_esquema.sql"; exit 1; }
chmod a+r my.cnf 02-usuarios.sh "$ESQUEMA"
IMAGEM=sb100-mysql:teste
NOME=sb100-mysql-teste
SENHA=$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')
FALHAS=0

ok() { if [ "$2" = "$3" ]; then echo "  ok     $1"; else echo "  FALHA  $1"; echo "         esperado: $2"; echo "         veio:     ${3:0:300}"; FALHAS=$((FALHAS + 1)); fi; }
# o mesmo usuário e o mesmo caminho (TCP) que a API usa
site() { sudo docker exec -i -e MYSQL_PWD="$SENHA" "$NOME" mysql -h127.0.0.1 -usite --default-character-set=utf8mb4 -N -B sb100 2>&1; }
# só o número do erro: "ERROR 1142 (42000) ..." vira 1142
erro() { site | sed -n 's/^ERROR \([0-9]*\).*/\1/p' | head -n 1; }
esperar() { for _ in $(seq 90); do sudo docker exec "$NOME" mysqladmin ping -h127.0.0.1 --silent >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }

echo "1. Montar a imagem (baixa perto de 300 MB na primeira vez)"
sudo docker build -t "$IMAGEM" . || { echo "PAROU: a imagem não montou"; exit 1; }

echo "2. Ligar"
if sudo docker inspect "$NOME" >/dev/null 2>&1; then
  echo "PAROU: já existe um contêiner $NOME. Se for de um teste anterior: sudo docker rm -f -v $NOME"; exit 1
fi
sudo docker run -d --name "$NOME" --network none \
  -e MYSQL_ROOT_PASSWORD="$SENHA" -e MYSQL_ROOT_HOST=localhost \
  -e MYSQL_SITE_SENHA="$SENHA" -e MYSQL_COPIA_SENHA="$SENHA" \
  -v "$(realpath "$ESQUEMA")":/docker-entrypoint-initdb.d/01-esquema.sql:ro \
  -v "$PWD/02-usuarios.sh":/docker-entrypoint-initdb.d/02-usuarios.sh:ro \
  "$IMAGEM" >/dev/null || { echo "PAROU: o contêiner não foi criado"; exit 1; }
trap 'sudo docker rm -f -v "$NOME" >/dev/null 2>&1; sudo docker rmi "$IMAGEM" >/dev/null 2>&1; echo "contêiner e dados do teste apagados"' EXIT
if ! esperar; then
  echo "PAROU: não ligou em 3 minutos. O fim do registro dele:"; sudo docker logs --tail 40 "$NOME"; exit 1
fi
echo "  ok     ligou: MySQL $(echo 'SELECT VERSION();' | site)"

echo "3. Gravar e ler"
ID=$(cat /proc/sys/kernel/random/uuid)
ok "9 tabelas e 1 view" "9 1" "$(echo "SELECT CONCAT(SUM(table_type='BASE TABLE'),' ',SUM(table_type='VIEW')) FROM information_schema.tables WHERE table_schema='sb100';" | site)"
ok "texto com acento, símbolo e emoji" "ação µg·kg⁻¹ 😀" "$(echo "INSERT INTO pdfs (id,pdf_file,markdown) VALUES ('$ID','teste-$ID.pdf','ação µg·kg⁻¹ 😀'); SELECT markdown FROM pdfs WHERE id='$ID';" | site)"
ok "campo dentro de um JSON" "p3-b15" "$(echo "INSERT INTO page_blocks (pdf_id,page_number,block_type,layout) VALUES ('$ID',3,'tabela',JSON_OBJECT('id','p3-b15')); SELECT layout->>'\$.id' FROM page_blocks WHERE pdf_id='$ID';" | site)"
ok "a view conta os blocos" "1 1" "$(echo "SELECT CONCAT(blocos,' ',tabelas) FROM document_block_counts WHERE pdf_id='$ID';" | site)"
ok "texto de 20 MB" "20971520" "$(echo "UPDATE pdfs SET markdown=REPEAT('x',20971520) WHERE id='$ID'; SELECT LENGTH(markdown) FROM pdfs WHERE id='$ID';" | site)"

echo "4. Recusar o que está errado"
ok "nota 9 numa avaliação" "3819" "$(echo "INSERT INTO figure_reviews (pdf_id,bloco,pagina,avaliador_id,veredito,nota) VALUES ('$ID','b',1,'$ID','correta',9);" | erro)"
ok "texto numa coluna de número" "1366" "$(echo "INSERT INTO pdfs (pdf_file,total_pages) VALUES ('x','abc');" | erro)"
ok "bloco de documento que não existe" "1452" "$(echo "INSERT INTO page_blocks (pdf_id) VALUES ('nao-existe');" | erro)"
ok "o mesmo arquivo duas vezes" "1062" "$(echo "INSERT INTO pdfs (pdf_file) VALUES ('teste-$ID.pdf');" | erro)"
ok "o site apagar o histórico" "1142" "$(echo "DELETE FROM audit_log;" | erro)"
ok "o site apagar uma tabela" "1142" "$(echo "DROP TABLE page_blocks;" | erro)"

echo "5. Trabalhar com volume (50 mil blocos: contas, ordenação, busca em texto e em JSON)"
INICIO=$(date +%s)
ok "gravar e consultar" "50001 25000 5000 50000" "$(echo "
INSERT INTO page_blocks (pdf_id,page_number,block_type,markdown_text,layout)
  WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<1000), m(j) AS (SELECT 1 UNION ALL SELECT j+1 FROM m WHERE j<50)
  SELECT '$ID', i, IF(i%2,'texto','tabela'), CONCAT(SHA2(i*j,256),' cacau ',i,' ',REPEAT('solo ',200)), JSON_OBJECT('id',CONCAT('p',i,'-b',j),'n',i*j) FROM n, m;
SELECT CONCAT((SELECT COUNT(*) FROM page_blocks WHERE pdf_id='$ID'),' ',
  (SELECT COUNT(*) FROM page_blocks WHERE pdf_id='$ID' AND block_type='texto'),' ',
  (SELECT COUNT(*) FROM page_blocks WHERE pdf_id='$ID' AND markdown_text REGEXP 'cacau [0-9]*0 '),' ',
  (SELECT MAX(CAST(layout->>'\$.n' AS UNSIGNED)) FROM (SELECT layout, ROW_NUMBER() OVER (ORDER BY CRC32(markdown_text)) r FROM page_blocks WHERE pdf_id='$ID') x));" | site)"
echo "         em $(($(date +%s) - INICIO)) s"
COPIA=$(sudo docker exec -e MYSQL_PWD="$SENHA" "$NOME" sh -c 'mysqldump -uroot --single-transaction --databases sb100 | tail -n 1')
ok "cópia de segurança (mysqldump)" "-- Dump completed" "${COPIA:0:17}"
echo "         memória: $(sudo docker stats --no-stream --format '{{.MemUsage}}' "$NOME")"

echo "6. Reiniciar e reencontrar os dados"
sudo docker restart -t 60 "$NOME" >/dev/null
if esperar; then
  ok "as linhas continuam lá" "50001" "$(echo "SELECT COUNT(*) FROM page_blocks WHERE pdf_id='$ID';" | site)"
  ok "apagar o documento apaga os blocos" "0" "$(echo "DELETE FROM pdfs WHERE id='$ID'; SELECT COUNT(*) FROM page_blocks WHERE pdf_id='$ID';" | site)"
else
  ok "ligou de novo" "sim" "não"; sudo docker logs --tail 30 "$NOME"
fi
ok "nenhuma falha de CPU no registro" "0" "$(sudo docker logs "$NOME" 2>&1 | grep -ciE 'got signal|illegal instruction|\[ERROR\]')"

echo
if [ "$FALHAS" -eq 0 ]; then echo "PASSOU: este MySQL funciona nesta máquina"; else echo "NÃO PASSOU: $FALHAS falha(s)"; exit 1; fi
