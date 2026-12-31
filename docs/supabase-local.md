# Supabase no servidor

Tira o site do Supabase Cloud: banco, contas e arquivos passam a morar no
servidor, na pasta `~/parser_rag_framework`. Nenhum plano
pago do Supabase é necessário depois disso.

**Feito em 28/12/2026.** O site usa o Supabase do servidor desde então. O que
aconteceu está em "Registro da troca", no fim; o resto deste arquivo fica como
manual (backup, restauração, migração nova, e a volta, se um dia precisar).

**As tabelas saíram daqui.** Com `BANCO=mysql` no `.env`, elas ficam no MySQL
([mysql.md](mysql.md)); no Supabase ficam as contas e os arquivos, e o PostgREST
(`supabase-rest`) fica desligado.

O que o site usava do Supabase em 28/12/2026, e que veio para cá:

| Peça | Serviço no compose | Na nuvem, em 28/12/2026 |
|---|---|---|
| banco (Postgres 17) | `supabase-db` | 244 pdfs, 23.786 blocos, 2.015 páginas |
| contas e login (GoTrue) | `supabase-auth` | 3 contas |
| tabelas pela API (PostgREST) | `supabase-rest` | 9 tabelas e 1 view |
| arquivos (Storage) | `supabase-storage` | `pdfs` 244 arquivos (416 MB), `images` 2.670 (643 MB) |
| portão que junta os três | `supabase` | (o Kong/Envoy do Supabase) |

Fica de fora, porque o site não usa: Studio (o painel), realtime, funções,
logs, pooler. Para olhar o banco sem o painel, ver "Olhar o banco" no fim.

As versões das imagens são as que a nuvem do projeto rodava (Auth 2.200.0,
PostgREST 14, Storage 1.112), para a cópia cair num esquema igual.

## Como fica

```
navegador / Colab ──► Cloudflare ──► api ──┬──► supabase:8000 ──► auth / rest / storage ──► supabase-db
                                           └── /storage/v1/object/(upload/)sign/...  (só URL assinada)
```

Nenhum serviço do Supabase publica porta. A API fala com o portão `supabase`
pela rede interna do compose. Quem está fora (navegador, Colab) só chega aos
arquivos pelas URLs assinadas que o site entrega: elas saem com o endereço do
site, e o site repassa ao Storage (`api/armazenamento.py`). O Storage confere o
token de cada URL; sem token válido para aquele arquivo, recusa.

Login, cadastro de integrante, troca de senha: tudo igual, pelo site. As contas
vêm com o hash da senha, então ninguém troca senha; só precisa entrar de novo.

## Antes de começar

1. **A CPU do servidor.** Ela só tem SSE2 (sem `sse4_2`, `popcnt`, `avx`), e
   imagem compilada para x86-64-v2 não sobe nela. Rode o teste de imagens que
   está em "Teste da CPU", no fim, e confira que as do Supabase sobem. Se a
   `supabase/postgres` não subir, pare aqui: tem plano B, mas é outro caminho.
2. **Quem mais fala com o Supabase direto**, sem passar pelo site. Depois da
   troca, isso deixa de funcionar (e, se escrever, escreve na nuvem velha):
   - `extractor/colab_hibrido.ipynb`, `colab_chandra.ipynb` e
     `extractor/baixar_lote.py`: usam as chaves direto. O caminho que fica é o
     `extrator_lote.ipynb`, que só fala com o site;
   - os scripts de `scripts/` rodados no notebook de alguém com o `.env` da
     nuvem: passam a rodar no servidor (ver "No dia a dia");
   - outra equipe ou o Product lendo o banco: precisa combinar antes.
3. **Espaço:** uns 3 GB (banco, arquivos e os backups). O servidor tinha 157 GB
   livres em 28/12/2026.

## Fase 1: preparar (o site segue na nuvem)

Nada muda para quem usa o site nesta fase. Dá para fazer com calma e repetir.

```bash
cd ~/parser_rag_framework
git pull
python3 deploy/supabase/gerar_segredos.py
sudo docker compose up -d --build
sudo docker compose ps
```

O `gerar_segredos.py` acrescenta ao `.env` as variáveis `SUPA_*` (senha do
banco, segredo do JWT e as duas chaves) e liga o perfil `supabase` em
`COMPOSE_PROFILES`. Não mostra valor nenhum. O `up` sobe o Supabase local vazio
e a API nova, que continua lendo da nuvem.

Espere os cinco `supabase*` aparecerem `(healthy)` no `ps` (o banco leva uns
30 s na primeira vez) e confira que o site segue na nuvem:
`curl -s http://127.0.0.1:8010/api/health` tem de mostrar `"supabase_onde": "nuvem"`.
Depois, o ensaio:

> **Se o `supabase-db` não ficar `(healthy)`:** o log diz por quê
> (`sudo docker compose logs --tail 60 supabase-db`). Uma primeira subida que
> falha deixa o banco pela metade: os scripts de início rodam uma vez só, e o
> contêiner reiniciado sobe sem eles. Corrigida a causa, faça "Começar de novo"
> (no fim) antes de subir outra vez. Isso não mexe no site, que segue na nuvem.

```bash
bash deploy/supabase/migrar_banco.sh
sudo docker compose run --rm api python scripts/migrar_storage.py
sudo docker compose run --rm api python scripts/conferir_supabase_local.py
```

- `migrar_banco.sh` pede a conexão do banco da nuvem. Host
  (`aws-1-sa-east-1.pooler.supabase.com`), porta e usuário (`postgres.` + o
  código do projeto, tirado do `.env`) já vêm preenchidos: é só Enter. Depois,
  a senha do banco, que não aparece na tela e não vai para argumento nem
  arquivo. Se ninguém souber a senha, **Database > Settings > Reset database
  password** troca só ela: o site usa as chaves da API, não a senha, e não é
  afetado. Na nuvem, o script só lê.
- Ele também confere que as permissões (os `GRANT`) ficaram iguais às da nuvem.
  A imagem do Supabase dá tudo a `anon` e `authenticated` em tabela nova, e o
  script desfaz isso; se ainda sobrar diferença, ele para e diz para não trocar.
  `bash deploy/supabase/migrar_banco.sh --permissoes` refaz só as permissões no
  banco local, sem conectar na nuvem (para uma cópia feita antes desse ajuste).
- `migrar_storage.py` baixa os ~1,1 GB dos dois buckets e sobe no local. Pode
  interromper e rodar de novo: o que já subiu não sobe outra vez.
- `conferir_supabase_local.py` testa o local como o site usa: login (com uma
  conta que não existe), as tabelas, a RLS barrando a chave anon, baixar e
  subir arquivo por URL assinada.

Os três terminam com uma tabela de conferência. **Mande a saída dos três** antes
de marcar a troca. No ensaio, `audit_log` pode ter umas linhas a mais na nuvem
(o site segue gravando); o resto tem de bater.

## Fase 2: a troca (uns 15 minutos fora do ar)

Combine um horário. Ninguém extraindo no Colab, ninguém editando.

```bash
cd ~/parser_rag_framework
sudo docker compose stop api                                   # site fora do ar
bash deploy/supabase/migrar_banco.sh --so-dados                # dados frescos da nuvem
sudo docker compose run --rm api python scripts/migrar_storage.py --apagar-sobras
python3 deploy/supabase/trocar.py local
sudo docker compose up -d --force-recreate api                 # site no ar, já no local
curl -s http://127.0.0.1:8010/api/health                       # a API_PORTA do .env
sudo docker compose exec api python scripts/conferir_supabase_local.py --pelo-site
```

- Com a API parada, as contagens do `migrar_banco.sh --so-dados` têm de bater
  todas. Ele também confere se o esquema da nuvem mudou desde o ensaio; se
  mudou, para antes de gravar.
- `--apagar-sobras` tira do local o que o site removeu da nuvem depois do ensaio.
- `trocar.py local` aponta o `.env` para o portão interno, guarda as chaves da
  nuvem como `NUVEM_SUPABASE_*` e mantém válidos os lotes de extração já
  baixados (`LOTE_SEGREDO`). Guarda uma cópia do `.env` de antes.
- O `/api/health` tem de responder `"supabase": "ok"` e `"supabase_onde": "local"`.
  O `--force-recreate` garante que a API releia o `.env`; sem ele, ela pode
  seguir com o de antes, ainda na nuvem.
  A porta é a `API_PORTA` do `.env` (8010 no servidor; a 8000 de lá é de outro
  serviço e responde "Not Found").
- O `--pelo-site` repete o teste dos arquivos pelo domínio público, o caminho do
  navegador e do Colab.

Depois, no navegador: entrar, abrir um documento (as imagens das páginas têm de
aparecer), abrir o PDF original, olhar a aba Equipe.

### Se der errado: voltar

```bash
python3 deploy/supabase/trocar.py nuvem
sudo docker compose up -d --force-recreate api
```

O site volta a ler da nuvem, que ficou parada no momento da troca. **O que for
gravado no local depois da troca não está lá.** Voltar é para as primeiras
horas; depois disso, o caminho é consertar o local.

## Depois da troca

- **Backup.** Agora é nosso. Um por dia, às 3h30, no cron do seu usuário (o
  script chama `sudo -n docker`, que no servidor não pede senha):

  ```bash
  crontab -l 2>/dev/null | grep -q 'deploy/supabase/backup.sh' || ( crontab -l 2>/dev/null; echo '30 3 * * * cd "$HOME/parser_rag_framework" && bash deploy/supabase/backup.sh >> "$HOME/sb100-backups/backup.log" 2>&1' ) | crontab -
  crontab -l
  ```

  O primeiro comando acrescenta a linha ao cron sem abrir editor (e não
  duplica se ela já estiver lá); o segundo mostra o cron. A linha começada por
  `30 3 * * *` é do cron: colada direto no terminal, não faz nada.

  Fica em `~/sb100-backups/`, 14 dias. Backup no mesmo disco não protege do
  disco: copie uma pasta para fora de vez em quando
  (`scp -r USUARIO@SERVIDOR:sb100-backups/<pasta> .`).
- **A nuvem.** Deixe como está por umas duas semanas, como reserva. Depois,
  pause o projeto no painel (Project settings > General > Pause project): o
  que ainda tentar escrever lá passa a falhar alto, em vez de gravar num banco
  que ninguém lê. Projeto pausado guarda os dados e pode ser retomado.
- **As chaves da nuvem** continuam no `.env` como `NUVEM_SUPABASE_*` (para a
  volta). Quando a nuvem for pausada de vez, dá para apagar essas três linhas.

## No dia a dia

- Scripts de `scripts/` rodam no servidor, dentro da imagem da API, que já tem
  o `.env` certo:

  ```bash
  sudo docker compose exec api python scripts/checar_rls.py
  sudo docker compose exec api python scripts/criar_usuario.py ...
  ```

- **Olhar o banco** (no lugar do Studio):

  ```bash
  sudo docker compose exec supabase-db psql -h 127.0.0.1 -U supabase_admin -d postgres
  ```

- **Tabela ou coluna nova:** com `BANCO=mysql`, ver [mysql.md](mysql.md). Só com
  `BANCO=postgres`, um `supabase/009_*.sql` se aplica assim:

  ```bash
  sudo docker compose exec -T supabase-db psql -h 127.0.0.1 -U supabase_admin -d postgres \
       -v ON_ERROR_STOP=1 --single-transaction < supabase/009_exemplo.sql
  sudo docker compose exec -T supabase-db psql -h 127.0.0.1 -U supabase_admin -d postgres \
       -c "NOTIFY pgrst, 'reload schema'"
  ```

  Tabela nova precisa de `grant ... to service_role` explícito e de RLS, como
  em `007_rls.sql`; e entra na lista do `scripts/checar_rls.py`.
- **Atualizar as imagens do Supabase** é uma decisão, não um efeito do `pull`:
  as versões estão fixas no `docker-compose.yml`. Antes, um backup.

## Restaurar um backup

As tabelas do MySQL: ver [mysql.md](mysql.md). As contas e os arquivos, num Supabase
local zerado (ver "Começar de novo"):

```bash
bash deploy/supabase/migrar_banco.sh --de ~/sb100-backups/<pasta>
sudo docker compose stop supabase-storage
sudo docker compose run --rm --no-deps -v ~/sb100-backups/<pasta>:/b:ro \
     --entrypoint sh supabase-storage -c 'tar -xf /b/storage.tar -C /var/lib/storage'
sudo docker compose up -d supabase-storage
```

## Começar de novo (só ANTES da troca)

Apaga o Supabase local inteiro: banco, contas e arquivos copiados. Antes da
troca isso é só o ensaio; **depois da troca é o acervo**, não faça.

```bash
sudo docker compose --profile supabase --profile postgrest rm -sf supabase supabase-db supabase-auth supabase-rest supabase-storage
sudo docker volume rm parser_rag_framework_supabase_db parser_rag_framework_supabase_db_config \
     parser_rag_framework_supabase_storage
rm -f ~/sb100-backups/referencia/esquema_nuvem.sql
sudo docker compose up -d
```

(O prefixo `parser_rag_framework_` é o nome da pasta; `sudo docker volume ls`
mostra os nomes certos.) Os segredos `SUPA_*` do `.env` continuam valendo: o
banco novo nasce com eles.

## Teste da CPU

Sobe cada imagem só para ela dizer a versão, e apaga em seguida. Não mexe em
nada do site.

```bash
t() { local img=$1 bin=$2; shift 2; echo "== $img"; sudo docker run --rm --entrypoint "$bin" "$img" "$@" 2>&1 | tail -n 3; echo "   saída: ${PIPESTATUS[0]}"; }
t supabase/gotrue:v2.200.0 auth version
t postgrest/postgrest:v14.18 postgrest --version
t supabase/storage-api:v1.112.8 node -e 'console.log("node ok", process.version)'
echo "== supabase/postgres"
sudo docker run -d --name teste-pg -e POSTGRES_PASSWORD=teste supabase/postgres:17.6.1.136 >/dev/null
sleep 45; sudo docker logs teste-pg 2>&1 | tail -n 4; sudo docker exec teste-pg pg_isready -U postgres; sudo docker rm -f teste-pg >/dev/null
```

Saída 0 e a versão impressa: a imagem roda. Saída 132 ("illegal instruction")
ou uma mensagem sobre "x86-64-v2": não roda nesta CPU.

## Testes do código

Sem rede e sem Docker, na máquina de quem mexer:

```bash
python scripts/testar_supabase_local.py
```

Cobre o gerador de segredos, a troca e a volta do `.env`, a ponte do Storage
(inclusive os pedidos que ela tem de recusar), as URLs que a API entrega e a
cópia dos buckets.

## Registro da troca (28/12/2026)

Feita pelo Nicolas no servidor, com o site fora do ar por uns 15 minutos.

- **CPU.** O servidor só tem SSE2. `mysql:8.4` não roda ("CPU does not support
  x86-64-v2"); todas as imagens do Supabase daqui rodam. (O MySQL que roda lá é o
  feito para Oracle Linux 8: ver mysql.md.)
- **Primeira subida do banco.** O `roles.sql` do compose oficial dava senha a
  `supabase_functions_admin`, que só existe com as funções; o init caía e o
  banco ficava pela metade. Corrigido (`7f98e8e`); recomeçou do zero.
- **Pooler.** O projeto está em `aws-1-sa-east-1.pooler.supabase.com`; o
  `aws-0-sa-east-1` responde "tenant/user not found". Hoje vem preenchido.
- **Permissões.** A imagem dá `ALL` a `anon` e `authenticated` em toda tabela
  de `public`, e a primeira cópia ficou mais aberta que a nuvem: a `anon` lia
  a view `document_block_counts` (que não passa pela RLS). O `migrar_banco.sh`
  passou a reaplicar as permissões da nuvem, inclusive a padrão de tabela nova
  (`3a16e70`, `d1abdd1`), e para se sobrar diferença.
- **Arquivos.** 8 de 2.670 imagens caíram com "Server disconnected" na
  primeira passada; a segunda copiou só esses. Hoje cada arquivo tenta 3 vezes.
- **Na troca**, com a API parada: as 11 tabelas e as 3 contas bateram, o
  esquema ficou igual ao da nuvem, permissões inclusive, e os buckets bateram
  (`images` 2.670, `pdfs` 244, amostras byte a byte iguais). Depois:
  `/api/health` com `"supabase_onde": "local"`, `conferir_supabase_local.py
  --pelo-site` sem falha, `checar_rls.py` com 401 nas 9 tabelas e na view, e o
  `audit_log` da nuvem parado em 1.034 linhas (nada gravado lá depois da
  cópia). Primeiro backup: 1,1 GB.
- **Ficou para depois:** pausar a nuvem (meados de janeiro de 2027) e trocar
  a senha do banco da nuvem.
