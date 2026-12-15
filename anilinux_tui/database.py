# -*- coding: utf-8 -*-
"""Base de datos local (SQLite) de AniLinux Terminal.

Mismo esquema de catálogo que usa la app Android, de modo que el catálogo
incluido en el APK (assets/databases/kawaii_animes.db) se puede importar
directamente.  Cuando no hay APK disponible, se reconstruye desde el API
público con /bulk-sync (server → anime → episode → player).

Sincronización incremental con POST /sync usando cursores:
  lei   = MAX(EpisodeEntity.id)
  laua  = MAX(AnimeEntity.updated_at)
  lpua  = MAX(PlayerEntity.updated_at)
"""
import os
import shutil
import sqlite3
import time
import zipfile

SCHEMA = """
CREATE TABLE IF NOT EXISTS AnimeEntity (
    id INTEGER PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    name_alternative TEXT,
    poster TEXT,
    banner TEXT,
    overview TEXT,
    aired TEXT,
    type TEXT NOT NULL,
    status INTEGER NOT NULL DEFAULT 0,
    genres TEXT,
    rating TEXT,
    vote_average REAL NOT NULL DEFAULT 0.0,
    season TEXT,
    broadcast INTEGER NOT NULL DEFAULT 0,
    prequel INTEGER,
    sequel INTEGER,
    related TEXT,
    views INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS EpisodeEntity (
    id INTEGER PRIMARY KEY NOT NULL,
    number INTEGER NOT NULL,
    anime_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    ad_rewarded INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS PlayerEntity (
    id INTEGER PRIMARY KEY NOT NULL,
    link TEXT NOT NULL,
    language TEXT NOT NULL,
    server_id INTEGER NOT NULL,
    episode_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ServerEntity (
    id INTEGER PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    embed TEXT,
    status INTEGER
);
CREATE TABLE IF NOT EXISTS UserFavorite (
    anime_id INTEGER NOT NULL, user_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (anime_id, user_id));
CREATE TABLE IF NOT EXISTS UserWatching (
    anime_id INTEGER NOT NULL, user_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (anime_id, user_id));
CREATE TABLE IF NOT EXISTS UserView (
    anime_id INTEGER NOT NULL, user_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (anime_id, user_id));
CREATE TABLE IF NOT EXISTS UserWatchLater (
    anime_id INTEGER NOT NULL, user_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (anime_id, user_id));
CREATE TABLE IF NOT EXISTS WatchProgressEntity (
    episode_id INTEGER NOT NULL, user_id INTEGER NOT NULL DEFAULT 0,
    anime_id INTEGER NOT NULL, episode_number INTEGER NOT NULL,
    position_ms INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '', completed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (episode_id, user_id));
CREATE TABLE IF NOT EXISTS ViewedEpisodeEntity (
    episode_id INTEGER NOT NULL, user_id INTEGER NOT NULL DEFAULT 0,
    anime_id INTEGER NOT NULL, viewed_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (episode_id, user_id));
CREATE TABLE IF NOT EXISTS SearchedAnimeEntity (
    anime_id INTEGER PRIMARY KEY NOT NULL, visited_at TEXT NOT NULL DEFAULT ''
);
-- Cambios hechos sin conexión (o no confirmados por el servidor) que se
-- reintentan al arrancar.  Así la sincronización automática nunca pierde
-- acciones del usuario.
CREATE TABLE IF NOT EXISTS PendingSync (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 0,
    op TEXT NOT NULL,
    table_name TEXT NOT NULL DEFAULT '',
    anime_id INTEGER NOT NULL DEFAULT 0,
    episode_id INTEGER NOT NULL DEFAULT 0,
    episode_number INTEGER NOT NULL DEFAULT 0,
    position_ms INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    completed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS _kmeta (k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX IF NOT EXISTS idx_episodes_anime ON EpisodeEntity(anime_id);
CREATE INDEX IF NOT EXISTS idx_players_episode ON PlayerEntity(episode_id);
CREATE INDEX IF NOT EXISTS idx_players_updated ON PlayerEntity(updated_at);
CREATE INDEX IF NOT EXISTS idx_animes_updated ON AnimeEntity(updated_at);
CREATE INDEX IF NOT EXISTS idx_progress_updated ON WatchProgressEntity(updated_at);
CREATE INDEX IF NOT EXISTS idx_progress_user_updated ON WatchProgressEntity(user_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_fav_user_updated ON UserFavorite(user_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_watching_user_updated ON UserWatching(user_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_later_user_updated ON UserWatchLater(user_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_view_user_updated ON UserView(user_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_pending_user ON PendingSync(user_id, id);
"""

ANIME_COLS = (
    "id, name, name_alternative, poster, banner, overview, aired, type, status, "
    "genres, rating, vote_average, season, broadcast, prequel, sequel, related, "
    "views, updated_at"
)

# Orden del catálogo completo: primero servidores, luego animes/episodios/players
BULK_TARGETS = ("server", "anime", "episode", "player")
BULK_PAGE = 400

from . import extractors

SRC_UPSERT = {
    "server": "INSERT OR REPLACE INTO ServerEntity (id, name, position, embed, status) "
              "VALUES (?, ?, ?, ?, ?)",
    "anime": "INSERT OR REPLACE INTO AnimeEntity (id, name, name_alternative, poster, "
             "banner, overview, aired, type, status, genres, rating, vote_average, "
             "season, broadcast, prequel, sequel, related, views, updated_at) "
             "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
    "episode": "INSERT OR REPLACE INTO EpisodeEntity (id, number, anime_id, created_at, ad_rewarded) "
               "VALUES (?, ?, ?, ?, 0)",
    "player": "INSERT OR REPLACE INTO PlayerEntity (id, link, language, server_id, episode_id, updated_at) "
              "VALUES (?, ?, ?, ?, ?, ?)",
}


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _safe_int(value, default=0):
    """int() tolerante: None/texto no numerico -> default (sin abortar el lote)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Catalog:
    """Gestión de la base de datos local."""

    def __init__(self, path):
        self.path = path
        self.con = sqlite3.connect(path)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA foreign_keys=ON")
        self._ensure_schema()

    # ------------------------------------------------------------------ #
    # infraestructura
    # ------------------------------------------------------------------ #
    def _ensure_schema(self):
        self.con.executescript(SCHEMA)
        self._repair_embeds()
        self.con.commit()

    def _repair_embeds(self):
        """Repara dominios señuelo que versiones anteriores guardaron.

        La v4 API llegó a entregar en `em` dominios que no existen en DNS
        (byseragci.com, luluvdoq.com…); el real de cada servidor es el
        canónico por nombre."""
        try:
            rows = self.con.execute("SELECT name, embed FROM ServerEntity").fetchall()
        except sqlite3.Error:
            return
        for row in rows:
            fixed = extractors.canonical_embed(row["name"], row["embed"])
            if fixed and fixed != row["embed"]:
                self.con.execute("UPDATE ServerEntity SET embed=? WHERE name=?",
                                 (fixed, row["name"]))

    def _table_meta(self, key):
        try:
            row = self.con.execute("SELECT v FROM _kmeta WHERE k=?", (key,)).fetchone()
            return row["v"] if row else None
        except sqlite3.Error:
            return None

    def set_meta(self, key, value):
        self.con.execute("INSERT OR REPLACE INTO _kmeta (k, v) VALUES (?, ?)",
                         (key, str(value)))
        self.con.commit()

    def get_meta(self, key, default=None):
        val = self._table_meta(key)
        return default if val is None else val

    def close(self):
        try:
            self.con.close()
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------------ #
    # importación del catálogo incluido en el APK
    # ------------------------------------------------------------------ #
    @staticmethod
    def _apk_db_name(names):
        """Nombre de la BD del catálogo dentro del APK (por prioridad).

        Dos pasadas para no depender del orden del ZIP: primero la ruta
        exacta, luego cualquier kawaii_animes.db, y solo al final otro
        .db bajo assets/."""
        for wanted in ("assets/databases/kawaii_animes.db",):
            if wanted in names:
                return wanted
        for n in names:
            if n.endswith("kawaii_animes.db"):
                return n
        for n in names:
            if n.endswith(".db") and n.startswith("assets/"):
                return n
        return None

    @staticmethod
    def _valid_catalog_file(path):
        """True si el archivo es una BD SQLite de catalogo sana y con datos."""
        try:
            con = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
            try:
                ok = con.execute("PRAGMA integrity_check").fetchone()
                if not ok or ok[0] != "ok":
                    return False
                tables = {r[0] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'")}
                if not {"AnimeEntity", "EpisodeEntity", "PlayerEntity",
                        "ServerEntity"} <= tables:
                    return False
                return con.execute(
                    "SELECT COUNT(*) FROM AnimeEntity").fetchone()[0] > 0
            finally:
                con.close()
        except sqlite3.Error:
            return False

    def import_from_apk(self, apk_path, progress=None):
        """Extrae la base de datos del APK y la usa como catálogo.

        La BD extraída se valida (integridad + tablas + datos) antes de
        sustituir la actual; si no es válida se conserva la anterior y
        se guarda una copia en ``<bd>.bak-import`` por seguridad."""
        with zipfile.ZipFile(apk_path) as zf:
            target = self._apk_db_name(zf.namelist())
            if not target:
                raise FileNotFoundError("El APK no contiene una base de datos.")
            tmp = self.path + ".import"
            with zf.open(target) as src, open(tmp, "wb") as dst:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    dst.write(chunk)
        if not self._valid_catalog_file(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise ValueError("la base de datos del APK no es válida")
        if os.path.isfile(self.path):
            try:
                shutil.copyfile(self.path, self.path + ".bak-import")
            except OSError:
                pass
        self.close()
        # Al sustituir el archivo hay que retirar también el WAL/SHM del
        # anterior: si quedaran, SQLite podría aplicar sus frames a la
        # base nueva (de otro origen) al abrirla.
        for suffix in ("-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass
        os.replace(tmp, self.path)
        self.con = sqlite3.connect(self.path)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA foreign_keys=ON")
        self.con.executescript(SCHEMA)
        self.con.commit()
        return self.count_animes()

    def import_from_apk_merge(self, apk_path):
        """Fusiona el catálogo del APK con la BD actual, SIN tocar las
        tablas de usuario (listas, progreso, descargas...).

        * Servidores: se toman del APK pero con dominio canónico (el APK
          nuevo los lleva ofuscados como kce1…; el real sale por nombre).
          Si el canónico sale vacío se conserva el embed local previo.
        * Animes: REPLACE solo si el ``updated_at`` del APK no es más
          viejo que el local (un APK atrasado no regresa metadatos ya
          sincronizados).  Episodios: REPLACE (sin marca temporal útil).
        * Players: INSERT OR IGNORE para no pisar los tokens viejos,
          que siguen operativos (los kp2 del APK aún no se reproduzcan).
        """
        with zipfile.ZipFile(apk_path) as zf:
            target = self._apk_db_name(zf.namelist())
            if not target:
                raise FileNotFoundError("El APK no contiene base de datos.")
            tmp = self.path + ".apkmerge"
            with zf.open(target) as src, open(tmp, "wb") as dst:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    dst.write(chunk)
        added = 0
        try:
            self.con.execute("ATTACH DATABASE ? AS apkmerge", (tmp,))
            for r in self.con.execute(
                    "SELECT id, name, position, embed, status "
                    "FROM apkmerge.ServerEntity"):
                emb = extractors.canonical_embed(r["name"], r["embed"])
                if not emb:
                    # Sin dominio resoluble para este servidor: no borrar
                    # un embed local que pudiera seguir siendo válido.
                    prev = self.con.execute(
                        "SELECT embed FROM ServerEntity WHERE id = ?",
                        (r["id"],)).fetchone()
                    emb = prev[0] if prev else ""
                self.con.execute(
                    "INSERT OR REPLACE INTO ServerEntity "
                    "(id, name, position, embed, status) VALUES (?,?,?,?,?)",
                    (r["id"], r["name"], r["position"], emb, r["status"]))
            self.con.execute(
                "INSERT OR REPLACE INTO AnimeEntity "
                "(id, name, name_alternative, poster, banner, overview, "
                "aired, type, status, genres, rating, vote_average, season, "
                "broadcast, prequel, sequel, related, views, updated_at) "
                "SELECT inc.id, inc.name, inc.name_alternative, inc.poster, "
                "inc.banner, inc.overview, inc.aired, inc.type, inc.status, "
                "inc.genres, inc.rating, inc.vote_average, inc.season, "
                "inc.broadcast, inc.prequel, inc.sequel, inc.related, "
                "inc.views, inc.updated_at FROM apkmerge.AnimeEntity inc "
                "WHERE NOT EXISTS (SELECT 1 FROM AnimeEntity cur "
                "WHERE cur.id = inc.id AND cur.updated_at > inc.updated_at)")
            self.con.execute(
                "INSERT OR REPLACE INTO EpisodeEntity "
                "(id, number, anime_id, created_at, ad_rewarded) "
                "SELECT id, number, anime_id, created_at, 0 "
                "FROM apkmerge.EpisodeEntity")
            before = self.count_players()
            self.con.execute(
                "INSERT OR IGNORE INTO PlayerEntity "
                "(id, link, language, server_id, episode_id, updated_at) "
                "SELECT id, link, language, server_id, episode_id, updated_at "
                "FROM apkmerge.PlayerEntity")
            self.con.commit()
            added = self.count_players() - before
            return added, self.count_animes(), self.count_players()
        finally:
            # Rollback primero: un error a mitad deja la transacción
            # abierta, y sin DESHACERLA el DETACH falla en silencio y la
            # conexión queda apegada a la temporal (ya borrada).
            try:
                self.con.rollback()
            except sqlite3.Error:
                pass
            try:
                self.con.execute("DETACH DATABASE apkmerge")
            except sqlite3.Error:
                pass
            try:
                os.remove(tmp)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # catálogo completo desde el API (fallback si no hay APK)
    # ------------------------------------------------------------------ #
    def bootstrap_from_api(self, api_ref, progress=None):
        """Descarga el catálogo completo paginando POST /bulk-sync.

        Devuelve el número de animes del catálogo resultante.  Solo marca
        `bootstrap_done` cuando hay animes: el API v4 actual devuelve
        `a/e/p` vacíos, así que un resultado vacío no debe darse por bueno.
        """
        complete = True
        for target in BULK_TARGETS:
            last_id = 0
            guard = 0
            target_done = False
            while guard < 1000:
                guard += 1
                resp = api_ref.bulk_sync(target, last_id, BULK_PAGE)
                self.apply_sync_payload(resp)
                new_last = _safe_int(resp.get("li"), last_id)
                has_more = bool(resp.get("hm"))
                if progress:
                    progress(target, new_last)
                # Sin más páginas: objetivo completo.  Sin avance: cortar
                # sin darlo por completo (la API no progresa con esto).
                if not has_more:
                    target_done = True
                    break
                if new_last <= last_id:
                    break
                last_id = new_last
            if not target_done:
                complete = False
        total = self.count_animes()
        if complete:
            # Marca de la ultima reconstruccion completa (para la
            # automatica al arrancar); bootstrap_done solo con datos.
            self.set_meta("last_bootstrap", str(int(time.time())))
            if total > 0:
                self.set_meta("bootstrap_done", "1")
        return total

    # ------------------------------------------------------------------ #
    # aplicación de paquetes de sincronización
    # ------------------------------------------------------------------ #
    @staticmethod
    def _anime_row(d):
        return (_safe_int(d.get("id"), None), d.get("n") or "", d.get("na"),
                d.get("p"), d.get("b"), d.get("o"), d.get("ai"),
                d.get("t") or "TV", _safe_int(d.get("s")),
                d.get("g"), d.get("r"), _safe_float(d.get("va")), d.get("sn"),
                _safe_int(d.get("bc")), d.get("pq"), d.get("sq"), d.get("rl"),
                _safe_int(d.get("v")), d.get("ua") or "")

    @staticmethod
    def _episode_row(d):
        return (_safe_int(d.get("id"), None), _safe_int(d.get("n")),
                _safe_int(d.get("aid")), d.get("ca") or "")

    @staticmethod
    def _player_row(d):
        return (_safe_int(d.get("id"), None), d.get("lk") or "",
                str(d.get("lg")) if d.get("lg") is not None else "0",
                _safe_int(d.get("sid")), _safe_int(d.get("eid")),
                d.get("ua") or "")

    @staticmethod
    def _server_row(d):
        name = d.get("n") or ""
        st = d.get("st")
        return (_safe_int(d.get("id"), None), name, _safe_int(d.get("po")),
                extractors.canonical_embed(name, d.get("em") or ""),
                None if st is None else _safe_int(st))

    def _upsert(self, target, rows):
        """Inserta filas de un target SIN confirmar (lo hace apply_sync_payload)."""
        if not rows:
            return 0
        stmt = SRC_UPSERT[target]
        builder = {"server": self._server_row, "anime": self._anime_row,
                   "episode": self._episode_row,
                   "player": self._player_row}[target]
        # Filas sin id entero valido se descartan: un id None en una PK
        # INTEGER crearia un rowid autogenerado silenciosamente.
        args = [r for r in (builder(d) for d in rows) if r[0] is not None]
        if args:
            self.con.executemany(stmt, args)
        return len(args)

    def _upsert_player_ignore(self, rows):
        """INSERT OR IGNORE de players (enlaces protegidos kce1.*).

        Un decoy kce1 nunca debe pisar un enlace bueno ya conocido; solo
        rellena huecos (players nuevos sin nada mejor en local)."""
        args = [r for r in (self._player_row(d) for d in rows)
                if r[0] is not None]
        if args:
            self.con.executemany(
                "INSERT OR IGNORE INTO PlayerEntity "
                "(id, link, language, server_id, episode_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)", args)
        return len(args)

    def apply_sync_payload(self, payload, protect_links=False):
        """Procesa un SyncResponseDto: {'a':[], 'e':[], 'p':[], 's':[], ...}.

        Todo el paquete va en una transacción: si una parte falla, no se
        confirma nada (los cursores no avanzan a medias).  Con
        ``protect_links`` (sync apiv2), los players con enlace kce1.*
        (protegidos/decoy sin prueba nativa) solo rellenan huecos."""
        try:
            n = 0
            n += self._upsert("anime", payload.get("a") or [])
            n += self._upsert("episode", payload.get("e") or [])
            players = payload.get("p") or []
            if protect_links:
                normal = [d for d in players
                          if not str(d.get("lk") or "").startswith("kce1.")]
                decoy = [d for d in players
                         if str(d.get("lk") or "").startswith("kce1.")]
                n += self._upsert("player", normal)
                n += self._upsert_player_ignore(decoy)
            else:
                n += self._upsert("player", players)
            n += self._upsert("server", payload.get("s") or [])
            self.con.commit()
        except Exception:
            self.con.rollback()
            raise
        return n

    def incremental_sync(self, api_ref, progress=None, token=None):
        """Sincroniza el catálogo con el backend actual (apiv2, protocolo
        de escritorio) y, si ese falla en la primera página, con la v4
        heredada.  Devuelve filas aplicadas.

        La paginación de apiv2 sigue el cursor `c` de cada respuesta
        (lei/laua/lai/lpua/lpi), igual que la app oficial; sin cursor en
        la respuesta se recalculan los máximos locales como antes."""
        total = 0
        if hasattr(api_ref, "sync_v2"):
            total = self._incremental_sync_v2(api_ref, progress, token)
            if total is not None:
                return total
            # None: la primera página v2 falló; probar la v4 heredada.
            total = 0
        lei = int(self.max_episode_id() or 0)
        laua = self.max_anime_updated() or "1970-01-01"
        lpua = self.max_player_updated() or "1970-01-01"
        guard = 0
        while guard < 2000:
            guard += 1
            resp = api_ref.sync(lei, laua, lpua)
            applied = self.apply_sync_payload(resp, protect_links=False)
            total += applied
            if progress:
                progress(applied)
            if not resp.get("hm"):
                break
            new_lei = self.max_episode_id()
            new_laua = self.max_anime_updated()
            new_lpua = self.max_player_updated()
            if new_lei == lei and new_laua == laua and new_lpua == lpua:
                break
            lei, laua, lpua = int(new_lei or lei), new_laua, new_lpua
        return total

    def _incremental_sync_v2(self, api_ref, progress, token):
        """Bucle apiv2 con cursor del servidor.  None si la primera
        petición falla (el llamador probará la v4); un fallo a mitad de
        la paginación sí se propaga, pero lo ya aplicado queda aplicado."""
        cur = {
            "lei": int(self.max_episode_id() or 0),
            "laua": self.max_anime_updated() or "1970-01-01",
            "lai": int(self.max_anime_id() or 0),
            "lpua": self.max_player_updated() or "1970-01-01",
            "lpi": int(self.max_player_id() or 0),
        }
        # Reparación única: si la base guarda enlaces señuelo `kce1.…`
        # (de syncs sin cabeceras de escritorio), se re-piden los players
        # desde el principio; el servidor devuelve en kp2 real los que
        # entraron desde la migración a apiv2 y pisa los señuelos.  Sin
        # señuelos esto no se repite nunca (coste normal incremental).
        if self._scalar(
                "SELECT COUNT(*) FROM PlayerEntity WHERE link LIKE 'kce1.%'"):
            cur["lpua"] = "1970-01-01"
            cur["lpi"] = 0
        total = 0
        guard = 0
        while guard < 2000:
            guard += 1
            try:
                resp = api_ref.sync_v2(
                    cur["lei"], cur["laua"], cur["lpua"], token=token,
                    lai=cur["lai"], lpi=cur["lpi"])
            except Exception:
                if guard == 1 and total == 0:
                    return None
                raise
            applied = self.apply_sync_payload(resp, protect_links=True)
            total += applied
            if progress:
                progress(applied)
            if not resp.get("hm"):
                break
            nxt = resp.get("c")
            if isinstance(nxt, dict) and nxt:
                new_cur = {
                    "lei": _safe_int(nxt.get("lei"), cur["lei"]),
                    "laua": str(nxt.get("laua") or cur["laua"]),
                    "lai": _safe_int(nxt.get("lai"), cur["lai"]),
                    "lpua": str(nxt.get("lpua") or cur["lpua"]),
                    "lpi": _safe_int(nxt.get("lpi"), cur["lpi"]),
                }
            else:
                new_cur = {
                    "lei": int(self.max_episode_id() or cur["lei"]),
                    "laua": self.max_anime_updated() or cur["laua"],
                    "lai": int(self.max_anime_id() or cur["lai"]),
                    "lpua": self.max_player_updated() or cur["lpua"],
                    "lpi": int(self.max_player_id() or cur["lpi"]),
                }
            # Sin avance: parar en vez de repetir la misma página.
            if new_cur == cur:
                break
            cur = new_cur
        return total

    # ------------------------------------------------------------------ #
    # estadísticas / cursores
    # ------------------------------------------------------------------ #
    def _scalar(self, sql, params=()):
        try:
            row = self.con.execute(sql, params).fetchone()
            if row is None:
                return None
            return row[0]
        except sqlite3.Error as exc:
            # Una tabla opcional ausente cuenta como vacía; cualquier otro
            # error (p. ej. corrupción) debe verse, no disfrazarse de 0.
            if "no such table" in str(exc):
                return None
            raise

    def count_animes(self):
        return int(self._scalar("SELECT COUNT(*) FROM AnimeEntity") or 0)

    def count_episodes(self):
        return int(self._scalar("SELECT COUNT(*) FROM EpisodeEntity") or 0)

    def count_players(self):
        return int(self._scalar("SELECT COUNT(*) FROM PlayerEntity") or 0)

    def count_servers(self):
        return int(self._scalar("SELECT COUNT(*) FROM ServerEntity") or 0)

    def has_user_data(self):
        """True si hay listas, progreso o descargas que no se deben perder."""
        for table in ("UserFavorite", "UserWatchLater", "UserWatching",
                      "UserView", "WatchProgressEntity",
                      "ViewedEpisodeEntity", "DownloadedEpisodeEntity"):
            if self._scalar("SELECT COUNT(*) FROM " + table):
                return True
        return False

    def max_episode_id(self):
        return self._scalar("SELECT MAX(id) FROM EpisodeEntity") or 0

    def max_anime_updated(self):
        return self._scalar("SELECT MAX(updated_at) FROM AnimeEntity") or "1970-01-01"

    def max_player_updated(self):
        return self._scalar("SELECT MAX(updated_at) FROM PlayerEntity") or "1970-01-01"

    def max_anime_id(self):
        return self._scalar("SELECT MAX(id) FROM AnimeEntity") or 0

    def max_player_id(self):
        return self._scalar("SELECT MAX(id) FROM PlayerEntity") or 0

    # ------------------------------------------------------------------ #
    # consultas de catálogo (misma semántica que la app)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _anime_sql(extra=""):
        return ("SELECT a.id, a.name, a.name_alternative, a.poster, a.banner, a.overview, "
                "a.aired, a.type, a.status, a.genres, a.rating, a.vote_average, a.season, "
                "a.broadcast, a.prequel, a.sequel, a.related, a.views, a.updated_at "
                "FROM AnimeEntity a WHERE EXISTS "
                "(SELECT 1 FROM EpisodeEntity e WHERE e.anime_id = a.id)" + " " + extra)

    def _rows(self, sql, params=()):
        return [dict(r) for r in self.con.execute(sql, params).fetchall()]

    def new_animes(self, limit=60):
        return self._rows(self._anime_sql("ORDER BY a.id DESC LIMIT ?"), (limit,))

    def popular_animes(self, limit=60):
        return self._rows(self._anime_sql("ORDER BY a.views DESC LIMIT ?"), (limit,))

    def top_rated(self, limit=60):
        return self._rows(self._anime_sql("AND a.vote_average > 0 "
                                          "ORDER BY a.vote_average DESC LIMIT ?"), (limit,))

    def on_air(self, limit=60):
        return self._rows(self._anime_sql("AND a.status = 1 ORDER BY a.id DESC LIMIT ?"), (limit,))

    def finished(self, limit=60):
        return self._rows(self._anime_sql("AND a.status = 0 ORDER BY a.id DESC LIMIT ?"), (limit,))

    def by_type(self, t, limit=60):
        return self._rows(self._anime_sql("AND a.type = ? ORDER BY a.id DESC LIMIT ?"), (t, limit))

    def all_with_episodes(self):
        return self._rows(self._anime_sql("ORDER BY a.name ASC"))

    def with_language(self, lang, limit=60):
        return self._rows(
            "SELECT a.id, a.name, a.name_alternative, a.poster, a.banner, a.overview, "
            "a.aired, a.type, a.status, a.genres, a.rating, a.vote_average, a.season, "
            "a.broadcast, a.prequel, a.sequel, a.related, a.views, a.updated_at "
            "FROM AnimeEntity a INNER JOIN EpisodeEntity e ON e.anime_id = a.id "
            "INNER JOIN PlayerEntity p ON p.episode_id = e.id WHERE p.language = ? "
            "GROUP BY a.id ORDER BY MAX(p.id) DESC LIMIT ?", (lang, limit))

    def search(self, query, limit=80):
        q = f"%{query.strip()}%"
        return self._rows(self._anime_sql(
            "AND (a.name LIKE ? OR a.name_alternative LIKE ?) "
            "ORDER BY a.name ASC LIMIT ?"),
            (q, q, int(limit)))

    def by_genre(self, genre, limit=200):
        return self._rows(self._anime_sql(
            "AND a.genres LIKE ? ORDER BY a.name ASC LIMIT ?"),
            (f"%{genre}%", int(limit)))

    def calendar(self, broadcast_day):
        return self._rows(self._anime_sql(
            "AND a.broadcast = ? AND a.status = 1 ORDER BY a.aired DESC"),
            (int(broadcast_day),))

    def by_ids(self, ids):
        ids = [int(i) for i in ids if i]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return self._rows(
            "SELECT a.* FROM AnimeEntity a WHERE a.id IN (%s) ORDER BY a.name ASC" % marks,
            ids)

    def anime_by_id(self, anime_id):
        row = self.con.execute("SELECT * FROM AnimeEntity WHERE id = ?",
                               (int(anime_id),)).fetchone()
        return dict(row) if row else None

    def episodes_for_anime(self, anime_id):
        return [dict(r) for r in self.con.execute(
            "SELECT id, number, anime_id, created_at FROM EpisodeEntity "
            "WHERE anime_id = ? ORDER BY number ASC", (int(anime_id),)).fetchall()]

    def players_for_episode(self, episode_id):
        return [dict(r) for r in self.con.execute(
            "SELECT p.id AS player_id, p.link, p.language, p.server_id, p.episode_id, "
            "s.name AS server_name, s.embed, s.position "
            "FROM PlayerEntity p LEFT JOIN ServerEntity s ON s.id = p.server_id "
            "WHERE p.episode_id = ? ORDER BY s.position ASC, p.id ASC",
            (int(episode_id),)).fetchall()]

    def languages_for_episode(self, episode_id):
        rows = self.con.execute(
            "SELECT DISTINCT language FROM PlayerEntity WHERE episode_id = ? "
            "ORDER BY language ASC", (int(episode_id),)).fetchall()
        return [r[0] for r in rows]

    def languages_for_episodes(self, episode_ids):
        """Idiomas de muchos episodios en una sola consulta (para listados).

        Devuelve ``{episode_id: [idiomas]}`` con listas ordenadas, igual
        que ``languages_for_episode``; los episodios sin players no
        aparecen en el dict."""
        ids = [int(i) for i in episode_ids]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        out = {}
        for eid, lang in self.con.execute(
                "SELECT DISTINCT episode_id, language FROM PlayerEntity "
                "WHERE episode_id IN (%s) ORDER BY episode_id, language"
                % marks, ids):
            out.setdefault(int(eid), []).append(lang)
        return out

    def user_flags(self, user_id, anime_ids):
        """Banderas de listas de varios animes en 4 consultas.

        Devuelve ``{anime_id: (fav, viendo, luego, visto)}`` para los
        animes que estén en alguna lista; sustituye a llamar a
        ``has_list`` cuatro veces por fila en los listados."""
        ids = [int(i) for i in anime_ids]
        flags = {i: [False, False, False, False] for i in ids}
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        tables = ("UserFavorite", "UserWatching", "UserWatchLater",
                  "UserView")
        for pos, table in enumerate(tables):
            for (aid,) in self.con.execute(
                    "SELECT anime_id FROM %s WHERE user_id = ? "
                    "AND anime_id IN (%s)" % (table, marks),
                    [int(user_id)] + ids):
                if int(aid) in flags:
                    flags[int(aid)][pos] = True
        return {i: tuple(v) for i, v in flags.items()}

    def build_player_url(self, player):
        """URL de página real de reproducción (igual que la app).

        Delega en extractors: descifra el embed `kce1.` si hace falta,
        decodifica el enlace `kp2:` si lo hay (los planos van revertidos);
        devuelve "" si no se puede construir la página."""
        return extractors.page_url_for(player)

    def genres(self):
        counts = {}
        rows = self.con.execute(
            "SELECT genres FROM AnimeEntity WHERE genres IS NOT NULL AND genres != ''"
        ).fetchall()
        for (g,) in rows:
            for slug in g.split(","):
                slug = slug.strip()
                if slug:
                    counts[slug] = counts.get(slug, 0) + 1
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    # ------------------------------------------------------------------ #
    # listas de usuario (locales: user_id 0 = invitado)
    # ------------------------------------------------------------------ #
    def _user_list(self, table, user_id, limit):
        return self._rows(
            f"SELECT a.* FROM {table} l INNER JOIN AnimeEntity a ON a.id = l.anime_id "
            f"WHERE l.user_id = ? AND EXISTS (SELECT 1 FROM EpisodeEntity e WHERE e.anime_id = a.id) "
            f"ORDER BY l.updated_at DESC LIMIT ?", (int(user_id), limit))

    def favorites(self, user_id, limit=200):
        return self._user_list("UserFavorite", user_id, limit)

    def watching(self, user_id, limit=200):
        return self._user_list("UserWatching", user_id, limit)

    def watchlater(self, user_id, limit=200):
        return self._user_list("UserWatchLater", user_id, limit)

    def viewed(self, user_id, limit=200):
        return self._user_list("UserView", user_id, limit)

    def has_list(self, table, user_id, anime_id):
        return bool(self._scalar(
            f"SELECT COUNT(*) FROM {table} WHERE anime_id = ? AND user_id = ?",
            (int(anime_id), int(user_id))))

    def add_list(self, table, user_id, anime_id, updated_at=None,
                 _commit=True):
        self.con.execute(
            f"INSERT OR REPLACE INTO {table} (anime_id, user_id, updated_at) VALUES (?, ?, ?)",
            (int(anime_id), int(user_id), updated_at or _now()))
        if _commit:
            self.con.commit()

    def remove_list(self, table, user_id, anime_id, _commit=True):
        self.con.execute(
            f"DELETE FROM {table} WHERE anime_id = ? AND user_id = ?",
            (int(anime_id), int(user_id)))
        if _commit:
            self.con.commit()

    def discard_pending_progress(self, user_id, episode_id):
        """Descarta el progreso encolado de un episodio ya confirmado."""
        self.con.execute(
            "DELETE FROM PendingSync WHERE user_id = ? AND op = 'progress' "
            "AND episode_id = ?", (int(user_id), int(episode_id)))
        self.con.commit()

    def cancel_pending_list_ops(self, user_id, table_name, anime_id):
        """Descarta adds/removes pendientes de una lista ya confirmada.

        Al aplicar online un cambio (o al encolar el opuesto) la
        intención anterior encolada sin red no debe reproducirse luego:
        era justo lo contrario de lo confirmado."""
        self.con.execute(
            "DELETE FROM PendingSync WHERE user_id = ? AND table_name = ? "
            "AND anime_id = ? AND op IN ('add_favorite','remove_favorite',"
            "'add_watching','remove_watching','add_watchlater',"
            "'remove_watchlater','add_view','remove_view')",
            (int(user_id), table_name, int(anime_id)))
        self.con.commit()

    # ------------------------------------------------------------------ #
    # progreso y episodios vistos
    # ------------------------------------------------------------------ #
    def progress_rows(self, user_id, limit=80):
        return self._rows(
            "SELECT p.anime_id, p.episode_id, p.episode_number, p.position_ms, "
            "p.duration_ms, p.completed, p.updated_at, "
            "a.name AS anime_name, a.type AS anime_type "
            "FROM WatchProgressEntity p INNER JOIN AnimeEntity a ON a.id = p.anime_id "
            "WHERE p.user_id = ? ORDER BY p.updated_at DESC LIMIT ?", (int(user_id), limit))

    def episode_exists(self, episode_id):
        """True si el episodio esta en el catalogo local."""
        return bool(self._scalar(
            "SELECT COUNT(*) FROM EpisodeEntity WHERE id = ?",
            (int(episode_id),)))

    def continue_rows(self, user_id, limit=80, min_position_ms=20000):
        """Capítulos empezados y no terminados, del más reciente al más antiguo.

        Se excluyen los que ya están al 95 % o a menos de 15 s del final,
        aunque el servidor todavía los tenga como no completados.
        ``has_episode`` marca si el episodio existe en el catalogo local:
        el progreso puede venir de otro dispositivo con un catalogo mas
        nuevo (la fila se conserva y se muestra marcada, no reproducible
        aqui hasta que el catalogo local lo incluya)."""
        return self._rows(
            "SELECT p.anime_id, p.episode_id, p.episode_number, p.position_ms, "
            "p.duration_ms, p.completed, p.updated_at, "
            "a.name AS anime_name, a.type AS anime_type, "
            "EXISTS (SELECT 1 FROM EpisodeEntity e WHERE e.id = p.episode_id) "
            "AS has_episode "
            "FROM WatchProgressEntity p "
            "INNER JOIN AnimeEntity a ON a.id = p.anime_id "
            "WHERE p.user_id = ? AND p.completed = 0 AND p.position_ms > ? "
            "AND (p.duration_ms <= 0 OR p.position_ms < p.duration_ms - 15000) "
            "ORDER BY p.updated_at DESC, p.episode_id DESC LIMIT ?",
            (int(user_id), int(min_position_ms), int(limit)))

    def progress_for_episode(self, user_id, episode_id):
        row = self.con.execute(
            "SELECT * FROM WatchProgressEntity "
            "WHERE user_id = ? AND episode_id = ?",
            (int(user_id), int(episode_id))).fetchone()
        return dict(row) if row else None

    def recent_episode_of_anime(self, user_id, anime_id):
        row = self.con.execute(
            "SELECT * FROM WatchProgressEntity WHERE user_id = ? AND anime_id = ? "
            "ORDER BY updated_at DESC LIMIT 1", (int(user_id), int(anime_id))).fetchone()
        return dict(row) if row else None

    def viewed_episodes(self, user_id, anime_id):
        rows = self.con.execute(
            "SELECT episode_id FROM ViewedEpisodeEntity WHERE user_id = ? AND anime_id = ?",
            (int(user_id), int(anime_id))).fetchall()
        return {int(r[0]) for r in rows}

    def progress_for_anime(self, user_id, anime_id):
        rows = self.con.execute(
            "SELECT episode_id, episode_number, completed FROM WatchProgressEntity "
            "WHERE user_id = ? AND anime_id = ?", (int(user_id), int(anime_id))).fetchall()
        return {int(r[0]): dict(ep=int(r[1]), completed=bool(r[2])) for r in rows}

    def mark_episode_viewed(self, user_id, episode_id, anime_id):
        self.con.execute(
            "INSERT OR REPLACE INTO ViewedEpisodeEntity "
            "(episode_id, user_id, anime_id, viewed_at) VALUES (?, ?, ?, ?)",
            (int(episode_id), int(user_id), int(anime_id), _now()))
        self.con.commit()

    def unmark_episode_viewed(self, user_id, episode_id):
        self.con.execute(
            "DELETE FROM ViewedEpisodeEntity WHERE episode_id = ? AND user_id = ?",
            (int(episode_id), int(user_id)))
        self.con.commit()

    def put_progress(self, user_id, episode_id, anime_id, episode_number,
                     position_ms=0, duration_ms=0, completed=True,
                     updated_at=None, _commit=True):
        """Guarda progreso; ``_commit=False`` para lotes en una transacción."""
        self.con.execute(
            "INSERT OR REPLACE INTO WatchProgressEntity "
            "(episode_id, user_id, anime_id, episode_number, position_ms, duration_ms, "
            "updated_at, completed) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (int(episode_id), int(user_id), int(anime_id), int(episode_number),
             int(position_ms), int(duration_ms), updated_at or _now(),
             1 if completed else 0))
        if _commit:
            self.con.commit()

    def delete_progress_anime(self, user_id, anime_id):
        self.con.execute(
            "DELETE FROM WatchProgressEntity WHERE user_id = ? AND anime_id = ?",
            (int(user_id), int(anime_id)))
        self.con.commit()

    def is_episode_viewed(self, user_id, episode_id):
        return bool(self._scalar(
            "SELECT COUNT(*) FROM ViewedEpisodeEntity WHERE episode_id = ? AND user_id = ?",
            (int(episode_id), int(user_id))))

    # ------------------------------------------------------------------ #
    # historial de búsqueda
    # ------------------------------------------------------------------ #
    def push_search(self, anime_id):
        self.con.execute(
            "INSERT OR REPLACE INTO SearchedAnimeEntity (anime_id, visited_at) VALUES (?, ?)",
            (int(anime_id), _now()))
        self.con.commit()

    def search_history(self, limit=20):
        return self._rows(
            "SELECT s.anime_id AS id FROM SearchedAnimeEntity s "
            "ORDER BY s.visited_at DESC LIMIT ?", (int(limit),))

    # ------------------------------------------------------------------ #
    # sincronización de listas del servidor
    # ------------------------------------------------------------------ #
    def merge_server_lists(self, user_id, lists):
        """Aplica GET /auth/lists/all a las tablas locales del usuario.

        Todo va en una sola transacción: si algo falla a mitad se hace
        rollback y las listas locales quedan como estaban (nada de
        borrado parcial)."""
        try:
            self.con.execute("DELETE FROM UserFavorite WHERE user_id = ?", (user_id,))
            self.con.execute("DELETE FROM UserWatching WHERE user_id = ?", (user_id,))
            self.con.execute("DELETE FROM UserWatchLater WHERE user_id = ?", (user_id,))
            self.con.execute("DELETE FROM UserView WHERE user_id = ?", (user_id,))
            self.con.execute("DELETE FROM WatchProgressEntity WHERE user_id = ?", (user_id,))
            data = ((lists.get("favorites") or [], "UserFavorite"),
                    (lists.get("watching") or [], "UserWatching"),
                    (lists.get("watchlater") or [], "UserWatchLater"),
                    (lists.get("views") or [], "UserView"))
            for rows, table in data:
                for it in rows:
                    self.con.execute(
                        f"INSERT OR IGNORE INTO {table} (anime_id, user_id, updated_at) "
                        "VALUES (?, ?, ?)", (it["id"], user_id, it["ua"] or _now()))
            for it in lists.get("progress") or []:
                if it["eid"] and it["aid"]:
                    self.put_progress(user_id, it["eid"], it["aid"], it["en"],
                                      it["pos"], it["dur"], it["c"],
                                      updated_at=it["ua"] or _now(),
                                      _commit=False)
            self.con.commit()
        except Exception:
            self.con.rollback()
            raise

    def local_list_ids(self, user_id):
        out = {}
        for table in ("UserFavorite", "UserWatching", "UserWatchLater", "UserView"):
            rows = self.con.execute(f"SELECT anime_id FROM {table} WHERE user_id = ?",
                                    (user_id,)).fetchall()
            out[table] = {int(r[0]) for r in rows}
        return out

    def local_list_map(self, user_id):
        """Like ``local_list_ids`` but keeps each entry's timestamp."""
        out = {}
        for table in ("UserFavorite", "UserWatching", "UserWatchLater", "UserView"):
            rows = self.con.execute(
                f"SELECT anime_id, updated_at FROM {table} WHERE user_id = ?",
                (user_id,)).fetchall()
            out[table] = {int(r[0]): r[1] or "" for r in rows}
        return out

    def local_progress_map(self, user_id):
        """Progreso local indexado por episodio (para no perderlo al fusionar)."""
        rows = self.con.execute(
            "SELECT episode_id, anime_id, episode_number, position_ms, duration_ms, "
            "updated_at, completed FROM WatchProgressEntity WHERE user_id = ?",
            (user_id,)).fetchall()
        return {int(r["episode_id"]): dict(r) for r in rows}

    # ------------------------------------------------------------------ #
    # cola de cambios pendientes de subir al servidor
    # ------------------------------------------------------------------ #
    def queue_sync(self, op, user_id, table_name="", anime_id=0, episode_id=0,
                   episode_number=0, position_ms=0, duration_ms=0,
                   completed=False, updated_at=None, _commit=True):
        """Guarda una operación que el servidor no confirmó.

        El progreso se agrupa: solo interesa el último estado de cada
        episodio, así que se sustituye cualquier entrada anterior.  En
        listas se sustituye cualquier add/remove previo del mismo
        anime: manda la intención más reciente, la opuesta encolada sin
        red no debe resucitar un cambio ya deshecho."""
        if op == "progress":
            self.con.execute(
                "DELETE FROM PendingSync WHERE user_id = ? AND op = 'progress' "
                "AND episode_id = ?", (int(user_id), int(episode_id)))
        elif op.startswith(("add_", "remove_")):
            self.con.execute(
                "DELETE FROM PendingSync WHERE user_id = ? "
                "AND table_name = ? AND anime_id = ? "
                "AND op IN ('add_favorite','remove_favorite','add_watching',"
                "'remove_watching','add_watchlater','remove_watchlater',"
                "'add_view','remove_view')",
                (int(user_id), table_name, int(anime_id)))
        self.con.execute(
            "INSERT INTO PendingSync "
            "(user_id, op, table_name, anime_id, episode_id, episode_number, "
            " position_ms, duration_ms, completed, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (int(user_id), str(op), table_name, int(anime_id), int(episode_id),
             int(episode_number), int(position_ms), int(duration_ms),
             1 if completed else 0, updated_at or _now()))
        if _commit:
            self.con.commit()

    def pending_sync(self, user_id):
        rows = self.con.execute(
            "SELECT * FROM PendingSync WHERE user_id = ? ORDER BY id",
            (int(user_id),)).fetchall()
        return [dict(r) for r in rows]

    def clear_pending_sync(self, ids):
        ids = [i for i in (_safe_int(x, None) for x in ids) if i is not None]
        if not ids:
            return
        # En trozos: un IN (...) con miles de ids superaria el limite de
        # variables enlazadas de SQLite.
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            marks = ",".join("?" for _ in chunk)
            self.con.execute(
                f"DELETE FROM PendingSync WHERE id IN ({marks})", chunk)
        self.con.commit()
