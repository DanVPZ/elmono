#!/usr/bin/env python3
"""elmono-proxy: un único modelo «auto» compatible con OpenAI que reparte las
peticiones entre proveedores gratis, en orden de calidad, respetando sus cupos.

Solo librería estándar: tiene que arrancar en un CachyOS recién instalado o en
el USB live sin instalar nada.

- Prueba la cadena de `modelos.json` en orden.
- 429/402/5xx/«demasiado grande» -> aparca ese modelo (o el proveedor entero)
  hasta que su cupo vuelva, leyendo retry-after, retryDelay o el reinicio diario.
- Lleva su propio contador por minuto y por día para no gastar peticiones en
  modelos que ya sabe agotados.
- Se salta los modelos cuyo contexto o TPM no aguanta el tamaño de la petición.
- GET /estado devuelve qué modelo está libre y cuánto se ha gastado.
"""
import datetime
import http.client
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

AQUI = os.path.dirname(os.path.realpath(__file__))
CONF = os.environ.get("ELMONO_CONF", os.path.expanduser("~/.config/elmono"))
ESTADO_DIR = os.environ.get("ELMONO_ESTADO", os.path.expanduser("~/.local/state/elmono"))
PUERTO = int(os.environ.get("ELMONO_PUERTO", "4141"))
FICHERO_ESTADO = os.path.join(ESTADO_DIR, "estado.json")
FICHERO_LOG = os.path.join(ESTADO_DIR, "proxy.log")

candado = threading.Lock()


def log(msg):
    linea = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(linea, file=sys.stderr, flush=True)
    try:
        with open(FICHERO_LOG, "a") as f:
            f.write(linea + "\n")
    except OSError:
        pass


def leer_json(ruta, defecto):
    try:
        with open(ruta) as f:
            return json.load(f)
    except (OSError, ValueError):
        return defecto


def cargar_modelos():
    # El del usuario manda sobre el del repo, para que pueda reordenar sin tocar git.
    propio = os.path.join(CONF, "modelos.json")
    return leer_json(propio if os.path.exists(propio) else os.path.join(AQUI, "modelos.json"), {})


def cargar_claves():
    claves = {}
    try:
        with open(os.path.join(CONF, "claves.env")) as f:
            for linea in f:
                linea = linea.strip()
                if linea and not linea.startswith("#") and "=" in linea:
                    k, v = linea.split("=", 1)
                    claves[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    for k, v in os.environ.items():
        if k.endswith("_API_KEY"):
            claves.setdefault(k, v)
    return claves


# ---------------------------------------------------------------- estado

def ahora():
    return time.time()


def dia_de(zona):
    return datetime.datetime.now(ZoneInfo(zona or "UTC")).strftime("%Y-%m-%d")


def proxima_medianoche(zona):
    tz = ZoneInfo(zona or "UTC")
    n = datetime.datetime.now(tz)
    manana = (n + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    return manana.timestamp()


class Estado:
    """Contadores y aparcamientos. Se guarda en disco para sobrevivir reinicios."""

    def __init__(self):
        d = leer_json(FICHERO_ESTADO, {})
        self.aparcado = d.get("aparcado", {})      # clave -> {"hasta": ts, "motivo": str}
        self.dia = d.get("dia", {})                # clave -> {"fecha": str, "peticiones": n, "tokens": n}
        self.minuto = {}                           # clave -> [ts, ...] (en memoria)
        self.ultimo = d.get("ultimo")              # último modelo que respondió
        self.techo = d.get("techo", {})            # clave -> tokens a partir de los que dijo «demasiado grande»

    def guardar(self):
        os.makedirs(ESTADO_DIR, exist_ok=True)
        tmp = FICHERO_ESTADO + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"aparcado": self.aparcado, "dia": self.dia, "ultimo": self.ultimo, "techo": self.techo}, f, indent=1)
        os.replace(tmp, FICHERO_ESTADO)

    def aparcar(self, clave, hasta, motivo):
        prev = self.aparcado.get(clave, {}).get("hasta", 0)
        if hasta > prev:
            self.aparcado[clave] = {"hasta": hasta, "motivo": motivo}
            mins = (hasta - ahora()) / 60
            log(f"aparcado {clave} {mins:.1f} min: {motivo}")
        self.guardar()

    def aparcado_hasta(self, clave):
        a = self.aparcado.get(clave)
        if a and a["hasta"] > ahora():
            return a["hasta"]
        return 0

    def gasto_dia(self, clave, zona):
        d = self.dia.get(clave)
        if not d or d["fecha"] != dia_de(zona):
            return {"fecha": dia_de(zona), "peticiones": 0, "tokens": 0}
        return d

    def apuntar(self, clave, zona, tokens):
        d = self.gasto_dia(clave, zona)
        d["peticiones"] += 1
        d["tokens"] += tokens
        self.dia[clave] = d
        self.minuto.setdefault(clave, []).append(ahora())

    def en_ultimo_minuto(self, clave):
        lista = [t for t in self.minuto.get(clave, []) if t > ahora() - 60]
        self.minuto[clave] = lista
        return lista


estado = Estado()


# ---------------------------------------------------------------- decidir

def estimar_tokens(cuerpo_bytes):
    # ~3,5 caracteres por token en JSON con código: más vale pasarse que quedarse corto.
    return int(len(cuerpo_bytes) / 3.5)


def por_que_no(m, prov, claves, tokens):
    """Motivo por el que este modelo no vale ahora, o None si vale.
    Devuelve (motivo, espera_segundos) donde espera>0 si basta con esperar un poco."""
    nombre_prov = m["proveedor"]
    if prov.get("clave") and not claves.get(prov["clave"]):
        return ("sin clave", 0)
    if m.get("contexto") and tokens > m["contexto"] * 0.9:
        return (f"contexto {m['contexto']} corto para ~{tokens}", 0)
    if m.get("tpm") and tokens > m["tpm"]:
        return (f"petición ~{tokens} tokens > TPM {m['tpm']}", 0)
    techo = estado.techo.get(f"{nombre_prov}/{m['id']}")
    if techo and tokens >= techo:
        return (f"ya dijo que ~{techo} tokens era demasiado", 0)
    for clave in (nombre_prov, f"{nombre_prov}/{m['id']}"):
        h = estado.aparcado_hasta(clave)
        if h:
            motivo = estado.aparcado[clave]["motivo"]
            # Un 429 por minuto vuelve en segundos: que el proxy espere en vez de rendirse.
            espera = h - ahora() if motivo.startswith("429 por minuto") else 0
            return (f"aparcado ({motivo})", espera)
    zona = prov.get("reinicio", "UTC")
    clave_m = f"{nombre_prov}/{m['id']}"
    g = estado.gasto_dia(clave_m, zona)
    if m.get("rpd") and g["peticiones"] >= m["rpd"]:
        return ("cupo diario gastado", 0)
    if m.get("tpd") and g["tokens"] + tokens > m["tpd"]:
        return ("tokens del día gastados", 0)
    if prov.get("rpd"):
        gp = estado.gasto_dia(nombre_prov, zona)
        if gp["peticiones"] >= prov["rpd"]:
            return ("cupo diario del proveedor gastado", 0)
    if m.get("rpm"):
        recientes = estado.en_ultimo_minuto(clave_m)
        if len(recientes) >= m["rpm"]:
            return ("límite por minuto", max(1, 61 - (ahora() - recientes[0])))
    return None


def interpretar_fallo(status, cabeceras, cuerpo, prov):
    """Decide cuánto aparcar y a quién (modelo o proveedor entero)."""
    texto = cuerpo.decode("utf-8", "replace")[:4000]
    bajo = texto.lower()
    zona = prov.get("reinicio", "UTC")
    espera = None

    ra = cabeceras.get("retry-after")
    if ra:
        try:
            espera = float(ra)
        except ValueError:
            pass
    m = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', texto)
    if m:
        espera = float(m.group(1))
    m = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m)?([\d.]+)s", texto)
    if m:
        espera = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3))
    rst = cabeceras.get("x-ratelimit-reset")
    if rst and rst.isdigit():
        v = int(rst)
        v = v / 1000 if v > 1e11 else v
        if v > ahora():
            espera = v - ahora()

    diario = any(s in bajo for s in ("perday", "per day", "per-day", "daily", "tokens per day", "(tpd)", "(rpd)",
                                      "free-models-per-day"))
    sin_cupo = '"limit": 0' in bajo or "limit: 0" in bajo

    if status == 402 or (status in (403, 429) and ("insufficient" in bajo or "credits" in bajo)):
        return ("proveedor", proxima_medianoche(zona), f"{status} sin crédito")
    if status in (401, 403):
        return ("proveedor", ahora() + 6 * 3600, f"{status} clave rechazada")
    # Un 429 es cupo agotado aunque hable de tokens (Cerebras: «too many tokens processed»
    # por minuto o por día); tratarlo como techo vetaría el modelo para siempre.
    if status == 413 or status != 429 and any(x in bajo for x in ("too large", "context length", "maximum context",
                                                 "context size", "context window", "too many tokens",
                                                 "reduce the length")):
        return ("techo", 0, f"{status} petición demasiado grande")
    if status == 429:
        if diario or sin_cupo:
            return ("modelo", max(proxima_medianoche(zona), ahora() + (espera or 0)), "429 cupo diario")
        return ("modelo", ahora() + min(max(espera or 30, 5), 3600), "429 por minuto")
    if status >= 500:
        return ("modelo", ahora() + 60, f"{status} caído")
    if status == 404:
        return ("modelo", ahora() + 24 * 3600, "404 modelo no existe")
    return ("nada", 0, f"{status}")


# ---------------------------------------------------------------- red

def conectar(url_base):
    u = urllib.parse.urlsplit(url_base)
    if u.scheme == "https":
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=300,
                                        context=ssl.create_default_context())
    else:
        c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=300)
    return c, u.path.rstrip("/")


def pedir(prov, clave_api, ruta, cuerpo):
    c, base = conectar(prov["url"])
    cab = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if clave_api:
        cab["Authorization"] = f"Bearer {clave_api}"
    cab.update(prov.get("cabeceras", {}))
    c.request("POST", base + ruta, body=cuerpo, headers=cab)
    return c, c.getresponse()


class Manejador(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def responder_json(self, status, obj):
        datos = json.dumps(obj, ensure_ascii=False, indent=1).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(datos)))
        self.end_headers()
        self.wfile.write(datos)

    def do_GET(self):
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            return self.responder_json(200, {"object": "list", "data": [
                {"id": "auto", "object": "model", "owned_by": "elmono"}]})
        if self.path.rstrip("/") == "/estado":
            return self.responder_json(200, resumen_estado())
        self.responder_json(404, {"error": {"message": "no existe"}})

    def do_POST(self):
        largo = int(self.headers.get("Content-Length") or 0)
        crudo = self.rfile.read(largo)
        ruta = urllib.parse.urlsplit(self.path).path
        if ruta.startswith("/v1"):
            ruta = ruta[3:]
        if ruta != "/chat/completions":
            return self.responder_json(404, {"error": {"message": f"elmono solo sirve /chat/completions, no {ruta}"}})
        try:
            peticion = json.loads(crudo)
        except ValueError:
            return self.responder_json(400, {"error": {"message": "JSON inválido"}})
        if not isinstance(peticion, dict):
            return self.responder_json(400, {"error": {"message": "la petición tiene que ser un objeto JSON"}})
        self.repartir(peticion)

    def repartir(self, peticion):
        conf = cargar_modelos()
        claves = cargar_claves()
        provs = conf.get("proveedores", {})
        cadena = conf.get("cadena", [])
        intentos = []
        limite = ahora() + 120  # como mucho dos minutos esperando a que se libere un límite por minuto

        while True:
            espera_min = None
            for m in cadena:
                prov = provs.get(m["proveedor"])
                if not prov:
                    continue
                cuerpo_dict = dict(peticion, model=m["id"])
                for k in prov.get("quitar", []):
                    cuerpo_dict.pop(k, None)
                cuerpo = json.dumps(cuerpo_dict).encode()
                tokens = estimar_tokens(cuerpo)
                with candado:
                    no = por_que_no(m, prov, claves, tokens)
                    if not no:
                        # Reservar el hueco antes de soltar el candado: dos peticiones
                        # a la vez no deben ver el mismo cupo libre.
                        clave_m = f"{m['proveedor']}/{m['id']}"
                        zona = prov.get("reinicio", "UTC")
                        estado.apuntar(clave_m, zona, tokens)
                        if prov.get("rpd"):
                            estado.apuntar(m["proveedor"], zona, 0)
                        estado.guardar()
                if no:
                    motivo, espera = no
                    if espera:
                        espera_min = espera if espera_min is None else min(espera_min, espera)
                    if motivo != "sin clave":
                        intentos.append(f"{m['proveedor']}/{m['id']}: {motivo}")
                    continue

                try:
                    conn, r = pedir(prov, claves.get(prov.get("clave") or ""), "/chat/completions", cuerpo)
                except (OSError, http.client.HTTPException) as e:
                    with candado:
                        estado.aparcar(f"{m['proveedor']}/{m['id']}", ahora() + 60, f"red: {e}")
                    intentos.append(f"{m['proveedor']}/{m['id']}: red {e}")
                    continue

                if r.status == 200:
                    log(f"OK {m['proveedor']}/{m['id']} ~{tokens} tok"
                        + (f" (saltados: {len(intentos)})" if intentos else ""))
                    with candado:
                        estado.ultimo = {"modelo": f"{m['proveedor']}/{m['id']}", "cuando": ahora()}
                        estado.guardar()
                    return self.reenviar(r, conn)

                cuerpo_err = r.read()
                conn.close()
                cabs = {k.lower(): v for k, v in r.getheaders()}
                a_quien, hasta, motivo = interpretar_fallo(r.status, cabs, cuerpo_err, prov)
                log(f"FALLO {m['proveedor']}/{m['id']} ~{tokens} tok {motivo}: {cuerpo_err[:300]!r}")
                if a_quien == "modelo" and motivo.startswith("429 por minuto"):
                    # Vuelve en segundos: cuenta para la espera corta de abajo.
                    espera = max(1, hasta - ahora())
                    espera_min = espera if espera_min is None else min(espera_min, espera)
                with candado:
                    if a_quien == "modelo":
                        estado.aparcar(f"{m['proveedor']}/{m['id']}", hasta, motivo)
                    elif a_quien == "proveedor":
                        estado.aparcar(m["proveedor"], hasta, motivo)
                    elif a_quien == "techo":
                        clave_m = f"{m['proveedor']}/{m['id']}"
                        estado.techo[clave_m] = min(estado.techo.get(clave_m, tokens), tokens)
                        estado.guardar()
                intentos.append(f"{m['proveedor']}/{m['id']}: {motivo}")
                if r.status == 400 and a_quien == "nada":
                    # Un 400 de verdad (petición mal formada para ese proveedor): seguimos
                    # con el siguiente, pero guardamos el texto por si ninguno la acepta.
                    intentos[-1] += f" {cuerpo_err[:200].decode('utf-8', 'replace')}"

            if espera_min and ahora() + espera_min < limite:
                log(f"todos ocupados por minuto, espero {espera_min:.0f} s")
                time.sleep(espera_min)
                intentos = []
                continue
            break

        aviso = ("elmono: no queda ningún modelo libre ahora mismo.\n"
                 + "\n".join(f"- {i}" for i in intentos[-12:])
                 + "\n\nOpciones: espera (mira `elmono estado`), añade claves con `elmono claves`,"
                   " o cambia a un modelo gratis de OpenCode Zen con /models (por ejemplo opencode/big-pickle).")
        log("SIN MODELOS: " + " | ".join(intentos))
        # 400 y no 429: con 429 o 5xx OpenCode reintenta una decena de veces antes de
        # enseñar el mensaje; las esperas cortas ya las hace el proxy arriba.
        self.responder_json(400, {"error": {"message": aviso, "type": "elmono_sin_cupo"}})

    def reenviar(self, r, conn):
        self.send_response(200)
        tipo = r.getheader("Content-Type", "application/json")
        self.send_header("Content-Type", tipo)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            while True:
                trozo = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
                if not trozo:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(trozo), trozo))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()


def resumen_estado():
    conf = cargar_modelos()
    claves = cargar_claves()
    provs = conf.get("proveedores", {})
    filas = []
    with candado:
        for m in conf.get("cadena", []):
            prov = provs.get(m["proveedor"], {})
            clave_m = f"{m['proveedor']}/{m['id']}"
            g = estado.gasto_dia(clave_m, prov.get("reinicio", "UTC"))
            # repartir() se salta los modelos de un proveedor que no está en «proveedores».
            no = por_que_no(m, prov, claves, 0) if prov else ("proveedor no definido en modelos.json", 0)
            hasta = max(estado.aparcado_hasta(clave_m), estado.aparcado_hasta(m["proveedor"]))
            filas.append({
                "modelo": clave_m,
                "nota": m.get("nota", ""),
                "libre": no is None,
                "motivo": no[0] if no else "",
                "vuelve": time.strftime("%H:%M", time.localtime(hasta)) if hasta else "",
                "hoy_peticiones": g["peticiones"],
                "rpd": m.get("rpd") or prov.get("rpd"),
                "hoy_tokens": g["tokens"],
                "tpd": m.get("tpd"),
            })
    return {"modelos": filas, "ultimo": estado.ultimo}


def imprimir_estado():
    import urllib.request
    d = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PUERTO}/estado", timeout=5))
    print(f"  {'modelo':52} {'hoy':>8}  estado")
    for f in d["modelos"]:
        hoy = str(f["hoy_peticiones"]) + (f"/{f['rpd']}" if f["rpd"] else "")
        if f["libre"]:
            est = "libre"
        else:
            est = f["motivo"] + (f", vuelve a las {f['vuelve']}" if f["vuelve"] else "")
        print(f"{'✔' if f['libre'] else '·'} {f['modelo']:52} {hoy:>8}  {est}")
    if d.get("ultimo"):
        print(f"\nÚltimo en responder: {d['ultimo']['modelo']}")


def main():
    if sys.argv[1:] == ["--estado"]:
        return imprimir_estado()
    os.makedirs(ESTADO_DIR, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PUERTO), Manejador)
    srv.daemon_threads = True
    log(f"elmono-proxy escuchando en 127.0.0.1:{PUERTO}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
