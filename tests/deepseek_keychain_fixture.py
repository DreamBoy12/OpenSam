"""Per-test credential store. Never access the user's keychain from bridge fixtures."""
from unittest.mock import Mock, patch


def isolate_keychain(case):
    items = {}

    def for_account(account):
        backend = Mock(spec=["read", "write"])
        backend.read.side_effect = lambda: items.get(account)
        backend.write.side_effect = lambda value: items.__setitem__(account, value)
        return backend

    isolated = patch("im_bridge.deepseek_credentials.MacKeychain", side_effect=for_account)
    isolated.start()
    case.addCleanup(isolated.stop)
    return items
