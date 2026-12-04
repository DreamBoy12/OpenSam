import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from fastapi.testclient import TestClient
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.desktop_store import DesktopStore
from im_bridge.desktop_server import create_app
from im_bridge.directory import Directory, DirectoryError


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(session=SessionConfig(db_path=str(Path(self.tmp.name) / 'session.db')))
        self.directory = Directory(self.config, DesktopStore(self.config))
        self.orgs = [{'profile': 'corp:owner', 'corpId': 'corp', 'corpName': '示例企业', 'isOrgCurrent': True}]

    def result(self, data):
        return Mock(returncode=0, stdout=json.dumps(data))

    def test_stream_uses_staff_id_and_explicit_profile(self):
        self.config.dingtalk.mode = 'stream'
        with patch('im_bridge.directory.subprocess.run', side_effect=[self.result({'profiles': self.orgs}), self.result({'success': True, 'result': [
            {'title': '同名员工', 'meta': {'staffId': 'staff'}, 'openDingTalkId': 'open'},
            {'title': '同名员工', 'userId': 'staff2'}, {'title': '不能猜测', 'openDingTalkId': 'open-only'}]})]) as run:
            result = self.directory.search('dingtalk', 'user', '同名')
            self.assertEqual([x['id'] for x in result['items']], ['staff', 'staff2'])
            self.assertEqual(result['items'][0]['corp_id'], 'corp')
            self.assertEqual(run.call_args.args[0][1:3], ['--profile', 'corp:owner'])

    def test_dws_uses_open_identity(self):
        with patch.object(self.directory, 'run', side_effect=[{'profiles': self.orgs}, {'result': [{'userId': 'staff', 'openDingTalkId': 'open'}]}]):
            self.assertEqual(self.directory.search('dingtalk', 'user', '名字')['items'][0]['id'], 'open')

    def test_no_arbitrary_enterprise_and_foreign_profile_rejected(self):
        self.orgs[0]['isOrgCurrent'] = False
        with patch.object(self.directory, 'run', return_value={'profiles': self.orgs}) as run:
            for profile in ['', 'other:owner']:
                with self.assertRaises(DirectoryError): self.directory.search('dingtalk', 'user', '名字', profile)
            self.assertEqual(run.call_count, 2)

    def test_group_id_partial_and_literal_query(self):
        with patch('im_bridge.directory.subprocess.run', side_effect=[self.result({'profiles': self.orgs}), self.result({'chats': [{'name': '群', 'openConversationId': 'cid'}], 'hasMore': True})]) as run:
            response = self.directory.search('dingtalk', 'group', '$(echo test)')
            self.assertEqual(response['items'][0]['id'], 'cid')
            self.assertIn('尚未完整', response['notice'])
            self.assertIn('$(echo test)', run.call_args.args[0])
            self.assertNotIn('shell', run.call_args.kwargs)

    def test_failures_do_not_expose_raw_cli_output(self):
        with patch('im_bridge.directory.subprocess.run', return_value=Mock(returncode=1, stdout='secret')):
            with self.assertRaises(DirectoryError) as error: self.directory.organizations('dingtalk')
            self.assertNotIn('secret', str(error.exception))

    def test_routes_authenticated_and_validated(self):
        client = TestClient(create_app(self.config, 'unused', self.tmp.name, 'secret'))
        self.assertEqual(client.get('/directory/dingtalk/organizations').status_code, 401)
        self.assertEqual(client.get('/directory/dingtalk/search?kind=user&q=x').status_code, 401)
        client.headers['X-Desktop-Token'] = 'secret'
        self.assertEqual(client.get('/directory/dingtalk/search?kind=wrong&q=x').status_code, 422)
        with patch.object(Directory, 'run', return_value={'profiles': self.orgs}):
            self.assertEqual(client.get('/directory/dingtalk/organizations').json()[0]['name'], '示例企业')
