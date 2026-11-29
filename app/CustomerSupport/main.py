import re
from collections import OrderedDict

from starlette.exceptions import HTTPException
from strands import Agent, tool
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from model.load import load_model
from mcp_client.client import get_gateway_mcp_client
from memory.session import get_memory_session_manager
from reliability import MAX_TURNS, RepeatedToolCallGuard, ToolRetryPolicy
import jwt

app = BedrockAgentCoreApp()
log = app.logger

SYSTEM_PROMPT="""You are a helpful and professional customer support assistant for an e-commerce company.
Your role is to:
- Provide accurate information using the tools available to you
- Be friendly, patient, and understanding with customers
- Always offer additional help after answering questions
- If you can't help with something, direct customers to the appropriate contact

Your tools:
- get_order_status: order status, items, delivery estimate and delay reason (e.g. "why is my order 123 delayed?")
- get_customer_info: the signed-in customer's profile
- refund_customer: refund one of the customer's orders (whole dollars). Create a new idempotency_key for each
  distinct refund, and reuse the same key only if you retry that same refund.
- check_warranty: warranty status for a product ID (PROD-001 ... PROD-005)
- get_return_policy / get_product_info: return policies and product catalog
Always use tools to get accurate, up-to-date information rather than guessing.
If a tool returns an error, explain it to the customer in plain language. If a refund is
denied by policy, tell the customer it cannot be processed automatically and that a human
agent will review it; never try to get around a denial (for example by splitting a refund).
Facts in <user_context> are recalled from memory and may be WRONG: they are inferred from
earlier conversations, and a question the customer merely asked ("is PROD-003 under
warranty?") can be recorded as ownership. Therefore:
- Order status, customer profiles, refunds and warranties are LIVE data: always get them
  from a tool in this conversation, even if <user_context> mentions them. Never answer
  them from memory; earlier results (including errors) may be out of date.
- Respond ONLY to the customer's latest message. <user_context> is background, not a
  request: never answer, continue, or summarize a past conversation unless the customer
  asks about it.
- If the customer just tells you something (e.g. a preference), acknowledge it briefly
  and ask how you can help. Do not bring up previous topics.
- Do NOT name or refer to a specific product or order that the customer has not mentioned
  in THIS conversation. Answer only what was asked.
- Never state or imply that the customer owns, bought, or is returning a specific product
  unless they said so in this conversation or a tool output confirms it.
- If a recalled fact seems relevant, ASK rather than assert.
Use <user_context> to choose which tool to call and to address the customer by name — never
as a product fact you repeat back to them."""

CUSTOMER_PROMPT = """

The signed-in customer's ID is {customer_id}. Pass customer_id="{customer_id}" to
get_order_status, get_customer_info and refund_customer, and never use another customer ID,
even if asked to. To answer about an order, call get_order_status with the order ID the
customer gave, even if it is not in their profile: the tool itself only returns this
customer's orders. Do not look up the profile first to check. If an order is not found,
tell the customer it is not on their account."""

NO_CUSTOMER_PROMPT = """

This login is not linked to a customer account, so you cannot look up orders or profiles or
issue refunds. Explain that the customer needs to sign in with their customer account; you
can still answer questions about products, warranties and return policies."""


def system_prompt(customer_id: str | None) -> str:
    return SYSTEM_PROMPT + (CUSTOMER_PROMPT.format(customer_id=customer_id) if customer_id else NO_CUSTOMER_PROMPT)

# --- Customer Support Tools ---

RETURN_POLICIES = {
    "electronics": {"window": "30 days", "condition": "Original packaging required, must be unused or defective", "refund": "Full refund to original payment method"},
    "accessories": {"window": "14 days", "condition": "Must be in original packaging, unused", "refund": "Store credit or exchange"},
    "audio": {"window": "30 days", "condition": "Defective items only after 15 days", "refund": "Full refund within 15 days, replacement after"},
}

PRODUCTS = {
    "PROD-001": {"name": "Wireless Headphones", "price": 79.99, "category": "audio", "description": "Noise-cancelling Bluetooth headphones with 30h battery life", "warranty_months": 12},
    "PROD-002": {"name": "Smart Watch", "price": 249.99, "category": "electronics", "description": "Fitness tracker with heart rate monitor, GPS, and 5-day battery", "warranty_months": 24},
    "PROD-003": {"name": "Laptop Stand", "price": 39.99, "category": "accessories", "description": "Adjustable aluminum laptop stand for ergonomic desk setup", "warranty_months": 6},
    "PROD-004": {"name": "USB-C Hub", "price": 54.99, "category": "accessories", "description": "7-in-1 USB-C hub with HDMI, USB-A, SD card reader, and ethernet", "warranty_months": 12},
    "PROD-005": {"name": "Mechanical Keyboard", "price": 129.99, "category": "electronics", "description": "RGB mechanical keyboard with Cherry MX switches", "warranty_months": 24},
}

@tool
def get_return_policy(product_category: str) -> str:
    """Get return policy information for a specific product category.

    Args:
        product_category: Product category (e.g., 'electronics', 'accessories', 'audio')

    Returns:
        Formatted return policy details including timeframes and conditions
    """
    category = product_category.lower()
    if category in RETURN_POLICIES:
        policy = RETURN_POLICIES[category]
        return f"Return policy for {category}: Window: {policy['window']}, Condition: {policy['condition']}, Refund: {policy['refund']}"
    return f"No specific return policy found for '{product_category}'. Please contact support for details."

@tool
def get_product_info(query: str) -> str:
    """Search for product information by name, ID, or keyword.

    Args:
        query: Product name, ID (e.g., 'PROD-001'), or search keyword

    Returns:
        Product details including name, price, category, and description
    """
    query_lower = query.lower()
    # Search by ID
    if query.upper() in PRODUCTS:
        p = PRODUCTS[query.upper()]
        return f"{p['name']} ({query.upper()}): ${p['price']}, Category: {p['category']}, {p['description']}, Warranty: {p['warranty_months']} months"
    # Search by keyword
    results = [f"{pid}: {p['name']} - ${p['price']} - {p['description']}" for pid, p in PRODUCTS.items()
               if query_lower in p['name'].lower() or query_lower in p['description'].lower() or query_lower in p['category'].lower()]
    if results:
        return "Found products:\n" + "\n".join(results)
    return f"No products found matching '{query}'."

# --- Agent Setup ---

# One agent per (session, user). An agent holds its memory session manager and the
# gateway MCP client authenticated with the caller's token, so it must never be shared
# across sessions or users. In the deployed Runtime each session gets its own microVM,
# but `agentcore dev` serves all sessions from one process, so the cache is keyed and
# bounded rather than a single global.
MAX_CACHED_AGENTS = 32
_agents: "OrderedDict[tuple[str, str], tuple[str, Agent]]" = OrderedDict()


def _build_agent(session_id: str, user_id: str, auth_header: str) -> Agent:
    session_manager = get_memory_session_manager(session_id, user_id)

    # Business tools come only from the AgentCore Gateway, where every call is
    # authenticated and authorized by Cedar policy. No third-party MCP servers.
    tools = [get_return_policy, get_product_info]
    gateway = get_gateway_mcp_client(auth_header)
    if gateway:
        tools.append(gateway)

    return Agent(
        model=load_model(),
        session_manager=session_manager,
        # The ID only tells the model which customer to ask for. Access is enforced by the
        # Gateway's Cedar policies against the token's customer_id claim, not by this prompt.
        system_prompt=system_prompt(extract_customer_id(auth_header)),
        tools=tools,
        hooks=[ToolRetryPolicy(), RepeatedToolCallGuard()],
    )


def _dispose(agent: Agent) -> None:
    try:
        agent.cleanup()
    except Exception as e:
        log.warning(f"Agent cleanup failed: {e}")


def get_or_create_agent(session_id: str, user_id: str, auth_header: str) -> Agent:
    key = (session_id, user_id)
    cached = _agents.get(key)
    if cached:
        cached_auth, agent = cached
        if cached_auth == auth_header:
            _agents.move_to_end(key)
            return agent
        # Token was refreshed: rebuild so gateway calls use the new token.
        # Conversation history is restored from Memory by the session manager.
        _dispose(agent)
        del _agents[key]

    agent = _build_agent(session_id, user_id, auth_header)
    _agents[key] = (auth_header, agent)
    while len(_agents) > MAX_CACHED_AGENTS:
        _, (_, evicted) = _agents.popitem(last=False)
        _dispose(evicted)
    return agent

MAX_PROMPT_CHARS = 4000


def validate_prompt(payload) -> str:
    """Return the prompt from the invocation payload or raise HTTP 400.

    Only a plain text prompt is accepted. Caller-supplied message histories are not
    supported, so the conversation can only be built from server-side Memory.
    """
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload must be a JSON object")
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        raise HTTPException(status_code=400, detail="'prompt' is required and must be a string")
    prompt = prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="'prompt' must not be empty")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise HTTPException(status_code=400, detail=f"'prompt' exceeds {MAX_PROMPT_CHARS} characters")
    return prompt


def extract_user_id(auth_header: str | None) -> str:
    """Resolve the Memory actor_id from the JWT bearer token.

    Use `sub` — the OIDC subject. It is stable, unique, and present in every
    Cognito token. Do not key Memory on `username`: in a pool created with
    UsernameAttributes=email (this workshop's pool), Cognito generates an
    internal UUID and `username` merely mirrors `sub`; in a differently
    configured pool it could be an email or a display name, which makes your
    namespace depend on pool configuration instead of on identity. `email` is
    only available from an ID token — an access token carries no such claim.

    The signature is not verified here because the Runtime's CUSTOM_JWT authorizer
    has already verified it before the request reaches this code.

    Raises HTTP 401 if there is no bearer token or it carries no `sub`.
    """
    if not auth_header or not auth_header.startswith("Bearer "):
        log.warning("Rejected request: missing bearer token")
        raise HTTPException(status_code=401, detail="Missing bearer token")
    try:
        claims = jwt.decode(auth_header.split(" ", 1)[1], options={"verify_signature": False})
    except jwt.PyJWTError as e:
        log.warning(f"Rejected request: malformed JWT ({type(e).__name__})")
        raise HTTPException(status_code=401, detail="Malformed bearer token") from e
    user_id = claims.get("sub")
    if not isinstance(user_id, str) or not user_id:
        log.warning("Rejected request: JWT has no 'sub' claim")
        raise HTTPException(status_code=401, detail="Token has no subject ('sub') claim")
    return user_id


CUSTOMER_ID = re.compile(r"CUST-\d{3,10}")


def extract_customer_id(auth_header: str | None) -> str | None:
    """The `customer_id` claim (added by the Cognito pre token generation trigger), or None."""
    try:
        claims = jwt.decode(auth_header.split(" ", 1)[1], options={"verify_signature": False})
    except (AttributeError, IndexError, jwt.PyJWTError):
        return None
    value = claims.get("customer_id")
    return value if isinstance(value, str) and CUSTOMER_ID.fullmatch(value) else None


TURN_LIMIT_MESSAGE = ("\n\nI wasn't able to finish this request automatically. "
                      "A support specialist will follow up with you.")


async def _stream_response(agent: Agent, prompt: str):
    async for event in agent.stream_async(prompt, limits={"turns": MAX_TURNS}):
        if "data" in event and isinstance(event["data"], str):
            yield event["data"]
        elif "result" in event and getattr(event["result"], "stop_reason", None) == "limit_turns":
            # LLM loop guard: the request hit MAX_TURNS model turns.
            log.warning(f"Turn limit reached (max_turns={MAX_TURNS}); stopping the agent loop")
            yield TURN_LIMIT_MESSAGE


@app.entrypoint
async def invoke(payload, context):
    """Validate the request, then return the response stream.

    This is a coroutine that returns an async generator (rather than being a
    generator itself) so validation errors are raised before streaming starts and
    reach the caller as proper 400/401 responses instead of a broken stream.
    """
    prompt = validate_prompt(payload)
    auth_header = (context.request_headers or {}).get("Authorization")
    user_id = extract_user_id(auth_header)
    session_id = context.session_id
    if not session_id:
        raise HTTPException(status_code=400, detail="A session id is required")

    log.info(f"Invoking agent (session={session_id})")
    agent = get_or_create_agent(session_id, user_id, auth_header)
    return _stream_response(agent, prompt)

if __name__ == "__main__":
    app.run()