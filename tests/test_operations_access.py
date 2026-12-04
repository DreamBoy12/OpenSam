import unittest

from im_bridge.codex_client import CodexClient
from im_bridge.config_loader import CodexConfig
from im_bridge.agent_base import AgentResult
from im_bridge.message_router import MessageRouter
import tempfile
from pathlib import Path


class OperationsAccessTests(unittest.TestCase):
    def test_private_output_blocked_in_success_error_and_attachment(self):
        for success in (True, False):
            result = AgentResult(success=success, text="token: fake-secret" if success else "",
                                 error="" if success else "client-key-data: fake-key")
            outgoing = MessageRouter._result_to_outgoing(result)
            self.assertIn("已拦截", outgoing.text)
            self.assertNotIn("fake-", outgoing.text)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.txt"
            path.write_text("x-yunxiao-token: fake-secret")
            outgoing = MessageRouter._result_to_outgoing(AgentResult(success=True, files=[str(path)]))
            self.assertEqual(outgoing.file_paths, [])
            self.assertIn("已拦截", outgoing.text)
        outgoing = MessageRouter._result_to_outgoing(AgentResult(success=True, text="Pod Running，流水线查询成功"))
        self.assertEqual(outgoing.text, "Pod Running，流水线查询成功")

    def test_readonly_pipeline_query_is_not_a_modification(self):
        client = CodexClient(CodexConfig())
        self.assertFalse(client._is_modification_request("查询云效流水线状态"))
        self.assertFalse(client._is_modification_request("查询当前版本对应的提交和 commit SHA"))
        self.assertTrue(client._is_modification_request("提交代码"))
        self.assertTrue(client._is_modification_request("提交"))
        self.assertTrue(client._is_modification_request("运行流水线 1234567"))
        self.assertTrue(client._is_modification_request("部署推荐服务"))



if __name__ == "__main__":
    unittest.main()
