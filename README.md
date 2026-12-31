# parser_rag_framework

> Pipeline híbrido de extração de PDFs científicos para **RAG** (Retrieval-Augmented Generation), com API, banco, front de inspeção e curadoria. Desenvolvido para o **SB100 "Agrônomo Virtual" (FAPESP), Squad 02: Ingestão e Vetorização**.

![status](https://img.shields.io/badge/status-em%20produ%C3%A7%C3%A3o%20interna-green)
![python](https://img.shields.io/badge/python-3.10%2B-blue)
![api](https://img.shields.io/badge/API-FastAPI-009688)
![db](https://img.shields.io/badge/banco-MySQL%20%2B%20Supabase-3ECF8E)

Converte artigos e boletins agronômicos (texto, tabelas, figuras, gráficos e fórmulas) em **Markdown estruturado + bounding boxes**, prontos para *chunking* e vetorização. O resultado vai para o Supabase, e o site permite à equipe inspecionar e corrigir cada extração página a página antes de vetorizar.

---

## Sumário

- [Visão geral](#visão-geral)
- [Arquitetura da extração](#arquitetura-da-extração)
- [Figuras e gráficos](#figuras-e-gráficos)
- [Pai e filho, e o Redis](#pai-e-filho-e-o-redis)
- [Estrutura do repositório](#estrutura-do-repositório)
- [Como rodar](#como-rodar)
- [API](#api)
- [Formato dos dados](#formato-dos-dados)
- [Stack](#stack)
- [Documentação](#documentação)
- [Status e próximos passos](#status-e-próximos-passos)

## Visão geral

O fluxo de ponta a ponta tem duas metades, porque a extração precisa de GPU e o site não:

```
 Squad 01 (curadoria) ── PDFs aprovados + metadados
          │
          ▼
 Banco e arquivos ◄── scripts/acervo.py, registrar_pdf.py, sync_metadados.py   (registro)
          │
          ▼
 GPU (Colab ou servidor) ── baixar_lote.py → extrator_*.py             (extração)
          │
          ▼
 Banco e arquivos ◄── ingerir_extracao.py + gerar_figuras.py            (ingestão)
          │
          ▼
 API FastAPI + front ── inspeção, edição, auditoria e fila             (servidor sem GPU)
          │
          ▼
 GPU ── rodar_vetorizacao.py com o pacote da aba Vetorização           (vetorização)
          │
          ▼
 Qdrant ── um ponto por trecho: texto, tabela inteira ou figura inteira
```

## Arquitetura da extração

A extração é feita **por página**, com roteamento híbrido:

```
             ┌─ DocLayout-YOLO ── detecta regiões e ROTEIA ("tem tabela?")
             │
 PDF ─ página┤─ SE tem tabela ou é escaneada ─→ Chandra OCR 2 (página inteira: bbox + tipo + conteúdo)
             │
             └─ SENÃO ─────────→ Docling, sem OCR (camada de texto do PDF + ordem de leitura)
                                  + PyMuPDF (rede de segurança: recupera texto que o Docling derruba)

 Figuras/gráficos: YOLO decide que é figura → Chandra lê o recorte
                   (descrição + equações em LaTeX; gráfico × foto pelo fundo do recorte)

 Saída por documento:  layout.json  +  document.md (LaTeX)  +  pages/  +  figures/
```

- **YOLO** decide a classe (tabela × figura); **Chandra** dá o conteúdo, e o recorte decide gráfico × foto (detalhes em [Figuras e gráficos](#figuras-e-gráficos)); **Docling** garante a ordem de leitura; **PyMuPDF** é a rede de segurança.
- O Docling roda com `do_ocr = False`: ele lê a camada de texto do PDF. Todo OCR é feito pelo Chandra.
- `document.md` usa notação **LaTeX** para ciência (`^{15}N`, `(NH_{4})_{2}SO_{4}`), sem perda e sem ambiguidade para o LLM. Tabelas viram Markdown tables.

Há dois modos de extração, com os mesmos formatos de saída:

| | Híbrido (`extrator_hibrido.py`) | Só Chandra (`extrator_chandra.py`) |
|---|---|---|
| Páginas de texto sem tabela | Docling lê a camada de texto | Chandra lê a imagem |
| Demais páginas | Chandra | Chandra |
| PDF com fonte quebrada | herda o problema | contorna |
| Velocidade | mais rápido (16,9 s/página em 213 páginas) | mais lento |
| Risco principal | Docling às vezes derruba parágrafo | alucinação do modelo de visão |

O Boletim 100 foi extraído no modo só Chandra, e essa foi a saída aprovada. A comparação detalhada está em [`extractor/README.md`](extractor/README.md).

## Figuras e gráficos

Cada figura do artigo (gráfico, diagrama, foto, micrografia) vira um trecho próprio no Qdrant, com o caminho do recorte, a legenda do autor e o tipo no payload. Assim a busca acha a informação que só está no gráfico, e a resposta pode mostrar a imagem e voltar ao bloco exato na tela Analisar.

### Do PDF ao Qdrant

```
 extração (GPU)   DocLayout-YOLO marca a região da figura (bbox)
        │         Chandra OCR 2 lê o recorte: descrição em inglês, equações em LaTeX
        │         e, quando há, a tabela de dados
        │         tipo decidido pelo recorte: menos de 38% de fundo branco é foto, senão gráfico
        ▼
 ingestão         api/legendas.py liga a figura à legenda do autor, pela posição na página
        │         api/extracao.py recorta de novo do PDF do bucket, pela bbox gravada no banco
        ▼
 page_blocks      block_type (grafico | foto), layout.caption, layout.fig, markdown_text
        │         a correção feita à mão na tela Analisar vale por cima da extração
        ▼
 vetorização      api/graficos.py confere cada gráfico; o recusado fica fora, com código
        │         api/chunker.py: um trecho por figura, inteiro: legenda + descrição
        │         vetor denso (Qwen3-Embedding-0.6B) e esparso (opensearch neural sparse)
        ▼
 Qdrant           ponto com tipo=figura, e o recorte, a legenda e o tipo no payload
```

O recorte gravado não vem da pasta da extração: vem do PDF guardado no bucket `pdfs`, cortado pela bbox do próprio `page_blocks`. A numeração dos blocos muda entre corridas, e casar por nome de arquivo colaria o recorte de uma figura no bloco de outra.

### Formatos de gráfico aceitos

Gráfico, no SB100, é dado plotado (linha, barra, dispersão, pizza, boxplot), esquema, diagrama ou fluxograma. Fotografia, micrografia, gel e imagem sem dado são `foto`. A entrada de um gráfico na vetorização é sempre um bloco de figura de um documento extraído: não há envio de imagem avulsa.

| Formato | Como o bloco chega | Como sai no Qdrant |
|---|---|---|
| Gráfico com recorte | `tipo` `grafico`, `id` `pN-bM` da própria página, recorte JPEG ou PNG (`.jpg`, `.jpeg`, `.png`) no bucket `images`, em `<pasta do documento>/figuras/pN-bM.<ext>`, com o mesmo `pN-bM` do bloco. Legenda e descrição são opcionais | um ponto com `figura` apontando para o recorte |
| Gráfico sem recorte | `tipo` `grafico`, `id` `pN-bM` e legenda ou descrição. É a figura que o Chandra achou sem o YOLO ter marcado a região | um ponto com `figura: null` |

A regra está em `api/graficos.py` e vale igual no site (ao montar o pacote) e na GPU (ao fatiar), porque os dois usam o mesmo `api/chunker.py`. Só olha blocos `grafico`: texto, tabela e foto seguem como antes.

### Gráfico recusado: códigos e diagnóstico

Gráfico fora dos formatos aceitos não vira ponto. Cada recusa tem um código fixo:

| Código | Quando | O que fazer |
|---|---|---|
| `GRAFICO_SEM_ID` | o bloco não tem `id` no formato `pN-bM` | refazer a extração do documento |
| `GRAFICO_ID_PAGINA` | o `id` é de outra página | refazer a extração do documento |
| `GRAFICO_VAZIO` | sem recorte, sem legenda e sem descrição | conferir o bloco na tela Analisar |
| `GRAFICO_RECORTE_LOCAL` | o recorte aponta para a pasta local da extração (`figures/...`), que não existe no bucket | `python scripts/gerar_figuras.py --aplicar --doc <documento>` |
| `GRAFICO_RECORTE_FORMATO` | o recorte não é `.jpg`, `.jpeg` nem `.png` | `python scripts/gerar_figuras.py --refazer --aplicar --doc <documento>` |
| `GRAFICO_RECORTE_CAMINHO` | o recorte não está em `<pasta do documento>/figuras/` | `python scripts/gerar_figuras.py --refazer --aplicar --doc <documento>` |
| `GRAFICO_RECORTE_OUTRO_BLOCO` | o nome do recorte é de outro bloco, ou seja, a imagem é de outra figura | `python scripts/gerar_figuras.py --refazer --aplicar --doc <documento>` |

Onde a recusa aparece:

- **Antes de vetorizar:** `POST /api/vetorizacao/graficos` com `{"ids": [...]}` devolve, por documento, os gráficos aceitos e os recusados, com código e motivo. Só lê.
- **Ao baixar o pacote:** a aba Vetorização mostra quantos gráficos entram e os códigos dos recusados (cabeçalhos `X-Graficos-Aceitos`, `X-Graficos-Recusados` e `X-Graficos-Codigos`). O `pacote.json` leva o relatório de cada documento em `graficos`.
- **No log de auditoria:** um evento `grafico_recusado` por gráfico, com coleção, pacote, documento, página, bloco, código e motivo. Consulta: `GET /api/log?evento=grafico_recusado`.
- **Na GPU:** o `rodar_vetorizacao.py` imprime uma linha por gráfico recusado e grava a lista em `graficos_recusados`, no `pacote.json` do `vetores_….zip`.
- **Ao conferir e gravar os vetores:** a aba Vetorização mostra a tabela dos gráficos que ficaram fora.

Falha que não é do gráfico (o modelo, o Qdrant) continua registrada por documento, na tabela `vectorizations` (`ok` e `erro`). Na vetorização pelo próprio site, a falha da tarefa também vai ao log, como evento `vetorizacao_falhou`.

O índice de um gráfico recusado fica vago. O id de cada ponto sai da posição do trecho no documento, então tirar o gráfico e renumerar mudaria o id dos trechos de texto, tabela e foto que vêm depois dele.

### O trecho de figura

| Regra | Onde |
|---|---|
| A figura entra inteira, num trecho só, por maior que seja. Não entra nas janelas de 1024 caracteres do texto. | `api/chunker.py`, `gerar_chunks` |
| O texto vetorizado é a legenda do autor seguida da descrição do Chandra. A legenda está no idioma do artigo e a descrição em inglês, e as duas juntas casam com mais perguntas. | `api/chunker.py`, `gerar_chunks` |
| A legenda vai na frente. O vetor esparso lê só os primeiros 512 tokens, então o que fica de fora dele é o fim da descrição. | `vetorizador/embeddings.py` |
| Figura com recorte entra mesmo sem legenda e sem descrição. | `api/chunker.py`, `gerar_chunks` |
| Gráfico fora dos formatos aceitos não entra; o índice dele fica vago. | `api/graficos.py`, `validar`; `api/chunker.py`, `gerar_chunks` |
| O tipo vem da coluna `block_type`, que é a que `reclassificar_figuras.py` corrige. | `api/vetorizacao.py`, `paginas_do_documento` |

Campos do payload de um ponto de figura, além dos comuns a todo trecho:

| Campo | Conteúdo |
|---|---|
| `tipo` | `figura` |
| `content` | o texto vetorizado: legenda + descrição |
| `figura` | caminho do recorte no bucket `images`, como `<pasta do documento>/figuras/p6-b12.jpg` |
| `legenda` | só a legenda do autor, para exibir junto da imagem; `null` quando a figura não tem |
| `tipo_figura` | `grafico` ou `foto` |
| `pdf_id`, `pagina_pdf`, `blocos` | documento, página do PDF e id do bloco (`pN-bM`), o mesmo da tela Analisar |

O bucket `images` é privado. Para exibir o recorte, gere uma URL assinada com o caminho de `figura`, como a API já faz com as páginas (`_signed` em `api/main.py`).

### Ingerir figuras novas

Figura nova não tem passo à parte: ela segue o caminho do documento.

1. **Extrair.** Pela aba Extração, por `python sb100.py --site <endereço> extrair` ou pelo Colab. O extrator detecta, descreve e classifica cada figura.
2. **Gravar a extração.** O upload da aba Extração, o `sb100.py` e o `python scripts/ingerir_extracao.py <pasta>` fazem o mesmo: ligam as legendas e geram os recortes logo depois de gravar os blocos. Se um recorte falhar, o aviso aparece na tela e no terminal, e o documento fica gravado sem os recortes que faltaram. O documento só vira "extraído" depois do último bloco: se a gravação parar no meio, ele volta para a fila, e basta enviar de novo.
3. **Conferir.** `python scripts/gerar_figuras.py` lista as figuras sem recorte; com `--aplicar`, gera e grava. Na tela Analisar, confira o recorte e o texto de cada figura: o texto corrigido ali é o que vai para o Qdrant.
4. **Vetorizar.** Na aba Vetorização, com o filtro "Não vetorizados nesta coleção", ou por `python sb100.py --site <endereço> vetorizar --colecao <coleção>`. Cada figura vira um ponto. Ao baixar o pacote, a tela diz quantos gráficos entram e quais foram recusados.

### Acervo já extraído

Para documentos extraídos antes de uma correção do extrator. Os três scripts só relatam o que mudariam; gravam com `--aplicar`. Rodam da raiz do repositório e leem o `.env`.

| Script | O que faz | Quando usar |
|---|---|---|
| `scripts/gerar_figuras.py` | recorta do PDF as figuras sem recorte; `--doc <trecho do nome>` para um documento, `--refazer` para refazer os que já têm | figura sem recorte |
| `scripts/associar_legendas.py` | liga cada figura à legenda do autor, pela posição na página; `--doc <trecho do nome>` para um documento. Pula as páginas com edição manual | documentos extraídos antes de 09/11/2026 |
| `scripts/reclassificar_figuras.py` | refaz gráfico ou foto olhando o recorte. Precisa do Pillow (`pip install Pillow`), que não está no `requirements.txt` | documentos classificados pela regra antiga, que olhava só o texto |

Esses scripts mudam o banco, não o Qdrant. Documento que já está numa coleção precisa ser regravado para a busca ver a mudança: na aba Vetorização, use o filtro "Já vetorizados", marque o documento, baixe o pacote, rode o comando abaixo e confirme na aba. Os pontos antigos do documento saem e os novos entram.

```bash
QDRANT_API_KEY=... python vetorizador/rodar_vetorizacao.py pacote_….zip --enviar --substituir
```

### Limitações conhecidas

- A regra dos 38% confunde fundo branco com gráfico. Os erros mais comuns são logo, QR code e capa de revista marcados como `grafico`.
- Figura que o Chandra acha na página sem que o YOLO tenha marcado a região é classificada pelo texto, como na regra antiga.
- Imagem sem dado (logo, capa de revista, retrato) entra na busca como figura. Não há filtro para ela.
- O vetor esparso lê só os primeiros 512 tokens do trecho. Em descrição longa, o fim fica de fora dele, mas continua inteiro no payload.
- A conferência de gráfico olha o caminho do recorte, não abre a imagem. Um recorte que sumiu do bucket passa.
- Em documento com edição manual, vale o recorte gravado na edição. O `gerar_figuras.py` corrige só o `page_blocks`, então um caminho antigo dentro da edição continua lá até alguém corrigir a página na tela Analisar.
- Só `grafico` é conferido. `foto` segue a regra antiga, sem conferência: estender a regra a ela muda outro tipo de conteúdo e precisa ser aprovado.
- O site e a GPU precisam rodar o mesmo código. Se a GPU rodar uma versão anterior a esta regra, o gráfico que o site apontou como recusado entra mesmo assim. O relatório do pacote continua avisando.
- A descrição do gráfico é a do Chandra, e a regra não mede a qualidade dela. O erro típico é acertar o valor e errar a estrutura (painel, série, eixo); ver [`docs/pesquisa-visao-graficos.md`](docs/pesquisa-visao-graficos.md).
- Gráfico só entra como parte de um documento extraído. Não há rota para enviar uma imagem de gráfico avulsa.

## Pai e filho, e o Redis

Vem ligado em toda coleção criada na aba Vetorização; quem não quiser troca para "não usar" no formulário. Não muda depois, e as coleções que já existem seguem como estão.

**Pai** é a seção do artigo. **Filho** é o trecho que vira ponto no Qdrant: ele é cortado dentro da seção e leva o `parentchunk_id` dela. A busca encontra pelo filho, que é curto e preciso, e quem responde lê o pai, que tem o contexto.

```
site monta o pacote ──► grava os PAIS no Redis ──► entrega o zip
                                                              │
GPU corta os FILHOS dentro de cada pai, com o parentchunk_id ◄┘ ──► Qdrant
                                                                       │
site confirma: todo parentchunk_id dos filhos existe no Redis ◄────────┘
```

| Regra | Onde |
|---|---|
| A seção começa num bloco com `rotulo` de título. Sem rótulo, vale a forma do bloco (numeração, caixa alta, nome conhecido). | `chunker._titulo_no_modo_pais` |
| Seção com menos de 400 caracteres se junta à vizinha. Com mais de 4.000, é dividida entre parágrafos (a última parte pode ir a 4.400). | `chunker._faixas_pais` |
| Cabeçalho, rodapé e número de página ficam fora do texto. | `chunker._ler` |
| Tabela e figura pertencem à seção onde aparecem e vão em listas próprias do pai. | `chunker.gerar_pais` |
| O pai é gravado antes de o pacote sair. Com o Redis fora do ar, não sai pacote. | `vetorizacao.montar_pacote` |
| O `parentchunk_id` sai do conteúdo. Corrigir o texto cria um pai novo e não mexe no que os filhos antigos usam. | `chunker.id_do_pai` |
| Pai sem nenhum filho é apagado na confirmação seguinte, depois de 7 dias. | `redis_rag.podar_pais` |

Nos 160 documentos extraídos até 11/12/2026 são 2.767 pais, com mediana de 2.267 caracteres, e ocupam 12 MB.

O mesmo Redis guarda uma **cópia das imagens** do bucket `images`: recortes de figura e gráfico, e páginas inteiras. A origem continua sendo o bucket. Se a memória passar do limite (`REDIS_MEMORIA`), saem as imagens menos usadas, nunca os pais, e a próxima leitura busca no bucket. Extração enviada pelo site atualiza as imagens sozinha; script que troca imagem pela sua máquina (`gerar_figuras.py`) pede `scripts/carregar_redis.py imagens` no servidor.

### Ler de fora (agente)

Na aba **Vetorização**, o bloco **4. API de recuperação** mostra os endereços, testa a API e monta a mensagem para enviar a quem vai recuperar, com o Python da busca pronto para a coleção escolhida. São dois endereços com a mesma chave:

| Endereço | O que faz | Cabeçalho |
|---|---|---|
| `/api/qdrant` | encontra os trechos. É o Qdrant com as mesmas rotas dele, só para consulta: o `qdrant-client` funciona apontado para cá | `api-key` |
| `/api/rag` | a partir do trecho, devolve a seção do artigo, as imagens, a página do PDF original e o artigo inteiro | `X-RAG-Token` |

Um admin gera ali a **chave de acesso**, uma por pessoa ou sistema, e revoga quando quiser. Ela só serve para leitura, aparece inteira uma única vez (o Redis guarda o sha256) e cada criação ou revogação fica no histórico.

A **chave do próprio Qdrant** é outra coisa: o servidor só tem uma, e ela grava e apaga em qualquer coleção. Só o notebook de vetorização precisa dela. Um admin a vê na mesma aba, no passo 3 (cada consulta fica no histórico); não a envie para quem só vai buscar.

```python
import requests
from qdrant_client import QdrantClient
SITE, H = "https://sb100extracao.optin.com.br", {"X-RAG-Token": chave}
qdrant = QdrantClient(url=f"{SITE}/api/qdrant", port=443, api_key=chave, check_compatibility=False)

# a busca híbrida completa, com os modelos, está na mensagem do bloco 4
filhos = [p.payload for p in qdrant.query_points(colecao, query=vetor, using="vetor_denso", limit=5).points]
ids  = list({f["parentchunk_id"] for f in filhos if f.get("parentchunk_id")})
pais = requests.post(f"{SITE}/api/rag/pais", headers=H, json={"ids": ids}).json()["pais"]

f = filhos[0]
pais[f["parentchunk_id"]]["texto"]        # a seção; também secao, paginas, tabelas, figuras, documento
figura = requests.get(f"{SITE}/api/rag/imagem/{f['figura']}", headers=H).content          # se tipo == "figura"
pagina = requests.get(f"{SITE}/api/rag/pagina/{f['pdf_id']}/{f['pagina_pdf']}", headers=H).content
pdf    = requests.get(f"{SITE}/api/rag/pdf/{f['pdf_id']}", params={"pagina": f["pagina_pdf"]}, headers=H).content
artigo = requests.get(f"{SITE}/api/rag/artigo/{f['pdf_id']}", headers=H).json()   # markdown, titulo, autores, figuras
```

`/pdf` devolve o arquivo que a curadoria aprovou, do bucket; com `pagina`, só aquela página, recortada na hora e com o texto selecionável. `/artigo` monta o markdown dos mesmos blocos que viraram trecho, com a edição manual por cima (`pdfs.markdown` guarda a extração original e não serve para isso).

As rotas de imagem devolvem só os bytes (JPEG ou PNG). O cabeçalho `X-Origem` diz se veio do `redis` ou do `bucket`.

Em `/api/qdrant` passam as rotas da lista `vetorizacao.LEITURA` (coleções, `query`, `search`, `scroll`, `count`, `facet` e pontos por id), com até 1.000 pontos por pedido. Qualquer outra responde 403. As coleções `sb100` e `sb100_clone`, gravadas pelos scripts de antes do site, não têm `pdf_id`, `figura` nem `parentchunk_id`: nelas a busca funciona, mas o trecho não leva à seção nem à imagem.

## Estrutura do repositório

```
api/                         API FastAPI (servidor sem GPU)
  main.py                    rotas de documentos, edição, auditoria, fila, curadoria e equipe
  banco.py                   as tabelas no MySQL, com os comandos que o código já usava (BANCO no .env)
  auth.py                    autenticação via Supabase Auth (cargos admin, curador, leitor, avaliador)
  curadoria.py               ponte com a API de curadoria da Squad 01
  extracao.py                lote para a GPU e conferência/gravação do zip de extração devolvido
  legendas.py                liga cada figura à legenda do autor, pela posição na página
  graficos.py                formatos de gráfico aceitos na vetorização e códigos de recusa
  figuras.py                 aba Figuras: lista, filtros e dataset (zip com CSV, JSONL e recortes)
  avaliacao_figuras.py       aba Análise de figuras: a equipe avalia a descrição de cada figura
  chunker.py                 fatiamento (1024 caracteres, 20% de sobreposição, tabela e figura inteiras)
  vetorizacao.py             coleções do Qdrant, pacote para a GPU, conferência/gravação dos vetores
  redis_rag.py               Redis: pais (seções dos artigos) e cópia rápida das imagens do bucket
  documentacao/              texto das abas APIs e Banco de dados (fora do git)
front/
  index.html                 site de inspeção (HTML + CSS + JS num arquivo só, sem build)
extractor/                   extração (precisa de GPU)
  colab_hibrido.ipynb        notebook do Colab, modo híbrido
  colab_chandra.ipynb        notebook do Colab, modo só Chandra
  colab_rotulos_yolo.ipynb   notebook do Colab: YOLO nas páginas já extraídas, para preencher o rótulo (sem chave)
  extrator_hibrido.py        extrator híbrido, para rodar fora do Colab
  extrator_chandra.py        extrator só Chandra, para rodar fora do Colab
  rotulos.py                 rótulo de layout de cada bloco (título, cabeçalho, rodapé...), comum aos dois extratores
  baixar_lote.py             baixa do Supabase um lote de PDFs ainda não extraídos
  hybrid_extractor.ipynb     versão original do extrator (board F04.018), mantida como referência
  testar_notebook.py         simula a execução dos notebooks célula a célula
  testar_rotulos.py          testa o rótulo de layout nos dois extratores, sem GPU
  README.md                  guia de extração no Colab
vetorizador/                 vetorização (precisa de GPU, ou CPU com AVX)
  vetorizador_lote.ipynb     notebook: recebe o pacote do site, devolve vetores_….zip
  rodar_vetorizacao.py       o mesmo, pela linha de comando
  embeddings.py              Qwen3-Embedding-0.6B (denso) e opensearch neural sparse (esparso)
  README.md                  guia da vetorização
scripts/                     operação do acervo e do banco
  acervo.py                  reconcilia curadoria, banco e storage
  registrar_pdf.py           registra um PDF aprovado ainda não extraído
  sync_metadados.py          sincroniza metadados da curadoria com o banco
  ingerir_extracao.py        envia uma extração ao banco e ao bucket, atualizando o documento
  gerar_figuras.py           gera os recortes de figura e os liga ao bloco
  associar_legendas.py       liga as figuras já extraídas à legenda do autor, pela posição na página
  reclassificar_figuras.py   corrige figuras marcadas como gráfico que são fotografia
  preencher_rotulos.py       põe o rótulo de layout (título, margem...) nos blocos extraídos antes de 11/12/2026
  testar_graficos.py         testa a entrada de gráficos na vetorização (sem rede)
  testar_pais.py             testa pai e filho e o Redis, do pacote às rotas (sem rede)
  testar_extracao.py         testa a gravação de uma extração que para no meio (sem rede)
  carregar_redis.py          carrega as imagens no Redis e confere os pais (roda no servidor)
  limpar_orfaos.py           lista as imagens do bucket que nada no banco cita (páginas, recortes e edições); --apagar remove
  testar_orfaos.py           testa o que o limpar_orfaos.py mantém e remove (sem rede)
  testar_documento_rag.py    testa as rotas do PDF original e do artigo inteiro (sem rede)
  testar_portas.py           tenta abrir todas as rotas sem login e com o cargo errado (sem rede)
  testar_abas_docs.py        confere se as abas APIs e Banco de dados batem com as rotas e o esquema (sem rede)
  testar_sessao.py           sessão do login, endereço de quem pede e gravação da edição (sem rede)
  testar_metadados.py        confere se o card de metadados da aba Extração lista os campos que vão ao Qdrant (sem rede)
  testar_banco.py            testa a camada do MySQL, quedas e a troca de banco (sem rede e sem banco)
  copiar_banco.py            copia as tabelas do Postgres para o MySQL, compara os dois e faz o caminho de volta
  checar_tudo.py             roda todas as conferências e devolve um veredito
  checar_rls.py, checar_deploy.py, testar_acesso.py, diag_supabase.py, inspect_schema.py
  criar_usuario.py           cria usuário no Supabase Auth pela linha de comando
mysql/                       as tabelas no MySQL (001_esquema.sql)
supabase/                    as mesmas tabelas no Postgres, em ordem (001 a 008, incluindo RLS)
deploy/                      Caddyfiles do HTTPS, imagem e usuários do MySQL, Supabase local e backup
docs/                        relatório técnico, deploy e notas de pesquisa
sb100.py                     extração e vetorização pela linha de comando, num servidor só com terminal
Dockerfile, docker-compose.yml
```

## Como rodar

Copie `.env.example` para `.env` e preencha. O `.env` nunca vai para o repositório.

### API e site (local)

```bash
pip install -r requirements.txt
uvicorn api.main:app --reload
# http://localhost:8000
```

### API e site (servidor, HTTPS)

```bash
cp .env.example .env    # e preencha, incluindo WORKER_TOKEN
docker compose up -d --build
```

Sobe três contêineres: `api` (FastAPI, usuário sem privilégio, com healthcheck), `redis` (pais e imagens, só na rede interna) e `caddy` (HTTPS). O passo a passo está em [`docs/deploy.md`](docs/deploy.md). Com `COMPOSE_PROFILES=supabase` no `.env`, sobe também o Supabase no próprio servidor (login e arquivos, sem porta publicada; [`docs/supabase-local.md`](docs/supabase-local.md)), e com o perfil `mysql`, o banco das tabelas ([`docs/mysql.md`](docs/mysql.md)).

### Extração (GPU)

No Colab, use `extractor/colab_hibrido.ipynb` ou `extractor/colab_chandra.ipynb` com ambiente de GPU. O guia célula a célula está em [`extractor/README.md`](extractor/README.md).

Em um servidor com GPU:

```bash
pip install -r requirements.txt -r extractor/requirements.txt
python extractor/baixar_lote.py --quantos 10
python extractor/extrator_hibrido.py      # ou extrator_chandra.py
python scripts/ingerir_extracao.py
python scripts/gerar_figuras.py --aplicar
```

Na primeira execução o Chandra OCR 2 baixa cerca de 10,6 GB de pesos.

### Vetorização (GPU)

Pela aba **Vetorização** do site: escolha a coleção, marque os documentos que ainda
não estão nela, baixe o pacote e o notebook `vetorizador_lote.ipynb` e rode na GPU.
O script grava direto no Qdrant (a chave é pedida na hora, nunca fica no pacote nem
no repositório); depois, na mesma aba, **Confirmar** registra no banco o que entrou.
Detalhes em [`vetorizador/README.md`](vetorizador/README.md).

```bash
pip install -r requirements-vetorizador.txt
QDRANT_API_KEY=... python vetorizador/rodar_vetorizacao.py pacote_….zip --enviar
```

### Servidor só com terminal (bash ou cmd)

`sb100.py` faz o caminho inteiro de cada aba com um comando, conversando com o
site pela API. Pede o e-mail, a senha e a chave do Qdrant na hora (sem mostrar
na tela) e entra de novo sozinho se o login vencer no meio de uma extração longa.

```bash
git clone --depth 1 --filter=blob:none --sparse https://github.com/CCDSB100/squad-2.git
cd squad-2 && git sparse-checkout set 2026/parser_rag_framework
cd 2026/parser_rag_framework
pip install -r extractor/requirements.txt -r requirements-vetorizador.txt

python sb100.py --site https://endereco-do-site extrair --quantos 10
python sb100.py --site https://endereco-do-site vetorizar --colecao sb100 --quantos 50
```

`extrair` baixa um lote de PDFs ainda não extraídos, roda o extrator e envia o
resultado; os documentos aparecem na Home como extraídos. `vetorizar` pega os
extraídos que faltam na coleção, grava os vetores direto no Qdrant e confirma no
site. Sem acesso ao Qdrant na máquina, `--via-site` manda o zip para o site gravar.
Opções: `python sb100.py extrair -h` e `python sb100.py vetorizar -h`. Se o envio de
uma extração falhar, `python sb100.py reenviar <extracao_….zip>` manda de novo. Numa
VM do GCP, o [guia](docs/guia-vm-gcp.md) instala tudo com um script.

## API

Todas as rotas exigem login ou chave, exceto `/api/health`, `/api/health/vivo` e as do próprio login (`login`, `renovar`, `sair` e `eu`). `python scripts/testar_portas.py` confere isso rota por rota. `/docs`, `/redoc` e `/openapi.json` ficam fechados, porque listam as rotas para quem não fez login. Para usar na sua máquina, suba a API com `API_DOCS=1`.

No site, só para admin, a aba **APIs** explica cada rota (o que faz, de onde vem o dado, o que mandar e quem pode usar) e a aba **Banco de dados** explica cada tabela e coluna. O texto das duas fica em `api/documentacao/`, uma pasta fora do git (o repositório é público) que é copiada à mão para o servidor. Quem entrega é `GET /api/documentacao/{aba}`, que exige o cargo admin. Ao criar uma rota ou uma coluna, atualize ali: `python scripts/testar_abas_docs.py` aponta o que faltar.

| Grupo | Rotas principais |
|---|---|
| Documentos | `GET /api/documents`, `GET /api/document/{id}`, `GET /api/document/{id}/pagina/{n}`, `GET /api/document/{id}/pdf` |
| Edição | `GET`, `PUT`, `DELETE /api/document/{id}/edicao` |
| Auditoria | `POST /api/log` (o autor vem do token, não do cliente), `GET /api/log` (só admin) |
| Extração | `POST /api/document/{id}/extrair`, `GET /api/fila`, `POST /api/worker/heartbeat`, `GET /api/worker` |
| Extração por pacote | `GET /api/extracao/lote`, `GET /api/extracao/notebook.ipynb`, `POST /api/extracao/conferir`, `POST /api/extracao/upload` |
| Vetorização | `GET`, `POST /api/vetorizacao/colecoes`, `GET /api/vetorizacao/documentos`, `POST /api/vetorizacao/pacote`, `GET /api/vetorizacao/notebook.ipynb`, `GET /api/vetorizacao/pendentes`, `POST /api/vetorizacao/confirmar`, `POST /api/vetorizacao/conferir`, `POST /api/vetorizacao/upload`, `GET /api/vetorizacao/capacidade`, `POST /api/vetorizacao/no-site`, `POST /api/vetorizacao/graficos`, `POST /api/vetorizacao/qdrant/chave` (só admin) |
| RAG | `GET`, `POST /api/qdrant/{rota do Qdrant}` (só consulta), `POST /api/rag/pais`, `GET /api/rag/pai/{id}`, `GET /api/rag/imagem/{caminho}`, `GET /api/rag/pagina/{pdf_id}/{n}`, `GET /api/rag/pdf/{pdf_id}?pagina=N`, `GET /api/rag/artigo/{pdf_id}`, `GET /api/rag/situacao`, `GET`, `POST /api/rag/chaves`, `DELETE /api/rag/chaves/{id}` (chaves: só admin) |
| Curadoria | `GET /api/curadoria/ultima`, `POST /api/curadoria/sincronizar` |
| Equipe | `POST /api/auth/login`, `GET`, `PATCH /api/auth/eu`, `GET`, `POST /api/equipe`, `PATCH`, `DELETE /api/equipe/{uid}` |
| Análise de figuras | `GET /api/avaliacao-figuras/fila`, `GET /api/avaliacao-figuras/figura`, `GET /api/avaliacao-figuras/pagina`, `GET /api/avaliacao-figuras/pdf`, `PUT /api/avaliacao-figuras/minha`, `GET /api/avaliacao-figuras/todas` (só admin) |

A fila e o heartbeat do worker são protegidos pelo cabeçalho `X-Worker-Token`. As de leitura do RAG (`/api/qdrant/*` e `/pais`, `/pai`, `/imagem`, `/pagina`) aceitam a chave de acesso no lugar do login, em `X-RAG-Token` ou `api-key`.

O cargo `avaliador` é para quem só avalia as descrições de figura: entra nas rotas da Análise de figuras (menos `/todas`), em `PATCH /api/auth/eu` e em `POST /api/log`. Todas as outras respondem 403, inclusive as que forem criadas depois (`auth.exigir_usuario` recusa esse cargo, a não ser que a rota passe `avaliador=True`). As avaliações ficam na tabela `figure_reviews` (migração 008) e continuam lá se o documento sair do acervo.

## Formato dos dados

`layout.json` é a fonte estruturada de cada documento. Cada página tem `blocos`, e cada bloco tem:

| Campo | Descrição |
|---|---|
| `tipo` | `texto` \| `tabela` \| `grafico` \| `foto` \| `formula` |
| `bbox` | `[x0,y0,x1,y1]` normalizado (0 a 1) |
| `md` | conteúdo do bloco (vai para o `document.md`) |
| `id` | identificador `pN-bM` |
| `tabela_html` / `tabela_json` | tabela estruturada (quando `tipo=tabela`) |
| `caption` / `fig` | legenda do autor, no idioma do artigo, e caminho do recorte no bucket `images` (quando `tipo=grafico`/`foto`) |
| `rotulo` | o que o leitor da página disse que o bloco é: `titulo`, `titulo_documento`, `cabecalho`, `rodape`, `margem`, `legenda`, `nota`, `lista`, `formula`, `sumario`, `referencias`, `texto`, `tabela`, `figura`... (ver `extractor/rotulos.py`). Ausente nas extrações anteriores a 11/12/2026 |
| `rotulo_origem` | quem rotulou e com que nome: `chandra:Section-Header`, `docling:section_header`, `yolo:title` |

No banco, `document.md` vai para `pdfs.markdown`, cada bloco vira uma linha de `page_blocks` e as imagens de página vão para o bucket `images`.

## Stack

- **Extração:** Python, com DocLayout-YOLO, Chandra OCR 2, Docling e PyMuPDF (GPU).
- **API:** FastAPI + Uvicorn, em Docker, atrás do Caddy (HTTPS).
- **Banco:** MySQL 8.4 para as tabelas ([`docs/mysql.md`](docs/mysql.md)). `BANCO=postgres` no `.env` as mantém no Postgres do Supabase.
- **Login e arquivos:** Supabase Auth e Storage, que só funcionam com Postgres, no próprio servidor ([`docs/supabase-local.md`](docs/supabase-local.md)).
- **Front:** HTML + CSS + JavaScript puro, sem framework e sem build.
- **Vetor:** Qdrant (collection `sb100`).
- **Pais e imagens do RAG:** Redis 7.4, no mesmo `docker compose` do site.

## Documentação

- [`docs/relatorio-tecnico.md`](docs/relatorio-tecnico.md): decisões técnicas da extração e por que foram tomadas.
- [`docs/pesquisa-visao-graficos.md`](docs/pesquisa-visao-graficos.md): levantamento sobre a qualidade de modelos de visão na leitura de gráficos científicos.
- [`docs/deploy.md`](docs/deploy.md): subir o site em HTTPS no servidor.
- [`docs/colab-extracao.md`](docs/colab-extracao.md): extrair um lote no Colab.
- [`docs/guia-vm-gcp.md`](docs/guia-vm-gcp.md): extrair e vetorizar numa VM com GPU do GCP, do zero.
- [`docs/infra-gcp.md`](docs/infra-gcp.md): o que a VM do GCP precisa (GPU, disco, imagem, rede) e a subida automática.
- [`docs/mysql.md`](docs/mysql.md): as tabelas no MySQL (cópia, troca, volta, backup e restauração).
- [`docs/supabase-local.md`](docs/supabase-local.md): tirar o Supabase da nuvem e rodar no servidor (cópia dos dados, troca, volta e backup).

## Status e próximos passos

Em uso interno pela equipe do SB100, com autenticação real (Supabase Auth), banco fechado para fora e trilha de auditoria.

- [x] Vetorização no Qdrant pela aba Vetorização (pacote para GPU e upload dos vetores).
- [ ] Vetorizar no próprio servidor: a CPU da VM não expõe AVX; depende de mudar o tipo de CPU da VM.
- [ ] Extrair o restante do acervo aprovado pela curadoria.
- [ ] Validar `supabase/001_base.sql` em um Postgres vazio (o esquema foi reconstruído por introspecção).
- [ ] Avaliar cache de imagens para o volume previsto (~1000 PDFs por semana, ~10 usuários simultâneos).
