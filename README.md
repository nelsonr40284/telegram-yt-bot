# 🤖 Bot de Telegram para YouTube (GitHub Actions)

Un bot de Telegram que descarga videos de YouTube **con tu `cookies.txt`** y te
los devuelve por chat, a **tamaño/calidad completa**. Corre 100 % en GitHub
Actions: no necesitas servidor propio — un workflow lo sondea cada minuto.

## Cómo funciona

```
cron (cada 1 min) ──▶ ejecución de Actions
                        │
                        ├─ levanta el servidor local oficial de Telegram
                        │  (opcional: sube el límite de 50 MB → 2 GB)
                        ├─ bot.py hace un long-poll de getUpdates (30 s)
                        ├─ por cada enlace de YouTube:
                        │     yt-dlp -f "bv*+ba/b" + cookies.txt
                        │     (mejor calidad disponible, sin recortes)
                        └─ sendVideo con el archivo completo
```

- El workflow usa un **grupo de concurrencia**: si una descarga tarda más de
  un minuto, la siguiente pasada espera en cola (nunca se pisan mensajes).
- Cada mensaje se **confirma en Telegram solo después de procesarlo**: si la
  ejecución muere a mitad de descarga, el mensaje queda pendiente y la
  próxima pasada lo reintenta.
- El bot es **de acceso cerrado por defecto**: quien no esté autorizado
  recibe su propio ID de usuario para que tú se lo agregues al secreto.

## Paso 1 — Crea el bot en Telegram

1. Habla con [@BotFather](https://t.me/BotFather) → `/newbot` → sigue el
   asistente.
2. Copia el token (algo así como `123456789:AA...`).

## Paso 2 — Exporta tus cookies de YouTube

1. Inicia sesión en **youtube.com** en tu navegador.
2. Instala la extensión **"Get cookies.txt LOCALLY"** (Chrome/Firefox/Edge).
3. Con youtube.com abierto, exporta las cookies y guarda el archivo como
   `cookies.txt` (formato Netscape; ver `cookies.txt.example`).

> ⚠️ Tus cookies dan acceso a tu cuenta de Google. Van **solo** en el secreto
> de GitHub (Settings → Secrets → Actions). El `.gitignore` ya bloquea el
> archivo para que no se suba a git por accidente. Si crees que se filtraron,
> cambia tu contraseña de Google y cierra sesión en todos los dispositivos.
> Límite: cada secreto de GitHub admite hasta 48 KB; el `cookies.txt` normal
> de una cuenta entra sin problema.

## Paso 3 — Sube el proyecto a GitHub

```bash
cd telegram-yt-bot
git init
git add .
git commit -m "Bot de Telegram para YouTube"
git remote add origin https://github.com/TU_USUARIO/telegram-yt-bot.git
git branch -M main
git push -u origin main
```

El repo debe ser **público**: en los públicos Actions es gratis e ilimitado
(este workflow corre 1.440 veces al día). En un privado te comerías los
2.000 min/mes del plan gratuito en poco más de un día.

## Paso 4 — Configura los secretos

En el repo: **Settings → Secrets and variables → Actions → New repository
secret**:

| Secreto | Obligatorio | Qué va |
|---|---|---|
| `BOT_TOKEN` | ✅ | el token de @BotFather (Paso 1) |
| `COOKIES_TXT` | ✅ | el **contenido completo** del `cookies.txt` (Paso 2) |
| `ALLOWED_USER_IDS` | ✅ | tu ID numérico de Telegram, o `ALL` para dejarlo abierto |
| `TG_API_ID` | recomendado | de [my.telegram.org/apps](https://my.telegram.org/apps) → *API development tools* |
| `TG_API_HASH` | recomendado | ídem |

**Sobre `TG_API_ID` / `TG_API_HASH`** (y el límite de tamaño): la API en la
nube de Telegram limita a los bots a **50 MB por archivo** (FAQ oficial,
vigente en 2026) — por eso el workflow levanta, cuando le pasas estos dos
secretos, el **servidor local oficial de Telegram** dentro de la propia
ejecución, que sube el límite a **2.000 MB**. Así se envía el video completo,
sin bajar calidad ni dividirlo. Sin estos secretos el bot funciona igual
contra la nube, pero solo para videos de hasta ~49,5 MB. Al pasar a modo
local, el workflow llama a `logOut` en la nube una vez (lo exige Telegram
para garantizar que el bot reciba todos los updates).

**Para obtener tu `ALLOWED_USER_IDS`:** escribe `/start` al bot *antes* de
configurar el secreto → te responderá con tu ID numérico → cópialo ahí.

## Paso 5 — Pruébalo

1. Pestaña **Actions** → activa los workflows si GitHub te lo pide.
2. Selecciona **Telegram YT Bot** → **Run workflow** → espera unos segundos.
3. Mira los logs: verás `conectado a …`, `0 update(s)` y la pasada completa.
4. Después de eso, el cron lo mantiene sondeando **cada minuto** solo.

Escribe `/status` al bot para ver modo de API, cookies y límite de subida.

## Comandos del bot

| Acción | Resultado |
|---|---|
| `/start`, `/help` | ayuda |
| `/status` | estado (API, cookies, usuarios, límite) |
| pegar un enlace de YouTube | descarga y envía el video |
| `/yt <enlace>` | ídem |

Soporta `youtube.com/watch`, `youtu.be/`, `/shorts/`, `/live/`, `/embed/`,
`m.` y `music.`. No admite playlists ni directos en vivo.

## Solución de problemas

| Síntoma | Causa / arreglo |
|---|---|
| "Video no disponible" o pide iniciar sesión | cookies caducadas o incompletas → re-exporta `cookies.txt` y actualiza el secreto |
| "el límite actual es 49,5 MB" | faltan `TG_API_ID`/`TG_API_HASH` → configúralos (subida hasta 2 GB) |
| El bot no responde | revisa los logs de Actions; revisa `ALLOWED_USER_IDS`; el mensaje de denegación te muestra tu ID |
| Pasó a responder tarde | el cron de GitHub puede retrasarse bajo carga; también se **pausa solo tras 60 días sin actividad** en el repo (haz un commit o re-actívalo desde Actions) |
| `429 Too Many Requests` | el bot responde demasiado rápido; reintenta en la próxima pasada (tiene reintentos) |
| Quité los secretos de la API local | el bot vuelve a la nube; puede tardar unos minutos en reactivarse |

## Estructura

```
telegram-yt-bot/
├── .github/workflows/telegram-bot.yml   # cron cada min + servidor local
├── bot.py                               # una pasada: sondeo → descarga → envío
├── requirements.txt                     # yt-dlp, requests
├── cookies.txt.example                  # plantilla e instrucciones
├── .gitignore                           # bloquea cookies.txt
└── README.md
```

`python bot.py --self-test` ejecuta las pruebas internas (regex de enlaces,
estimación de tamaños) sin necesidad de red ni de token.
