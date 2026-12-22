import time
import json
import base64
import re
from pathlib import Path
from datetime import datetime

from flask import jsonify, request
from sqlalchemy import or_, func

from models import Chat, ChatParticipant, Message, User, db
from chat.events import current_revision, notify_chat_users, wait_for_revision
from models.public_handle import PublicHandle


def _callback_data_matches(message, data):
    if not getattr(message, "reply_markup", None):
        return False
    try:
        markup = json.loads(message.reply_markup)
    except (TypeError, ValueError):
        return False
    if not isinstance(markup, dict):
        return False
    rows = markup.get("inline_keyboard")
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, list):
            continue
        for button in row:
            if isinstance(button, dict) and button.get("callback_data") is not None and str(button.get("callback_data")) == data:
                return True
    return False


def _json_message(message, viewer_private_key, depth=0):
    from chat.services import ChatService
    text = ""
    if not message.is_deleted and message.content and viewer_private_key:
        text = ChatService().crypto.decrypt_for_user(message.content, viewer_private_key, False)
    reply_to_message = None
    if depth < 5 and getattr(message, "reply_to_id", None) and message.reply_to and message.reply_to.chat_id == message.chat_id:
        reply_to_message = _json_message(message.reply_to, viewer_private_key, depth + 1)
    reply_markup = None
    if getattr(message, "reply_markup", None):
        try:
            reply_markup = json.loads(message.reply_markup)
        except (TypeError, ValueError):
            reply_markup = None
    return {
        "message_id": message.id,
        "date": int((message.timestamp or datetime.utcnow()).timestamp()),
        "chat": {"id": message.chat_id, "type": "private" if message.chat.personal else message.chat.chat_type or "group", "title": message.chat.name or ""},
        "from": {"id": message.user_id, "is_bot": bool(getattr(message.author, "is_bot", False)), "username": message.author.login, "first_name": message.author.fio},
        "text": text,
        "edit_date": int(message.timestamp.timestamp()) if message.is_edited and message.timestamp else None,
        "reply_to_message": reply_to_message,
        "reply_markup": reply_markup,
        "file_name": message.file_name if not message.is_deleted else None,
    }


class TornBotAPI:
    """Telegram Bot API shaped interface backed by Tornado chats."""

    @staticmethod
    def handle(token, method, data):
        from chat.services import ChatService, validate_reply_markup

        bot = BotToken.query.filter_by(token=token, active=True).first()
        if not bot:
            return {"ok": False, "error_code": 401, "description": "Unauthorized"}, 401
        owner = db.session.get(User, bot.user_id)
        if not owner:
            return {"ok": False, "error_code": 401, "description": "Unauthorized"}, 401
        if method == "getMe":
            return {"ok": True, "result": {"id": owner.id, "is_bot": True, "first_name": owner.fio, "username": owner.login}}
        if method == "getPrintAttachment" and owner.login == "bot_print_queue":
            from chat.services import FileService, MAX_FILE_SIZE, MODEL_EXTENSIONS
            message = db.session.get(Message, int(data.get("message_id", 0) or 0))
            member = ChatParticipant.query.filter_by(chat_id=message.chat_id, user_id=owner.id, blocked=False).first() if message else None
            if not member or not message.chat.personal or message.is_deleted or message.user_id == owner.id:
                return {"ok": False, "description": "Файл не найден."}, 404
            match = re.fullmatch(r"/api/files/([a-f0-9]{32}\.[a-z0-9]{1,10})\?sig=([a-f0-9]+)", message.file_url or "")
            if not match or not FileService.verify_signature(*match.groups()):
                return {"ok": False, "description": "Файл недоступен."}, 404
            resolved = FileService.resolve_path(match[1])
            if not resolved or Path(resolved).suffix[1:] not in MODEL_EXTENSIONS or Path(resolved).stat().st_size > MAX_FILE_SIZE:
                return {"ok": False, "description": "Файл модели недоступен или превышает 50 МБ."}, 400
            return {"ok": True, "result": {"name": message.file_name, "data": base64.b64encode(Path(resolved).read_bytes()).decode("ascii")}}
        if method in ("getUser", "getChatMember"):
            chat_id = int(data.get("chat_id", 0) or 0)
            user_id = int(data.get("user_id", 0) or 0)
            if method == "getUser":
                shared_chat_ids = [row.chat_id for row in ChatParticipant.query.filter_by(user_id=owner.id, blocked=False).all()]
                member = ChatParticipant.query.filter(ChatParticipant.user_id == user_id, ChatParticipant.chat_id.in_(shared_chat_ids)).first()
            else:
                if not ChatParticipant.query.filter_by(user_id=owner.id, chat_id=chat_id, blocked=False).first():
                    return {"ok": False, "error_code": 400, "description": "bot is not a member of this chat"}, 400
                member = ChatParticipant.query.filter_by(user_id=user_id, chat_id=chat_id).first()
            if not member:
                return {"ok": False, "error_code": 400, "description": "user not found in bot chats"}, 400
            user = member.user
            handle = PublicHandle.query.filter_by(kind="user", owner_id=user.id).first()
            result = {"id": user.id, "is_bot": bool(user.is_bot), "first_name": user.fio, "username": user.login,
                      "group": user.group_id or "", "handle": handle.name if handle else user.login}
            if method == "getChatMember":
                result = {"user": result, "status": member.role or "member", "is_blocked": bool(member.blocked)}
            return {"ok": True, "result": result}
        if method in ("getMyName", "setMyName", "getMyDescription", "setMyDescription", "setMyProfilePhoto"):
            if method == "getMyName":
                return {"ok": True, "result": {"name": owner.fio}}
            if method == "setMyName":
                name = str(data.get("name", "")).strip()
                if not name or len(name) > 150:
                    return {"ok": False, "error_code": 400, "description": "name must contain 1–150 characters"}, 400
                owner.fio = name
            elif method == "getMyDescription":
                return {"ok": True, "result": {"description": owner.bio or ""}}
            elif method == "setMyDescription":
                description = str(data.get("description", ""))
                if len(description) > 200:
                    return {"ok": False, "error_code": 400, "description": "description is too long"}, 400
                owner.bio = description
            else:
                photo_url = str(data.get("photo_url", "")).strip()
                if not photo_url or len(photo_url) > 500 or any(c in photo_url for c in '"\'<>\\ \t\r\n') or not (photo_url.startswith("https://") or (photo_url.startswith("/static/") and ".." not in photo_url)):
                    return {"ok": False, "error_code": 400, "description": "photo_url must be HTTPS or a /static/ path"}, 400
                owner.avatar = photo_url
            db.session.commit()
            return {"ok": True, "result": True}
        if method == "getUpdates":
            try:
                offset = int(data.get("offset", 0) or 0)
                timeout = max(0, min(int(data.get("timeout", 0) or 0), 25))
                limit = max(1, min(int(data.get("limit", 100) or 100), 100))
            except (TypeError, ValueError):
                return {"ok": False, "error_code": 400, "description": "invalid getUpdates parameters"}, 400
            deadline = time.monotonic() + timeout
            owner_id = owner.id
            revision = current_revision(owner_id)
            while True:
                q = (Message.query
                     .join(ChatParticipant, ChatParticipant.chat_id == Message.chat_id)
                     .join(Chat, Chat.id == Message.chat_id)
                     .filter(ChatParticipant.user_id == owner_id, ChatParticipant.blocked.is_(False),
                             Message.user_id != owner_id, Message.id > func.coalesce(ChatParticipant.history_after_id, 0),
                             Message.is_deleted.is_(False))
                     .order_by(Message.id).limit(limit))
                rows = q.all()
                if rows or time.monotonic() >= deadline:
                    updates = []
                    for row in rows:
                        if row.msg_type == "bot_callback":
                            reply = row.reply_to
                            callback_text = ChatService().crypto.decrypt_for_user(row.content, owner.private_key, False)
                            if (not reply or reply.chat_id != row.chat_id or reply.user_id != owner_id or
                                    reply.is_deleted or not _callback_data_matches(reply, callback_text)):
                                updates.append({"update_id": row.id})
                                continue
                            updates.append({"update_id": row.id, "callback_query": {
                                "id": str(row.id),
                                "from": {"id": row.author.id, "is_bot": False, "username": row.author.login, "first_name": row.author.fio},
                                "message": _json_message(reply, owner.private_key),
                                "data": callback_text,
                            }})
                        else:
                            updates.append({"update_id": row.id, "message": _json_message(row, owner.private_key)})
                    return {"ok": True, "result": updates}
                db.session.rollback()
                revision = wait_for_revision(owner_id, revision, timeout=max(0, deadline - time.monotonic()))
        try:
            chat_id = int(data.get("chat_id", 0) or 0)
            message_id = int(data.get("message_id", 0) or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error_code": 400, "description": "invalid chat_id or message_id"}, 400
        participant = ChatParticipant.query.filter_by(chat_id=chat_id, user_id=owner.id).first()
        if method == "sendMessage":
            if not participant:
                return {"ok": False, "error_code": 400, "description": "bot is not a member of this chat"}, 400
            text = data.get("text", "")
            if not isinstance(text, str) or not text:
                return {"ok": False, "error_code": 400, "description": "text is required"}, 400
            if len(text) > 10000:
                return {"ok": False, "error_code": 400, "description": "text is too long"}, 400
            reply_markup = data.get("reply_markup")
            if reply_markup is not None and not validate_reply_markup(reply_markup):
                return {"ok": False, "error_code": 400, "description": "reply_markup is invalid"}, 400
            sent = ChatService().post_message(owner.id, chat_id, text, reply_to_id=data.get("reply_to_message_id"), reply_markup=reply_markup)
            if "error" in sent:
                return {"ok": False, "error_code": 400, "description": str(sent["error"])}, 400
            msg = db.session.get(Message, sent["ids"][0])
            return {"ok": True, "result": _json_message(msg, owner.private_key)}
        msg = db.session.get(Message, message_id)
        if method in ("editMessageText", "editMessageCaption"):
            markup = data.get("reply_markup")
            if markup is not None and not validate_reply_markup(markup):
                return {"ok": False, "error_code": 400, "description": "reply_markup is invalid"}, 400
            if not msg or msg.chat_id != chat_id:
                return {"ok": False, "error_code": 400, "description": "message not found"}, 400
            result = ChatService().edit_message(owner.id, message_id, data.get("text", data.get("caption", "")),
                                                markup=markup, replace_markup="reply_markup" in data)
            if "success" not in result:
                return {"ok": False, "error_code": 400, "description": str(result.get("error", "edit failed"))}, 400
            return {"ok": True, "result": _json_message(msg, owner.private_key)}
        if method == "editMessageReplyMarkup":
            if not participant:
                return {"ok": False, "error_code": 400, "description": "bot is not a member of this chat"}, 400
            if not msg or msg.is_deleted or msg.chat_id != chat_id:
                return {"ok": False, "error_code": 400, "description": "message not found"}, 400
            if msg.user_id != owner.id:
                return {"ok": False, "error_code": 400, "description": "bots can only edit their own messages"}, 400
            markup = data.get("reply_markup")
            if markup is not None and not validate_reply_markup(markup):
                return {"ok": False, "error_code": 400, "description": "reply_markup is invalid"}, 400
            msg.reply_markup = json.dumps(markup, ensure_ascii=False) if markup else None
            msg.is_edited = True
            db.session.commit()
            notify_chat_users(chat_id)
            return {"ok": True, "result": _json_message(msg, owner.private_key)}
        if method == "deleteMessage":
            if not msg or msg.chat_id != chat_id:
                return {"ok": False, "error_code": 400, "description": "message not found"}, 400
            result = ChatService().delete_message(owner.id, message_id)
            return ({"ok": True, "result": True} if "success" in result else {"ok": False, "error_code": 400, "description": result.get("error", "delete failed")}, 200 if "success" in result else 400)
        if method == "getChat":
            chat = db.session.get(Chat, chat_id)
            if not chat or not participant:
                return {"ok": False, "error_code": 400, "description": "chat not found"}, 400
            return {"ok": True, "result": {"id": chat.id, "type": "private" if chat.personal else chat.chat_type or "group", "title": chat.name or ""}}
        if method == "answerCallbackQuery":
            return {"ok": True, "result": True}
        if method == "sendChatAction":
            return {"ok": True, "result": True}
        if method == "setMyCommands":
            return {"ok": True, "result": True}
        if method == "getMyCommands":
            return {"ok": True, "result": []}
        if method == "getFile":
            return {"ok": False, "error_code": 404, "description": "file_id was not found"}, 404
        return {"ok": False, "error_code": 404, "description": "method not implemented"}, 404


from models.bot import BotToken
