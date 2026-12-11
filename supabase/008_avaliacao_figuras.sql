-- 008: avaliação das descrições de figura (aba Análise de figuras)
--
-- Cada pessoa da equipe diz se a descrição que o Chandra OCR 2 escreveu para
-- uma figura está correta, com nota de qualidade e um feedback em texto. Uma
-- linha por pessoa e figura: avaliar de novo sobrescreve (upsert pela chave
-- única abaixo). A figura é (pdf_id, bloco), o mesmo id de bloco do layout
-- ("p5-b2"), que existe também na página editada à mão.
--
-- A avaliação fica guardada mesmo se o documento sair do acervo ou for
-- extraído de novo: por isso `pdf_id` NÃO tem chave estrangeira para `pdfs`
-- (com ela, remover o documento apagaria as avaliações em cascata). `arquivo`,
-- `pagina` e `descricao` guardam o que a pessoa viu, para a avaliação continuar
-- legível depois. O painel do admin compara `descricao` com a de hoje e avisa
-- quando o texto mudou.
--
-- Rodar no SQL Editor do Supabase (a API PostgREST não executa DDL).

create table if not exists public.figure_reviews (
    id               uuid primary key default gen_random_uuid(),
    pdf_id           uuid        not null,
    arquivo          text        not null default '',   -- nome do PDF na hora da avaliação
    bloco            text        not null,
    pagina           integer     not null,
    tipo             text,                    -- grafico | foto, na hora da avaliação
    avaliador_id     uuid        not null,    -- id do Supabase Auth
    avaliador_nome   text        not null default '',
    avaliador_email  text        not null default '',
    veredito         text        not null check (veredito in ('correta', 'parcial', 'incorreta')),
    nota             smallint    check (nota between 1 and 5),
    feedback         text        not null default '',
    descricao        text        not null default '',
    criado_em        timestamptz not null default now(),
    atualizado_em    timestamptz not null default now(),
    unique (pdf_id, bloco, avaliador_id)
);

create index if not exists figure_reviews_avaliador_idx on public.figure_reviews (avaliador_id);
create index if not exists figure_reviews_atualizado_idx on public.figure_reviews (atualizado_em desc);

comment on table public.figure_reviews is
    'Avaliação da descrição de cada figura, uma por pessoa e figura. Só o FastAPI '
    '(service_role) lê e grava; quem vê o quê é decidido em api/main.py.';

-- mesma postura da 007: sem política e sem GRANT, só a service_role entra
alter table public.figure_reviews enable row level security;
alter table public.figure_reviews force row level security;
revoke all on public.figure_reviews from anon, authenticated;

-- O cargo "avaliador" (só a aba Análise de figuras) não precisa de mudança no
-- banco: `profiles.role` é texto livre e quem confere o cargo é api/auth.py.
