# -*- coding: utf-8 -*-
"""Tabela em HTML (a que o Chandra devolve) -> cabeçalho + linhas -> Markdown,
sem perder célula.

A conversão antiga usava a 1ª linha do HTML como cabeçalho e escrevia só as
colunas que existiam nela. Com cabeçalho mesclado (`colspan`), a 1ª linha tem
menos células que as linhas de dados, e tudo o que passava dessa largura sumia
do Markdown: em 02/12/2026, 403 das 663 tabelas do acervo (61%) tinham perdido
células assim, embora o HTML guardado no banco estivesse completo.

Aqui o HTML vira uma grade: `colspan` e `rowspan` são expandidos, as linhas de
cabeçalho (só `<th>`) viram nomes compostos ("N foliar (g kg-1) / < 23") e toda
linha de dados sai com a largura cheia. Usado pelos dois extratores e pelo
scripts/refazer_tabelas.py, que conserta o que já está no banco: os três têm de
produzir exatamente o mesmo texto.
"""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

# ── LaTeX e sub/sobrescrito -> texto ──
# O Chandra escreve unidade e símbolo dentro da célula como LaTeX (<math>\text{g kg}^{-1}</math>,
# <math>\pm 0.9</math>) ou como <sup>/<sub>. Antes o texto saía cru ("N foliar (\text{g kg}^{-1})")
# ou colado ("kg ha-1", "Ca2+"). Agora segue o padrão dos blocos de texto do site: sobrescrito e
# subscrito em unicode ("g kg⁻¹", "Ca²⁺", "P₂O₅"), que o para_llm dos extratores passa a "^{-1}"
# no Markdown do documento. O que não tem caractere unicode fica como "^{...}" / "_{...}"
# ("mmol_{c}", "C^{0,620}"): nada se perde. Fórmula de verdade (fração, raiz, somatório) fica em
# LaTeX entre $...$, que o LLM lê e o front desenha.
_SOBE = dict(zip("0123456789+-−()ni", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁽⁾ⁿⁱ"))
_DESCE = dict(zip("0123456789+-−()", "₀₁₂₃₄₅₆₇₈₉₊₋₋₍₎"))
_SIMBOLOS = {
    "pm": "±", "mp": "∓", "times": "×", "cdot": "·", "div": "÷", "circ": "°", "degree": "°",
    "textdegree": "°", "mu": "µ", "alpha": "α", "beta": "β", "gamma": "γ", "Gamma": "Γ",
    "delta": "δ", "Delta": "Δ", "epsilon": "ε", "varepsilon": "ε", "zeta": "ζ", "eta": "η",
    "theta": "θ", "kappa": "κ", "lambda": "λ", "Lambda": "Λ", "nu": "ν", "xi": "ξ", "pi": "π",
    "rho": "ρ", "sigma": "σ", "Sigma": "Σ", "tau": "τ", "phi": "φ", "varphi": "φ", "Phi": "Φ",
    "chi": "χ", "psi": "ψ", "omega": "ω", "Omega": "Ω", "leq": "≤", "le": "≤", "geq": "≥",
    "ge": "≥", "neq": "≠", "ne": "≠", "approx": "≈", "sim": "~", "equiv": "≡", "propto": "∝",
    "infty": "∞", "rightarrow": "→", "to": "→", "leftarrow": "←", "Rightarrow": "⇒",
    "leftrightarrow": "↔", "uparrow": "↑", "downarrow": "↓", "dagger": "†", "ddagger": "‡",
    "prime": "′", "ldots": "…", "cdots": "…", "dots": "…", "bullet": "•", "ast": "*", "star": "*",
    "partial": "∂", "nabla": "∇", "sum": "Σ", "prod": "Π", "int": "∫", "ell": "ℓ", "AA": "Å",
    "permil": "‰", "textperthousand": "‰", "S": "§", "checkmark": "✓",
    "ln": "ln", "log": "log", "exp": "exp", "max": "max", "min": "min", "sin": "sin", "cos": "cos",
    "lim": "lim", "quad": " ", "qquad": " ",
    # setas de reação e marcadores de legenda de gráfico (■ ▲ ○ ...)
    "longrightarrow": "→", "longleftarrow": "←", "Longrightarrow": "⇒", "Leftarrow": "⇐",
    "Leftrightarrow": "⇔", "rightleftharpoons": "⇌", "leftrightharpoons": "⇋", "mapsto": "↦",
    "square": "□", "Box": "□", "blacksquare": "■", "triangle": "△", "blacktriangle": "▲",
    "triangledown": "▽", "blacktriangledown": "▼", "diamond": "◇", "Diamond": "◇",
    "lozenge": "◊", "blacklozenge": "◆", "bigcirc": "○",
    "gg": "≫", "ll": "≪", "in": "∈", "notin": "∉", "oplus": "⊕", "otimes": "⊗", "perp": "⊥",
    "mid": "|", "vert": "|", "angle": "∠", "simeq": "≃", "cong": "≅", "lesssim": "≲",
    "gtrsim": "≳", "leqslant": "≤", "geqslant": "≥", "cup": "∪", "cap": "∩", "subset": "⊂",
    "subseteq": "⊆", "emptyset": "∅", "varnothing": "∅", "forall": "∀", "exists": "∃",
    "Theta": "Θ", "Pi": "Π", "Psi": "Ψ", "Xi": "Ξ", "upsilon": "υ", "iota": "ι",
    "vartheta": "ϑ", "varsigma": "ς", "textmu": "µ", "textpm": "±", "textless": "<",
    "textgreater": ">", "textbullet": "•", "textasciitilde": "~", "textendash": "–",
    "cdotp": "·", "centerdot": "·",
}
_ESPACOS = {",": " ", ";": " ", ":": " ", " ": " ", "!": ""}
_SO_CONTEUDO = {"text", "textrm", "textit", "textbf", "mathrm", "mathbf", "mathit", "mathsf",
                "mathbb", "mathcal", "operatorname", "mbox", "boldsymbol", "bm", "textnormal",
                "emph", "underline", "boxed", "textsf", "texttt", "textsc", "textup", "mathtt",
                "mathnormal", "mathscr", "mathfrak", "pmb", "hbox"}
_ACENTOS = {"hat": "\u0302", "bar": "\u0304", "overline": "\u0304", "tilde": "\u0303",
            "dot": "\u0307", "ddot": "\u0308", "vec": "\u20d7"}
_SEM_TEXTO = {"left", "right", "big", "Big", "bigl", "bigr", "Bigl", "Bigr", "bigg", "Bigg",
              "displaystyle", "textstyle", "scriptstyle", "limits", "nolimits", "nonumber",
              "notag", "middle"}
_SOME_COM_ARGUMENTO = {"label", "color", "hspace", "vspace", "phantom", "hphantom", "vphantom"}
_FORMULA = re.compile(r"\\(frac|dfrac|tfrac|sqrt|sum|int|prod|begin|lim)\b")
# comando que o conversor não conhece: some do texto (na célula) ou fica como está (na prosa).
# O script de conserto mostra a contagem, para a lista acima crescer quando aparecer um novo.
DESCONHECIDOS: dict[str, int] = {}


def _grupo(s: str, i: int) -> tuple[str, int]:
    """s[i] é '{': devolve o conteúdo até a chave que fecha e a posição depois dela."""
    prof = 0
    for j in range(i, len(s)):
        if s[j] == "{":
            prof += 1
        elif s[j] == "}":
            prof -= 1
            if prof == 0:
                return s[i + 1:j], j + 1
    return s[i + 1:], len(s)


def _argumento(s: str, i: int) -> tuple[str, int]:
    """O argumento de um comando ou de ^/_: {grupo}, \\comando ou um caractere."""
    while i < len(s) and s[i] == " ":
        i += 1
    if i >= len(s):
        return "", i
    if s[i] == "{":
        return _grupo(s, i)
    if s[i] == "\\":
        m = re.match(r"\\([a-zA-Z]+|.)", s[i:])
        return m.group(0), i + len(m.group(0))
    return s[i], i + 1


def _parenteses(t: str) -> str:
    return t if re.fullmatch(r"[\w.,]+", t) else f"({t})"


_LETRAS = re.compile(r"[A-Za-z]{1,3}")
_MARCADORES = set("▲△▼▽■□◆◇◊○●•")


def sobrescrito(t: str) -> str:
    """Unicode quando todo caractere tem versão sobrescrita ("-1" -> "⁻¹"). Letra solta
    (letra de significância "12,3ᵃ", nota) fica colada como no PDF ("12,3a"). O resto
    ("0,620") fica "^{0,620}", para o expoente não virar número comum."""
    t = t.strip()
    if t in ("°", "○"):                   # ^{\circ}: grau
        return "°"
    if t and all(c in "*†‡′″" for c in t):   # significância e nota: "0,99**" como no PDF
        return t
    if t and all(c in _SOBE for c in t):
        return "".join(_SOBE[c] for c in t)
    if _LETRAS.fullmatch(t):
        return t
    return f"^{{{t}}}" if t else ""


def subscrito(t: str) -> str:
    """Igual ao sobrescrito: "2" -> "₂"; letra fica colada ("mmolc", "KL", como no texto
    do PDF); o resto fica "_{...}"."""
    t = t.strip()
    if t and all(c in _DESCE for c in t):
        return "".join(_DESCE[c] for c in t)
    if _LETRAS.fullmatch(t) or (t and all(c in _MARCADORES for c in t)):
        return t                          # "y_{\blacktriangle}" -> "y▲", como a legenda do gráfico
    return f"_{{{t}}}" if t else ""


def _opcional(s: str, i: int) -> tuple[str, int]:
    """Argumento opcional [..] logo depois do comando (\\sqrt[3]{x}, \\xrightarrow[a]{b})."""
    if i < len(s) and s[i] == "[":
        j = s.find("]", i)
        if j > 0:
            return s[i + 1:j], j + 1
    return "", i


_GRAU_DEPOIS = re.compile(r"\s*(\\(text|mathrm|textrm)\s*\{\s*)?[CFK](?![a-z])")


def _indice_na_prosa(s: str, i: int) -> bool:
    """s[i] é "^" ou "_" no meio de uma frase: é LaTeX ("R^2", "NO_3^-", "g_s ,",
    "mmol}_c") ou é parte de um nome ("FMC_filter", "WELL_N", "ano_2020")?"""
    prox = s[i + 1] if i + 1 < len(s) else ""
    if prox in ("{", "\\", "+", "-"):
        return bool(prox)
    if not prox.isalnum():
        return False
    depois = s[i + 2] if i + 2 < len(s) else ""
    if prox.isdigit():
        return not depois.isdigit()                     # "H_2O" sim; "_2020" não
    if depois.isalnum() or depois == "_":
        return False                                    # "FMC_filter", "AS_A_PLANT"
    j = i
    while j > 0 and s[j - 1].isalpha():
        j -= 1
    antes = s[j:i]
    return not (len(antes) >= 3 and antes.isupper())   # "WELL_N" é nome; "P_N", "mmol_c" não


def _latex(s: str, prosa: bool = False) -> str:
    """LaTeX -> texto. Com prosa=True o trecho é texto corrido com LaTeX solto no meio
    (bloco de texto cujo <math> o extrator antigo jogou fora): só o que é LaTeX de
    verdade muda; "~5,0", "AU$", chaves soltas e comando desconhecido ficam como estão."""
    fora, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "\\":
            m = re.match(r"\\([a-zA-Z]+|.)", s[i:])
            if m is None:                                   # barra no fim do texto
                fora.append(c)
                i += 1
                continue
            nome = m.group(1)
            i += len(m.group(0))
            if nome in _SO_CONTEUDO:
                a, i = _argumento(s, i)
                fora.append(_latex(a))
            elif nome in _ACENTOS:
                a, i = _argumento(s, i)
                fora.append(_latex(a) + _ACENTOS[nome])
            elif nome in ("frac", "dfrac", "tfrac", "cfrac"):
                a, i = _argumento(s, i)
                b, i = _argumento(s, i)
                fora.append(f"{_parenteses(_latex(a))}/{_parenteses(_latex(b))}")
            elif nome == "sqrt":
                n, i = _opcional(s, i)
                a, i = _argumento(s, i)
                fora.append((sobrescrito(_latex(n)) if n else "") + "√" + _parenteses(_latex(a)))
            elif nome in ("xrightarrow", "xleftarrow"):
                _, i = _opcional(s, i)
                a, i = _argumento(s, i)
                rot = " ".join(_latex(a).split())
                seta = "→" if nome == "xrightarrow" else "←"
                fora.append(f"{seta} ({rot})" if rot else seta)
            elif nome in ("overset", "underset", "stackrel"):
                _, i = _argumento(s, i)
                b, i = _argumento(s, i)
                fora.append(_latex(b))
            elif nome in ("textsuperscript", "textsubscript"):
                a, i = _argumento(s, i)
                t = _latex(a)
                fora.append(sobrescrito(t) if nome == "textsuperscript" else subscrito(t))
            elif nome in ("textcolor", "colorbox"):
                _, i = _argumento(s, i)
                a, i = _argumento(s, i)
                fora.append(_latex(a))
            elif nome == "tag":
                a, i = _argumento(s, i)
                fora.append(f" ({_latex(a)})")
            elif nome in ("begin", "end"):
                amb, i = _argumento(s, i)
                if amb in ("array", "tabular"):
                    _, i = _argumento(s, i)              # {cc}: especificação das colunas
                if amb == "cases":
                    fora.append("{ " if nome == "begin" else " }")
            elif nome == "circ":
                # ^{\circ} é grau (o sobrescrito cuida); solto é marcador de gráfico (○),
                # a não ser que venha antes de C/F/K ("25 \circ C")
                fora.append("°" if _GRAU_DEPOIS.match(s, i) else "○")
            elif nome in _SOME_COM_ARGUMENTO:
                _, i = _argumento(s, i)
            elif nome in _SIMBOLOS:
                fora.append(_SIMBOLOS[nome])
            elif nome in _ESPACOS:
                fora.append(_ESPACOS[nome])
            elif nome in _SEM_TEXTO:
                pass
            elif nome == "\\":
                fora.append("; ")                       # quebra de linha de cases/array
            elif nome == "|" and prosa:
                fora.append("\\|")                      # barra escapada de tabela Markdown
            elif len(nome) == 1 and not nome.isalpha():
                fora.append(nome)                       # \% \_ \& \{ \} \$
            else:
                DESCONHECIDOS[nome] = DESCONHECIDOS.get(nome, 0) + 1
                if prosa:
                    fora.append(m.group(0))             # na prosa não some nada
        elif c in "^_":
            if prosa and not _indice_na_prosa(s, i):
                fora.append(c)                          # "_" ou "^" que não é LaTeX
                i += 1
                continue
            a, i = _argumento(s, i + 1)
            t = _latex(a)
            conv = sobrescrito(t) if c == "^" else subscrito(t)
            depois = s[i] if i < len(s) else ""
            if (prosa and len(fora) >= 2 and fora[-1] == " " and not fora[-2].isspace()
                    and not (depois.isalpha() or depois == "\\")):
                fora.pop()       # "ha ^{-1}" -> "ha⁻¹" (o espaço veio do <math> removido);
                                 # antes de letra é prefixo ("de ^{15}N") e o espaço fica
            fora.append(conv)
        elif c in "{}$" and not prosa:
            i += 1
        elif c == "~" and not prosa:
            fora.append(" ")
            i += 1
        else:
            fora.append(c)
            i += 1
    return "".join(fora)


def latex_para_texto(s: str) -> str:
    """Trecho LaTeX de célula -> texto legível. "\\text{g kg}^{-1}" -> "g kg⁻¹";
    "\\pm 0.9" -> "± 0.9"; "\\text{P}_2\\text{O}_5" -> "P₂O₅"; "^{15}\\text{N}" -> "¹⁵N".
    Fórmula de verdade (fração, raiz, somatório...) volta em LaTeX entre $...$."""
    s = (s or "").strip().strip("$").strip()
    if not s:
        return ""
    if _FORMULA.search(s):
        return f"${' '.join(s.split())}$"
    return " ".join(_latex(s).split())


# ── LaTeX em texto corrido: blocos de texto e descrição de figura ──
# O extrator antigo jogava fora a marca <math> do bloco de texto (get_text) e o LaTeX ficava
# solto na frase: "8 \text{ mmol}_c \text{ dm}^{-3} .", "( P \leq 0.05 )", "R^2 = 0.73". Na
# descrição de figura o Chandra delimita com $...$. A regra é a mesma da célula: unidade,
# símbolo e química viram texto ("mmolc dm⁻³", "P ≤ 0.05", "R²", "KNO₃"); fórmula de verdade
# fica em LaTeX entre $...$ quando dá para saber onde ela começa e termina (um $...$, um <math>
# ou um bloco que é só a equação). No meio da frase, sem delimitador, a fração vira "1/2".
_PROTEGER = re.compile(r"https?://\S+|www\.\S+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
                       r"|\]\([^)\s]*\)"                               # destino de link/imagem
                       r"|\b[\w-]+\.(?:png|jpe?g|webp|gif|svg|pdf|tiff?|aspx?|html?)\b"
                       r"|(?<![$\w])(?:R|US|AU|A|NZ|CA|C|HK|S|NT|MX)\$(?=\s?\d)")  # "AU$ 500"
_MATH_TAG = re.compile(r"<math\b[^>]*>(.*?)</math>", re.S | re.I)
_SUP_SUB_TAG = re.compile(r"<(sup|sub)>(.*?)</\1>", re.S | re.I)
_DISPLAY_VAZIO = re.compile(r"\$\$[ \t]*\$\$")
_DISPLAY = re.compile(r"\$\$([^$]+?)\$\$")
_DISPLAY_QUEBRADO = re.compile(r"\$[ \t]+\$([^$\n]*\\[^$\n]*)\$[ \t]+\$")   # "$  $X$  $"
_VAZIO = re.compile(r"\$[ \t]*\$")
_INLINE = re.compile(r"\$(?=\S)([^$\n]*?\S)\$")
_SINAL = re.compile(r"\\[A-Za-z%_&$#{}]|[\^_][{\\A-Za-z0-9+\-]|\$|<math|<su[bp]>", re.I)
_PREFIXO = re.compile(r"([•·*\-–]\s+|\(?\d+[.)]\s+)?(.*?)\s*([.,;:]?)\s*$", re.S)


def _bloco_formula(t: str) -> str | None:
    """Bloco que é só uma equação com fração/raiz/somatório ("NC = \\frac{...}{10}"): fica em
    LaTeX entre $...$, como na célula. Marcador de lista e ponto final ficam de fora."""
    if "$" in t or "\n\n" in t.strip() or "=" not in t or not _FORMULA.search(t):
        return None
    pre, corpo, fim = _PREFIXO.match(t.strip()).groups()
    sem_comandos = re.sub(r"\\[A-Za-z]+\*?(\{[^{}]*\})?", " ", corpo)
    if len(re.findall(r"[A-Za-zÀ-ÿ]{4,}", sem_comandos)) > 3:
        return None                       # tem frase em volta: não dá para saber onde a fórmula acaba
    return f"{pre or ''}${' '.join(corpo.split())}${fim}"


def texto_legivel(t: str, bloco_inteiro: bool = False) -> str:
    """LaTeX de um bloco de texto ou da descrição de uma figura -> texto legível.
    Texto sem LaTeX volta igual, byte a byte. bloco_inteiro=True: o texto é um bloco de
    texto inteiro, que pode ser uma equação sozinha (ver _bloco_formula)."""
    if not t or not _SINAL.search(t):
        return t
    if bloco_inteiro:
        f = _bloco_formula(t)
        if f is not None:
            return f
    guardados: list[str] = []

    def guarda(x: str) -> str:
        guardados.append(x)
        return f"\x00{len(guardados) - 1}\x00"

    def unidade(m: re.Match) -> str:
        return guarda(latex_para_texto(m.group(1)))

    def inline(m: re.Match) -> str:
        if m.group(1)[0].isdigit() and m.end() < len(s) and s[m.end()].isdigit():
            return m.group()              # regra do Pandoc: "$5 e $10" é dinheiro, não fórmula
        return unidade(m)

    def sup_sub(m: re.Match) -> str:
        x = _latex(m.group(2))
        return guarda(sobrescrito(x) if m.group(1).lower() == "sup" else subscrito(x))

    s = _PROTEGER.sub(lambda m: guarda(m.group()), t)     # URL, arquivo, e-mail, "AU$ 500"
    s = _MATH_TAG.sub(unidade, s)
    s = _SUP_SUB_TAG.sub(sup_sub, s)                       # "dm<sup>-3</sup>" (descrição de figura)
    s = _DISPLAY_VAZIO.sub(" ", s)
    s = _DISPLAY_QUEBRADO.sub(unidade, s)
    s = _DISPLAY.sub(unidade, s)
    s = _VAZIO.sub(" ", s)
    s = _INLINE.sub(inline, s)
    s = _latex(s, prosa=True)
    s = re.sub(r"(?<=\S)[ \t]{2,}(?=\S)", " ", s)
    while "\x00" in s:
        s = re.sub(r"\x00(\d+)\x00", lambda m: guardados[int(m.group(1))], s)
    return s


def _texto(cel) -> str:
    """Texto da célula. Quebra de linha (<br>) vira espaço; LaTeX (<math>) e
    <sup>/<sub> viram texto legível (ver latex_para_texto) colado no vizinho,
    como antes ("N-P₂O₅-K₂O", "(t ha⁻¹)")."""
    for m in cel.find_all("math"):
        m.replace_with(latex_para_texto(m.get_text("")))
    for tag in cel.find_all(["sup", "sub"]):
        t = tag.get_text("")
        tag.replace_with(sobrescrito(t) if tag.name == "sup" else subscrito(t))
    for br in cel.find_all("br"):
        br.replace_with(" ")
    return " ".join(cel.get_text("").split())


def _num(v, padrao=1) -> int:
    try:
        return max(1, int(str(v).strip()))
    except (TypeError, ValueError):
        return padrao


def grade(html: str) -> list[tuple[bool, list[str]]]:
    """Linhas (é_cabeçalho, células) com colspan e rowspan expandidos.

    No cabeçalho, o texto mesclado vale para todas as colunas que ele cobre (é o
    nome do grupo). Nos dados, uma célula com colspan (faixa como "--- kg ha-1
    ---") fica só na primeira coluna; com rowspan, o valor se repete nas linhas
    de baixo, para cada linha ficar completa sozinha."""
    linhas: list[tuple[bool, list[str]]] = []
    pend: dict[int, tuple[str, int]] = {}            # coluna -> (texto, linhas que faltam)
    for tr in BeautifulSoup(html or "", "html.parser").find_all("tr"):
        cels = tr.find_all(["th", "td"])
        cab = bool(cels) and all(c.name == "th" for c in cels)
        out: list[str] = []

        def encher():
            while len(out) in pend:
                t, n = pend[len(out)]
                if n <= 1:
                    del pend[len(out)]
                else:
                    pend[len(out)] = (t, n - 1)
                out.append(t)

        for c in cels:
            encher()
            t = _texto(c)
            cs, rs = _num(c.get("colspan")), _num(c.get("rowspan"))
            for k in range(cs):
                v = t if (k == 0 or cab) else ""
                if rs > 1:
                    pend[len(out)] = (v, rs - 1)
                out.append(v)
        encher()
        linhas.append((cab, out))
    largura = max((len(l) for _, l in linhas), default=0)
    return [(cab, l + [""] * (largura - len(l))) for cab, l in linhas]


def cabecalho_e_linhas(html: str) -> tuple[list[str], list[list[str]]]:
    """Nomes das colunas (únicos) e linhas de dados, todas com a mesma largura."""
    g = grade(html)
    if not g:
        return [], []
    n_cab = 0
    while n_cab < len(g) and g[n_cab][0]:
        n_cab += 1
    if n_cab == 0 or n_cab == len(g):
        n_cab = 1                     # sem <th> (ou só <th>): a 1ª linha é o cabeçalho, como antes
    nomes = []
    for j in range(len(g[0][1])):
        partes: list[str] = []
        for _, linha in g[:n_cab]:
            t = linha[j]
            if t and t not in partes:
                partes.append(t)
        nomes.append(" / ".join(partes))
    vistos: dict[str, int] = {}
    unicos = []
    for i, n in enumerate(nomes):
        n = n or f"col{i + 1}"
        vistos[n] = vistos.get(n, 0) + 1
        unicos.append(n if vistos[n] == 1 else f"{n} ({vistos[n]})")
    dados = [l for _, l in g[n_cab:] if any(c for c in l)]
    return unicos, dados


def regs_de_html(html: str) -> tuple[list[str], list[dict]]:
    """O formato que os extratores usam: cabeçalho + uma dict por linha."""
    heads, dados = cabecalho_e_linhas(html)
    return heads, [dict(zip(heads, l)) for l in dados]


def resumo(titulo: str, heads: list[str], regs: list[dict]) -> str:
    idc = heads[0] if heads else ""
    itens = ", ".join(str(r.get(idc, "")) for r in regs[:8])
    return ((titulo + " ") if titulo else "") + \
        f"Tabela com {len(regs)} linhas e {len(heads)} colunas ({', '.join(heads)}). {idc}: {itens}."


def md_tabela(heads: list[str], regs: list[dict]) -> str:
    if not heads:
        return ""
    esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ").strip()
    linhas = ["| " + " | ".join(esc(h) for h in heads) + " |",
              "| " + " | ".join("---" for _ in heads) + " |"]
    for r in regs:
        linhas.append("| " + " | ".join(esc(r.get(k, "")) for k in heads) + " |")
    return "\n".join(linhas)


def campos_do_bloco(html: str) -> dict:
    """Os campos de texto de um bloco de tabela, iguais aos do bloco_tabela dos extratores."""
    heads, regs = regs_de_html(html)
    res = resumo("", heads, regs) if heads else ""
    tbl = md_tabela(heads, regs)
    return {"md": "\n\n".join(x for x in [res, tbl] if x) or "[tabela]",
            "tabela_colunas": heads, "tabela_json": regs, "tabela_resumo": res}


def celulas(html: str) -> int:
    """Quantas células com texto o HTML tem (cada célula conta uma vez, mesmo mesclada)."""
    return sum(1 for c in BeautifulSoup(html or "", "html.parser").find_all(["th", "td"]) if _texto(c))
