-- Igual ao volumes/db/jwt.sql do compose oficial do Supabase. Roda uma vez.
\set jwt_exp `echo "$JWT_EXP"`

ALTER DATABASE postgres SET "app.settings.jwt_exp" TO :'jwt_exp';
