# -*- coding: utf-8 -*-
"""Configuración y rutas de AniLinux Terminal."""
import glob
import json
import os

APP_NAME = "AniLinux Terminal"
APP_VERSION = "1.0.0"

# API v4 heredada: solo se usa como último recurso para el catálogo
# (bulk-sync/sync v4); las cuentas y listas ya no viven aquí.
BASE_URL = "https://api.kawaiianimes.app/api/v4"
# Backend actual de la app oficial (2.1.x): catálogo, cuentas, listas y
# progreso.  Su /sync trae el catálogo al día con las cabeceras de la app
# de escritorio (Format 2 / Platform linux), y los enlaces llegan
# protegidos pero reales (kp2: / kce1.c2_…); ver extractors.decode_kp2.
# Cuentas: /me, /me/library, /me/lists/..., /me/progress, /auth/...
BASE_V2_URL = "https://apiv2.kawaiianimes.app/api"
USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)
ACCEPT_LANGUAGE = "es-419,es;q=0.9,en;q=0.8"

# --- Rutas -------------------------------------------------------------
# Compatibilidad: siguen aceptándose las variables KAWAII_* antiguas.
def _env(var, old):
    return os.environ.get(var) or os.environ.get(old)

def _home(*parts):
    return os.path.join(os.path.expanduser("~"), *parts)

DATA_DIR = _env("ANILINUX_DATA_DIR", "KAWAII_DATA_DIR") \
    or _home(".local", "share", "anilinux-terminal")
CONFIG_DIR = _env("ANILINUX_CONFIG_DIR", "KAWAII_CONFIG_DIR") \
    or _home(".config", "anilinux-terminal")
DB_PATH = os.path.join(DATA_DIR, "catalog.db")
SESSION_PATH = os.path.join(CONFIG_DIR, "session.json")
SETTINGS_PATH = os.path.join(CONFIG_DIR, "settings.json")
DEVICE_ID_PATH = os.path.join(CONFIG_DIR, "device_id")

# directorios usados por versiones antiguas (se migran al primer arranque)
_OLD_DIRS = {
    _home(".local", "share", "kawaii-linux"): DATA_DIR,
    _home(".config", "kawaii-linux"): CONFIG_DIR,
}

OFFICIAL_APK_URL = (
    "https://github.com/animelhd/kawaii-animes/raw/main/app-release.apk"
)
CACHED_APK_PATH = os.path.join(DATA_DIR, "app-release.apk")

# --- Actualización automática del catálogo desde el repo upstream -------
# Cuando la app oficial publica un APK nuevo en GitHub, aquí se detecta
# (sha de blob git + tamaño, sin descargar los ~25 MB) y se descarga y
# fusiona solo si cambió.  Intervalo entre comprobaciones: 6 horas.
UPSTREAM_REPO = "animelhd/kawaii-animes"
UPSTREAM_APK_NAME = "app-release.apk"
UPSTREAM_APK_API_URL = (
    "https://api.github.com/repos/%s/contents/%s?ref=main"
    % (UPSTREAM_REPO, UPSTREAM_APK_NAME)
)
CATALOG_UPDATE_INTERVAL = 6 * 3600

CANDIDATE_APKS = [
    CACHED_APK_PATH,
    _home("Descargas", "app-release.apk"),
    _home("Downloads", "app-release.apk"),
    _home("Descargas", "Descargas", "app-release.apk"),
]

def _migrate_old_dirs():
    """Tras el renombrado mueve los datos de ~/.config/kawaii-linux y
    ~/.local/share/kawaii-linux si el destino aún no existe."""
    for old, new in _OLD_DIRS.items():
        if old != new and os.path.isdir(old) and not os.path.exists(new):
            try:
                os.rename(old, new)
            except OSError:
                pass      # migración best-effort: se crea el nuevo vacío

def ensure_dirs():
    _migrate_old_dirs()
    os.makedirs(DATA_DIR, exist_ok=True)
    # La config guarda el token de sesión: directorio solo para el dueño.
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)

def get_device_id():
    """Identificador estable de este equipo para /auth/login y /register.

    El backend actual exige ``device_id`` (>= 16 caracteres), ``device_name``
    y ``platform``.  Se guarda en config con permisos 0600 para no parecer
    un dispositivo nuevo en cada inicio de sesión."""
    try:
        with open(DEVICE_ID_PATH, "r", encoding="utf-8") as f:
            value = f.read().strip()
        if len(value) >= 16:
            return value
    except OSError:
        pass
    value = os.urandom(16).hex()
    try:
        ensure_dirs()
        directory = os.path.dirname(DEVICE_ID_PATH) or "."
        tmp = os.path.join(directory, ".device-%d.tmp" % os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(value + "\n")
            os.replace(tmp, DEVICE_ID_PATH)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    except OSError:
        pass
    return value

def find_apk():
    """Busca el APK en rutas habituales o en las variables ANILINUX_APK / KAWAII_APK.

    Si hay varios (app-release.apk, app-release(1).apk...) gana el más
    nuevo por fecha de modificación: cubre descargas actualizadas."""
    env = _env("ANILINUX_APK", "KAWAII_APK")
    if env and os.path.isfile(env):
        return env            # elección explícita del usuario
    hits = []
    for c in list(CANDIDATE_APKS):
        if c and os.path.isfile(c):
            hits.append(os.path.realpath(c))
    for folder in (_home("Descargas"), _home("Downloads")):
        hits.extend(glob.glob(os.path.join(folder, "app-release*.apk")))
    hits = [h for h in set(hits) if os.path.isfile(h)]

    def _mtime(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0.0        # carrera/symlink roto: cuenta como antiguo

    hits.sort(key=_mtime, reverse=True)
    return hits[0] if hits else None

# --- Preferencias -------------------------------------------------------
DEFAULT_SETTINGS = {
    "player": "auto",          # auto | mpv | browser
    "incremental_sync": True,  # sincronizar catálogo al arrancar
    "last_language": "0",      # idioma preferido para reproducir
    "auto_update": True,       # actualizar el programa desde origin/main
    "auto_update_catalog": True,  # APK nuevo en GitHub → fusionar catálogo
    "auto_rebuild_catalog": True,  # reconstrucción completa (API) al arrancar
    "auto_rebuild_catalog_days": 7,  # ... como mucho una vez cada N dias
    "auto_sync_lists": True,   # sincronizar cuenta y listas al arrancar
}

def load_settings():
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        s = dict(DEFAULT_SETTINGS)
        s.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
        return s
    except Exception:
        return dict(DEFAULT_SETTINGS)

def save_settings(settings):
    ensure_dirs()
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
    try:
        os.chmod(SETTINGS_PATH, 0o600)
    except OSError:
        pass

# --- Etiquetas comunes ---------------------------------------------------
LANGUAGE_LABELS = {"0": "Subtitulado", "1": "Latino", "2": "Castellano"}
LANGUAGE_SHORT = {"0": "SUB", "1": "LAT", "2": "CAS"}
TYPE_LABELS = {"TV": "Serie", "Movie": "Película", "OVA": "OVA", "ONA": "ONA", "Special": "Especial"}
STATUS_LABELS = {0: "Finalizado", 1: "En emisión"}
BROADCAST_DAYS = {1: "Lunes", 2: "Martes", 3: "Miércoles", 4: "Jueves",
                  5: "Viernes", 6: "Sábado", 7: "Domingo"}

def fmt_views(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "0"
    if n >= 1_000_000_000:
        return f"{n/1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(n)

def safe_terminal_size(fallback=(100, 30)):
    try:
        import shutil
        size = shutil.get_terminal_size(fallback)
        return size.columns, size.lines
    except Exception:
        return fallback
