# -*- coding: utf-8 -*-
"""Sesión de usuario: token + datos de perfil, persistidos con permisos 0600."""
import json
import os

from . import config


class Session:
    def __init__(self):
        self.token = None
        self.user = None
        self.load()

    # ------------------------------------------------------------------ #
    @property
    def is_logged(self):
        return bool(self.token)

    @property
    def user_id(self):
        if self.is_logged and self.user:
            try:
                return int(self.user.get("id") or 0)
            except (TypeError, ValueError):
                return 0
        return 0

    @property
    def label(self):
        if not self.is_logged:
            return "Invitado"
        name = (self.user or {}).get("name") or (self.user or {}).get("email") or "Sin nombre"
        return name

    # ------------------------------------------------------------------ #
    def load(self):
        try:
            with open(config.SESSION_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.token = data.get("token")
            self.user = data.get("user") or {}
        except Exception:
            self.token = None
            self.user = {}

    def save(self):
        config.ensure_dirs()
        payload = {"token": self.token, "user": self.user or {}}
        # Escritura atómica: temporal con 0600 en el mismo directorio,
        # fsync y replace.  El token nunca queda legible ni el archivo a
        # medias si el proceso muere escribiendo.
        directory = os.path.dirname(config.SESSION_PATH) or "."
        tmp = os.path.join(directory, ".session-%d.tmp" % os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, config.SESSION_PATH)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def clear(self):
        self.token = None
        self.user = {}
        try:
            os.remove(config.SESSION_PATH)
        except OSError:
            pass

    def update_user(self, user):
        self.user = user or {}
        self.save()
