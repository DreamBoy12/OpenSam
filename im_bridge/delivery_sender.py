"""Strict engineering-result senders, separate from legacy best-effort replies."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import html
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote

from .progress import safe_text


@dataclass(frozen=True)
class DeliveryOutcome:
    status: str
    error_code: str = ""
    receipt: dict = field(default_factory=dict)
    definitely_not_sent: bool = False


def identity_ref(config, metadata):
    """Snapshot configured identity references, never credentials or bearer tokens.

    CLI identities require an explicit profile; an ambient default account cannot
    be recovered reliably after restart. A profile alias is not cryptographic
    proof of remote account ownership; platform integration still needs testing.
    """
    platform = metadata.get("platform")
    bot = metadata.get("bot_instance", "")
    if not isinstance(bot, str) or bot.startswith("dws-personal:"):
        return ""
    if platform == "desktop":
        parts = ["desktop", bot]
    elif platform == "dingtalk":
        cfg = config.dingtalk
        if not cfg.enabled:
            return ""
        robot = cfg.robot_code or cfg.app_key
        if cfg.mode == "stream":
            if not robot or bot != robot or (not metadata.get("is_direct") and not cfg.profile):
                return ""
            parts = [platform, cfg.mode, robot, cfg.app_key, cfg.profile, cfg.dws_path]
        elif cfg.mode == "dws" and bot == cfg.dws_path:
            if cfg.webhook_token and not metadata.get("is_direct"):
                # This is an operator-declared binding, not proof from DingTalk.
                if not cfg.webhook_conversation_id or cfg.webhook_conversation_id != metadata.get("chat_id"):
                    return ""
                parts = [platform, "webhook", cfg.dws_path, cfg.webhook_conversation_id,
                         hashlib.sha256(cfg.webhook_token.encode()).hexdigest()]
            elif cfg.profile:
                parts = [platform, cfg.mode, cfg.dws_path, cfg.profile]
            else:
                return ""
        else:
            return ""
    elif platform == "feishu":
        cfg = config.feishu
        if not cfg.enabled or bot != cfg.cli_path:
            return ""
        if cfg.mode == "cli" and cfg.profile:
            parts = [platform, cfg.mode, cfg.cli_path, cfg.profile]
        elif cfg.mode == "sdk" and cfg.app_id:
            parts = [platform, cfg.mode, cfg.app_id]
        else:
            return ""
    else:
        return ""
    return "delivery-v1:" + hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class TransportFailure(Exception):
    def __init__(self, before_spawn=False):
        self.before_spawn = before_spawn


class BoundedTransport:
    """One owned subprocess at a time; stop kills it without waiting on a thread."""
    def __init__(self):
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.process = None

    @staticmethod
    def _limit_output():
        resource.setrlimit(resource.RLIMIT_FSIZE, (128 * 1024, 128 * 1024))

    @staticmethod
    def _kill(process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            # A concurrent stop may already have removed the process group.
            if process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass

    def stop(self):
        self.stopped.set()
        with self.lock:
            process = self.process
            if process is not None and process.poll() is None:
                self._kill(process)

    def cli(self, argv, deadline, input_bytes=None, *, cwd=None):
        if self.stopped.is_set() or time.monotonic() >= deadline:
            raise TransportFailure(before_spawn=True)
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error, tempfile.TemporaryFile() as input_file:
            if input_bytes:
                input_file.write(input_bytes)
                input_file.seek(0)
            try:
                with self.lock:
                    if self.stopped.is_set():
                        raise TransportFailure(before_spawn=True)
                    process = subprocess.Popen(argv, stdin=input_file, stdout=output, stderr=error,
                                               start_new_session=True, cwd=cwd, preexec_fn=self._limit_output)
                    self.process = process
            except OSError:
                raise TransportFailure(before_spawn=True) from None
            try:
                while process.poll() is None:
                    if self.stopped.is_set() or time.monotonic() >= deadline:
                        self._kill(process)
                        process.wait(timeout=2)
                        raise TransportFailure()
                    self.stopped.wait(min(0.03, max(0, deadline-time.monotonic())))
                output.seek(0); error.seek(0)
                out, err = output.read(65537), error.read(65537)
                if len(out)>65536 or len(err)>65536 or self.stopped.is_set():
                    raise TransportFailure()
                return process.returncode, out.decode("utf-8"), err.decode("utf-8")
            except UnicodeError:
                raise TransportFailure() from None
            finally:
                with self.lock:
                    if self.process is process:
                        self.process = None

    def http(self, request, deadline):
        helper = str(Path(__file__).with_name("delivery_transport.py"))
        rc, out, _ = self.cli([sys.executable, helper], deadline,
                             json.dumps(request, ensure_ascii=False).encode())
        try:
            data = json.loads(out)
            if rc or data.get("transport_error") or not isinstance(data.get("body"), dict):
                raise ValueError()
            return data["status"], data["body"]
        except (ValueError, TypeError, KeyError, AttributeError):
            raise TransportFailure() from None


def _object(text):
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _id(value):
    return isinstance(value, str) and 0 < len(value) <= 1024 and not any(ord(c)<32 for c in value)


class EngineeringResultSender:
    def __init__(self, config, *, allows, transport=None):
        self.config, self.allows = config, allows
        self.transport = transport or BoundedTransport()
        self.stopped = threading.Event()

    def stop(self):
        self.stopped.set()
        self.transport.stop()

    def _cli(self, platform, args, deadline):
        cfg = getattr(self.config, platform)
        executable = cfg.dws_path if platform == "dingtalk" else cfg.cli_path
        return self.transport.cli([executable, "--profile", cfg.profile, *args], deadline)

    title = "工程结果"

    def identity(self, source):
        return identity_ref(self.config, source)

    def denied(self, source):
        if source.get("bot_instance", "").startswith("dws-personal:"):
            return "personal_forbidden"
        if not self.allows(source["platform"], source["is_direct"], source["chat_id"], source["sender_id"], source.get("sender_corp_id", "")):
            return "access_revoked"
        return ""

    def send(self, claim, source, *, before_invoke):
        """Only a definitive acknowledgement is sent. Every ambiguous write is unknown."""
        invoked = False
        def invoke():
            nonlocal invoked
            if invoked or self.stopped.is_set():
                raise TransportFailure(before_spawn=True)
            if self.identity(source) != claim["identity_ref"] or self.denied(source):
                raise PermissionError("delivery permission changed")
            before_invoke()
            invoked = True

        try:
            if self.stopped.is_set():
                return DeliveryOutcome("retry", "sender_stopped", definitely_not_sent=True)
            identity = self.identity(source)
            if not identity or identity != claim["identity_ref"]:
                return DeliveryOutcome("failed", "identity_changed", definitely_not_sent=True)
            denial = self.denied(source)
            if denial:
                return DeliveryOutcome("failed", denial, definitely_not_sent=True)
            text = claim["payload_text"]
            if safe_text(text, len(text)) != text:
                return DeliveryOutcome("failed", "unsafe_output", definitely_not_sent=True)
            deadline = time.monotonic() + 30
            if source["platform"] == "dingtalk":
                return self._dingtalk(claim, source, text, deadline, invoke)
            if source["platform"] == "feishu":
                return self._feishu(claim, source, text, deadline, invoke)
            return DeliveryOutcome("failed", "channel_unsupported", definitely_not_sent=True)
        except PermissionError:
            return DeliveryOutcome("failed", "access_revoked", definitely_not_sent=not invoked)
        except TransportFailure as exc:
            # A failed spawn is affirmative local evidence that this attempt made
            # no write. Once a child began, no timeout/exception means rejection.
            if not invoked or exc.before_spawn:
                return DeliveryOutcome("retry", "transport_before_send", definitely_not_sent=True)
            return DeliveryOutcome("unknown", "transport_after_invoke")
        except Exception:
            return DeliveryOutcome("unknown" if invoked else "failed", "sender_exception", definitely_not_sent=not invoked)

    def _dingtalk(self, claim, source, text, deadline, invoke):
        cfg = self.config.dingtalk
        if cfg.mode == "stream" and not source["is_direct"]:
            rc, out, _ = self._cli("dingtalk", ["chat", "+messages-mget", "--msg-ids", source["platform_msg_id"],
                "--no-reactions", "--no-threads", "--format", "json"], deadline)
            messages = _object(out).get("messages", [])
            matches = [m for m in messages if isinstance(m, dict) and m.get("messageId")==source["platform_msg_id"]
                       and m.get("conversationId")==source["chat_id"]] if isinstance(messages, list) else []
            if rc or len(matches)!=1 or not _id(matches[0].get("senderId")):
                return DeliveryOutcome("failed", "source_reference_unverified", definitely_not_sent=True)
            invoke()
            rc, out, _ = self._cli("dingtalk", ["chat", "message", "send-by-bot", "--robot-code", cfg.robot_code or cfg.app_key,
                "--conversation-id", source["chat_id"], "--reply", source["platform_msg_id"], "--ref-sender", matches[0]["senderId"],
                "--title", self.title, "--text", text, "--yes", "--format", "json"], deadline)
            data = _object(out); result = data.get("result") or {}
            if not rc and data.get("success") is True and isinstance(result, dict) and _id(result.get("processQueryKey")):
                return DeliveryOutcome("sent", receipt={"kind":"bot_request", "process_query_key":result["processQueryKey"], "accepted":True})
            return DeliveryOutcome("unknown", "bot_receipt_missing")
        if cfg.mode == "stream":
            status, data = self.transport.http({"url":"https://api.dingtalk.com/v1.0/oauth2/accessToken",
                "json":{"appKey":cfg.app_key, "appSecret":cfg.app_secret}}, deadline)
            token = data.get("accessToken")
            if status != 200 or not isinstance(token, str) or not token:
                return DeliveryOutcome("retry", "authentication_unavailable", definitely_not_sent=True)
            # Tokens are request-local: no invented expiry or persisted bearer.
            original = html.escape(safe_text(source.get("text", ""), 300), quote=False)
            for char in ("\\", "`", "*", "_", "[", "]", "(", ")", "!", "#"):
                original = original.replace(char, "\\"+char)
            quoted = "\n".join("> "+line for line in original.splitlines())
            invoke()
            status, data = self.transport.http({"url":"https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend",
                "headers":{"x-acs-dingtalk-access-token":token}, "json":{"robotCode":cfg.robot_code or cfg.app_key,
                "userIds":[source["sender_id"]], "msgKey":"sampleMarkdown",
                "msgParam":json.dumps({"title":self.title, "text":quoted+"\n\n"+text}, ensure_ascii=False)}}, deadline)
            if (status==200 and _id(data.get("processQueryKey")) and not data.get("invalidStaffIdList")
                    and not data.get("flowControlledStaffIdList") and not data.get("filteredStaffIdList")
                    and not data.get("code") and not data.get("errcode")):
                return DeliveryOutcome("sent", receipt={"kind":"bot_request", "process_query_key":data["processQueryKey"], "accepted":True})
            return DeliveryOutcome("unknown", "bot_receipt_missing")
        if cfg.webhook_token and not source["is_direct"]:
            invoke()
            status, data = self.transport.http({"url":"https://oapi.dingtalk.com/robot/send",
                "params":{"access_token":cfg.webhook_token}, "json":{"msgtype":"text", "text":{"content":text}}}, deadline)
            if status==200 and type(data.get("errcode")) is int and data["errcode"]==0:
                return DeliveryOutcome("sent", receipt={"kind":"webhook_ack", "accepted":True})
            return DeliveryOutcome("unknown", "webhook_receipt_missing")
        destination = ["--open-dingtalk-id", source["sender_id"]] if source["is_direct"] else ["--conversation-id", source["chat_id"]]
        invoke()
        rc, out, _ = self._cli("dingtalk", ["chat", "message", "send", *destination, "--content", text,
            "--idempotency-key", claim["idempotency_key"], "--yes", "--format", "json"], deadline)
        data = _object(out); nested = data.get("result")
        result = nested if isinstance(nested, dict) else data
        message_id = result.get("openMessageId")
        chat_id = result.get("openConversationId")
        if not rc and data.get("success") is True and _id(message_id) and (source["is_direct"] or chat_id==source["chat_id"]):
            receipt = {"kind":"message", "message_id":message_id, "accepted":True}
            if _id(chat_id): receipt["chat_id"] = chat_id
            return DeliveryOutcome("sent", receipt=receipt)
        task_id = result.get("openTaskId")
        receipt = {"kind":"pending_task", "open_task_id":task_id} if _id(task_id) else {}
        # A queued task is not a delivered message. The installed CLI's query
        # schema has no result shape: retain the task reference for reconciliation.
        return DeliveryOutcome("unknown", "message_receipt_missing", receipt)

    def _feishu(self, claim, source, text, deadline, invoke):
        cfg = self.config.feishu
        if cfg.mode == "cli":
            invoke()
            rc, out, _ = self._cli("feishu", ["im", "+messages-reply", "--message-id", source["platform_msg_id"],
                "--text", text, "--as", "bot", "--idempotency-key", claim["idempotency_key"], "--format", "json"], deadline)
            envelope = _object(out); data = envelope.get("data") or {}
            accepted = not rc and envelope.get("ok") is True and envelope.get("identity")=="bot"
        else:
            status, data = self.transport.http({"url":"https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                "json":{"app_id":cfg.app_id, "app_secret":cfg.app_secret}}, deadline)
            token = data.get("tenant_access_token")
            if status!=200 or data.get("code")!=0 or not isinstance(token, str) or not token:
                return DeliveryOutcome("retry", "authentication_unavailable", definitely_not_sent=True)
            invoke()
            status, response = self.transport.http({"url":"https://open.feishu.cn/open-apis/im/v1/messages/"+quote(source["platform_msg_id"], safe="")+"/reply",
                "headers":{"Authorization":"Bearer "+token}, "json":{"msg_type":"text", "content":json.dumps({"text":text}, ensure_ascii=False),
                "uuid":claim["idempotency_key"]}}, deadline)
            accepted = status==200 and type(response.get("code")) is int and response["code"]==0
            data = response.get("data") or {}
        if accepted and isinstance(data, dict) and _id(data.get("message_id")) and data.get("chat_id")==source["chat_id"]:
            return DeliveryOutcome("sent", receipt={"kind":"message", "message_id":data["message_id"], "chat_id":data["chat_id"], "accepted":True})
        return DeliveryOutcome("unknown", "message_receipt_missing")
