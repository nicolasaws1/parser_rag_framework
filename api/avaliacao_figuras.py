# -*- coding: utf-8 -*-
"""Aba Análise de figuras: a equipe julga se a descrição que o Chandra OCR 2
escreveu para cada figura está correta, olhando a figura e a página inteira do
PDF. O admin vê todas as avaliações e quem fez cada uma.

Regras:
- uma avaliação por pessoa e figura (pdf_id + bloco); avaliar de novo
  sobrescreve a anterior, e `criado_em` continua o da primeira vez;
- a descrição julgada é gravada junto. Uma extração nova pode trocar o texto,
  e a avaliação antiga passaria a valer para um texto que ninguém leu; o painel
  do admin avisa quando a descrição de hoje é outra;
- a figura vem de `figuras.listar`, a mesma lista da aba Figuras (com a edição
  manual da tela Analisar por cima da extração).

Tabela: `figure_reviews` (supabase/008_avaliacao_figuras.sql).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone

TABELA = "figure_reviews"
VEREDITOS = {"correta": "Correta", "parcial": "Parcialmente correta", "incorreta": "Incorreta"}
# no empate entre vereditos, vale o mais severo: melhor revisar a mais do que a menos
SEVERIDADE = {"correta": 0, "parcial": 1, "incorreta": 2}
MAX_FEEDBACK = 4000


def chave(pdf_id: str, bloco: str) -> str:
    return f"{pdf_id}|{bloco}"


def avaliaveis(figs: list[dict]) -> list[dict]:
    """Só figura com id de bloco entra: é ele que identifica a figura entre uma
    leitura e outra (o uuid do page_blocks não existe na página editada à mão)."""
    return [f for f in figs if f.get("bloco")]


def _todas_linhas(sb, **filtros) -> list[dict]:
    fora, off = [], 0
    while True:
        q = sb.table(TABELA).select("*")
        for k, v in filtros.items():
            q = q.eq(k, v)
        lote = q.order("atualizado_em", desc=True).range(off, off + 999).execute().data
        fora += lote
        if len(lote) < 1000:
            return fora
        off += 1000


def todas(sb) -> list[dict]:
    return _todas_linhas(sb)


def fila(figs: list[dict], avals: list[dict], uid: str) -> list[dict]:
    """A ordem em que as figuras aparecem para avaliar: primeiro as que a equipe
    avaliou menos vezes, para todas receberem ao menos uma avaliação; no empate,
    a ordem do acervo (documento, página, bloco)."""
    por_fig = Counter(chave(a["pdf_id"], a["bloco"]) for a in avals)
    minha = {chave(a["pdf_id"], a["bloco"]): a for a in avals if a.get("avaliador_id") == uid}
    itens = []
    for i, f in enumerate(avaliaveis(figs)):
        k = chave(f["pdf_id"], f["bloco"])
        m = minha.get(k)
        itens.append({"pdf_id": f["pdf_id"], "bloco": f["bloco"], "pagina": f["pagina"],
                      "tipo": f["tipo"], "subtipo_rotulo": f["subtipo_rotulo"], "titulo": f["titulo"],
                      "n_avaliacoes": por_fig[k], "minha": m["veredito"] if m else None, "_i": i})
    itens.sort(key=lambda x: (x["n_avaliacoes"], x["_i"]))
    for x in itens:
        x.pop("_i")
    return itens


def achar(figs: list[dict], pdf_id: str, bloco: str) -> dict | None:
    for f in figs:
        if f["pdf_id"] == pdf_id and f.get("bloco") == bloco:
            return f
    return None


def minha(sb, uid: str, pdf_id: str, bloco: str) -> dict | None:
    r = (sb.table(TABELA).select("*").eq("avaliador_id", uid).eq("pdf_id", pdf_id)
         .eq("bloco", bloco).execute().data)
    return r[0] if r else None


def conferir(veredito: str, nota: int | None, feedback: str | None) -> str:
    """Devolve o feedback limpo; levanta ValueError com a mensagem para a tela."""
    if veredito not in VEREDITOS:
        raise ValueError("escolha se a descrição está correta, parcialmente correta ou incorreta")
    if nota is not None and not 1 <= nota <= 5:
        raise ValueError("a nota de qualidade vai de 1 a 5")
    fb = (feedback or "").strip()
    if len(fb) > MAX_FEEDBACK:
        raise ValueError(f"o feedback passa de {MAX_FEEDBACK} caracteres")
    return fb


def gravar(sb, quem: dict, fig: dict, veredito: str, nota: int | None, feedback: str) -> dict:
    linha = {
        "pdf_id": fig["pdf_id"], "arquivo": fig.get("arquivo") or "",
        "bloco": fig["bloco"], "pagina": fig["pagina"], "tipo": fig["tipo"],
        "avaliador_id": quem["id"], "avaliador_nome": quem.get("nome") or "",
        "avaliador_email": quem.get("email") or "",
        "veredito": veredito, "nota": nota, "feedback": feedback,
        "descricao": fig.get("descricao") or "",
        "atualizado_em": datetime.now(timezone.utc).isoformat(),
    }
    r = sb.table(TABELA).upsert(linha, on_conflict="pdf_id,bloco,avaliador_id").execute().data
    return r[0] if r else linha


def _mesmo_texto(a: str | None, b: str | None) -> bool:
    return (a or "").strip() == (b or "").strip()


def resumo_por_figura(avals: list[dict], figs: list[dict], com_nome: bool) -> dict[str, dict]:
    """O que a aba Figuras e o dataset mostram de cada figura avaliada.

    O veredito da equipe conta só as avaliações feitas sobre a descrição de
    hoje: a que julgou um texto anterior aparece na lista, marcada, mas não vota.
    Vale o veredito mais dado; no empate, o mais severo. O nome de quem avaliou
    só entra com `com_nome` (admin)."""
    desc = {chave(f["pdf_id"], f["bloco"]): f.get("descricao") or "" for f in avaliaveis(figs)}
    por: dict[str, list[dict]] = defaultdict(list)
    for a in avals:
        k = chave(a["pdf_id"], a["bloco"])
        if k in desc:
            por[k].append(a)
    fora = {}
    for k, lista in por.items():
        lista.sort(key=lambda a: a.get("atualizado_em") or "", reverse=True)
        itens, cont, notas = [], Counter(), []
        for a in lista:
            atual = _mesmo_texto(a.get("descricao"), desc[k])
            if atual:
                cont[a.get("veredito")] += 1
                if a.get("nota"):
                    notas.append(a["nota"])
            it = {"veredito": a.get("veredito"), "nota": a.get("nota"), "feedback": a.get("feedback") or "",
                  "data": a.get("atualizado_em"), "sobre_descricao_atual": atual}
            if com_nome:
                it["avaliador"] = a.get("avaliador_nome") or ""
            itens.append(it)
        n = sum(cont.values())
        vered = max(cont.items(), key=lambda kv: (kv[1], SEVERIDADE.get(kv[0], 0)))[0] if n else None
        fora[k] = {"n": n, "desatualizadas": len(lista) - n, "veredito": vered,
                   "por_veredito": {v: cont.get(v, 0) for v in VEREDITOS},
                   "nota_media": round(sum(notas) / len(notas), 2) if notas else None, "itens": itens}
    return fora


def anexar(figs: list[dict], avals: list[dict], com_nome: bool) -> list[dict]:
    """Cópia das figuras com o campo `avaliacao` (None se ninguém avaliou).
    Cópia porque a lista de figuras.listar fica guardada e é servida a todos: o
    nome de quem avaliou, que só o admin vê, não pode ficar grudado nela."""
    res = resumo_por_figura(avals, figs, com_nome)
    return [{**f, "avaliacao": res.get(chave(f["pdf_id"], f.get("bloco") or ""))} for f in figs]


def painel(avals: list[dict], figs: list[dict]) -> dict:
    """Tudo o que o admin vê: cada avaliação com a figura ao lado, o resumo e a
    conta por avaliador."""
    por_chave = {chave(f["pdf_id"], f["bloco"]): f for f in avaliaveis(figs)}
    linhas = []
    for a in avals:
        f = por_chave.get(chave(a["pdf_id"], a["bloco"]))
        linhas.append({
            **{k: a.get(k) for k in ("id", "pdf_id", "bloco", "pagina", "tipo", "avaliador_id",
                                     "avaliador_nome", "avaliador_email", "veredito", "nota",
                                     "feedback", "descricao", "criado_em", "atualizado_em")},
            "veredito_rotulo": VEREDITOS.get(a.get("veredito"), a.get("veredito") or ""),
            "existe": f is not None,
            "figura": f.get("figura") if f else None,
            "titulo": f["titulo"] if f else "(figura não está mais no acervo)",
            "arquivo": f["arquivo"] if f else (a.get("arquivo") or ""),
            "subtipo_rotulo": f["subtipo_rotulo"] if f else "",
            "legenda": f["legenda"] if f else "",
            "descricao_mudou": bool(f) and (f.get("descricao") or "").strip() != (a.get("descricao") or "").strip(),
        })

    cont = Counter(a.get("veredito") for a in avals)
    notas = [a["nota"] for a in avals if a.get("nota")]
    pessoas: dict[str, dict] = defaultdict(lambda: {"avaliacoes": 0, "correta": 0, "parcial": 0,
                                                     "incorreta": 0, "notas": [], "ultima": None})
    for a in avals:
        p = pessoas[a.get("avaliador_id") or "?"]
        p["nome"], p["email"] = a.get("avaliador_nome") or "", a.get("avaliador_email") or ""
        p["avaliacoes"] += 1
        if a.get("veredito") in VEREDITOS:
            p[a["veredito"]] += 1
        if a.get("nota"):
            p["notas"].append(a["nota"])
        quando = a.get("atualizado_em") or ""
        if quando > (p["ultima"] or ""):
            p["ultima"] = quando
    por_avaliador = []
    for uid, p in pessoas.items():
        ns = p.pop("notas")
        por_avaliador.append({"id": uid, **p, "nota_media": round(sum(ns) / len(ns), 2) if ns else None})
    por_avaliador.sort(key=lambda p: -p["avaliacoes"])

    return {
        "avaliacoes": linhas,
        "avaliadores": por_avaliador,
        "resumo": {
            "avaliacoes": len(avals),
            "figuras_avaliadas": len({chave(a["pdf_id"], a["bloco"]) for a in avals}),
            "figuras_total": len(por_chave),
            "avaliadores": len(pessoas),
            "por_veredito": {v: cont.get(v, 0) for v in VEREDITOS},
            "nota_media": round(sum(notas) / len(notas), 2) if notas else None,
        },
        "vereditos": VEREDITOS,
    }
