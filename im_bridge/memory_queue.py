"""Ordered, durable memory work. Only validated deltas advance a conversation.

Reply checkpoints own replies; this queue owns memory versions. No model call or
external side effect runs inside a SQLite transaction. PID identity, not elapsed
lease time, permits recovery of a running extraction.
"""
from __future__ import annotations

import json
import time

from .reception_store import ReceptionStoreError, TurnOwner, _json

MAX_ATTEMPTS = 2


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS reception_memory_jobs (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        turn_id TEXT NOT NULL UNIQUE REFERENCES agent_turns(turn_id),
        conversation_id TEXT NOT NULL REFERENCES conversations(id),
        checkpoint_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','running','succeeded','failed')),
        attempts INTEGER NOT NULL DEFAULT 0, owner_id TEXT NOT NULL DEFAULT '',
        owner_pid INTEGER NOT NULL DEFAULT 0, owner_started TEXT NOT NULL DEFAULT '',
        epoch INTEGER NOT NULL DEFAULT 0, base_version INTEGER NOT NULL DEFAULT 0,
        error_code TEXT NOT NULL DEFAULT '', metrics_json TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS reception_memory_versions (
        conversation_id TEXT PRIMARY KEY REFERENCES conversations(id),
        version INTEGER NOT NULL DEFAULT 0, completed_seq INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS memory_queue_order ON reception_memory_jobs(conversation_id,seq,status)")


def enqueue(db, turn, checkpoint, now):
    db.execute("INSERT OR IGNORE INTO reception_memory_versions(conversation_id) VALUES (?)", (turn['conversation_id'],))
    db.execute("""INSERT INTO reception_memory_jobs(turn_id,conversation_id,checkpoint_id,created_at,updated_at)
        VALUES (?,?,?,?,?)""", (turn['turn_id'], turn['conversation_id'], checkpoint, now, now))


def has_pending(db, cid, *, before_turn=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='reception_memory_jobs'").fetchone():
        return False
    # A request may use its own immutable raw input. It cannot rely on an earlier
    # unverified turn. Later turns must not retroactively block an earlier job.
    return bool(db.execute("""SELECT 1 FROM reception_memory_jobs j JOIN agent_turns t ON t.turn_id=j.turn_id
        WHERE j.conversation_id=? AND j.status!='succeeded'
        AND (? IS NULL OR t.rowid < (SELECT rowid FROM agent_turns WHERE turn_id=?)) LIMIT 1""",
        (cid, before_turn, before_turn)).fetchone())


class MemoryQueue:
    def __init__(self, reception):
        self.reception = reception
        if reception.config.agent.deepagents.memory_commit_mode != 'deferred':
            raise ValueError('Deferred memory is not enabled')

    def status(self, cid):
        with self.reception.connect() as db:
            version = db.execute('SELECT version,completed_seq FROM reception_memory_versions WHERE conversation_id=?', (cid,)).fetchone()
            rows = db.execute("""SELECT seq,turn_id,status,attempts,epoch,base_version,error_code,metrics_json
                FROM reception_memory_jobs WHERE conversation_id=? ORDER BY seq""", (cid,)).fetchall()
        jobs = [dict(r) for r in rows]
        for job in jobs:
            job['metrics'] = json.loads(job.pop('metrics_json'))
        return dict(version=dict(version) if version else {'version': 0, 'completed_seq': 0}, jobs=jobs)

    def snapshot(self, cid):
        with self.reception.connect() as db:
            row = db.execute('''SELECT s.memory_state_json,COALESCE(v.version,0) version
                FROM agent_conversation_state s LEFT JOIN reception_memory_versions v USING(conversation_id)
                WHERE s.conversation_id=?''', (cid,)).fetchone()
            return {'commit_mode': 'deferred', 'verified_version': row['version'],
                    'snapshot': json.loads(row['memory_state_json'])}

    def claim(self):
        from .reception_checkpoint import owner_is_dead
        owner = TurnOwner.current()
        with self.reception.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute('''SELECT j.* FROM reception_memory_jobs j WHERE j.status IN ('pending','running')
                AND (j.error_code!='memory_provider_unavailable' OR j.status='running' OR j.updated_at+5<=?)
                AND NOT EXISTS(SELECT 1 FROM reception_memory_jobs p WHERE p.conversation_id=j.conversation_id
                    AND p.seq<j.seq AND p.status!='succeeded') ORDER BY j.seq''', (time.time(),)).fetchall()
            for row in rows:
                if row['status'] == 'running' and not owner_is_dead(row['owner_pid'], row['owner_started']):
                    continue
                if row['attempts'] >= MAX_ATTEMPTS:
                    db.execute("UPDATE reception_memory_jobs SET status='failed',error_code='attempts_exhausted',updated_at=? WHERE seq=?", (time.time(), row['seq']))
                    continue
                version = db.execute('SELECT version FROM reception_memory_versions WHERE conversation_id=?', (row['conversation_id'],)).fetchone()[0]
                db.execute('''UPDATE reception_memory_jobs SET status='running',attempts=attempts+1,
                    owner_id=?,owner_pid=?,owner_started=?,epoch=epoch+1,base_version=?,updated_at=? WHERE seq=?''',
                    (owner.owner_id, owner.pid, owner.started, version, time.time(), row['seq']))
                return dict(db.execute('SELECT * FROM reception_memory_jobs WHERE seq=?', (row['seq'],)).fetchone())
        return None

    def _owned(self, db, claim):
        row = db.execute('SELECT * FROM reception_memory_jobs WHERE seq=?', (claim['seq'],)).fetchone()
        if (not row or row['status'] != 'running' or any(row[k] != claim[k] for k in
                ('owner_id', 'epoch', 'conversation_id', 'turn_id', 'base_version'))):
            raise ReceptionStoreError('stale_memory_owner', '记忆处理所有权已改变。')
        return row

    def context(self, claim):
        from .agent_base import ReceptionContext, ReceptionPart
        from .reception_context import memory_sources, recall_resolver
        turn = self.reception.get(claim['turn_id'], claim['conversation_id'])
        state = self.reception.state(claim['conversation_id'])['memory_state']
        parts = turn['input_parts']
        source = self.reception.message(claim['turn_id'])
        from .reception_context import document_context
        documents, resolve_document = document_context(self.reception.desktop, self.reception.attachments, claim['conversation_id'], turn['source_message_key'])
        return ReceptionContext(conversation_id=claim['conversation_id'], message_key=turn['source_message_key'],
            document_catalog=documents, document_resolver=resolve_document,
            sender_id=source['sender_id'], platform=source['platform'], bot_instance=source['bot_instance'],
            original_text=source['text'], memory_state=state,
            memory_sources=memory_sources(self.reception.desktop, claim['conversation_id'], turn['source_message_key'], state),
            parts=tuple(ReceptionPart(p['type'], text=p.get('text',''), attachment_id=p.get('attachment_id','')) for p in parts),
            attachment_resolver=recall_resolver(self.reception.attachments, claim['conversation_id'], parts))

    def complete(self, claim, update, observed_ids=(), metrics=None):
        from .reception_memory import update_memory
        from .reception_context import memory_sources
        with self.reception.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._owned(db, claim)
            version = db.execute('SELECT * FROM reception_memory_versions WHERE conversation_id=?', (row['conversation_id'],)).fetchone()
            if version['version'] != row['base_version'] or version['completed_seq'] >= row['seq']:
                raise ReceptionStoreError('memory_version_conflict', '记忆版本已改变。')
            if db.execute("SELECT 1 FROM reception_memory_jobs WHERE conversation_id=? AND seq<? AND status!='succeeded'",
                          (row['conversation_id'], row['seq'])).fetchone():
                raise ReceptionStoreError('memory_order_conflict', '前序记忆尚未核对。')
            turn = db.execute('SELECT * FROM agent_turns WHERE turn_id=?', (row['turn_id'],)).fetchone()
            state = db.execute('SELECT memory_state_json FROM agent_conversation_state WHERE conversation_id=?', (row['conversation_id'],)).fetchone()
            memory = json.loads(state[0])
            sources = memory_sources(self.reception.desktop, row['conversation_id'], turn['source_message_key'], memory)
            # Processor reads only this turn's images. Historical observations
            # cannot be invented by passing another conversation's opaque ID.
            allowed = {p['attachment_id'] for p in json.loads(turn['input_parts_json']) if p['type']=='image'}
            if not set(observed_ids) <= allowed:
                raise ReceptionStoreError('memory_image_scope', '记忆图片来源不属于本轮。')
            memory = update_memory(memory, update, conversation_id=row['conversation_id'], sources=sources,
                                   current_message_key=turn['source_message_key'], observed_attachment_ids=set(observed_ids))
            body = self.reception._memory(db, row['conversation_id'], memory)
            db.execute('''UPDATE agent_conversation_state SET memory_state_json=?,facts_json=?,pending_questions_json=?,
                summary_version=?,updated_at=? WHERE conversation_id=?''',
                (body, _json(memory.get('facts', [])), _json(memory.get('pending_questions', [])),
                 memory.get('summary_version', 0), time.time(), row['conversation_id']))
            db.execute('UPDATE reception_memory_versions SET version=version+1,completed_seq=? WHERE conversation_id=? AND version=?',
                       (row['seq'], row['conversation_id'], row['base_version']))
            db.execute("UPDATE reception_memory_jobs SET status='succeeded',error_code='',updated_at=? WHERE seq=?", (time.time(), row['seq']))
            self._metrics(db, row, metrics)
            self.reception._event(db, row['turn_id'], row['conversation_id'], 'memory-completed' , 'memory.completed',
                                 {'version': row['base_version']+1, 'seq': row['seq']})

    @staticmethod
    def _metrics(db, row, metrics):
        history = json.loads(row['metrics_json'])
        # Store counts only. Provider text and credentials never enter diagnostics.
        safe = {k: v for k, v in (metrics or {}).items() if k in
                {'model_calls', 'tool_calls', 'reported_output_tokens', 'retries'} and type(v) is int and v >= 0}
        history.append(safe)
        db.execute('UPDATE reception_memory_jobs SET metrics_json=? WHERE seq=?', (_json(history), row['seq']))

    def fail(self, claim, metrics=None, *, code="memory_validation_or_provider_failed"):
        with self.reception.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._owned(db, claim)
            self._metrics(db, row, metrics)
            status = 'failed' if row['attempts'] >= MAX_ATTEMPTS else 'pending'
            self.reception._event(db, row['turn_id'], row['conversation_id'], 'memory-failed-'+str(row['epoch']),
                                 'memory.failed', {'seq': row['seq'], 'attempt': row['attempts'], 'status': status})
            db.execute('UPDATE reception_memory_jobs SET status=?,error_code=?,updated_at=? WHERE seq=?',
                       (status, code, time.time(), row['seq']))

    def retry(self, cid, seq):
        """Explicit operator action; preserves history and original failure evidence."""
        with self.reception.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM reception_memory_jobs WHERE conversation_id=? AND seq=?', (cid, seq)).fetchone()
            if not row or row['status'] != 'failed':
                raise ReceptionStoreError('memory_not_retryable', '只有失败的记忆记录可以人工重试。')
            self.reception._event(db, row['turn_id'], cid, 'memory-retry-'+str(row['epoch']), 'memory.retry',
                                 {'seq': seq, 'attempts': row['attempts'], 'error_code': row['error_code']})
            db.execute("UPDATE reception_memory_jobs SET status='pending',attempts=0,updated_at=? WHERE seq=?", (time.time(), seq))
