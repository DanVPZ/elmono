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
- No da por buena una respuesta hasta ver contenido: OpenRouter manda errores con
  HTTP 200 dentro del stream; mientras no se haya enviado nada, pasa al siguiente.
- GET /estado devuelve qué modelo está libre y cuánto se ha gastado.
"""
import datetime
import hashlib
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
            d = json.load(f)
            return d if isinstance(d, dict) else defecto
    except (OSError, ValueError):
        return defecto


def huella(clave):
    """Para saber si una clave ha cambiado sin guardarla en el estado."""
    return hashlib.sha256((clave or "").encode()).hexdigest()[:12]


def cargar_modelos():
    # El del usuario manda sobre el del repo, para que pueda reordenar sin tocar git.
    propio = os.path.join(CONF, "modelos.json")
    if os.path.exists(propio):
        d = leer_json(propio, {})
        if isinstance(d.get("proveedores"), dict) and isinstance(d.get("cadena"), list):
            return d
        log(f"{propio} no es un JSON válido (¿una coma de más?): uso el de serie")
    return leer_json(os.path.join(AQUI, "modelos.json"), {})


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

    def aparcar(self, clave, hasta, motivo, de_clave=None):
        prev = self.aparcado.get(clave, {}).get("hasta", 0)
        if hasta > prev:
            self.aparcado[clave] = {"hasta": hasta, "motivo": motivo}
            if de_clave:
                self.aparcado[clave]["clave"] = de_clave
            mins = (hasta - ahora()) / 60
            log(f"aparcado {clave} {mins:.1f} min: {motivo}")
        self.guardar()

    def aparcado_hasta(self, clave, de_clave=None):
        a = self.aparcado.get(clave)
        if a and de_clave and a.get("clave", de_clave) != de_clave:
            return 0  # se aparcó por culpa de otra clave: con la nueva no hay que esperar
        if a and a["hasta"] > ahora():
            return a["hasta"]
        return 0

    def techo_de(self, clave):
        t = self.techo.get(clave)
        # Caduca al día: un «demasiado grande» puntual no puede vetar el modelo para siempre.
        return t["tokens"] if isinstance(t, dict) and t["hasta"] > ahora() else None

    def poner_techo(self, clave, tokens):
        self.techo[clave] = {"tokens": min(self.techo_de(clave) or tokens, tokens), "hasta": ahora() + 24 * 3600}
        self.guardar()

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


def por_que_no(m, prov, claves, tokens, salida=0):
    """Motivo por el que este modelo no vale ahora, o None si vale.
    Devuelve (motivo, espera_segundos) donde espera>0 si basta con esperar un poco."""
    nombre_prov = m["proveedor"]
    if prov.get("clave") and not claves.get(prov["clave"]):
        return ("sin clave", 0)
    if m.get("contexto") and tokens > m["contexto"] * 0.9:
        return (f"contexto {m['contexto']} corto para ~{tokens}", 0)
    if m.get("contexto") and salida and tokens + salida > m["contexto"]:
        return (f"contexto {m['contexto']} corto para ~{tokens} más {salida} de respuesta", 0)
    if m.get("tpm") and tokens > m["tpm"]:
        return (f"petición ~{tokens} tokens > TPM {m['tpm']}", 0)
    techo = estado.techo_de(f"{nombre_prov}/{m['id']}")
    if techo and tokens >= techo:
        return (f"ya dijo que ~{techo} tokens era demasiado", 0)
    for clave in (nombre_prov, f"{nombre_prov}/{m['id']}"):
        h = estado.aparcado_hasta(clave, huella(claves.get(prov.get("clave"))))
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
    # Gemini dice «clave mala» con un 400 («Please pass a valid API key», grabado el 2026-12-28).
    if status in (401, 403) or (status == 400 and "api key" in bajo):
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

class FalloEnVuelo(Exception):
    """El proveedor dijo 200 pero la respuesta es un error, viene vacía o se corta."""

    def __init__(self, status, cuerpo):
        super().__init__(cuerpo[:200])
        self.status, self.cuerpo = status, cuerpo


def error_dentro(obj):
    """El error que trae un trozo con HTTP 200 (OpenRouter), como FalloEnVuelo, o None."""
    if not isinstance(obj, dict):
        return None
    err = obj.get("error")
    for ch in obj.get("choices") or []:
        if isinstance(ch, dict):
            err = err or ch.get("error")
    if not err:
        return None
    codigo = err.get("code") if isinstance(err, dict) else None
    codigo = int(codigo) if str(codigo).isdigit() and 400 <= int(codigo) <= 599 else 502
    return FalloEnVuelo(codigo, json.dumps(err, ensure_ascii=False).encode())


# id de llamada a herramienta -> firma de razonamiento que mandó Gemini con ella
firmas = {}


class Flujo:
    """Lee el SSE línea a línea en bytes (un carácter partido entre dos paquetes no importa). Pasa cada línea
    tal cual salvo una corrección: si dos llamadas a herramientas en paralelo llegan con el mismo `index`,
    las separa; el cliente las junta por índice y mezclaría sus argumentos."""

    def __init__(self, r):
        self.r = r
        self.util = False      # ya ha llegado texto, razonamiento o una herramienta
        self.acabado = False   # ha llegado finish_reason o [DONE]
        self.indices = {}      # (choice, índice del proveedor) -> (id, índice que ve el cliente)
        self.siguiente = {}    # choice -> próximo índice libre

    def lineas(self):
        while True:
            try:
                linea = self.r.readline()
            except OSError as e:  # corte del proveedor: que no se confunda con que se ha ido el cliente
                raise http.client.HTTPException(str(e) or type(e).__name__) from None
            if not linea:
                return
            if linea.startswith(b"data:"):
                linea = self._dato(linea)
            yield linea

    def _dato(self, linea):
        dato = linea[5:].strip()
        if dato == b"[DONE]":
            self.acabado = True
            return linea
        try:
            obj = json.loads(dato)
        except ValueError:
            return linea
        fallo = error_dentro(obj)
        if fallo:
            raise fallo
        cambiado = False
        for ch in (obj.get("choices") if isinstance(obj, dict) else None) or []:
            if ch.get("finish_reason"):
                self.acabado = True
            delta = ch.get("delta") or {}
            if any(delta.get(k) for k in ("content", "reasoning", "reasoning_content", "tool_calls", "refusal")):
                self.util = True
            for tc in delta.get("tool_calls") or []:
                cambiado |= self._indice(ch.get("index", 0), tc)
        return b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n" if cambiado else linea

    def _indice(self, choice, tc):
        firma = ((tc.get("extra_content") or {}).get("google") or {}).get("thought_signature")
        if firma and tc.get("id"):
            if len(firmas) > 5000:
                firmas.clear()
            firmas[tc["id"]] = firma
        suyo = tc.get("index") or 0
        previo = self.indices.get((choice, suyo))
        if previo is None or (tc.get("id") and previo[0] and tc["id"] != previo[0]):
            previo = (tc.get("id"), self.siguiente.get(choice, 0))
            self.siguiente[choice] = previo[1] + 1
            self.indices[(choice, suyo)] = previo
        if tc.get("index") == previo[1]:
            return False
        tc["index"] = previo[1]
        return True


def adaptar_mensajes(peticion, es_google, firmar=False):
    """`extra_content` es solo de Google: los demás pueden rechazar el campo. Con `firmar`, pone en cada llamada
    a herramienta la firma que Gemini exige: la suya si se vio, o la de relleno para las de otro modelo."""
    mensajes = peticion.get("messages")
    if not isinstance(mensajes, list):
        return peticion
    nuevos = []
    for m in mensajes:
        if isinstance(m, dict) and isinstance(m.get("tool_calls"), list) and (firmar or not es_google):
            llamadas = []
            for tc in m["tool_calls"]:
                tc = {k: v for k, v in tc.items() if es_google or k != "extra_content"}
                if firmar and not tc.get("extra_content"):
                    tc["extra_content"] = {"google": {"thought_signature":
                                                      firmas.get(tc.get("id"), "skip_thought_signature_validator")}}
                llamadas.append(tc)
            m = {**m, "tool_calls": llamadas}
        if not es_google and isinstance(m, dict) and "extra_content" in m:
            m = {k: v for k, v in m.items() if k != "extra_content"}
        nuevos.append(m)
    return {**peticion, "messages": nuevos}


def conectar(url_base):
    u = urllib.parse.urlsplit(url_base)
    if u.scheme == "https":
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=15,
                                        context=ssl.create_default_context())
    else:
        c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=15)
    return c, u.path.rstrip("/")


def pedir(prov, clave_api, ruta, cuerpo):
    c, base = conectar(prov["url"])
    cab = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if clave_api:
        cab["Authorization"] = f"Bearer {clave_api}"
    cab.update(prov.get("cabeceras", {}))
    c.connect()  # 15 s para conectar; después, hasta 3 min callado (un modelo que piensa mucho)
    c.sock.settimeout(180)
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

    def propia(self):
        """Solo programas de este ordenador: una web abierta en el navegador puede mandar peticiones a
        127.0.0.1 y gastaría el cupo (Origin), o leerlas con un dominio que apunte aquí (Host)."""
        try:
            host = urllib.parse.urlsplit("//" + (self.headers.get("Host") or "")).hostname
        except ValueError:
            host = None
        if host in ("127.0.0.1", "localhost", "::1") and not self.headers.get("Origin"):
            return True
        self.close_connection = True
        self.responder_json(403, {"error": {"message": "elmono solo atiende a programas de este ordenador"}})
        return False

    def do_GET(self):
        if not self.propia():
            return
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            return self.responder_json(200, {"object": "list", "data": [
                {"id": "auto", "object": "model", "owned_by": "elmono"}]})
        if self.path.rstrip("/") == "/estado":
            return self.responder_json(200, resumen_estado())
        self.responder_json(404, {"error": {"message": "no existe"}})

    def do_POST(self):
        if not self.propia():
            return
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
        salida = peticion.get("max_tokens") or peticion.get("max_completion_tokens") or 0
        salida = salida if isinstance(salida, int) else 0
        limite = ahora() + 120  # como mucho dos minutos esperando a que se libere un límite por minuto

        while True:
            espera_min = None
            for m in cadena:
                prov = provs.get(m["proveedor"])
                if not prov:
                    continue
                es_google = "googleapis.com" in prov.get("url", "") or prov.get("firmas")
                cuerpo_dict = dict(adaptar_mensajes(peticion, es_google), model=m["id"])
                for k in prov.get("quitar", []):
                    cuerpo_dict.pop(k, None)
                cuerpo = json.dumps(cuerpo_dict).encode()
                tokens = estimar_tokens(cuerpo)
                with candado:
                    no = por_que_no(m, prov, claves, tokens, salida)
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

                clave_m = f"{m['proveedor']}/{m['id']}"
                try:
                    status, cabs, cuerpo_err = self.intentar(m, prov, claves, cuerpo, tokens, len(intentos),
                                                             bool(peticion.get("stream")))
                    if status == 400 and es_google and b"thought_signature" in cuerpo_err.lower():
                        # Una llamada a herramienta de otro modelo (o de antes de reiniciar) no lleva firma.
                        log(f"{clave_m}: pide firmas de razonamiento, repito con ellas")
                        firmado = json.dumps(dict(adaptar_mensajes(peticion, True, firmar=True), model=m["id"])).encode()
                        status, cabs, cuerpo_err = self.intentar(m, prov, claves, firmado, tokens, len(intentos),
                                                                 bool(peticion.get("stream")))
                except (OSError, http.client.HTTPException) as e:
                    with candado:
                        estado.aparcar(clave_m, ahora() + 60, f"red: {e}")
                    intentos.append(f"{clave_m}: red {e}")
                    continue
                if status == 200:
                    return
                a_quien, hasta, motivo = interpretar_fallo(status, cabs, cuerpo_err, prov)
                log(f"FALLO {clave_m} ~{tokens} tok {motivo}: {cuerpo_err[:300]!r}")
                if a_quien == "modelo" and motivo.startswith("429 por minuto"):
                    # Vuelve en segundos: cuenta para la espera corta de abajo.
                    espera = max(1, hasta - ahora())
                    espera_min = espera if espera_min is None else min(espera_min, espera)
                with candado:
                    if a_quien == "modelo":
                        estado.aparcar(clave_m, hasta, motivo)
                    elif a_quien == "proveedor":
                        estado.aparcar(m["proveedor"], hasta, motivo, huella(claves.get(prov.get("clave"))))
                    elif a_quien == "techo":
                        estado.poner_techo(clave_m, tokens)
                intentos.append(f"{m['proveedor']}/{m['id']}: {motivo}")
                if a_quien == "nada":
                    # Un 400 o 422 de verdad (petición mal formada para ese proveedor): seguimos
                    # con el siguiente, pero guardamos el texto por si ninguno la acepta.
                    intentos[-1] += f" {cuerpo_err[:200].decode('utf-8', 'replace')}"

            if espera_min and ahora() + espera_min < limite:
                log(f"todos ocupados por minuto, espero {espera_min:.0f} s")
                time.sleep(espera_min)
                intentos = []
                continue
            break

        if not intentos:
            intentos = ["no hay ninguna clave puesta: ejecuta `elmono claves`"]
        aviso = ("elmono: no queda ningún modelo libre ahora mismo.\n"
                 + "\n".join(f"- {i}" for i in intentos[-12:])
                 + "\n\nOpciones: espera (mira `elmono estado`), añade claves con `elmono claves`,"
                   " o cambia a un modelo gratis de OpenCode Zen con /models (por ejemplo opencode/big-pickle).")
        log("SIN MODELOS: " + " | ".join(intentos))
        # 400 y no 429: con 429 o 5xx OpenCode reintenta una decena de veces antes de
        # enseñar el mensaje; las esperas cortas ya las hace el proxy arriba.
        self.responder_json(400, {"error": {"message": aviso, "type": "elmono_sin_cupo"}})

    def intentar(self, m, prov, claves, cuerpo, tokens, saltados, en_stream):
        """Pide y, si la respuesta es buena, la reenvía entera: (200, {}, b""). Si no, (código, cabeceras, cuerpo)
        sin haber mandado nada al cliente, para que repartir() pruebe el siguiente."""
        clave_m = f"{m['proveedor']}/{m['id']}"
        self.enviando = False  # el manejador se reutiliza entre peticiones de la misma conexión
        conn, r = pedir(prov, claves.get(prov.get("clave") or ""), "/chat/completions", cuerpo)
        try:
            if r.status != 200:
                return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
            try:
                if not en_stream:
                    datos = r.read()
                    obj = json.loads(datos)
                    fallo = error_dentro(obj)
                    if fallo:
                        raise fallo
                    if not (isinstance(obj, dict) and obj.get("choices")):
                        raise FalloEnVuelo(502, b"respuesta sin choices")
                    self.anotar_ok(clave_m, tokens, saltados)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(datos)))
                    self.end_headers()
                    self.wfile.write(datos)
                    return 200, {}, b""
                flujo = Flujo(r)
                lineas, guardadas = flujo.lineas(), []
                for linea in lineas:
                    guardadas.append(linea)
                    if flujo.util:
                        break
                else:
                    raise FalloEnVuelo(502, b"respuesta vacia: " + b"".join(guardadas)[-200:])
            except FalloEnVuelo as e:
                return e.status, {}, e.cuerpo
            except ValueError:
                return 502, {}, b"200 con algo que no es JSON"
            self.anotar_ok(clave_m, tokens, saltados)
            self.reenviar(clave_m, prov, flujo, lineas, guardadas)
            return 200, {}, b""
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # el cliente se ha ido (o el proveedor, sin nada enviado)
            if self.enviando:
                return 200, {}, b""
            raise
        finally:
            conn.close()

    def anotar_ok(self, clave_m, tokens, saltados):
        self.enviando = True
        log(f"OK {clave_m} ~{tokens} tok" + (f" (saltados: {saltados})" if saltados else ""))
        with candado:
            estado.ultimo = {"modelo": clave_m, "cuando": ahora()}
            estado.guardar()

    def reenviar(self, clave_m, prov, flujo, lineas, guardadas):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def mandar(linea):
            self.wfile.write(b"%x\r\n%s\r\n" % (len(linea), linea))
            if linea in (b"\n", b"\r\n"):
                self.wfile.flush()

        fallo = None
        mandar(b"".join(guardadas))
        self.wfile.flush()
        try:
            for linea in lineas:
                mandar(linea)
            if not flujo.acabado:
                fallo = FalloEnVuelo(502, b"cortado a mitad, sin finish_reason ni [DONE]")
        except FalloEnVuelo as e:
            fallo = e
        except http.client.HTTPException as e:
            fallo = FalloEnVuelo(502, f"cortado a mitad: {e}".encode())
        if not fallo:
            self.wfile.write(b"0\r\n\r\n")
            return
        # Ya hay media respuesta en pantalla. Se cierra SIN el final del chunked para que el cliente sepa que está
        # rota (y lo reintente, ya con otro modelo) en vez de tomarla por completa.
        a_quien, hasta, motivo = interpretar_fallo(fallo.status, {}, fallo.cuerpo, prov)
        log(f"CORTADO {clave_m} {motivo}: {fallo.cuerpo[:300]!r}")
        with candado:
            estado.aparcar(clave_m, hasta if a_quien == "modelo" else ahora() + 60, motivo)
        self.close_connection = True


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
            h = huella(claves.get(prov.get("clave")))
            hasta = max(estado.aparcado_hasta(clave_m, h), estado.aparcado_hasta(m["proveedor"], h))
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
    try:
        if os.path.getsize(FICHERO_LOG) > 2_000_000:
            os.replace(FICHERO_LOG, FICHERO_LOG + ".1")
    except OSError:
        pass
    srv = ThreadingHTTPServer(("127.0.0.1", PUERTO), Manejador)
    srv.daemon_threads = True
    log(f"elmono-proxy escuchando en 127.0.0.1:{PUERTO}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
