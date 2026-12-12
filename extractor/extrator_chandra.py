# ── EXTRATOR SÓ-CHANDRA: DocLayout-YOLO + Chandra OCR 2 ────────────────────
# Toda página passa pelo Chandra, sem Docling. Ele lê a página renderizada, o
# que contorna PDF com fonte sem mapeamento — foi assim que o Boletim 100
# rodou. Para o caminho com Docling nas páginas de texto: extrator_hibrido.py
import os, re, gc, json, time, subprocess, sys
from pathlib import Path

subprocess.run([sys.executable,"-m","pip","install","-q",
    *['chandra-ocr[hf]','doclayout-yolo','PyMuPDF','beautifulsoup4','Pillow','pandas','huggingface_hub']],
    check=False)

# O cache de atencao cresce a cada token gerado e e' realocado inteiro; com lote
# grande a memoria fragmenta e a placa "quase estoura" a cada passo (avisos
# "memory allocation failed with OOM" em serie, e tudo fica lento). Segmentos
# expansiveis evitam a fragmentacao. Tem de valer antes de importar o torch.
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

import torch, fitz
from PIL import Image
from bs4 import BeautifulSoup
print("GPU:", torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU")

# Onde os arquivos da corrida ficam. O Colab garante /content; um servidor
# cloud, nao. Com SB100_DIR o mesmo comando roda nos dois, e o script deixa de
# saber onde esta'.
BASE_DIR   = Path(os.environ.get("SB100_DIR", "/content"))
PDFS_DIR   = BASE_DIR/'pdfs'
EXPORT_DIR = BASE_DIR/'export'
PDFS_DIR.mkdir(parents=True, exist_ok=True); EXPORT_DIR.mkdir(parents=True, exist_ok=True)

DPI_WEB, HIGH_DPI, MAX_LADO, YOLO_CONF = 150, 230, 1500, 0.40


# Lado maior da imagem entregue ao Chandra. Era 1800 fixo, o que encolhia uma A4
# renderizada a 230 DPI (~1900x2700) e comia justamente o detalhe fino: rotulo de
# eixo, expoente, indice de tabela. Numa L4 (22,5 GB) da' para subir. Custo: o
# numero de tokens de imagem cresce com a area, entao dobrar o lado quadruplica
# o tempo da pagina. 2200 e' um meio-termo medido em cima do Boletim.
CHANDRA_MAX_LADO = int(os.environ.get("CHANDRA_MAX_LADO", "2200"))

# Liberar a cache do torch a cada inferencia devolve a memoria ao driver e obriga
# a realocar na chamada seguinte. Em GPU apertada evita estouro; com VRAM sobrando
# e' so' custo. Ligue se aparecer out-of-memory.
LIMPAR_VRAM = os.environ.get("LIMPAR_VRAM", "0") == "1"

# Quantas paginas mandar ao Chandra numa chamada so', SOMANDO PDFs (o lote
# continua nos proximos PDFs da fila; ver "LOTE ENTRE PDFs"). 1 = comportamento
# de sempre. Acima disso a GPU processa varias em paralelo, o que ajuda quando uma
# sequencia sozinha nao satura a placa. Quanto ajuda depende do modelo e do
# tamanho da imagem: MEDIR num documento antes de confiar. Cada pagina em memoria
# custa ~15 MB, entao 8 paginas sao 120 MB dos 53 GB de RAM do sistema.
def _lote_automatico():
    """LOTE_PAGINAS=0 (ou "auto"): pela VRAM da placa. O modelo ocupa ~11 GB. Um
    lote de 11 paginas do mesmo PDF ficou em 22,4 GB numa A100, mas 32 paginas de
    PDFs diferentes encheram os 80 GB (21/11/2026): a memoria de todas cresce ate'
    a pagina mais longa do lote. Conta 4 GB por pagina.
    A100 80 GB -> 16, A100 40 GB -> 6, L4 -> 2."""
    try:
        gb = torch.cuda.get_device_properties(0).total_memory / 2**30
    except Exception:
        return 1, "sem GPU"
    return max(1, min(24, int((gb - 14) / 4))), f"GPU com {gb:.0f} GB"

_lote = (os.environ.get("LOTE_PAGINAS") or "1").strip().lower()
if _lote in ("0", "auto"):
    LOTE_PAGINAS, _motivo = _lote_automatico()
    print(f"LOTE_PAGINAS automatico: {LOTE_PAGINAS} ({_motivo})")
else:
    LOTE_PAGINAS = max(1, int(_lote))
MAX_PAGINAS = None
TEXTO_MIN_CHARS = 120

CLASSES_YOLO = {0:'title',1:'plain_text',2:'abandon',3:'figure',4:'figure_caption',
                5:'table',6:'table_caption',7:'table_footnote',8:'isolate_formula',9:'formula_caption'}
CLS_TEXTO = {0,1,4,6,9}
CLS_ROTA  = {3:'figura', 5:'tabela', 8:'formula'}

META = {}
_mp = BASE_DIR/'metadados_api.json'
if _mp.exists(): META = json.loads(_mp.read_text(encoding='utf-8'))
def meta_do(nome):
    a = META.get(nome, {}); g = lambda *ks: next((str(a[k]).strip() for k in ks if a.get(k)), "")
    return {"titulo":g("Título","Titulo","title"),"autores":g("Autor(es)"),"ano":g("Ano"),
            "periodico":g("Título do periódico","Editora"),"volume":g("Volume"),"doi":g("DOI") or "—",
            "categoria":g("CATEGORIA"),"tipo":g("Tipo de documento"),"palavras_chave":g("Palavras-chave")}

TARGETS = sorted(x.name for x in PDFS_DIR.glob('*.pdf'))
assert TARGETS, f"nenhum PDF em {PDFS_DIR}"
print("alvos:", TARGETS)


# ───── cell 2 ─────
from huggingface_hub import hf_hub_download
from doclayout_yolo import YOLOv10
yolo = YOLOv10(hf_hub_download(repo_id='juliozhao/DocLayout-YOLO-DocStructBench',
                               filename='doclayout_yolo_docstructbench_imgsz1024.pt'))
print("✅ YOLO")

# ───── cell 3 ─────


# ───── cell 4 ─────
from transformers import AutoModelForImageTextToText, AutoProcessor
from chandra.model.hf import generate_hf
from chandra.model.schema import BatchInputItem
from chandra.output import parse_markdown
_dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
print("🔄 Chandra..."); t0=time.time()
chandra = AutoModelForImageTextToText.from_pretrained('datalab-to/chandra-ocr-2', dtype=_dtype, device_map='auto')
chandra.eval(); chandra.processor = AutoProcessor.from_pretrained('datalab-to/chandra-ocr-2')
chandra.processor.tokenizer.padding_side='left'
chandra.generation_config.max_new_tokens=4096
chandra.generation_config.do_sample=False
chandra.generation_config.repetition_penalty=1.10   # config que te deu o melhor Chandra
chandra.generation_config.no_repeat_ngram_size=0
print(f"✅ Chandra {time.time()-t0:.0f}s")
# O Chandra 2 tem camadas de atencao linear; sem estes pacotes o transformers usa
# a versao de referencia em PyTorch, correta mas bem mais lenta (os avisos
# "falling back to its reference PyTorch implementation"). Diz na tela o que vale.
try:
    import fla  # noqa: F401
    print("⚡ kernels rapidos (flash-linear-attention): ativos")
except Exception as _e:
    print(f"🐢 kernels rapidos (flash-linear-attention): nao ({type(_e).__name__}); "
          "no notebook, KERNELS_RAPIDOS = True instala")

# ───── cell 5 ─────
META = {}
_mp = BASE_DIR/'metadados_api.json'
if _mp.exists(): META = json.loads(_mp.read_text(encoding='utf-8'))
def meta_do(nome):
    a = META.get(nome, {}); g = lambda *ks: next((str(a[k]).strip() for k in ks if a.get(k)), "")
    return {"titulo":g("Título","Titulo","title"),"autores":g("Autor(es)"),"ano":g("Ano"),
            "periodico":g("Título do periódico","Editora"),"volume":g("Volume"),"doi":g("DOI") or "—",
            "categoria":g("CATEGORIA"),"tipo":g("Tipo de documento"),"palavras_chave":g("Palavras-chave")}
print("meta ok:", len(META))

# ───── cell 6 ─────
# ── render + crop ──
def render_paginas(page):
    esc = HIGH_DPI/72.0
    pix = page.get_pixmap(matrix=fitz.Matrix(esc,esc))
    im_hi = Image.frombytes('RGB',[pix.width,pix.height],pix.samples); del pix
    im_web = im_hi; w,h = im_hi.size
    if max(w,h) > MAX_LADO:
        s = MAX_LADO/max(w,h); im_web = im_hi.resize((int(w*s),int(h*s)))
    return im_hi, im_web, im_web.size

def _crop_hi(im_hi, bbox, m=14):
    W,H = im_hi.size; x0,y0,x1,y1 = bbox
    return im_hi.crop((max(0,int(x0*W)-m), max(0,int(y0*H)-m), min(W,int(x1*W)+m), min(H,int(y1*H)+m)))

# ── Chandra ──
def _anti_rep(t, lim=4):
    out, ant, rep = [], None, 0
    for l in (t or '').splitlines():
        if l.strip() and l == ant:
            rep += 1
            if rep >= lim: continue
        else: rep, ant = 0, l
        out.append(l)
    return "\n".join(out)

def chandra_md(pil):
    res = generate_hf([BatchInputItem(image=pil.convert('RGB'), prompt_type='ocr_layout')], chandra)[0]
    raw = getattr(res,'raw','') or getattr(res,'markdown','') or ''
    try: md_ = parse_markdown(raw)
    except Exception: md_ = raw
    if LIMPAR_VRAM: torch.cuda.empty_cache()
    return _anti_rep(md_ or '')

def _fracao_branca(pil):
    """Quanto da figura e' fundo claro. Grafico e diagrama vivem sobre branco;
    fotografia e' tom continuo e quase nao tem branco puro."""
    im = pil.convert('RGB').copy(); im.thumbnail((260, 260))
    px = list(im.getdata())
    if not px: return 1.0
    return sum(1 for r, g, b in px if r > 235 and g > 235 and b > 235) / len(px)

def classificar_figura(md_txt, pil=None):
    """Decide entre grafico e foto.

    A regra antiga olhava so' o texto que o Chandra devolveu, e tinha um vies
    grosso: `n_num >= 8 and n_alpha >= 15` marcava GRAFICO, e qualquer descricao
    com oito digitos passa nisso. Micrografia, gel de eletroforese, foto de
    pomar e ate' retrato de autor entravam como grafico. Numa amostra de 102
    figuras, 2 estavam como foto quando o correto eram 14.

    Com o recorte em maos a decisao e' quase trivial: fundo branco separa os dois
    casos. O texto so' e' consultado quando a imagem nao veio.
    """
    if pil is not None:
        return 'foto' if _fracao_branca(pil) < 0.38 else 'grafico'

    txt = md_txt or ''
    n_num = len(re.findall(r'\d', txt)); n_alpha = len(re.findall(r'[A-Za-zÀ-ÿ]', txt))
    kw = ('eixo','axis','fig','regress','dose','kg','ha','ph','cm','mg','%')
    tem = any(any(k in t for k in kw) for t in re.findall(r'\w+', txt.lower()))
    if n_alpha < 8 and n_num < 4: return 'foto'
    if n_num >= 8 and (tem or n_alpha >= 15): return 'grafico'
    return 'grafico' if n_num >= n_alpha*0.30 else 'foto'

def limpar_figura(mdk):
    """MD de figura p/ vetor: remove ![](img) fantasma, $ vazios/soltos e tabelas DUPLICADAS,
    preservando reações (LaTeX), descrição e a tabela de dados. Robusto p/ figuras compostas
    (diagramas de reação + gráfico). A descrição PT vem da LEGENDA (associada em exportar_pdf)."""
    if not mdk: return ""
    t = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', mdk)          # remove ![alt](img)
    t = _tab_html.texto_legivel(t)                        # LaTeX ($..$, <math>, <sup>) -> texto; $ $ vazios saem
    _seen = set()
    def _dedup(m):
        k = re.sub(r'\s+', '', m.group())
        if k in _seen: return ''
        _seen.add(k); return m.group()
    t = re.sub(r'<table.*?</table>', _dedup, t, flags=re.S)   # tabelas duplicadas -> 1
    t = re.sub(r'[ \t]{2,}', ' ', t)
    t = re.sub(r'\n{3,}', '\n\n', t).strip()
    return t

# ── YOLO ──
def detectar_regioes(img_path, w, h, conf=YOLO_CONF):
    det = yolo.predict(str(img_path), imgsz=1024, conf=conf, verbose=False)
    boxes = det[0].boxes; out = []
    if boxes is None or len(boxes)==0: return out
    cls=boxes.cls.cpu().numpy().astype(int); xyxy=boxes.xyxy.cpu().numpy(); cfs=boxes.conf.cpu().numpy()
    for c,(x0,y0,x1,y1),cf in zip(cls,xyxy,cfs):
        out.append({'classe_id':int(c),'tipo_rota':CLS_ROTA.get(int(c)),
                    'bbox':[float(x0)/w,float(y0)/h,float(x1)/w,float(y1)/h],'conf':float(cf)})
    return out

def tem_duas_colunas(regs, folga=0.02, larg_max=0.55, sobrep=0.5):
    """Ha' par de blocos ESTREITOS lado a lado na mesma faixa vertical?

    So' isso caracteriza duas colunas. Sem esta checagem, uma folha de rosto
    centralizada (Boletim 100 p6) era fatiada em duas: os blocos tem largura ~0.61,
    logo abaixo do full_thr, e o centro deles cai perto de 0.5 — metade ia para o
    balde da esquerda, metade para o da direita, e o texto saia embaralhado
    ('O Conteudo do Texto' antes de '1. Adubacao', 'Tiragem' antes de 'A reproducao').

    Exige bloco estreito (< larg_max) e sobreposicao vertical real (>= sobrep da
    altura do menor), senao numero de pagina ao lado do cabecalho ja' contaria como
    coluna. Medido no corpus: 169 paginas Chandra com duas colunas, 128 com uma."""
    bs = [r['bbox'] for r in regs if r.get('bbox') and (r['bbox'][2]-r['bbox'][0]) < larg_max]
    for i, A in enumerate(bs):
        for B in bs[i+1:]:
            ov = min(A[3], B[3]) - max(A[1], B[1])
            menor = min(A[3]-A[1], B[3]-B[1])
            if menor > 0 and ov/menor >= sobrep and (A[2] < B[0]+folga or B[2] < A[0]+folga):
                return True
    return False

def ordenar_regioes(regs, x_split=0.5, full_thr=0.62):
    cx=lambda r:(r['bbox'][0]+r['bbox'][2])/2; wd=lambda r:r['bbox'][2]-r['bbox'][0]
    regs=sorted(regs,key=lambda r:(round(r['bbox'][1],3),cx(r)))
    if not tem_duas_colunas(regs):
        return regs                        # coluna unica: a ordem de leitura e' o topo->base
    ordem,esq,dirr=[],[],[]
    def flush():
        ordem.extend(sorted(esq,key=lambda r:r['bbox'][1])); ordem.extend(sorted(dirr,key=lambda r:r['bbox'][1]))
        esq.clear(); dirr.clear()
    for r in regs:
        if wd(r)>=full_thr: flush(); ordem.append(r)
        elif cx(r)<x_split: esq.append(r)
        else: dirr.append(r)
    flush(); return ordem

# ── tabela: html -> heads/regs -> texto/resumo ──
# A conversão mora em extractor/tabela_html.py, a mesma do extrator híbrido e do
# scripts/refazer_tabelas.py. A versão que ficava aqui usava a 1ª linha como
# cabeçalho e cortava toda célula além dela: com cabeçalho mesclado, 61% das
# tabelas do acervo perderam células no Markdown (o HTML guardado estava inteiro).
sys.path.insert(0, str(Path(globals().get("__file__") or "extractor/extrator_chandra.py").resolve().parent))
import tabela_html as _tab_html
import rotulos as _rot           # rótulo de layout de cada bloco (título, cabeçalho...)

def _regs_de_html(html): return _tab_html.regs_de_html(html)

def tabela_resumo(titulo, heads, regs): return _tab_html.resumo(titulo, heads, regs)

def _md_table(heads, regs): return _tab_html.md_tabela(heads, regs)

def bloco_tabela(html, bbox):
    heads, regs = _regs_de_html(html)
    res = tabela_resumo("", heads, regs) if heads else ""
    tbl = _md_table(heads, regs)
    # MD p/ vetor: resumo em linguagem natural (âncora semântica) + tabela markdown (LLM-friendly)
    md = "\n\n".join(x for x in [res, tbl] if x) or "[tabela]"
    return {'tipo':'tabela','bbox':[round(v,4) for v in bbox],
            'md':md,
            'tabela_colunas':heads,'tabela_html':html,'tabela_json':regs,'tabela_resumo':res}

_SUP={'0':'⁰','1':'¹','2':'²','3':'³','4':'⁴','5':'⁵','6':'⁶','7':'⁷','8':'⁸','9':'⁹','+':'⁺','-':'⁻','(':'⁽',')':'⁾','n':'ⁿ','i':'ⁱ'}
_SUB={'0':'₀','1':'₁','2':'₂','3':'₃','4':'₄','5':'₅','6':'₆','7':'₇','8':'₈','9':'₉','+':'₊','-':'₋','(':'₍',')':'₎'}
def _conv(s, mapa): return ''.join(mapa.get(c,c) for c in s)
_FORMQ=[('(NH4)2SO4','(NH₄)₂SO₄'),('(NH₄)2SO4','(NH₄)₂SO₄'),('K2SO4','K₂SO₄'),('H2SO4','H₂SO₄'),
        ('CaCl2','CaCl₂'),('P2O5','P₂O₅'),('K2O','K₂O'),('CaCO3','CaCO₃'),('KNO3','KNO₃'),
        ('NaNO3','NaNO₃'),('NH4','NH₄'),('NO3','NO₃'),('NO2','NO₂'),('SO4','SO₄'),('PO4','PO₄'),
        ('H2O','H₂O'),('CO2','CO₂')]
def formatar_ciencia(t):
    """Isótopos, unidades com expoente e fórmulas químicas ASCII -> unicode (para páginas Docling)."""
    if not t: return t
    t=re.sub(r'\b15\s?N(?![a-zç])','¹⁵N',t); t=re.sub(r'\b13\s?C(?![a-zç])','¹³C',t)
    t=re.sub(r'\b14\s?N(?![a-zç])','¹⁴N',t); t=re.sub(r'\b18\s?O(?![a-zç])','¹⁸O',t)
    t=re.sub(r'\b(kg|ha|g|mg|µg|L|mL|dm|cm|mol|m|t)\s?-([123])\b', lambda m:m.group(1)+_conv('-'+m.group(2),_SUP), t)
    for a,b in _FORMQ: t=t.replace(a,b)
    t=re.sub(r'\)(\d)([A-Z])', lambda m:')'+_conv(m.group(1),_SUB)+m.group(2), t)
    return t

def limpar_sup_sub(t):
    t = re.sub(r'<sup>(.*?)</sup>', lambda m: _conv(m.group(1), _SUP), t or '', flags=re.I|re.S)
    t = re.sub(r'<sub>(.*?)</sub>', lambda m: _conv(m.group(1), _SUB), t, flags=re.I|re.S)
    return formatar_ciencia(t)
# ── monta blocos de uma página roteada pro CHANDRA (usa data-bbox do RAW do Chandra) ──
def chandra_raw_lote(pils):
    """Varias paginas numa chamada. Devolve [(raw, tamanho), ...] na mesma ordem."""
    ims = []
    for pil in pils:
        im = pil.convert('RGB')
        if max(im.size) > CHANDRA_MAX_LADO:
            e = CHANDRA_MAX_LADO/max(im.size)
            im = im.resize((int(im.size[0]*e), int(im.size[1]*e)), Image.LANCZOS)
        ims.append(im)
    itens = [BatchInputItem(image=im, prompt_type='ocr_layout') for im in ims]
    res = generate_hf(itens, chandra)
    if LIMPAR_VRAM: torch.cuda.empty_cache()
    return [((getattr(r, 'raw', '') or ''), im.size) for r, im in zip(res, ims)]


def chandra_md_lote(pils):
    """chandra_md de varios recortes numa chamada so' (as figuras de uma pagina)."""
    try:
        res = generate_hf([BatchInputItem(image=p.convert('RGB'), prompt_type='ocr_layout') for p in pils], chandra)
    except torch.cuda.OutOfMemoryError:
        torch.cuda.empty_cache()
        return [chandra_md(p) for p in pils]
    fora = []
    for r in res:
        raw = getattr(r,'raw','') or getattr(r,'markdown','') or ''
        try: md_ = parse_markdown(raw)
        except Exception: md_ = raw
        fora.append(_anti_rep(md_ or ''))
    if LIMPAR_VRAM: torch.cuda.empty_cache()
    return fora


def chandra_raw(pil):
    """Roda o Chandra e devolve o RAW (com <div data-bbox data-label>) + tamanho da imagem enviada."""
    im = pil.convert('RGB')
    if max(im.size) > CHANDRA_MAX_LADO:
        s = CHANDRA_MAX_LADO/max(im.size)
        im = im.resize((int(im.size[0]*s), int(im.size[1]*s)), Image.LANCZOS)
    res = generate_hf([BatchInputItem(image=im, prompt_type='ocr_layout')], chandra)[0]
    raw = getattr(res, 'raw', '') or ''
    if LIMPAR_VRAM: torch.cuda.empty_cache()
    return raw, im.size

def _div_para_texto(div):
    inner = div.decode_contents()
    inner = limpar_sup_sub(inner)                       # <sup>/<sub> -> unicode (+ química)
    soup = BeautifulSoup(inner, 'html.parser')
    # LaTeX que o Chandra marca com <math>: vira texto ("mmolc dm⁻³", "P ≤ 0.05"); fórmula
    # com fração/raiz fica entre $...$. Antes a marca sumia no get_text e o código ficava
    # solto na frase ("\text{ mmol}_c"). smooth() cola o texto no vizinho: "(P ≤ 0.05)".
    for m in soup.find_all('math'):
        m.replace_with(_tab_html.latex_para_texto(m.get_text('')))
    soup.smooth()
    return soup.get_text(' ', strip=True)

def blocos_chandra(im_hi, regioes=None, raw_pronto=None):
    """Cada <div data-bbox data-label> do Chandra vira um bloco. AUTO-CALIBRA a bbox.
    O YOLO (regioes) manda na classe tabela-vs-figura: onde o YOLO diz FIGURA, o Chandra
    NÃO transforma em tabela — o recorte vai pela rota de figura (Chandra define subclasse)."""
    raw = raw_pronto if raw_pronto is not None else chandra_raw(im_hi)[0]
    divs = [d for d in BeautifulSoup(raw, 'html.parser').find_all('div') if d.get('data-bbox')]
    coords = []
    for d in divs:
        try:
            v = [float(x) for x in d['data-bbox'].split()][:4]
            coords.append(v if len(v) == 4 else None)
        except Exception:
            coords.append(None)
    # O Chandra devolve o data-bbox em 0-1000 normalizado — medido contra a
    # geometria real do PDF nas pags. 6 e 7 do Boletim 100:
    #     /1000            x 0.166..0.830  y 0.116..0.832   <- bate
    #     verdade (PDF)    x 0.171..0.834  y 0.121..0.833
    # A versao anterior chutava a escala somando min+max, supondo o conteudo
    # centralizado na pagina (margem de cima = margem de baixo). Quando a pagina
    # tem muito espaco vazio embaixo — folha de rosto, fim de capitulo — a
    # suposicao quebra e o erro CRESCE conforme desce a pagina: a caixa do topo
    # fica certa e as de baixo saem deslocadas quase uma linha (y ia a 0.878
    # onde o texto acaba em 0.833).
    MX = MY = 1000.0
    figs = [r['bbox'] for r in (regioes or []) if r.get('tipo_rota') == 'figura']  # YOLO manda em figura
    blocos = []
    for d, v in zip(divs, coords):
        if not v:
            continue
        bbox = [round(min(1, min(v[0],v[2])/MX), 4), round(min(1, min(v[1],v[3])/MY), 4),
                round(min(1, max(v[0],v[2])/MX), 4), round(min(1, max(v[1],v[3])/MY), 4)]
        if figs and _dentro(bbox, figs, frac=0.45):
            continue                                   # YOLO diz FIGURA -> não vira tabela/texto aqui
        label = d.get('data-label') or 'Text'
        # o rótulo do Chandra fica no bloco (Section-Header, Page-Header...): ver rotulos.py
        rot = _rot.rotular('chandra', d.get('data-label'))
        tab = d.find('table')
        if tab is not None or 'Table' in label:
            blocos.append({**bloco_tabela(str(tab) if tab is not None else '', bbox), **rot})
        elif 'Picture' in label or 'Figure' in label:
            desc = _div_para_texto(d)
            blocos.append({'tipo': (classificar_figura(desc) if desc else 'foto'), 'bbox': bbox, 'md': desc, **rot})
        else:
            md = _div_para_texto(d)
            if md.strip():
                blocos.append({'tipo': 'texto', 'bbox': bbox, 'md': md, 'origem': 'chandra', **rot})
    # FIGURAS pelo YOLO: recorte + Chandra OCR do crop (captura equação DENTRO do gráfico) + subclasse
    # Com LOTE_PAGINAS > 1 as figuras da pagina vao ao Chandra numa chamada so'
    figs_reg = [r for r in (regioes or []) if r.get('tipo_rota') == 'figura']
    recortes = [_crop_hi(im_hi, r['bbox']) for r in figs_reg]
    mds = (chandra_md_lote(recortes) if LOTE_PAGINAS > 1 and len(recortes) > 1
           else [chandra_md(c) for c in recortes])
    for r, recorte, mdk in zip(figs_reg, recortes, mds):
        blocos.append({'tipo': classificar_figura(mdk, recorte), 'bbox': [round(v,4) for v in r['bbox']],
                       'md': limpar_figura(mdk), 'conf': round(r.get('conf', 0), 3),
                       'origem': 'chandra-figura', **_rot.rotular('yolo', CLASSES_YOLO.get(r['classe_id']))})
    # aqui a ordenacao geometrica CONTINUA: o Chandra nao garante ordem de leitura
    blocos = ordenar_regioes(blocos)
    return blocos

def _fracao_coberta(reg, bb):
    """Fração da área da REGIÃO do YOLO que o bloco cobre (0 a 1)."""
    ix0,iy0 = max(reg[0],bb[0]), max(reg[1],bb[1])
    ix1,iy1 = min(reg[2],bb[2]), min(reg[3],bb[3])
    inter = max(0,ix1-ix0)*max(0,iy1-iy0)
    area = max(1e-9,(reg[2]-reg[0])*(reg[3]-reg[1]))
    return inter/area

def auditar_cobertura(regioes, blocos, fpage=None):
    """Mede quanto de cada região de texto do YOLO foi coberto pelos blocos extraídos.

    O YOLO detecta TODAS as regiões (inclusive title/plain_text, que o roteamento
    ignora). Comparando com as bboxes dos blocos dá para saber o que o Docling pulou
    — sem alterar a extração. Guarda também o texto da região descoberta, para
    inspeção posterior."""
    bbs = [b['bbox'] for b in blocos if b.get('bbox')]
    regs = []
    for r in regioes:
        if r.get('classe_id') not in CLS_TEXTO:
            continue
        cob = max((_fracao_coberta(r['bbox'], bb) for bb in bbs), default=0.0)
        item = {'classe': CLASSES_YOLO.get(r['classe_id'], '?'),
                'bbox': [round(v,4) for v in r['bbox']],
                'conf': round(r.get('conf',0),3),
                'coberta': round(cob,3)}
        if cob < 0.30 and fpage is not None:          # provavelmente pulada -> guarda o texto
            try:
                pw, ph = fpage.rect.width, fpage.rect.height
                rect = fitz.Rect(r['bbox'][0]*pw, r['bbox'][1]*ph, r['bbox'][2]*pw, r['bbox'][3]*ph)
                item['texto_na_regiao'] = (fpage.get_text('text', clip=rect) or '').strip()[:400]
            except Exception:
                pass
        regs.append(item)
    n = len(regs)
    cobertas = sum(1 for r in regs if r['coberta'] >= 0.30)
    return {'regioes_texto': n, 'cobertas': cobertas,
            'cobertura': round(cobertas/n, 3) if n else 1.0, 'regioes': regs}

# ── página SEM tabela: Docling (ordem) + rede de segurança PyMuPDF + figura Chandra ──
_SHN = 20          # tamanho do trecho comparado
_NOVO_MIN = 40     # caracteres inéditos contíguos para o bloco valer a pena

def _dentro(bn, regs, frac=0.5):
    a=max(1e-9,(bn[2]-bn[0])*(bn[3]-bn[1]))
    for r in regs:
        ix0,iy0=max(bn[0],r[0]),max(bn[1],r[1]); ix1,iy1=min(bn[2],r[2]),min(bn[3],r[3])
        if max(0,ix1-ix0)*max(0,iy1-iy0)/a>=frac: return True
    return False
# ── MD p/ o vetor (document.md): super/subscritos unicode -> LaTeX (LOSSLESS, LLM-friendly) ──
_SUP_INV = {'⁰':'0','¹':'1','²':'2','³':'3','⁴':'4','⁵':'5','⁶':'6','⁷':'7','⁸':'8','⁹':'9','⁺':'+','⁻':'-','⁽':'(','⁾':')','ⁿ':'n','ⁱ':'i'}
_SUB_INV = {'₀':'0','₁':'1','₂':'2','₃':'3','₄':'4','₅':'5','₆':'6','₇':'7','₈':'8','₉':'9','₊':'+','₋':'-','₍':'(','₎':')'}
_RE_SUP = re.compile('[' + re.escape(''.join(_SUP_INV)) + ']+')
_RE_SUB = re.compile('[' + re.escape(''.join(_SUB_INV)) + ']+')
def para_llm(t):
    """MD p/ vetor: converte super/subscritos unicode -> LaTeX. LOSSLESS — preserva isótopos,
    expoentes e índices químicos numa forma que o LLM lê sem ambiguidade e nada se perde:
    ¹⁵N -> ^{15}N ; kg⁻¹ -> kg^{-1} ; (NH₄)₂SO₄ -> (NH_{4})_{2}SO_{4} ; x² -> x^{2}.
    O Legível mantém o unicode; isto é exclusivo do document.md (vetor)."""
    if not t: return t
    t = _RE_SUP.sub(lambda m: '^{' + ''.join(_SUP_INV[c] for c in m.group()) + '}', t)
    t = _RE_SUB.sub(lambda m: '_{' + ''.join(_SUB_INV[c] for c in m.group()) + '}', t)
    return t

print("✅ Funções prontas.")

# ───── cell 7 ─────

# -- quanto da GPU esta' realmente sendo usada -------------------------------
# Memoria ocupada nao diz nada sobre isso: o modelo pode estar a 95% de calculo
# com a memoria parada. E' a utilizacao que decide se aumentar a batelada rende.
import threading


class _Medidor:
    """Amostra a utilizacao da GPU numa thread, a cada 2 s."""

    def __init__(self):
        self.amostras = []
        self._parar = threading.Event()
        self._t = None

    def _laco(self):
        while not self._parar.wait(2.0):
            try:
                self.amostras.append(torch.cuda.utilization())
            except Exception:
                pass

    def comecar(self):
        try:
            torch.cuda.reset_peak_memory_stats()
        except Exception:
            pass
        self.amostras.clear()
        self._parar.clear()
        self._t = threading.Thread(target=self._laco, daemon=True)
        self._t.start()

    def parar(self):
        self._parar.set()
        if self._t:
            self._t.join(timeout=3)
        try:
            pico = torch.cuda.max_memory_allocated() / 2**30
            total = torch.cuda.get_device_properties(0).total_memory / 2**30
        except Exception:
            return "medicao indisponivel"
        if not self.amostras:
            return f"pico de VRAM {pico:.1f} GB de {total:.1f} GB"
        media = sum(self.amostras) / len(self.amostras)
        if media >= 85:
            veredito = "placa saturada; subir LOTE_PAGINAS rende pouco"
        elif media >= 60:
            veredito = "alguma folga; LOTE_PAGINAS=2 pode ajudar"
        else:
            veredito = "muita folga de calculo; teste LOTE_PAGINAS=4"
        return (f"GPU {media:.0f}% media, {max(self.amostras)}% pico | "
                f"VRAM {pico:.1f} de {total:.1f} GB | {veredito}")


_medidor = _Medidor()

def slugify(n): return re.sub(r'[^a-z0-9]+','-',Path(n).stem.lower()).strip('-')[:60]

# ═══ LOTE ENTRE PDFs ═══
# O LOTE_PAGINAS valia dentro de um PDF so': num acervo de artigos de ~10
# paginas, pedir 50 dava ~10 por chamada e a GPU ficava ociosa. Agora o lote
# continua nas paginas dos proximos PDFs da fila; o resultado de cada pagina fica
# guardado ate' a vez do PDF dela, e o resto do processamento segue igual.
_RAWS = {}      # (nome, pagina) -> raw do Chandra
_IMGS = {}      # (nome, pagina) -> render_paginas() ja' feito, para nao renderizar 2x
_FDOCS = {}

def _fdoc(nome):
    if nome not in _FDOCS:
        _FDOCS[nome] = fitz.open(str(PDFS_DIR/nome))
    return _FDOCS[nome]

def _esquecer(nome):
    """Solta o que sobrou de um PDF (terminou ou deu erro)."""
    for k in [k for k in _RAWS if k[0] == nome]: _RAWS.pop(k, None)
    for k in [k for k in _IMGS if k[0] == nome]: _IMGS.pop(k, None)
    d = _FDOCS.pop(nome, None)
    if d is not None: d.close()

def _fila_de_paginas(nome, pno):
    """(nome, pagina) a partir desta, na ordem em que o laco vai pedir: o resto
    deste PDF e depois os proximos ainda nao extraidos."""
    i = TARGETS.index(nome)
    for k, n in enumerate(TARGETS[i:]):
        if k and (EXPORT_DIR/slugify(n)/'layout.json').exists():
            continue
        try:
            N = len(_fdoc(n))
        except Exception:
            continue                     # PDF que nao abre falha na vez dele, nao aqui
        lim = N if MAX_PAGINAS is None else min(N, MAX_PAGINAS)
        for q in range(pno if k == 0 else 1, lim + 1):
            yield n, q

def _chandra_seguro(ims):
    """Chama o lote; sem memoria, divide ao meio e tenta de novo. O tamanho que
    coube vira o LOTE_PAGINAS do resto da rodada, para nao estourar de novo."""
    global LOTE_PAGINAS
    try:
        return [rw for rw, _ in chandra_raw_lote(ims)]
    except torch.cuda.OutOfMemoryError:
        torch.cuda.empty_cache()
        if len(ims) == 1:
            raise
        m = len(ims) // 2
        LOTE_PAGINAS = max(1, min(LOTE_PAGINAS, m))
        print(f"    ⚠️  sem memoria para {len(ims)} paginas de uma vez; dividindo em {m} + {len(ims)-m} "
              f"(LOTE_PAGINAS={LOTE_PAGINAS} daqui em diante)")
        return _chandra_seguro(ims[:m]) + _chandra_seguro(ims[m:])

def _preparar_lote(nome, pno):
    global LOTE_PAGINAS
    chaves = []
    for ch in _fila_de_paginas(nome, pno):
        if ch not in _RAWS:
            chaves.append(ch)
        if len(chaves) >= LOTE_PAGINAS:
            break
    ims, validas = [], []
    for n, q in chaves:
        try:
            r = _IMGS.get((n, q)) or render_paginas(_fdoc(n)[q-1])
        except Exception:
            if (n, q) == (nome, pno): raise
            continue
        _IMGS[(n, q)] = r; ims.append(r[0]); validas.append((n, q))
    t0 = time.time()
    # a chamada leva minutos e so' imprime no fim: avisa antes, para nao parecer travado
    print(f"    ⏳ Chandra: {len(ims)} paginas de {len({n for n, _ in validas})} PDF(s) numa chamada "
          f"(as paginas aparecem quando ela terminar)…", flush=True)
    try:
        raws = _chandra_seguro(ims)
    except Exception as e:
        # o resto da rodada segue uma pagina por vez (o caminho de sempre), e um
        # erro que se repita aparece no PDF da pagina, como antes
        print(f"    ⚠️  lote de {len(ims)} paginas falhou ({str(e)[:120]}); "
              "o resto da rodada vai uma pagina por vez")
        LOTE_PAGINAS = 1
        torch.cuda.empty_cache()
        return
    for ch, rw in zip(validas, raws): _RAWS[ch] = rw
    dt = time.time() - t0
    print(f"    ⚡ Chandra: {len(ims)} paginas de {len({n for n, _ in validas})} PDF(s) numa chamada, "
          f"{dt:.0f}s ({dt/max(1, len(ims)):.1f} s/pagina)")

def exportar_pdf(nome):
    _t0=time.time(); _medidor.comecar()
    pdf=PDFS_DIR/nome; slug=slugify(nome); out=EXPORT_DIR/slug; (out/'pages').mkdir(parents=True,exist_ok=True)
    print()
    print(f"=== {nome} -> {slug}/")

    fdoc=fitz.open(str(pdf)); N=len(fdoc); lim=N if MAX_PAGINAS is None else min(N,MAX_PAGINAS)
    paginas=[]
    # Com LOTE_PAGINAS > 1 o raw de um grupo de paginas (deste PDF e dos
    # seguintes) e' pedido de uma vez; o laco abaixo so' consome o resultado.
    # Com 1, e' uma chamada por pagina.
    for pi in range(lim):
        pno=pi+1; fpage=fdoc[pi]
        if LOTE_PAGINAS > 1 and (nome, pno) not in _RAWS:
            _preparar_lote(nome, pno)
        im_hi,im_web,(w,h)=_IMGS.pop((nome, pno), None) or render_paginas(fpage)
        im_web.save(out/f'pages/p{pno:03d}.jpg', quality=85)
        img_path=out/f'pages/p{pno:03d}.jpg'
        # camada de texto selecionável (limiar) -> decide se a página é orgânica ou escaneada
        texto_cru = fpage.get_text('text') or ''
        tem_texto = len(texto_cru.strip()) >= TEXTO_MIN_CHARS
        regioes=detectar_regioes(img_path, w, h)
        tem_tabela = any(r['tipo_rota']=='tabela' for r in regioes)
        blocos = blocos_chandra(im_hi, regioes, _RAWS.pop((nome, pno), None))
        rota = 'chandra'; tipo_pg = 'escaneada' if not tem_texto else 'organica'
        for j,b in enumerate(blocos): b['id']=f'p{pno}-b{j}'
        # salva recortes de figuras/gráficos p/ recuperação posterior na busca
        for b in blocos:
            if b['tipo'] in ('grafico','foto') and b.get('bbox'):
                (out/'figures').mkdir(exist_ok=True)
                _crop_hi(im_hi, b['bbox']).save(out/'figures'/f"{b['id']}.jpg", quality=85)
                b['fig']=f"figures/{b['id']}.jpg"
        # associa a LEGENDA do artigo (PT, dos autores) ao gráfico/figura mais próximo
        for j,b in enumerate(blocos):
            if b['tipo'] in ('grafico','foto'):
                for k in (j+1, j-1):
                    ok = (0<=k<len(blocos) and blocos[k]['tipo']=='texto'
                          and re.match(r'\s*(figura|fig\.)\s*\d', blocos[k].get('md','') or '', re.I))
                    if ok:
                        cap=blocos[k]['md']; b['caption']=cap
                        b['md']=(cap+"\n\n"+(b['md'] or '')).strip(); break
        _aud = auditar_cobertura(regioes, blocos, fpage)     # só mede, não altera os blocos
        paginas.append({'n':pno,'img':f'pages/p{pno:03d}.jpg','w':w,'h':h,'tipo':tipo_pg,
            'rota':rota,'texto_cru':texto_cru,'auditoria':_aud,
            'chars':sum(len(b.get('md','')) for b in blocos),
            'counts':{'tabelas':sum(1 for b in blocos if b['tipo']=='tabela'),
                      'figuras':sum(1 for b in blocos if b['tipo'] in ('grafico','foto')),
                      'formulas':sum(1 for b in blocos if b['tipo']=='formula')},
            'blocos':blocos})
        c=paginas[-1]['counts']
        print(f"    p{pno:03d} [{rota:<7}|{tipo_pg[:4]}] blocos={len(blocos)} tab={c['tabelas']} "
              f"fig={c['figuras']} | YOLO texto={_aud['regioes_texto']:2d} "
              f"cobertas={_aud['cobertas']:2d} ({_aud['cobertura']:.0%})")
        gc.collect(); torch.cuda.empty_cache()
    fdoc.close()
    resumo={'organicas':sum(1 for p in paginas if p['tipo']=='organica'),
            'escaneadas':sum(1 for p in paginas if p['tipo']=='escaneada'),
            'tabelas':sum(p['counts']['tabelas'] for p in paginas),
            'figuras':sum(p['counts']['figuras'] for p in paginas),
            'formulas':sum(p['counts']['formulas'] for p in paginas)}
    layout={'arquivo':nome,'slug':slug,'n_paginas':N,'processadas':lim,'meta':meta_do(nome),'resumo':resumo,'tempo_s':round(time.time()-_t0,1),'paginas':paginas}
    (out/'layout.json').write_text(json.dumps(layout,ensure_ascii=False,indent=2),encoding='utf-8')
    titulo=layout['meta'].get('titulo') or Path(nome).stem
    linhas=[f"# {titulo}",""]
    for p in paginas:
        linhas.append(f"\n---\n\n## Página {p['n']} ({p['rota']})\n")
        for b in p['blocos']: linhas.append(para_llm(b['md'])); linhas.append("")   # ASCII p/ o LLM/vetor
    (out/'document.md').write_text("\n".join(linhas),encoding='utf-8')
    print(f"  ✅ {slug} | resumo={resumo}")
    print("     " + _medidor.parar())
    return layout

# ═══ LOOP RETOMÁVEL ═══
# Pula PDF que já tem layout.json; grava index.json a cada item; 1 erro não derruba a rodada.
IDX_PATH = EXPORT_DIR/'index.json'
INDEX = json.loads(IDX_PATH.read_text(encoding='utf-8')) if IDX_PATH.exists() else []
feitos = {e['slug'] for e in INDEX}

def _entrada(lay, nome):
    return {'slug':lay['slug'],'arquivo':nome,'n_paginas':lay['n_paginas'],
            'meta':lay['meta'],'resumo':lay['resumo']}

erros=[]; novos=0; pulados=0
for i, nome in enumerate(TARGETS, 1):
    slug = slugify(nome); lay_path = EXPORT_DIR/slug/'layout.json'
    if lay_path.exists():                                  # já extraído -> pula (retomável)
        if slug not in feitos:
            try:
                INDEX.append(_entrada(json.loads(lay_path.read_text(encoding='utf-8')), nome))
                feitos.add(slug)
            except Exception as e:
                print(f"    ⚠️  layout.json ilegível em {slug}: {e}")
        pulados += 1
        print(f"[{i}/{len(TARGETS)}] ⏭️  {slug} (já extraído)")
        continue
    try:
        print(f"[{i}/{len(TARGETS)}] ▶️  {nome}")
        lay = exportar_pdf(nome)
        INDEX.append(_entrada(lay, nome)); feitos.add(slug); novos += 1
        IDX_PATH.write_text(json.dumps(INDEX,ensure_ascii=False,indent=2),encoding='utf-8')  # incremental
    except Exception as e:
        erros.append({'arquivo':nome,'erro':repr(e)})
        print(f"    ❌ ERRO em {nome}: {e}")
        (EXPORT_DIR/'erros.json').write_text(json.dumps(erros,ensure_ascii=False,indent=2),encoding='utf-8')
    finally:
        _esquecer(nome)
        gc.collect(); torch.cuda.empty_cache()

IDX_PATH.write_text(json.dumps(INDEX,ensure_ascii=False,indent=2),encoding='utf-8')
print(f"\n🎉 Rodada concluída em {EXPORT_DIR}")
print(f"   novos={novos} | pulados={pulados} | erros={len(erros)} | total no índice={len(INDEX)}")
if erros:
    print("   ⚠️  Falhas (veja erros.json) — rode a célula de novo para tentar só elas:")
    for e in erros: print("    -", e['arquivo'])

# ───── cell 8 ─────
if not INDEX:
    sys.exit(1)  # nada extraído: os erros já foram listados acima
slug=INDEX[0]['slug']
lay=json.loads((EXPORT_DIR/slug/'layout.json').read_text(encoding='utf-8'))
print("Rota por página:", {p['n']:p['rota'] for p in lay['paginas']})
p1=lay['paginas'][0]
print("p1 tem título no topo?", any('nitrogen' in b['md'].lower() or 'acúmulo' in b['md'].lower() for b in p1['blocos'][:3]))
for p in lay['paginas']:
    for b in p['blocos']:
        if b['tipo']=='tabela':
            print(f"tabela p{p['n']} {b['id']}: colunas={b.get('tabela_colunas')[:6]}... linhas={len(b.get('tabela_json',[]))}")
            break

# ───── cell 9 ─────
import shutil
shutil.make_archive(str(BASE_DIR/'export_zip'),'zip',EXPORT_DIR)
print(f"pacote em {BASE_DIR}/export_zip.zip")
try:
    from google.colab import files; files.download(str(BASE_DIR/'export_zip.zip'))
except Exception as e: print("baixe manual:", e)