"""Atomic cancellation of a queued, never-launched engineering job only."""
import hashlib
import json
import re
import time

from .delivery_outbox import OutboxStore
from .engineering_store import EngineeringStoreError


def cancel_queued_job(store, cid, job_id, request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', request_id):
        raise EngineeringStoreError('invalid_cancel_request', '取消请求编号无效。', 422)
    event_id = 'cancel:' + hashlib.sha256((cid + '\0' + request_id).encode()).hexdigest()
    with store.reception.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM engineering_jobs WHERE conversation_id=? AND job_id=?', (cid, job_id)).fetchone()
        if row is None:
            raise EngineeringStoreError('job_not_found', '找不到本会话的工程任务。', 404)
        prior = db.execute('SELECT job_id FROM agent_events WHERE event_id=? AND conversation_id=?', (event_id, cid)).fetchone()
        if prior and prior['job_id'] != job_id:
            raise EngineeringStoreError('cancel_request_conflict', '此取消请求编号已用于其他任务。', 409)
        if prior:
            return store._job(row)
        if row['status'] != 'cancelled':
            if (row['status'] != 'queued' or row['launch_intent_at'] is not None or row['attempt'] != 0
                    or row['process_pid'] is not None
                    or db.execute('SELECT 1 FROM execution_slots WHERE job_id=?', (job_id,)).fetchone()):
                raise EngineeringStoreError('job_not_cancellable', '任务已开始调度或执行状态待核对，不能取消。', 409)
            now, key = time.time(), 'job:' + job_id + ':result'
            text = f'工程任务 {job_id} 已取消，未启动 Codex。'
            raw = dict(success=False, text=text, error='', files=[], native_session_id='')
            public = dict(job_id=job_id, status='cancelled', text=text, files=[])
            encode = lambda value: json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
            body = encode(raw)
            db.execute('INSERT INTO engineering_results VALUES (?,?,?,?,?)', (job_id, body, hashlib.sha256(body.encode()).hexdigest(), encode(public), now))
            db.execute("""INSERT INTO chat_messages(conversation_id,message_key,role,sender_id,sender_name,corp_id,text,files,status,created_at)
                VALUES (?,?,'assistant','assistant','SAM','',?,'[]','generated',?)""", (cid, key, text, now))
            changed = db.execute("""UPDATE engineering_jobs SET status='cancelled',result_message_key=?,ended_at=?,updated_at=?,lease_until=0,revision=revision+1
                WHERE job_id=? AND status='queued' AND launch_intent_at IS NULL AND attempt=0""", (key, now, now, job_id))
            if changed.rowcount != 1:
                raise EngineeringStoreError('job_not_cancellable', '任务已开始调度，不能取消。', 409)
            store._event(db, row, 'result', 'job.result', {'job_id': job_id, 'status': 'cancelled', 'result_message_key': key})
            terminal = dict(db.execute('SELECT * FROM engineering_jobs WHERE job_id=?', (job_id,)).fetchone())
            metadata = db.execute('SELECT source_metadata_json FROM agent_turns WHERE turn_id=? AND conversation_id=?', (row['source_turn_id'], cid)).fetchone()
            OutboxStore.enqueue_tx(db, terminal, event_id=f'job:{job_id}:result', public_result=public, source_metadata=json.loads(metadata[0]))
        db.execute("""INSERT INTO agent_events(event_id,conversation_id,turn_id,job_id,kind,payload_json,created_at)
            VALUES (?,?,?,?,'job.cancelled',?,?)""", (event_id, cid, row['source_turn_id'], job_id, json.dumps({'job_id': job_id, 'status': 'cancelled'}), time.time()))
        return store._job(db.execute('SELECT * FROM engineering_jobs WHERE job_id=?', (job_id,)).fetchone())
