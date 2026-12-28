#!/usr/bin/env bash
# Instalador de elmono:  curl -fsSL https://raw.githubusercontent.com/DanVPZ/elmono/main/install.sh | bash
set -euo pipefail

DEST="$HOME/.local/share/elmono"
REPO="${ELMONO_REPO:-https://github.com/DanVPZ/elmono}"

en_live() { [ -d /run/archiso ] || grep -q 'archisobasedir\|archisolabel' /proc/cmdline 2>/dev/null; }

echo "== elmono: instalando"

falta() { ! command -v "$1" >/dev/null; }

if [ "$(id -u)" = 0 ]; then
  echo "Lánzalo con tu usuario, sin sudo: ya pide la contraseña cuando hace falta."
  exit 1
fi

if falta git || falta python3 || falta opencode; then
  if en_live; then
    # En el USB live todo vive en RAM y se tira al apagar: aquí -Sy no rompe nada.
    sudo pacman -Sy --needed --noconfirm git python opencode || true
  else
    sudo pacman -S --needed --noconfirm git python opencode || {
      # Casi siempre es la lista de paquetes vieja (404). Actualizar a medias rompería el sistema.
      echo
      echo "pacman no pudo, casi seguro porque el sistema está sin actualizar. Haz esto y vuelve a lanzar el instalador:"
      echo "  sudo pacman -Syu"
      exit 1
    }
  fi
fi
if falta git || falta python3; then
  echo "Faltan git o python3 y no se han podido instalar."; exit 1
fi
if falta opencode; then
  echo "OpenCode no está en los repos de este sistema; uso su instalador oficial."
  curl -fsSL https://opencode.ai/install | bash
  export PATH="$HOME/.opencode/bin:$PATH"
fi

if [ -d "$DEST/.git" ]; then
  git -C "$DEST" pull --ff-only || {
    echo "No se pudo actualizar $DEST. Si no has tocado nada ahí, bórralo y vuelve a lanzar esto (las claves están en otro sitio)."
    exit 1
  }
  # El proxy que esté en marcha sigue siendo el viejo: que arranque el nuevo la próxima vez.
  pkill -f "^python3 $DEST/elmono-proxy.py" || true
else
  git clone --depth 1 "$REPO" "$DEST"
fi

# En /usr/local/bin para que esté en el PATH también en el live, sin tocar el shell.
sudo ln -sf "$DEST/elmono" /usr/local/bin/elmono

echo
echo "Listo. Escribe:  elmono"
echo "La primera vez te pedirá las claves gratis (ver el README: $REPO)."
en_live && echo "Estás en el USB live: al apagar se borra todo, claves incluidas. Apúntalas en el móvil." || true
