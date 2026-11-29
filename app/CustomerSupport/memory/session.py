"""AgentCore Memory session manager factory.

Namespace layout (must match the strategies in agentcore/agentcore.json):

- /users/{actorId}/preferences          USER_PREFERENCE: explicit preferences ("my preferred region is eu-west-1")
- /users/{actorId}/facts                SEMANTIC: other facts learned about the customer
- /summaries/{actorId}/{sessionId}      SUMMARIZATION: one summary per session

Every namespace is keyed by actorId (the JWT `sub`), so users never see each other's
memory. Preferences are retrieved in every session of the user (cross-session recall);
summaries only within the session that produced them.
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
# hierarchical path prefixes.
#
# Thresholds were set from measured scores (see DESIGN_DECISIONS.md, section 8):
# relevant preferences/summaries score ~0.5-0.6, unrelated ones ~0.35-0.44.
# SEMANTIC facts are NOT retrieved automatically: every fact scored ~0.33 whatever
# the query, so no threshold separates relevant from unrelated facts, and injecting
# them made the agent answer about old, unrelated topics.
#
# Summaries are retrieved for the CURRENT session only. Summaries of earlier sessions
# describe past tool results (e.g. "order X returned an error"); injected into a new
# session they made the model answer from stale history instead of calling the tool
# (found in the failure-scenario investigation). Cross-session recall is carried by
# preferences, which are durable facts about the customer.
RETRIEVAL_CONFIG = {
    "/users/{actorId}/preferences": RetrievalConfig(top_k=5, relevance_score=0.5),
    "/summaries/{actorId}/{sessionId}": RetrievalConfig(top_k=2, relevance_score=0.5),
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
