import logging
import html
import json
import re
from datetime import datetime
import base64
import os
import uuid
from secrets import token_urlsafe
import hmac
import hashlib
import time as _time
from collections import defaultdict
from markupsafe import escape
from models import Message, Chat, ChatParticipant, db, User
from sqlalchemy import or_, func
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from config import Config
from .events import notify_chat_users, notify_user
from models.public_handle import CHAT_HANDLE_KINDS, PublicHandle, reserve_handle
from .permissions import member_rights, has_right
from agora_token_builder import RtcTokenBuilder
from werkzeug.utils import secure_filename
from urllib.parse import urlsplit
import time

MODEL_EXTENSIONS = {'stl', 'stp', 'step', 'obj', '3mf'}
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'mp4', 'webm', 'mp3', 'ogg', 'wav', 'pdf', 'doc', 'docx', 'zip', 'rar', 'txt', 'csv', 'xls', 'xlsx'} | MODEL_EXTENSIONS
MAX_FILE_SIZE = 50 * 1024 * 1024
MAX_MESSAGE_LENGTH = 10000
MAX_REPLY_MARKUP_BYTES = 8192
MAX_INVITE_PARTICIPANTS = 100
ALLOWED_MSG_TYPES = {'text', 'voice', 'circle', 'bot_callback'}
IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
VIDEO_EXTENSIONS = {'mp4', 'webm'}
AUDIO_EXTENSIONS = {'mp3', 'ogg', 'wav'}
SYSTEM_PREFIXES = ('__CALL_INVITE__', '__CHATLINK__')
FORBIDDEN_SYSTEM_PREFIXES = ('__CALL_INVITE__', '__CALL_INVOKE__')


def validate_reply_markup(markup):
    if markup is None:
        return True
    if not isinstance(markup, dict):
        return False
    try:
        raw = json.dumps(markup, ensure_ascii=False)
    except (TypeError, ValueError):
        return False
    if len(raw.encode('utf-8')) > MAX_REPLY_MARKUP_BYTES:
        return False
    rows = markup.get('inline_keyboard')
    if rows is None:
        return True
    if not isinstance(rows, list) or len(rows) > 10:
        return False
    total = 0
    for row in rows:
        if not isinstance(row, list) or len(row) > 8:
            return False
        for button in row:
            if not isinstance(button, dict):
                return False
            text = button.get('text')
            if not isinstance(text, str) or not 1 <= len(text) <= 100:
                return False
            if button.get('url') is not None:
                url = button.get('url')
                if not isinstance(url, str) or not 1 <= len(url) <= 2048:
                    return False
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
                    return False
                try:
                    parsed = urlsplit(url)
                except ValueError:
                    return False
                if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                    return False
            if button.get('callback_data') is not None:
                callback_data = button.get('callback_data')
                if isinstance(callback_data, (int, float)) and not isinstance(callback_data, bool):
                    callback_data = str(callback_data)
                if not isinstance(callback_data, str) or len(callback_data.encode('utf-8')) > 256:
                    return False
            total += 1
            if total > 40:
                return False
    return True


def user_is_banned(user):
    if not user or not getattr(user, 'is_banned', False):
        return False
    expires = getattr(user, 'ban_expires', None)
    if expires and expires < datetime.utcnow():
        return False
    return True


class FloodControl:
    def __init__(self, min_interval=1.0, burst_limit=5, burst_window=10.0):
        self._last = defaultdict(float)
        self._burst = defaultdict(list)
        self._min_interval = min_interval
        self._burst_limit = burst_limit
        self._burst_window = burst_window

    def check(self, user_id):
        now = _time.time()
        if now - self._last[user_id] < self._min_interval:
            return False
        window = self._burst[user_id]
        window[:] = [t for t in window if now - t < self._burst_window]
        if len(window) >= self._burst_limit:
            return False
        self._last[user_id] = now
        window.append(now)
        return True


flood_control = FloodControl()
callback_flood_control = FloodControl(min_interval=0.15, burst_limit=12)


class EncryptionService:
    @staticmethod
    def generate_keys():
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = private_key.public_key()

        priv_pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption()
        ).decode('utf-8')

        pub_pem = public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode('utf-8')

        return priv_pem, pub_pem

    def encrypt_for_multiple(self, text, pub_pems):
        aes_key = os.urandom(32)
        iv = os.urandom(16)

        cipher = Cipher(algorithms.AES(aes_key), modes.CFB(iv))
        encryptor = cipher.encryptor()
        encrypted_text = encryptor.update(text.encode()) + encryptor.finalize()

        key_blobs = b""
        for pub_pem in pub_pems:
            p_key = serialization.load_pem_public_key(pub_pem.encode())
            wrapped = p_key.encrypt(
                aes_key,
                padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
            )
            key_blobs += wrapped

        num_keys = len(pub_pems)
        num_keys_bytes = num_keys.to_bytes(2, byteorder='big')

        combined = b"MULTI|" + iv + num_keys_bytes + key_blobs + encrypted_text
        return base64.b64encode(combined).decode('utf-8')

    def encrypt_for_two(self, text, pub1_pem, pub2_pem):
        return self.encrypt_for_multiple(text, [pub1_pem, pub2_pem])

    def decrypt_for_user(self, encrypted_data_b64, priv_key_pem, is_recipient=False):
        try:
            data = base64.b64decode(encrypted_data_b64)
            private_key = serialization.load_pem_private_key(priv_key_pem.encode(), password=None)

            if data[:6] == b"MULTI|":
                data = data[6:]
                iv = data[:16]
                num_keys = int.from_bytes(data[16:18], byteorder='big')
                aes_key = None

                text_start_offset = 18 + (256 * num_keys)
                offset = 18

                for _ in range(num_keys):
                    blob = data[offset:offset + 256]
                    offset += 256
                    try:
                        aes_key = private_key.decrypt(
                            blob,
                            padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(),
                                         label=None)
                        )
                        break
                    except Exception:
                        continue

                if not aes_key:
                    return "[ Ошибка расшифровки ]"

                encrypted_text = data[text_start_offset:]
                cipher = Cipher(algorithms.AES(aes_key), modes.CFB(iv))
                decryptor = cipher.decryptor()
                return (decryptor.update(encrypted_text) + decryptor.finalize()).decode()

            else:
                iv = data[:16]
                wrapped_aes_key = data[272:528] if is_recipient else data[16:272]
                encrypted_text = data[528:]

                aes_key = private_key.decrypt(
                    wrapped_aes_key,
                    padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
                )

                cipher = Cipher(algorithms.AES(aes_key), modes.CFB(iv))
                decryptor = cipher.decryptor()
                return (decryptor.update(encrypted_text) + decryptor.finalize()).decode()

        except Exception:
            return "[ Это сообщение слишком старое ]"


class FileService:
    _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    UPLOAD_DIR = os.getenv("TORNADO_UPLOAD_DIR") or os.path.join(_root, 'instance', 'uploads')
    LEGACY_UPLOAD_DIR = os.path.join(_root, 'static', 'uploads')

    @staticmethod
    def allowed_file(filename):
        return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

    @staticmethod
    def is_image(filename):
        return '.' in filename and filename.rsplit('.', 1)[1].lower() in IMAGE_EXTENSIONS

    @staticmethod
    def is_video(filename):
        return '.' in filename and filename.rsplit('.', 1)[1].lower() in VIDEO_EXTENSIONS

    @staticmethod
    def is_audio(filename):
        return '.' in filename and filename.rsplit('.', 1)[1].lower() in AUDIO_EXTENSIONS

    @staticmethod
    def generate_safe_name(filename):
        ext = filename.rsplit('.', 1)[1].lower() if '.' in filename else 'bin'
        return f"{uuid.uuid4().hex}.{ext}"

    @classmethod
    def resolve_path(cls, filename):
        safe = os.path.basename(filename or '')
        if not safe or not re.fullmatch(r'[0-9a-f]{32}\.[a-z0-9]{1,10}', safe):
            return None
        for directory in (cls.UPLOAD_DIR, cls.LEGACY_UPLOAD_DIR):
            candidate = os.path.realpath(os.path.join(directory, safe))
            if os.path.commonpath([os.path.realpath(directory), candidate]) == os.path.realpath(directory) and os.path.isfile(candidate):
                return candidate
        return None

    @classmethod
    def delete_file(cls, filename):
        safe = os.path.basename(filename or '')
        if not safe or not re.fullmatch(r'[0-9a-f]{32}\.[a-z0-9]{1,10}', safe):
            return False
        for directory in (cls.UPLOAD_DIR, cls.LEGACY_UPLOAD_DIR):
            candidate = os.path.realpath(os.path.join(directory, safe))
            if os.path.commonpath([os.path.realpath(directory), candidate]) == os.path.realpath(directory) and os.path.isfile(candidate):
                try:
                    os.remove(candidate)
                    return True
                except OSError:
                    return False
        return False

    @staticmethod
    def sign_filename(filename):
        secret = Config.SECRET_KEY.encode() if isinstance(Config.SECRET_KEY, str) else Config.SECRET_KEY
        return hmac.new(secret, filename.encode(), hashlib.sha256).hexdigest()[:16]

    @classmethod
    def verify_signature(cls, filename, sig):
        return hmac.compare_digest(cls.sign_filename(filename), sig)

    @classmethod
    def save_file(cls, file_storage):
        if not file_storage or not file_storage.filename:
            return None

        raw_name = file_storage.filename
        ext = raw_name.rsplit('.', 1)[1].lower() if '.' in raw_name else ''
        if not ext or ext not in ALLOWED_EXTENSIONS:
            return None

        file_storage.seek(0, 2)
        size = file_storage.tell()
        file_storage.seek(0)

        if size > MAX_FILE_SIZE:
            return None

        safe_name = f"{uuid.uuid4().hex}.{ext}"
        os.makedirs(cls.UPLOAD_DIR, exist_ok=True)
        file_path = os.path.join(cls.UPLOAD_DIR, safe_name)
        file_storage.save(file_path)

        display_name = secure_filename(raw_name) or f"file.{ext}"
        mime = 'application/octet-stream' if ext in MODEL_EXTENSIONS else file_storage.content_type or 'application/octet-stream'
        sig = cls.sign_filename(safe_name)

        return {
            "url": f"/api/files/{safe_name}?sig={sig}",
            "name": display_name,
            "type": mime,
            "size": size,
            "is_image": ext in IMAGE_EXTENSIONS,
            "is_video": ext in VIDEO_EXTENSIONS,
            "is_audio": ext in AUDIO_EXTENSIONS
        }


class ChatService:
    def __init__(self):
        self.crypto = EncryptionService()

    def get_user_chats(self, user_id, limit=25, offset=0):
        from sqlalchemy.orm import joinedload
        from sqlalchemy import func, and_, desc

        last_msg_sub = db.session.query(
            Message.chat_id,
            func.max(Message.id).label('max_id'),
            func.max(Message.timestamp).label('last_ts')
        ).join(ChatParticipant, and_(
            ChatParticipant.chat_id == Message.chat_id,
            ChatParticipant.user_id == user_id
        )).filter(Message.id > func.coalesce(ChatParticipant.history_after_id,0)).group_by(Message.chat_id).subquery()

        no_msg_parts = (ChatParticipant.query
                        .filter_by(user_id=user_id)
                        .options(joinedload(ChatParticipant.chat))
                        .all())
        chats_with_no_msg = {p.chat_id: p for p in no_msg_parts}

        sorted_ids_q = (db.session.query(ChatParticipant.chat_id)
                        .filter_by(user_id=user_id)
                        .outerjoin(last_msg_sub, last_msg_sub.c.chat_id == ChatParticipant.chat_id)
                        .filter(or_(ChatParticipant.history_hidden.is_not(True), last_msg_sub.c.max_id.isnot(None)))
                        .order_by(desc(last_msg_sub.c.last_ts))
                        .limit(limit).offset(offset)
                        .all())
        paged_chat_ids = [r.chat_id for r in sorted_ids_q]

        if not paged_chat_ids:
            return {"items": {}, "has_more": False}

        my_parts = (ChatParticipant.query
                    .filter(ChatParticipant.user_id == user_id,
                            ChatParticipant.chat_id.in_(paged_chat_ids))
                    .options(joinedload(ChatParticipant.chat))
                    .all())
        my_part_map = {p.chat_id: p for p in my_parts}
        chat_map = {p.chat_id: p.chat for p in my_parts}

        personal_ids = [cid for cid, c in chat_map.items() if c.personal]
        partner_part_map = {}
        if personal_ids:
            for p in (ChatParticipant.query
                      .filter(ChatParticipant.chat_id.in_(personal_ids),
                              ChatParticipant.user_id != user_id)
                      .options(joinedload(ChatParticipant.user))
                      .all()):
                partner_part_map[p.chat_id] = p

        last_msgs_sub2 = db.session.query(
            Message.chat_id,
            func.max(Message.id).label('max_id')
        ).filter(Message.chat_id.in_(paged_chat_ids), Message.msg_type != 'bot_callback').group_by(Message.chat_id).subquery()

        last_messages = Message.query.join(
            last_msgs_sub2,
            and_(Message.chat_id == last_msgs_sub2.c.chat_id, Message.id == last_msgs_sub2.c.max_id)
        ).all()
        last_msg_map = {m.chat_id: m for m in last_messages}

        sender_ids = {m.user_id for m in last_messages if not m.is_deleted and not m.file_name}
        sender_map = {}
        if sender_ids:
            for u in User.query.filter(User.id.in_(sender_ids)).with_entities(User.id, User.login, User.fio).all():
                sender_map[u.id] = (u.fio or u.login).strip().split(' ', 1)[0]

        unread_map = dict(db.session.query(Message.chat_id, func.count(Message.id)).filter(
            Message.chat_id.in_(paged_chat_ids),
            Message.msg_type != 'bot_callback',
            Message.is_read == False,
            Message.user_id != user_id
        ).group_by(Message.chat_id).all())

        now = datetime.utcnow()
        chats_data = {}

        for chat_id_key in paged_chat_ids:
            chat = chat_map.get(chat_id_key)
            if not chat:
                continue
            my_part = my_part_map.get(chat_id_key)
            last_msg = last_msg_map.get(chat_id_key)
            if last_msg and my_part and last_msg.id <= (my_part.history_after_id or 0):
                last_msg = None

            if last_msg and last_msg.is_deleted:
                msg_preview = "Сообщение удалено"
            elif last_msg and last_msg.file_name:
                msg_preview = f"📎 {last_msg.file_name}"
            elif last_msg:
                try:
                    preview_text = html.unescape(self.crypto.decrypt_for_user(
                        last_msg.content, db.session.get(User, user_id).private_key,
                        last_msg.user_id != user_id
                    ))
                except Exception:
                    preview_text = "Сообщение недоступно"
                if preview_text.startswith(("__CALL_INVITE__", "__CALL_INVOKE__")):
                    preview_text = "Видеозвонок"
                elif preview_text.startswith("__CHATLINK__"):
                    preview_text = "Приглашение в чат"
                msg_preview = preview_text or "Вложение"
            else:
                msg_preview = "Нет сообщений"

            if last_msg and not chat.personal and chat.chat_type != 'channel' and not last_msg.is_deleted:
                first_name = sender_map.get(last_msg.user_id)
                if first_name:
                    msg_preview = f"{first_name}: {msg_preview}"

            unread_count = unread_map.get(chat_id_key, 0) if not my_part or not my_part.history_after_id else Message.query.filter(
                Message.chat_id == chat_id_key, Message.user_id != user_id, Message.is_read.is_(False),
                Message.id > my_part.history_after_id, Message.msg_type != "bot_callback").count()
            last_status = None
            if last_msg and last_msg.user_id == user_id:
                last_status = bool(getattr(last_msg, 'is_read', False))

            is_blocked = my_part.blocked if my_part else False

            if chat.personal:
                pp = partner_part_map.get(chat_id_key)
                if not pp:
                    continue
                pu = pp.user
                is_online = bool(pu.show_last_seen is not False and pu.last_seen and (now - pu.last_seen).total_seconds() < 120)
                is_typing = bool(pp.last_typing and (now - pp.last_typing).total_seconds() < 6)
                chats_data[str(chat_id_key)] = {
                    "name": pu.fio or pu.login,
                    "avatar": pu.avatar or f"https://ui-avatars.com/api/?name={pu.login}&background=random&color=fff&rounded=true&bold=true",
                    "active": False, "last_msg": "печатает..." if is_typing else msg_preview,
                    "last_time": last_msg.timestamp.strftime("%H:%M") if last_msg else "",
                    "last_sent_at": last_msg.timestamp.isoformat() + "Z" if last_msg else None,
                    "last_status": last_status, "unread": unread_count,
                    "history_after_id": my_part.history_after_id if my_part else 0,
                    "pinned": False, "muted": False,
                    "premium": "1" if getattr(pu, 'premium', False) else "",
                    "target_user_id": pu.id, "online": is_online, "typing": is_typing, "blocked": is_blocked,
                    "last_seen": pu.last_seen.isoformat() + "Z" if pu.show_last_seen is not False and pu.last_seen else None,
                    "is_bot": bool(getattr(pu, 'is_bot', False)), "peer_blocked": bool(pp.blocked),
                    "verified": bool(pu.is_verified),
                    "bot_started": bool(my_part and my_part.bot_started)
                }
            else:
                chats_data[str(chat_id_key)] = {
                    "name": chat.name,
                    "avatar": chat.avatar or f"https://ui-avatars.com/api/?name={chat.name}&background=random&color=fff&rounded=true&bold=true",
                    "active": False, "last_msg": msg_preview,
                    "last_time": last_msg.timestamp.strftime("%H:%M") if last_msg else "",
                    "last_sent_at": last_msg.timestamp.isoformat() + "Z" if last_msg else None,
                    "last_status": last_status, "unread": unread_count,
                    "pinned": False, "muted": False, "premium": "",
                    "target_user_id": "", "typing": False, "typing_list": [],
                    "chat_type": getattr(chat, 'chat_type', 'group') or 'group',
                    "owner_id": chat.owner_id, "blocked": is_blocked, "protected": bool(chat.protected),
                    "permissions": member_rights(chat, my_part),
                    "discussion_chat_id": chat.discussion_chat_id,
                    "reactions_mode": chat.reactions_mode or "all",
                    "allowed_reactions": json.loads(chat.allowed_reactions or "[]")
                }

        total_count = ChatParticipant.query.filter_by(user_id=user_id).count()
        has_more = (offset + limit) < total_count
        return {"items": chats_data, "has_more": has_more}

    def get_recent_messages(self, user_id, chat_id, last_id=0, first_id=0, around=0):
        membership = ChatParticipant.query.filter_by(user_id=user_id, chat_id=chat_id).first()
        if not membership:
            return []

        curr_user = db.session.get(User, user_id)
        from sqlalchemy.orm import joinedload
        query = Message.query.filter_by(chat_id=chat_id).filter(Message.id > (membership.history_after_id or 0), Message.msg_type != 'bot_callback').options(joinedload(Message.author))

        if around > 0:
            before = query.filter(Message.id < around).order_by(Message.id.desc()).limit(24).all()
            after = query.filter(Message.id >= around).order_by(Message.id.asc()).limit(26).all()
            messages = before[::-1] + after
        elif first_id > 0:
            messages = query.filter(Message.id < first_id).order_by(Message.id.desc()).limit(50).all()
            messages.reverse()
        else:
            if last_id > 0:
                messages = query.filter(Message.id > last_id).order_by(Message.id.asc()).limit(50).all()
            else:
                messages = query.order_by(Message.id.desc()).limit(50).all()
                messages.reverse()

        if hasattr(Message, 'is_read'):
            unread = [msg for msg in messages if msg.user_id != user_id and not msg.is_read]
            if unread:
                for msg in unread:
                    msg.is_read = True
                db.session.commit()
                notify_chat_users(chat_id)

        result = []
        now = datetime.utcnow()
        for msg in messages:
            avatar = msg.author.avatar if getattr(msg.author, 'avatar', None) else f"https://ui-avatars.com/api/?name={msg.author.login}&background=random&color=fff&rounded=true&bold=true"
            is_online = msg.author.show_last_seen is not False and msg.author.last_seen and (now - msg.author.last_seen).total_seconds() < 120

            reply_preview = None
            if getattr(msg, 'reply_to_id', None) and msg.reply_to:
                rt = msg.reply_to
                if rt.chat_id != msg.chat_id:
                    reply_preview = None
                elif rt.is_deleted or rt.id <= (membership.history_after_id or 0):
                    reply_preview = {"id": rt.id, "login": rt.author.login, "text": "Сообщение удалено", "file_url": None, "msg_type": "text"}
                else:
                    rt_text = html.unescape(self.crypto.decrypt_for_user(rt.content, curr_user.private_key, (rt.user_id != user_id)))
                    reply_preview = {"id": rt.id, "login": rt.author.login, "text": rt_text[:80], "file_url": rt.file_url, "msg_type": getattr(rt, 'msg_type', 'text') or 'text'}

            if msg.is_deleted:
                result.append({
                    "id": msg.id, "user_id": msg.user_id, "chat_id": msg.chat_id, "login": msg.author.login, "author_name": msg.author.fio or msg.author.login, "avatar": avatar,
                    "content": "", "timestamp": msg.timestamp.strftime("%H:%M"), "sent_at": msg.timestamp.isoformat() + "Z",
                    "is_read": getattr(msg, 'is_read', False), "is_edited": False, "is_deleted": True,
                    "file_url": None, "file_name": None, "file_type": None, "file_size": None,
                    "online": is_online, "reply": None, "msg_type": "text", "reply_markup": None
                })
            else:
                result.append({
                    "id": msg.id, "user_id": msg.user_id, "chat_id": msg.chat_id, "login": msg.author.login, "author_name": msg.author.fio or msg.author.login, "avatar": avatar,
                    "content": html.unescape(self.crypto.decrypt_for_user(msg.content, curr_user.private_key, (msg.user_id != user_id))),
                    "timestamp": msg.timestamp.strftime("%H:%M"), "sent_at": msg.timestamp.isoformat() + "Z",
                    "is_read": getattr(msg, 'is_read', False), "is_edited": msg.is_edited or False, "is_deleted": False,
                    "file_url": msg.file_url, "file_name": msg.file_name, "file_type": msg.file_type, "file_size": msg.file_size,
                    "online": is_online, "reply": reply_preview, "msg_type": getattr(msg, 'msg_type', 'text') or 'text',
                    "reply_markup": json.loads(msg.reply_markup) if getattr(msg, 'reply_markup', None) else None
                })
        return result

    def post_message(self, user_id, chat_id, content, file_data=None, reply_to_id=None, msg_type='text', reply_markup=None, allow_system=False, allow_bot_callback=False):
        if not chat_id: return {"error": "Empty"}
        if not content and not file_data: return {"error": "Empty"}
        try:
            chat_id = int(chat_id)
        except (TypeError, ValueError):
            return {"error": "Invalid chat"}
        if not isinstance(msg_type, str) or msg_type not in ALLOWED_MSG_TYPES:
            return {"error": "Invalid message type"}
        if msg_type == "bot_callback" and not allow_bot_callback:
            return {"error": "Denied"}

        sender_user = db.session.get(User, user_id)
        if not sender_user:
            return {"error": "Denied"}
        if user_is_banned(sender_user):
            return {"error": "Вы заблокированы"}
        if sender_user.is_banned and sender_user.ban_expires and sender_user.ban_expires < datetime.utcnow():
            sender_user.is_banned = False
            sender_user.ban_reason = None
            sender_user.ban_expires = None
            db.session.commit()

        content_str = str(content).strip() if content else ""
        if file_data:
            content_str = content_str or file_data.get("name", "файл")
        if len(content_str) > MAX_MESSAGE_LENGTH:
            return {"error": "Слишком длинное сообщение"}
        if not allow_system and msg_type != "bot_callback":
            if content_str.startswith(FORBIDDEN_SYSTEM_PREFIXES):
                return {"error": "Denied"}
            if content_str.startswith("__CHATLINK__") and not re.fullmatch(r"__CHATLINK__\d+", content_str):
                return {"error": "Denied"}

        reply_to_obj = None
        if reply_to_id not in (None, ""):
            try:
                reply_to_id = int(reply_to_id)
            except (TypeError, ValueError):
                return {"error": "Сообщение для ответа не найдено"}
            reply_to_obj = db.session.get(Message, reply_to_id)
            if not reply_to_obj or reply_to_obj.chat_id != chat_id or reply_to_obj.is_deleted:
                return {"error": "Сообщение для ответа не найдено"}
        else:
            reply_to_id = None

        if reply_markup is not None and not validate_reply_markup(reply_markup):
            return {"error": "Invalid reply_markup"}
        reply_markup_json = json.dumps(reply_markup, ensure_ascii=False) if reply_markup else None

        limiter = callback_flood_control if msg_type == "bot_callback" else flood_control
        if not limiter.check(user_id):
            return {"error": "Слишком быстро. Подождите немного."}

        from models.server import Settings
        settings = Settings.query.first()
        if settings and settings.premium_only_messaging:
            if not getattr(sender_user, 'premium', False):
                return {"error": "premium_required"}

        participant = ChatParticipant.query.filter_by(user_id=user_id, chat_id=chat_id).first()
        if not participant:
            return {"error": "Denied"}

        if participant.blocked:
            return {"error": "blocked"}

        chat = db.session.get(Chat, chat_id)
        if chat and chat.personal:
            other_participant = next((p for p in chat.participants if p.user_id != user_id), None)
            if other_participant:
                if other_participant.blocked:
                    return {"error": "Снимите блокировку, чтобы снова писать."}
                recipient = db.session.get(User, other_participant.user_id)
                if recipient and getattr(recipient, 'premium_only_inbox', False):
                    if not getattr(sender_user, 'premium', False):
                        return {"error": "premium_required"}
        if chat and chat.chat_type == 'channel' and 'post' not in member_rights(chat, participant):
            return {"error": "Только администраторы канала могут отправлять сообщения"}

        parts = ChatParticipant.query.filter_by(chat_id=chat_id).all()
        pub_pems = [p.user.public_key for p in parts if p.user and p.user.public_key]
        if not pub_pems:
            return {"error": "Denied"}

        chunks = [content_str[i:i + 2048] for i in range(0, len(content_str), 2048)]

        message_ids = []
        for idx, chunk in enumerate(chunks):
            safe_chunk = escape(chunk)
            encrypted = self.crypto.encrypt_for_multiple(safe_chunk, pub_pems)
            new_msg = Message(user_id=user_id, chat_id=chat_id, content=encrypted)
            new_msg.msg_type = msg_type or 'text'
            if idx == 0 and reply_markup_json:
                new_msg.reply_markup = reply_markup_json
            if reply_to_id and idx == 0:
                new_msg.reply_to_id = reply_to_id
            if idx == 0 and file_data:
                new_msg.file_url = file_data.get("url")
                new_msg.file_name = file_data.get("name")
                new_msg.file_type = file_data.get("type")
                new_msg.file_size = file_data.get("size")
            db.session.add(new_msg)
            db.session.flush()
            message_ids.append(new_msg.id)

        db.session.commit()
        if msg_type == "bot_callback":
            for part in parts:
                if part.user and part.user.is_bot and part.user_id != user_id:
                    notify_user(part.user_id)
        else:
            notify_chat_users(chat_id)
        return {"success": True, "ids": message_ids}

    def edit_message(self, user_id, message_id, new_content, *, markup=None, replace_markup=False):
        msg = db.session.get(Message, message_id)
        if not msg:
            return {"error": "Not found"}
        if msg.user_id != user_id:
            return {"error": "Denied"}
        participant = ChatParticipant.query.filter_by(user_id=user_id, chat_id=msg.chat_id).first()
        if not participant:
            return {"error": "Denied"}
        if participant.blocked:
            return {"error": "blocked"}
        if msg.is_deleted:
            return {"error": "Deleted"}
        if not isinstance(new_content, str):
            new_content = str(new_content) if new_content is not None else ""
        new_content = new_content.strip()
        if not new_content:
            return {"error": "Empty"}
        if len(new_content) > MAX_MESSAGE_LENGTH:
            return {"error": "Слишком длинное сообщение"}
        if new_content.startswith((*SYSTEM_PREFIXES, *FORBIDDEN_SYSTEM_PREFIXES)):
            return {"error": "Denied"}
        if replace_markup and markup is not None and not validate_reply_markup(markup):
            return {"error": "Invalid reply_markup"}

        decrypted = self.crypto.decrypt_for_user(msg.content, db.session.get(User, user_id).private_key, False)
        for prefix in (*SYSTEM_PREFIXES, *FORBIDDEN_SYSTEM_PREFIXES):
            if decrypted.startswith(prefix):
                return {"error": "Denied"}

        parts = ChatParticipant.query.filter_by(chat_id=msg.chat_id).all()
        pub_pems = [p.user.public_key for p in parts if p.user and p.user.public_key]
        if not pub_pems:
            return {"error": "Denied"}

        safe_content = escape(new_content)
        encrypted = self.crypto.encrypt_for_multiple(safe_content, pub_pems)
        msg.content = encrypted
        msg.is_edited = True
        if replace_markup:
            msg.reply_markup = json.dumps(markup, ensure_ascii=False) if markup else None
        db.session.commit()
        notify_chat_users(msg.chat_id)
        return {"success": True}

    def delete_message(self, user_id, message_id):
        msg = db.session.get(Message, message_id)
        if not msg:
            return {"error": "Not found"}

        chat = db.session.get(Chat, msg.chat_id)
        participant = ChatParticipant.query.filter_by(user_id=user_id, chat_id=msg.chat_id).first()
        if not participant:
            return {"error": "Denied"}
        if participant.blocked:
            return {"error": "blocked"}

        is_own = msg.user_id == user_id
        is_personal = chat.personal if chat else False
        is_owner = chat and not chat.personal and "moderate" in member_rights(chat, participant)

        if not is_own and not is_personal and not is_owner:
            return {"error": "Denied"}

        if msg.file_url:
            match = re.search(r'/api/files/([0-9a-f]{32}\.[a-z0-9]{1,10})(?:\?|$)', msg.file_url)
            if match:
                FileService.delete_file(match.group(1))

        msg.is_deleted = True
        msg.file_url = None
        msg.file_name = None
        msg.file_type = None
        msg.file_size = None
        db.session.commit()
        notify_chat_users(msg.chat_id)
        return {"success": True}

    def search_users(self, query, current_user_id):
        from sqlalchemy import case
        users = db.session.query(User, PublicHandle.name).outerjoin(
            PublicHandle, (PublicHandle.kind == "user") & (PublicHandle.owner_id == User.id)
        ).filter(User.id != current_user_id)
        if query:
            handle = query.lstrip("@").lower()
            if not handle:
                return []
            matches = [PublicHandle.name.icontains(handle, autoescape=True), User.login.icontains(handle, autoescape=True)]
            aliases = db.session.query(PublicHandle.owner_id).filter(
                PublicHandle.kind.in_(("user_alias", "collectible")), PublicHandle.name.icontains(handle, autoescape=True)
            )
            matches.append(User.id.in_(aliases))
            if not query.startswith("@"):
                matches.append(User.fio.icontains(query, autoescape=True))
            users = users.filter(or_(*matches)).order_by(case((PublicHandle.name == handle, 0), else_=1))
        else:
            personal_chat_ids = db.session.query(ChatParticipant.chat_id).join(Chat).filter(
                ChatParticipant.user_id == current_user_id, Chat.personal.is_(True)
            )
            contacts = db.session.query(ChatParticipant.user_id).filter(ChatParticipant.chat_id.in_(personal_chat_ids))
            users = users.filter(User.id.in_(contacts))
        return [{"id": u.id, "login": u.login, "handle": handle or u.login, "fio": u.fio, "avatar": u.avatar, "verified": bool(u.is_verified)}
                for u, handle in users.order_by(User.fio).limit(40).all()]

    def get_or_create_personal_chat(self, user1_id, user2_id):
        try:
            user1_id, user2_id = int(user1_id), int(user2_id)
        except (TypeError, ValueError):
            return {"error": "Invalid user"}
        if user1_id == user2_id or not db.session.get(User, user1_id) or not db.session.get(User, user2_id):
            return {"error": "Invalid user"}
        c1 = [p.chat_id for p in ChatParticipant.query.filter_by(user_id=user1_id).all()]
        c2 = [p.chat_id for p in ChatParticipant.query.filter_by(user_id=user2_id).all()]
        common = set(c1).intersection(c2)

        for cid in common:
            chat = Chat.query.get(cid)
            if chat and chat.personal:
                member = ChatParticipant.query.filter_by(chat_id=cid, user_id=user1_id).first()
                if member.history_hidden:
                    member.history_hidden = False
                    db.session.commit()
                    notify_user(user1_id)
                return {"chat_id": cid, "is_new": False}

        new_chat = Chat(personal=True)
        db.session.add(new_chat)
        db.session.commit()

        for uid in [user1_id, user2_id]:
            u = db.session.get(User, uid)
            if not u.public_key:
                u.private_key, u.public_key = self.crypto.generate_keys()

        db.session.add_all([ChatParticipant(user_id=user1_id, chat_id=new_chat.id),
                            ChatParticipant(user_id=user2_id, chat_id=new_chat.id)])
        db.session.commit()
        return {"chat_id": new_chat.id, "is_new": True}

    def create_group_chat(self, owner_id, name, participant_ids, chat_type='group', description=''):
        if not name:
            return {"error": "Invalid data"}

        new_chat = Chat(personal=False, name=name, owner_id=owner_id,
                        chat_type=chat_type if chat_type in ('group', 'channel') else 'group',
                        description=description, visibility="private",
                        invite_token=token_urlsafe(24))
        db.session.add(new_chat)
        db.session.flush()

        db.session.add(ChatParticipant(user_id=owner_id, chat_id=new_chat.id, role="owner"))

        if participant_ids:
            for (uid,) in db.session.query(User.id).filter(User.id.in_(set(participant_ids))):
                if uid != owner_id:
                    db.session.add(ChatParticipant(user_id=uid, chat_id=new_chat.id, role="member"))

        db.session.commit()
        notify_chat_users(new_chat.id)
        return {"chat_id": new_chat.id, "success": True}

    def invite_to_chat(self, chat_id, inviter_id, participant_ids):
        try:
            chat_id = int(chat_id)
        except (TypeError, ValueError):
            return {"error": "Invalid chat"}
        chat = db.session.get(Chat, chat_id)
        if not chat or chat.personal:
            return {"error": "Invalid chat"}
        if not isinstance(participant_ids, list) or len(participant_ids) > MAX_INVITE_PARTICIPANTS:
            return {"error": "Некорректный список участников"}
        clean_ids = []
        for uid in participant_ids:
            if type(uid) is not int or uid <= 0:
                return {"error": "Некорректный список участников"}
            if uid != inviter_id and uid not in clean_ids:
                clean_ids.append(uid)

        inviter_p = ChatParticipant.query.filter_by(user_id=inviter_id, chat_id=chat_id).first()
        if not inviter_p or "invite" not in member_rights(chat, inviter_p):
            return {"error": "Denied"}

        users = {u.id: u for u in User.query.filter(User.id.in_(clean_ids)).all()} if clean_ids else {}
        if clean_ids and not users:
            return {"error": "Участники не найдены"}
        cutoff = db.session.query(func.coalesce(func.max(Message.id), 0)).filter(Message.chat_id == chat_id).scalar() or 0
        private_group = chat.chat_type != "channel" and (chat.visibility or "public") != "public"
        added_count = 0
        for uid in clean_ids:
            user = users.get(uid)
            if not user:
                continue
            existing = ChatParticipant.query.filter_by(user_id=uid, chat_id=chat_id).first()
            if not existing:
                new_participant = ChatParticipant(user_id=uid, chat_id=chat_id, role="member")
                if getattr(user, 'is_bot', False) or private_group:
                    new_participant.history_after_id = cutoff
                db.session.add(new_participant)
                added_count += 1

        db.session.commit()
        if added_count:
            notify_chat_users(chat_id)
        return {"success": True, "added": added_count}

    def get_chat_info(self, chat_id):
        chat = db.session.get(Chat, chat_id)
        if not chat:
            return {"error": "Not found"}

        participants = []
        for p in chat.participants:
            user = p.user
            if not user:
                continue
            avatar = user.avatar if getattr(user, 'avatar',
                                            None) else f"https://ui-avatars.com/api/?name={user.login}&background=random&color=fff&rounded=true&bold=true"
            participants.append({
                "id": user.id,
                "login": user.login,
                "name": user.fio or user.login,
                "avatar": avatar,
                "role": p.role,
                "permissions": member_rights(chat, p),
                "blocked": p.blocked
            })

        return {
            "participants": participants,
            "is_personal": chat.personal,
            "owner_id": chat.owner_id,
            "chat_type": getattr(chat, 'chat_type', 'group') or 'group',
            "success": True
        }

    def _can_block_in_chat(self, chat, requester_id):
        if chat.personal:
            return ChatParticipant.query.filter_by(user_id=requester_id, chat_id=chat.id).first() is not None
        return has_right(chat, requester_id, "moderate")

    def block_user(self, chat_id, requester_id, target_user_id):
        chat = db.session.get(Chat, chat_id)
        if not chat:
            return {"error": "Not found"}
        if target_user_id == requester_id or (not chat.personal and target_user_id == chat.owner_id):
            return {"error": "Denied"}
        if not self._can_block_in_chat(chat, requester_id):
            return {"error": "Denied"}
        requester_part = ChatParticipant.query.filter_by(user_id=requester_id, chat_id=chat_id).first()
        if not requester_part:
            return {"error": "Denied"}
        participant = ChatParticipant.query.filter_by(user_id=target_user_id, chat_id=chat_id).first()
        if not participant:
            return {"error": "Not found"}
        participant.blocked = True
        db.session.commit()
        notify_chat_users(chat_id)
        return {"success": True}

    def unblock_user(self, chat_id, requester_id, target_user_id):
        chat = db.session.get(Chat, chat_id)
        if not chat:
            return {"error": "Not found"}
        if not self._can_block_in_chat(chat, requester_id):
            return {"error": "Denied"}
        participant = ChatParticipant.query.filter_by(user_id=target_user_id, chat_id=chat_id).first()
        if not participant:
            return {"error": "Not found"}
        participant.blocked = False
        db.session.commit()
        notify_chat_users(chat_id)
        return {"success": True}

    def delete_chat(self, chat_id, user_id, for_both=False):
        chat = db.session.get(Chat, chat_id)
        if not chat:
            return {"error": "Чат не найден"}
        membership = ChatParticipant.query.filter_by(chat_id=chat_id, user_id=user_id).first()
        if not membership or (not chat.personal and chat.owner_id != user_id):
            return {"error": "Недостаточно прав"}
        if chat.personal and not for_both:
            from sqlalchemy import func
            cutoff = db.session.query(func.max(Message.id)).filter(Message.chat_id == chat_id).scalar() or 0
            membership.history_after_id = max(membership.history_after_id or 0, cutoff)
            membership.history_hidden = True
            db.session.commit()
            notify_user(user_id)
            return {"success": True}
        recipients = [item.user_id for item in chat.participants]
        for kind in CHAT_HANDLE_KINDS:
            reserve_handle(kind, chat.id, None)
        db.session.delete(chat)
        db.session.commit()
        for recipient in recipients:
            notify_user(recipient)
        return {"success": True}

    def join_chat(self, chat_id, user_id):
        chat = db.session.get(Chat, chat_id)
        if not chat or chat.personal:
            return {"error": "Invalid chat"}

        existing = ChatParticipant.query.filter_by(user_id=user_id, chat_id=chat_id).first()
        if not existing:
            db.session.add(ChatParticipant(user_id=user_id, chat_id=chat_id, role="member"))
            db.session.commit()
            notify_chat_users(chat_id)

        return {"success": True}


class AgoraService:
    def __init__(self):
        self.app_id = Config.AGORA_APP_ID
        self.primary_cert = Config.AGORA_APP_CERTIFICATE
        self.secondary_cert = Config.SECONDARY_CERTIFICATE

    def generate_rtc_token(self, channel_name, user_id, role=1, use_secondary=False):
        expiration_time_in_seconds = 3600
        current_timestamp = int(time.time())
        privilege_expired_ts = current_timestamp + expiration_time_in_seconds

        cert = self.secondary_cert if use_secondary else self.primary_cert

        token = RtcTokenBuilder.buildTokenWithUid(
            self.app_id,
            cert,
            channel_name,
            user_id,
            role,
            privilege_expired_ts
        )
        return token
