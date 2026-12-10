"""Loads and validates IM bridge configuration from config.yaml."""

from __future__ import annotations

import os
import json
import ipaddress
import re
import subprocess
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml


@dataclass
class Contact:
    alias: str = ""
    name: str = ""
    user_id: str = ""
    open_id: str = ""
    email: str = ""
    dept_id: str = ""
    chat_id: str = ""
    open_conversation_id: str = ""


@dataclass
class PersonalReplyRule:
    conversation_id: str = ""
    name: str = ""
    profile: str = ""
    user_id: str = ""
    user_name: str = ""
    open_dingtalk_id: str = ""

    @property
    def bot_instance(self):
        return "dws-personal:" + self.profile


@dataclass
class DingTalkConfig:
    enabled: bool = True
    mode: str = "dws"               # "dws" (personal account) or "stream" (enterprise bot)
    # DWS mode settings
    dws_path: str = "dws"          # path to dws executable
    profile: str = ""              # optional DWS profile (corpId:userId)
    unified_app_id: str = ""       # optional DWS credential lookup at startup (memory only)
    # Stream mode / file API settings (optional in DWS mode, needed for file upload/download)
    app_key: str = ""
    app_secret: str = ""
    robot_code: str = ""
    stream_topic: str = "/v1.0/im/bot/messages/get"
    event_keys: list = field(default_factory=lambda: [
        "user_im_message_receive_at",
        "user_im_message_receive_o2o_all",
    ])
    # Conversation allow-list for group chat filtering
    # Restrict groups; Stream direct messages separately require allowed_direct_users.
    allow_group_only: bool = False
    allowed_groups: list = field(default_factory=list)  # list of {conversation_id, name}
    allowed_direct_users: list = field(default_factory=list)  # {corp_id, user_id}; Stream DM allow-list
    # Only reply to messages that @mention us (in group chats)
    # When true, regular group chat messages without @mention are ignored.
    only_reply_when_mentioned: bool = False
    # Webhook robot: send replies as a custom group robot instead of current user
    # Get the token from the robot's webhook URL in group settings
    webhook_token: str = ""           # access_token from webhook URL
    webhook_conversation_id: str = ""  # explicit original-group binding for engineering outbox only
    webhook_robot_name: str = ""      # robot display name, used for @mention detection
    # Additional keywords to match for @mention detection (e.g. your own name)
    mention_keywords: list = field(default_factory=list)
    # Allow processing messages sent by the DWS account owner (self).
    # Useful when the owner wants to @ the robot to test in the group.
    # Webhook robot's own replies are always skipped to prevent loops.
    allow_self_messages: bool = False
    # Independent user-identity replies; empty leaves the existing receiver unchanged.
    personal_reply_rules: list[PersonalReplyRule] = field(default_factory=list)


@dataclass
class FeishuCommentConfig:
    enabled: bool = False
    bot_open_id: str = ""
    documents: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    agents: list[str] = field(default_factory=list)
    transport: str = "event"
    text_mention: str = ""
    all_mentions: bool = False
    reconcile_catalog: str = ""


@dataclass
class FeishuConfig:
    enabled: bool = True
    mode: str = "cli"                # "cli" (lark-cli, recommended) or "sdk" (lark-oapi, legacy)
    # lark-cli mode settings
    cli_path: str = "lark-cli"      # path to lark-cli executable
    profile: str = ""               # optional lark-cli profile
    send_as: str = ""               # outbound identity for lark-cli: "" (CLI default) | "bot" | "user"
    # SDK mode settings (legacy, needs app_id/app_secret from developer console)
    app_id: str = ""
    app_secret: str = ""
    websocket_enabled: bool = True
    events: list = field(default_factory=lambda: ["im.message.receive_v1"])
    # Conversation allow-list for group chat filtering
    # If allow_group_only is True, only messages from listed groups are processed
    allow_group_only: bool = False
    allowed_groups: list = field(default_factory=list)  # list of {chat_id, name}
    # Only reply to messages that @mention us (in group chats)
    # When true, regular group messages without @mention are ignored.
    only_reply_when_mentioned: bool = False
    private_only: bool = False
    owner_open_id: str = ""
    acknowledge_reaction: bool = False
    sender_display_names: dict[str, str] = field(default_factory=dict)
    comments: FeishuCommentConfig = field(default_factory=FeishuCommentConfig)


@dataclass
class CodexConfig:
    mode: str = "cli"
    cli_command: str = "codex"
    cli_args: list = field(default_factory=list)
    cli_working_dir: str = ""
    cli_timeout: int = 300
    cli_env: dict = field(default_factory=dict)
    api_base_url: str = ""
    api_key: str = ""
    api_endpoint: str = "/v1/chat/completions"


@dataclass
class AgentHTTPConfig:
    name: str = "http-agent"
    base_url: str = ""
    endpoint: str = "/v1/chat/completions"
    api_key: str = ""
    model: str = ""
    timeout: int = 300
    request_format: str = "openai"
    response_text_path: str = ""
    include_file_contents: bool = True
    extra_params: dict = field(default_factory=dict)


@dataclass
class DeepAgentsConfig:
    """Opt-in reception settings; credentials remain references until client startup."""
    model: str = ""
    base_url: str = ""
    api_key_env: str = ""
    api_key_file: str = ""
    model_timeout_seconds: float = 45
    turn_timeout_seconds: float = 55
    max_model_calls: int = 6
    max_tool_calls: int = 4
    max_engineering_submissions: int = 1
    max_output_tokens: int = 2048
    max_turn_output_tokens: int = 8192
    max_retries: int = 1
    history_messages: int = 60
    context_chars: int = 24000
    memory_commit_mode: str = "atomic"


@dataclass
class AgentConfig:
    type: str = "codex"
    http: AgentHTTPConfig = field(default_factory=AgentHTTPConfig)
    deepagents: DeepAgentsConfig = field(default_factory=DeepAgentsConfig)
    loop_enabled: bool = False
    topic_routing: bool = False


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8790
    file_storage: str = "./data/files"
    max_file_size_mb: int = 30
    long_reply_threshold: int = 2000
    reply_chunk_bytes: int = 3000


@dataclass
class ApiConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8791
    api_key: str = ""


@dataclass
class ContactsConfig:
    dingtalk: list[Contact] = field(default_factory=list)
    feishu: list[Contact] = field(default_factory=list)
    feishu_groups: list[Contact] = field(default_factory=list)
    dingtalk_groups: list[Contact] = field(default_factory=list)


@dataclass
class SessionConfig:
    enabled: bool = False
    db_path: str = "./data/im_bridge.db"
    heartbeat_interval: int = 15
    heartbeat_timeout: int = 60
    timezone: str = "Asia/Shanghai"
    page_size: int = 10
    multi_agent_mode: bool = False


@dataclass
class LoggingConfig:
    level: str = "info"
    file: str = "./logs/im-bridge.log"
    max_size_mb: int = 10
    backup_count: int = 5


@dataclass
class Config:
    dingtalk: DingTalkConfig = field(default_factory=DingTalkConfig)
    feishu: FeishuConfig = field(default_factory=FeishuConfig)
    codex: CodexConfig = field(default_factory=CodexConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    contacts: ContactsConfig = field(default_factory=ContactsConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    document_watch_root: str = ""
    document_watch_recipient: str = ""
    document_watch_python: str = ""
    source_path: Path | None = field(default=None, repr=False, compare=False)
    independent_feishu_config: str | None = None
    local_services: list = field(default_factory=list)
    memory_bridge_ports: list = field(default_factory=list)
    service_token_env: str = ""


def _parse_contacts(raw_list: list) -> list[Contact]:
    contacts: list[Contact] = []
    for item in raw_list or []:
        contacts.append(Contact(
            alias=item.get("alias", ""),
            name=item.get("name", ""),
            user_id=item.get("user_id", ""),
            open_id=item.get("open_id", ""),
            email=item.get("email", ""),
            dept_id=item.get("dept_id", ""),
            chat_id=item.get("chat_id", ""),
            open_conversation_id=item.get("open_conversation_id", ""),
        ))
    return contacts


def _valid_deepagents_url(value: str) -> bool:
    # urlsplit normalizes some control characters, so reject them before parsing.
    if any(character.isspace() or ord(character) < 32 for character in value):
        return False
    if "?" in value or "#" in value:
        return False
    try:
        url = urlsplit(value)
        if not url.hostname or url.username is not None or url.password is not None:
            return False
        if url.port is not None and not 1 <= url.port <= 65535:
            return False
        if url.scheme == "https":
            return True
        if url.scheme != "http":
            return False
        if url.hostname == "localhost":
            return True
        return ipaddress.ip_address(url.hostname).is_loopback
    except ValueError:
        return False


def validate_deepagents_config(config: DeepAgentsConfig, *, required: bool = True) -> list[str]:
    """Validate without reading credentials or echoing caller-supplied values.

    Inactive configurations may leave model, endpoint and credential references
    empty. Explicit Deep Agents startup must use the default required=True.
    """
    errors: list[str] = []
    if not isinstance(config, DeepAgentsConfig):
        return ["agent.deepagents must be a DeepAgentsConfig"]
    for name in ("model", "base_url", "api_key_env", "api_key_file"):
        value = getattr(config, name)
        if (not isinstance(value, str) or value != value.strip()
                or any(ord(character) < 32 or ord(character) == 127 for character in value)):
            errors.append(f"agent.deepagents.{name} must be a clean string")
    if not isinstance(config.memory_commit_mode, str) or config.memory_commit_mode not in {"atomic", "deferred"}:
        errors.append("agent.deepagents.memory_commit_mode must be atomic or deferred")
    if isinstance(config.model, str):
        if config.model and config.model not in {"qwen3.8-flash", "qwen3.8-max"}:
            errors.append("agent.deepagents.model is not supported by this release")
        elif required and not config.model:
            errors.append("agent.deepagents.model is required")
    if isinstance(config.base_url, str):
        if config.base_url and not _valid_deepagents_url(config.base_url):
            errors.append("agent.deepagents.base_url requires HTTPS or loopback HTTP without credentials, query or fragment")
        elif required and not config.base_url:
            errors.append("agent.deepagents.base_url is required")
    if (isinstance(config.api_key_env, str) and config.api_key_env
            and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", config.api_key_env)):
        errors.append("agent.deepagents.api_key_env must name an environment variable")
    if required and not config.api_key_env and not config.api_key_file:
        errors.append("agent.deepagents requires api_key_env or api_key_file")

    for name, maximum in (("model_timeout_seconds", 45), ("turn_timeout_seconds", 55)):
        value = getattr(config, name)
        if type(value) not in (int, float) or not 0 < value <= maximum:
            errors.append(f"agent.deepagents.{name} must be a positive number no greater than {maximum}")
    for name, minimum, maximum in (
        ("max_model_calls", 1, 6),
        ("max_tool_calls", 1, 4),
        ("max_engineering_submissions", 1, 1),
        ("max_output_tokens", 1, 2048),
        ("max_turn_output_tokens", 1, 8192),
        ("max_retries", 0, 1),
        ("history_messages", 1, 60),
        ("context_chars", 1, 24000),
    ):
        value = getattr(config, name)
        if type(value) is not int or not minimum <= value <= maximum:
            errors.append(f"agent.deepagents.{name} must be an integer between {minimum} and {maximum}")
    return errors


def _parse_deepagents_config(raw: Any, *, required: bool) -> DeepAgentsConfig:
    if not isinstance(raw, dict):
        raise ValueError("agent.deepagents must be a mapping")
    if set(raw) - {item.name for item in fields(DeepAgentsConfig)}:
        raise ValueError("agent.deepagents contains unsupported fields")
    config = DeepAgentsConfig(**raw)
    errors = validate_deepagents_config(config, required=required)
    if errors:
        raise ValueError("; ".join(errors))
    return config


class LoopProfileError(ValueError):
    """The CyberSAM process cannot route this configured backend through its loop."""


def load_config(config_path: str | Path | None = None, *, resolve_credentials: bool = True) -> Config:
    if config_path is None:
        project_root = Path(__file__).resolve().parent.parent
        config_path = project_root / "config.yaml"

    with open(config_path, "r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f)

    dt_raw = raw.get("dingtalk", {})
    fs_raw = raw.get("feishu", {})
    cx_raw = raw.get("codex", {})
    ag_raw = raw.get("agent", {})
    sv_raw = raw.get("server", {})
    api_raw = raw.get("api", {})
    ct_raw = raw.get("contacts", {})
    ss_raw = raw.get("session", {})
    lg_raw = raw.get("logging", {})

    config = Config(source_path=Path(config_path).resolve())
    config.dingtalk = DingTalkConfig(
        enabled=dt_raw.get("enabled", True),
        mode=dt_raw.get("mode", "dws"),
        dws_path=dt_raw.get("dws_path", "dws"),
        profile=dt_raw.get("profile", ""),
        unified_app_id=dt_raw.get("unified_app_id", ""),
        app_key=os.environ.get("DINGTALK_CLIENT_ID") or dt_raw.get("app_key", ""),
        app_secret=os.environ.get("DINGTALK_CLIENT_SECRET") or dt_raw.get("app_secret", ""),
        robot_code=(os.environ.get("DINGTALK_ROBOT_CODE") or dt_raw.get("robot_code")
                    or os.environ.get("DINGTALK_CLIENT_ID") or dt_raw.get("app_key", "")),
        stream_topic=dt_raw.get("stream", {}).get("topic", "/v1.0/im/bot/messages/get"),
        event_keys=dt_raw.get("event_keys", [
            "user_im_message_receive_at",
            "user_im_message_receive_o2o_all",
        ]),
        allow_group_only=dt_raw.get("allow_group_only", False),
        allowed_groups=dt_raw.get("allowed_groups", []),
        allowed_direct_users=dt_raw.get("allowed_direct_users", []) or [],
        only_reply_when_mentioned=dt_raw.get("only_reply_when_mentioned", False),
        webhook_token=dt_raw.get("webhook_token", ""),
        webhook_conversation_id=dt_raw.get("webhook_conversation_id", ""),
        webhook_robot_name=dt_raw.get("webhook_robot_name", ""),
        mention_keywords=dt_raw.get("mention_keywords", []),
        allow_self_messages=dt_raw.get("allow_self_messages", False),
        personal_reply_rules=[PersonalReplyRule(**rule)
                              for rule in dt_raw.get("personal_reply_rules", []) or []],
    )
    comments = fs_raw.get("comments") or {}
    config.feishu = FeishuConfig(
        enabled=fs_raw.get("enabled", True),
        mode=fs_raw.get("mode", "cli"),
        cli_path=fs_raw.get("cli_path", "lark-cli"),
        profile=fs_raw.get("profile", ""),
        send_as=fs_raw.get("send_as", ""),
        app_id=fs_raw.get("app_id", ""),
        app_secret=fs_raw.get("app_secret", ""),
        websocket_enabled=fs_raw.get("websocket", {}).get("enabled", True),
        events=fs_raw.get("events", ["im.message.receive_v1"]),
        allow_group_only=fs_raw.get("allow_group_only", False),
        allowed_groups=fs_raw.get("allowed_groups", []),
        only_reply_when_mentioned=fs_raw.get("only_reply_when_mentioned", False),
        private_only=fs_raw.get("private_only", False),
        owner_open_id=fs_raw.get("owner_open_id", ""),
        acknowledge_reaction=fs_raw.get("acknowledge_reaction") is True,
        sender_display_names=(fs_raw["sender_display_names"]
                              if isinstance(fs_raw.get("sender_display_names"), dict) else {}),
        comments=FeishuCommentConfig(
            enabled=comments.get("enabled", False),
            bot_open_id=comments.get("bot_open_id", ""),
            documents=comments.get("documents", []),
            authors=comments.get("authors", []),
            agents=comments.get("agents", []),
            transport=comments.get("transport", "event"),
            reconcile_catalog=comments.get("reconcile_catalog", ""),
            all_mentions=comments.get("all_mentions", False),
            text_mention=comments.get("text_mention", ""),
        ),
    )
    cli_raw = cx_raw.get("cli", {})
    api_raw_codex = cx_raw.get("api", {})
    config.codex = CodexConfig(
        mode=cx_raw.get("mode", "cli"),
        cli_command=cli_raw.get("command", "codex"),
        cli_args=cli_raw.get("args", []),
        cli_working_dir=cli_raw.get("working_dir", ""),
        cli_timeout=cli_raw.get("timeout", 300),
        cli_env=cli_raw.get("env") or {},
        api_base_url=api_raw_codex.get("base_url", ""),
        api_key=api_raw_codex.get("api_key", ""),
        api_endpoint=api_raw_codex.get("endpoint", "/v1/chat/completions"),
    )
    http_raw = ag_raw.get("http", {})
    agent_type = ag_raw.get("type", "codex")
    if isinstance(agent_type, str) and agent_type.lower() == "deepagents":
        raise ValueError("agent.type=deepagents is not included in the CyberSAM open-source edition; "
                         "use codex with loop_enabled (DeepSeek reception) or http")
    deepagents_config = _parse_deepagents_config(
        ag_raw.get("deepagents", {}),
        required=isinstance(agent_type, str) and agent_type.lower() == "deepagents",
    )
    cli_profile = isinstance(agent_type, str) and agent_type.lower() == "codex" and config.codex.mode == "cli"
    loop_enabled = ag_raw.get("loop_enabled", cli_profile)
    if type(loop_enabled) is not bool:
        raise ValueError("agent.loop_enabled must be a boolean")
    if loop_enabled and not cli_profile:
        raise LoopProfileError("CyberSAM Agent Loop 需要 Codex CLI 配置，请使用 agent.type=codex 和 codex.mode=cli。")
    topic_routing = ag_raw.get("topic_routing", loop_enabled)
    if type(topic_routing) is not bool:
        raise ValueError("agent.topic_routing must be a boolean")
    config.agent = AgentConfig(
        topic_routing=loop_enabled and topic_routing,
        loop_enabled=loop_enabled,
        type=agent_type,
        http=AgentHTTPConfig(
            name=http_raw.get("name", "http-agent"),
            base_url=http_raw.get("base_url", ""),
            endpoint=http_raw.get("endpoint", "/v1/chat/completions"),
            api_key=http_raw.get("api_key", ""),
            model=http_raw.get("model", ""),
            timeout=http_raw.get("timeout", 300),
            request_format=http_raw.get("request_format", "openai"),
            response_text_path=http_raw.get("response_text_path", ""),
            include_file_contents=http_raw.get("include_file_contents", True),
            extra_params=http_raw.get("extra_params", {}),
        ),
        deepagents=deepagents_config,
    )
    config.server = ServerConfig(
        host=sv_raw.get("host", "127.0.0.1"),
        port=sv_raw.get("port", 8790),
        file_storage=sv_raw.get("file_storage", "./data/files"),
        max_file_size_mb=sv_raw.get("max_file_size_mb", 30),
        long_reply_threshold=sv_raw.get("long_reply_threshold", 2000),
        reply_chunk_bytes=sv_raw.get("reply_chunk_bytes", 3000),
    )
    config.api = ApiConfig(
        enabled=api_raw.get("enabled", True),
        host=api_raw.get("host", "127.0.0.1"),
        port=api_raw.get("port", 8791),
        api_key=api_raw.get("api_key", ""),
    )
    config.contacts = ContactsConfig(
        dingtalk=_parse_contacts(ct_raw.get("dingtalk", [])),
        feishu=_parse_contacts(ct_raw.get("feishu", [])),
        feishu_groups=_parse_contacts(ct_raw.get("feishu_groups", [])),
        dingtalk_groups=_parse_contacts(ct_raw.get("dingtalk_groups", [])),
    )
    config.logging = LoggingConfig(
        level=lg_raw.get("level", "info"),
        file=lg_raw.get("file", "./logs/im-bridge.log"),
        max_size_mb=lg_raw.get("max_size_mb", 10),
        backup_count=lg_raw.get("backup_count", 5),
    )
    config.session = SessionConfig(
        enabled=ss_raw.get("enabled", False),
        db_path=ss_raw.get("db_path", "./data/im_bridge.db"),
        heartbeat_interval=ss_raw.get("heartbeat_interval", 15),
        heartbeat_timeout=ss_raw.get("heartbeat_timeout", 60),
        timezone=ss_raw.get("timezone", "Asia/Shanghai"),
        page_size=ss_raw.get("page_size", 10),
        multi_agent_mode=ss_raw.get("multi_agent_mode", False),
    )
    watch = raw.get("document_watch") or {}
    config.document_watch_root = watch.get("root", "")
    config.document_watch_recipient = watch.get("recipient", "")
    config.document_watch_python = watch.get("python", "")
    desktop = raw.get("desktop") or {}
    config.independent_feishu_config = desktop.get("independent_feishu_config")
    config.local_services = desktop.get("local_services", [])
    config.service_token_env = desktop.get("service_token_env", "")
    inherited = os.environ.get("CYBERSAM_RECEIVER_MEMORY")
    if inherited and not config.local_services:
        try:
            profile = json.loads(inherited)
            name, ports = profile["token_env"], profile["ports"]
            if (not re.fullmatch(r"[A-Z][A-Z0-9_]*_TOKEN",name) or name=="HARNESS_DESKTOP_TOKEN"
                    or not isinstance(ports,list) or not all(source in {"cybersam","dsh","trae","codex"}
                    and type(port) is int and 0<port<65536 for source,port in ports)):
                raise ValueError
            config.memory_bridge_ports = ports
            config.service_token_env = name
        except (TypeError,KeyError,ValueError):
            raise ValueError("桌面传入的本机记忆桥配置无效。") from None
    if resolve_credentials:
        resolve_dingtalk_credentials(config.dingtalk)
    return config


def resolve_dingtalk_credentials(config: DingTalkConfig) -> None:
    """Fetch the selected app's credentials without putting secrets on disk or argv."""
    if (not config.enabled or config.mode != "stream" or not config.unified_app_id
            or (config.app_key and config.app_secret)):
        return
    cmd = [config.dws_path or "dws"]
    if config.profile:
        cmd += ["--profile", config.profile]
    cmd += ["dev", "app", "credentials", "get", "--unified-app-id",
            config.unified_app_id, "--format", "json"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        obj = json.loads(result.stdout)
        data = obj.get("data") or {}
        key = data.get("clientId") or data.get("appKey")
        secret = data.get("clientSecret") or data.get("appSecret")
        if result.returncode or obj.get("ok") is not True or not key or not secret:
            raise ValueError("Credential lookup failed")
        if config.app_key and config.app_key != key:
            raise ValueError("Configured Client ID does not match the selected app")
        config.app_key = key
        config.app_secret = secret
        config.robot_code = config.robot_code or key
    except Exception:
        raise ValueError("Unable to load DingTalk app credentials; check DWS login and app access") from None


def validate_api_listener(config: ApiConfig) -> list[str]:
    if not isinstance(config.api_key, str) or (config.api_key and not config.api_key.strip()):
        return ["api.api_key must be a non-blank string when configured"]
    if config.api_key or config.host == "localhost":
        return []
    try:
        if ipaddress.ip_address(config.host).is_loopback:
            return []
    except ValueError:
        pass
    return ["api.api_key is required for non-loopback listeners"]


def validate_config(config: Config) -> list[str]:
    errors = validate_api_listener(config.api) if config.api.enabled else []
    if isinstance(config.agent.type, str) and config.agent.type.lower() == "deepagents":
        errors.extend(validate_deepagents_config(config.agent.deepagents))
    if config.dingtalk.enabled:
        if config.dingtalk.mode not in ("dws", "stream"):
            errors.append("dingtalk.mode must be dws or stream")
        if config.dingtalk.mode == "stream":
            if not config.dingtalk.app_key:
                errors.append("dingtalk.app_key is required when mode=stream")
            if not config.dingtalk.app_secret:
                errors.append("dingtalk.app_secret is required when mode=stream")
        # DWS mode: app_key/app_secret optional (only for file API)
        seen = set()
        owners = {}
        for rule in config.dingtalk.personal_reply_rules:
            if config.dingtalk.mode != "stream":
                errors.append("personal_reply_rules requires dingtalk.mode=stream")
            if any(not isinstance(getattr(rule, key), str) or not getattr(rule, key).strip()
                   for key in ("conversation_id", "profile", "user_id", "user_name", "open_dingtalk_id")):
                errors.append("personal_reply_rules requires group and verified owner identity")
                continue
            if not rule.profile.endswith(":" + rule.user_id):
                errors.append("personal_reply_rules profile must match user_id")
            if rule.conversation_id in seen:
                errors.append("personal_reply_rules contains duplicate group")
            seen.add(rule.conversation_id)
            owner = (rule.user_id, rule.user_name, rule.open_dingtalk_id)
            if rule.profile in owners and owners[rule.profile] != owner:
                errors.append("personal_reply_rules owner must be consistent within one profile")
            owners[rule.profile] = owner
    if config.feishu.enabled:
        if config.feishu.private_only and not (
            isinstance(config.feishu.owner_open_id, str)
            and re.fullmatch(r"ou_[A-Za-z0-9_-]{1,100}", config.feishu.owner_open_id)
        ):
            errors.append("feishu.private_only requires feishu.owner_open_id")
        if config.feishu.mode == "sdk":
            if not config.feishu.app_id:
                errors.append("feishu.app_id is required when mode=sdk")
            if not config.feishu.app_secret:
                errors.append("feishu.app_secret is required when mode=sdk")
        # cli mode: app_id/app_secret not needed
    comments = config.feishu.comments
    if type(comments.enabled) is not bool:
        errors.append("feishu.comments.enabled must be true or false")
    elif comments.enabled:
        if config.feishu.mode != "cli":
            errors.append("feishu.comments requires Feishu CLI mode")
        if config.agent.type.lower() != "codex" or config.codex.mode != "cli":
            errors.append("feishu.comments requires the cyberSAM desktop Agent settings (Codex CLI base)")
        if comments.transport not in ("event", "poll"):
            errors.append("feishu.comments.transport must be event or poll")
        if type(comments.all_mentions) is not bool or (comments.all_mentions and comments.transport != "event"):
            errors.append("feishu.comments.all_mentions requires a boolean and event transport when enabled")
        if not isinstance(comments.reconcile_catalog, str) or (comments.reconcile_catalog and not Path(comments.reconcile_catalog).is_absolute()):
            errors.append("feishu.comments.reconcile_catalog must be an absolute database path")
        mention = comments.text_mention
        if not isinstance(mention, str) or (
            mention and (comments.transport != "poll" or not re.fullmatch(r"@[A-Za-z0-9_-]{1,40}", mention))
        ):
            errors.append("feishu.comments.text_mention must be an optional @alias in poll mode")
        if not isinstance(comments.bot_open_id, str) or not re.fullmatch(r"ou_[A-Za-z0-9_-]{1,100}", comments.bot_open_id):
            errors.append("feishu.comments.bot_open_id must be the bot's open ID in this app")
        for name, pattern in (("documents", r"[A-Za-z0-9]{1,100}"),
                              ("authors", r"ou_[A-Za-z0-9_-]{1,100}"),
                              ("agents", r"[A-Za-z0-9_-]{1,64}")):
            values = getattr(comments, name)
            if not isinstance(values, list) or (not values and (name == "agents" or not comments.all_mentions)) or any(
                not isinstance(value, str) or not re.fullmatch(pattern, value) for value in values
            ):
                errors.append(f"feishu.comments.{name} must contain explicit IDs")
    return errors


def resolve_contact(config: Config, platform: str, target: str, is_group: bool = False) -> Contact | None:
    """Resolve a target string (alias, name, or ID) to a Contact."""
    contacts_list: list[Contact] = []
    if platform == "dingtalk":
        contacts_list = config.contacts.dingtalk_groups if is_group else config.contacts.dingtalk
    elif platform == "feishu":
        contacts_list = config.contacts.feishu_groups if is_group else config.contacts.feishu

    for c in contacts_list:
        if target in (c.alias, c.name, c.user_id, c.open_id, c.chat_id, c.open_conversation_id):
            return c

    # If no match in contacts, treat target as a raw ID
    if is_group:
        if platform == "feishu" and target.startswith("oc_"):
            return Contact(chat_id=target, name=target)
        if platform == "dingtalk" and target.startswith("cid"):
            return Contact(open_conversation_id=target, name=target)
    else:
        if platform == "feishu" and target.startswith("ou_"):
            return Contact(open_id=target, name=target)
        if platform == "dingtalk":
            return Contact(user_id=target, name=target)

    return None
