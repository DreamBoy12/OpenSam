"""Lazy, bounded IM image ingestion for the opt-in Deep Agents receiver.

Factories only inspect event metadata. The router calls their loader after ACL
and durable message deduplication; no URL from user text is ever fetched here.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from .attachment_store import AttachmentError

MAX_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_IMAGES = 4
LOAD_TIMEOUT = 30


def deep_images_enabled(router):
    kind = getattr(getattr(getattr(router, "config", None), "agent", None), "type", "")
    return isinstance(kind, str) and kind.lower() == "deepagents"


def loop_media_enabled(router, text):
    from .desktop_agents import DesktopAgents, choose_agent
    from fastapi import HTTPException
    routes = getattr(router, "agent_routing", None)
    if not isinstance(routes, DesktopAgents) or (text.lstrip().startswith("/") and not text.lstrip().startswith("/agent ")):
        return False
    try:
        return choose_agent(routes.settings(), text)[0].kind == "loop"
    except HTTPException:
        return False


def fail(message="未能取得图片，请重新发送原图。", code="im_attachment_unavailable"):
    raise AttachmentError(code, message)


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        fail("图片读取超时，请稍后重新发送。")
    return seconds


def text_part(text):
    return {"type": "text", "text": text}


def _loader_deadline(router, deadline):
    configured = getattr(getattr(getattr(getattr(router, "config", None), "agent", None),
                                 "deepagents", None), "turn_timeout_seconds", LOAD_TIMEOUT)
    if not isinstance(configured, (int, float)) or isinstance(configured, bool) or configured <= 0:
        configured = LOAD_TIMEOUT
    own_deadline = time.monotonic() + min(LOAD_TIMEOUT, configured)
    effective = own_deadline if deadline is None else min(own_deadline, deadline)
    remaining(effective)
    return effective


def image_loader(router, identity, specs, download):
    """Keep source order; only returned parts may cross into persistent state."""
    frozen = tuple(dict(part) for part in specs)

    def load(cid, *, deadline=None):
        deadline = _loader_deadline(router, deadline)
        return load_specs(router, cid, identity, frozen, download, deadline)
    return load


def load_specs(router, cid, identity, specs, download, deadline):
    if sum(p.get("type") != "text" for p in specs) > MAX_IMAGES:
        fail("单条消息最多支持 4 个附件。", "too_many_images")
    parts, total = [], 0
    for index, spec in enumerate(specs):
        remaining(deadline)
        if spec.get("type") == "text":
            if spec.get("text"):
                parts.append(text_part(spec["text"]))
            continue
        if spec.get("type") not in {"image", "file"}:
            fail("暂不支持此附件，请发送 PNG、JPEG 或静态 WebP 原图。", "unsupported_image")
        data, filename, mime = download(spec, deadline)
        if not isinstance(data, bytes) or len(data) > MAX_BYTES:
            fail("单个附件不能超过 10 MiB。", "image_too_large")
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            fail("单条消息的附件总大小不能超过 20 MiB。", "images_too_large")
        key = "im:" + hashlib.sha256(f"{identity}:{index}".encode()).hexdigest()
        is_image = data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        if spec.get("type") == "image" or (is_image and Path(filename or "").suffix.lower() in {"", ".png", ".jpg", ".jpeg", ".webp"}):
            item = router.attachment_store.upload(cid, data, filename or "attachment", key, declared_mime=mime)
            kind = "image"
        else:
            item = router.attachment_store.upload_file(cid, data, filename or "attachment", key, declared_mime=mime, parse_timeout=remaining(deadline))
            kind = "file"
        parts.append({"type": kind, "attachment_id": item["attachment_id"]})
    return parts


def dingtalk_image(sender, spec, deadline):
    code = spec.get("download_code")
    if not isinstance(code, str) or not code:
        fail("图片缺少有效的钉钉下载凭据，请重新发送原图。")
    cached = (sender._access_token if sender._access_token and
              time.time() < sender._token_expires - 60 else "")
    params = {"robot_code": sender.robot_code, "download_code": code,
              "access_token": cached, "timeout": remaining(deadline)}
    if not cached:
        params.update(app_key=sender.config.dingtalk.app_key,
                      app_secret=sender.config.dingtalk.app_secret)
    # Neither credentials nor the download URL appear in argv, logs or files.
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("im_attachment_http.py"))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(input=json.dumps(params).encode(), timeout=remaining(deadline))
    except subprocess.TimeoutExpired:
        fail("图片下载超时，请重新发送原图。")
    finally:
        _kill_process(process)
    if process.returncode:
        fail("图片下载失败、已过期或超过 10 MiB，请重新发送原图。")
    try:
        header, data = output.split(b"\n", 1)
        mime = json.loads(header)["mime"]
    except (ValueError, KeyError, TypeError):
        fail("图片下载结果不完整，请重新发送原图。")
    if not isinstance(data, bytes) or len(data) > MAX_BYTES:
        fail("单个附件不能超过 10 MiB。", "image_too_large")
    return data, spec.get("name") or "attachment", mime


def _kill_process(process):
    # Include wrapper children, even if the CLI parent already exited.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()


def bounded_cli_read(argv, deadline):
    """One owned metadata command with a whole-process-group wall-clock bound."""
    limit = 1024 * 1024
    # A regular, unlinked scratch output also receives the OS file-size cap;
    # a malformed CLI response cannot accumulate unbounded bytes in a pipe.
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            [sys.executable, "-c", _LIMITED_EXEC, str(limit), *argv],
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            process.communicate(timeout=min(15, remaining(deadline)))
        except subprocess.TimeoutExpired:
            fail("原消息读取超时，请重新发送原图。")
        finally:
            _kill_process(process)
        if process.returncode or output.tell() > limit:
            fail("原消息读取失败或内容过大，请重新发送原图。")
        output.seek(0)
        return 0, output.read(limit).decode("utf-8"), ""


# Set resource limits in an exec launcher, not preexec_fn (the receiver has threads).
_LIMITED_EXEC = (
    "import os,resource,sys; "
    "n=int(sys.argv[1]); resource.setrlimit(resource.RLIMIT_FSIZE,(n,n)); "
    "os.execvp(sys.argv[2],sys.argv[2:])"
)


def bounded_cli_file(argv, file_dir, deadline):
    """CLI writes only into a private scratch cwd, bounded by OS file size/time.

    Callers supply the literal output basename 'attachment'. No CLI output path
    or callback filename is trusted as a path; a successful command must leave
    exactly one regular file inside this directory.
    """
    with tempfile.TemporaryDirectory(prefix="im-image-", dir=file_dir) as folder:
        process = subprocess.Popen(
            [sys.executable, "-c", _LIMITED_EXEC, str(MAX_BYTES), *argv],
            cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, _ = process.communicate(timeout=min(30, remaining(deadline)))
        except subprocess.TimeoutExpired:
            fail("图片下载超时，请重新发送原图。")
        finally:
            _kill_process(process)
        if process.returncode:
            fail("图片下载失败、已过期或超过 10 MiB，请重新发送原图。")
        paths = list(Path(folder).iterdir())
        if len(paths) != 1 or paths[0].is_symlink():
            fail("图片下载结果不完整，请重新发送原图。")
        fd = os.open(paths[0], os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_size <= MAX_BYTES:
                fail("单个附件不能超过 10 MiB。", "image_too_large")
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            fail("单张图片不能超过 10 MiB。", "image_too_large")
        try:
            result = json.loads(out)
        except (ValueError, TypeError):
            fail("图片下载返回格式无法确认。")
        return data, paths[0].name, result


_MEDIA = re.compile(r"(?i)\bmedia[_-]?id\s*[:=]\s*[\"']?([^\"'\s)\]}>,]+)")
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\((?:media[_-]?id[:=])?([@$][^\s()/\\]+)\)", re.I)
_MEDIA_DESCRIPTION = re.compile(r"\[图片\]|\[图片消息\]|<imageContent>|media[_-]?id\s*[:=]|file[_-]?id\s*[:=]", re.I)


def dws_message_loader(bot, message_id, chat_id, original_text):
    """The flattened DWS event has no media list; resolve just this owned row.

    resourceRefs is sorted by ID in DWS, so multiple images require their order
    to be recoverable from original message text. Unknown shapes fail closed.
    """
    def load(cid, *, deadline=None):
        deadline = _loader_deadline(bot.router, deadline)
        verify_owner = getattr(bot, "_verify_owner", None)
        def verify():
            if callable(verify_owner):
                verify_owner(runner=lambda args, **kwargs: bot._dws_run_bounded(args, deadline))
        verify()
        rc, output, _ = bot._dws_run_bounded([
            "chat", "+messages-mget", "--msg-ids", message_id,
            "--no-reactions", "--no-threads", "-f", "json"], deadline)
        if rc:
            fail("无法读取钉钉原消息以确认图片，请重新发送。")
        try:
            result = json.loads(output)
            rows = result["messages"]
        except (ValueError, TypeError, KeyError):
            fail("当前钉钉 CLI 未提供可核对的图片消息结构。")
        if (result.get("messagesComplete") is not True or result.get("failedCount", 0)
                or result.get("notFoundCount", 0) or not isinstance(rows, list) or len(rows) != 1):
            fail("钉钉原消息读取不完整，请重新发送原图。")
        row = rows[0]
        if (not isinstance(row, dict) or row.get("messageId") != message_id
                or row.get("conversationId") != chat_id):
            fail("无法确认图片与当前消息的归属。")
        refs = row.get("resourceRefs", [])
        if not isinstance(refs, list):
            fail()
        if not refs:
            kind = str(row.get("messageType", row.get("msgType", ""))).lower()
            if (kind in {"image", "picture", "file", "media", "audio", "video", "voice"}
                    or row.get("text") != original_text or _MEDIA_DESCRIPTION.search(original_text)):
                fail("钉钉未提供可读取的原图，请重新发送原图。")
            return [text_part(original_text)] if original_text else []
        by_id = {}
        for ref in refs:
            if not isinstance(ref, dict):
                fail()
            descriptor = ref.get("download") or {}
            args = descriptor.get("arguments") or {}
            rid = ref.get("resourceId")
            if (ref.get("type") not in {"mediaId", "fileId"} or not isinstance(rid, str) or not rid
                    or len(rid) > 1024 or any(c in rid for c in ("/", "\\", ":"))
                    or any(ord(c) < 32 for c in rid)
                    or descriptor.get("ready") is not True
                    or descriptor.get("shortcut") != "+messages-resource-download"
                    or args.get("type") != ref.get("type") or args.get("resource-id") != rid
                    or args.get("message-id") != message_id or args.get("open-conversation-id") != chat_id):
                fail("图片引用不属于当前消息，或缺少下载权限；请重新发送原图。")
            if rid in by_id:
                fail("图片引用重复且无法确认原顺序，请重新发送原图。")
            by_id[rid] = ref
        text = row.get("text")
        if not isinstance(text, str):
            fail()
        markers = [(m.start(), m.end(), m.group(1)) for m in _MARKDOWN_IMAGE.finditer(text)]
        for match in _MEDIA.finditer(text):
            if not any(start <= match.start() < end for start, end, _ in markers):
                markers.append((match.start(), match.end(), match.group(1)))
        markers.sort()
        if markers and {value for _, _, value in markers} != set(by_id):
            fail("无法核对原消息的全部图片和顺序，请重新发送原图。")
        if len(by_id) > 1 and not markers:
            fail("当前钉钉消息未提供多张图片的原始顺序，请分条发送原图。")
        specs, offset = [], 0
        for start, end, rid in markers:
            specs.append(text_part(text[offset:start]))
            specs.append({"type": "file", "resource_id": rid, "name": by_id[rid].get("name")})
            offset = end
        specs.append(text_part(text[offset:]))
        if not markers:
            rid = next(iter(by_id))
            specs.append({"type": "file", "resource_id": rid, "name": by_id[rid].get("name")})

        def download(spec, deadline):
            verify()
            data, _, downloaded = bounded_cli_file(bot._dws_base_args() + [
                "chat", "+messages-resource-download", "--type", by_id[spec["resource_id"]]["type"],
                "--resource-id", spec["resource_id"], "--message-id", message_id,
                "--open-conversation-id", chat_id, "--output", "attachment",
                "--retries", "0", "-f", "json"], bot.file_dir, deadline)
            if (not isinstance(downloaded, dict) or downloaded.get("messageId") != message_id
                    or downloaded.get("resourceId") != spec["resource_id"]
                    or downloaded.get("messageVerified") is not True):
                fail("无法核对图片下载结果的消息归属。")
            return data, spec.get("name") or "attachment", None
        return load_specs(bot.router, cid, f"dingtalk:{bot._profile}:{chat_id}:{message_id}",
                          specs, download, deadline)
    return load
