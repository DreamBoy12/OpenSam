"""Owner-paired personal WeChat (Tencent iLink), managed by the CyberSAM app."""
from __future__ import annotations

import base64
import binascii
import fcntl
import hashlib
import json
import logging
import os
import secrets
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit, urlencode

import httpx

from .attachment_store import AttachmentError
from .desktop_services import StartupError
from .im_attachments import image_loader
from .message_router import IncomingMessage
from .reply_attribution import signed_text
from .reply_delivery import chunks

BASE = "https://ilinkai.weixin.qq.com"
CDN = "https://novac2c.cdn.weixin.qq.com/c2c"
VERSION = "1.35.0"
APP_HEADERS = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(0x012300)}


def official_host(host):
    return isinstance(host, str) and any(host == domain or host.endswith("." + domain)
                                         for domain in ("weixin.qq.com", "wechat.com"))


def omit_weixin_request_url(record):
    # HTTPX logs the complete request URL at INFO; QR nonces, PINs and CDN tickets are in the URL.
    args = record.args
    return not (isinstance(args, tuple) and len(args) > 1 and isinstance(args[1], httpx.URL)
                and official_host(args[1].host))


logging.getLogger("httpx").addFilter(omit_weixin_request_url)


def trusted_url(value, *, base=False):
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        allowed = official_host(host)
        if (url.scheme != "https" or not allowed or url.port not in (443, None) or url.username is not None
                or url.password is not None or url.fragment or (base and (url.path not in ("", "/") or url.query))):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise StartupError("微信服务返回的地址无效，请重新绑定。") from None
    return value.rstrip("/") if base else value


def api(base, method, body, *, token="", query=None, timeout=35):
    base = trusted_url(base, base=True)
    headers = {**APP_HEADERS}
    url = base + "/ilink/bot/" + method
    try:
        if method == "get_qrcode_status":
            response = httpx.get(url, headers=headers, params=query, timeout=timeout)
        else:
            headers.update(AuthorizationType="ilink_bot_token",
                           **{"X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode()).decode()})
            if token:
                headers["Authorization"] = "Bearer " + token
                body = {**body, "base_info": {"channel_version": VERSION, "bot_agent": "CyberSAM/" + VERSION}}
            response = httpx.post(url, headers=headers, json=body, params=query, timeout=timeout)
        response.raise_for_status()
        result = response.json()
    except httpx.ReadTimeout:
        raise
    except (httpx.HTTPError, ValueError):
        raise StartupError("微信 iLink 请求失败，请检查网络与账号绑定。") from None
    if not isinstance(result, dict) or result.get("ret", 0) != 0 or result.get("errcode", 0) != 0:
        raise StartupError("微信未接受请求，请检查网络或重新绑定账号。")
    return result


class WeixinPairing:
    def __init__(self, store):
        self.path = store.path.parent / ".weixin-ilink.json"
        self.lock = threading.Lock()
        self.qr = ""
        self.base = BASE
        self.expires = 0

    def start(self):
        with self.lock:
            result = api(BASE, "get_bot_qrcode", {"local_token_list": []}, query={"bot_type": "3"}, timeout=8)
            if not all(isinstance(result.get(k), str) and 0 < len(result[k]) <= 4096 for k in ("qrcode", "qrcode_img_content")):
                raise StartupError("微信未返回有效的绑定二维码。")
            self.qr, self.base, self.expires = result["qrcode"], BASE, time.monotonic() + 300
            return {"state": "wait", "qr": result["qrcode_img_content"]}

    def poll(self, pin=""):
        with self.lock:
            if not self.qr or time.monotonic() >= self.expires:
                raise StartupError("微信二维码已过期，请重新获取。")
            query = {"qrcode": self.qr}
            if pin:
                if not pin.isascii() or not pin.isdecimal() or len(pin) > 12:
                    raise StartupError("请输入手机上显示的配对数字。")
                query["verify_code"] = pin
            try:
                result = api(self.base, "get_qrcode_status", {}, query=query, timeout=5)
            except httpx.ReadTimeout:
                return {"state": "wait"}
            state = result.get("status")
            if state == "scaned_but_redirect":
                self.base = trusted_url("https://" + result.get("redirect_host", ""), base=True)
            elif state == "confirmed":
                required = ("bot_token", "ilink_bot_id", "ilink_user_id", "baseurl")
                if not all(isinstance(result.get(k), str) and 0 < len(result[k]) <= 4096 for k in required):
                    raise StartupError("微信授权回执缺少绑定身份。")
                account = {k: result[k] for k in required}
                account["baseurl"] = trusted_url(account["baseurl"], base=True)
                fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".weixin-pair-")
                try:
                    with os.fdopen(fd, "w") as stream:
                        json.dump(account, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(name, self.path)
                finally:
                    Path(name).unlink(missing_ok=True)
                self.qr = ""
                return {"state": "confirmed"}
            elif "need_verifycode" in str(state):
                return {"state": "pin"}
            elif state == "scaned":
                return {"state": "scanned"}
            elif state != "wait":
                self.qr = ""
                raise StartupError("本次微信绑定未完成，请重新获取二维码。")
            return {"state": "wait"}


def image_bytes(part, deadline):
    image = part["image"]
    media = image.get("media")
    if not isinstance(media, dict):
        raise AttachmentError("im_attachment_unavailable", "微信图片缺少可用的媒体引用。")
    url = media.get("full_url")
    if not url and media.get("encrypt_query_param"):
        url = CDN + "/download?" + urlencode({"encrypted_query_param": media["encrypt_query_param"]})
    try:
        url = trusted_url(url)
        with httpx.stream("GET", url, timeout=max(0.1, min(15, deadline - time.monotonic()))) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > 10 * 1024 * 1024 + 16 or time.monotonic() > deadline:
                    raise ValueError
                data.extend(chunk)
        if image.get("aeskey") or media.get("aes_key"):
            from cryptography.hazmat.primitives import padding
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            key = bytes.fromhex(image["aeskey"]) if image.get("aeskey") else base64.b64decode(media["aes_key"], validate=True)
            if len(key) == 32:
                key = bytes.fromhex(key.decode("ascii"))
            if len(key) != 16:
                raise ValueError
            cipher = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            plain = cipher.update(bytes(data)) + cipher.finalize()
            unpad = padding.PKCS7(128).unpadder()
            data = unpad.update(plain) + unpad.finalize()
        return bytes(data), "weixin-image", None
    except (ValueError, KeyError, TypeError, binascii.Error, httpx.HTTPError, StartupError):
        raise AttachmentError("im_attachment_unavailable", "未能读取这条微信图片，请重新发送原图。") from None


class WeixinReceiver:
    def __init__(self, router, account):
        self.router = router
        self.store = router.desktop_store
        self.account = account
        self.bot = account["ilink_bot_id"]
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS weixin_cursors (bot TEXT PRIMARY KEY, cursor TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS weixin_replies (id TEXT PRIMARY KEY, state TEXT NOT NULL);
            """)

    def call(self, method, body, timeout=40):
        return api(self.account["baseurl"], method, body, token=self.account["bot_token"], timeout=timeout)

    def on_message(self, row):
        if not isinstance(row, dict) or not isinstance(row.get("item_list"), list):
            return
        owner = self.account["ilink_user_id"]
        source = row.get("message_id") or row.get("client_id")
        if (row.get("message_type") != 1 or row.get("from_user_id") != owner or row.get("group_id")
                or row.get("to_user_id") not in ("", None, self.bot) or not source or not row.get("context_token")):
            return
        specs = []
        for item in row.get("item_list") or []:
            if not isinstance(item, dict):
                return
            if item.get("type") == 1 and isinstance(item.get("text_item"), dict) and isinstance(item["text_item"].get("text"), str):
                specs.append({"type": "text", "text": item["text_item"]["text"]})
            elif item.get("type") == 2 and isinstance(item.get("image_item"), dict):
                specs.append({"type": "image", "image": item["image_item"]})
            else:
                specs.append({"type": "unsupported"})
        text = "".join(p["text"] for p in specs if p["type"] == "text")
        if not specs:
            return
        msg = IncomingMessage("weixin", text, "text", owner, owner, sender_name="微信本人", bot_instance=self.bot,
                              platform_msg_id=str(source), is_direct=True, verified_memory_owner=True)
        if any(p["type"] != "text" for p in specs):
            msg.msg_type = "image"
            msg.attachment_loader = image_loader(self.router, self.bot + ":" + str(source), specs, image_bytes)
        cid = self.store.conversation_id(msg)
        key = cid + ":" + str(source)
        reply = self.router.process(msg)
        answer = signed_text(reply.text, reply.reply_footer) if reply.text else ""
        if not answer:
            with self.store.connect() as db:
                prior = db.execute("SELECT text FROM chat_messages WHERE conversation_id=? AND message_key=?",
                                   (cid, key + ":reply")).fetchone()
                answer = signed_text(prior["text"], self.store.reply_footer(key, db)) if prior else ""
        delivered = True
        for index, chunk in enumerate(chunks(answer, 3000) if answer else []):
            client_id = hashlib.sha256(f"{key}:{index}".encode()).hexdigest()[:32]
            with self.store.connect() as db:
                fresh = db.execute("INSERT OR IGNORE INTO weixin_replies VALUES (?, 'sending')", (client_id,)).rowcount
                if not fresh:
                    state = db.execute("SELECT state FROM weixin_replies WHERE id=?", (client_id,)).fetchone()[0]
                    delivered = delivered and state == "sent"
            if not fresh:
                continue  # A lost send receipt is ambiguous. Never send the same reply twice.
            try:
                self.call("sendmessage", {"msg": {"from_user_id": "", "to_user_id": owner, "client_id": client_id,
                    "context_token": row["context_token"], "message_type": 2, "message_state": 2,
                    "item_list": [{"type": 1, "text_item": {"text": chunk}}]}}, timeout=12)
            except (StartupError, httpx.HTTPError):
                self.delivery(cid, key, "failed")
                raise
            with self.store.connect() as db:
                db.execute("UPDATE weixin_replies SET state='sent' WHERE id=?", (client_id,))
        if answer:
            self.delivery(cid, key, "sent" if delivered else "failed")

    def delivery(self, cid, key, status):
        with self.store.connect() as db:
            db.execute("UPDATE chat_messages SET status=? WHERE conversation_id=? AND message_key=? AND status!='failed'",
                       (status, cid, key + ":reply"))

    def poll(self):
        with self.store.connect() as db:
            row = db.execute("SELECT cursor FROM weixin_cursors WHERE bot=?", (self.bot,)).fetchone()
        batch = self.call("getupdates", {"get_updates_buf": row[0] if row else ""})
        messages = batch.get("msgs", [])
        cursor = batch.get("get_updates_buf")
        if not isinstance(messages, list) or cursor is not None and not isinstance(cursor, str):
            raise StartupError("微信返回的收件批次格式无效。")
        for message in messages:
            self.on_message(message)
        if cursor:
            with self.store.connect() as db:
                db.execute("INSERT OR REPLACE INTO weixin_cursors VALUES (?,?)", (self.bot, cursor))


def receive(config_path):
    from .config_loader import load_config
    from .message_router import MessageRouter
    from .desktop_store import DesktopStore
    fd = int(os.environ["CYBERSAM_READY_FD"])
    try:
        config = load_config(config_path)
        if not config.agent.loop_enabled:
            raise StartupError("微信接收需要启用 SAM Agent Loop。")
        path = WeixinPairing(DesktopStore(config)).path
        with path.with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StartupError("此微信账号已有本机接收进程。") from None
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "r") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
                    raise StartupError("微信绑定文件权限无效，请重新绑定。")
                account = json.load(stream)
            receiver = WeixinReceiver(MessageRouter(config), account)
            receiver.call("getconfig", {"ilink_user_id": account["ilink_user_id"]}, timeout=6)
            os.write(fd, b'{"ready":true}\n')
            os.close(fd)
            fd = None
            failures = 0
            while True:
                try:
                    receiver.poll()
                    failures = 0
                except httpx.ReadTimeout:
                    continue
                except StartupError:
                    failures += 1
                    if failures >= 3:
                        raise
                    time.sleep(2 ** failures)
    except Exception as error:
        if fd is not None:
            detail = str(error) if isinstance(error, StartupError) else "微信启动失败，请核对账号绑定和网络。"
            os.write(fd, (json.dumps({"error": detail}) + "\n").encode())
            os.close(fd)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(receive(sys.argv[1]))
