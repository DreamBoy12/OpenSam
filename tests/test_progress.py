import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from im_bridge.agent_base import AgentResult
from im_bridge.codex_client import CodexClient
from im_bridge.codex_stream import run_codex
from im_bridge.config_loader import Config, SessionConfig, CodexConfig
from im_bridge.desktop_server import create_app
from im_bridge.desktop_store import DesktopStore
from im_bridge.message_router import IncomingMessage, MessageRouter
from im_bridge.progress import codex_event, emit, report_to, safe_text


class StreamTests(unittest.TestCase):
    def run_script(self, script, timeout=4):
        return run_codex([sys.executable, '-u', '-c', script], cwd=os.getcwd(), env=os.environ.copy(), timeout=timeout)

    def test_events_arrive_before_process_finishes_and_update_same_item(self):
        with tempfile.TemporaryDirectory() as directory:
            gate = Path(directory) / 'observed'
            events = []
            def on_event(*event):
                events.append(event)
                gate.write_text('seen')
            script = f'''
import json,time,sys
from pathlib import Path
print(json.dumps({{"type":"thread.started","thread_id":"thread"}}),flush=True)
print('not JSON', flush=True)
print(json.dumps({{"type":"item.started","item":{{"id":"cmd","type":"command_execution","command":"printf hello","status":"in_progress"}}}}),flush=True)
deadline=time.monotonic()+2
while not Path({str(gate)!r}).exists() and time.monotonic()<deadline: time.sleep(.01)
if not Path({str(gate)!r}).exists(): sys.exit(9)
print(json.dumps({{"type":"item.completed","item":{{"id":"cmd","type":"command_execution","command":"printf hello","aggregated_output":"你好","exit_code":0}}}}),flush=True)
print(json.dumps({{"type":"item.completed","item":{{"id":"reply","type":"agent_message","text":"完成"}}}}),flush=True)
print(json.dumps({{"type":"turn.completed"}}),end='',flush=True)
'''
            with report_to(on_event):
                result = self.run_script(script)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(CodexClient._parse_jsonl(result.stdout), ('thread', '完成'))
            self.assertEqual([e[4] for e in events[:2]], ['running', 'completed'])
            self.assertEqual(events[0][0], events[1][0])
            self.assertIn('你好', events[1][3])

    def test_terminal_event_returns_before_shutdown_and_reaps_stubborn_child(self):
        for terminal in ("turn.completed", "turn.failed"):
            with self.subTest(terminal=terminal), tempfile.TemporaryDirectory() as directory:
                pidfile = Path(directory) / 'pid'
                script = f'''import os,signal,time,json,sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
open({str(pidfile)!r}, 'w').write(str(os.getpid()))
print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":"answer"}}}}), flush=True)
print(json.dumps({{"type":{terminal!r}}}), flush=True)
sys.stderr.write("x"*200000); sys.stderr.flush()
time.sleep(30)
'''
                started = time.monotonic()
                result = self.run_script(script, timeout=2)
                self.assertLess(time.monotonic() - started, 1.5)
                self.assertEqual(result.returncode == 0, terminal == "turn.completed")
                pid = int(pidfile.read_text())
                deadline = time.monotonic() + 9
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(.05)
                else:
                    self.fail('completed child was not reaped')

    def test_message_without_terminal_event_is_not_success(self):
        result = self.run_script('print(\'{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}\')')
        self.assertNotEqual(result.returncode, 0)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_script('import time;print(\'{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}\',flush=True);time.sleep(10)', timeout=.4)

    def test_timeout_terminates_child_and_does_not_hang_on_stderr(self):
        with tempfile.TemporaryDirectory() as directory:
            pidfile = Path(directory) / 'pid'
            with self.assertRaises(subprocess.TimeoutExpired):
                self.run_script(f'import os,sys,time;open({str(pidfile)!r},"w").write(str(os.getpid()));sys.stderr.write("x"*200000);sys.stderr.flush();time.sleep(10)', timeout=.4)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pidfile.read_text()), 0)

    def test_failed_turn_and_unknown_payload_never_become_answer(self):
        result = self.run_script('print(\'{"type":"turn.failed","error":{"message":"token=private"}}\')')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('private', result.stderr + result.stdout)
        result = self.run_script('print(\'{"type":"reasoning_content","text":"PRIVATE"}\')')
        self.assertEqual(CodexClient._parse_jsonl(result.stdout)[1], '')
        self.assertNotIn('PRIVATE', result.stdout)

    def test_only_public_fields_pass_and_secrets_checked_before_truncation(self):
        events = []
        with report_to(lambda *args: events.append(args)):
            for item in [
                {'id':'reason', 'type':'reasoning', 'text':'公开摘要', 'raw_content':'PRIVATE'},
                {'id':'hidden', 'type':'analysis', 'text':'PRIVATE'},
                {'id':'tool', 'type':'mcp_tool_call', 'server':'test', 'tool':'read', 'arguments':{'token':'PRIVATE'}, 'result':{'secret':'PRIVATE'}},
                {'id':'cmd', 'type':'command_execution', 'command':'curl --token PRIVATE', 'aggregated_output':'safe', 'exit_code':1},
            ]:
                codex_event({'type':'item.completed','item':item})
        self.assertEqual(len(events), 3)
        self.assertNotIn('PRIVATE', repr(events))
        self.assertEqual(events[-1][-1], 'failed')
        self.assertEqual(safe_text('x'*9000 + '\npassword=secret'), '[含敏感信息，已隐藏]')
        with report_to(lambda *args: (_ for _ in ()).throw(RuntimeError('storage unavailable'))):
            emit('x', 'status', 'no business retry')


class ProgressStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(session=SessionConfig(enabled=True, db_path=str(Path(self.tmp.name)/'session.db')),
                             codex=CodexConfig(cli_working_dir=self.tmp.name))
        self.store = DesktopStore(self.config)
        self.agent = Mock()
        self.agent.name = 'test'; self.agent.working_dir = self.tmp.name
        self.router = MessageRouter(self.config, self.agent)
        self.addCleanup(self.router.registry.close)
        self.msg = IncomingMessage(platform='dingtalk', text='test', msg_type='text', chat_id='group', sender_id='owner', platform_msg_id='one')
        self.cid = self.store.conversation_id(self.msg)

    def test_shared_running_steps_completion_dedup_and_legacy_history(self):
        started, release = threading.Event(), threading.Event()
        def execute(*args, **kwargs):
            emit('tool', 'command', '执行命令', 'safe output', 'running')
            started.set()
            self.assertTrue(release.wait(4))
            emit('tool', 'command', '执行命令', 'finished', 'completed')
            return AgentResult(True, text='answer')
        self.agent.execute.side_effect = execute
        thread = threading.Thread(target=lambda: self.router.process(self.msg))
        thread.start()
        try:
            self.assertTrue(started.wait(3))
            observer = DesktopStore(self.config)
            running = observer.messages(self.cid)[0]['execution']
            self.assertEqual(running['state'], 'running')
            self.assertEqual(running['steps'][-1]['status'], 'running')
        finally:
            release.set(); thread.join(5)
        self.assertFalse(thread.is_alive())
        rows = self.store.messages(self.cid)
        self.assertEqual(rows[0]['execution']['state'], 'completed')
        self.assertEqual(rows[0]['execution']['steps'][-1]['text'], 'finished')
        self.assertEqual(len(rows[0]['execution']['steps']), 2)
        self.assertEqual(rows[1]['text'], 'answer')
        self.router.process(self.msg)
        self.assertEqual(self.agent.execute.call_count, 1)
        self.assertEqual(len(self.store.messages(self.cid)), 2)

    def test_failure_interruption_and_late_updates_cannot_mark_complete(self):
        self.agent.execute.side_effect = RuntimeError('test')
        with self.assertRaises(RuntimeError): self.router.process(self.msg)
        self.assertEqual(self.store.messages(self.cid)[0]['execution']['state'], 'failed')
        self.msg.platform_msg_id = 'two'
        cid, key, _ = self.store.receive(self.msg)
        rid = self.store.start_execution(cid, key)
        self.store.step(rid, 'pending', 'command', 'still running', '', 'running')
        with patch('im_bridge.channel_status.process_started', return_value='different-process'):
            run = self.store.messages(cid)[-1]['execution']
        self.assertEqual(run['state'], 'interrupted')
        self.assertEqual(run['steps'][0]['status'], 'interrupted')
        self.store.finish_execution(rid, 'completed')
        self.store.step(rid, 'late', 'status', 'late event', '', 'completed')
        self.assertEqual(self.store.messages(cid)[-1]['execution']['state'], 'interrupted')
        self.assertEqual(len(self.store.execution_steps(cid, rid)['steps']), 1)

    def test_paginated_steps_require_matching_conversation_and_auth(self):
        cid, key, _ = self.store.receive(self.msg)
        self.assertNotIn('execution', self.store.messages(cid)[0])
        rid = self.store.start_execution(cid, key)
        for i in range(105): self.store.step(rid, str(i), 'message', 'progress', str(i), 'completed')
        client = TestClient(create_app(self.config, 'unused', self.tmp.name, 'test-token', self.agent))
        endpoint = f'/conversations/{cid}/executions/{rid}/steps'
        self.assertEqual(client.get(endpoint).status_code, 401)
        client.headers['X-Desktop-Token'] = 'test-token'
        page = client.get(endpoint).json()
        self.assertEqual(len(page['steps']), 100)
        self.assertTrue(page['has_older_steps'])
        older = client.get(endpoint, params={'before': page['steps'][0]['id']}).json()
        self.assertEqual(len(older['steps']), 5)
        self.assertFalse(older['has_older_steps'])
        self.assertEqual(client.get(f'/conversations/other/executions/{rid}/steps').status_code, 404)
        self.assertEqual(client.get(endpoint, params={'limit':101}).status_code, 422)


if __name__ == '__main__': unittest.main()
