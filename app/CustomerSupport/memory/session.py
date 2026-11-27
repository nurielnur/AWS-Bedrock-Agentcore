"""AgentCore Memory session manager factory.

Namespace layout (must match the strategies in agentcore/agentcore.json):

- /users/{actorId}/preferences          USER_PREFERENCE: explicit preferences ("my preferred region is eu-west-1")
- /users/{actorId}/facts                SEMANTIC: other facts learned about the customer
- /summaries/{actorId}/{sessionId}      SUMMARIZATION: one summary per session

All long-term namespaces are keyed by actorId (the JWT `sub`), not by session, so
anything learned in one session is retrievable in every later session of the same user.
"""

import logging
import os
from typing import Optional

from bedrock_agentcore.memory.integrations.strands.config import AgentCoreMemoryConfig, RetrievalConfig
from bedrock_agentcore.memory.integrations.strands.session_manager import AgentCoreMemorySessionManager

logger = logging.getLogger(__name__)

MEMORY_ID = os.getenv("MEMORY_SHAREDMEMORY_ID")
REGION = os.getenv("AWS_REGION")

# Templates are resolved by the session manager ({actorId}, {sessionId}) and used as
# hierarchical path prefixes, so "/summaries/{actorId}/" matches the summaries of all
# of the user's sessions, not only the current one.
#
# Thresholds were set from measured scores (see DESIGN_DECISIONS.md, section 8):
# relevant preferences/summaries score ~0.5-0.6, unrelated ones ~0.35-0.44.
# SEMANTIC facts are NOT retrieved automatically: every fact scored ~0.33 whatever
# the query, so no threshold separates relevant from unrelated facts, and injecting
# them made the agent answer about old, unrelated topics.
RETRIEVAL_CONFIG = {
    "/users/{actorId}/preferences": RetrievalConfig(top_k=5, relevance_score=0.5),
    "/summaries/{actorId}/": RetrievalConfig(top_k=2, relevance_score=0.5),
}


def get_memory_session_manager(session_id: str, actor_id: str) -> Optional[AgentCoreMemorySessionManager]:
    """Return a memory session manager for this session/user, or None if memory is not configured."""
    if not MEMORY_ID:
        logger.warning("MEMORY_SHAREDMEMORY_ID is not set: running WITHOUT memory (no recall across sessions)")
        return None

    return AgentCoreMemorySessionManager(
        AgentCoreMemoryConfig(
            memory_id=MEMORY_ID,
            session_id=session_id,
            actor_id=actor_id,
            retrieval_config=RETRIEVAL_CONFIG,
        ),
        REGION,
    )
