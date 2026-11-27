import logging
import os

from mcp.client.streamable_http import streamablehttp_client
from strands.tools.mcp.mcp_client import MCPClient

logger = logging.getLogger(__name__)


def get_gateway_mcp_client(auth_header: str) -> MCPClient | None:
    """Return an MCP client for the AgentCore Gateway, authenticated as the calling user.

    The user's own bearer token is forwarded, so the Gateway authorizes (and the Cedar
    policy engine evaluates) every tool call as that user, not as the agent.
    """
    url = os.environ.get("AGENTCORE_GATEWAY_MY_GATEWAY_SECURE_URL")
    if not url:
        logger.warning("Gateway URL not set: gateway tools unavailable")
        return None
    return MCPClient(lambda: streamablehttp_client(url=url, headers={"Authorization": auth_header}))
