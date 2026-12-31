# -*- coding: utf-8 -*-
"""Autenticação de verdade, sobre o Supabase Auth.

Por que o Supabase Auth e não uma tabela de usuários nossa: ele já cuida de hash
de senha (bcrypt), expiração de token e revogação. Escrever isso à mão é onde se
erra feio e em silêncio.

Cadastro é INTERNO: não existe auto-registro. Só quem já tem conta cria outra
conta — a checagem está em `exigir_usuario` no endpoint de criação.

O perfil (nome e cargo) fica na tabela `profiles`, com o mesmo id do usuário do
Auth. O Auth guarda a credencial; o profile, quem é a pessoa aqui dentro. Com o
banco no MySQL os dois ficam em lugares diferentes, e nada os liga além do id.
"""
import os
from hmac import compare_digest

import httpx
from fastapi import HTTPException, Request, Response
from supabase import create_client

# cliente com a chave pública: é ele que valida token e faz login.
# A service_role NUNCA vai para o front — ela ignora RLS e é chave de servidor.
_pub = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_ANON_KEY"])

CARGOS = ("admin", "curador", "leitor", "avaliador")

# "avaliador" só avalia descrições de figura (aba Análise de figuras). Toda rota
# que exige login recusa esse cargo, menos as que dizem `avaliador=True`: as da
# avaliação, o registro de entrada e saída e a própria conta. Assim uma rota
# nova nasce fechada para ele, em vez de depender de alguém lembrar de fechar.
SO_AVALIACAO = "avaliador"


def supabase_vivo() -> None:
    """Levanta erro se o serviço de contas não responder. Para o /api/health."""
    httpx.get(f"{os.environ['SUPABASE_URL'].rstrip('/')}/auth/v1/health", timeout=5,
              headers={"apikey": os.environ["SUPABASE_ANON_KEY"]}).raise_for_status()


def token_do(pedido: Request) -> str | None:
    cab = pedido.headers.get("Authorization") or ""
    if cab.lower().startswith("bearer "):
        t = cab[7:].strip()
        return t or None
    return None


def usuario_do(pedido: Request, sb) -> dict | None:
    """Quem está pedindo, ou None se não houver token válido.

    Valida contra o Supabase a cada chamada — uma ida de rede por requisição.
    Com volume maior, vale verificar a assinatura do JWT localmente.
    """
    tok = token_do(pedido)
    if not tok:
        return None
    try:
        resp = _pub.auth.get_user(tok)
        u = getattr(resp, "user", None)
        if not u:
            return None
    except Exception:
        return None
    try:
        r = sb.table("profiles").select("*").eq("id", u.id).execute().data
    except Exception as e:
        # sem o cargo não dá para saber o que a pessoa pode. Cair em "leitor"
        # daria a um avaliador acesso ao acervo enquanto o banco estivesse fora
        print(f"[aviso] não li o cargo de {u.id}: {e}")
        raise HTTPException(503, "banco de dados indisponível; tente de novo em instantes")
    perfil = r[0] if r else {}
    return {"id": u.id, "email": u.email,
            "nome": perfil.get("name") or (u.email or "").split("@")[0],
            "cargo": perfil.get("role") or "leitor"}


def exigir_usuario(pedido: Request, sb, avaliador: bool = False) -> dict:
    """Barra quem não está autenticado e, se a rota não for da avaliação de
    figuras (`avaliador=True`), quem tem o cargo de avaliador."""
    u = usuario_do(pedido, sb)
    if not u:
        raise HTTPException(401, "faça login para continuar")
    if u["cargo"] == SO_AVALIACAO and not avaliador:
        raise HTTPException(403, "seu acesso é só à aba Análise de figuras")
    return u


def exigir_cargo(pedido: Request, sb, *cargos: str) -> dict:
    u = exigir_usuario(pedido, sb, avaliador=SO_AVALIACAO in cargos)
    if cargos and u["cargo"] not in cargos:
        raise HTTPException(403, f"esta ação exige cargo: {', '.join(cargos)}")
    return u


WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "").strip()


def tem_token_worker(pedido: Request) -> bool:
    if not WORKER_TOKEN:
        return False
    return compare_digest((pedido.headers.get("X-Worker-Token") or "").strip(), WORKER_TOKEN)


def exigir_worker(pedido: Request) -> None:
    """Só o lado com GPU: manda `X-Worker-Token`, não tem usuário.

    Com WORKER_TOKEN vazio fica ABERTO — estado de hoje, e `/api/health` reporta
    `worker_protegido: false` para isso não virar buraco silencioso.
    """
    if not WORKER_TOKEN:
        return
    if not tem_token_worker(pedido):
        raise HTTPException(401, "cabeçalho X-Worker-Token ausente ou incorreto")


def exigir_worker_ou_usuario(pedido: Request, sb) -> None:
    """Para o que a GPU e a equipe leem igual — hoje, a fila.

    A tela de Extração mostra a fila para quem está logado; a GPU consulta a
    mesma rota com o token de worker. Exigir só o token de worker fazia o front
    levar 401 com a contagem caindo para zero **sem erro na tela**, porque a
    chamada está dentro de um try/catch que devolve lista vazia.
    """
    if WORKER_TOKEN and tem_token_worker(pedido):
        return
    exigir_usuario(pedido, sb)


def exigir_rag_ou_usuario(pedido: Request, sb) -> None:
    """Leitura de trechos, pais e imagens: quem recupera manda a chave que um
    admin gerou na aba Vetorização, em `X-RAG-Token` ou em `api-key` (que é o que
    o qdrant-client manda); a equipe usa o login. A chave só abre as rotas que
    chamam esta função, todas de leitura."""
    chave = (pedido.headers.get("X-RAG-Token") or pedido.headers.get("api-key") or "").strip()
    if chave:
        from api import redis_rag
        if redis_rag.chave_valida(chave):
            return
        raise HTTPException(401, "chave de acesso inválida ou revogada")
    exigir_usuario(pedido, sb)


# ── sessão ──
# O token de acesso vale 1 hora e fica só na memória da página. O que renova a
# sessão vai num cookie HttpOnly, que o JavaScript não lê: assim o F5 não derruba o
# login, e um script injetado na página não leva a sessão embora. Sem prazo no
# cookie: ele acaba quando o navegador fecha, ou no "Sair".
COOKIE = "sb100_sessao"


def _gotrue(caminho: str, corpo: dict | None = None, token: str = "", **params) -> httpx.Response:
    """Direto, e não pelo cliente `_pub`: ele é um só para todos os pedidos, guarda a
    última sessão aberta e a renova sozinho, o que gastaria o token do cookie."""
    chave = os.environ["SUPABASE_ANON_KEY"]
    try:
        r = httpx.post(f"{os.environ['SUPABASE_URL'].rstrip('/')}/auth/v1/{caminho}", params=params, json=corpo or {},
                       headers={"apikey": chave, "Authorization": f"Bearer {token or chave}"}, timeout=15)
    except httpx.HTTPError:
        raise HTTPException(503, "o serviço de login não respondeu; tente de novo")
    if r.status_code == 429 or r.status_code >= 500:
        raise HTTPException(503, "o serviço de login está ocupado; tente de novo em instantes")
    return r


def _sessao(r: httpx.Response) -> dict:
    j = r.json()
    return {"token": j["access_token"], "expira_em": j["expires_in"], "renovacao": j["refresh_token"],
            "usuario": {"id": j["user"]["id"], "email": j["user"]["email"]}}


def entrar(email: str, senha: str) -> dict:
    """Login: o token de acesso, o de renovação e o usuário."""
    r = _gotrue("token", {"email": email, "password": senha}, grant_type="password")
    if r.status_code != 200:
        raise HTTPException(401, "e-mail ou senha incorretos")
    return _sessao(r)


def renovar(pedido: Request) -> dict:
    """Outra hora de sessão, a partir do cookie."""
    guardado = pedido.cookies.get(COOKIE)
    r = _gotrue("token", {"refresh_token": guardado}, grant_type="refresh_token") if guardado else None
    if r is None or r.status_code != 200:
        raise HTTPException(401, "faça login para continuar")
    return _sessao(r)


def encerrar(pedido: Request) -> None:
    """Invalida esta sessão no Supabase. As que a pessoa tem em outros lugares seguem."""
    tok = token_do(pedido)
    if tok:
        _gotrue("logout", token=tok, scope="local")


def guardar_cookie(resp: Response, pedido: Request, renovacao: str) -> None:
    resp.set_cookie(COOKIE, renovacao, path="/api/auth", httponly=True, samesite="strict",
                    secure=pedido.url.scheme == "https")


def apagar_cookie(resp: Response) -> None:
    resp.delete_cookie(COOKIE, path="/api/auth", httponly=True, samesite="strict")
