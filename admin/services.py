import time
from werkzeug.security import check_password_hash
from models import db
from models.admin import Admin
from datetime import datetime


class AdminAuthService:
    MAX_FAILURES = 5
    WINDOW_SECONDS = 15 * 60
    LOCK_SECONDS = 15 * 60
    _failures = {}

    @classmethod
    def _keys(cls, username, client_ip):
        name = str(username or "").strip().lower()[:80]
        ip = str(client_ip or "unknown")[:80]
        return [f"ip:{ip}", f"pair:{ip}|{name}"]

    @classmethod
    def _locked(cls, keys, now):
        for key in keys:
            entry = cls._failures.get(key)
            if entry and entry.get("locked_until", 0) > now:
                return True
        return False

    @classmethod
    def _record_failure(cls, keys, now):
        if len(cls._failures) > 5000:
            for key, entry in list(cls._failures.items()):
                if entry.get("locked_until", 0) <= now and now - entry.get("first", 0) > cls.WINDOW_SECONDS:
                    cls._failures.pop(key, None)
        for key in keys:
            entry = cls._failures.get(key)
            if not entry or now - entry.get("first", 0) > cls.WINDOW_SECONDS:
                entry = {"count": 0, "first": now, "locked_until": 0}
            entry["count"] += 1
            if entry["count"] >= cls.MAX_FAILURES:
                entry["locked_until"] = now + cls.LOCK_SECONDS
            cls._failures[key] = entry

    @classmethod
    def _clear(cls, keys):
        for key in keys:
            cls._failures.pop(key, None)

    def authenticate(self, username, password, client_ip=""):
        if not isinstance(username, str) or not isinstance(password, str):
            return {"success": False, "message": "Неверный логин или пароль", "status": 401}
        now = time.time()
        keys = self._keys(username, client_ip)
        if self._locked(keys, now):
            return {"success": False, "message": "Слишком много попыток. Попробуйте позже.", "status": 429, "blocked": True}
        admin = Admin.query.filter_by(username=username.strip()).first()
        if admin and admin.is_active and check_password_hash(admin.password_hash, password):
            self._clear(keys)
            admin.last_login = datetime.utcnow()
            db.session.commit()
            return {"success": True, "admin_id": admin.id, "role": admin.role}
        self._record_failure(keys, now)
        return {"success": False, "message": "Неверный логин или пароль", "status": 401}