-- Base: volumes/db/roles.sql do compose oficial do Supabase. Roda uma vez, na
-- primeira subida do banco: dá aos papéis dos serviços a senha do .env.
--
-- Diferença do oficial: pgbouncer e supabase_functions_admin só existem quando
-- sobem o pooler e as funções (o 98-webhooks.sql do oficial cria o segundo).
-- Aqui não sobem, e um ALTER num papel que não existe derruba a primeira
-- subida do banco, que fica pela metade. Os três que usamos continuam sem
-- condição: se um deles faltar, é para falhar mesmo.
\set pgpass `echo "$POSTGRES_PASSWORD"`

ALTER USER authenticator WITH PASSWORD :'pgpass';
ALTER USER supabase_auth_admin WITH PASSWORD :'pgpass';
ALTER USER supabase_storage_admin WITH PASSWORD :'pgpass';

SELECT exists (SELECT 1 FROM pg_roles WHERE rolname = 'pgbouncer') AS tem_pgbouncer \gset
\if :tem_pgbouncer
ALTER USER pgbouncer WITH PASSWORD :'pgpass';
\endif

SELECT exists (SELECT 1 FROM pg_roles WHERE rolname = 'supabase_functions_admin') AS tem_funcoes \gset
\if :tem_funcoes
ALTER USER supabase_functions_admin WITH PASSWORD :'pgpass';
\endif
