# -*- coding: utf-8 -*-
"""Testa extractor/rotulos.py e as funções dos extratores que montam os blocos
(blocos_chandra dos dois, blocos_docling do híbrido), tiradas do arquivo real
pela árvore sintática e rodadas com Chandra, Docling, YOLO e PyMuPDF simulados.
Sem GPU e sem modelo; precisa de beautifulsoup4 e docling-core.

    python extractor/testar_rotulos.py
"""
import ast, sys, types
from pathlib import Path
EX = Path(__file__).resolve().parent
sys.path.insert(0, str(EX))
import rotulos as R
from bs4 import BeautifulSoup
from docling_core.types.doc import DocItemLabel, CoordOrigin

ok = 0
def confere(cond, msg):
    global ok
    assert cond, msg
    ok += 1

# ── 1. vocabulário ──
confere(R.rotular("chandra", "Section-Header") == {"rotulo": "titulo", "rotulo_origem": "chandra:Section-Header"}, "chandra título")
confere(R.rotular("chandra", "Page-Header")["rotulo"] == "cabecalho", "chandra cabeçalho")
confere(R.rotular("chandra", "Page-Footer")["rotulo"] == "rodape", "chandra rodapé")
confere(R.rotular("chandra", "Bibliography")["rotulo"] == "referencias", "chandra referências")
confere(R.rotular("chandra", "section-header")["rotulo"] == "titulo", "caixa diferente")
confere(R.rotular("chandra", "Blank-Page")["rotulo"] == "outro", "rótulo fora do mapa vira outro")
confere(R.rotular("chandra", None) == {} and R.rotular("chandra", "") == {}, "sem rótulo -> {}")
confere(R.rotular("docling", DocItemLabel.SECTION_HEADER) == {"rotulo": "titulo", "rotulo_origem": "docling:section_header"}, "docling título")
confere(R.rotular("docling", DocItemLabel.TITLE)["rotulo"] == "titulo_documento", "docling título do doc")
confere(R.rotular("docling", DocItemLabel.TEXT)["rotulo"] == "texto", "docling texto")
confere(R.rotular("docling", DocItemLabel.FORMULA)["rotulo"] == "formula", "docling fórmula")
confere(R.rotular("yolo", "title")["rotulo"] == "titulo" and R.rotular("yolo", "abandon")["rotulo"] == "margem", "yolo")
# todo DocItemLabel tem destino conhecido ou 'outro', nunca erro
for lb in DocItemLabel:
    confere(R.rotular("docling", lb)["rotulo"], f"docling {lb}")
CL = {0:'title',1:'plain_text',2:'abandon',3:'figure'}
regs = [{"classe_id": 0, "bbox": [0.1, 0.10, 0.9, 0.14]}, {"classe_id": 2, "bbox": [0.1, 0.95, 0.9, 0.99]}]
confere(R.pela_regiao_yolo([0.12, 0.105, 0.6, 0.135], regs, CL)["rotulo"] == "titulo", "pymupdf dentro de title")
confere(R.pela_regiao_yolo([0.12, 0.96, 0.3, 0.98], regs, CL)["rotulo"] == "margem", "pymupdf dentro de abandon")
confere(R.pela_regiao_yolo([0.1, 0.5, 0.9, 0.6], regs, CL) == {}, "fora de região -> sem rótulo")
confere(R.pela_regiao_yolo([0.1, 0.12, 0.9, 0.30], regs, CL) == {}, "menos de 50% dentro -> sem rótulo")
confere(R.eh_titulo({"rotulo": "titulo"}) is True and R.eh_titulo({"rotulo": "texto"}) is False and R.eh_titulo({}) is None, "eh_titulo")

# ── 2. funções reais dos extratores, com o modelo simulado ──
def funcoes(arquivo, nomes, consts=()):
    arv = ast.parse((EX / arquivo).read_text(encoding="utf-8"))
    corpo = [n for n in arv.body if (isinstance(n, ast.FunctionDef) and n.name in nomes)
             or (isinstance(n, ast.Assign) and any(getattr(t, "id", None) in consts for t in n.targets))]
    return compile(ast.Module(body=corpo, type_ignores=[]), arquivo, "exec")

RAW = """
<div data-bbox="100 80 900 110" data-label="Page-Header"><p>Revista X, v. 3</p></div>
<div data-bbox="100 120 900 150" data-label="Section-Header"><h2>2. Material e Métodos</h2></div>
<div data-bbox="100 160 900 400" data-label="Text"><p>O experimento foi conduzido em Cordeirópolis.</p></div>
<div data-bbox="100 410 900 600" data-label="Table"><table><tr><th>N</th><th>K</th></tr><tr><td>1</td><td>2</td></tr></table></div>
<div data-bbox="100 610 900 640" data-label="Caption"><p>Tabela 1. Doses.</p></div>
<div data-bbox="100 650 900 700"><p>Bloco sem data-label.</p></div>
<div data-bbox="100 950 900 980" data-label="Page-Footer"><p>123</p></div>
"""
for arquivo in ("extrator_chandra.py", "extrator_hibrido.py"):
    ns = {"BeautifulSoup": BeautifulSoup, "_rot": R, "LOTE_PAGINAS": 1,
          "_div_para_texto": lambda d: d.get_text(" ", strip=True),
          "bloco_tabela": lambda html, bbox: {"tipo": "tabela", "bbox": bbox, "md": "[tabela]", "tabela_html": html},
          "classificar_figura": lambda *a: "grafico", "_dentro": lambda *a, **k: False,
          "ordenar_regioes": lambda b: b, "_crop_hi": lambda im, bb: None,
          "chandra_md": lambda c: "Figura 1. Produção", "chandra_md_lote": lambda cs: ["x"] * len(cs),
          "limpar_figura": lambda m: m}
    exec(funcoes(arquivo, {"blocos_chandra"}, {"CLASSES_YOLO"}), ns)
    yolo_fig = [{"classe_id": 3, "tipo_rota": "figura", "bbox": [0.1, 0.71, 0.9, 0.94], "conf": 0.9}]
    bl = ns["blocos_chandra"](None, yolo_fig, raw_pronto=RAW)
    por_md = {b["md"]: b for b in bl}
    confere(por_md["2. Material e Métodos"]["rotulo"] == "titulo", f"{arquivo}: título")
    confere(por_md["2. Material e Métodos"]["tipo"] == "texto", f"{arquivo}: tipo continua texto")
    confere(por_md["Revista X, v. 3"]["rotulo"] == "cabecalho", f"{arquivo}: cabeçalho")
    confere(por_md["123"]["rotulo"] == "rodape", f"{arquivo}: rodapé")
    confere(por_md["Tabela 1. Doses."]["rotulo"] == "legenda", f"{arquivo}: legenda")
    confere(por_md["O experimento foi conduzido em Cordeirópolis."]["rotulo"] == "texto", f"{arquivo}: texto")
    confere("rotulo" not in por_md["Bloco sem data-label."], f"{arquivo}: sem data-label fica sem rótulo")
    tab = [b for b in bl if b["tipo"] == "tabela"][0]
    confere(tab["rotulo"] == "tabela" and tab["tabela_html"].startswith("<table"), f"{arquivo}: tabela mantém campos")
    fig = [b for b in bl if b.get("origem") == "chandra-figura"][0]
    confere(fig["rotulo"] == "figura" and fig["rotulo_origem"] == "yolo:figure", f"{arquivo}: figura do YOLO")
    print(f"{arquivo}: blocos_chandra ok ({len(bl)} blocos)")

# ── 3. Docling + rede de segurança do PyMuPDF (só no híbrido) ──
class Prov:  # bbox do Docling em pontos, origem no topo
    def __init__(s, l, t, r, b): s.bbox = types.SimpleNamespace(l=l, t=t, r=r, b=b, coord_origin=CoordOrigin.TOPLEFT)
class Item:
    def __init__(s, label, text, l, t, r, b): s.label, s.text, s.prov = label, text, [Prov(l, t, r, b)]
class Pagina:
    rect = types.SimpleNamespace(width=600.0, height=800.0)
    def get_text(s, modo):
        return [(60, 40, 540, 60, "Pesq. agropec. bras., Brasília, v.34, n.12, p.2203-2209, dez. 1999", 0, 0),
                (60, 300, 540, 330, "Parágrafo que o Docling deixou passar e que só o PyMuPDF achou, com bastante texto inédito para entrar.", 0, 0)]
ns = {"_rot": R, "DocItemLabel": DocItemLabel, "CoordOrigin": CoordOrigin, "TableItem": type("T", (), {}),
      "PictureItem": type("P", (), {}), "re": __import__("re"), "limpar_sup_sub": lambda t: t,
      "_crop_hi": lambda im, bb: None, "chandra_md": lambda c: "", "limpar_figura": lambda m: m,
      "classificar_figura": lambda *a: "foto", "ordenar_regioes": lambda b: b}
exec(funcoes("extrator_hibrido.py", {"blocos_docling", "_norm_bbox", "_shingles", "_novidade", "_canon", "para_llm"},
             {"CLASSES_YOLO", "_SHN", "_NOVO_MIN", "_SUP_INV", "_SUB_INV", "_RE_SUP", "_RE_SUB"}), ns)
itens = [Item(DocItemLabel.SECTION_HEADER, "Introdução", 60, 100, 300, 120),
         Item(DocItemLabel.TEXT, "A laranja é a principal fruta do estado.", 60, 130, 540, 200),
         Item(DocItemLabel.FORMULA, "x = a + b", 60, 210, 300, 230)]
regs = [{"classe_id": 2, "tipo_rota": None, "bbox": [0.09, 0.045, 0.91, 0.08], "conf": 0.8},
        {"classe_id": 1, "tipo_rota": None, "bbox": [0.09, 0.37, 0.91, 0.42], "conf": 0.8}]
bl = ns["blocos_docling"](None, 1, Pagina(), itens, regs, None)
por_md = {b["md"]: b for b in bl}
confere(por_md["Introdução"]["rotulo"] == "titulo" and por_md["Introdução"]["rotulo_origem"] == "docling:section_header", "docling: título")
confere(por_md["A laranja é a principal fruta do estado."]["rotulo"] == "texto", "docling: texto")
confere(por_md["x = a + b"]["tipo"] == "formula" and por_md["x = a + b"]["rotulo"] == "formula", "docling: fórmula")
cab = [b for b in bl if b["md"].startswith("Pesq. agropec")][0]
confere(cab["origem"] == "pymupdf" and cab["rotulo"] == "margem", "pymupdf: cabeçalho corrido pela região abandon do YOLO")
par = [b for b in bl if b["md"].startswith("Parágrafo que")][0]
confere(par["rotulo"] == "texto" and par["rotulo_origem"] == "yolo:plain_text", "pymupdf: parágrafo pela região plain_text")
print(f"extrator_hibrido.py: blocos_docling ok ({len(bl)} blocos)")
print(f"\n{ok} verificações passaram")
