#!/usr/bin/env python3
"""Respuestas de cada proveedor tal como llegan por el cable: herramientas en paralelo, errores dentro de un
200, claves malas, cortes y caracteres partidos entre dos paquetes.

De dónde sale cada una: GRABADA (petición real con una clave inventada, 2026-12-28) o DOCUMENTADA (formato de la
página del proveedor). Lo demás es un caso límite montado a mano. Puertos: ELMONO_PRUEBA_PUERTO (4210) y los 5
siguientes."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUERTO = int(os.environ.get("ELMONO_PRUEBA_PUERTO", "4210"))
PROXY = os.environ.get("ELMONO_PRUEBA_PROXY", f"{RAIZ}/elmono-proxy.py")
TMP = tempfile.mkdtemp()
fallos = []

# GRABADAS con una clave inventada
GEMINI_CLAVE = (400, "application/json; charset=UTF-8", b'[{\n  "error": {\n    "code": 400,\n    "message": "Please pass a valid API key",\n    "status": "INVALID_ARGUMENT"\n  }\n}\n]')
OPENROUTER_CLAVE = (401, "application/json", b'{"error":{"message":"Missing Authentication header","code":401}}')
CEREBRAS_CLAVE = (401, "application/json", b'{"message":"Wrong API Key","type":"invalid_request_error","param":"api_key","code":"wrong_api_key"}')
# DOCUMENTADA: OpenRouter, error con HTTP 200 dentro del stream (y sus comentarios de espera)
OPENROUTER_ERROR = {"id": "gen-1", "object": "chat.completion.chunk", "error": {"code": 429, "message": "Rate limit exceeded",
                    "metadata": {"error_type": "rate_limit_exceeded"}}, "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}]}
ESPERA = b": OPENROUTER PROCESSING\n\n"


def ev(o):
    return b"data: " + json.dumps(o, ensure_ascii=False).encode() + b"\n\n"


def delta(d, fin=None):
    return ev({"choices": [{"index": 0, "delta": d, "finish_reason": fin}]})


def tool(i, id_, nombre, args, **extra):
    return {"index": i, "id": id_, "type": "function", "function": {"name": nombre, "arguments": args}, **extra}


FIN = b"data: [DONE]\n\n"
BIEN = [delta({"role": "assistant", "content": ""}), delta({"content": "SEGUNDO"}), delta({}, "stop"), FIN]


class Falso:
    """Servidor a pelo: `guion` es una lista de respuestas; cada una (código, tipo, cuerpo) o una lista de trozos
    de SSE que salen en paquetes separados («CORTE» cierra a mitad)."""

    def __init__(self, n):
        self.guion, self.vistas = [], []
        self.s = socket.create_server(("127.0.0.1", PUERTO + n))
        self.url = f"http://127.0.0.1:{PUERTO + n}/v1"
        threading.Thread(target=self.bucle, daemon=True).start()

    def bucle(self):
        while True:
            c, _ = self.s.accept()
            threading.Thread(target=self.atender, args=(c,), daemon=True).start()

    def atender(self, c):
        c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        f = c.makefile("rb")
        largo = 0
        while (l := f.readline()).strip():
            if l.lower().startswith(b"content-length:"):
                largo = int(l.split(b":")[1])
        self.vistas.append(json.loads(f.read(largo)))
        r = self.guion.pop(0) if len(self.guion) > 1 else self.guion[0]
        try:
            if isinstance(r, tuple):
                c.sendall(f"HTTP/1.1 {r[0]} X\r\nContent-Type: {r[1]}\r\nContent-Length: {len(r[2])}\r\n\r\n".encode() + r[2])
            else:
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
                for t in r:
                    if t == "CORTE":
                        break
                    c.sendall(b"%x\r\n%s\r\n" % (len(t), t))
                    time.sleep(0.02)
                else:
                    c.sendall(b"0\r\n\r\n")
            c.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        c.close()


A, B = Falso(1), Falso(2)


def pedir(stream=True, cab=None, **extra):
    cuerpo = json.dumps({"model": "auto", "stream": stream, "messages": [{"role": "user", "content": "hola"}], **extra}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{PUERTO}/v1/chat/completions", data=cuerpo, headers={"Content-Type": "application/json", **(cab or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except Exception as e:  # IncompleteRead: respuesta cortada, y el cliente se entera
        return type(e).__name__, getattr(e, "partial", b"").decode(errors="replace")


def caso(nombre, a, b=None, a2=False, conf_a=None):
    """Proxy nuevo con dos proveedores, a (primero) y b. a2: a tiene dos modelos."""
    def deco(f):
        A.guion, B.guion = list(a), list(b or [BIEN])
        A.vistas.clear(), B.vistas.clear()
        d = tempfile.mkdtemp(dir=TMP)
        json.dump({"proveedores": {"a": {"url": A.url, "clave": "A_API_KEY", **(conf_a or {})}, "b": {"url": B.url, "clave": "B_API_KEY"}},
                   "cadena": [{"proveedor": "a", "id": "a1"}] + ([{"proveedor": "a", "id": "a2"}] if a2 else []) + [{"proveedor": "b", "id": "b1", "contexto": 60000}]},
                  open(f"{d}/modelos.json", "w"))
        open(f"{d}/claves.env", "w").write("A_API_KEY=k-a\nB_API_KEY=k-b\n")
        env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
        p = subprocess.Popen([sys.executable, PROXY], env={**env, "ELMONO_CONF": d, "ELMONO_ESTADO": f"{d}/estado", "ELMONO_PUERTO": str(PUERTO)}, stderr=subprocess.DEVNULL)
        try:
            for _ in range(80):
                try:
                    socket.create_connection(("127.0.0.1", PUERTO), 1).close()
                    break
                except OSError:
                    time.sleep(0.05)
            f(d)
            print(f"ok    {nombre}")
        except Exception as e:
            fallos.append(nombre)
            print(f"FALLA {nombre}: {type(e).__name__} {str(e)[:300]}")
        finally:
            p.kill()
            p.wait()
    return deco


@caso("Gemini con clave mala (400): se aparta el proveedor entero, no se prueba modelo a modelo", [GEMINI_CLAVE], a2=True)
def _(d):
    for _ in range(2):
        s, t = pedir()
        assert s == 200 and "SEGUNDO" in t, (s, t)
    assert len(A.vistas) == 1, f"{len(A.vistas)} peticiones con una clave que ya se sabía mala"


for nombre, r in (("OpenRouter", OPENROUTER_CLAVE), ("Cerebras", CEREBRAS_CLAVE)):
    @caso(f"{nombre} con clave mala (401): una sola petición y al siguiente", [r], a2=True)
    def _(d):
        assert pedir()[0] == 200 and pedir()[0] == 200 and len(A.vistas) == 1, len(A.vistas)


@caso("al cambiar la clave mala se vuelve a usar en el momento, sin esperar 6 h", [CEREBRAS_CLAVE, BIEN], b=[[delta({"content": "OTRO"}, "stop"), FIN]])
def _(d):
    assert "OTRO" in pedir()[1]
    open(f"{d}/claves.env", "w").write("A_API_KEY=k-buena\nB_API_KEY=k-b\n")
    assert "SEGUNDO" in pedir()[1]


@caso("OpenRouter manda un 429 dentro de un 200: pasa al siguiente sin enseñar nada roto", [[ESPERA, ESPERA, ev(OPENROUTER_ERROR)]])
def _(d):
    s, t = pedir()
    assert s == 200 and "SEGUNDO" in t and "Rate limit" not in t, (s, t)
    pedir()
    assert len(A.vistas) == 1, "no lo ha aparcado"


@caso("lo mismo sin streaming (cuerpo {error} con 200)", [(200, "application/json", b'{"error":{"code":502,"message":"Provider returned error"}}')],
      b=[(200, "application/json", b'{"choices":[{"message":{"role":"assistant","content":"SEGUNDO"}}]}')])
def _(d):
    s, t = pedir(stream=False)
    assert s == 200 and "SEGUNDO" in t, (s, t)


@caso("respuesta vacía con 200 (solo rol y stop): pasa al siguiente", [[delta({"role": "assistant", "content": ""}), delta({}, "stop"), FIN]])
def _(d):
    s, t = pedir()
    assert s == 200 and "SEGUNDO" in t, (s, t)


@caso("cortada antes del primer texto: pasa al siguiente", [[delta({"role": "assistant"}), "CORTE"]])
def _(d):
    s, t = pedir()
    assert s == 200 and "SEGUNDO" in t, (s, t)


@caso("cortada a mitad: el cliente se entera y el reintento va a otro modelo", [[delta({"content": "media resp"}), "CORTE"]])
def _(d):
    s, t = pedir()
    assert s == "IncompleteRead" and "media resp" in t, f"dada por completa: {s} {t}"
    s, t = pedir()
    assert s == 200 and "SEGUNDO" in t, (s, t)


@caso("error a mitad del stream: no se da por completa", [[delta({"content": "media"}), ev(OPENROUTER_ERROR)]])
def _(d):
    assert pedir()[0] == "IncompleteRead"


EMOJI = delta({"content": "añil 😀 日本"})
@caso("paquetes que parten un carácter y un evento por cualquier byte: llega idéntico",
      [[EMOJI[i:i + 1] for i in range(len(EMOJI))] + [delta({}, "stop"), FIN]])
def _(d):
    s, t = pedir()
    assert s == 200 and t.encode() == EMOJI + delta({}, "stop") + FIN, t


@caso("herramientas en paralelo con índices buenos: pasan sin tocar un byte",
      [[delta({"tool_calls": [tool(0, "x", "leer", '{"r":')]}), delta({"tool_calls": [{"index": 0, "function": {"arguments": '"a"}'}}]}),
        delta({"tool_calls": [tool(1, "y", "leer", '{"r":"b"}')]}), delta({}, "tool_calls"), FIN]])
def _(d):
    s, t = pedir()
    assert s == 200 and t.encode() == b"".join(A.guion[0]), t


@caso("herramientas en paralelo, todas con índice 0: se separan y no se mezclan los argumentos",
      [[delta({"tool_calls": [tool(0, "x", "leer", '{"r":"a"}')]}), delta({"tool_calls": [tool(0, "y", "leer", '{"r":')]}),
        delta({"tool_calls": [{"index": 0, "function": {"arguments": '"b"}'}}]}), delta({}, "tool_calls"), FIN]])
def _(d):
    juntas = {}
    for l in pedir()[1].splitlines():
        if l.startswith("data: {"):
            for tc in json.loads(l[6:])["choices"][0]["delta"].get("tool_calls", []):
                juntas[tc["index"]] = juntas.get(tc["index"], "") + tc["function"]["arguments"]
    assert juntas == {0: '{"r":"a"}', 1: '{"r":"b"}'}, juntas


HILO = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "", "tool_calls": [tool(0, "x", "leer", "{}"), tool(1, "z", "leer", "{}")]},
        {"role": "tool", "tool_call_id": "x", "content": "1"}, {"role": "tool", "tool_call_id": "z", "content": "2"}]
FIRMADA = {"extra_content": {"google": {"thought_signature": "FIRMA-X"}}}


@caso("Google pide firmas de razonamiento: repite con la suya y la de relleno", [
      [delta({"tool_calls": [tool(0, "x", "leer", "{}", **FIRMADA)]}), delta({}, "tool_calls"), FIN],
      (400, "application/json", b'[{"error":{"code":400,"message":"Function call is missing a thought_signature in functionCall parts."}}]'), BIEN], conf_a={"firmas": True})
def _(d):
    pedir()
    s, t = pedir(messages=HILO)
    assert s == 200 and "SEGUNDO" in t and len(A.vistas) == 3 and not B.vistas, (s, t, len(A.vistas))
    assert "extra_content" not in json.dumps(A.vistas[1]), "no debe añadir nada si no se lo piden"
    f = [tc["extra_content"]["google"]["thought_signature"] for tc in A.vistas[2]["messages"][1]["tool_calls"]]
    assert f == ["FIRMA-X", "skip_thought_signature_validator"], f


@caso("el campo extra_content de Google no llega a otro proveedor", [BIEN])
def _(d):
    pedir(messages=[HILO[0], {**HILO[1], "tool_calls": [tool(0, "x", "leer", "{}", **FIRMADA)]}, HILO[2]])
    tc = A.vistas[0]["messages"][1]["tool_calls"][0]
    assert "extra_content" not in tc and tc["id"] == "x", tc


@caso("cuenta lo que se pide de respuesta: no manda a uno de 60 k algo que no cabe", [(503, "text/plain", b"x")])
def _(d):
    s, t = pedir(messages=[{"role": "user", "content": "x" * 175000}], max_tokens=16000)
    assert s == 400 and "de respuesta" in t and not B.vistas, (s, t[:300])


@caso("una web abierta en el navegador no puede gastar el cupo ni leer nada", [BIEN])
def _(d):
    assert pedir(cab={"Origin": "https://malo.example"})[0] == 403 and pedir(cab={"Host": "malo.example"})[0] == 403 and not A.vistas


@caso("modelos.json del usuario con una coma de más: sigue con el de serie", [BIEN])
def _(d):
    open(f"{d}/modelos.json", "w").write('{"proveedores": {}, "cadena": [],}')
    est = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PUERTO}/estado", timeout=5))
    assert any(m["modelo"].startswith("gemini/") for m in est["modelos"]), est


@caso("sin ninguna clave, lo dice", [BIEN])
def _(d):
    open(f"{d}/claves.env", "w").write("")
    s, t = pedir()
    assert s == 400 and "elmono claves" in t and "ninguna clave" in t, t


print(f"\n{len(fallos)} fallan" if fallos else "\nOK")
sys.exit(bool(fallos))
