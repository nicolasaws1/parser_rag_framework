"""O acesso que cada rota exige, lido do próprio código. Usado pelos testes."""
import inspect
import re


def exigido(f):
    """O acesso que o código da rota pede, lido do próprio código."""
    t = inspect.getsource(f)
    if "exigir_rag_ou_usuario" in t:
        return "rag"
    if "exigir_worker_ou_usuario" in t:
        return "fila"
    if "exigir_worker(" in t:
        return "gpu"
    m = re.search(r"exigir_cargo\(\s*\w+,\s*sb,([^)]*)\)", t)
    if m:
        c = set(re.findall(r'"(\w+)"', m.group(1)))
        return {frozenset({"admin"}): "admin", frozenset({"admin", "curador"}): "curador"}.get(frozenset(c), str(c))
    if re.search(r"exigir_usuario\([^)]*avaliador", t):
        return "avaliador"
    if "exigir_usuario" in t:
        return "login"
    return None
