# elmono

[Español](README.es.md)

A terminal assistant that installs and repairs [CachyOS](https://cachyos.org) using free AI models,
and switches models by itself when one runs out of quota. I wrote it for a friend who was moving to
Linux.

The agent is [OpenCode](https://opencode.ai). This repository adds a local proxy that makes several
free providers look like a single OpenAI-compatible model called `auto`.

## What the proxy does

- Tries the models in [`modelos.json`](modelos.json) in order and uses the first one with quota left.
- Reads each provider's error to know how long to wait. A per-minute limit is parked for as long as
  the provider asks; a daily one, until that provider's own midnight.
- Counts requests and tokens, so it does not waste calls on a model it knows is empty.
- Skips a model when the conversation no longer fits in it.
- Remembers all of this after a restart.

It is one Python file that uses only the standard library, because it has to run on a USB live system
where nothing else is installed.

The agent also gets [written rules](instrucciones.md): diagnose before touching anything, ask before
anything dangerous, and take a snapshot before changing the system.

## Install

For CachyOS, installed or running from the live USB. The script uses `sudo` to install git and
OpenCode and to add the command. [Read it first](install.sh) if you like.

```sh
curl -fsSL https://raw.githubusercontent.com/DanVPZ/elmono/main/install.sh | bash
elmono
```

The first run asks for free API keys from Google, OpenRouter and Cerebras. One is enough. Free plans
may use what you send for training, so keep private data out of the chat.

## Use

```sh
elmono                  # open the assistant in the current folder
elmono run "question"   # one question, no interface
elmono estado           # which models have quota, and when the others come back
elmono log              # which model answered, and why others were skipped
elmono claves           # add or change keys
```

To change the order of the models, copy `modelos.json` to `~/.config/elmono/` and edit it there.

## Test

```sh
python3 pruebas/prueba_proxy.py
```

It starts fake providers that run out of quota, reject long requests or fail, and checks that the
proxy lands on the one that works and still remembers the others after a restart.

The installer and the switch between models have been tested in a clean CachyOS container, with
OpenCode talking to fake providers. The real providers have not been tested end to end yet.

The command output, the rules and the code comments are in Spanish.
