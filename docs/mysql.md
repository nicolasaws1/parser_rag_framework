# As tabelas do site no MySQL

As tabelas do site (documentos, páginas, blocos, metadados, edições, histórico,
vetorizações, avaliações e cargos) ficam no MySQL 8.4, no servidor. No Postgres
fica só o que não funciona fora dele:

| O que | Onde | Por quê |
|---|---|---|
| 9 tabelas e a view `document_block_counts` | MySQL (`mysql`) | |
| contas e senhas | Postgres (`supabase-db`), pelo GoTrue | o GoTrue só aceita Postgres |
| registro dos arquivos dos buckets | Postgres (`supabase-db`), pelo Storage | o Storage só aceita Postgres |
| os arquivos (PDFs e imagens) | disco, no volume do Storage | |
| vetores | Qdrant | |
| chunks pai e cópia das imagens | Redis | |

Nada disso publica porta: só a API, na rede interna do compose, alcança.

## Como o código fala com o MySQL

O código continua escrevendo `sb.table("pdfs").select(...).eq(...).execute()`.
`api/banco.py` recebe esses comandos e responde do MySQL, no mesmo formato de
antes. `BANCO`, no `.env`, escolhe: `mysql` ou `postgres`.

Só existem ali os comandos que o código usa. Um comando novo, ou uma coluna que
não está no catálogo do arquivo, dá erro na hora, em vez de responder errado.

O que o MySQL faz diferente, e onde está resolvido:

| Diferença | Solução |
|---|---|
| por padrão, acha "Café" e "cafe" iguais | `utf8mb4_0900_bin` em tudo (`mysql/001_esquema.sql`) |
| `TEXT` corta em 64 KB, e há documento com 1,2 MB | `LONGTEXT` |
| não tem data com fuso | tudo em UTC; `api/banco.py` devolve com `+00:00` |
| sem ordem pedida, devolve na ordem do id sorteado | coluna oculta `seq`, com a ordem de gravação |
| não tem RLS | o usuário do site não cria nem apaga tabela, e no histórico só lê e acrescenta (`deploy/mysql/02-usuarios.sh`); sem porta publicada; PostgREST desligado |
| a conta e o cargo ficam em bancos diferentes | se o cargo não grava, a conta recém-criada é desfeita; com o banco fora, o site responde 503, nunca "leitor" |

## A imagem

A oficial (`mysql:8.4`) não liga no servidor: ela é feita para CPU x86-64-v2, e a
de lá só tem SSE2. O MySQL publica o mesmo programa para Oracle Linux 8, que roda.
`deploy/mysql/Dockerfile` parte da última imagem oficial nessa base (8.4.0) e
troca os pacotes pelos da 8.4.13, conferindo a assinatura de cada um.

Para atualizar: mude `MYSQL_VERSAO` no Dockerfile e a versão no `image:` do
compose, faça um backup, e `sudo docker compose up -d --build mysql`. Só dentro da
8.4: o MySQL não volta de versão com os mesmos dados.

Antes de usar uma versão no servidor, prove que ela funciona naquela CPU:

```bash
bash deploy/mysql/testar_imagem.sh
```

O teste monta a imagem, sobe um contêiner próprio, sem rede e com banco vazio, grava,
lê, tenta gravar valor errado, reinicia e apaga tudo. Não encosta no site.

## A troca

### 1. Preparar (o site segue no Postgres)

```bash
cd ~/parser_rag_framework
git pull
python3 deploy/mysql/ambiente.py preparar
sudo docker compose up -d --build
sudo docker compose ps
```

O `preparar` acrescenta ao `.env` as três senhas (sem mostrar), `BANCO=postgres`
e os perfis `mysql` e `postgrest`. A primeira subida do MySQL leva de 1 a 2
minutos: espere ele aparecer `(healthy)`.

### 2. Ensaio (o site no ar)

```bash
sudo docker compose exec api python scripts/copiar_banco.py
```

Copia tudo e compara linha por linha, campo por campo, com o tipo de cada um. Tem
de terminar em "OS DOIS BANCOS ESTÃO IGUAIS". Pode repetir à vontade: a cópia
esvazia o MySQL antes. No Postgres, só lê.

### 3. A troca (uns 5 minutos fora do ar)

Ninguém extraindo, ninguém editando.

```bash
cd ~/parser_rag_framework
bash deploy/supabase/backup.sh
sudo docker compose stop api
sudo docker compose run --rm --no-deps api python scripts/copiar_banco.py
```

Só siga se terminou em "OS DOIS BANCOS ESTÃO IGUAIS". Se não, `sudo docker compose
start api` devolve o site como estava.

```bash
python3 deploy/mysql/ambiente.py usar mysql
sudo docker compose up -d api
sudo docker rm -f parser_rag_framework-supabase-rest-1
curl -s http://127.0.0.1:8010/api/health
sudo docker compose exec api python scripts/conferir_supabase_local.py --pelo-site
sudo docker compose exec api python scripts/checar_rls.py
```

O `/api/health` tem de mostrar `"banco": "mysql"` e `"supabase": "ok"`.

O `docker rm` desliga o PostgREST. Não serve o `docker compose --profile postgrest`:
`--profile` na linha de comando substitui o `COMPOSE_PROFILES` do `.env`, o
`supabase-db` fica de fora e o compose recusa com "invalid compose project".

### Se der errado: voltar

Leva de volta ao Postgres também o que foi gravado no MySQL depois da troca:

```bash
sudo docker compose stop api
sudo docker compose run --rm --no-deps -T api python scripts/copiar_banco.py --volta > ~/volta.sql
sudo docker compose exec -T supabase-db psql -h 127.0.0.1 -U supabase_admin -d postgres -X -q < ~/volta.sql
python3 deploy/mysql/ambiente.py usar postgres
sudo docker compose up -d
rm ~/volta.sql
```

O `volta.sql` entra inteiro ou não entra (é uma transação só). Ele tem nomes e
e-mails do histórico: por isso o `rm` no fim. Se o MySQL não responder, pule as
três primeiras linhas: o site volta com o que o Postgres tinha na hora da troca.

## No dia a dia

- **Olhar o banco:**

  ```bash
  sudo docker compose exec mysql sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot sb100'
  ```

- **Backup:** o mesmo de antes, às 3h30 (`deploy/supabase/backup.sh`). Com
  `BANCO=mysql` ele grava também `mysql.sql` e `contagens_mysql.txt`, e falha se o
  MySQL estiver parado. O MySQL guarda ainda o registro do que mudou nos últimos
  7 dias (binlog).

- **Restaurar um backup** (troca as tabelas de hoje pelas do dia do backup):

  ```bash
  sudo docker compose stop api
  sudo docker compose exec -T mysql sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot' < ~/sb100-backups/<pasta>/mysql.sql
  sudo docker compose up -d api
  ```

- **Tabela ou coluna nova:** um `mysql/002_*.sql`, aplicado com o mesmo comando do
  restaurar; a coluna no catálogo de `api/banco.py` e no `mysql/001_esquema.sql`; e,
  se for tabela, a permissão em `deploy/mysql/02-usuarios.sh`. O
  `scripts/testar_banco.py` acusa o que faltar.

- **As senhas** valem na primeira subida. Mudar no `.env` depois não muda no banco:
  é preciso um `ALTER USER` no MySQL e a senha nova no `.env`.

## Testes

```bash
python scripts/testar_banco.py
```

Sem rede e sem banco: o catálogo contra o esquema, os valores, o SQL de cada
comando, quedas no meio de uma gravação, a troca do `.env` e a API com o banco
fora. Se os dois bancos têm os mesmos dados, quem diz é
`scripts/copiar_banco.py --conferir`, no servidor.
