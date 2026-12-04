import importlib.util
import os
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

from deepseek_keychain_fixture import isolate_keychain
from im_bridge.deepseek_credentials import CredentialStoreError, DeepSeekCredentials, MacKeychain


class CredentialMigrationTests(unittest.TestCase):
    def setUp(self):
        self.items = isolate_keychain(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.store = DeepSeekCredentials(self.directory)

    def legacy(self, secret="former-test-secret"):
        self.store.path.write_bytes(secret.encode())
        self.store.path.chmod(0o600)
        return secret

    def test_migrates_only_after_verified_write_and_survives_restart(self):
        old = self.legacy()
        self.assertEqual(self.store.read(), old)
        self.assertEqual(self.store.path.read_bytes(), self.store.reference)
        self.assertEqual(DeepSeekCredentials(self.directory).read(), old)
        self.store.save("different-test-secret")
        self.assertEqual(DeepSeekCredentials(self.directory).read(), "different-test-secret")
        self.assertNotIn(old, self.items.values())
        other = self.directory / "other"
        other.mkdir()
        second = DeepSeekCredentials(other)
        second.path.write_bytes(self.store.reference)
        second.path.chmod(0o600)
        with self.assertRaises(CredentialStoreError):
            second.read()

    def test_locked_keychain_does_not_consume_or_return_legacy_secret(self):
        old = self.legacy()
        self.store.keychain.write.side_effect = CredentialStoreError("钥匙串已锁定")
        with self.assertRaises(CredentialStoreError):
            self.store.read()
        self.assertEqual(self.store.path.read_bytes(), old.encode())
        self.assertFalse(self.items)

    def test_failed_readback_retains_legacy_record(self):
        old = self.legacy()
        self.store.keychain.read.side_effect = [None, None]
        with self.assertRaises(CredentialStoreError):
            self.store.read()
        self.assertEqual(self.store.path.read_bytes(), old.encode())

    def test_interrupted_rotation_requires_explicit_save_before_plaintext_cleanup(self):
        old = self.legacy()
        with patch.object(self.store, "mark_secured", side_effect=OSError):
            with self.assertRaises(CredentialStoreError):
                self.store.save("replacement-test-key")
        self.assertEqual(self.store.path.read_bytes(), old.encode())
        reopened = DeepSeekCredentials(self.directory)
        with self.assertRaisesRegex(CredentialStoreError, "不一致"):
            reopened.read()
        self.assertEqual(self.store.path.read_bytes(), old.encode())
        self.assertIn("replacement-test-key", self.items.values())
        reopened.save("replacement-test-key")
        self.assertEqual(reopened.read(), "replacement-test-key")
        self.assertEqual(self.store.path.read_bytes(), self.store.reference)

    def test_insecure_legacy_file_is_not_read_or_migrated(self):
        secret = self.legacy()
        self.store.path.chmod(0o644)
        with self.assertRaises(CredentialStoreError):
            self.store.read()
        source = self.directory / "outside"
        self.store.path.rename(source)
        self.store.path.symlink_to(source)
        with self.assertRaises(CredentialStoreError):
            self.store.read()
        self.assertEqual(source.read_text(), secret)
        self.assertFalse(self.items)

    def test_preview_uses_shared_keychain_account_with_separate_chat_directory(self):
        from types import SimpleNamespace
        from im_bridge.deepseek_provider import DeepSeekProvider
        self.store.save("shared-test-secret")
        preview = self.directory / "preview"
        preview.mkdir()
        database = SimpleNamespace(path=preview / "chat.sqlite")
        with patch.dict(os.environ, {"CYBERSAM_DEEPSEEK_PROFILE": str(self.directory)}):
            self.assertEqual(DeepSeekProvider(database).credential(), "shared-test-secret")
        self.assertEqual(list(preview.iterdir()), [])

    def test_environment_source_does_not_write_to_disk_or_keychain(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "external-test-key"}):
            self.assertEqual(self.store.read(), "external-test-key")
        self.assertFalse(self.store.path.exists())
        self.assertFalse(self.items)

    def test_failed_first_save_preserves_environment_configuration(self):
        self.store.keychain.write.side_effect = CredentialStoreError("钥匙串已锁定")
        with self.assertRaises(CredentialStoreError):
            self.store.save("new-test-key")
        self.assertFalse(self.store.path.exists())
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "previous-env-key"}):
            self.assertEqual(self.store.read(), "previous-env-key")

    def test_failed_rotation_keeps_previous_secure_value(self):
        self.store.save("working-test-key")
        self.store.keychain.write.side_effect = CredentialStoreError("钥匙串已锁定")
        with self.assertRaises(CredentialStoreError):
            self.store.save("bad-rotation-test-key")
        self.assertEqual(self.store.path.read_bytes(), self.store.reference)
        self.assertEqual(self.store.read(), "working-test-key")


@unittest.skipUnless(sys.platform == "darwin" and importlib.util.find_spec("Security"), "requires macOS Security framework bindings")
class NativeKeychainTests(unittest.TestCase):
    def test_real_temporary_keychain_migration_rotation_and_reopen(self):
        import Security as sec
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            name = os.fsencode(directory / "isolated.keychain")
            password = secrets.token_hex(24).encode()
            status, keychain = sec.SecKeychainCreate(name, len(password), password, False, None, None)
            self.assertEqual(status, 0)
            try:
                factory = lambda account: MacKeychain(account, keychain)
                with patch("im_bridge.deepseek_credentials.MacKeychain", side_effect=factory):
                    first = DeepSeekCredentials(directory)
                    old, new = secrets.token_hex(24), secrets.token_hex(24)
                    first.path.write_text(old)
                    first.path.chmod(0o600)
                    self.assertEqual(first.read(), old)
                    self.assertEqual(first.path.read_bytes(), first.reference)
                    first.save(new)
                    self.assertEqual(DeepSeekCredentials(directory).read(), new)
                    for file in directory.iterdir():
                        if file.is_file():
                            data = file.read_bytes()
                            self.assertNotIn(old.encode(), data)
                            self.assertNotIn(new.encode(), data)
            finally:
                self.assertEqual(sec.SecKeychainDelete(keychain), 0)
