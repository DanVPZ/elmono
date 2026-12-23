[English](README.md)

# elmono

Asistente de terminal para instalar y arreglar **CachyOS** con modelos de IA **gratis**, sin estar
pendiente de cambiar de modelo cada vez que uno se queda sin cupo.

Por debajo es [OpenCode](https://opencode.ai) (el agente que lee logs, ejecuta comandos y edita
ficheros) hablando con un proxy local que hace de un único modelo, `auto`:

- Prueba los modelos gratis **en orden de calidad** y usa el mejor que tenga cupo.
- Si uno dice «límite alcanzado», lo aparca **hasta que su cupo vuelva** (por ejemplo, Google se
  reinicia a medianoche de California, las 9:00 en España) y sigue con el siguiente sin que lo notes.
- Lleva la cuenta de lo gastado para no malgastar peticiones en modelos que ya sabe agotados.
- Si la conversación ya es muy larga para un modelo, se lo salta.
- Viene con instrucciones para CachyOS: diagnosticar antes de tocar, preguntar antes de lo
  peligroso, snapshot antes de cambios de sistema, nada de `pacman -Sy paquete`, y un diario en
  `~/elmono-diario.md` para que el siguiente modelo sepa qué se probó.

## Instalar

Funciona en CachyOS instalado y también **desde el USB live** (para cuando el sistema no arranca).

```sh
curl -fsSL https://raw.githubusercontent.com/DanVPZ/elmono/main/install.sh | bash
```

## Claves gratis (5 minutos, solo la primera vez)

`elmono` te las pide al abrirlo por primera vez (o luego con `elmono claves`). Cuantas más pongas,
más dura el cupo cada día. Ninguna pide tarjeta.

| Proveedor | Dónde | Qué da |
|---|---|---|
| **Google** (la importante) | https://aistudio.google.com/apikey | Los Gemini 4, los mejores gratis |
| **OpenRouter** | https://openrouter.ai/settings/keys | 50 peticiones al día a modelos `:free` grandes |
| **Cerebras** | https://cloud.cerebras.ai | Prueba de 5 $ que caduca a los 30 días: un empujón para la instalación |

Ojo: en los planes gratis, los proveedores pueden **usar lo que les mandas para entrenar**. No
pegues contraseñas ni nada privado en la conversación.

## Uso

```sh
elmono               # abre el asistente en la carpeta actual
elmono estado        # qué modelos tienen cupo y cuándo vuelven los demás
elmono log           # qué modelo respondió cada vez y por qué se saltó otros
elmono run "pregunta"   # pregunta suelta sin abrir la interfaz
elmono claves        # añadir o cambiar claves
elmono actualizar    # bajar la última versión
```

Si se gasta **todo** (raro con las tres claves), te lo dice con la hora a la que vuelve cada uno.
Mientras tanto, dentro del asistente `/models` y eliges un gratis de OpenCode Zen (por ejemplo
`opencode/big-pickle`), que no necesita clave.

## Cambiar el orden de los modelos

Copia `modelos.json` a `~/.config/elmono/modelos.json` y reordénalo. Los campos opcionales
(`rpm`, `rpd`, `tpd`, `contexto`) solo sirven para no gastar peticiones; aunque estén mal,
elmono aprende los límites reales de los errores de cada proveedor.
