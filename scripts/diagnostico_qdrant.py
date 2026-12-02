# -*- coding: utf-8 -*-
"""Diz por que um servidor não consegue usar o Qdrant do SB100.

Rode NO servidor que não conecta (só precisa de Python 3.8+):

    python3 diagnostico_qdrant.py --colecao sb100_1024_struct_ov10

A chave vem de QDRANT_API_KEY; sem ela, o script pergunta sem mostrar na tela.
Nada é gravado no Qdrant: só lê a lista de coleções, a configuração de uma
e faz uma busca de 1 resultado.

O que ele confere, em ordem: DNS, portas (443 passa pelo Cloudflare; 6333 e
6334, as padrão do qdrant-client e do gRPC, não passam), a chave, a coleção e o
nome dos vetores, uma busca, e o próprio qdrant-client com e sem ":443" na URL.
"""
import argparse
import getpass
import json
import os
import random
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

HOST = "sb100qdrant.optin.com.br"
PROBLEMAS = []


def ok(msg):
    print(f"  OK     {msg}")


def falha(msg, conserto):
    print(f"  FALHA  {msg}")
    PROBLEMAS.append(conserto)


def pedir(metodo, caminho, chave=None, corpo=None, timeout=15):
    dados = json.dumps(corpo).encode() if corpo is not None else None
    req = urllib.request.Request(f"https://{HOST}{caminho}", data=dados, method=metodo)
    req.add_header("User-Agent", "sb100-diagnostico/1.0")
    if dados is not None:
        req.add_header("Content-Type", "application/json")
    if chave:
        req.add_header("api-key", chave)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--colecao", default=os.environ.get("QDRANT_COLLECTION", ""),
                    help="a coleção que a aplicação usa")
    a = ap.parse_args()

    print("\n1. Rede")
    proxies = {k: v for k, v in os.environ.items() if k.lower() in ("http_proxy", "https_proxy", "no_proxy")}
    if proxies:
        print(f"  aviso  variáveis de proxy definidas: {', '.join(proxies)} (o tráfego passa por elas)")
    try:
        ips = sorted({x[4][0] for x in socket.getaddrinfo(HOST, 443)})
        ok(f"DNS: {HOST} -> {', '.join(ips)}")
    except OSError as e:
        falha(f"DNS não resolve {HOST}: {e}", "o servidor não resolve o nome: conferir o DNS dele")
        return fim()
    for porta, uso in ((443, "HTTPS, a que funciona"), (6333, "padrão do qdrant-client"),
                       (6334, "gRPC")):
        t = time.time()
        try:
            socket.create_connection((HOST, porta), timeout=6).close()
            print(f"  {'OK' if porta == 443 else 'aviso':6} porta {porta} abre ({uso})")
        except OSError:
            if porta == 443:
                falha(f"porta 443 não abre em {time.time() - t:.0f} s",
                      "a saída do servidor para a porta 443 está bloqueada (firewall da rede dele)")
                return fim()
            print(f"  info   porta {porta} não abre ({uso}): esperado, o Cloudflare só repassa a 443")
    try:
        _, trace = pedir("GET", "/cdn-cgi/trace")
        ip = next((l[3:] for l in trace.splitlines() if l.startswith("ip=")), "?")
        ok(f"este servidor sai para a internet com o IP {ip}")
    except Exception as e:
        print(f"  aviso  não deu para ver o IP de saída: {e}")
    try:
        st, txt = pedir("GET", "/")
        if st == 200 and "qdrant" in txt.lower():
            ok(f"o Qdrant responde pela 443 ({json.loads(txt).get('version')})")
        else:
            falha(f"a 443 respondeu {st}, mas não é o Qdrant: {txt[:120]!r}",
                  "algo no caminho (proxy, Cloudflare) responde no lugar do Qdrant")
            return fim()
    except Exception as e:
        falha(f"HTTPS para {HOST} falhou: {e}",
              "TLS ou proxy no caminho: ver a mensagem acima (certificados do sistema desatualizados?)")
        return fim()

    print("\n2. Chave")
    chave = os.environ.get("QDRANT_API_KEY") or getpass.getpass("chave do Qdrant (não aparece): ").strip()
    st, txt = pedir("GET", "/collections", chave)
    if st != 200:
        falha(f"a lista de coleções respondeu {st}: {txt[:120]}",
              "a chave do Qdrant está errada ou não está sendo enviada (cabeçalho api-key)")
        return fim()
    cols = [c["name"] for c in json.loads(txt)["result"]["collections"]]
    ok(f"chave aceita; coleções: {', '.join(sorted(cols))}")

    print("\n3. Coleção")
    if not a.colecao:
        print("  aviso  sem --colecao: pulei a coleção e a busca")
    elif a.colecao not in cols:
        falha(f"a coleção {a.colecao!r} não existe",
              f"o nome da coleção na aplicação está errado; as que existem: {', '.join(sorted(cols))}")
    else:
        info = json.loads(pedir("GET", f"/collections/{a.colecao}", chave)[1])["result"]
        params = info["config"]["params"]
        densos = params.get("vectors") or {}
        esparsos = params.get("sparse_vectors") or {}
        nomes = list(densos) if isinstance(densos, dict) and "size" not in densos else ["(sem nome)"]
        ok(f"{a.colecao}: {info.get('points_count')} pontos, status {info.get('status')}")
        print(f"  info   vetores densos: {nomes}; esparsos: {list(esparsos)}")
        if "(sem nome)" not in nomes:
            nome = nomes[0]
            dim = densos[nome]["size"]
            vet = [random.uniform(-1, 1) for _ in range(dim)]
            st, txt = pedir("POST", f"/collections/{a.colecao}/points/query", chave,
                            {"query": vet, "using": nome, "limit": 1, "with_payload": False})
            if st == 200:
                ok(f"busca com using={nome!r} ({dim} dimensões) funcionou")
            else:
                falha(f"busca com using={nome!r} respondeu {st}: {txt[:150]}", "ver a mensagem da busca")
            st, txt = pedir("POST", f"/collections/{a.colecao}/points/query", chave,
                            {"query": vet, "limit": 1})
            if st != 200:
                print(f"  info   busca SEM dizer o vetor responde {st}: {txt[:110]}")
                PROBLEMAS.append(f"se a aplicação busca sem nome de vetor, ela falha: passar "
                                 f"using=\"{nome}\" (qdrant-client: query_points(..., using=\"{nome}\"); "
                                 f"LangChain: vector_name=\"{nome}\")")

    print("\n4. qdrant-client")
    try:
        from qdrant_client import QdrantClient
        import importlib.metadata as md
        import warnings
        print(f"  info   qdrant-client {md.version('qdrant-client')} instalado")
        for rot, url in (("com :443 na URL", f"https://{HOST}:443"), ("sem porta na URL", f"https://{HOST}")):
            if not url.endswith(":443"):
                print("  ...    testando sem a porta (leva até 1 minuto)", flush=True)
            t = time.time()
            try:
                with warnings.catch_warnings(record=True) as avisos:
                    warnings.simplefilter("always")
                    QdrantClient(url=url, api_key=chave, timeout=10).get_collections()
                ok(f"QdrantClient(url=\"{url}\") conecta ({time.time() - t:.1f} s)")
                for w in avisos:
                    if "incompatible" in str(w.message):
                        print(f"  aviso  {str(w.message)[:110]}")
                        PROBLEMAS.append("o qdrant-client avisa que a versão dele não combina com a do "
                                         "servidor (1.15): instalar \"qdrant-client~=1.15.0\" tira o aviso "
                                         "e o risco de alguma chamada mudar de formato")
            except Exception as e:
                msg = f"QdrantClient(url=\"{url}\") falhou em {time.time() - t:.0f} s: {type(e).__name__}"
                if url.endswith(":443"):
                    falha(msg, "o qdrant-client falha mesmo na 443: mandar esta saída inteira")
                else:
                    print(f"  info   {msg} (esperado: sem porta ele usa a 6333)")
                    PROBLEMAS.append(f"na aplicação, usar url=\"https://{HOST}:443\" (sem a porta o "
                                     "qdrant-client vai para a 6333, que o Cloudflare não repassa) "
                                     "e não usar prefer_grpc=True")
    except ImportError:
        print("  info   qdrant-client não instalado aqui: pulei")
    return fim()


def fim():
    print("\nResultado")
    if not PROBLEMAS:
        print("  nada errado do lado da rede, da chave e da coleção")
    for i, p in enumerate(dict.fromkeys(PROBLEMAS), 1):
        print(f"  {i}. {p}")
    return 1 if PROBLEMAS else 0


if __name__ == "__main__":
    sys.exit(main())
