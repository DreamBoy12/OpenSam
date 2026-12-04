"""Incremental history over immutable message IDs, agent events and a bounded change log."""
import base64
import json


def _decode(cursor, cid):
    try:
        values = json.loads(base64.urlsafe_b64decode(cursor))
        if (isinstance(values, list) and len(values) == 5 and values[0] == cid
                and all(type(v) is int and 0 <= v <= 2**63 - 1 for v in values[1:])):
            return values
    except (ValueError, TypeError):
        pass
    return None


def _observe(db):
    """Install on first use, including when an older database later gains an outbox."""
    objects = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','trigger')")}
    sources = [("chat_messages", "message_key", "UPDATE"), ("executions", "message_key", "INSERT"),
               ("executions", "message_key", "UPDATE"), ("delivery_outbox", "job_id", "INSERT"),
               ("delivery_outbox", "job_id", "UPDATE")]
    needed = [(table, column, operation, "history_" + table + "_" + operation.lower())
              for table, column, operation in sources if table in objects]
    if any(name not in objects for _, _, _, name in needed):
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_history_changes (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS history_changes_page ON desktop_history_changes(conversation_id,seq)")
        for table, column, operation, name in needed:
            kind = "job" if table == "delivery_outbox" else "message"
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {operation} ON {table}
                BEGIN INSERT INTO desktop_history_changes(conversation_id,kind,target) VALUES (NEW.conversation_id,'{kind}',NEW.{column});
                DELETE FROM desktop_history_changes WHERE conversation_id=NEW.conversation_id AND seq <= (
                    SELECT seq FROM desktop_history_changes WHERE conversation_id=NEW.conversation_id ORDER BY seq DESC LIMIT 1 OFFSET 256);
                END""")
        db.commit()
    return "agent_events" in objects, len(needed)


def changes(desktop, cid, cursor):
    old = _decode(cursor, cid) if cursor else None
    with desktop.connect() as db:
        events_present, source_count = _observe(db)
        db.execute("BEGIN")
        def head(table, column):
            return db.execute(f"SELECT COALESCE(MAX({column}),0) FROM {table} WHERE conversation_id=?", (cid,)).fetchone()[0]
        current = [cid, head("chat_messages", "id"), head("agent_events", "event_seq") if events_present else 0,
                   head("desktop_history_changes", "seq"), source_count + 10 * events_present]
        token = base64.urlsafe_b64encode(json.dumps(current, separators=(",", ":")).encode()).decode()
        if not old or old[4] != current[4] or any(a > b for a, b in zip(old[1:4], current[1:4])):
            return token, None
        if old == current:
            return token, set()
        keys = set()
        if current[1] != old[1]:
            new = db.execute("SELECT message_key FROM chat_messages WHERE conversation_id=? AND id>? ORDER BY id LIMIT 101",
                             (cid, old[1])).fetchall()
            if len(new) > 100:
                return token, None
            for (key,) in new:
                keys.add(key)
                if key.endswith(":reply"):
                    keys.add(key[:-6])
        if current[2] != old[2]:
            events = db.execute("""SELECT t.source_message_key,t.turn_id,e.job_id FROM agent_events e
                JOIN agent_turns t ON t.turn_id=e.turn_id AND t.conversation_id=e.conversation_id
                WHERE e.conversation_id=? AND e.event_seq>? ORDER BY e.event_seq LIMIT 101""", (cid, old[2])).fetchall()
            if len(events) > 100:
                return token, None
            for key, tid, jid in events:
                keys.update((key, "turn:"+tid+":final"))
                if jid:
                    keys.add("job:"+jid+":result")
        if current[3] != old[3]:
            rows = db.execute("""SELECT kind,target FROM desktop_history_changes
                WHERE conversation_id=? AND seq>? ORDER BY seq LIMIT 101""", (cid, old[3])).fetchall()
            if len(rows) > 100:
                return token, None
            jobs = {target for kind, target in rows if kind == "job"}
            keys.update(target for kind, target in rows if kind == "message")
            if jobs:
                marks = ",".join("?" for _ in jobs)
                records = db.execute(f"""SELECT t.source_message_key,t.turn_id,j.result_message_key FROM engineering_jobs j
                    JOIN agent_turns t ON t.turn_id=j.source_turn_id WHERE j.conversation_id=? AND j.job_id IN ({marks})""",
                                     (cid, *jobs))
                for key, tid, result in records:
                    keys.update((key, "turn:"+tid+":final", result))
        keys.discard(None)
        return token, keys if len(keys) <= 200 else None
