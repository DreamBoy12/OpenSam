"""Send an authoritative reply step using the original IM channel and identity."""
import json
from pathlib import Path
import tempfile

from .delivery_sender import DeliveryOutcome, EngineeringResultSender, _id, _object
from .output_guard import contains_private_output
from .reply_delivery import markdown_filename
from .reply_outbox import personal_rule, reply_identity


class ReplySender(EngineeringResultSender):
    title = "回复"

    def identity(self, source):
        return reply_identity(self.config, source)

    def denied(self, source):
        if source["bot_instance"].startswith("dws-personal:"):
            return "" if personal_rule(self.config, source) else "personal_identity_changed"
        return super().denied(source)

    def _cli(self, platform, args, deadline, *, cwd=None):
        cfg = getattr(self.config, platform)
        executable = cfg.dws_path if platform == "dingtalk" else cfg.cli_path
        if cwd is not None and "/" in executable:
            executable = str(Path(executable).resolve())
        prefix = [executable, "--profile", cfg.profile] if cfg.profile else [executable]
        return self.transport.cli(prefix + args, deadline, cwd=cwd)

    def _personal(self, claim, source, text, deadline, invoke):
        rule = personal_rule(self.config, source)
        if not rule or contains_private_output(text, []):
            return DeliveryOutcome("failed", "personal_forbidden", definitely_not_sent=True)
        prefix = [self.config.dingtalk.dws_path, "--profile", rule.profile]
        rc, output, _ = self.transport.cli(prefix + ["auth", "status", "-f", "json"], deadline)
        profile = _object(output)
        if (rc or profile.get("authenticated") is not True or profile.get("user_id") != rule.user_id
                or f"{profile.get('corp_id')}:{profile.get('user_id')}" != rule.profile):
            return DeliveryOutcome("failed", "personal_identity_changed", definitely_not_sent=True)
        invoke()
        rc, output, _ = self.transport.cli(prefix + [
            "chat", "+messages-reply", "--as", "user", "--group", rule.conversation_id,
            "--message-id", source["platform_msg_id"], "--content", text,
            "--idempotency-key", claim["idempotency_key"], "--yes", "-f", "json"], deadline)
        return self._dws_receipt(rc, output, source)

    @staticmethod
    def _dws_receipt(rc, output, source):
        envelope = _object(output)
        data = envelope
        while isinstance(data, dict):
            if data.get("success") is False or data.get("ok") is False or data.get("failedCount"):
                break
            mid, cid = data.get("openMessageId"), data.get("openConversationId")
            if not rc and _id(mid) and (not cid or cid == source["chat_id"]):
                return DeliveryOutcome("sent", receipt={"kind":"message","accepted":True,"message_id":mid})
            if _id(data.get("openTaskId")):
                return DeliveryOutcome("unknown", "message_receipt_pending",
                                       {"kind":"pending_task", "open_task_id":data["openTaskId"]})
            data = data.get("result") or data.get("data")
        return DeliveryOutcome("unknown", "message_receipt_missing")

    def _dingtalk(self, claim, source, text, deadline, invoke):
        if source["bot_instance"].startswith("dws-personal:"):
            return self._personal(claim, source, text, deadline, invoke)
        cfg = self.config.dingtalk
        if claim["part_kind"] == "markdown":
            if cfg.mode == "dws" and cfg.webhook_token and not source["is_direct"]:
                return DeliveryOutcome("failed", "file_unsupported", definitely_not_sent=True)
            if cfg.mode == "stream":
                return self._bot_markdown(source, text, deadline, invoke)
            return self._cli_markdown(claim, source, text, deadline, invoke)
        if cfg.mode == "dws":
            label = cfg.webhook_robot_name or "CyberSam"
            if label not in text:
                text = f"[{label}] {text}"
        return super()._dingtalk(claim, source, text, deadline, invoke)

    def _feishu(self, claim, source, text, deadline, invoke):
        if claim["part_kind"] != "markdown":
            return super()._feishu(claim, source, text, deadline, invoke)
        if self.config.feishu.mode != "cli":
            return DeliveryOutcome("failed", "file_unsupported", definitely_not_sent=True)
        return self._cli_markdown(claim, source, text, deadline, invoke)

    def _cli_markdown(self, claim, source, text, deadline, invoke):
        platform = source["platform"]
        with tempfile.TemporaryDirectory(prefix="sam-reply-") as folder:
            path = Path(folder) / markdown_filename(text)
            try:
                path.write_text(text, encoding="utf-8")
                path.chmod(0o600)
            except OSError:
                return DeliveryOutcome("failed", "file_preparation_failed", definitely_not_sent=True)
            if platform == "dingtalk":
                destination = (["--open-dingtalk-id", source["sender_id"]] if source["is_direct"]
                               else ["--conversation-id", source["chat_id"]])
                args = ["chat", "message", "send", "--msg-type", "file", *destination,
                        "--file", "./" + path.name, "--idempotency-key", claim["idempotency_key"], "--yes", "-f", "json"]
            else:
                args = ["im", "+messages-send", "--chat-id", source["chat_id"], "--file", "./" + path.name,
                        "--as", "bot", "--idempotency-key", claim["idempotency_key"], "--format", "json"]
            invoke()
            rc, output, _ = self._cli(platform, args, deadline, cwd=folder)
        if platform == "dingtalk":
            return self._dws_receipt(rc, output, source)
        envelope = _object(output)
        data = envelope.get("data") or {}
        if (not rc and envelope.get("ok") is True and envelope.get("identity") == "bot"
                and data.get("chat_id") == source["chat_id"] and _id(data.get("message_id"))):
            return DeliveryOutcome("sent", receipt={"kind":"message", "accepted":True, "message_id":data["message_id"]})
        return DeliveryOutcome("unknown", "file_receipt_missing")

    def _bot_markdown(self, source, text, deadline, invoke):
        cfg = self.config.dingtalk
        status, data = self.transport.http({"url":"https://api.dingtalk.com/v1.0/oauth2/accessToken",
            "json":{"appKey":cfg.app_key, "appSecret":cfg.app_secret}}, deadline)
        token = data.get("accessToken")
        if status != 200 or not token:
            return DeliveryOutcome("retry", "authentication_unavailable", definitely_not_sent=True)
        name = markdown_filename(text)
        headers = {"x-acs-dingtalk-access-token":token}
        status, data = self.transport.http({"url":"https://oapi.dingtalk.com/media/upload", "headers":headers,
            "params":{"access_token":token}, "markdown":{"name":name, "text":text}}, deadline)
        media = data.get("media_id")
        if status != 200 or not _id(media):
            return DeliveryOutcome("failed", "file_upload_rejected", definitely_not_sent=True)
        params = {"robotCode":cfg.robot_code or cfg.app_key, "msgKey":"sampleFile",
                  "msgParam":json.dumps({"mediaId":media, "fileName":name, "fileType":"md"}, ensure_ascii=False)}
        if source["is_direct"]:
            endpoint = "oToMessages/batchSend"
            params["userIds"] = [source["sender_id"]]
        else:
            endpoint = "groupMessages/send"
            params["openConversationId"] = source["chat_id"]
        invoke()
        status, data = self.transport.http({"url":"https://api.dingtalk.com/v1.0/robot/"+endpoint,
                                           "headers":headers, "json":params}, deadline)
        if (status == 200 and _id(data.get("processQueryKey")) and not data.get("code") and not data.get("errcode")
                and not any(data.get(k) for k in ("invalidStaffIdList","flowControlledStaffIdList","filteredStaffIdList"))):
            return DeliveryOutcome("sent", receipt={"kind":"bot_request", "accepted":True, "process_query_key":data["processQueryKey"]})
        return DeliveryOutcome("unknown", "file_receipt_missing")
