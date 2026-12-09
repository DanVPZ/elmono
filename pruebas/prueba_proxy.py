#!/usr/bin/env python3
"""Prueba del reparto con proveedores falsos: cupo diario, techo de tamaño,
caída 5xx, clave ausente, streaming y persistencia del estado."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
golpes = {}
# Puerto del proxy; los falsos usan los siguientes si se fija, o uno libre cualquiera si no.
PUERTO = int(os.environ.get("ELMONO_PRUEBA_PUERTO", "4199"))
_siguiente = [PUERTO + 1 if "ELMONO_PRUEBA_PUERTO" in os.environ else 0]


def falso(comportamiento):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            cuerpo = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            golpes[comportamiento] = golpes.get(comportamiento, 0) + 1
            assert self.headers.get("Authorization", "").startswith("Bearer k-"), self.headers
            if comportamiento == "diario":
                d = json.dumps([{"error": {"code": 429, "message": "Quota exceeded for metric generate_content_free_tier_requests, limit: 50",
                                           "details": [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
                                                       {"retryDelay": "41s"}]}}]).encode()
                self.send_response(429)
            elif comportamiento == "grande":
                d = b'{"error":{"message":"Request too large for model on tokens per minute (TPM): Limit 8000"}}'
                self.send_response(413)
            elif comportamiento == "caido":
                d = b'{"error":"upstream"}'
                self.send_response(503)
            else:
                assert cuerpo["model"] == "bueno-1" and cuerpo["stream"] is True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for i in range(3):
                    self.wfile.write(f'data: {{"choices":[{{"delta":{{"content":"t{i}"}}}}]}}\n\n'.encode())
                    self.wfile.flush()
                    time.sleep(0.05)
                self.wfile.write(b"data: [DONE]\n\n")
                return
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(d)))
            self.end_headers()
            self.wfile.write(d)
    s = ThreadingHTTPServer(("127.0.0.1", _siguiente[0]), H)
    if _siguiente[0]:
        _siguiente[0] += 1
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{s.server_port}/v1"


def main():
    tmp = tempfile.mkdtemp()
    conf = {
        "proveedores": {
            "sinclave": {"url": "http://127.0.0.1:9/v1", "clave": "NADIE_API_KEY"},
            "diario": {"url": falso("diario"), "clave": "D_API_KEY", "reinicio": "America/Los_Angeles"},
            "grande": {"url": falso("grande"), "clave": "G_API_KEY"},
            "caido": {"url": falso("caido"), "clave": "C_API_KEY"},
            "bueno": {"url": falso("bueno"), "clave": "B_API_KEY"},
        },
        "cadena": [
            {"proveedor": "sinclave", "id": "x"},
            {"proveedor": "diario", "id": "diario-1"},
            {"proveedor": "grande", "id": "grande-1"},
            {"proveedor": "caido", "id": "caido-1"},
            {"proveedor": "bueno", "id": "bueno-1"},
        ],
    }
    json.dump(conf, open(f"{tmp}/modelos.json", "w"))
    open(f"{tmp}/claves.env", "w").write("D_API_KEY=k-d\nG_API_KEY=k-g\nC_API_KEY=k-c\nB_API_KEY=k-b\n")
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    env.update(ELMONO_CONF=tmp, ELMONO_ESTADO=f"{tmp}/estado", ELMONO_PUERTO=str(PUERTO))

    def arrancar():
        p = subprocess.Popen([sys.executable, f"{RAIZ}/elmono-proxy.py"], env=env, stderr=subprocess.PIPE)
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{PUERTO}/v1/models", timeout=1)
                return p
            except OSError:
                time.sleep(0.1)
        raise SystemExit("el proxy no arranca")

    def pedir():
        req = urllib.request.Request(f"http://127.0.0.1:{PUERTO}/v1/chat/completions",
                                     data=json.dumps({"model": "auto", "stream": True,
                                                      "messages": [{"role": "user", "content": "hola"}]}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode()

    p = arrancar()
    try:
        out = pedir()
        assert "t0" in out and "t2" in out and "[DONE]" in out, out
        assert golpes == {"diario": 1, "grande": 1, "caido": 1, "bueno": 1}, golpes
        print("1. primera petición cae en el bueno tras 3 fallos:", golpes)

        out = pedir()
        assert golpes == {"diario": 1, "grande": 1, "caido": 1, "bueno": 2}, golpes
        print("2. segunda petición ya no toca a los aparcados:", golpes)

        est = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PUERTO}/estado"))
        filas = {f["modelo"]: f for f in est["modelos"]}
        assert filas["sinclave/x"]["motivo"] == "sin clave"
        assert "cupo diario" in filas["diario/diario-1"]["motivo"], filas["diario/diario-1"]
        assert filas["bueno/bueno-1"]["libre"] and filas["bueno/bueno-1"]["hoy_peticiones"] == 2
        print("3. /estado:", {k: (v["libre"], v["motivo"], v["vuelve"]) for k, v in filas.items()})
    finally:
        p.terminate()
        p.wait()

    # Reinicio: el aparcamiento diario sobrevive, el de 5xx (60 s) también mientras dure.
    p = arrancar()
    try:
        pedir()
        assert golpes["diario"] == 1 and golpes["bueno"] == 3, golpes
        print("4. tras reiniciar el proxy recuerda lo aparcado:", golpes)
    finally:
        p.terminate()
        p.wait()
    print("OK")


if __name__ == "__main__":
    main()
