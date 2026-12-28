# Extrair PDFs com o Chandra OCR 2

Guia do [`colab_chandra.ipynb`](colab_chandra.ipynb): toda página passa pelo
Chandra, sem Docling.

Para o caminho com Docling nas páginas de texto, use
[`colab_hibrido.ipynb`](colab_hibrido.ipynb). A escolha entre os dois está no
fim deste arquivo.

## Antes de começar

1. **Suba o notebook no Colab.** Arquivo → Fazer upload de notebook, e escolha
   `extractor/colab_chandra.ipynb`. Funciona em qualquer conta Google: o
   `git clone` puxa de um repositório público.
2. **Escolha GPU.** Ambiente de execução → Alterar tipo de ambiente → GPU.
   Sem isso a célula 1 avisa e nada mais funciona.
3. **Tenha o `.env` à mão.** Está em `SB100/squad-2/.env`. A célula 1 vai pedir
   esse arquivo; nenhuma chave é digitada, e ele fica só na sessão.

## As sete células

| | o que faz | quanto leva |
|---|---|---|
| 1 | clona o repositório, instala e recebe o `.env` | ~1 min |
| 2 | mostra a fila; não baixa nada | segundos |
| 3 | baixa `QUANTOS` PDFs ainda não extraídos | segundos |
| 4 | **extrai** | ~17 s por página |
| 5 | manda ao Supabase e gera os recortes de figura (ou pule e use o upload do site) | ~1 min |
| 6 | confere o acervo | segundos |
| 7 | baixa um zip da corrida (opcional) | — |

Na primeira execução da célula 4 o Colab baixa o modelo do Chandra, que tem
**10,6 GB**. São uns 45 s de download mais 46 s de carga. Nas execuções
seguintes da mesma sessão isso não se repete.

## Os controles da célula 4

```python
CHANDRA_MAX_LADO = 2200
LOTE_PAGINAS = 1
```

**`CHANDRA_MAX_LADO`** é o lado maior da imagem entregue ao modelo. Era 1800
fixo, o que encolhia uma A4 renderizada a 230 DPI e comia justamente o detalhe
fino: rótulo de eixo, expoente, índice de tabela. O custo cresce com a área, então
dobrar o lado quadruplica o tempo da página.

**`LOTE_PAGINAS`** é quantas páginas vão numa chamada. Medição real de
26/08/2026, numa L4:

```
GPU 51% media, 100% pico | VRAM 9.7 de 22.0 GB
```

Metade da placa ociosa e 12 GB de VRAM sobrando. **Vale testar `LOTE_PAGINAS = 4`**
e comparar o tempo com o mesmo documento. Se piorar ou estourar memória, volte
para 1.

Desde 21/11/2026 o lote **soma PDFs**: continua nas páginas dos próximos PDFs da
fila, em vez de parar no fim de cada um (com artigos de ~10 páginas, pedir 50
dava ~10). As figuras de cada página também vão numa chamada só. A cada chamada
sai `⚡ Chandra: N paginas de K PDF(s) ... s/pagina`, o número para comparar.
Cada página no lote ocupa ~1 GB de VRAM (medido numa A100: 11 páginas, 22,4 GB
com o modelo). `LOTE_PAGINAS = 0` (o padrão dos notebooks) escolhe pela VRAM,
contando 4 GB por página: 16 na A100 80 GB, 6 na A100 40 GB, 2 na L4 (com 32 numa A100 80 GB a memória encheu: a de cada página cresce até a mais longa do lote). Se faltar memória, o lote
é dividido ao meio sozinho e o tamanho que coube vale para o resto da rodada. O
resultado é o mesmo de uma página por vez (conferido com Chandra e YOLO
simulados, em `layout.json`).

## Ritmo

Medido em 213 páginas do pipeline híbrido: **16,9 s por página**. O modo
só-Chandra tende a ser mais lento, porque roda o modelo de visão em toda página
em vez de 79% delas.

Comece com `QUANTOS = 2` ou `3` e confira o resultado no site antes de subir para
10. Descobrir um problema de formato com 3 documentos é bem melhor que com 10.

## Se a sessão cair

Nada do que já subiu se perde. A seleção é por `extracted = false`, então reabra
o notebook, rode a célula 1 e a 3 traz só o que falta.

O que se perde é a extração **em andamento** no momento da queda, e o download do
modelo, que precisa acontecer de novo.

## Erros conhecidos

**`getcwd: cannot access parent directories`** — o `%cd` de uma execução anterior
deixou o shell numa pasta que a célula 1 apagou. Ambiente de execução →
Reiniciar sessão.

**`o .env enviado nao tem SUPABASE_URL`** — arquivo errado. O certo é o da pasta
`squad-2`, não o de outro projeto.

**`não existe no banco. Registre antes com acervo.py`** — o documento não está
registrado. Rode `python scripts/acervo.py` na sua máquina para ver o que
diverge da curadoria.

**`sem página no bucket, pulando`**, no `gerar_figuras.py` — o documento está
marcado como extraído mas não tem imagens de página. Sobra de alguma corrida
interrompida; re-extrair resolve.

## Pelo site, sem chave do banco (recomendado)

O computador com GPU, seja o Colab ou um servidor na nuvem, **não precisa do
`.env`**. Tudo passa pela aba **Extração** do site:

```
site --lote_....zip--> GPU --rodar_lote.py--> cada documento, ao terminar --> site --> banco
```

1. **Baixe um lote** na aba Extração. Escolha quantos documentos; os pedidos pelo
   botão Analisar vêm primeiro, depois os menores. O zip leva os PDFs, os
   metadados da curadoria e um `lote.json` com o id de cada documento no banco.
2. **Baixe o notebook** [`extrator_lote.ipynb`](extrator_lote.ipynb) pelo mesmo
   painel e abra no Colab (com GPU) ou no Jupyter do servidor. Sem Jupyter:

   ```bash
   python extractor/rodar_lote.py lote_....zip
   ```

   Com `--hibrido` usa o Docling nas páginas de texto.
3. **Rode.** Cada documento vai ao site sozinho assim que termina (envio
   direto, abaixo): aparece uma linha `📤 no site: <slug>` e ele já está na
   Home como extraído, enquanto o resto do lote segue.
4. **Só se algum não foi**, sai um `extracao_....zip` com ele. Envie esse zip
   no painel. O site confere antes de gravar, do mesmo jeito que no envio direto:

| situação | o que acontece |
|---|---|
| novo | é gravado e aparece na Home como extraído |
| já extraído | pulado; só regrava se você marcar a opção, com confirmação |
| fora do acervo | recusado |
| inválido | recusado; falta `layout.json` ou `document.md` |

O resultado **casa pelo id do `lote.json`**, não pelo nome do arquivo. O extrator
reescreve o nome (tira o traço final), e foi assim que um documento se perdeu na
rodada de 26/08. Testado em 23/10 justamente com ele: casou e gravou.

Só `.zip` é aceito, e o conteúdo é conferido além da extensão: PDF renomeado para
`.zip` é recusado, e zip com caminho `../` também. Limite de 600 MB por pacote.
Só `admin` e `curador` veem o painel.

Cada lote extrai na sua própria pasta (`lote_<id>/`). **Se a sessão cair**, o
que já terminou não se perde: cada documento foi para o site assim que acabou.
Rode de novo com o mesmo zip, mesmo numa sessão nova do Colab: antes de
começar, o `rodar_lote.py` pergunta ao site (`POST /api/extracao/direto/situacao`)
quais documentos do lote já estão gravados, e esses nem voltam para a GPU. Só o
documento que estava no meio quando caiu é extraído de novo, do começo.

### Envio direto, documento a documento

O zip de um lote inteiro passa fácil dos 100 MB que o Cloudflare aceita num
envio (o de 05/12, com 15 artigos, deu 101,8 MB). Por isso o `rodar_lote.py`
não espera o lote acabar:

1. O `lote.json` vem com o endereço do site e um **ticket** assinado por ele.
   O ticket vale 72 horas e só para os documentos daquele lote, e só enquanto
   não foram extraídos. Não é chave do banco: o notebook continua sem nenhuma.
2. Quando o extrator termina um documento, o `rodar_lote.py` pede ao site URLs
   assinadas (`POST /api/extracao/direto/urls`) e sobe as páginas e os recortes
   de figura **direto no bucket `images` do Supabase**, um arquivo por pedido.
   Com o Supabase no servidor, essas URLs saem com o endereço do site, que só
   repassa ao Storage (`api/armazenamento.py`); para o notebook, nada muda.
3. Ao site vai só o texto (`POST /api/extracao/direto/concluir`, um zip com
   `layout.json` e `document.md`). O site confere que toda página chegou ao
   bucket e grava como no upload.

Se o ticket venceu, o site não responde ou um documento é recusado, ele fica
para o `extracao_....zip` do fim, que leva só o que não foi. `--sem-envio`
(ou `ENVIAR_DIRETO = False` no notebook) desliga o envio e gera o zip inteiro.
Zip acima de 100 MB: `python extractor/dividir_extracao.py <zip>` divide em
partes de até 90 MB, cada documento inteiro numa parte.

### O caminho antigo, com `.env`

O [`colab_chandra.ipynb`](colab_chandra.ipynb) baixa os PDFs direto do Supabase e
grava direto no banco na célula 5. Precisa das chaves. A gravação é a mesma do
upload (`api/extracao.py`), com a mesma checagem de duplicata.

**Com o Supabase no servidor ([`docs/supabase-local.md`](../docs/supabase-local.md)),
este caminho, o `colab_hibrido.ipynb` e o `baixar_lote.py` deixam de funcionar:**
o banco não fica mais exposto fora do servidor. Use o `extrator_lote.ipynb`,
que só fala com o site.

## O que acontece com o resultado

O Colab não guarda nada: a pasta `/content` morre com a sessão. O que importa vai
para o Supabase na célula 5:

| o extrator gera | vai para |
|---|---|
| `document.md` | coluna `pdfs.markdown` |
| `layout.json` | uma linha por bloco em `page_blocks` |
| `pages/*.jpg` | bucket `images`, em `<slug>/pages/` |
| `figures/*.jpg` | bucket `images`, em `<slug>/figuras/` (recorte de 230 DPI, para a busca por imagem); figura sem recorte é cortada do PDF pelo `gerar_figuras` |

Por isso o resultado aparece no site sem você copiar arquivo nenhum, tanto no
local quanto no servidor: os dois leem o mesmo banco.

**Não troque o `ingerir_extracao.py` pelo `ingest_supabase.py`.** O segundo é de
quando o banco começava vazio: ele apaga a linha de `pdfs` e recria, e o cascade
da chave estrangeira levaria junto os metadados vindos da curadoria, que o Colab
não tem de onde repor.

## Chandra ou híbrido

|  | `colab_chandra.ipynb` | `colab_hibrido.ipynb` |
|---|---|---|
| páginas de texto sem tabela | Chandra lê a imagem | Docling lê a camada de texto |
| demais páginas | Chandra | Chandra |
| instala | YOLO + Chandra | YOLO + Chandra + Docling |
| PDF com fonte quebrada | contorna | herda o problema |
| velocidade | mais lento | mais rápido |
| risco | alucinação do modelo de visão | Docling às vezes derruba parágrafo |

O Boletim 100 rodou inteiro no modo só-Chandra, e foi essa a saída aprovada.

### O layout do Docling no híbrido: Heron ou RT-DocLayout

Por dentro, o Docling usa um modelo de layout para separar título, texto,
legenda, rodapé e figura antes de montar o texto. O padrão dele é o **Heron**
(RT-DETRv2 da IBM). Desde 02/12/2026 dá para trocar pelo **RT-DocLayout**
([arXiv 2606.23344](https://arxiv.org/abs/2606.23344), PaddlePaddle/Baidu),
que no PaddleOCR se chama **PP-DocLayoutV3**: 33 M de parâmetros, Apache-2.0,
pesos oficiais em `PaddlePaddle/PP-DocLayoutV3_safetensors` (revisão fixa em
[`layout_rt_doclayout.py`](layout_rt_doclayout.py)).

| onde | como escolher |
|---|---|
| `extrator_lote.ipynb` (o do site) | `DOCLING_LAYOUT = "rt-doclayout"` na célula de extrair |
| `rodar_lote.py` | `--layout rt-doclayout` (já liga o `--hibrido`) |
| `sb100-extrair` na VM | `--layout rt-doclayout` |
| `colab_hibrido.ipynb` | `DOCLING_LAYOUT = "rt-doclayout"` |
| qualquer um | variável de ambiente `DOCLING_LAYOUT` |

Só muda o modelo de layout do Docling. A rota de cada página (Docling ou
Chandra) continua com o YOLO, e figuras e tabelas continuam indo ao Chandra. O
`layout.json` registra qual foi usado (`docling_layout`), e o site grava isso na
coluna `pipeline` do documento.

O Docling converte os rótulos do modelo pelo nome, e o PP-DocLayoutV3 usa nomes
próprios (`paragraph_title`, `doc_title`, `figure_title`, `image`...). O módulo
traduz cada um para a classe equivalente do Docling; `chart` e `seal` viram
figura, porque o pós-processamento do Docling não conhece `chart`.

Comparado com o Heron no mesmo PDF (CPU, sem OCR, com estrutura de tabela), em
02/12/2026: no Boaretto (2019), 6 páginas, o RT-DocLayout tirou 6% mais texto
(17.930 contra 16.941 caracteres) e achou mais figuras e legendas nas páginas 4
e 6; no *Bacillus licheniformis*, 4 páginas, o texto foi o mesmo e mudaram
alguns títulos e notas de rodapé, com acertos e erros dos dois lados. É pouco
para escolher um padrão: rodar o mesmo lote com os dois é o experimento.

Rodar o **mesmo documento nos dois** e comparar é o experimento que responde a
tarefa de investigação de extratores do projeto.

## Fora do Colab

Os mesmos scripts rodam num servidor com GPU. A única diferença é a pasta de
trabalho, que no Colab é `/content`:

```bash
export SB100_DIR=/dados/sb100
git clone --depth 1 --filter=blob:none --sparse https://github.com/CCDSB100/squad-2.git
cd squad-2 && git sparse-checkout set 2026/parser_rag_framework
cd 2026/parser_rag_framework && cp /caminho/do/.env .env
pip install -r requirements.txt
python extractor/baixar_lote.py --quantos 10
python extractor/extrator_chandra.py
python scripts/ingerir_extracao.py
python scripts/gerar_figuras.py --aplicar
```

A célula que pede o `.env` é a única coisa que não existe fora do Colab; lá o
arquivo vai por `scp`.
