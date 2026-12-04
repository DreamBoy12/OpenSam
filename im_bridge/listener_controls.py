"""Desktop controls narrow the receiver's configured scope, shared through its store."""
import time

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .channel_status import read_snapshot


class ListenerRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool = True
    listed_only: StrictBool = False
    reaction: StrictBool | None = None
    excluded_documents: list[str] = Field(default_factory=list, max_length=1000)
    excluded_authors: list[str] = Field(default_factory=list, max_length=1000)
    changed_at: int = Field(default=0, ge=0)
    revision: int = Field(default=0, ge=0, strict=True)


def read_rule(db, source):
    row = db.execute("SELECT body FROM listener_rules WHERE source=?", (source,)).fetchone()
    return ListenerRule.model_validate_json(row[0]) if row else ListenerRule()


def receiver_scope(config):
    comments = config.feishu.comments
    return dict(direct=dict(configured=config.feishu.enabled, owner_only=config.feishu.private_only,
                            reaction=config.feishu.acknowledge_reaction),
                comments=dict(configured=comments.enabled, documents=comments.documents,
                              authors=comments.authors, transport=comments.transport, all_mentions=comments.all_mentions))


def mount_listeners(app, store, manager):
    def snapshot():
        bridge = manager.status()
        pids = [p["pid"] for p in bridge["external"]]
        if bridge["pid"]:
            pids.append(bridge["pid"])
        data = read_snapshot(manager.workspace, pids)
        matched = data.get("listener_store") == str(store.path)
        return (data if matched else {}), bool(pids)

    def describe(source, data, running, rule):
        platform = "feishu" if source == "direct" else "feishu_comments"
        row = next((c for c in data.get("channels", []) if c["platform"] == platform), {})
        scope = data.get("listener_scope", {}).get(source)
        return dict(source=source, rule=rule.model_dump(), scope=scope,
                    state=row.get("state", "unknown" if running else "stopped"),
                    direct_allowed=data.get("direct_allowed") if source == "direct" else None,
                    applied=data.get("applied", {}).get(source), checked=data.get("updated_at"), event=row.get("event_at"),
                    reconciliation=row.get("reconciliation"), result=row.get("result"), result_at=row.get("result_at"))

    @app.get("/external-listeners")
    def get_listeners():
        data, running = snapshot()
        with store.connect() as db:
            return [describe(key, data, running, read_rule(db, key)) for key in ("direct", "comments")]

    @app.put("/external-listeners/{source}")
    def save_listener(source: str, proposed: ListenerRule):
        if source not in ("direct", "comments"):
            raise HTTPException(404)
        data, running = snapshot()
        scope = data.get("listener_scope", {}).get(source)
        if not scope or not scope["configured"]:
            raise HTTPException(409, "请连接已配置此来源的新版接收器。")
        if (set(proposed.excluded_documents) - set(scope.get("documents", []))
                or set(proposed.excluded_authors) - set(scope.get("authors", []))
                or (source == "comments" and proposed.reaction is not None)):
            raise HTTPException(422, "设置超出接收器已登记的范围。")
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if proposed.revision != read_rule(db, source).revision:
                raise HTTPException(409, "设置已被修改，请刷新后重试。")
            updated = proposed.model_copy(update={"revision": proposed.revision + 1, "changed_at": int(time.time()) + 1})
            db.execute("INSERT OR REPLACE INTO listener_rules VALUES (?,?)", (source, updated.model_dump_json()))
        return describe(source, data, running, updated)
