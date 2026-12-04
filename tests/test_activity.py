import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.desktop_server import create_app
from im_bridge.desktop_store import DesktopStore


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(session=SessionConfig(enabled=True, db_path=str(Path(self.tmp.name) / 'sessions.db')))
        self.store = DesktopStore(self.config)

    def test_authenticated_metadata_without_message_or_tool_content(self):
        client = TestClient(create_app(self.config, 'unused', self.tmp.name, 'test-token'))
        self.assertEqual(client.get('/activity').status_code, 401)
        client.headers['X-Desktop-Token'] = 'test-token'
        self.assertEqual(client.get('/activity').json(), {'execution': None})
        rid = self.store.start_execution('another-conversation', 'incoming-im')
        self.store.step(rid, 'search', 'search', 'private title', 'private tool contents', 'running')
        result = client.get('/activity').json()['execution']
        self.assertEqual(result['conversation_id'], 'another-conversation')
        self.assertEqual(result['kind'], 'search')
        self.assertEqual(set(result), {'id', 'conversation_id', 'state', 'started_at', 'updated_at', 'ended_at', 'kind'})
        self.assertNotIn('private', str(result))

    def test_running_task_wins_over_newer_history_and_completed_steps(self):
        running = self.store.start_execution('im', 'im-running')
        self.store.step(running, 'summary', 'summary', 'summary', '', 'running')
        self.store.step(running, 'done', 'search', 'finished search', '', 'completed')
        done = self.store.start_execution('desktop', 'desktop-done')
        self.store.finish_execution(done, 'completed')
        result = self.store.activity()['execution']
        self.assertEqual(result['id'], running)
        self.assertEqual(result['kind'], 'summary')
        self.store.step(running, 'summary', 'summary', 'summary', '', 'completed')
        self.assertIsNone(self.store.activity()['execution']['kind'])
        self.store.finish_execution(running, 'failed')
        result = self.store.activity()['execution']
        self.assertEqual(result['state'], 'failed')
        self.assertIsNone(result['kind'])

    def test_dead_owner_is_interrupted_without_selecting_its_conversation(self):
        self.store.start_execution('unopened', 'unopened-task')
        with patch('im_bridge.channel_status.process_started', return_value='different-process'):
            self.assertEqual(self.store.activity()['execution']['state'], 'interrupted')

    def test_unknown_steps_and_failed_observation_do_not_invent_a_state(self):
        rid = self.store.start_execution('other', 'unknown')
        self.store.step(rid, 'new-kind', 'unsupported', 'raw title', 'private content', 'running')
        with patch('im_bridge.channel_status.process_started', side_effect=OSError('unavailable')):
            result = self.store.activity()['execution']
        self.assertEqual(result['state'], 'running')
        self.assertIsNone(result['kind'])


if __name__ == '__main__':
    unittest.main()
