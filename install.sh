#!/usr/bin/env bash
# Instalador de elmono:  curl -fsSL https://raw.githubusercontent.com/DanVPZ/elmono/main/install.sh | bash
set -euo pipefail

DEST="$HOME/.local/share/elmono"
REPO="https://github.com/DanVPZ/elmono"

en_live() { [ -d /run/archiso ] || grep -q 'archisobasedir\|archisolabel' /proc/cmdline 2>/dev/null; }

echo "== elmono: instalando"

if ! command -v git >/dev/null || ! command -v opencode >/dev/null; then
  if en_live; then
    # En el USB live todo vive en RAM y se tira al apagar: aquí -Sy no rompe nada.
    sudo pacman -Sy --needed --noconfirm git opencode || true
  else
    sudo pacman -S --needed --noconfirm git opencode || {
      echo "pacman no pudo. Prueba primero:  sudo pacman -Syu   y vuelve a lanzar esto."
      exit 1
    }
  fi
fi
if ! command -v opencode >/dev/null; then
  echo "OpenCode no está en los repos de este sistema; uso su instalador oficial."
  curl -fsSL https://opencode.ai/install | bash
  export PATH="$HOME/.opencode/bin:$PATH"
fi

if [ -d "$DEST/.git" ]; then
  git -C "$DEST" pull --ff-only
else
  git clone --depth 1 "$REPO" "$DEST"
fi

# En /usr/local/bin para que esté en el PATH también en el live, sin tocar el shell.
sudo ln -sf "$DEST/elmono" /usr/local/bin/elmono

echo
echo "Listo. Escribe:  elmono"
echo "La primera vez te pedirá las claves gratis (ver el README: $REPO)."
en_live && echo "Estás en el USB live: al apagar se borra todo, claves incluidas. Apúntalas en el móvil." || true
