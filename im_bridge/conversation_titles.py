"""Display labels for the desktop conversation list."""
import json
from pathlib import PurePath
import re

from .progress import safe_text


IM_PLATFORMS = ("feishu", "dingtalk")
_ID = re.compile(r"(?:o[uc]_[\w-]+|cid[\w+/=-]{12,}|[0-9]{8,}|[a-f0-9-]{24,})\Z", re.I)
_IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic"}
_MENTION = re.compile(r"<at\b[^>]*>.*?</at>|@_user_\d+")
_GENERIC = {"你好", "您好", "在吗", "这是什么", "[图片]", "[文件]", "[含敏感信息，已隐藏]"}


def display_name(value, *identifiers):
    if not isinstance(value, str) or not value.strip():
        return ""
    text = " ".join(safe_text(value, 120).split()).removesuffix(" [内容较长，已截断]")
    if not text or text in identifiers or text == "[含敏感信息，已隐藏]" or _ID.fullmatch(text):
        return ""
    return text


def im_title(title, chat_id, direct, sender_id, sender_name, text, files, alias=""):
    name = display_name(alias, chat_id, sender_id) or display_name(title, chat_id, sender_id)
    if not name and direct:
        name = display_name(sender_name, chat_id, sender_id)
    if name:
        return name
    line = next((line.strip(" #*\t") for line in safe_text(text, 120).splitlines() if line.strip()), "")
    topic = " ".join(_MENTION.sub("", line).split())
    if topic and topic.rstrip("？?。！!") not in _GENERIC and not topic.startswith("请阅读这条消息的附件"):
        topic = display_name(topic, chat_id, sender_id)
        if topic:
            return topic if len(topic) <= 36 else topic[:36].rstrip() + "…"
    try:
        paths = json.loads(files or "[]")
    except ValueError:
        paths = []
    if isinstance(paths, list) and paths:
        if all(isinstance(path, str) and PurePath(path).suffix.lower() in _IMAGE for path in paths):
            return "图片对话"
        return "附件对话"
    return "私聊会话" if direct else "群聊会话"
