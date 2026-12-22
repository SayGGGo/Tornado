import sys
import os

try:
    import requests
    from bs4 import BeautifulSoup
    from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_file, abort
    from werkzeug.security import generate_password_hash, check_password_hash
    from markupsafe import escape
except ImportError as lib:
    sys.exit(f"Пожалуйста, установите библиотеку {lib}")

from config import Config, logger
from botapi import register_bot_api
from models import init_models, User, Chat, Message, ChatParticipant, Settings, db
from utils import verify_turnstile, get_groups, get_randomization, verify_key, check_github_updates
from utils.security import DDoSGuard
from auth import register_auth
from auth.oauth import register_oauth
from system import register_system
from chat import register_chat
from admin import register_admin
from spotify import register_spotify


app = Flask(__name__)
app.config.from_object(Config)
app.config['SECRET_KEY'] = Config.SECRET_KEY
app.config['SESSION_COOKIE_HTTPONLY'] = Config.SESSION_COOKIE_HTTPONLY
app.config['SESSION_COOKIE_SAMESITE'] = Config.SESSION_COOKIE_SAMESITE
app.config['SESSION_COOKIE_SECURE'] = Config.SESSION_COOKIE_SECURE or Config.TRUST_LOCAL_PROXY
app.config['PERMANENT_SESSION_LIFETIME'] = Config.PERMANENT_SESSION_LIFETIME
app.config['COMPRESS_ALGORITHM'] = 'gzip'
app.config['COMPRESS_MIN_SIZE'] = 1024
if Config.TRUST_LOCAL_PROXY:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_prefix=1)
    app.config["SESSION_COOKIE_SECURE"] = True

try:
    from flask_compress import Compress
    Compress(app)
except ImportError:
    pass

init_models(app)

with app.app_context():
    from models.server import Settings as _Settings
    if not _Settings.query.first():
        db.session.add(_Settings())
        db.session.commit()

    try:
        from models.admin import Admin as _Admin
        from werkzeug.security import generate_password_hash as _gph
        import secrets as _secrets, string as _string
        _existing = _Admin.query.filter_by(username='admin').first()
        if _existing:
            _changed = False
            if _existing.role != 'root':
                _existing.role = 'root'
                _changed = True
            if Config.ADMIN_PASSWORD and not __import__('werkzeug.security', fromlist=['check_password_hash']).check_password_hash(_existing.password_hash, Config.ADMIN_PASSWORD):
                _existing.password_hash = _gph(Config.ADMIN_PASSWORD)
                _changed = True
            if _changed:
                db.session.commit()
        else:
            _pw = Config.ADMIN_PASSWORD
            _generated = not _pw
            if _generated:
                _pw = ''.join(_secrets.choice(_string.ascii_letters + _string.digits) for _ in range(24))
            db.session.add(_Admin(username='admin', password_hash=_gph(_pw), role='root', is_active=True))
            db.session.commit()
            if _generated:
                try:
                    _pw_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance')
                    os.makedirs(_pw_dir, exist_ok=True)
                    _pw_file = os.path.join(_pw_dir, 'initial_admin_password.txt')
                    _fd = os.open(_pw_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(_fd, 'w', encoding='utf-8') as _fh:
                        _fh.write(_pw)
                    print('[TORNADO] Учетка admin создана; пароль записан в instance/initial_admin_password.txt (chmod 600)', flush=True)
                except OSError:
                    print('[TORNADO] Учетка admin создана, но файл с паролем записать не удалось', flush=True)
    except Exception as _e:
        print(f"[TORNADO] Admin seed error: {_e}", flush=True)
register_bot_api(app)
register_auth(app)
register_oauth(app)
register_system(app)
register_chat(app)
register_admin(app)
register_spotify(app)

@app.route("/sw.js")
def service_worker():
    from flask import send_from_directory, make_response
    resp = make_response(send_from_directory('static', 'sw.js'))
    resp.headers['Content-Type'] = 'application/javascript'
    resp.headers['Service-Worker-Allowed'] = request.script_root + '/'
    return resp

@app.after_request
def set_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'geolocation=(), payment=()'
    response.headers['X-Permitted-Cross-Domain-Policies'] = 'none'
    response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    if request.path.startswith('/api/') or request.path.startswith(f'/{Config.ADMIN_SESSION_IND}'):
        response.headers.setdefault('Cache-Control', 'no-store')
    if request.path.startswith('/static/') and not request.path.lower().startswith('/static/uploads') and response.status_code in (200, 206, 304):
        response.headers['Cache-Control'] = 'public, max-age=86400'
    return response

@app.before_request
def block_legacy_uploads():
    from urllib.parse import unquote
    raw_path = unquote(request.path or '').replace('\\', '/')
    normalized = os.path.normpath(raw_path).replace('\\', '/').lstrip('/')
    if normalized == 'static/uploads' or normalized.startswith('static/uploads/'):
        abort(404)

@app.before_request
def admin_csrf_origin_guard():
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return None
    if not request.path.startswith(f'/{Config.ADMIN_SESSION_IND}/'):
        return None
    if request.endpoint == 'admin_login':
        return None
    source = request.headers.get('Origin') or request.headers.get('Referer')
    if source:
        from urllib.parse import urlsplit
        if urlsplit(source).netloc != request.host:
            return jsonify({'error': 'Cross-site request blocked'}), 403
    return None


@app.before_request
def anti_ddos():
    if 'sid' not in session: session['sid'] = os.urandom(8).hex()
    if not DDoSGuard.check(
        request.remote_addr,
        request.headers.get('User-Agent'),
        request.method,
        request.path,
        request.referrer,
        session.get('user_id'),
        session.get('sid')
    ):
        return "Anti-System Block", 429

@app.teardown_appcontext
def shutdown_session(exception=None):
    db.session.remove()

server_ip_cache = None
groups_cache = {"data": [], "last_updated": 0}

if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()

    ssl_ctx = None
    if Config.USE_SSL:
        if os.path.exists("server.crt") and os.path.exists("server.key"):
            ssl_ctx = ("server.crt", "server.key")
        else:
            ssl_ctx = "adhoc"

    app.run(host=Config.FLASK_HOST, port=Config.FLASK_PORT, ssl_context=ssl_ctx, threaded=True)
