"""Independent, explicitly addressed checkpoints for the P3 reception boundary.

The business store remains authoritative. Callers hold ``lock(cid)`` across
claim, run/recover and the business CAS commit. This graph persists one complete
bounded reception invocation, not partial Deep Agent model/tool execution.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import TypedDict

try:
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.graph import END, START, StateGraph
    from langsmith import tracing_context
except ImportError:
    SqliteSaver = None
    END = START = StateGraph = tracing_context = None

from .channel_status import process_started
from .output_guard import _CONFIG_OUTPUT


STATE_SCHEMA_VERSION = 1
MAX_STATE_BYTES = 512 * 1024
MAX_MEMORY_BYTES = 64 * 1024
MAX_MESSAGES = 128
# SQLite's POSIX locks belong to the process: closing any raw descriptor for an
# already-open DB can release another SQLite connection's locks. Only a first
# exclusive creation may use a raw descriptor. Serialize that very short creation
# so another local connection cannot open the new inode before we close it.
_DATABASE_CREATION_LOCK = threading.Lock()
TERMINAL_STATUSES = frozenset({"answered", "awaiting_user", "engineering_simulated", "engineering_queued"})
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\bBearer\s+\S+|(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|password|authorization)\s*[\"']?\s*[:=]\s*\S+"
    r"|data:[^\s,]*;base64,|https?://[^\s/@:]+:[^\s/@]+@"
    r"|[?&](?:token|access_token|signature|x-amz-signature|x-oss-signature)=",
    re.I,
)
_BINARY_TEXT = re.compile(r"[A-Za-z0-9+/]{1024,}={0,2}\Z")
_IMAGE_BASE64 = re.compile(r"(?:iVBORw0KGgo|/9j/|UklGR)[A-Za-z0-9+/]{16,}={0,2}\Z")
_FORBIDDEN_KEYS = frozenset({"api_key", "apikey", "access_token", "refresh_token",
    "client_secret", "app_secret", "password", "authorization", "base64", "image_url",
    "input_image", "image_data", "secret_key", "private_key"})


class CheckpointError(ValueError):
    """A safe checkpoint failure without model content or credentials."""


class ConversationBusy(CheckpointError):
    pass


class OwnerNotDead(CheckpointError):
    pass


class CheckpointInvocationError(CheckpointError):
    pass


def owner_is_dead(pid, started):
    """Only absence or a positively different PID/start identity proves death."""
    if type(pid) is not int or pid <= 0 or not isinstance(started, str) or not started:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    try:
        observed = process_started(pid)
    except Exception:
        return False
    return bool(observed and observed != started)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _safe_json(value, *, limit=MAX_STATE_BYTES):
    """Reject objects, inline media and recognizable secrets before serialization."""
    count = 0

    def walk(item, depth=0):
        nonlocal count
        count += 1
        if depth > 24 or count > 30000:
            raise CheckpointError("checkpoint JSON exceeds structural limits")
        if item is None or type(item) in (bool, int):
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) is str:
            if (len(item) > limit or _SECRET.search(item) or _CONFIG_OUTPUT.search(item)
                    or _BINARY_TEXT.fullmatch(item)
                    or _IMAGE_BASE64.fullmatch(item)
                    or any(ord(char) < 32 and char not in "\n\r\t" for char in item)):
                raise CheckpointError("checkpoint contains unsafe text")
            return
        if type(item) is list:
            for child in item:
                walk(child, depth + 1)
            return
        if type(item) is dict:
            for key, child in item.items():
                if (type(key) is not str or key.lower().replace("-", "_") in _FORBIDDEN_KEYS):
                    raise CheckpointError("checkpoint contains a forbidden field")
                walk(key, depth + 1)
                walk(child, depth + 1)
            return
        raise CheckpointError("checkpoint must contain plain JSON values")

    walk(value)
    encoded = _json(value)
    if len(encoded.encode("utf-8")) > limit:
        raise CheckpointError("checkpoint exceeds byte budget")
    return json.loads(encoded)


def validate_public_result(result):
    result = _safe_json(result, limit=64 * 1024)
    if type(result) is not dict:
        raise CheckpointError("checkpoint has no public result")
    status = result.get("status", result.get("reception_status"))
    if (status not in TERMINAL_STATUSES
            or ("status" in result and "reception_status" in result
                and result["status"] != result["reception_status"])
            or result.get("success", True) is not True
            or not isinstance(result.get("text"), str) or not result["text"].strip()
            or len(result["text"]) > 12000
            or any(result.get(key) for key in ("files", "task_id", "native_session_id"))):
        raise CheckpointError("checkpoint result is not a valid reception terminal")
    job_id = result.get("job_id", "")
    if bool(job_id) != (status == "engineering_queued") or (job_id and
            (not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", job_id))):
        raise CheckpointError("checkpoint has no valid engineering receipt")
    update_id = result.get("context_update_id", "")
    if update_id and (status != "answered" or not isinstance(update_id, str)
                      or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", update_id)):
        raise CheckpointError("checkpoint has no valid context update receipt")
    return result


def _messages(messages):
    if type(messages) is not list or len(messages) > MAX_MESSAGES:
        raise CheckpointError("checkpoint message budget exceeded")
    outstanding, seen = set(), set()
    for message in messages:
        if type(message) is not dict or message.get("role") not in {"user", "assistant", "tool", "system"}:
            raise CheckpointError("checkpoint message role is invalid")
        role = message["role"]
        if message.get("invalid_tool_calls"):
            raise CheckpointError("checkpoint contains invalid tool calls")
        if outstanding and role != "tool":
            raise CheckpointError("checkpoint has unclosed tool calls")
        content = message.get("content", "")
        if not isinstance(content, (str, list)):
            raise CheckpointError("checkpoint message content is invalid")
        if isinstance(content, list):
            for block in content:
                if type(block) is not dict or block.get("type") not in {"text", "image_ref", "file_ref"}:
                    raise CheckpointError("checkpoint media must be an attachment reference")
                if block["type"] == "text" and not isinstance(block.get("text"), str):
                    raise CheckpointError("checkpoint text block is invalid")
                if block["type"] in {"image_ref", "file_ref"} and (
                        role not in {"user", "tool"} or set(block) != {"type", "attachment_id"}
                        or not isinstance(block["attachment_id"], str) or not block["attachment_id"]):
                    raise CheckpointError("checkpoint image reference is invalid")
        calls = message.get("tool_calls", [])
        if type(calls) is not list or (calls and role != "assistant"):
            raise CheckpointError("checkpoint tool calls are invalid")
        for call in calls:
            identifier = call.get("id") if type(call) is dict else None
            if (not isinstance(identifier, str) or not identifier or identifier in seen
                    or not isinstance(call.get("name"), str) or not call["name"]
                    or type(call.get("args")) is not dict):
                raise CheckpointError("checkpoint tool call identity is invalid")
            outstanding.add(identifier)
            seen.add(identifier)
        if role == "tool":
            identifier = message.get("tool_call_id")
            if not isinstance(identifier, str) or identifier not in outstanding:
                raise CheckpointError("checkpoint tool result has no matching call")
            outstanding.remove(identifier)
    if outstanding:
        raise CheckpointError("checkpoint has unclosed tool calls")
    return messages


def _payload(value):
    value = _safe_json(value)
    if type(value) is not dict or set(value) != {"result", "memory", "messages"}:
        raise CheckpointError("checkpoint invocation payload is invalid")
    value["result"] = validate_public_result(value["result"])
    if type(value["memory"]) is not dict:
        raise CheckpointError("checkpoint memory must be a JSON object")
    _safe_json(value["memory"], limit=MAX_MEMORY_BYTES)
    _messages(value["messages"])
    return value


@dataclass(frozen=True)
class VerifiedCheckpoint:
    checkpoint_id: str
    provenance: dict
    result: dict
    memory: dict
    messages: list

    def to_dict(self):
        return _safe_json(dict(checkpoint_id=self.checkpoint_id, provenance=self.provenance,
                              result=self.result, memory=self.memory, messages=self.messages))


@dataclass
class _ConversationLock:
    store: object
    cid: str
    pid: int
    descriptor: int
    active: bool = True


class _State(TypedDict):
    provenance: dict
    phase: str
    result: dict
    memory: dict
    messages: list


class ReceptionCheckpointStore:
    def __init__(self, path, *, lock_dir=None, state_schema_version=STATE_SCHEMA_VERSION):
        if type(state_schema_version) is not int or state_schema_version != STATE_SCHEMA_VERSION:
            raise CheckpointError("unsupported checkpoint schema version")
        self.path = Path(path)
        self.lock_dir = Path(lock_dir) if lock_dir is not None else self.path.with_suffix(".locks")
        self.schema_version = state_schema_version
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    @contextmanager
    def lock(self, cid, *, blocking=False):
        if not isinstance(cid, str) or not cid or len(cid) > 512:
            raise CheckpointError("invalid checkpoint conversation identity")
        path = self.lock_dir / (hashlib.sha256(cid.encode()).hexdigest() + ".lock")
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        token = _ConversationLock(self, cid, os.getpid(), descriptor)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                raise ConversationBusy("reception conversation is already locked") from None
            yield token
        finally:
            token.active = False
            os.close(descriptor)

    def _claim(self, claim):
        cid = claim.get("cid", claim.get("conversation_id"))
        if "cid" in claim and "conversation_id" in claim and claim["cid"] != claim["conversation_id"]:
            raise CheckpointError("checkpoint conversation identities disagree")
        fields = dict(cid=cid, turn_id=claim.get("turn_id"), input_hash=claim.get("input_hash"),
                      owner_id=claim.get("owner_id"), owner_started=claim.get("owner_started"),
                      agent_thread_id=claim.get("agent_thread_id"))
        if any(not isinstance(value, str) or not value or len(value) > 512 for value in fields.values()):
            raise CheckpointError("invalid checkpoint claim identity")
        epoch = claim.get("owner_epoch")
        pid = claim.get("owner_pid")
        base = claim.get("base_checkpoint_id")
        if (type(epoch) is not int or epoch < 1 or type(pid) is not int or pid < 1
                or not isinstance(base, (str, type(None)))):
            raise CheckpointError("invalid checkpoint claim version")
        version = claim.get("state_schema_version", self.schema_version)
        if type(version) is not int or version != self.schema_version:
            raise CheckpointError("checkpoint claim schema mismatch")
        return _safe_json({**fields, "owner_epoch": epoch, "owner_pid": pid,
                           "state_schema_version": self.schema_version,
                           "base_committed_checkpoint_id": base or ""})

    def _require_lock(self, lock, cid):
        if (not isinstance(lock, _ConversationLock) or lock.store is not self or not lock.active
                or lock.pid != os.getpid() or lock.cid != cid):
            raise CheckpointError("checkpoint operation requires its active conversation lock")

    @contextmanager
    def _connect(self):
        # Each operation owns its connection; graph writes may use managed threads.
        with _DATABASE_CREATION_LOCK:
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except FileExistsError:
                if self.path.is_symlink():
                    raise CheckpointError("checkpoint storage path must not be a symbolic link") from None
            else:
                os.close(descriptor)
        connection = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            saver = SqliteSaver(connection)
            saver.setup()
            yield saver
        finally:
            connection.close()

    @staticmethod
    def _config(thread_id, checkpoint_id=None):
        value = {"thread_id": thread_id, "checkpoint_ns": ""}
        if checkpoint_id:
            value["checkpoint_id"] = checkpoint_id
        return {"configurable": value}

    @staticmethod
    def _graph(saver, invoke=None):
        builder = StateGraph(_State)
        def receive(state):
            if invoke is None:
                raise CheckpointError("checkpoint verification cannot invoke the model")
            try:
                payload = _payload(invoke())
                _safe_json({**state, **payload, "phase": "complete"})
            except (KeyboardInterrupt, SystemExit):
                raise KeyboardInterrupt("reception invocation interrupted") from None
            except Exception:
                # LangGraph stores task errors; never persist a provider exception.
                raise CheckpointInvocationError("reception invocation failed before checkpoint") from None
            return {**payload, "phase": "complete"}
        builder.add_node("receive", receive)
        builder.add_edge(START, "receive")
        builder.add_edge("receive", END)
        return builder.compile(checkpointer=saver)

    def _terminal(self, graph, saver, thread_id, checkpoint_id):
        if not isinstance(checkpoint_id, str) or not checkpoint_id:
            raise CheckpointError("an explicit checkpoint ID is required")
        config = self._config(thread_id, checkpoint_id)
        try:
            record = saver.get_tuple(config)
            snapshot = graph.get_state(config) if record else None
        except Exception:
            raise CheckpointError("explicit checkpoint cannot be decoded") from None
        if record is None:
            raise CheckpointError("explicit checkpoint is missing")
        if snapshot.next or snapshot.tasks or snapshot.interrupts:
            raise CheckpointError("checkpoint has pending work or interrupts")
        state = _safe_json(snapshot.values)
        if set(state) != {"provenance", "phase", "result", "memory", "messages"} or state["phase"] != "complete":
            raise CheckpointError("checkpoint is not a complete reception state")
        _payload({key: state[key] for key in ("result", "memory", "messages")})
        if type(state["provenance"]) is not dict:
            raise CheckpointError("checkpoint provenance is missing")
        return record, state

    def _verify(self, graph, saver, provenance, checkpoint_id):
        thread_id = provenance["agent_thread_id"]
        final, state = self._terminal(graph, saver, thread_id, checkpoint_id)
        if state["provenance"] != provenance or final.metadata.get("source") != "loop":
            raise CheckpointError("checkpoint provenance does not match the business claim")
        # This fixed outer graph has precisely input -> pending receive -> terminal.
        # Verify every edge explicitly, including the uncommitted input boundary.
        pending = self._parent(saver, final, thread_id)
        pending_values = pending.checkpoint.get("channel_values", {})
        if (pending.metadata.get("source") != "loop" or pending_values.get("provenance") != provenance
                or pending_values.get("phase") != "pending" or pending_values.get("result") != {}):
            raise CheckpointError("checkpoint pending parent does not match the claim")
        initial = self._parent(saver, pending, thread_id)
        initial_input = initial.checkpoint.get("channel_values", {}).get("__start__", {})
        if (initial.metadata.get("source") != "input" or initial_input.get("provenance") != provenance
                or initial_input.get("phase") != "pending" or initial_input.get("result") != {}):
            raise CheckpointError("checkpoint input parent does not match the claim")
        expected_base = provenance["base_committed_checkpoint_id"]
        parent = initial.parent_config
        if expected_base:
            if parent != self._config(thread_id, expected_base):
                raise CheckpointError("checkpoint parent chain does not reach the committed base")
            _, base_state = self._terminal(graph, saver, thread_id, expected_base)
            if (base_state["provenance"].get("cid") != provenance["cid"]
                    or base_state["provenance"].get("agent_thread_id") != thread_id
                    or base_state["provenance"].get("state_schema_version") != self.schema_version):
                raise CheckpointError("checkpoint committed base belongs to a different conversation")
        elif parent is not None:
            raise CheckpointError("first checkpoint has an unexpected parent")
        return VerifiedCheckpoint(checkpoint_id, state["provenance"], state["result"], state["memory"], state["messages"])

    def _parent(self, saver, record, thread_id):
        config = record.parent_config
        if not config or config.get("configurable", {}).get("thread_id") != thread_id:
            raise CheckpointError("checkpoint parent is missing or crosses threads")
        fields = config["configurable"]
        if fields.get("checkpoint_ns") != "" or not fields.get("checkpoint_id"):
            raise CheckpointError("checkpoint parent is not explicit")
        parent = saver.get_tuple(config)
        if parent is None:
            raise CheckpointError("checkpoint parent is missing")
        return parent

    def verify(self, claim, checkpoint_id, *, lock):
        provenance = self._claim(claim)
        self._require_lock(lock, provenance["cid"])
        with self._connect() as saver, tracing_context(enabled=False):
            return self._verify(self._graph(saver), saver, provenance, checkpoint_id)

    def run(self, claim, invoke, *, lock):
        """Run once from an explicit business base; invoke receives a JSON copy."""
        provenance = self._claim(claim)
        self._require_lock(lock, provenance["cid"])
        if provenance["owner_pid"] != os.getpid() or provenance["owner_started"] != process_started(os.getpid()):
            raise CheckpointError("only the claimed process can invoke reception")
        with self._connect() as saver, tracing_context(enabled=False):
            graph = self._graph(saver)
            thread_id, base = provenance["agent_thread_id"], provenance["base_committed_checkpoint_id"]
            previous = {}
            if base:
                _, previous = self._terminal(graph, saver, thread_id, base)
                if (previous["provenance"].get("cid") != provenance["cid"]
                        or previous["provenance"].get("agent_thread_id") != thread_id
                        or previous["provenance"].get("state_schema_version") != self.schema_version):
                    raise CheckpointError("committed checkpoint has incompatible provenance")
            elif saver.conn.execute("SELECT 1 FROM checkpoints WHERE thread_id=? LIMIT 1", (thread_id,)).fetchone():
                raise CheckpointError("first reception attempt requires an unused thread")
            # An uncertain run is recovered, never replayed with the same claim.
            for item in saver.list(self._config(thread_id), filter={"reception_turn_id": provenance["turn_id"],
                                  "reception_owner_epoch": provenance["owner_epoch"]}):
                raise CheckpointError("checkpoint attempt already exists; reconcile before retry")
            graph = self._graph(saver, lambda: invoke(_safe_json(previous)))
            initial = {"provenance": provenance, "phase": "pending", "result": {},
                       "memory": previous.get("memory", {}), "messages": []}
            config = self._config(thread_id, base)
            config["metadata"] = {"reception_turn_id": provenance["turn_id"],
                                  "reception_owner_epoch": provenance["owner_epoch"]}
            candidate = None
            for event in graph.stream(initial, config, stream_mode="checkpoints", durability="sync"):
                if event["values"].get("phase") == "complete" and not event["next"] and not event["tasks"]:
                    candidate = event["config"]["configurable"]["checkpoint_id"]
            if candidate is None:
                raise CheckpointError("reception produced no terminal checkpoint")
            return self._verify(graph, saver, provenance, candidate)

    def recover(self, claim, *, lock, owner_pid=None, owner_started=None):
        """Return the unique verified terminal of a dead owner, never latest."""
        provenance = self._claim(claim)
        self._require_lock(lock, provenance["cid"])
        pid = claim.get("owner_pid") if owner_pid is None else owner_pid
        started = claim.get("owner_started") if owner_started is None else owner_started
        if (("owner_pid" in claim and pid != claim["owner_pid"])
                or ("owner_started" in claim and started != claim["owner_started"])):
            raise CheckpointError("recovery identity differs from the claimed owner")
        if not owner_is_dead(pid, started):
            raise OwnerNotDead("checkpoint owner is alive or its identity is unknown")
        with self._connect() as saver, tracing_context(enabled=False):
            graph = self._graph(saver)
            candidates = []
            # SqliteSaver.list holds its non-reentrant connection lock while
            # yielding. Exhaust this bounded iterator before get_state/get_tuple.
            records = list(saver.list(self._config(provenance["agent_thread_id"]),
                filter={"reception_turn_id": provenance["turn_id"],
                        "reception_owner_epoch": provenance["owner_epoch"]}, limit=129))
            if len(records) > 128:
                raise CheckpointError("too many recovery records require reconciliation")
            for record in records:
                state = record.checkpoint.get("channel_values", {})
                if state.get("provenance") != provenance or state.get("phase") != "complete":
                    continue
                # Input checkpoints can contain the previous terminal channel values;
                # they are pending work, not another complete candidate.
                if record.metadata.get("source") != "loop":
                    continue
                candidate = self._verify(graph, saver, provenance,
                                         record.config["configurable"]["checkpoint_id"])
                candidates.append(candidate)
                if len(candidates) > 1:
                    raise CheckpointError("multiple terminal checkpoints require reconciliation")
            return candidates[0] if candidates else None
