"""Bounded public projections for P6; authority remains in the business tables."""
import json
from collections import defaultdict
from contextlib import contextmanager
from functools import cached_property

from .desktop_store import DesktopStore
from .engineering_store import EngineeringStore
from .progress import safe_text


class ReadModelNotFound(LookupError):
    pass


def public_token(value, limit=200):
    return safe_text(value, limit) if isinstance(value, str) and value else ""


def delivery_status(rows):
    statuses = {row['status'] for row in rows}
    return next((s for s in ('unknown', 'failed', 'sending', 'pending', 'sent') if s in statuses), 'not_created')


class AgentReadModel:
    def __init__(self, config, desktop=None):
        self.config = config
        self.desktop = desktop or DesktopStore(config)

    @cached_property
    def engineering(self):
        return EngineeringStore(self.config)

    @property
    def reception(self):
        return self.engineering.reception

    @staticmethod
    def _has_table(db, table):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

    @contextmanager
    def snapshot(self, cid=None):
        # Reads must not re-run migrations/foreign-key repair. Missing image
        # metadata must still leave old history and its unavailable placeholder
        # decodable, and reading an old DB must not create new authority tables.
        with self.desktop.connect() as db:
            db.execute('BEGIN')
            if cid is not None and not db.execute('SELECT 1 FROM conversations WHERE id=?', (cid,)).fetchone():
                raise ReadModelNotFound()
            yield db

    def _turn(self, db, row):
        cid, tid = row['conversation_id'], row['turn_id']
        final = 'turn:' + tid + ':final'
        keys = [r[0] for r in db.execute('SELECT message_key FROM chat_messages WHERE conversation_id=? AND message_key=?', (cid, final))]
        jobs = (list(db.execute('SELECT job_id,created_at FROM engineering_jobs WHERE conversation_id=? AND source_turn_id=? ORDER BY rowid', (cid, tid)))
                if self._has_table(db, 'engineering_jobs') else [])
        return self._turn_dto(row, keys, jobs)

    @staticmethod
    def _turn_dto(row, keys, jobs):
        cid, tid = row["conversation_id"], row["turn_id"]
        return dict(conversation_id=cid, turn_id=tid, client_message_id=row['client_message_id'],
            message_key=row['source_message_key'], status=row['status'],
            status_url=f'/conversations/{cid}/turns/{tid}', result_message_keys=keys, job_ids=[j['job_id'] for j in jobs],
            context_update_id=row['context_update_id'] if 'context_update_id' in row.keys() else '',
            error_code=public_token(row['error_code']), updated_at=max([row['updated_at'], *(j['created_at'] for j in jobs)]))

    def turn(self, cid, tid):
        with self.snapshot(cid) as db:
            if not self._has_table(db, 'agent_turns'): raise ReadModelNotFound()
            row = db.execute('SELECT * FROM agent_turns WHERE conversation_id=? AND turn_id=?', (cid, tid)).fetchone()
            if row is None: raise ReadModelNotFound()
            return self._turn(db, row)

    def reply_deliveries(self, cid, tid):
        with self.snapshot(cid) as db:
            if (not self._has_table(db, "agent_turns") or not db.execute(
                    "SELECT 1 FROM agent_turns WHERE conversation_id=? AND turn_id=?", (cid,tid)).fetchone()):
                raise ReadModelNotFound()
            rows = []
            if self._has_table(db, "reply_deliveries"):
                rows = [dict(r) for r in db.execute("""SELECT delivery_id,part_kind,part_index,part_count,status,
                    attempts,error_code,updated_at FROM reply_deliveries WHERE conversation_id=? AND source_turn_id=?
                    ORDER BY rowid""", (cid,tid))]
            return {"items": rows, "status": delivery_status([r for r in rows if r["error_code"] != "fallback_started"])}

    @staticmethod
    def _deliveries(db, cid, jid):
        fields = 'delivery_id,channel,status,part_index,part_count,error_code,updated_at'
        return [dict(r) for r in db.execute(f'SELECT {fields} FROM delivery_outbox WHERE conversation_id=? AND job_id=? ORDER BY part_index', (cid, jid))]

    def _job_data(self, db, cid, ids):
        deliveries, updates, results = defaultdict(list), defaultdict(list), {}
        marks = ",".join("?" for _ in ids)
        for row in db.execute(f"""SELECT job_id,delivery_id,channel,status,part_index,part_count,error_code,updated_at
                FROM delivery_outbox WHERE conversation_id=? AND job_id IN ({marks}) ORDER BY job_id,part_index""", (cid,*ids)):
            item = dict(row)
            deliveries[item.pop("job_id")].append(item)
        for row in db.execute(f"""SELECT * FROM (SELECT job_id,update_id,updated_at,row_number() OVER(
                PARTITION BY job_id ORDER BY rowid) AS rn FROM engineering_context_updates WHERE conversation_id=?
                AND job_id IN ({marks})) WHERE rn<=100 ORDER BY job_id,rn""", (cid,*ids)):
            updates[row["job_id"]].append(row)
        for row in db.execute(f"SELECT job_id,public_result_json FROM engineering_results WHERE job_id IN ({marks})", ids):
            results[row[0]] = json.loads(row[1])
        slots = {r[0] for r in db.execute(f"SELECT job_id FROM execution_slots WHERE job_id IN ({marks})", ids)}
        return {jid:(deliveries[jid],updates[jid],results.get(jid),jid in slots) for jid in ids}

    def _task(self, db, row, *, include_progress=True, data=None):
        cid, jid = row['conversation_id'], row['job_id']
        deliveries, updates, result, occupied = data if data is not None else self._job_data(db,cid,[jid])[jid]
        # At most 100 recent public steps, latest update per key. SQL reads a
        # bounded event tail even when a CLI has produced a large transcript.
        progress = {}
        events = (db.execute("SELECT payload_json,created_at FROM agent_events WHERE conversation_id=? AND job_id=? AND kind='job.progress' ORDER BY event_seq DESC LIMIT 500", (cid, jid))
                  if include_progress else ())
        for event in events:
            body = json.loads(event['payload_json'])
            key = public_token(body.get('key'), 160)
            if key not in progress and len(progress) < 100:
                progress[key] = dict(key=key, kind=public_token(body.get('kind'), 40),
                    title=safe_text(body.get('title'), 120), text=safe_text(body.get('text'), 6000),
                    status=public_token(body.get('status'), 40), updated_at=event['created_at'])
        result = {'status': row['status'], 'text': safe_text(result.get('text'), 12000)} if result else None
        return dict(conversation_id=cid, job_id=jid, status=row['status'], created_at=row['created_at'],
            updated_at=max([row['updated_at'], *(d['updated_at'] for d in deliveries), *(u['updated_at'] for u in updates)]),
            progress=list(reversed(list(progress.values()))),
            result_message_key=row['result_message_key'], result=result, delivery_status=delivery_status(deliveries),
            deliveries=deliveries, can_cancel=(row['status']=='queued' and row['launch_intent_at'] is None
                and row['attempt']==0 and row['process_pid'] is None
                and not occupied),
            context_update_ids=[u['update_id'] for u in updates])

    def task(self, cid, jid):
        with self.snapshot(cid) as db:
            if not self._has_table(db, 'engineering_jobs'): raise ReadModelNotFound()
            row = db.execute('SELECT * FROM engineering_jobs WHERE conversation_id=? AND job_id=?', (cid, jid)).fetchone()
            if row is None: raise ReadModelNotFound()
            return self._task(db, row)

    def annotate_history(self, cid, rows):
        if not rows: return rows
        keys = [r['message_key'] for r in rows]
        marks = ','.join('?' for _ in keys)
        with self.snapshot(cid) as db:
            if not self._has_table(db, 'agent_turns') or not self._has_table(db, 'engineering_jobs'):
                for row in rows: row.update(reception=None, jobs=[])
                return rows
            final_ids = [key[5:-6] for key in keys if key.startswith("turn:") and key.endswith(":final")]
            final_marks = ",".join("?" for _ in final_ids) or "NULL"
            turns = db.execute(f"""SELECT * FROM agent_turns WHERE conversation_id=? AND
                (source_message_key IN ({marks}) OR turn_id IN ({final_marks}))""", (cid,*keys,*final_ids)).fetchall()
            tids = [t["turn_id"] for t in turns]
            tmarks = ",".join("?" for _ in tids) or "NULL"
            finals = {r[0] for r in db.execute(f"SELECT message_key FROM chat_messages WHERE conversation_id=? AND message_key IN ({tmarks})",
                                                (cid,*("turn:"+t+":final" for t in tids)))}
            jobs = db.execute(f"""SELECT * FROM engineering_jobs WHERE conversation_id=? AND
                (source_turn_id IN ({tmarks}) OR result_message_key IN ({marks})) ORDER BY rowid""", (cid,*tids,*keys)).fetchall()
            jobs_by_turn, jobs_by_key = defaultdict(list), defaultdict(list)
            details = self._job_data(db,cid,[j["job_id"] for j in jobs]) if jobs else {}
            linked = defaultdict(list)
            for job in jobs:
                tid = job["source_turn_id"]
                linked[tid].append(job)
                dto = self._task(db,job,include_progress=False,data=details[job["job_id"]])
                jobs_by_turn[tid].append(dto)
                jobs_by_key[job["result_message_key"]].append(dto)
            turn_by_key = {}
            for turn in turns:
                tid = turn["turn_id"]
                final = "turn:"+tid+":final"
                dto = self._turn_dto(turn,[final] if final in finals else [],linked[tid])
                turn_by_key[turn["source_message_key"]] = turn_by_key[final] = dto
            for row in rows:
                key = row["message_key"]
                turn = turn_by_key.get(key)
                row["reception"] = turn
                row["jobs"] = jobs_by_turn[turn["turn_id"]] if turn else jobs_by_key[key]
        return rows

    def events(self, cid, after_seq, limit):
        with self.snapshot(cid) as db:
            if not self._has_table(db, 'agent_events'):
                return dict(events=[], next_seq=after_seq, has_more=False)
            rows = db.execute('SELECT * FROM agent_events WHERE conversation_id=? AND event_seq>? ORDER BY event_seq LIMIT ?', (cid, after_seq, limit+1)).fetchall()
            result = []
            for row in rows[:limit]:
                body = json.loads(row['payload_json'])
                allowed = {'source_message_key', 'message_key', 'result_message_key', 'status', 'error_code', 'job_id', 'update_id'}
                if row['kind']=='job.progress': allowed |= {'key', 'kind', 'title', 'text'}
                body = {k: safe_text(v, 6000 if k=='text' else 1024) for k,v in body.items() if k in allowed and isinstance(v,str)}
                result.append(dict(event_seq=row['event_seq'], event_id=row['event_id'], conversation_id=cid,
                    turn_id=row['turn_id'], job_id=row['job_id'], kind=public_token(row['kind'],80), payload=body, created_at=row['created_at']))
            return dict(events=result, next_seq=result[-1]['event_seq'] if result else after_seq, has_more=len(rows)>limit)

    def activities(self):
        with self.snapshot() as db:
            if not self._has_table(db, 'engineering_jobs'):
                return dict(items=[], has_more=False)
            rows = db.execute("""SELECT * FROM (SELECT 'reception' AS kind,conversation_id,turn_id,'' AS job_id,status,updated_at
                FROM agent_turns t WHERE status IN ('accepted','interpreting','needs_reconciliation')
                  OR (status='awaiting_user' AND NOT EXISTS(SELECT 1 FROM agent_turns newer
                    WHERE newer.conversation_id=t.conversation_id AND newer.rowid>t.rowid))
                UNION ALL SELECT 'engineering',conversation_id,source_turn_id,job_id,status,updated_at
                FROM engineering_jobs WHERE status IN ('queued','dispatching','running','needs_reconciliation')
                  OR EXISTS(SELECT 1 FROM delivery_outbox d WHERE d.job_id=engineering_jobs.job_id AND d.status IN ('pending','sending','failed','unknown')))
                ORDER BY CASE WHEN status IN ('accepted','interpreting','queued','dispatching','running','needs_reconciliation') THEN 0 ELSE 1 END,
                    updated_at DESC LIMIT 201""").fetchall()
            items = []
            for row in rows[:200]:
                item = dict(row)
                item['delivery_status'] = delivery_status(self._deliveries(db, row['conversation_id'], row['job_id'])) if row['job_id'] else 'not_created'
                items.append(item)
            return dict(items=items, has_more=len(rows)>200)
