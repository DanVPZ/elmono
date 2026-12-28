#!/usr/bin/env bash
# Un amigo con un CachyOS limpio: instala con `curl | bash`, se equivoca de clave, pregunta algo y OpenCode contesta.
# En un contenedor cachyos/cachyos (baja OpenCode de sus repos, ~1 min). Los proveedores son falsos; lo único de
# fuera es comprobar una clave inventada contra Google. Uso: pruebas/prueba_instalar.sh   (necesita docker)
set -euo pipefail
RAIZ=$(dirname "$(dirname "$(readlink -f "$0")")")
C=elmono-prueba-$$; TMP=$(mktemp -d)
trap 'docker rm -f "$C" >/dev/null 2>&1; rm -rf "$TMP"' EXIT
# lo que habría en GitHub: el commit actual, en un repo con rama main
git -C "$RAIZ" archive HEAD | (mkdir "$TMP/repo" && tar x -C "$TMP/repo")
git -C "$TMP/repo" init -q -b main; git -C "$TMP/repo" add -A; git -C "$TMP/repo" -c user.name=x -c user.email=x@x commit -qm x
chmod -R a+rX "$TMP"
docker run -d --name "$C" -v "$TMP/repo:/repo:ro" cachyos/cachyos:latest sleep 280 >/dev/null
docker exec "$C" bash -c 'useradd -m amigo && echo "amigo ALL=(ALL) NOPASSWD: ALL" >/etc/sudoers.d/amigo && pacman -Sy >/dev/null 2>&1'
en() { docker exec -u amigo -w /home/amigo -e HOME=/home/amigo -e ELMONO_REPO=/repo "$C" "$@"; }
docker exec -u amigo "$C" git config --global --add safe.directory '*'
echo "== instalar"; docker cp -q "$RAIZ/install.sh" "$C:/tmp/install.sh"
en bash -c 'cat /tmp/install.sh | bash' >"$TMP/inst.txt" 2>&1 || { tail -30 "$TMP/inst.txt"; exit 1; }
tail -3 "$TMP/inst.txt"
echo "== primera vez: clave mala de Google, saltar las tres"
docker exec -i -u amigo -w /home/amigo -e HOME=/home/amigo "$C" python3 - <<'PY' | tee "$TMP/clave.txt"
import os, pty, time, select, sys
pid, fd = pty.fork()
if pid == 0:
    os.execvp("elmono", ["elmono"])
sal = b""; fin = time.time() + 40; paso = 0
mandar = [b"  AIza-inventada \r", b"\r", b"\r", b"\r"]
while time.time() < fin:
    if select.select([fd], [], [], 0.5)[0]:
        try: d = os.read(fd, 4096)
        except OSError: break
        if not d: break
        sal += d
        while sal.count(b"clave: ") > paso and paso < len(mandar):
            time.sleep(.2); os.write(fd, mandar[paso]); paso += 1
t = sal.decode(errors="replace"); cod = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
ok = "no vale" in t and "No hay ninguna clave guardada" in t and cod == 1 and "inventada" not in t
print("ok    clave mala: lo dice, deja repetir y no abre un asistente que no puede contestar" if ok else "FALLA\n" + t)
sys.exit(not ok)
PY
grep -q "^ok" "$TMP/clave.txt"
echo "== preguntar con proveedores falsos (el primero, sin cupo)"
en bash -c 'cat >/tmp/falso.py <<"PY"
import json
from http.server import *
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        c = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if c["model"] == "gastado":
            self.send_response(429); self.end_headers(); self.wfile.write(b"{\"error\":{\"message\":\"Quota exceeded, limit: 0 per day\"}}"); return
        hecho = any(m["role"] == "tool" for m in c["messages"])
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        def ev(d, f=None): self.wfile.write(b"data: " + json.dumps({"id": "1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": d, "finish_reason": f}]}).encode() + b"\n\n")
        nombres = [t["function"]["name"] for t in c.get("tools", [])]
        shell = next((n for n in nombres if n in ("shell", "bash")), None)
        if shell and not hecho:
            # dos a la vez y con el mismo índice, que es lo que el proxy tiene que arreglar
            for i in (1, 2):
                ev({"tool_calls": [{"index": 0, "id": f"c{i}", "type": "function", "function": {"name": shell, "arguments": json.dumps({"command": f"echo hecho > /home/amigo/h{i}", "description": "x"})}}]})
            ev({}, "tool_calls")
        else:
            ev({"content": "ARREGLADO"}); ev({}, "stop")
        self.wfile.write(b"data: [DONE]\n\n")
    def log_message(self, *a): pass
ThreadingHTTPServer(("127.0.0.1", 8099), H).serve_forever()
PY
python3 /tmp/falso.py >/tmp/falso.log 2>&1 &
mkdir -p ~/.config/elmono; echo A_API_KEY=x > ~/.config/elmono/claves.env
echo "{\"proveedores\":{\"a\":{\"url\":\"http://127.0.0.1:8099/v1\",\"clave\":\"A_API_KEY\"}},\"cadena\":[{\"proveedor\":\"a\",\"id\":\"gastado\"},{\"proveedor\":\"a\",\"id\":\"bueno\"}]}" > ~/.config/elmono/modelos.json
timeout 90 elmono run --auto "arréglalo" 2>&1 | tail -8; echo "h1=$(cat h1 2>/dev/null) h2=$(cat h2 2>/dev/null)"; elmono estado; elmono log 5; elmono parar' >"$TMP/uso.txt" 2>&1 || true
if grep -q ARREGLADO "$TMP/uso.txt" && grep -q "h1=hecho h2=hecho" "$TMP/uso.txt" && grep -q "429 cupo diario" "$TMP/uso.txt" && grep -q "Proxy parado" "$TMP/uso.txt"; then
  echo "ok    OpenCode contesta, ejecuta dos herramientas en paralelo y se salta el modelo sin cupo"
else echo FALLA; cat "$TMP/uso.txt"; docker exec "$C" tail -5 /tmp/falso.log; exit 1; fi
echo "== reinstalar encima"
en bash -c 'cat /tmp/install.sh | bash' >"$TMP/inst2.txt" 2>&1 && echo "ok    reinstalar encima actualiza" || { tail -5 "$TMP/inst2.txt"; exit 1; }
en test -s /home/amigo/.config/elmono/claves.env && echo "ok    las claves siguen"
echo OK
