"""Helpers for scenario tests against the DEPLOYED agent and backend.

Requires CS_BEARER_TOKEN (a Cognito access token) in the environment. The token is
passed to the AgentCore CLI and never written to disk.
"""

import json
import os
import subprocess
import uuid
from functools import cache
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = ROOT / "docs" / "evidence"
TOKEN = os.getenv("CS_BEARER_TOKEN")


@cache
def deployed_state() -> dict:
    state = json.loads((ROOT / "agentcore" / ".cli" / "deployed-state.json").read_text())
    return state["targets"]["default"]["resources"]


@cache
def region() -> str:
    return json.loads((ROOT / "agentcore" / "aws-targets.json").read_text())[0]["region"]


@cache
def backend_outputs() -> dict[str, str]:
    stack = boto3.client("cloudformation", region_name=region()).describe_stacks(
        StackName="CustomerSupportBackend")["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}


def table(output_key: str):
    return boto3.resource("dynamodb", region_name=region()).Table(backend_outputs()[output_key])


def gateway_url() -> str:
    return deployed_state()["gateways"]["my-gateway-secure"]["gatewayUrl"].rstrip("/") + "/mcp"


def call_gateway_tool(tool: str, arguments: dict) -> dict:
    """Call a Gateway tool directly over MCP with the user's token, bypassing the agent and model.

    Returns {"allowed": True, "result": <tool result>} or {"allowed": False, "error": <message>}.
    """
    import asyncio

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from mcp.shared.exceptions import McpError

    async def call():
        async with streamablehttp_client(gateway_url(), headers={"Authorization": f"Bearer {TOKEN}"}) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                try:
                    res = await session.call_tool(tool, arguments)
                except McpError as e:
                    return {"allowed": False, "error": e.error.message}
                text = "".join(getattr(c, "text", "") for c in res.content)
                try:
                    return {"allowed": True, "result": json.loads(text)}
                except json.JSONDecodeError:
                    return {"allowed": True, "result": text}

    return asyncio.run(call())


def _cli_json(*args: str) -> dict:
    result = subprocess.run(["agentcore", *args, "--json"], cwd=ROOT, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=180, shell=os.name == "nt")
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout[result.stdout.index("{"):result.stdout.rindex("}") + 1])


def session_traces(session_id: str, since: str = "30m") -> list[str]:
    """Download every trace of a session (CloudWatch / X-Ray) and return each as raw JSON text."""
    import tempfile

    listing = _cli_json("traces", "list", "--runtime", "CustomerSupport", "--since", since, "--limit", "50")
    texts = []
    for trace in (t for t in listing.get("traces", []) if t.get("sessionId") == session_id):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "trace.json"
            subprocess.run(["agentcore", "traces", "get", trace["traceId"], "--runtime", "CustomerSupport",
                            "--since", since, "--output", str(out)],
                           cwd=ROOT, capture_output=True, timeout=180, shell=os.name == "nt", check=True)
            texts.append(out.read_text(encoding="utf-8"))
    return texts


def tool_spans(traces: list[str]) -> list[dict]:
    """Extract every `execute_tool` span: tool, input, output, status, ids, duration."""
    spans, seen = [], set()
    for text in traces:
        for span in json.loads(text):
            if not isinstance(span, dict) or not str(span.get("name", "")).startswith("execute_tool "):
                continue
            if span["spanId"] in seen:
                continue
            seen.add(span["spanId"])
            events = {e.get("name"): e.get("attributes", {}) for e in span.get("events", [])}
            raw_input = events.get("gen_ai.tool.message", {}).get("content", "{}")
            try:
                tool_input = json.loads(raw_input)
            except json.JSONDecodeError:
                tool_input = raw_input
            spans.append({
                "tool": span["name"].removeprefix("execute_tool "),
                "trace_id": span["traceId"],
                "span_id": span["spanId"],
                "call_id": span.get("attributes", {}).get("gen_ai.tool.call.id"),
                "status": span.get("status", {}).get("code"),
                "status_message": span.get("status", {}).get("message", ""),
                "input": tool_input,
                "output": events.get("gen_ai.choice", {}).get("message", ""),
                "duration_ms": round(int(span.get("durationNano", 0)) / 1e6),
                "start": int(span.get("startTimeUnixNano", 0)),
            })
    return sorted(spans, key=lambda s: s["start"])


def wait_for_tool_spans(session_id: str, predicate, timeout_s: int = 300, poll_s: int = 20) -> list[dict]:
    """Poll the session's traces until `predicate(spans)` is true (traces arrive with a delay)."""
    import time

    deadline, spans = time.monotonic() + timeout_s, []
    while time.monotonic() < deadline:
        spans = tool_spans(session_traces(session_id))
        if spans and predicate(spans):
            return spans
        time.sleep(poll_s)
    return spans


def new_session_id() -> str:
    return str(uuid.uuid4())


def invoke(prompt: str, session_id: str) -> str:
    """Invoke the deployed agent through the AgentCore CLI and return the response text."""
    result = subprocess.run(
        ["agentcore", "invoke", "--runtime", "CustomerSupport", "--session-id", session_id,
         "--bearer-token", TOKEN, "--json", prompt],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180, shell=os.name == "nt",
    )
    assert result.returncode == 0, f"invoke failed: {result.stderr or result.stdout}"
    try:
        body = json.loads(result.stdout)
        return body.get("response") or body.get("output") or json.dumps(body)
    except json.JSONDecodeError:
        return result.stdout
