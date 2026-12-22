from werkzeug.security import generate_password_hash, check_password_hash
import re
import threading
from urllib.parse import urlsplit
from flask import request, url_for, session
from models import User, db
from models.public_handle import reserve_handle
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from utils import verify_turnstile
import uuid
import time
from utils.security import SecurityManager

active_auth_requests = {}
_connect_lock = threading.RLock()


class LoginThrottle:
    PAIR_LIMIT = 5
    LOGIN_LIMIT = 20
    WINDOW_SECONDS = 15 * 60
    LOCK_SECONDS = 15 * 60
    _failures = {}
    _lock = threading.Lock()

    @classmethod
    def _name(cls, login):
        return str(login or "").strip().lower()[:80] or "unknown"

    @classmethod
    def _keys(cls, login, client_ip):
        name = cls._name(login)
        ip = str(client_ip or "unknown")[:80]
        return (f"pair:{ip}|{name}", f"login:{name}")

    @classmethod
    def _prune(cls, now):
        if len(cls._failures) < 2000:
            return
        for key, entry in list(cls._failures.items()):
            if entry.get("locked_until", 0) <= now and now - entry.get("first", 0) > cls.WINDOW_SECONDS:
                cls._failures.pop(key, None)

    @classmethod
    def is_locked(cls, login, client_ip):
        now = time.time()
        with cls._lock:
            cls._prune(now)
            for key in cls._keys(login, client_ip):
                entry = cls._failures.get(key)
                if entry and entry.get("locked_until", 0) > now:
                    return True
        return False

    @classmethod
    def record_failure(cls, login, client_ip):
        now = time.time()
        with cls._lock:
            cls._prune(now)
            pair_key, login_key = cls._keys(login, client_ip)
            for key, limit in ((pair_key, cls.PAIR_LIMIT), (login_key, cls.LOGIN_LIMIT)):
                entry = cls._failures.get(key)
                if not entry or now - entry.get("first", 0) > cls.WINDOW_SECONDS:
                    entry = {"count": 0, "first": now, "locked_until": 0}
                entry["count"] += 1
                if entry["count"] >= limit:
                    entry["locked_until"] = now + cls.LOCK_SECONDS
                cls._failures[key] = entry

    @classmethod
    def clear(cls, login, client_ip):
        with cls._lock:
            for key in cls._keys(login, client_ip):
                cls._failures.pop(key, None)


def _safe_next_url(next_url):
    if not isinstance(next_url, str) or not next_url or len(next_url) > 2048:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in next_url):
        return None
    if "\\" in next_url or next_url.startswith("//"):
        return None
    if not next_url.startswith(request.script_root + "/"):
        return None
    try:
        parsed = urlsplit(next_url)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return None
    return next_url


class AuthService:
    def register_user(self, data):
        if not SecurityManager.verify_captcha(data) or data.get("website"):
            return {"success": False, "message": "Капча не пройдена"}

        required_fields = ["fio", "login", "password", "password_retry"]
        if not all(data.get(k) for k in required_fields):
            return {"success": False, "message": "Заполните все обязательные поля"}

        login = str(data["login"]).strip().lower()
        if not re.fullmatch(r"[a-z][a-z0-9_]{2,49}", login):
            return {"success": False, "message": "Имя пользователя должно начинаться с латинской буквы. Далее допустимы латинские буквы, цифры и подчёркивания. Длина от 3 до 50 символов."}

        password = data.get("password")
        if not isinstance(password, str) or len(password) < 8:
            return {"success": False, "message": "Пароль должен быть не менее 8 символов"}
        if not re.search(r"[0-9]", password) or not re.search(r"[a-zA-Z]", password):
            return {"success": False, "message": "Пароль должен содержать хотя бы одну цифру и одну букву"}

        if data["password"] != data["password_retry"]:
            return {"success": False, "message": "Пароли не совпадают"}

        if User.query.filter(func.lower(User.login) == login).first():
            return {"success": False, "message": "Пользователь с таким логином уже существует"}

        from chat.services import EncryptionService
        crypto = EncryptionService()
        priv, pub = crypto.generate_keys()

        import re as _re
        raw_fio = str(data["fio"]).strip()
        clean_fio = _re.sub(r'<[^>]*>', '', raw_fio)[:120]

        try:
            from utils.profanity import check_profanity
            hit = check_profanity(clean_fio)
            if hit and hit["level"] >= 2:
                return {"success": False, "message": "ФИО содержит недопустимые слова"}
        except Exception:
            pass

        new_user = User(
            fio=clean_fio,
            login=login,
            password_hash=generate_password_hash(data["password"]),
            group_id=str(data.get("position", "")).strip(),
            study_type=str(data.get("hiring_volume", "")).strip(),
            platforms=str(data.get("channels", "")).strip(),
            projects=str(data.get("painpoints", "")).strip(),
            source=str(data.get("current_ats", "")).strip(),
            premium=False,
            public_key=pub,
            private_key=priv
        )

        db.session.add(new_user)
        try:
            db.session.flush()
            reserve_handle("user", new_user.id, login)
            db.session.commit()
        except (IntegrityError, ValueError):
            db.session.rollback()
            return {"success": False, "message": "Пользователь с таким логином уже существует"}

        session["user_id"] = new_user.id
        return {"success": True, "redirect": url_for("chat")}

    def login_user(self, data, client_ip=""):
        if not SecurityManager.verify_captcha(data) or data.get("website"):
            return {"success": False, "message": "Капча не пройдена"}

        login = data.get("login")
        password = data.get("password", "")
        if not isinstance(login, str) or not isinstance(password, str):
            return {"success": False, "message": "Неверный логин или пароль"}
        if LoginThrottle.is_locked(login, client_ip):
            return {"success": False, "message": "Слишком много попыток. Попробуйте позже."}
        user = User.query.filter_by(login=login).first()
        if not user:
            matches = User.query.filter(func.lower(User.login) == login.lower()).limit(2).all()
            if len(matches) == 1:
                user = matches[0]
        if user and check_password_hash(user.password_hash, password):
            LoginThrottle.clear(login, client_ip)
            session["user_id"] = user.id
            redirect_url = _safe_next_url(data.get("next", "")) or url_for("chat")
            return {"success": True, "redirect": redirect_url}

        LoginThrottle.record_failure(login, client_ip)
        return {"success": False, "message": "Неверный логин или пароль"}


class ConnectService:
    def create_auth_request(self, name, logo, info, trusted_ide=False):
        now = time.time()
        with _connect_lock:
            for key, value in list(active_auth_requests.items()):
                if value.get("expires_at", 0) <= now:
                    active_auth_requests.pop(key, None)
            if len(active_auth_requests) >= 2000:
                return None
            token = str(uuid.uuid4())
            active_auth_requests[token] = {
                "name": str(name)[:120],
                "logo": str(logo)[:500],
                "info": str(info)[:20],
                "trusted_ide": bool(trusted_ide),
                "status": "pending",
                "user_data": None,
                "expires_at": now + 300
            }
            return token

    def get_request(self, token):
        with _connect_lock:
            req = active_auth_requests.get(token)
            if req and time.time() < req["expires_at"]:
                return req
            if req:
                active_auth_requests.pop(token, None)
            return None

    def approve_request(self, token, user_id):
        with _connect_lock:
            req = active_auth_requests.get(token)
            if not req or time.time() >= req.get("expires_at", 0) or req.get("status") != "pending":
                if req:
                    active_auth_requests.pop(token, None)
                return False
            user = db.session.get(User, user_id)
            if not user:
                return False

            data = {}
            if "1" in req["info"]: data["id"] = user.id
            if "2" in req["info"]: data["login"] = user.login
            if "3" in req["info"]: data["fio"] = user.fio
            if "4" in req["info"]: data["premium"] = user.premium
            if "5" in req["info"]: data["messages_access"] = True

            req["status"] = "approved"
            req["user_data"] = data
            return True

    def reject_request(self, token):
        with _connect_lock:
            req = self.get_request(token)
            if not req or req.get("status") != "pending":
                return False
            req["status"] = "rejected"
            return True

    def check_status(self, token):
        with _connect_lock:
            req = self.get_request(token)
            if not req:
                return {"status": "expired"}

            ide_token = None
            if req.get("status") == "approved" and req.get("trusted_ide") is True:
                user_data = req.get("user_data")
                if user_data:
                    user = db.session.get(User, user_data.get("id"))
                    if user:
                        ide_token = user.ide_token

            return {
                "status": req["status"],
                "user_data": req.get("user_data"),
                "ide_token": ide_token
            }
