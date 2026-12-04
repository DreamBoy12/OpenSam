"""Agent factory - creates the right AgentClient from config.

Usage:
    from .agent_factory import create_agent
    agent = create_agent(config)
    result = agent.execute("hello", [])
"""

import logging

from .agent_base import AgentClient
from .config_loader import Config

logger = logging.getLogger(__name__)


def create_agent(config: Config) -> AgentClient:
    """Create an AgentClient based on the agent config section.

    Supported types:
    - "codex": Codex CLI/API client (local)
    - "http": Generic HTTP agent client (cloud/remote)
    - "opencode": Alias for "http" with Open Code defaults
    """
    agent_cfg = config.agent
    if not isinstance(agent_cfg.type, str):
        raise ValueError("agent.type must be a string")
    agent_type = agent_cfg.type.lower()

    if agent_type in ("codex",):
        from .codex_client import CodexClient
        logger.info("Created CodexClient (mode=%s)", config.codex.mode)
        return CodexClient(config.codex)

    if agent_type in ("http", "opencode", "open-code", "remote"):
        from .http_agent_client import HTTPAgentClient
        logger.info("Created HTTPAgentClient (url=%s, format=%s)",
                     agent_cfg.http.base_url, agent_cfg.http.request_format)
        return HTTPAgentClient(agent_cfg.http)

    raise ValueError(
        "Unknown agent type. Supported: 'codex', 'http', 'opencode'"
    )
