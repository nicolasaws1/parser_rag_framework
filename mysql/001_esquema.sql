-- As tabelas do site no MySQL 8.4. Vieram de supabase/001 a 008, coluna por coluna.
-- Roda sozinho na primeira subida do contêiner (docker-compose.yml, serviço mysql).
--
-- O que muda em relação ao Postgres:
--   uuid         CHAR(36)          o site cria o id; o banco cria se não vier
--   timestamp    DATETIME(6)       sem fuso, igual
--   timestamptz  DATETIME(6)       sempre em UTC
--   jsonb        JSON
--   boolean      TINYINT(1)
--   text         LONGTEXT          TEXT aceita só 64 KB, e há documento com 1,2 MB;
--                                  VARCHAR nas colunas com índice
--
-- `seq` é oculta (não aparece no select *): guarda a ordem de gravação, porque
-- sem ela o MySQL devolveria as linhas na ordem do id, que é sorteado.
--
-- utf8mb4_0900_bin compara letra por letra, como o Postgres. O padrão do MySQL
-- acha "Café" e "cafe" iguais, e juntaria documentos diferentes.
SET NAMES utf8mb4;
CREATE DATABASE IF NOT EXISTS sb100 CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
USE sb100;

CREATE TABLE IF NOT EXISTS pdfs (
  seq                      BIGINT UNSIGNED NOT NULL AUTO_INCREMENT INVISIBLE PRIMARY KEY,
  id                       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT (UUID()),
  pdf_file                 VARCHAR(500) NOT NULL,
  markdown                 LONGTEXT,
  total_pages              INT,
  approved                 TINYINT(1) DEFAULT 0,
  approved_at              DATETIME(6),
  extracted                TINYINT(1) DEFAULT 0,
  extracted_at             DATETIME(6),
  vectorized               TINYINT(1) DEFAULT 0,
  vectorized_at            DATETIME(6),
  extraction_time_ms       INT,
  pipeline                 LONGTEXT,
  created_at               DATETIME(6) DEFAULT (UTC_TIMESTAMP(6)),
  extraction_requested_at  DATETIME(6) COMMENT 'UTC. Vazio = ninguém pediu a extração',
  extraction_requested_by  LONGTEXT,
  curation_status          LONGTEXT,
  document_url             VARCHAR(700) COMMENT 'Nome exato do arquivo na curadoria',
  UNIQUE KEY pdfs_id (id),
  UNIQUE KEY pdfs_pdf_file (pdf_file),
  KEY pdfs_document_url (document_url),
  KEY pdfs_fila (extracted, extraction_requested_at)
) COMMENT 'O centro do banco: a ficha de cada documento';

CREATE TABLE IF NOT EXISTS page_images (
  seq          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT INVISIBLE PRIMARY KEY,
  id           CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT (UUID()),
  pdf_id       CHAR(36) CHARACTER SET ascii COLLATE ascii_bin,
  page_number  INT,
  image_file   LONGTEXT,
  route        LONGTEXT,
  page_type    LONGTEXT,
  width        INT,
  height       INT,
  UNIQUE KEY page_images_id (id),
  UNIQUE KEY page_images_pagina (pdf_id, page_number),
  CONSTRAINT page_images_pdf FOREIGN KEY (pdf_id) REFERENCES pdfs (id) ON DELETE CASCADE
) COMMENT 'Uma linha por página';

CREATE TABLE IF NOT EXISTS page_blocks (
  seq            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT INVISIBLE PRIMARY KEY,
  id             CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT (UUID()),
  pdf_id         CHAR(36) CHARACTER SET ascii COLLATE ascii_bin,
  page_number    INT,
  block_type     VARCHAR(100),
  markdown_text  LONGTEXT,
  bbox           JSON,
  layout         JSON,
  UNIQUE KEY page_blocks_id (id),
  KEY page_blocks_pagina (pdf_id, page_number),
  KEY page_blocks_tipo (block_type, pdf_id),
  CONSTRAINT page_blocks_pdf FOREIGN KEY (pdf_id) REFERENCES pdfs (id) ON DELETE CASCADE
) COMMENT 'O conteúdo extraído: cada parágrafo, tabela ou figura';

CREATE TABLE IF NOT EXISTS article_metadata (
  seq            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT INVISIBLE PRIMARY KEY,
  id             CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT (UUID()),
  pdf_id         CHAR(36) CHARACTER SET ascii COLLATE ascii_bin,
  title          LONGTEXT,
  authors        LONGTEXT,
  journal        LONGTEXT,
  year           INT,
  doi            LONGTEXT,
  abstract       LONGTEXT,
  keywords       LONGTEXT,
  publisher      LONGTEXT,
  institution    LONGTEXT,
  location       LONGTEXT,
  volume         LONGTEXT,
  issue          LONGTEXT,
  pages          LONGTEXT,
  category       LONGTEXT,
  document_type  LONGTEXT,
  nutrients      LONGTEXT,
  crops          LONGTEXT,
  tools          LONGTEXT,
  raw            JSON COMMENT 'Registro completo da curadoria',
  api_id         VARCHAR(255),
  synced_at      DATETIME(6) COMMENT 'UTC',
  UNIQUE KEY article_metadata_id (id),
  KEY article_metadata_pdf_id (pdf_id),
  KEY article_metadata_api_id (api_id),
  CONSTRAINT article_metadata_pdf FOREIGN KEY (pdf_id) REFERENCES pdfs (id) ON DELETE CASCADE
) COMMENT 'Título, autores, ano, DOI';

-- As contas ficam no Postgres do Supabase (auth.users). Não há como ligar uma
-- tabela à outra: quem apaga o perfil junto com a conta é a API.
CREATE TABLE IF NOT EXISTS profiles (
  seq   BIGINT UNSIGNED NOT NULL AUTO_INCREMENT INVISIBLE PRIMARY KEY,
  id    CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'O id da conta no Supabase Auth',
  name  LONGTEXT,
  role  VARCHAR(50) DEFAULT 'leitor',
  UNIQUE KEY profiles_id (id)
) COMMENT 'Nome e cargo da equipe';

CREATE TABLE IF NOT EXISTS document_edits (
  seq        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT INVISIBLE PRIMARY KEY,
  pdf_id     CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  layout     JSON COMMENT 'Páginas editadas. Vazio quando só o markdown foi mexido',
  markdown   LONGTEXT,
  edited_at  DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)) COMMENT 'UTC, da última alteração',
  edited_by  LONGTEXT,
  UNIQUE KEY document_edits_pdf_id (pdf_id),
  CONSTRAINT document_edits_pdf FOREIGN KEY (pdf_id) REFERENCES pdfs (id) ON DELETE CASCADE
) COMMENT 'Uma linha por documento, sobrescrita a cada edição. A extração original nunca é alterada';

CREATE TABLE IF NOT EXISTS audit_log (
  id         BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  evento     VARCHAR(255) NOT NULL,
  ator       LONGTEXT,
  alvo       VARCHAR(700),
  detalhe    JSON,
  ip         LONGTEXT,
  criado_em  DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)) COMMENT 'UTC',
  KEY audit_log_criado_em (criado_em DESC),
  KEY audit_log_evento (evento, criado_em DESC),
  KEY audit_log_alvo (alvo)
) COMMENT 'O usuário do site só lê e acrescenta: não altera nem apaga';

CREATE TABLE IF NOT EXISTS vectorizations (
  seq            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT INVISIBLE PRIMARY KEY,
  pdf_id         CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  collection     VARCHAR(255) NOT NULL,
  dense_model    LONGTEXT,
  dense_dim      INT,
  sparse_model   LONGTEXT,
  chunk_size     INT,
  chunk_overlap  INT,
  chunks         INT,
  pontos         INT,
  origem_texto   LONGTEXT COMMENT 'extracao ou edicao: de onde saiu o texto',
  started_at     DATETIME(6) COMMENT 'UTC',
  finished_at    DATETIME(6) COMMENT 'UTC',
  ok             TINYINT(1),
  erro           LONGTEXT,
  UNIQUE KEY vectorizations_chave (pdf_id, collection),
  KEY vectorizations_colecao (collection),
  KEY vectorizations_finished (finished_at DESC),
  CONSTRAINT vectorizations_pdf FOREIGN KEY (pdf_id) REFERENCES pdfs (id) ON DELETE CASCADE
) COMMENT 'O que foi para o Qdrant: uma linha por documento e coleção';

-- pdf_id sem chave estrangeira, como era: a avaliação sobrevive à remoção do documento
CREATE TABLE IF NOT EXISTS figure_reviews (
  seq              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT INVISIBLE PRIMARY KEY,
  id               CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT (UUID()),
  pdf_id           CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  arquivo          LONGTEXT NOT NULL DEFAULT (''),
  bloco            VARCHAR(255) NOT NULL,
  pagina           INT NOT NULL,
  tipo             LONGTEXT,
  avaliador_id     CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  avaliador_nome   LONGTEXT NOT NULL DEFAULT (''),
  avaliador_email  LONGTEXT NOT NULL DEFAULT (''),
  veredito         VARCHAR(20) NOT NULL,
  nota             SMALLINT,
  feedback         LONGTEXT NOT NULL DEFAULT (''),
  descricao        LONGTEXT NOT NULL DEFAULT (''),
  criado_em        DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)) COMMENT 'UTC',
  atualizado_em    DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)) COMMENT 'UTC',
  UNIQUE KEY figure_reviews_id (id),
  UNIQUE KEY figure_reviews_chave (pdf_id, bloco, avaliador_id),
  KEY figure_reviews_avaliador (avaliador_id),
  KEY figure_reviews_atualizado (atualizado_em DESC),
  CONSTRAINT figure_reviews_veredito CHECK (veredito IN ('correta', 'parcial', 'incorreta')),
  CONSTRAINT figure_reviews_nota CHECK (nota BETWEEN 1 AND 5)
) COMMENT 'Avaliação da descrição de cada figura, uma por pessoa e figura';

CREATE OR REPLACE SQL SECURITY INVOKER VIEW document_block_counts AS
SELECT pdf_id,
       COUNT(*)                                                     AS blocos,
       COUNT(CASE WHEN block_type = 'tabela' THEN 1 END)            AS tabelas,
       COUNT(CASE WHEN block_type IN ('grafico', 'foto') THEN 1 END) AS figuras,
       COUNT(CASE WHEN block_type = 'formula' THEN 1 END)           AS formulas
  FROM page_blocks
 GROUP BY pdf_id;

-- edited_at é sempre a hora da gravação. @copiando: a cópia vinda do Postgres
-- precisa manter a hora original
DROP TRIGGER IF EXISTS document_edits_ao_inserir;
CREATE TRIGGER document_edits_ao_inserir BEFORE INSERT ON document_edits
  FOR EACH ROW SET NEW.edited_at = IF(@copiando = 1, NEW.edited_at, UTC_TIMESTAMP(6));
DROP TRIGGER IF EXISTS document_edits_ao_alterar;
CREATE TRIGGER document_edits_ao_alterar BEFORE UPDATE ON document_edits
  FOR EACH ROW SET NEW.edited_at = IF(@copiando = 1, NEW.edited_at, UTC_TIMESTAMP(6));
