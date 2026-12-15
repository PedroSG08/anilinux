# -*- coding: utf-8 -*-
"""Punto de entrada de AniLinux Terminal."""
import argparse
import hashlib
import http.client
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import zipfile

from . import accountsync
from . import api as api_mod
from . import config
from . import selfupdate
from .app import App
from .database import Catalog
from .session import Session


def log(msg):
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


def _apk_signature(path):
    """Firma del catálogo interno del APK.

    Usa el CRC y el tamaño de `kawaii_animes.db`, no la ruta ni la fecha del
    archivo: volver a descargar el mismo APK no provoca una fusión inútil y
    dos APK con el mismo catálogo se consideran iguales.
    """
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.filename.endswith("kawaii_animes.db"):
                    return "%s:%d:%d" % (info.filename, info.file_size,
                                         info.CRC)
    except (OSError, zipfile.BadZipFile):
        return None
    return None


def _download_apk(dest=None, url=None, progress=log, max_bytes=None):
    """Descarga y valida el APK oficial.  Devuelve la ruta final.

    Escribe primero en `<dest>.part`; si la descarga o la validación fallan,
    deja intacto el APK anterior y propaga el error.  ``max_bytes`` acota
    la descarga (un servidor lento no debe llenar el disco sin limite).
    """
    dest = dest or config.CACHED_APK_PATH
    url = url or config.OFFICIAL_APK_URL
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={
        "User-Agent": config.USER_AGENT,
        "Accept": "application/octet-stream,*/*",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, \
                open(tmp, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            next_mb = 5
            reported_pct = -10
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if max_bytes and done > max_bytes:
                    raise ValueError("descarga demasiado grande (%d bytes)"
                                     % done)
                if total:
                    pct = done * 100 // total
                    if pct >= reported_pct + 10 or pct >= 100:
                        progress("[catálogo] Descargando APK: %d%% (%d/%d MB)"
                                 % (pct, done >> 20, total >> 20))
                        reported_pct = pct
                elif done >= (next_mb << 20):
                    progress("[catálogo] Descargando APK: %d MB"
                             % (done >> 20))
                    next_mb = (done >> 20) + 5
        if not zipfile.is_zipfile(tmp):
            raise ValueError("el archivo descargado no es un APK/ZIP válido")
        os.replace(tmp, dest)
        return dest
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _git_blob_sha(path):
    """SHA-1 de blob git de un archivo (el `sha` que devuelve la API)."""
    try:
        h = hashlib.sha1(b"blob %d\0" % os.path.getsize(path))
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _upstream_apk_info(timeout=10):
    """(sha, size) del APK oficial en GitHub, o None si no se pudo saber.

    Solo consulta los metadatos (contents API): no descarga nada.  Así se
    puede comprobar cada arranque si la app oficial publicó una versión
    nueva sin gastar los ~25 MB del APK."""
    req = urllib.request.Request(config.UPSTREAM_APK_API_URL, headers={
        "User-Agent": config.USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    sha, size = data.get("sha"), data.get("size")
    if not sha or not size:
        return None
    try:
        return sha, int(size)
    except (TypeError, ValueError):
        return None


def _record_upstream_meta(db, apk):
    """Recuerda qué APK de upstream hay fusionado (sha/size del blob)."""
    try:
        if os.path.abspath(apk) != os.path.abspath(config.CACHED_APK_PATH):
            return
        sha = _git_blob_sha(apk)
        if sha:
            db.set_meta("upstream_apk_sha", sha)
            db.set_meta("upstream_apk_size", str(os.path.getsize(apk)))
    except OSError:
        pass


def _maybe_update_catalog(db, force=False, progress=log, info=None,
                          download=None):
    """Actualiza el catálogo desde el APK oficial si GitHub trae otro nuevo.

    Devuelve ``(estado, detalle)`` con estado en ``updated``, ``current``,
    ``skipped``, ``failed``, ``unavailable``.  Nunca borra datos del
    usuario: la fusión conserva listas, favoritos, progreso y descargas.
    Sin ``force`` solo actúa cada ``CATALOG_UPDATE_INTERVAL`` y si el
    ajuste ``auto_update_catalog`` está activo.  La variable
    ``ANILINUX_NO_CATALOG_UPDATE=1`` lo desactiva todo (también el
    refresco forzado al reproducir)."""

    def _off():
        return os.environ.get(
            "ANILINUX_NO_CATALOG_UPDATE", "").strip().lower() in (
            "1", "true", "yes", "on")

    if _off():
        return "skipped", "desactivado (ANILINUX_NO_CATALOG_UPDATE)"
    if not force:
        if not config.load_settings().get("auto_update_catalog", True):
            return "skipped", "desactivado en los ajustes"
        try:
            last = int(db.get_meta("last_catalog_check") or 0)
        except (TypeError, ValueError):
            last = 0
        if time.time() - last < config.CATALOG_UPDATE_INTERVAL:
            return "skipped", "aún no toca comprobar"
    # Intento realizado: se marca la hora también si falla, para no
    # martillear GitHub en cada arranque.  El refresco forzado (force)
    # ignora este intervalo.
    try:
        db.set_meta("last_catalog_check", str(int(time.time())))
    except Exception:
        pass
    if info is None:
        info = _upstream_apk_info()
    if not info:
        return "unavailable", ("no se pudo contactar con GitHub (" +
                               config.UPSTREAM_REPO + ")")
    sha, size = info
    if db.get_meta("upstream_apk_sha") == sha:
        return "current", sha[:7]
    dest_new = config.CACHED_APK_PATH + ".new"
    dl = download or _download_apk
    try:
        if download is not None:
            dl(dest=dest_new, progress=progress)
        else:
            limit = int(size * 1.05) + (1 << 20) if size else None
            dl(dest=dest_new, progress=progress, max_bytes=limit)
    except (urllib.error.URLError, OSError, ValueError,
            zipfile.BadZipFile, http.client.HTTPException) as exc:
        try:
            os.remove(dest_new)
        except OSError:
            pass
        return "failed", "no se pudo descargar el APK: %s" % exc
    # Verificar que lo descargado es exactamente lo anunciado antes de
    # sustituir el APK anterior y fusionarlo.
    try:
        got_size = os.path.getsize(dest_new)
    except OSError:
        got_size = 0
    if _git_blob_sha(dest_new) != sha or (size and got_size != int(size)) \
            or not _apk_signature(dest_new):
        try:
            os.remove(dest_new)
        except OSError:
            pass
        return "failed", ("la descarga no coincide con la versión "
                          "anunciada; se conserva la anterior")
    os.replace(dest_new, config.CACHED_APK_PATH)
    try:
        players, animes, total = _merge_apk(db, config.CACHED_APK_PATH)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile,
            sqlite3.DatabaseError) as exc:
        return "failed", "no se pudo fusionar el APK nuevo: %s" % exc
    return "updated", ("%d animes, %d players (%d nuevos)"
                       % (animes, total, players))


def _import_apk(db, apk):
    """Importa el catálogo inicial y recuerda la firma del APK.

    Nunca reemplaza la base de datos si ya contiene listas, progreso o
    descargas: en ese caso fusiona el catálogo del APK.
    """
    if db.has_user_data():
        players, n, total = db.import_from_apk_merge(apk)
        db._repair_embeds()
        db.con.commit()
    else:
        n = db.import_from_apk(apk)
        db._repair_embeds()
        db.con.commit()
    db.set_meta("apk_sig", _apk_signature(apk))
    _record_upstream_meta(db, apk)
    return n


def _try_import(db, apk):
    """Importa un APK sin abortar el arranque; devuelve True si hay catálogo."""
    if not apk or not os.path.isfile(apk):
        return False
    log(f"[catálogo] Importando catálogo desde el APK: {apk}")
    try:
        n = _import_apk(db, apk)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile,
            sqlite3.DatabaseError) as exc:
        log(f"[catálogo] No se pudo importar el APK: {exc}")
        return False
    log(f"[catálogo] Importado: {n} animes, "
        f"{db.count_episodes()} episodios.")
    return db.count_animes() > 0


def _rebuild_due(db, settings):
    """¿Toca la reconstruccion completa automatica al arrancar?

    Respeta ``auto_rebuild_catalog`` y el intervalo en dias; sin marca
    previa se considera que toca (primera vez tras actualizar)."""
    if not settings.get("auto_rebuild_catalog", True):
        return False
    try:
        days = int(settings.get("auto_rebuild_catalog_days", 7))
    except (TypeError, ValueError):
        days = 7
    if days <= 0:
        return False
    try:
        last = int(db.get_meta("last_bootstrap") or 0)
    except (TypeError, ValueError):
        last = 0
    return time.time() - last >= days * 86400


def _merge_apk(db, apk):
    """Fusiona un APK nuevo sin tocar listas, progreso ni descargas."""
    players, animes, total = db.import_from_apk_merge(apk)
    db._repair_embeds()
    db.con.commit()
    # Las metas van al final: si la reparación falla, el SHA no queda
    # marcado como aplicado y el próximo arranque reintenta la fusión.
    db.set_meta("apk_sig", _apk_signature(apk))
    _record_upstream_meta(db, apk)
    return players, animes, total


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="anilinux",
        description="Kawaii Animes — cliente de terminal para Linux.")
    parser.add_argument("--apk", metavar="RUTA",
                        help="APK del que importar el catálogo "
                             "(assets/databases/kawaii_animes.db)")
    parser.add_argument("--update", action="store_true",
                        help="descarga el APK oficial más reciente y "
                             "actualiza el catálogo")
    parser.add_argument("--bootstrap", action="store_true",
                        help="fuerza una actualización completa del catálogo "
                             "desde el APK oficial (conserva listas y progreso)")
    parser.add_argument("--no-download", action="store_true",
                        help="no descargar el APK oficial si no hay catálogo")
    parser.add_argument("--update-catalog", action="store_true",
                        help="comprobar ahora si el APK oficial de GitHub "
                             "es más nuevo y fusionar el catálogo")
    parser.add_argument("--no-catalog-update", action="store_true",
                        help="no comprobar el APK oficial en este arranque")
    parser.add_argument("--no-sync", action="store_true",
                        help="no sincronizar incrementalmente al arrancar")
    parser.add_argument("--sync-lists", action="store_true",
                        help="forzar la sincronización de cuenta y listas")
    parser.add_argument("--no-sync-lists", action="store_true",
                        help="no sincronizar cuenta y listas en este arranque")
    parser.add_argument("--self-update", action="store_true",
                        help="comprobar actualizaciones del programa ahora")
    parser.add_argument("--no-self-update", action="store_true",
                        help="no actualizar el programa en este arranque")
    parser.add_argument("--version", action="version",
                        version=f"AniLinux Terminal {config.APP_VERSION}")
    args = parser.parse_args(argv)

    config.ensure_dirs()

    # --- actualización automática del programa (independiente del catálogo) -
    # El APK actualiza los datos; git actualiza el código.  Si hay una versión
    # nueva y el árbol de trabajo está limpio, se aplica un fast-forward y se
    # reinicia la TUI para que use el código nuevo.
    if not args.no_self_update:
        force = args.self_update or args.update or args.bootstrap
        if selfupdate.should_check(force=force, explicit=args.self_update):
            status, detail = selfupdate.check(force=force)
            if status == "updated":
                # Si execv funciona no hay retorno; si lo hay, es que el
                # reinicio falló y se sigue con el código viejo cargado.
                if not selfupdate.reexec():
                    log(f"[programa] Actualizado {detail}, pero no se pudo "
                        "reiniciar solo: reinicia el programa a mano.")
            elif force and status in ("skipped", "failed", "unavailable"):
                log(f"[programa] No se actualizó: {detail}")

    settings = config.load_settings()
    api_ref = api_mod.KawaiiApi()
    session = Session()

    db = Catalog(config.DB_PATH)
    try:
        force_update = args.update or args.bootstrap or args.update_catalog
        apk = args.apk or config.find_apk()
        catalog_ready = db.count_animes() > 0

        # --- primer arranque: conseguir un catálogo válido --------------
        if not catalog_ready:
            if args.apk:
                catalog_ready = _try_import(db, args.apk)

            # El APK oficial es la fuente de verdad: se prefiere aunque haya
            # un APK viejo en Descargas.  Así un clon nuevo nunca importa
            # una lista desactualizada.
            if not catalog_ready and not args.no_download:
                log("[catálogo] Sin catálogo local; descargando el APK "
                    "oficial…")
                log("            (~25 MB; solo la primera vez)")
                try:
                    info = _upstream_apk_info()
                    limit = (int(info[1] * 1.05) + (1 << 20)) if info else None
                    apk = _download_apk(progress=log, max_bytes=limit)
                    if info and _git_blob_sha(apk) != info[0]:
                        log("[catálogo] La descarga no coincide con la "
                            "versión anunciada en GitHub; se descarta.")
                    else:
                        catalog_ready = _try_import(db, apk)
                except (urllib.error.URLError, OSError, ValueError,
                        zipfile.BadZipFile,
                        http.client.HTTPException) as exc:
                    log(f"[catálogo] No se pudo descargar el APK: {exc}")

            # Sin conexión (o con --no-download): usa un APK local.
            if not catalog_ready and not args.apk:
                apk = apk or config.find_apk()
                if apk:
                    catalog_ready = _try_import(db, apk)

            # Último recurso heredado: el API v4 (hoy solo trae servidores).
            if not catalog_ready:
                log("[catálogo] Probando el API como último recurso…")
                try:
                    n = db.bootstrap_from_api(
                        api_ref, progress=lambda t, i:
                        log(f"[catálogo] {t}: hasta id {i}"))
                except (api_mod.ApiError, OSError) as exc:
                    log(f"[catálogo] ERROR: {exc}")
                    n = 0
                if n:
                    log(f"[catálogo] Importados {n} animes desde el API.")
                    catalog_ready = True

            if not catalog_ready:
                log("[catálogo] No hay catálogo disponible; no se ha borrado "
                    "nada.")
                log("            Conecta a internet y vuelve a ejecutar, o "
                    "pasa --apk RUTA.")
                return 1

        # --- APK explícito (--apk): fusión si trae otro catálogo ---------
        if catalog_ready and args.apk:
            sig = _apk_signature(args.apk)
            if sig and sig != db.get_meta("apk_sig"):
                log(f"[catálogo] Fusionando catálogo del APK: {args.apk}")
                try:
                    players, animes, total = _merge_apk(db, args.apk)
                    log(f"[catálogo] Fusión aplicada: {animes} animes, "
                        f"{total} players ({players} nuevos).")
                except (OSError, ValueError, KeyError, zipfile.BadZipFile,
                        sqlite3.DatabaseError) as exc:
                    log(f"[catálogo] No se pudo fusionar el APK: {exc}")

        # --- actualización automática desde el GitHub upstream ----------
        # Si la app oficial publicó un APK nuevo, se descarga y fusiona
        # (conserva listas/progreso).  En modo normal solo cada
        # CATALOG_UPDATE_INTERVAL; con --update/--bootstrap/
        # --update-catalog se comprueba siempre.  Un fallo de red o una
        # descarga que no coincida con lo anunciado conserva intactos el
        # APK anterior y el catálogo local.
        if catalog_ready and not args.apk and not args.no_catalog_update \
                and not args.no_download:
            if force_update:
                log("[catálogo] Buscando la versión más reciente del APK "
                    "oficial…")
            status, detail = _maybe_update_catalog(
                db, force=force_update, progress=log)
            if status == "updated":
                log(f"[catálogo] Actualizado desde GitHub: {detail}")
            elif status == "current" and force_update:
                log("[catálogo] El catálogo ya está al día.")
            elif status in ("failed", "unavailable") and \
                    (force_update or status == "failed"):
                log(f"[catálogo] No se pudo actualizar: {detail}")
                log("            Se conserva el catálogo actual.")

        if not args.no_sync and settings.get("incremental_sync", True):
            try:
                t0 = time.time()
                # Cliente corto: sin conexión no debe bloquear el arranque
                # decenas de segundos reintentando (la TUI usa el suyo).
                applied = db.incremental_sync(
                    api_mod.KawaiiApi(timeout=5, retries=1),
                    token=session.token if session.is_logged else None)
                if applied or time.time() - t0 > 0.1:
                    log(f"[sync] Incremental: {applied} filas actualizadas.")
                db.set_meta("last_sync", time.strftime("%Y-%m-%d %H:%M:%S"))
            except (api_mod.ApiError, OSError, sqlite3.Error,
                    ValueError) as exc:
                # Cualquier fallo aquí se usa el catálogo local tal cual.
                log(f"[sync] Aviso: {exc} (se usa el catálogo local)")

        # --- reconstruccion completa automatica (API), como mucho semanal -
        # Es la misma operacion que Ajustes -> Reconstruir catalogo completo,
        # pero sin tener que ejecutarla a mano: toca cuando paso el
        # intervalo desde la ultima (o con --bootstrap).  Nunca impide abrir.
        if catalog_ready and not args.no_sync and \
                (args.bootstrap or _rebuild_due(db, settings)):
            log("[catálogo] Reconstrucción completa automática desde "
                "el API…")
            try:
                db.bootstrap_from_api(
                    api_mod.KawaiiApi(timeout=10, retries=2),
                    progress=lambda t, i: log(
                        f"[catálogo] {t}: hasta id {i}"))
                db.set_meta("last_sync",
                            time.strftime("%Y-%m-%d %H:%M:%S"))
                log(f"[catálogo] Reconstrucción lista: "
                    f"{db.count_animes()} animes, "
                    f"{db.count_episodes()} episodios.")
            except (api_mod.ApiError, OSError, sqlite3.Error,
                    ValueError) as exc:
                log(f"[catálogo] Aviso: la reconstrucción falló ({exc}); "
                    "se conserva el catálogo actual.")

        # --- cuenta y listas del usuario (solo si hay sesión guardada) ----
        # Se hace antes de entrar en la TUI para no interferir con la pantalla.
        # Un fallo de red nunca impide abrir el programa ni borra listas.
        want_sync = (args.sync_lists or
                     (settings.get("auto_sync_lists", True) and
                      os.environ.get("ANILINUX_NO_SYNC_LISTS", "").strip().lower()
                      not in ("1", "true", "yes", "on")))
        account_note = None
        if want_sync and not args.no_sync_lists:
            if session.is_logged:
                log("[cuenta] Actualizando perfil y listas…")
            try:
                # Cliente paciente y plazo solo para la subida de
                # pendientes: la bajada de listas (Continuar viendo) se
                # intenta siempre; antes el plazo de 15 s la cortaba y
                # habia que pulsar a mano "Sincronizar listas" en Perfil.
                status, detail = accountsync.sync(
                    api_mod.KawaiiApi(timeout=6, retries=2), db, session,
                    deadline=time.monotonic() + 30)
                db.set_meta("last_account_sync",
                            "%s %s" % (status, time.strftime(
                                "%Y-%m-%d %H:%M:%S")))
                if status == "synced":
                    log(f"[cuenta] Listas sincronizadas: {detail}")
                elif status == "failed" or (status == "no_session" and
                                            args.sync_lists):
                    log(f"[cuenta] Aviso: {detail}")
                    account_note = detail
            except Exception as exc:
                log(f"[cuenta] Aviso: no se pudo sincronizar ({exc})")
                try:
                    db.set_meta("last_account_sync",
                                "failed " + time.strftime(
                                    "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    pass
                account_note = str(exc)

        app = App(api_ref, db, session, settings)
        if account_note:
            app.flash("No se pudo sincronizar al arrancar: " +
                      account_note, "warn")

        # Si al reproducir un episodio no hay servidores (o todos fallan),
        # la TUI pide un refresco: descarga el APK upstream si es nuevo,
        # lo fusiona y sincroniza el API, y luego reintenta una vez.
        _refresh_fail = {"at": 0.0, "status": ""}

        def _refresh_catalog():
            # Caché negativa breve: si GitHub acaba de fallar, no repetir
            # la comprobación bloqueante en cada episodio que se intente.
            if _refresh_fail["status"] in ("failed", "unavailable") and \
                    time.monotonic() - _refresh_fail["at"] < 300:
                return _refresh_fail["status"]
            status, _detail = _maybe_update_catalog(
                db, force=True, progress=lambda _msg: None)
            if status in ("failed", "unavailable"):
                _refresh_fail["at"] = time.monotonic()
                _refresh_fail["status"] = status
            else:
                _refresh_fail["status"] = ""
            if status in ("updated", "current"):
                try:
                    db.incremental_sync(
                        api_ref,
                        token=session.token if session.is_logged else None)
                except Exception:
                    pass
            return status

        app.set_catalog_refresher(_refresh_catalog)
        app.run()
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)

