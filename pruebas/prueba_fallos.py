#!/usr/bin/env python3
"""Casos borde del proxy que la prueba de reparto no cubre: cómo se leen los
errores de cada proveedor, esperas cortas, peticiones raras y /estado.

Puerto del proxy en ELMONO_PRUEBA_PUERTO (por defecto 4198); los falsos usan
los siguientes."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUERTO = int(os.environ.get("ELMONO_PRUEBA_PUERTO", "4198"))
_siguiente = [PUERTO + 1]
TMP = tempfile.mkdtemp()

# El módulo lee el directorio de estado al importarse: apuntarlo a un temporal antes.
os.environ["ELMONO_ESTADO"] = f"{TMP}/estado-modulo"
os.environ["ELMONO_CONF"] = f"{TMP}/conf-modulo"
_spec = importlib.util.spec_from_file_location("elmono_proxy", f"{RAIZ}/elmono-proxy.py")
ep = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ep)

fallos = []


def caso(nombre):
    def deco(f):
        try:
            f()
            print(f"ok    {nombre}")
        except AssertionError as e:
            fallos.append(nombre)
            print(f"FALLA {nombre}: {e}")
        return f
    return deco


# ------------------------------------------------------------ interpretar_fallo

CEREBRAS = {"reinicio": "UTC"}


@caso("429 de Cerebras por tokens por minuto es cupo, no techo de tamaño")
def _():
    cuerpo = (b'{"message":"Tokens per minute limit exceeded - too many tokens processed.",'
              b'"type":"too_many_tokens_error","param":"quota","code":"token_quota_exceeded"}')
    a_quien, hasta, motivo = ep.interpretar_fallo(429, {"retry-after": "20"}, cuerpo, CEREBRAS)
    assert a_quien == "modelo", (a_quien, motivo)
    assert 15 < hasta - ep.ahora() < 25, hasta - ep.ahora()


@caso("429 de Cerebras por tokens del día aparca hasta medianoche")
def _():
    cuerpo = (b'{"message":"Tokens per day limit exceeded - too many tokens processed.",'
              b'"type":"too_many_tokens_error","param":"quota","code":"token_quota_exceeded"}')
    a_quien, hasta, motivo = ep.interpretar_fallo(429, {}, cuerpo, CEREBRAS)
    assert a_quien == "modelo" and "diario" in motivo, (a_quien, motivo)
    assert hasta >= ep.proxima_medianoche("UTC") - 1


@caso("413 de verdad sigue siendo techo")
def _():
    cuerpo = b'{"error":{"message":"Request too large for model on tokens per minute (TPM): Limit 8000"}}'
    assert ep.interpretar_fallo(413, {}, cuerpo, CEREBRAS)[0] == "techo"


@caso("400 por contexto largo sigue siendo techo")
def _():
    cuerpo = b'{"error":{"message":"This model\'s maximum context length is 65536 tokens"}}'
    assert ep.interpretar_fallo(400, {}, cuerpo, CEREBRAS)[0] == "techo"


@caso("retry-after con fecha HTTP no rompe y usa 30 s")
def _():
    a_quien, hasta, _m = ep.interpretar_fallo(429, {"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}, b"{}", CEREBRAS)
    assert a_quien == "modelo" and 25 < hasta - ep.ahora() < 35


@caso("«try again in 1m30s» se lee como 90 s")
def _():
    _a, hasta, _m = ep.interpretar_fallo(429, {}, b'{"error":{"message":"Please try again in 1m30s."}}', CEREBRAS)
    assert 85 < hasta - ep.ahora() < 95, hasta - ep.ahora()


@caso("x-ratelimit-reset en milisegundos (OpenRouter)")
def _():
    reset = str(int((ep.ahora() + 40) * 1000))
    _a, hasta, _m = ep.interpretar_fallo(429, {"x-ratelimit-reset": reset}, b"{}", {"reinicio": "UTC"})
    assert 35 < hasta - ep.ahora() < 45, hasta - ep.ahora()


@caso("401 aparca el proveedor entero")
def _():
    assert ep.interpretar_fallo(401, {}, b"{}", CEREBRAS)[0] == "proveedor"


# ------------------------------------------------------------ por_que_no

@caso("aparcado por minuto da una espera corta para que el proxy espere")
def _():
    ep.estado.aparcado.clear()
    m, prov = {"proveedor": "p", "id": "m1"}, {"reinicio": "UTC"}
    ep.estado.aparcar("p/m1", ep.ahora() + 12, "429 por minuto")
    no = ep.por_que_no(m, prov, {}, 10)
    assert no and 10 < no[1] <= 13, no


@caso("aparcado hasta medianoche no da espera")
def _():
    ep.estado.aparcado.clear()
    m, prov = {"proveedor": "p", "id": "m1"}, {"reinicio": "UTC"}
    ep.estado.aparcar("p/m1", ep.proxima_medianoche("UTC"), "429 cupo diario")
    no = ep.por_que_no(m, prov, {}, 10)
    assert no and no[1] == 0, no


@caso("rpd del modelo y tpd cortan")
def _():
    ep.estado.aparcado.clear()
    ep.estado.dia.clear()
    m, prov = {"proveedor": "p", "id": "m2", "rpd": 2, "tpd": 1000}, {"reinicio": "UTC"}
    assert ep.por_que_no(m, prov, {}, 100) is None
    ep.estado.apuntar("p/m2", "UTC", 100)
    assert ep.por_que_no(m, prov, {}, 950)[0] == "tokens del día gastados"
    ep.estado.apuntar("p/m2", "UTC", 100)
    assert ep.por_que_no(m, prov, {}, 1)[0] == "cupo diario gastado"


@caso("el contador del día vuelve a cero al cambiar de fecha")
def _():
    ep.estado.dia["p/m3"] = {"fecha": "2000-01-01", "peticiones": 999, "tokens": 999}
    m, prov = {"proveedor": "p", "id": "m3", "rpd": 5}, {"reinicio": "UTC"}
    assert ep.por_que_no(m, prov, {}, 1) is None


# ------------------------------------------------------------ proxy de verdad

golpes = {}


def falso(nombre, respuestas):
    """Servidor falso que va devolviendo `respuestas` en orden (la última se repite).
    Cada respuesta: (status, cabeceras, cuerpo) o "ok" para un 200 en streaming."""
    def siguiente():
        n = golpes.get(nombre, 0)
        golpes[nombre] = n + 1
        return respuestas[min(n, len(respuestas) - 1)]

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            r = siguiente()
            if r == "ok":
                d = b'data: {"choices":[{"delta":{"content":"hola"}}]}\n\ndata: [DONE]\n\n'
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
            else:
                status, cabs, d = r
                self.send_response(status)
                for k, v in cabs.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(d)))
            self.end_headers()
            self.wfile.write(d)

    s = ThreadingHTTPServer(("127.0.0.1", _siguiente[0]), H)
    _siguiente[0] += 1
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{s.server_port}/v1"


def arrancar(conf, nombre):
    d = f"{TMP}/{nombre}"
    os.makedirs(d)
    json.dump(conf, open(f"{d}/modelos.json", "w"))
    open(f"{d}/claves.env", "w").write("A_API_KEY=k-a\nB_API_KEY=k-b\n")
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    env.update(ELMONO_CONF=d, ELMONO_ESTADO=f"{d}/estado", ELMONO_PUERTO=str(PUERTO))
    p = subprocess.Popen([sys.executable, f"{RAIZ}/elmono-proxy.py"], env=env, stderr=subprocess.DEVNULL)
    for _ in range(80):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PUERTO}/v1/models", timeout=1)
            return p
        except OSError:
            time.sleep(0.1)
    p.kill()
    raise SystemExit("el proxy no arranca")


def post(cuerpo_bytes, timeout=30):
    req = urllib.request.Request(f"http://127.0.0.1:{PUERTO}/v1/chat/completions", data=cuerpo_bytes,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


HOLA = json.dumps({"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hola"}]}).encode()


def con_proxy(conf, nombre, f):
    p = arrancar(conf, nombre)
    try:
        f()
    finally:
        p.terminate()
        p.wait()


@caso("si el único modelo está aparcado unos segundos por minuto, el proxy espera y responde")
def _():
    url = falso("corto", [(429, {"retry-after": "2"}, b'{"error":{"message":"rate limited"}}'), "ok"])
    conf = {"proveedores": {"a": {"url": url, "clave": "A_API_KEY"}},
            "cadena": [{"proveedor": "a", "id": "a-1"}]}

    def cuerpo():
        status, texto = post(HOLA)
        assert status == 200 and "[DONE]" in texto, (status, texto[:300])
        assert golpes["corto"] == 2, golpes
    con_proxy(conf, "espera", cuerpo)


@caso("un 429 de tokens por minuto no deja el modelo vetado para siempre")
def _():
    cuerpo_429 = b'{"message":"Tokens per minute limit exceeded - too many tokens processed.","type":"too_many_tokens_error"}'
    url = falso("tpm", [(429, {"retry-after": "1"}, cuerpo_429), "ok"])
    conf = {"proveedores": {"a": {"url": url, "clave": "A_API_KEY"}},
            "cadena": [{"proveedor": "a", "id": "a-1"}]}

    def cuerpo():
        status, texto = post(HOLA)
        assert status == 200, (status, texto[:300])
        estado = json.load(open(f"{TMP}/tpm/estado/estado.json"))
        assert not estado.get("techo"), estado.get("techo")
    con_proxy(conf, "tpm", cuerpo)


@caso("un cuerpo JSON que no es un objeto recibe un 400 legible")
def _():
    url = falso("nunca", ["ok"])
    conf = {"proveedores": {"a": {"url": url, "clave": "A_API_KEY"}},
            "cadena": [{"proveedor": "a", "id": "a-1"}]}

    def cuerpo():
        for raro in (b"[1, 2]", b'"hola"', b"null"):
            try:
                status, texto = post(raro, timeout=5)
            except OSError as e:
                raise AssertionError(f"{raro!r}: conexión rota sin respuesta ({e})")
            assert status == 400 and "error" in texto, (raro, status, texto[:200])
        assert golpes.get("nunca", 0) == 0
    con_proxy(conf, "raro", cuerpo)


@caso("/estado no da por libre un modelo cuyo proveedor no existe")
def _():
    url = falso("bien", ["ok"])
    conf = {"proveedores": {"a": {"url": url, "clave": "A_API_KEY"}},
            "cadena": [{"proveedor": "erratas", "id": "x"}, {"proveedor": "a", "id": "a-1"}]}

    def cuerpo():
        est = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PUERTO}/estado", timeout=5))
        filas = {f["modelo"]: f for f in est["modelos"]}
        assert not filas["erratas/x"]["libre"], filas["erratas/x"]
        assert filas["a/a-1"]["libre"]
    con_proxy(conf, "erratas", cuerpo)


@caso("una caída de red no hace esperar al usuario antes del aviso")
def _():
    # Puerto cerrado: falla al conectar. Aparcar 60 s está bien, pero no esperar a que vuelva.
    conf = {"proveedores": {"a": {"url": f"http://127.0.0.1:{_siguiente[0] + 5}/v1", "clave": "A_API_KEY"}},
            "cadena": [{"proveedor": "a", "id": "a-1"}]}

    def cuerpo():
        t = time.time()
        status, texto = post(HOLA, timeout=20)
        assert status == 400 and "elmono_sin_cupo" in texto, (status, texto[:200])
        assert time.time() - t < 5, time.time() - t
    con_proxy(conf, "red", cuerpo)


# ------------------------------------------------------------ elmono (bash)

@caso("«elmono actualizar» no dice «Hecho.» si git pull falla")
def _():
    d = f"{TMP}/sin-git"
    os.makedirs(d)
    subprocess.run(["cp", f"{RAIZ}/elmono", d], check=True)
    env = dict(os.environ, ELMONO_CONF=f"{d}/conf", ELMONO_ESTADO=f"{d}/estado", ELMONO_PUERTO=str(PUERTO))
    r = subprocess.run(["bash", f"{d}/elmono", "actualizar"], env=env, capture_output=True, text=True, timeout=20)
    assert "Hecho." not in r.stdout and r.returncode != 0, (r.returncode, r.stdout, r.stderr[-200:])


if __name__ == "__main__":
    print()
    if fallos:
        print(f"{len(fallos)} FALLAN")
        sys.exit(1)
    print("OK")
