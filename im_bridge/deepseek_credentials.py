"""DeepSeek credentials scoped to the local session directory."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile


class LoopError(ValueError):
    """A diagnostic safe to show to the conversation owner."""


class CredentialStoreError(LoopError):
    """The local credential could not be accessed or safely committed."""


class MacKeychain:
    service = "local.cybersam.desktop.deepseek"

    def __init__(self, account, keychain=None):
        self.account = account
        self.keychain = keychain

    @staticmethod
    def check(status):
        if status:
            raise CredentialStoreError(f"无法访问 macOS 钥匙串（OSStatus {status}）。请解锁钥匙串并检查访问权限。")

    @contextmanager
    def access(self):
        if sys.platform != "darwin":
            raise CredentialStoreError("页面保存需要 macOS 钥匙串。其他平台可通过 DEEPSEEK_API_KEY 提供凭据。")
        try:
            import Security as sec
        except ImportError:
            raise CredentialStoreError("当前 Python 缺少 macOS 钥匙串组件，请为控制服务安装 im_bridge/requirements.txt 中的依赖。") from None
        try:
            keychain = self.keychain
            if keychain is None:
                status, keychain = sec.SecKeychainCopyDefault(None)
                self.check(status)
            identity = {sec.kSecClass: sec.kSecClassGenericPassword,
                        sec.kSecAttrService: self.service, sec.kSecAttrAccount: self.account}
            # Scope every operation to one local, file-based user keychain.
            match = {**identity, sec.kSecMatchSearchList: [keychain],
                     sec.kSecUseAuthenticationUI: sec.kSecUseAuthenticationUIFail}
            target = {**identity, sec.kSecUseKeychain: keychain,
                      sec.kSecUseAuthenticationUI: sec.kSecUseAuthenticationUIFail}
            yield sec, match, target
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError("macOS 钥匙串操作失败，请核对当前用户的钥匙串权限。") from None

    def read(self):
        with self.access() as (sec, match, _):
            status, value = sec.SecItemCopyMatching(
                {**match, sec.kSecReturnData: True, sec.kSecMatchLimit: sec.kSecMatchLimitOne}, None)
            if status == sec.errSecItemNotFound:
                return None
            self.check(status)
            return bytes(value).decode("ascii")

    def write(self, value):
        with self.access() as (sec, match, target):
            data = {sec.kSecValueData: value.encode("ascii")}
            status = sec.SecItemUpdate(match, data)
            if status == sec.errSecItemNotFound:
                status, _ = sec.SecItemAdd({**target, **data}, None)
            self.check(status)


def validate_key(value):
    if not isinstance(value, str) or not value.isascii() or not value.isprintable() or not 8 <= len(value) <= 512 or any(c.isspace() for c in value):
        raise LoopError("DeepSeek API Key 格式无效，请重新输入。")
    return value


class DeepSeekCredentials:
    # A non-secret marker. The leading NUL distinguishes it from every valid legacy key.
    reference = b"\x00cybersam:macos-keychain:v1\n"

    def __init__(self, directory):
        self.path = Path(directory).resolve() / ".deepseek-api-key"
        account = hashlib.sha256(os.fsencode(self.path.parent)).hexdigest()
        self.keychain = MacKeychain(account)

    @contextmanager
    def locked(self):
        if sys.platform == "win32":
            raise CredentialStoreError("本地保存需要 macOS 钥匙串，请通过 DEEPSEEK_API_KEY 提供凭据。")
        import fcntl
        # Desktop and IM processes use the same directory across App restarts.
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def record(self):
        try:
            with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise CredentialStoreError("DeepSeek 凭据文件需要当前用户独占读写权限。")
                if info.st_size > 514:
                    raise CredentialStoreError("本地 DeepSeek 凭据记录格式无效，请重新配置。")
                return stream.read(515)
        except FileNotFoundError:
            return None
        except OSError:
            raise CredentialStoreError("无法读取 CyberSAM 的 DeepSeek 凭据记录。") from None

    def mark_secured(self):
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".sam-key-ref-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(self.reference)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)

    def verify(self, value):
        if self.keychain.read() != value:
            raise CredentialStoreError("钥匙串写入后的核对失败，请解锁钥匙串后重试。")

    def save(self, value):
        value = validate_key(value)
        try:
            with self.locked():
                # For a new profile, reserve the non-secret reference before a
                # successful Keychain write can outlive a crash. Legacy plaintext
                # must instead survive until its replacement passes readback.
                try:
                    self.path.lstat()
                    new_profile = False
                except FileNotFoundError:
                    new_profile = True
                if new_profile:
                    self.mark_secured()
                try:
                    self.keychain.write(value)
                except CredentialStoreError:
                    if new_profile:
                        self.path.unlink()
                    raise
                self.verify(value)
                if not new_profile:
                    self.mark_secured()
        except OSError:
            raise CredentialStoreError("未能写入本地凭据引用，请检查会话目录的写入权限后重试。") from None

    def read(self):
        # An environment-only profile never needs a keychain lookup or a local write.
        try:
            self.path.lstat()
        except FileNotFoundError:
            value = os.environ.get("DEEPSEEK_API_KEY", "").strip()
            if value:
                return validate_key(value)
            raise LoopError("请在设置 → DeepSeek API 中填写 DeepSeek API Key。")
        except OSError:
            raise CredentialStoreError("无法读取本地 DeepSeek 凭据记录。") from None
        try:
            with self.locked():
                record = self.record()
                stored = self.keychain.read()
                if record == self.reference:
                    if stored is None:
                        raise CredentialStoreError("当前钥匙串缺少已保存的 DeepSeek API Key，请在设置中重新填写。")
                    return validate_key(stored)
                if not record:
                    raise CredentialStoreError("本地 DeepSeek 凭据记录为空，请重新配置。")
                legacy = validate_key(record.decode("ascii").strip())
                if stored is None:
                    self.keychain.write(legacy)
                    self.verify(legacy)
                elif stored != legacy:
                    # A downgrade or an interrupted rotation can leave two valid
                    # values. Only a new explicit save can choose between them.
                    raise CredentialStoreError("旧凭据与钥匙串中的值不一致，请在设置中重新保存要使用的密钥。")
                self.mark_secured()
                return legacy
        except (OSError, UnicodeError):
            raise CredentialStoreError("无法迁移本地 DeepSeek 凭据，请检查会话目录及钥匙串权限。") from None
