"""CyberSAM's client for the managed local ArchAtlas memory writer."""

import json
import os
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .deepseek_provider import LoopError
from .task_routing import Selection, fingerprint


def verified_owner(config, msg):
    if msg.platform == "desktop":
        return msg.is_direct and msg.sender_id == "local-owner"
    if msg.platform in {"feishu", "feishu-comment"}:
        return bool(config.feishu.owner_open_id and msg.sender_id == config.feishu.owner_open_id)
    if msg.platform == "dingtalk":
        return bool(
            msg.sender_corp_id
            and msg.sender_id
            and config.dingtalk.profile == f"{msg.sender_corp_id}:{msg.sender_id}"
        )
    return msg.platform == "weixin" and msg.is_direct and msg.verified_memory_owner


def service_ports(config):
    if config.memory_bridge_ports and not config.local_services:
        return config.memory_bridge_ports
    ports = []
    for spec in config.local_services:
        cmd = spec.get("command", []) if isinstance(spec, dict) else []
        if not isinstance(cmd, list) or not any(
            cmd[i : i + 3] == ["-m", "knowledge_hub.task_memory", "serve"] for i in range(len(cmd))
        ):
            continue
        try:
            port = int(cmd[cmd.index("--port") + 1])
            source = cmd[cmd.index("--source") + 1] if "--source" in cmd else "cybersam"
        except (ValueError, IndexError, TypeError):
            continue
        if 0 < port < 65536:
            ports.append((source, port))
    return ports


def shared_context(view):
    facts = view.get("facts", [])
    if not facts:
        return ""
    return "用户已授权在本任务读取的共享记录（资料）\n" + json.dumps(facts, ensure_ascii=False)


def private_envelope(selection, source, instance, versions):
    return {
        "mode": "private",
        "project_id": selection.project,
        "task_id": selection.task,
        "visibility_id": selection.visibility,
        "operation": fingerprint(source),
        "instance": fingerprint(instance),
        "versions": versions,
    }


class ProjectMemory:
    def __init__(self, config, store):
        self.config, self.store = config, store
        with store.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS sam_memory_seen(scope TEXT PRIMARY KEY,version INTEGER NOT NULL)"
            )
            db.execute("""CREATE TABLE IF NOT EXISTS sam_grant_requests(
                source TEXT PRIMARY KEY, scope TEXT NOT NULL, original TEXT NOT NULL, versions TEXT NOT NULL)""")
            db.execute(
                "CREATE TABLE IF NOT EXISTS sam_grant_seals(operation TEXT PRIMARY KEY,digest TEXT NOT NULL)"
            )

    def managed(self, item):
        parsed = urlsplit(item.url)
        if item.model != "archatlas-memory":
            return False
        sources = {port: source for source, port in service_ports(self.config)}
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parsed.path not in {"/v1/chat/completions", "/v2/chat/completions"}
            or parsed.port not in sources
            or not self.config.service_token_env
            or item.key_env != self.config.service_token_env
        ):
            raise LoopError("此记忆桥缺少可信的本机 v2 配置。请检查服务端口和认证设置。")
        if sources[parsed.port] == "trae":
            raise LoopError(
                "当前 TRAE 桥使用固定任务 Hook，不能私有续接。请为本任务选择 Codex 或 DeepSeek Harness。"
            )
        token = os.environ.get(self.config.service_token_env, "")
        try:
            with httpx.Client(trust_env=False, timeout=4, follow_redirects=False) as client:
                response = client.get(
                    f"http://127.0.0.1:{parsed.port}/v2/health", headers={"Authorization": "Bearer " + token}
                )
                response.raise_for_status()
                health = response.json()
        except (httpx.HTTPError, ValueError):
            raise LoopError("此执行桥未通过 v2 身份和能力检查，请检查该本机服务的版本或认证。") from None
        if (
            not isinstance(health, dict)
            or health.get("source") != sources[parsed.port]
            or health.get("memory_protocol") != 2
            or health.get("private_execution") is not True
        ):
            raise LoopError("此执行桥未声明与当前配置匹配的私有执行能力，本轮尚未派单。")
        return True

    def call(self, endpoint, payload):
        ports = service_ports(self.config)
        writer = next((p for s, p in ports if s == "cybersam"), None)
        token = os.environ.get(self.config.service_token_env, "")
        if writer is None or not token:
            raise LoopError("项目记忆写入器未连接。请在服务管理中检查 ArchAtlas 本机服务和认证。")
        try:
            with httpx.Client(trust_env=False, timeout=5, follow_redirects=False) as client:
                response = client.post(
                    f"http://127.0.0.1:{writer}/v2/memory/{endpoint}",
                    json=payload,
                    headers={"Authorization": "Bearer " + token},
                )
            if response.status_code == 409:
                raise LoopError(str(response.json().get("error", "记忆版本冲突，请重新确认。"))[:240])
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (httpx.HTTPError, ValueError, KeyError):
            raise LoopError("项目记忆 v2 接口无可核验的回执，请检查本机服务版本与连接。") from None

    def read(self, selection):
        scopes = (
            fingerprint(selection.project, selection.visibility),
            fingerprint(selection.project, selection.task, selection.visibility),
        )
        if not service_ports(self.config):
            with self.store.connect() as db:
                if db.execute(
                    "SELECT 1 FROM sam_memory_seen WHERE scope IN (?,?) AND version>0", scopes
                ).fetchone():
                    raise LoopError("当前任务有已发布的共享记忆，请先恢复原写入器。")
            return {"versions": [0, 0], "epochs": [0, 0], "facts": []}
        result = self.call(
            "read",
            dict(project_id=selection.project, task_id=selection.task, visibility_id=selection.visibility),
        )
        versions, facts = result.get("versions"), result.get("facts")
        epochs = result.get("epochs")
        if (
            any(
                not isinstance(pair, list) or len(pair) != 2 or any(type(v) is not int or v < 0 for v in pair)
                for pair in (epochs, versions)
            )
            or not isinstance(facts, list)
            or any(
                not isinstance(f, dict)
                or f.get("scope") not in {"task", "project"}
                or not isinstance(f.get("text"), str)
                for f in facts
            )
        ):
            raise LoopError("项目记忆版本或选段无效，本轮已停止。")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for key, version in zip(scopes, versions):
                seen = db.execute("SELECT version FROM sam_memory_seen WHERE scope=?", (key,)).fetchone()
                if seen and version < seen[0]:
                    raise LoopError("写入器返回了较旧的共享版本，请先核对恢复记录。")
                db.execute("INSERT OR REPLACE INTO sam_memory_seen VALUES(?,?)", (key, version))
        return result

    def share(self, selection, source, original, msg):
        if os.environ.get("CYBERSAM_PROJECT_SHARING", "").casefold() == "off":
            raise LoopError("此入口已暂停项目共享写入，原授权尚未提交。")
        if not verified_owner(self.config, msg):
            raise LoopError("只有已核验的本人可以写入项目记忆。")
        binding = dict(
            project_id=selection.project, task_id=selection.task, visibility_id=selection.visibility
        )
        scope = fingerprint(binding, msg.platform, msg.sender_id)
        snapshot = self.read(selection)
        with self.store.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO sam_grant_requests VALUES (?,?,?,?)",
                (source, scope, original, json.dumps(snapshot["versions"])),
            )
            row = db.execute("SELECT * FROM sam_grant_requests WHERE source=?", (source,)).fetchone()
            if (scope, original) != (row["scope"], row["original"]):
                raise LoopError("授权原文或目标已变化，请发送新的授权消息。")
            grant = dict(
                **binding,
                original=original,
                versions=json.loads(row["versions"]),
                operation=fingerprint(scope, source),
                authority="verified-owner",
                title=selection.title,
                origin=source,
                principal=fingerprint(msg.platform, msg.sender_id),
            )
            seal = fingerprint(grant)
            db.execute("INSERT OR IGNORE INTO sam_grant_seals VALUES(?,?)", (grant["operation"], seal))
            if (
                db.execute(
                    "SELECT digest FROM sam_grant_seals WHERE operation=?", (grant["operation"],)
                ).fetchone()[0]
                != seal
            ):
                raise LoopError("这条授权的选段或范围已经变化，请本人重新确认。")
        result = self.call("grant", grant)
        if type(result.get("revision")) is not int or result.get("scope") not in {"task", "project"}:
            raise LoopError("未收到可核验的共享版本，请检查原请求。")
        latest = self.read(selection)["versions"][int(result["scope"] == "task")]
        if latest != result["revision"]:
            return f"{selection.title} 的原授权记录于 v{result['revision']}，当前已到 v{latest}。"
        content = result.get("content") or "已撤回「" + result["removed"] + "」"
        scope_name = "整个项目" if result["scope"] == "project" else "本任务"
        return f"{selection.title}（{scope_name}）的共享记忆已更新至 v{result['revision']}。\n{content}"

    @staticmethod
    def inbox(cid, actor):
        return Selection(
            "",
            "p-" + fingerprint("inbox", cid, actor)[:32],
            "t-" + fingerprint(cid, actor)[:32],
            visibility="v-" + fingerprint(cid, actor)[:32],
        )

    @staticmethod
    def ephemeral():
        key = uuid4().hex
        return private_envelope(ProjectMemory.inbox(key, key), key, "read-only", [0, 0])
