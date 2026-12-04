import base64
import io
import json
import logging
import httpx
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from deepseek_keychain_fixture import isolate_keychain
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.deepseek_provider import DeepSeekProvider
from im_bridge.desktop_services import StartupError
from im_bridge.message_router import MessageRouter
from im_bridge.weixin_bot import BASE, WeixinPairing, WeixinReceiver, trusted_url


class WeixinLoopTests(unittest.TestCase):
    def setUp(self):
        isolate_keychain(self)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cfg = Config(session=SessionConfig(db_path=str(Path(temp.name) / "session.db")))
        cfg.agent.loop_enabled = True
        self.router = MessageRouter(cfg)
        self.pair = WeixinPairing(self.router.desktop_store)
        self.account = {"ilink_user_id": "owner", "ilink_bot_id": "bot", "bot_token": "test-token", "baseurl": BASE}

    def test_pairing_pin_and_media_query_are_omitted_from_http_logs(self):
        url = httpx.URL(BASE + "/ilink/bot/get_qrcode_status?qrcode=private&verify_code=1234")
        with self.assertNoLogs("httpx", level="INFO"):
            logging.getLogger("httpx").info('HTTP Request: %s %s "%s %d %s"', "GET", url, "HTTP/1.1", 200, "OK")

    @patch("im_bridge.weixin_bot.api")
    def test_binding_requires_official_origin_and_returns_no_credentials(self, api):
        api.side_effect = [{"qrcode": "nonce", "qrcode_img_content": "scan"}, {"status": "need_verifycode"},
                           {"status": "confirmed", **self.account}]
        self.assertEqual(self.pair.start()["qr"], "scan")
        self.assertEqual(self.pair.poll()["state"], "pin")
        self.assertEqual(self.pair.poll("1234"), {"state": "confirmed"})
        self.assertEqual(self.pair.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.pair.path.read_text()), self.account)
        self.assertEqual(api.call_args.kwargs["query"]["verify_code"], "1234")
        for url in ["http://ilinkai.weixin.qq.com", "https://weixin.qq.com.example.test", "https://evil@weixin.qq.com"]:
            with self.assertRaises(StartupError):
                trusted_url(url, base=True)

    @patch("im_bridge.weixin_bot.api")
    @patch("im_bridge.deepseek_provider.DeepSeekProvider.complete")
    def test_replayed_batches_only_process_and_reply_to_the_owner_once(self, complete, api):
        DeepSeekProvider(self.router.desktop_store).save_key("dummy-deepseek")
        complete.return_value = {"content": "你好"}
        rx = WeixinReceiver(self.router, self.account)
        msg = {"message_type": 1, "message_id": 123, "from_user_id": "owner", "to_user_id": "bot",
               "context_token": "ctx", "item_list": [{"type": 1, "text_item": {"text": "您好"}}]}
        rows = [dict(msg, from_user_id="other"), dict(msg, group_id="group"), dict(msg, to_user_id="other"),
                dict(msg, message_type=2), msg]
        batch = {"msgs": rows, "get_updates_buf": "next"}
        api.side_effect = [batch, {}, batch]
        rx.poll()
        rx.poll()
        self.assertEqual(complete.call_count, 1)
        self.assertEqual([call.args[1] for call in api.call_args_list], ["getupdates", "sendmessage", "getupdates"])
        self.assertEqual(api.call_args_list[1].args[2]["msg"]["context_token"], "ctx")
        self.assertEqual(api.call_args_list[1].args[2]["msg"]["item_list"][0]["text_item"]["text"],
                         "你好\n\n[本任务由 Sam 处理完成]")
        self.assertEqual(api.call_args_list[2].args[2]["get_updates_buf"], "next")

    @patch("im_bridge.weixin_bot.httpx.stream")
    @patch.object(DeepSeekProvider, "complete")
    def test_weixin_image_is_decrypted_scoped_and_sent_only_to_flash(self, complete, stream):
        DeepSeekProvider(self.router.desktop_store).save_key("dummy-deepseek")
        rx = WeixinReceiver(self.router, self.account)
        buf = io.BytesIO()
        Image.new("RGB", (7, 5), "red").save(buf, format="PNG")
        key = b"1234567890abcdef"
        pad = padding.PKCS7(128).padder()
        plain = pad.update(buf.getvalue()) + pad.finalize()
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        response = MagicMock()
        response.iter_bytes.return_value = [enc.update(plain) + enc.finalize()]
        stream.return_value.__enter__.return_value = response
        complete.side_effect = [{"content": '{"domain":"other"}'}, {"content": "红色"}]
        row = {"message_type": 1, "message_id": 1, "from_user_id": "owner", "context_token": "ctx",
               "item_list": [{"type": 2, "image_item": {"aeskey": key.hex(), "media": {
                   "full_url": "https://novac2c.cdn.weixin.qq.com/c2c/image"}}}]}
        with patch.object(rx, "call", return_value={}):
            rx.on_message(row)
        self.assertEqual(complete.call_args.args[0], "deepseek-flash")
        block = complete.call_args.args[1][-1]["content"][0]
        image = base64.b64decode(block["image_url"]["url"].split(",")[1])
        self.assertEqual(Image.open(io.BytesIO(image)).size, (7, 5))
