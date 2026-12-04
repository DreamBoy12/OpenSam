"""Fail closed on recognizable credential/configuration output at the IM boundary."""

import re
from pathlib import Path

from .workspace_settings import load_workspace_settings


_CONFIG_OUTPUT = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?:client-certificate-data|client-key-data|certificate-authority-data)\s*:"
    r"|\bkind\s*:\s*Config\b"
    r"|[\"']?(?:current-context|cli_env|mcp_servers|organization_id)[\"']?\s*[:=]"
    r"|[\"']?(?:access[_-]?token|refresh[_-]?token|app[_-]?secret|client[_-]?secret|"
    r"api[_-]?key|password|token|x-yunxiao-token)[\"']?\s*[:=]\s*\S+"
    r"|Authorization\s*:\s*(?:Bearer|Basic)\s+\S+"
    r"|https?://[^\s/@:]+:[^\s/@]+@",
    re.IGNORECASE,
)


def contains_private_output(text: str, files: list[str]) -> bool:
    if _CONFIG_OUTPUT.search(text):
        return True
    try:
        private_files = set(load_workspace_settings(Path(__file__).resolve().parent.parent).private_files)
    except ValueError:
        return True
    private_files.update({"config.toml", "config.yaml", "run-params.json",
                          "workspace_policy.yaml", "project_context.yaml"})
    for filename in files:
        path = Path(filename)
        if (path.name in private_files
                or path.name.startswith(".env")
                or any(part in {".kube", ".ssh", ".local"} for part in path.parts)):
            return True
        # Scan text attachments as well; inability to check is not permission to send.
        try:
            content = path.read_bytes()
            if _CONFIG_OUTPUT.search(content.decode("utf-8", errors="replace")):
                return True
        except OSError:
            return True
    return False
