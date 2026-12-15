# AniLinux Terminal — Anime en tu terminal

Cliente nativo para GNU/Linux de **Kawaii Animes**, reescrito desde cero a
partir de la app Android (`app-release.apk`).  Solo usa la librería estándar
de **Python 3**: no hay dependencias, no hay Java, no hay emulador.

```
╭── ANILINUX TERMINAL ──────────────────────────────────────────────────────╮
│ Cuenta: Invitado · 2387 animes · 36970 episodios · 4 servidores           │
│ SECCIONES     │                                                           │
│ ▌ Inicio      │ Continuar viendo                                          │
│   Explorar    │ Novedades (más recientes)                                 │
│   Géneros     │ Últimos episodios añadidos                                │
│   Buscar      │ Populares (más vistos)                                    │
│   Calendario  │ Mejor valorados                                           │
│   Perfil      │ En emisión                                                │
│   Ajustes     │ Películas                                                 │
│               │ Audio latino                                              │
│               │ Audio castellano                                          │
╰───────────────────────────────────────────────────────────────────────────╯
 ↑↓ cambiar sección · Enter/→ entrar · q salir
```

## Qué incluye

* **Navegación 100 % de teclado**: al mover el rail con ↑/↓ se muestra al
  instante el contenido de cada sección.  Enter/→ entra en sus opciones y
  Esc/← vuelve al rail; `q` sale.
* **Secciones** equivalentes a la app Android:
  - **Inicio** — Continuar viendo (capítulos a medias ordenados por actividad
    reciente, con barra de progreso y tiempo restante; Enter reanuda en la
    posición guardada), Novedades, Últimos episodios, Populares, Mejor
    valorados, En emisión, Películas, Audio latino, Audio castellano.
  - **Explorar** — Todos, En emisión, Finalizados, Películas, OVA, ONA,
    Especiales, Populares, Mejor valorados…
  - **Géneros** — lista completa de géneros con recuento.
  - **Buscar** — búsqueda por nombre/nombre alternativo.
  - **Calendario** — emisiones por día de la semana.
  - **Perfil** — tu cuenta.
  - **Ajustes** — sincronización, reproductor, estado del catálogo.
* **Progreso persistente**: el avance se guarda cada ~5 s.  Al dejar un
  capítulo a medias aparece en Inicio → Continuar viendo; solo se marca como
  visto al llegar al 95 % o a menos de 15 s del final.
* **Catálogo offline completo**: la fuente de verdad es la base de datos
  `assets/databases/kawaii_animes.db` incluida dentro del APK oficial de la
  app (~2 400 animes, ~37 000 episodios, ~160 000 enlaces).  En el primer
  arranque, si no hay catálogo local, se descarga el APK oficial
  automáticamente (~25 MB) y se importa; queda cacheado para las siguientes
  ejecuciones.  Un clon nuevo nunca arranca con una lista vieja o vacía.
  La API v4 ya no publica el catálogo: solo devuelve los servidores.
* **Sincronización incremental** con `POST /sync` usando los cursores
  `lei`/`laua`/`lpua` (mismo mecanismo que la app).
* **Login real** contra el servidor:
  - `POST /auth/token` (iniciar sesión), `POST /auth/register` (crear
    cuenta), `POST /auth/password/code` + `POST /auth/password/restore`
    (recuperar contraseña) y `GET /auth/logout` (cerrar sesión).
  - El token se guarda en `~/.config/anilinux-terminal/session.json`
    (con permisos 0600).
  - `GET /auth/lists/all` baja favoritos/viendo/ver más tarde/vistos y
    progreso; los cambios locales se suben con `/auth/…/add|remove` y
    `/auth/progress/update`, igual que hace la app.
* **Reproducción**: elige anime → episodio; si hay varios idiomas, elige
  Sub/Lat/Cas.  La TUI prueba los servidores en orden y abre el primero que
  funcione con `mpv`.  En kitty el vídeo se dibuja dentro de la terminal; en
  el resto de terminales se abre una ventana de mpv a pantalla completa.
  Teclas: espacio pausa, ←/→ salta, ↑/↓ volumen, `m` silencio, `n`/`p`
  siguiente/anterior, `b` vuelve a la lista de capítulos y `q`/Esc sale.

## Instalación

**Requisitos**

* **Python 3.8+** (solo librería estándar: no hay dependencias).
* **`mpv`** (probado con 0.41) para reproducir: `sudo apt install mpv`
  (Arch: `pacman -S mpv`, Fedora: `dnf install mpv`).  Sin mpv la TUI
  permite navegar por el catálogo, pero no reproducir.
* **Terminal**: para ver el vídeo *dentro* de la terminal hace falta una con
  protocolo de imágenes de kitty (kitty, ghostty, wezterm…).  En el resto se
  abre una ventana de mpv a pantalla completa (o modo texto si no hay
  entorno gráfico).

**Pasos**

* Clona el repositorio:
  ```bash
  git clone https://github.com/PedroSG08/anilinux.git
  cd anilinux
  ```
* Crea el comando global:
  ```bash
  mkdir -p ~/.local/bin
  ln -sf "$PWD/anilinux" ~/.local/bin/anilinux
  ```
  Si `~/.local/bin` no está en tu `PATH`, añádelo a tu shell:
  ```bash
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
  source ~/.bashrc
  ```
* Arranca y listo:
  ```bash
  anilinux
  ```
  El primer arranque descarga el APK oficial y su catálogo (~2 400 animes,
  ~37 000 episodios) automáticamente.  Solo necesita conexión esa primera
  vez; después funciona sin red.
* (Opcional) si ya tienes el APK, evita la descarga:
  ```bash
  anilinux --apk ~/Descargas/app-release.apk
  ```

**Desinstalación**

```bash
rm ~/.local/bin/anilinux
rm -rf ~/anilinux   # o la ruta donde lo hayas clonado
rm -rf ~/.local/share/anilinux-terminal ~/.config/anilinux-terminal
```

## Uso

```bash
anilinux                    # arrancar (descarga el catálogo si falta)
anilinux --update           # descargar el APK oficial y actualizar el catálogo
anilinux --no-download      # no descargar; usar APK local o API
anilinux --apk RUTA         # importar/fusionar un APK concreto
anilinux --no-sync          # no sincronizar el catálogo al arrancar
anilinux --sync-lists       # sincronizar ya la cuenta y las listas
anilinux --no-sync-lists    # no sincronizar cuenta/listas en este arranque
anilinux --self-update      # comprobar ya si hay versión nueva del programa
anilinux --no-self-update   # no comprobar versiones en este arranque
anilinux --update-catalog   # comprobar ya si el APK oficial es más nuevo
anilinux --no-catalog-update # no comprobar el APK oficial en este arranque
```

`--update` (o `--bootstrap`) descarga la última versión del APK oficial y
fusiona su catálogo **sin borrar** tus listas, progreso ni descargas.  Si la
descarga falla, conserva el catálogo que ya tenías.  El APK queda guardado en
`~/.local/share/anilinux-terminal/app-release.apk` para no volver a bajarlo.

## Actualización automática del catálogo desde GitHub

Cuando la app oficial publica un APK nuevo en
[animelhd/kawaii-animes](https://github.com/animelhd/kawaii-animes), AniLinux
Terminal se actualiza solo, sin tener que recordar `--update`:

* Al arrancar (como máximo cada 6 horas) se consulta la API de GitHub por el
  `app-release.apk` actual.  Eso solo baja unos KB de metadatos: si el SHA no
  cambió, no se descarga nada.
* Si hay una versión nueva, se descargan los ~25 MB a un archivo temporal, se
  verifica que coinciden el tamaño y el SHA anunciados, y solo entonces se
  sustituye el APK cacheado y se fusiona el catálogo **sin tocar** listas,
  favoritos, progreso ni descargas.  Si algo falla, se conserva lo anterior.
* Y si al reproducir un episodio no hay servidores (o todos fallan), la TUI
  fuerza esa misma comprobación en el acto —descarga/fusión si hay APK nuevo
  más sincronización del API— y reintenta el episodio una vez.
* `--update-catalog` fuerza la comprobación al arrancar.  Para desactivarla:
  añade `"auto_update_catalog": false` a
  `~/.config/anilinux-terminal/settings.json`, usa `--no-catalog-update` o
  define `ANILINUX_NO_CATALOG_UPDATE=1` (esto último también desactiva el
  refresco automático al reproducir).

Al arrancar se aplican además, sin tocar los menús de Ajustes/Perfil:

* La sincronización incremental del catálogo (salvo `incremental_sync:
  false` o `--no-sync`).  Usa el mismo endpoint que la app oficial actual
  (`POST https://apiv2.kawaiianimes.app/api/sync`, con respaldo a la v4):
  trae los animes/episodios nuevos que aún no están en ningún APK.  Sus
  enlaces llegan protegidos (`kce1.*`, señuelo sin la prueba nativa
  `catalogSyncProofV30` de `libprotection.so`): esos episodios se ven y
  conservan tu progreso, pero reproducirlos exige la app oficial o un
  servidor con enlace plano ya conocido, que nunca se sobrescribe con un
  enlace protegido.
* La **reconstrucción completa** desde el API, como mucho una vez cada
  `auto_rebuild_catalog_days` días (7 por defecto; desactívala con
  `auto_rebuild_catalog: false`).  Es la misma operación que el botón
  manual, que sigue disponible para forzarla al momento.
* Si hay sesión guardada, la sincronización de la cuenta: perfil, reintento
  de cambios no confirmados (listas y progreso) y descarga de las listas
  del servidor.  La descarga de listas se intenta siempre (el plazo de
  arranque solo acota la subida de pendientes), así «Continuar viendo» se
  actualiza al abrir sin pulsar nada; si aun así falla, la TUI avisa en el
  pie y la hora del último intento queda en Ajustes → Estado del catálogo.
  El progreso parcial se sube también al salir del reproductor, no solo
  al reabrir.  Ojo: el servidor guarda **un solo
  progreso por anime** (el episodio más reciente); en local se conservan
  todos los episodios para «Continuar viendo», pero al servidor solo sube
  el último de cada anime.

Nota sobre los enlaces `kp2:`: el APK trae los enlaces de servidor ofuscados
por la librería nativa de la app oficial.  Los IDs planos reproducibles de
Delta/Épsilon llegan con la sincronización del API; mientras un episodio muy
nuevo solo exista en el APK (aún no en el API), puede aparecer en el catálogo
pero todavía no tener un servidor abrible, y la TUI lo dirá claramente en vez
de inventar un enlace.

## Actualización automática del programa

Además del catálogo (que se actualiza desde el APK), el **código** de
AniLinux Terminal se actualiza solo desde `origin/main`:

* Al arrancar (como máximo cada 6 horas) se consulta el repositorio.  Si hay
  una versión nueva, se aplica un `git pull --ff-only` y la TUI se reinicia
  sola con el código nuevo.
* `--update`, `--bootstrap` y `--self-update` fuerzan la comprobación.
* Si hay cambios locales en el código, la rama no es `main`, el historial ha
  divergido o no hay conexión, **no se cambia nada** y el programa arranca
  igualmente (se muestra un aviso solo cuando la comprobación es forzada).
* Para desactivarla: añade `"auto_update": false` a
  `~/.config/anilinux-terminal/settings.json`, usa `--no-self-update` o define
  `ANILINUX_NO_SELF_UPDATE=1`. Los archivos `.pyc`/`__pycache__` se ignoran al
  comprobar cambios locales.

Junto con la sección anterior, cuando sale una versión nueva del APK el
catálogo se fusiona solo al arrancar (o con `anilinux --update`, que también
fuerza la comprobación de código), sin tocar listas, favoritos, progreso ni
descargas.

## Sincronización automática de cuenta y listas

Al abrir la TUI, si hay una sesión guardada, se actualiza **antes de mostrar
la pantalla**:

* Se refresca el perfil (nombre, puntos, estado de la cuenta).
* Se reenvían los cambios que no confirmó el servidor (por ejemplo, marcar
  algo estando sin conexión): favoritos, siguiendo, ver más tarde, vistos y
  progreso de reproducción.
* Se descargan las listas del servidor y se fusionan sin borrar lo que tengas
  en local. Un favorito recién añadido o un episodio con avance más reciente
  se conserva aunque el servidor todavía no lo devuelva.

Si la API falla o devuelve una respuesta vacía, **no se cambia nada**: el
programa abre igualmente con la base local. Para desactivar esta
sincronización, añade `"auto_sync_lists": false` a
`~/.config/anilinux-terminal/settings.json`, usa `--no-sync-lists` o define
`ANILINUX_NO_SYNC_LISTS=1`. Con `--sync-lists` se fuerza aunque esté
desactivada.

Instalación del comando: se crea un symlink
`~/.local/bin/anilinux → ~/anilinux/anilinux`.  Si `~/.local/bin` no está en
tu `PATH`, añádelo a tu shell.  Si mueves el proyecto a otra ruta, recrea el
symlink con `ln -sf RUTA/nueva/anilinux ~/.local/bin/anilinux`.

## Actualizar en otro dispositivo

```bash
cd ~/anilinux
git pull --ff-only
anilinux --update
```

`git pull --ff-only` actualiza el código y `--update` el catálogo.  Si el
`git pull` se queja de cambios locales, revisa `git status` y guarda una
copia antes de forzar nada: no hace falta borrar el proyecto ni la base de
datos.

## Estructura del proyecto

```
anilinux/
├── anilinux                  # lanzador ejecutable (además disponible como comando global `anilinux`)
└── anilinux_tui/
    ├── main.py             # arranque, importación de catálogo, sync inicial
    ├── api.py              # cliente del API v4 (auth, listas, sync)
    ├── database.py         # SQLite: esquema, import del APK, bulk/incremental
    ├── session.py          # sesión persistente (token + usuario)
    ├── accountsync.py      # sincronización de cuenta/listas al arrancar
    ├── selfupdate.py       # actualización del código desde origin/main
    ├── tui.py              # primitivas ANSI: teclado, colores, cajas
    └── app.py              # secciones y pantallas (rail + menús + listas)
```

## Datos

| Archivo | Contenido |
|---|---|
| `~/.local/share/anilinux-terminal/catalog.db` | catálogo + tus listas locales |
| `~/.local/share/anilinux-terminal/app-release.apk` | APK oficial cacheado (fuente del catálogo) |
| `~/.config/anilinux-terminal/session.json` | token de sesión (chmod 600) |
| `~/.config/anilinux-terminal/settings.json` | preferencias (reproductor, etc.) |

Variables de entorno opcionales: `ANILINUX_DATA_DIR` y
`ANILINUX_CONFIG_DIR` cambian esos directorios, y `ANILINUX_APK` la ruta del
APK.  Por compatibilidad, las antiguas `KAWAII_*` siguen aceptándose y los
datos viejos en `~/.config/kawaii-linux` y `~/.local/share/kawaii-linux` se
migran automáticamente al primer arranque si el destino no existe.

## Notas

* Es necesario instalar el reproductor: `mpv` (`apt install mpv`); sin él, la TUI
  permite navegar por el catálogo, pero no reproducir.
* Las conversaciones con el servidor usan las mismas cabeceras y cuerpo
  JSON que la app (`{"e": correo, "p": contraseña}`, `{"n": nombre, …}`),
  de modo que la cuenta y las listas son **las mismas** que en el móvil.
* **Tokens `kp2:`**: la app Android 13.7 usa un nuevo formato de token `kp2:` en
  los enlaces de los jugadores.  Esta versión incluye un descodificador propio que
  intenta transformar esos tokens a enlaces compatibles con la resolución
  habitual (servidores Delta/Byse y otros).  El primer arranque importa el catálogo
  del APK oficial; los nuevos tokens `kp2:` se fusionan con la base existente mediante
  `INSERT OR IGNORE`, por lo que **no se borran listas, favoritos, progreso ni
  descargas**.  Si el descodificador no puede transformar un token concreto, la
  reproducción falling back al flujo clásico o muestra un error amigable.
* Este programa no es original ni pretende serlo. Unicamente busca adaptar la aplicación kawaii animes a linux, con el fin de hacer accesible el contenido al mayor número de personas posible. Todo el crédito a: https://github.com/animelhd/kawaii-animes  
  
