# -*- coding: utf-8 -*-
"""Cliente HTTP del API de Kawaii Animes (apiv2 + v4 heredado).

Implementa el mismo protocolo que usa la app oficial:
  * Catálogo:          POST /sync (apiv2 con cabeceras de escritorio),
                       POST /bulk-sync y /sync (v4 heredado)
  * Cuenta:            GET /me, DELETE /me/session
  * Autenticación:     POST /auth/login, /auth/register,
                       POST/PUT /auth/password-resets
  * Listas de usuario: GET /me/library,
                       PUT|DELETE /me/lists/{favorites|watching|viewed|watch_later}/{anime_id}
  * Progreso:          PUT /me/progress, DELETE /me/progress/animes/{anime_id}

Los errores pueden llegar como {"s": false, "code": "...", "msg": "..."}
(formato v4) o como JSON:API {"errors": [{"code": "...", "title": "...",
"detail": "..."}]} (backend actual).
"""
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config


class ApiError(Exception):
    """Error de la API con código y mensaje legible."""

    MESSAGES = {
        "EMAIL_NOT_FOUND": "El correo electrónico no está registrado.",
        "INVALID_PASSWORD": "Contraseña incorrecta.",
        "INVALID_CREDENTIALS": "Correo o contraseña incorrectos.",
        "EMAIL_IN_USE": "Ese correo ya está registrado.",
        "INVALID_CODE": "El código de recuperación no es válido o expiró.",
        "WEAK_PASSWORD": "La contraseña es demasiado débil.",
        "INVALID_EMAIL": "El correo electrónico no es válido.",
        "AUTHENTICATION_REQUIRED": "Sesión no válida o expirada.",
        "SESSION_EXPIRED": "Sesión no válida o expirada.",
        "RATE_LIMITED": "Demasiados intentos. Espera un momento e inténtalo de nuevo.",
        "TOO_MANY_REQUESTS": "Demasiados intentos. Espera un momento e inténtalo de nuevo.",
        "UNAUTHORIZED": "Sesión no válida o expirada.",
        "FORBIDDEN": "Acceso denegado por el servidor.",
        "NOT_FOUND": "Recurso no encontrado.",
        "SERVER_ERROR": "El servidor tuvo un problema. Inténtalo más tarde.",
    }

    def __init__(self, status, code="", msg=""):
        self.status = status
        self.code = code or ""
        self.msg = self.MESSAGES.get(code, msg or "Error desconocido.")
        super().__init__(self.msg)


class NetworkError(ApiError):
    def __init__(self, reason=""):
        super().__init__(0, "NETWORK", f"Sin conexión con el servidor ({reason}).")


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _extract_error(payload):
    """Extrae (code, mensaje) de un error v4 o JSON:API."""
    if not isinstance(payload, dict):
        return "", ""
    errors = payload.get("errors")
    if isinstance(errors, list) and errors:
        first_err = errors[0] if isinstance(errors[0], dict) else {}
        code = str(first_err.get("code") or "")
        msg = str(first_err.get("detail") or first_err.get("title") or "")
        return code, msg
    code = str(payload.get("code") or "")
    msg = str(payload.get("msg") or payload.get("message") or
              payload.get("title") or payload.get("detail") or "")
    return code, msg


class KawaiiApi:
    """Fachada del API. Todas las llamadas son síncronas."""

    def __init__(self, base_url=None, timeout=15, retries=3):
        self.base = (base_url or config.BASE_URL).rstrip("/")
        self.timeout = timeout
        self.retries = max(1, int(retries))
        self._ctx = ssl.create_default_context()

    # ------------------------------------------------------------------ #
    # transporte
    # ------------------------------------------------------------------ #
    def _call(self, method, path, body=None, token=None, query=None,
              content_type="application/json", idempotent=True,
              base=None, extra_headers=None):
        url = (base or self.base) + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None
        headers = {
            "Accept": "application/json",
            "Accept-Language": config.ACCEPT_LANGUAGE,
            "User-Agent": config.USER_AGENT,
        }
        if body is not None:
            if content_type == "application/json":
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            else:
                data = urllib.parse.urlencode(body).encode("utf-8")
            headers["Content-Type"] = content_type
        if token:
            headers["Authorization"] = "Bearer " + token
        if extra_headers:
            headers.update(extra_headers)

        last_exc = None
        for attempt in range(self.retries):
            try:
                req = urllib.request.Request(url, data=data, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=self.timeout, context=self._ctx) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    payload = self._parse(resp.status, raw)
                    # El API puede responder HTTP 200 con un error lógico
                    # {"s": false, ...}: es un fallo, no una respuesta válida
                    # (si no, auth/listas/sync lo leerían como vacío-ok).
                    if isinstance(payload, dict) and payload.get("s") is False:
                        raise ApiError(resp.status, payload.get("code", ""),
                                       payload.get("msg") or
                                       payload.get("message") or "")
                    # Formato de error JSON:API (backend v2): {errors:[...]}
                    if isinstance(payload, dict) and payload.get("errors"):
                        code, msg = _extract_error(payload)
                        raise ApiError(resp.status, code, msg)
                    return payload
            except urllib.error.HTTPError as exc:
                # Reintentar solo fallos transitorios (rate-limit / 5xx);
                # un 4xx (credenciales, no encontrado...) es definitivo.
                if exc.code in (429, 500, 502, 503, 504) and \
                        attempt + 1 < self.retries:
                    last_exc = exc
                    time.sleep(0.6 * (attempt + 1))
                    continue
                raw = ""
                try:
                    raw = exc.read().decode("utf-8", "replace")
                except Exception:
                    pass
                payload = self._parse(exc.code, raw)
                code, msg = _extract_error(payload)
                raise ApiError(exc.code, code, msg) from None
            except (urllib.error.URLError, TimeoutError,
                    ssl.SSLError) as exc:
                # Sin respuesta no se sabe si el servidor procesó la
                # petición: solo se reintenta si es idempotente (login,
                # registro o cambio de contraseña NO se repiten a ciegas).
                last_exc = exc
                if not idempotent:
                    break
                time.sleep(0.6 * (attempt + 1))
        raise NetworkError(str(last_exc or "timeout")) from last_exc

    @staticmethod
    def _parse(status, raw):
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
        except ValueError:
            return {"_raw": raw}
        if isinstance(payload, dict):
            payload.setdefault("_status", status)
            return payload
        return {"_list": payload, "_status": status}

    # ------------------------------------------------------------------ #
    # catálogo público
    # ------------------------------------------------------------------ #
    def bulk_sync(self, target, last_id, limit):
        return self._call("POST", "/bulk-sync", query={
            "target": target, "last_id": last_id, "limit": limit,
        })

    def sync(self, lei, laua, lpua):
        """Sincronización incremental con cursores (lei=último id de episodio,
        laua/lpua = última fecha de actualización de animes/players)."""
        return self._call("POST", "/sync", body={
            "lei": str(int(lei)), "laua": str(laua), "lpua": str(lpua),
        })

    def sync_v2(self, lei, laua, lpua, token=None, lai=0, lpi=0, leua=None):
        """Sync del backend actual (apiv2) con el protocolo de la app de
        escritorio: cabeceras `X-Kawaii-Catalog-Format: 2` y
        `X-Kawaii-Catalog-Platform: linux`, y cursores
        lei/laua/lai/lpua/lpi (enteros y fechas), como hace
        DesktopCatalogRequestSecurity + KawaiiApiService.sync de la app
        oficial.  Así el servidor entrega el catálogo real protegido
        (players `kp2:`, embeds `kce1.c2_…` descifrables con la clave
        empaquetada) en vez de los señuelos `kce1.decoy-*` que devuelve
        sin esas cabeceras.  La respuesta trae el siguiente cursor en `c`.
        Funciona con y sin token."""
        body = {
            "lei": int(lei), "laua": str(laua), "lai": int(lai),
            "lpua": str(lpua), "lpi": int(lpi),
        }
        if leua:
            body["leua"] = str(leua)
        return self._call("POST", "/sync", body=body,
                          token=token, base=config.BASE_V2_URL, extra_headers={
            "X-Kawaii-Catalog-Format": "2",
            "X-Kawaii-Catalog-Platform": "linux",
        })

    # ------------------------------------------------------------------ #
    # autenticación y cuenta (apiv2)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _device_identity():
        """Identidad estable del cliente para login/registro (Linux)."""
        return {
            "device_id": config.get_device_id(),
            "device_name": config.APP_NAME,
            "platform": "linux",
        }

    def login(self, email, password):
        body = {"email": email, "password": password}
        body.update(self._device_identity())
        return self._call("POST", "/auth/login", body=body,
                          base=config.BASE_V2_URL, idempotent=False)

    def register(self, name, email, password, password_confirmation=None):
        body = {
            "name": name,
            "email": email,
            "password": password,
            "password_confirmation": (password_confirmation
                                      if password_confirmation is not None
                                      else password),
        }
        body.update(self._device_identity())
        return self._call("POST", "/auth/register", body=body,
                          base=config.BASE_V2_URL, idempotent=False)

    def logout(self, token):
        return self._call("DELETE", "/me/session", token=token,
                          base=config.BASE_V2_URL)

    def get_user(self, token):
        return self._call("GET", "/me", token=token, base=config.BASE_V2_URL)

    def get_all_lists(self, token):
        """Instantánea completa de listas y progreso del usuario."""
        return self._call("GET", "/me/library", token=token,
                          base=config.BASE_V2_URL)

    def request_password_code(self, email):
        return self._call("POST", "/auth/password-resets",
                          body={"email": email}, base=config.BASE_V2_URL,
                          idempotent=False)

    def restore_password(self, email, code, new_password,
                         password_confirmation=None):
        body = {
            "email": email,
            "code": code,
            "password": new_password,
            "password_confirmation": (password_confirmation
                                      if password_confirmation is not None
                                      else new_password),
        }
        return self._call("PUT", "/auth/password-resets", body=body,
                          base=config.BASE_V2_URL, idempotent=False)

    # ------------------------------------------------------------------ #
    # listas de usuario (favoritos / viendo / ver más tarde / vistos)
    # ------------------------------------------------------------------ #
    # Nombres que usa el backend actual en /me/lists/<lista>/<anime_id>.
    _LIST_API_NAMES = {
        "favorites": "favorites",
        "watching": "watching",
        "watchlater": "watch_later",
        "views": "viewed",
    }

    def _list_op(self, method, token, list_key, anime_id):
        server_list = self._LIST_API_NAMES[list_key]
        path = "/me/lists/%s/%d" % (server_list, int(anime_id))
        return self._call(method, path, token=token, base=config.BASE_V2_URL)

    def add_favorite(self, token, anime_id, updated_at=None):
        return self._list_op("PUT", token, "favorites", anime_id)

    def remove_favorite(self, token, anime_id, updated_at=None):
        return self._list_op("DELETE", token, "favorites", anime_id)

    def add_watching(self, token, anime_id, updated_at=None):
        return self._list_op("PUT", token, "watching", anime_id)

    def remove_watching(self, token, anime_id, updated_at=None):
        return self._list_op("DELETE", token, "watching", anime_id)

    def add_watchlater(self, token, anime_id, updated_at=None):
        return self._list_op("PUT", token, "watchlater", anime_id)

    def remove_watchlater(self, token, anime_id, updated_at=None):
        return self._list_op("DELETE", token, "watchlater", anime_id)

    def add_view(self, token, anime_id, updated_at=None):
        return self._list_op("PUT", token, "views", anime_id)

    def remove_view(self, token, anime_id, updated_at=None):
        return self._list_op("DELETE", token, "views", anime_id)

    def update_progress(self, token, episode_id, anime_id, episode_number,
                        position_ms=0, duration_ms=0, completed=True,
                        updated_at=None):
        body = {
            "episode_id": int(episode_id),
            "anime_id": int(anime_id),
            "episode_number": str(episode_number),
            "position_ms": int(position_ms),
            "duration_ms": int(duration_ms),
            "completed": bool(completed),
        }
        return self._call("PUT", "/me/progress", body=body, token=token,
                          base=config.BASE_V2_URL)

    def delete_progress(self, token, anime_id):
        return self._call("DELETE", "/me/progress/animes/%d" % int(anime_id),
                          token=token, base=config.BASE_V2_URL)


# ---------------------------------------------------------------------- #
# accesores tolerantes a claves cortas/largas
# ---------------------------------------------------------------------- #
def first(payload, *keys, default=None):
    for k in keys:
        if isinstance(payload, dict) and k in payload and payload[k] is not None:
            return payload[k]
    return default


def parse_user(payload):
    """Perfil de usuario -> dict homogéneo.

    Acepta la respuesta directa de GET /me, la de login/registro
    (data.attributes.user / data.attributes) y el formato legado
    {u|user: {...}} con claves cortas (n, e, a, ip, pk...).
    """
    u = payload if isinstance(payload, dict) else {}
    data = u.get("data")
    if isinstance(data, dict):
        attrs = data.get("attributes")
        if isinstance(attrs, dict):
            raw_user = attrs.get("user")
            u = raw_user if isinstance(raw_user, dict) else attrs
        else:
            u = data
    if isinstance(u.get("u"), dict):
        u = u["u"]
    elif isinstance(u.get("user"), dict):
        u = u["user"]

    prem_raw = first(u, "premium", "isPremium", "is_premium", "ip", "iprem",
                     default=0)
    if isinstance(prem_raw, str):
        is_prem = 1 if prem_raw.strip().lower() in (
            "1", "true", "yes", "si", "sí", "premium") else 0
    else:
        is_prem = 1 if prem_raw else 0
    return {
        "id": _safe_int(first(u, "id", default=0) or 0),
        "name": str(first(u, "name", "n", default="") or ""),
        "email": str(first(u, "email", "e", default="") or ""),
        "avatar": first(u, "avatar", "avatar_url", "a"),
        "is_premium": is_prem,
        "points": _safe_int(first(u, "points", "pointKawaii", "pk",
                                  default=0) or 0),
        "premium_entitlement": first(u, "premiumExpiresAt",
                                     "premium_expires_at",
                                     "pe", "premiumEntitlement"),
        "premium_expires_at": first(u, "premium_expires_at",
                                    "premiumExpiresAt"),
    }


def parse_auth(payload):
    """Login/registro -> (token, user_dict).

    Backend actual (JSON:API): data.attributes.access_token y
    data.attributes.user.  Formato legado v4: tk = token, u = usuario.
    """
    token = ""
    user = {}
    if isinstance(payload, dict):
        data = payload.get("data")
        attrs = data.get("attributes") if isinstance(data, dict) else None
        if isinstance(attrs, dict):
            token = str(first(attrs, "access_token", "token",
                              default="") or "")
            raw_user = attrs.get("user")
            user = parse_user(raw_user if isinstance(raw_user, dict)
                              else payload)
        if not token:
            token = str(first(payload, "tk", "t", "token", "access_token",
                              default="") or "")
            if not user:
                user = parse_user(payload)
    return token, user


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _id_list(raw, *keys):
    out = []
    if not isinstance(raw, list):
        return out
    for it in raw:
        value = first(it, *keys, default=0) if isinstance(it, dict) else it
        value = _safe_int(value, 0)
        if value:
            out.append(value)
    return out


def parse_lists(payload):
    """Instantánea de biblioteca -> dict de listas normalizadas.

    Formato actual (GET /me/library): ``data.lists`` con elementos
    {list, anime_id, revision, updated_at}, ``data.progress`` con
    {episode_id, anime_id, episode_number, position_ms, duration_ms,
    completed, revision, updated_at} y los borrados confirmados en
    ``data.progress_deleted`` / ``data.progress_deleted_episodes``.

    Formato legado v4: claves f/w/wl/v/pr con ListItemDto {id, ua}.
    Se aceptan claves cortas y largas; una clave ausente o con forma
    inesperada se trata como lista vacía (la capa de sincronización
    conserva lo local no confirmado), y los números malformados caen a 0
    en vez de abortar la sincronización."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, dict) and (
            isinstance(data.get("lists"), list) or
            isinstance(data.get("progress"), list)):
        out = {
            "favorites": [],
            "watching": [],
            "watchlater": [],
            "views": [],
            "progress": [],
            "progress_deleted": _id_list(
                data.get("progress_deleted"), "anime_id", "animeId", "aid"),
            "progress_deleted_episodes": _id_list(
                data.get("progress_deleted_episodes"),
                "episode_id", "episodeId", "eid", "id"),
        }
        list_names = {
            "favorites": "favorites", "favoritos": "favorites",
            "watching": "watching", "siguiendo": "watching",
            "watch_later": "watchlater", "watchlater": "watchlater",
            "ver_mas_tarde": "watchlater",
            "viewed": "views", "views": "views", "vistas": "views",
        }
        raw_lists = data.get("lists")
        if isinstance(raw_lists, list):
            for it in raw_lists:
                if not isinstance(it, dict):
                    continue
                key = list_names.get(
                    str(it.get("list") or "").strip().lower())
                aid = _safe_int(first(it, "anime_id", "animeId", "aid",
                                      "id", default=0) or 0)
                if not key or not aid:
                    continue
                out[key].append({
                    "id": aid,
                    "ua": str(first(it, "updated_at", "updatedAt", "ua",
                                    default="") or ""),
                })
        raw_progress = data.get("progress")
        if isinstance(raw_progress, list):
            for it in raw_progress:
                if not isinstance(it, dict):
                    continue
                eid = _safe_int(first(it, "episode_id", "episodeId", "eid",
                                      "id", default=0) or 0)
                if not eid:
                    continue
                out["progress"].append({
                    "id": eid,
                    "eid": eid,
                    "aid": _safe_int(first(it, "anime_id", "animeId",
                                           "aid", default=0) or 0),
                    "en": _safe_int(first(it, "episode_number",
                                          "episodeNumber", "en",
                                          default=0) or 0),
                    "pos": _safe_int(first(it, "position_ms",
                                           "positionMs", "pos",
                                           default=0) or 0),
                    "dur": _safe_int(first(it, "duration_ms",
                                           "durationMs", "dur",
                                           default=0) or 0),
                    "c": bool(first(it, "completed", "c", default=False)),
                    "ua": str(first(it, "updated_at", "updatedAt", "ua",
                                    default="") or ""),
                })
        for key in ("generation", "revision", "changes_cursor"):
            if data.get(key) is not None:
                out[key] = str(data.get(key))
        return out

    def items(root, *keys):
        raw = first(root, *keys, default=[]) or []
        if not isinstance(raw, list):
            return []
        out = []
        for it in raw:
            if not isinstance(it, dict):
                continue
            out.append({
                "id": _safe_int(first(it, "id", "aid", default=0) or 0),
                "ua": str(first(it, "ua", default="") or ""),
                "eid": _safe_int(first(it, "eid", "episodeId", default=0) or 0),
                "aid": _safe_int(first(it, "aid", "animeId", default=0) or 0),
                "en": _safe_int(first(it, "en", "episodeNumber", default=0) or 0),
                "pos": _safe_int(first(it, "pos", "positionMs", default=0) or 0),
                "dur": _safe_int(first(it, "dur", "durationMs", default=0) or 0),
                "c": bool(first(it, "c", "completed", default=False)),
            })
        return out

    return {
        "favorites": items(payload, "f", "favorites"),
        "watching": items(payload, "w", "watching"),
        "watchlater": items(payload, "wl", "watchLater"),
        "views": items(payload, "v", "views"),
        # el server envía el progreso como "pr"
        "progress": items(payload, "pr", "p", "progress"),
        "progress_deleted": [],
        "progress_deleted_episodes": [],
    }
