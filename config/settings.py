import os
import secrets
from datetime import timedelta

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _load_or_create_secret() -> str:
    """Return SECRET_KEY from env or a persistent random key (never a fixed default)."""
    env_secret = os.getenv("SECRET_KEY")
    if env_secret:
        return env_secret
    secret_file = os.getenv("TORNADO_SECRET_FILE") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "instance", ".session_secret"
    )
    try:
        os.makedirs(os.path.dirname(secret_file), exist_ok=True)
        if os.path.exists(secret_file):
            stored = open(secret_file, encoding="ascii").read().strip()
            if len(stored) >= 64:
                return stored
        value = secrets.token_hex(32)
        fd = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(value)
        return value
    except OSError:
        return secrets.token_hex(32)


class Config:
    SECRET_KEY = _load_or_create_secret()
    SQLALCHEMY_DATABASE_URI = os.getenv("DATABASE_URL", "sqlite:///tornado.db")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    MAX_CONTENT_LENGTH = int(os.getenv("MAX_CONTENT_LENGTH", str(64 * 1024 * 1024)))
    USER_STORAGE_QUOTA_MB = int(os.getenv("USER_STORAGE_QUOTA_MB", "1024"))
    TRUST_LOCAL_PROXY = os.getenv("TRUST_LOCAL_PROXY") == "1"
    SESSION_COOKIE_PATH = os.getenv("TORNADO_COOKIE_PATH", "/")
    SESSION_COOKIE_NAME = os.getenv("TORNADO_COOKIE_NAME", "session")
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = os.getenv("TORNADO_COOKIE_SAMESITE", "Lax")
    SESSION_COOKIE_SECURE = os.getenv("TORNADO_COOKIE_SECURE", "1" if os.getenv("TRUST_LOCAL_PROXY") == "1" else "0") == "1"
    PERMANENT_SESSION_LIFETIME = timedelta(hours=int(os.getenv("ADMIN_SESSION_HOURS", "8")))
    IDE_CLIENT_SECRET = os.getenv("IDE_CLIENT_SECRET")

    TURNSTILE_SECRET = os.getenv("TURNSTILE_SECRET", "0")
    TURNSTILE_SITEKEY = os.getenv("TURNSTILE_SITEKEY", "0")

    YANDEX_SERVER = os.getenv("YANDEX_SERVER", "0")
    YANDEX_SITEKEY = os.getenv("YANDEX_SITEKEY", "0")

    SERVER_NAME_PING = os.getenv("SERVER_NAME_PING", "Tornado")
    SERVER_IMG_URL = os.getenv("SERVER_IMG_URL", "")
    SERVER_OPENKEY = os.getenv("SERVER_OPENKEY")
    SERVER_VERIFY = os.getenv("SERVER_VERIFY", "false")
    LICENSE_SALT = os.getenv("LICENSE_SALT")

    TELEGRAM_API_ACTIVE = os.getenv("TELEGRAM_API") == "True"
    TG_API_ID = os.getenv("TG_API_ID")
    TG_API_HASH = os.getenv("TG_API_HASH")
    TG_PROXY_HOST = os.getenv("TG_PROXY_HOST", "")
    TG_PROXY_PORT = os.getenv("TG_PROXY_PORT", "10808")

    FLASK_DEBUG = os.getenv("FLASK_DEBUG", "false")
    FLASK_HOST = os.getenv("FLASK_HOST", "0.0.0.0")
    FLASK_PORT = os.getenv("FLASK_PORT", "3000")
    USE_SSL = os.getenv("USE_SSL") == "True"

    ADMIN_SESSION_IND = os.getenv("ADMIN_PAGE", "0")
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
    GITHUB_REPO = os.getenv("GITHUB_REPO", "SayGGGo/TORNADO")

    AGORA_APP_ID = os.getenv("AGORA_APP_ID", "0")
    AGORA_APP_CERTIFICATE = os.getenv("AGORA_APP_CERTIFICATE", "0")
    SECONDARY_CERTIFICATE = os.getenv("SECONDARY_CERTIFICATE", "0")

    SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
    SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")
    SPOTIFY_REDIRECT_URI = os.getenv("SPOTIFY_REDIRECT_URI")
    WHITE_LIST = os.getenv("WHITE_LIST", "")
    ANTI_DDOS = os.getenv("ANTI_DDOS", "True") == "True"

    VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "")
    VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY", "")
    VAPID_CLAIMS_EMAIL = os.getenv("VAPID_CLAIMS_EMAIL", "")

