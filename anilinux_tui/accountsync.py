# -*- coding: utf-8 -*-
"""Sincronización de la cuenta al arrancar.

Descarga el perfil, reintenta los cambios que el servidor no confirmó y
fusiona las listas del servidor, todo de forma silenciosa y antes de entrar
en la TUI.  Es la misma operación que el menú «Sincronizar mis listas», pero
automática y **no destructiva**: una respuesta vacía o un fallo de red nunca
borra favoritos, progreso ni listas locales.
"""
import time

from .api import ApiError, parse_lists, parse_user

# clave del API, tabla local y operación para volver a subir una alta local
_LIST_TABLES = (
    ("favorites", "UserFavorite", "add_favorite"),
    ("watching", "UserWatching", "add_watching"),
    ("watchlater", "UserWatchLater", "add_watchlater"),
    ("views", "UserView", "add_view"),
)
_ADD_OP = {table: op for _, table, op in _LIST_TABLES}
_OP_TABLE = {
    "add_favorite": "UserFavorite", "remove_favorite": "UserFavorite",
    "add_watching": "UserWatching", "remove_watching": "UserWatching",
    "add_watchlater": "UserWatchLater", "remove_watchlater": "UserWatchLater",
    "add_view": "UserView", "remove_view": "UserView",
}
_SIMPLE_OPS = frozenset(_OP_TABLE)


def _norm_ts(s):
    """Normaliza una marca temporal para comparar como texto.

    El servidor puede mandar '2026-12-01T18:44:39.000Z' y en local se
    guarda '2026-12-01 18:44:39'; sin normalizar, la comparación
    lexicográfica se equivoca el mismo día (espacio < 'T')."""
    s = (s or "").replace("T", " ").strip()
    if s.endswith("Z"):
        s = s[:-1]
    return s[:19] if len(s) > 19 else s


_LIST_GROUPS = (("f", "favorites"), ("w", "watching"),
                ("wl", "watchLater"), ("v", "views"),
                ("pr", "p", "progress"))


def _valid_lists_payload(payload):
    """Solo se acepta una instantánea completa de listas y progreso.

    ``merge_server_lists`` reemplaza las tablas del usuario: una
    respuesta vacía o parcial no debe borrar listas locales enteras.
    Backend actual: ``data.lists`` y ``data.progress`` deben ser listas.
    Formato legado: al menos una clave por grupo (corta o larga)."""
    if not isinstance(payload, dict) or payload.get("s") is False:
        return False
    if payload.get("errors"):
        return False
    data = payload.get("data")
    if isinstance(data, dict):
        if (isinstance(data.get("lists"), list) and
                isinstance(data.get("progress"), list)):
            return True
        if any(k in data for k in ("lists", "progress", "generation",
                                   "revision", "changes_cursor")):
            return False
    return all(any(k in payload for k in group) for group in _LIST_GROUPS)


def _replay(api, db, session, deadline=None):
    """Reintenta las operaciones pendientes.

    Devuelve ``(ok, total, enviadas)``, donde ``enviadas`` son las filas que
    el servidor aceptó y que ya no deben volver a encolarse.
    """
    pending = db.pending_sync(session.user_id)
    # apiv2 guarda el progreso por episodio (la instantánea /me/library
    # trae varios episodios del mismo anime), así que se envían todas las
    # ops pendientes; queue_sync ya deduplica por episode_id.
    done, sent = [], []
    for row in pending:
        if deadline is not None and time.monotonic() >= deadline:
            break
        op = row["op"]
        try:
            if op in _SIMPLE_OPS:
                # Con el timestamp original: una op offline antigua no
                # debe presentarse como si fuera de ahora.
                getattr(api, op)(session.token, row["anime_id"],
                                 row["updated_at"] or None)
            elif op == "progress":
                api.update_progress(
                    session.token, row["episode_id"], row["anime_id"],
                    row["episode_number"], row["position_ms"],
                    row["duration_ms"], bool(row["completed"]),
                    row["updated_at"] or None)
            elif op == "delete_progress":
                api.delete_progress(session.token, row["anime_id"])
            else:
                done.append(row["id"])   # operación desconocida: se descarta
                continue
        except (ApiError, OSError):
            continue                     # se conserva para el próximo arranque
        done.append(row["id"])
        sent.append(row)
    if done:
        db.clear_pending_sync(done)
    return len(done), len(pending), sent


def _restore_local(db, session, lists, local_lists, local_progress,
                   pending, sent):
    """Conserva cambios locales que el servidor aún no tiene.

    Se ejecuta después de ``merge_server_lists`` (que reemplaza las tablas),
    usando las copias tomadas antes de la fusión.
    """
    uid = session.user_id
    # Intención final por (tabla, anime): la op pendiente de mayor id
    # manda (un add seguido de un remove no debe resucitar el alta).
    intent = {}
    for row in pending:                       # pending_sync va por id
        table = row["table_name"] or _OP_TABLE.get(row["op"], "")
        if not table:
            continue
        if row["op"].startswith("add_"):
            intent[(table, row["anime_id"])] = "add"
        elif row["op"].startswith("remove_"):
            intent[(table, row["anime_id"])] = "remove"
    adds = {t: {a for (tt, a), v in intent.items() if tt == t and v == "add"}
            for t in _OP_TABLE.values()}
    removes = {t: {a for (tt, a), v in intent.items()
                   if tt == t and v == "remove"} for t in _OP_TABLE.values()}
    pending_progress = {r["episode_id"] for r in pending
                        if r["op"] == "progress"}
    pending_progress_animes = {r["anime_id"] for r in pending
                               if r["op"] == "progress"}
    sent_adds = {(r["table_name"] or _OP_TABLE.get(r["op"], ""), r["anime_id"])
                 for r in sent if r["op"].startswith("add_")}
    sent_removes = {((r["table_name"] or _OP_TABLE.get(r["op"], "")),
                     r["anime_id"])
                    for r in sent if r["op"].startswith("remove_")}
    sent_progress = {r["episode_id"] for r in sent if r["op"] == "progress"}
    sent_del_progress = {r["anime_id"] for r in sent
                         if r["op"] == "delete_progress"}
    remove_op_of = {table: op for op, table in _OP_TABLE.items()
                    if op.startswith("remove_")}

    # Toda la restauración en una transacción (sin commits por fila).
    try:
        for key, table, add_op in _LIST_TABLES:
            server_ids = {it["id"] for it in lists[key]}
            # Borrados pendientes (o ya enviados este ciclo) no deben ser
            # resucitados por una respuesta de listas aún obsoleta.
            for aid in removes.get(table, ()):
                db.remove_list(table, uid, aid, _commit=False)
            for tname, aid in sent_removes:
                if tname != table:
                    continue
                db.remove_list(table, uid, aid, _commit=False)
                if session.token:
                    db.queue_sync(remove_op_of[table], uid,
                                  table_name=table, anime_id=aid,
                                  _commit=False)
            # Un alta local pendiente se conserva aunque el servidor no la traiga.
            for aid, ua in local_lists.get(table, {}).items():
                if aid in server_ids or aid in removes.get(table, ()):
                    continue
                db.add_list(table, uid, aid, updated_at=ua, _commit=False)
                if (session.token and aid not in adds.get(table, ()) and
                        (table, aid) not in sent_adds):
                    db.queue_sync(add_op, uid, table_name=table, anime_id=aid,
                                  updated_at=ua, _commit=False)

        server_progress = {it["eid"]: it for it in lists["progress"] if it["eid"]}
        # Eliminaciones confirmadas por el servidor (como hace la app
        # oficial): no resucitar progreso borrado salvo que haya un
        # cambio local pendiente de subir para ese anime/episodio.
        deleted_animes = set(lists.get("progress_deleted") or ())
        deleted_eps = set(lists.get("progress_deleted_episodes") or ())
        # apiv2 conserva el progreso por episodio: se restaura y reencola
        # cada episodio local que sea más reciente o falte en el servidor.
        for eid, row in local_progress.items():
            if row["anime_id"] in sent_del_progress:
                # delete_progress ya enviado: no restaurar ese anime.
                if session.token:
                    db.queue_sync("delete_progress", uid,
                                  anime_id=row["anime_id"], _commit=False)
                continue
            if ((row["anime_id"] in deleted_animes and
                 row["anime_id"] not in pending_progress_animes) or
                    (eid in deleted_eps and eid not in pending_progress)):
                continue
            srv = server_progress.get(eid)
            if srv and srv.get("pos") == row["position_ms"] and \
                    srv.get("dur") == row["duration_ms"] and \
                    bool(srv.get("c")) == bool(row["completed"]):
                # Contenido identico en el servidor: nada que restaurar
                # ni reencolar (el servidor ignora nuestro ua y conserva
                # el suyo, lo que antes creaba un bucle de reencolado).
                continue
            newer = (not srv or
                     _norm_ts(row.get("updated_at")) > _norm_ts(srv.get("ua")))
            if not newer and eid not in pending_progress:
                continue
            db.put_progress(uid, eid, row["anime_id"], row["episode_number"],
                            row["position_ms"], row["duration_ms"],
                            bool(row["completed"]),
                            updated_at=row["updated_at"], _commit=False)
            if (session.token and eid not in pending_progress and
                    eid not in sent_progress):
                db.queue_sync("progress", uid, episode_id=eid,
                              anime_id=row["anime_id"],
                              episode_number=row["episode_number"],
                              position_ms=row["position_ms"],
                              duration_ms=row["duration_ms"],
                              completed=bool(row["completed"]),
                              updated_at=row["updated_at"], _commit=False)
        db.con.commit()
    except Exception:
        db.con.rollback()
        raise


def sync(api, db, session, deadline=None):
    """Sincroniza perfil, cambios pendientes y listas.

    Devuelve ``(estado, detalle)`` donde estado es ``synced``, ``no_session``
    o ``failed``.  ``deadline`` (``time.monotonic()``) acota solo la fase
    de subida de pendientes: la descarga de listas del servidor se
    intenta siempre, porque es la que actualiza Continuar viendo y las
    listas locales; cortarla por plazo obligaba a pulsar a mano el menu
    de Perfil en cada arranque lento.
    """
    if not session.is_logged:
        return "no_session", "sin sesión iniciada"

    # 1) Perfil: refresca nombre, puntos y estado de la cuenta.
    # No fatal: si get_user falla (timeout puntual), el replay y las
    # listas se intentan igualmente con el token guardado.
    try:
        fresh = parse_user(api.get_user(session.token))
        if fresh.get("id"):
            session.update_user(fresh)
    except (ApiError, OSError):
        pass

    uid = session.user_id

    # 2) Cambios que no llegaron al servidor (modo sin conexión, etc.).
    replayed, total_pending, sent = _replay(api, db, session, deadline)

    # 3) Copia de seguridad de lo que hay en local antes de fusionar.
    local_lists = db.local_list_map(uid)
    local_progress = db.local_progress_map(uid)

    # 4) Listas del servidor: siempre se intenta (con sus timeouts), aunque
    # el replay haya consumido el plazo; sin esto, Continuar viendo no
    # recogia el progreso del servidor al arrancar.
    try:
        payload = api.get_all_lists(session.token)
    except (ApiError, OSError) as exc:
        return "failed", "listas: " + str(exc)
    if not _valid_lists_payload(payload):
        return "failed", "listas: respuesta inesperada del servidor"

    lists = parse_lists(payload)
    db.merge_server_lists(uid, lists)

    # 5) Reaplica lo que el servidor aún no conoce.
    pending = db.pending_sync(uid)
    _restore_local(db, session, lists, local_lists, local_progress,
                   pending, sent)

    detail = ("%d fav · %d viendo · %d luego · %d vistos · %d progreso" % (
        len(lists["favorites"]), len(lists["watching"]),
        len(lists["watchlater"]), len(lists["views"]),
        len(lists["progress"])))
    if replayed:
        detail += " · %d/%d pendientes enviados" % (replayed, total_pending)
    left = len(db.pending_sync(uid))
    if left:
        detail += " · %d pendientes" % left
    return "synced", detail
