"""FastAPI HTTP surface for matchday-agent.

Endpoints (see docs/api-contract.md for the frozen contract):
- GET  /            -> version + model + tool names
- GET  /health      -> Fly.io wake probe
- POST /chat        -> non-streaming JSON in/out (for evals + tests)
- POST /chat/stream -> SSE stream matching the frozen event shape

Lifespan composes the same AsyncExitStack as cli.py: AsyncPostgresSaver
(checkpointer) -> matchday_mcp_tools -> RAG tool -> compiled graph.
The compiled graph is shared across all requests; per-request state
(thread_id) is isolated by the checkpointer via the X-Session-Id header.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, cast

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from groq import RateLimitError as GroqRateLimitError
from langchain.chat_models import init_chat_model
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from pydantic import BaseModel, Field
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sse_starlette.sse import EventSourceResponse
from starlette.status import HTTP_400_BAD_REQUEST, HTTP_429_TOO_MANY_REQUESTS, HTTP_502_BAD_GATEWAY

from matchday_agent import __version__
from matchday_agent.graph import build_agent
from matchday_agent.landing import render_landing
from matchday_agent.rag.store import close_pool, ping
from matchday_agent.streaming import extract_chunk_text
from matchday_agent.tools.mcp_tools import MissingCredentialError, matchday_mcp_tools
from matchday_agent.tools.rag import search_football_context
from matchday_agent.usage import (
    resolve_daily_cap,
    seconds_until_utc_midnight,
    try_consume_daily_request,
)

logger = logging.getLogger("matchday_agent.app")

_RATE_LIMIT = "20/minute"
# Upper bound for opening the checkpointer connection + `setup()` at boot.
# Without it a dead/paused database left the machine stuck in startup until
# Fly's proxy gave up (~45 s of 503s, no app log). See decisions.md § 9.2.
_STARTUP_DB_TIMEOUT_S = 20.0
_GENERIC_ERROR_MESSAGE = "The agent hit an unexpected error. Please try again in a moment."
_TOOL_RESULT_SUMMARY_CHARS = 300
_RAG_TOOL_NAME = "search_football_context"

_PROVIDER_ENV_VARS = {
    "groq": "GROQ_API_KEY",
    "google_genai": "GOOGLE_API_KEY",
}

_RAG_URL_PATTERN = re.compile(r"^\s+URL:\s+(\S+)$", re.MULTILINE)

_TOOL_ERROR_MARKERS = (
    "[interrupted before completion]",
    "RAG search timed out",
    "temporarily unavailable",
)


class DailyCapExceededError(Exception):
    """Raised when the global DAILY_REQUEST_CAP for the current UTC day is spent."""


class ChatRequest(BaseModel):
    message: str = Field(
        min_length=1,
        max_length=4000,
        description=(
            "User question. Language is auto-detected — agent replies in English by "
            "default and mirrors Spanish/Portuguese/French/etc. Max 4000 chars."
        ),
    )


class ChatResponse(BaseModel):
    message: str
    session_id: str
    sources: list[str] = Field(default_factory=list)


def _validate_session_id(x_session_id: str | None) -> str:
    if not x_session_id:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail="X-Session-Id header is required (UUID v4).",
        )
    try:
        uuid.UUID(x_session_id)
    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=f"X-Session-Id must be a valid UUID: {e}",
        ) from e
    return x_session_id


def _validate_provider_credentials(provider: str) -> None:
    """Fail fast at startup if LLM_PROVIDER's required env var is missing.

    Prevents opaque crash-loops when `fly secrets set LLM_PROVIDER=<x>` is
    run without the matching API key (see decisions.md § 8, post-spec-005
    hotfix — original bonus finding from spec 005 chat's Gemini swap that
    interrupted release v4 for ~2 min of diagnostics).
    """
    env_var = _PROVIDER_ENV_VARS.get(provider)
    if env_var is None:
        return  # unknown provider: let init_chat_model fail with its own message
    if not os.environ.get(env_var):
        raise RuntimeError(
            f"LLM_PROVIDER={provider!r} requires {env_var} to be set in the "
            f"environment, but it is missing. "
            f"Fix: `fly secrets set {env_var}=<value> --app matchday-agent` "
            f"(then redeploy) or add it to .env locally."
        )


def _resolve_model_id() -> str:
    provider = os.environ.get("LLM_PROVIDER", "groq")
    model = os.environ.get("LLM_MODEL", "openai/gpt-oss-120b")
    _validate_provider_credentials(provider)
    return f"{provider}:{model}"


def _resolve_origins() -> list[str]:
    raw = os.environ.get("ALLOWED_ORIGINS", "")
    return [o.strip() for o in raw.split(",") if o.strip()]


def _summarize_tool_output(output: Any) -> str:
    if output is None:
        return ""
    content = getattr(output, "content", None)
    text = str(content) if content is not None else str(output)
    if len(text) > _TOOL_RESULT_SUMMARY_CHARS:
        return text[:_TOOL_RESULT_SUMMARY_CHARS] + "..."
    return text


def _tool_output_is_ok(output: Any) -> bool:
    """Best-effort success classification for the SSE `tool_result.ok` field.

    LangGraph's on_tool_end event does not expose whether the tool raised
    (both success and caught-inside-tool failures come through as normal
    output text). We pattern-match on strings the tool wrappers use for
    known failure states — timeout, disabled-notice, orphan-tool-call
    interruption. Anything else (including "no results" style empty
    successes) reports ok=true. Documented in decisions.md § 8.12.
    """
    if output is None:
        return False
    text = str(getattr(output, "content", output))
    return not any(marker in text for marker in _TOOL_ERROR_MARKERS)


def _extract_rag_sources(text: str) -> list[str]:
    """Extract Wikipedia URLs from a search_football_context tool output.

    The RAG tool formats each hit as a numbered block with a URL line
    (four spaces + 'URL: <url>'). Deduplicates while preserving order.
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for url in _RAG_URL_PATTERN.findall(text):
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return ordered


def _format_error_frame(exc: BaseException) -> dict[str, str]:
    """Convert an exception into a user-friendly error frame payload.

    Shared shape across `/chat` (JSON HTTPException body) and `/chat/stream`
    (SSE `error` frame data). Special-cases known upstream provider errors
    (Groq TPD RateLimitError) to friendlier code + message. Anything else is
    logged server-side with its traceback and returned as a generic message:
    `str(exc)` can carry provider payloads, SQL or connection details, so it
    never reaches the client (decisions.md § 8.8, tightened in § 9.3).
    """
    if isinstance(exc, GroqRateLimitError):
        return {
            "code": "RateLimit",
            "message": (
                "Daily token quota reached on the free tier. Try again in "
                "~15 minutes or upgrade to a paid Groq tier."
            ),
        }
    logger.error("chat request failed: %s", type(exc).__name__, exc_info=exc)
    return {"code": "InternalError", "message": _GENERIC_ERROR_MESSAGE}


async def _repair_orphan_tool_calls(agent: Any, config: dict[str, Any]) -> None:
    """Inject synthetic ToolMessages for tool_calls left pending in the checkpoint.

    Prevents INVALID_CHAT_HISTORY on subsequent turns when the previous stream
    dropped after the LLM emitted an AIMessage with tool_calls but before all
    matching ToolMessages committed to the checkpointer. See decisions.md § 8.7
    (spec 006 delta feedback loop) for the full failure timeline.

    Walks backwards from the last message to find the most recent AIMessage
    with tool_calls; any earlier orphan would have already blocked the graph
    from reaching the current state, so only the tail matters.
    """
    state = await agent.aget_state(config)
    messages = state.values.get("messages", [])
    if not messages:
        return

    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        tool_calls = getattr(msg, "tool_calls", None) or []
        if not tool_calls:
            continue
        resolved_ids: set[str] = set()
        for j in range(i + 1, len(messages)):
            call_id = getattr(messages[j], "tool_call_id", None)
            if call_id:
                resolved_ids.add(call_id)
        pending = [tc for tc in tool_calls if tc["id"] not in resolved_ids]
        if pending:
            synthetic = [
                ToolMessage(
                    content="[interrupted before completion]",
                    tool_call_id=tc["id"],
                )
                for tc in pending
            ]
            await agent.aupdate_state(config, {"messages": synthetic})
        return


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set — required for the checkpointer.")
    model_id = _resolve_model_id()
    model = init_chat_model(model_id, temperature=0.0)
    daily_cap = resolve_daily_cap()

    async with AsyncExitStack() as stack:
        # Fail fast (bounded) if the database is unreachable: the process exits
        # with an explicit log line instead of hanging in startup. /health is
        # only served once this succeeds. See decisions.md § 9.2.
        try:
            async with asyncio.timeout(_STARTUP_DB_TIMEOUT_S):
                checkpointer = await stack.enter_async_context(
                    AsyncPostgresSaver.from_conn_string(dsn)
                )
                await checkpointer.setup()
        except Exception as e:
            logger.critical(
                "Startup aborted: database unreachable within %.0fs (%s). "
                "Check that the Supabase project is active and DATABASE_URL is current.",
                _STARTUP_DB_TIMEOUT_S,
                type(e).__name__,
            )
            raise RuntimeError("Database unreachable at startup.") from e
        stack.push_async_callback(close_pool)
        try:
            mcp_tools = await stack.enter_async_context(matchday_mcp_tools())
        except MissingCredentialError as e:
            raise RuntimeError(str(e)) from e
        tools = [*mcp_tools, search_football_context]
        agent = build_agent(model=model, tools=tools, checkpointer=checkpointer)

        app.state.agent = agent
        app.state.model_id = model_id
        app.state.tool_names = [t.name for t in tools]
        app.state.daily_cap = daily_cap
        yield


async def _enforce_daily_cap(request: Request) -> None:
    """Spend one unit of the global daily budget or raise DailyCapExceededError."""
    if not await try_consume_daily_request(request.app.state.daily_cap):
        raise DailyCapExceededError


async def _daily_cap_exceeded_handler(request: Request, exc: Exception) -> Response:
    # Same `{"error": ...}` body shape as slowapi's per-IP 429, which the
    # matchday-mcp-web frontend already renders.
    return JSONResponse(
        status_code=HTTP_429_TOO_MANY_REQUESTS,
        content={
            "error": (
                "Daily request limit for this demo has been reached. "
                "Please try again tomorrow (resets at 00:00 UTC)."
            )
        },
        headers={"Retry-After": str(seconds_until_utc_midnight())},
    )


def _client_ip(request: Request) -> str:
    """Extract the real client IP for slowapi's per-user rate limiter.

    Fly.io's edge proxy sets the `Fly-Client-IP` header with the true
    origin IP. slowapi's default `get_remote_address` reads the socket
    peer, which behind Fly is always the proxy's internal address — so
    every request shares one bucket and a single burst blocks everyone
    else (audit finding P1, decisions.md § 8.11). Fallback to the
    default for local dev where the header is absent.
    """
    return request.headers.get("Fly-Client-IP") or get_remote_address(request)


limiter = Limiter(key_func=_client_ip)

app = FastAPI(
    lifespan=lifespan,
    title="matchday-agent",
    version=__version__,
    description="Football-analyst agent orchestrating MCP tools + Wikipedia RAG.",
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, cast(Any, _rate_limit_exceeded_handler))
app.add_exception_handler(DailyCapExceededError, _daily_cap_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_resolve_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Session-Id"],
)


@app.get("/")
async def root(request: Request) -> Response:
    """Content-negotiated index.

    Browsers (``Accept: text/html``) get a landing page pointing at the live
    chat demo; API clients (curl / ``*/*`` / ``application/json``) keep the
    machine-readable JSON contract. See ``docs/decisions.md`` § 8.13.
    """
    meta: dict[str, Any] = {
        "name": "matchday-agent",
        "version": __version__,
        "model": request.app.state.model_id,
        "tools": request.app.state.tool_names,
    }
    if "text/html" in request.headers.get("accept", ""):
        return HTMLResponse(
            render_landing(
                version=meta["version"],
                model=meta["model"],
                tools=meta["tools"],
            )
        )
    return JSONResponse(meta)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "version": __version__}


_HEALTH_DB_TIMEOUT_S = 10.0


@app.get("/health/db")
@limiter.limit("6/minute")
async def health_db(request: Request) -> JSONResponse:
    """Liveness plus one real query. Keeps the Supabase Free project active.

    Called by .github/workflows/keep-alive.yml a few times a day; Supabase
    pauses Free projects with too few user queries over 7 days
    (docs/decisions.md § 9.5). Errors are logged, never returned.
    """
    try:
        async with asyncio.timeout(_HEALTH_DB_TIMEOUT_S):
            await ping()
    except Exception:
        logger.exception("Database health check failed")
        return JSONResponse({"ok": False, "db": False}, status_code=503)
    return JSONResponse({"ok": True, "db": True})


@app.post("/chat", response_model=ChatResponse)
@limiter.limit(_RATE_LIMIT)
async def chat(
    request: Request,
    body: ChatRequest,
    x_session_id: str | None = Header(default=None, alias="X-Session-Id"),
) -> ChatResponse:
    session_id = _validate_session_id(x_session_id)
    await _enforce_daily_cap(request)
    agent = request.app.state.agent
    config: dict[str, Any] = {"configurable": {"thread_id": session_id}}
    try:
        await _repair_orphan_tool_calls(agent, config)
        result = await agent.ainvoke(
            {"messages": [HumanMessage(content=body.message)]},
            config=config,
        )
    except Exception as exc:
        error = _format_error_frame(exc)
        status = (
            HTTP_429_TOO_MANY_REQUESTS
            if isinstance(exc, GroqRateLimitError)
            else HTTP_502_BAD_GATEWAY
        )
        raise HTTPException(status_code=status, detail=error) from exc
    final_msg = result["messages"][-1]
    text = extract_chunk_text(final_msg)
    seen: set[str] = set()
    sources: list[str] = []
    for msg in result["messages"]:
        if isinstance(msg, ToolMessage) and msg.name == _RAG_TOOL_NAME:
            for url in _extract_rag_sources(str(msg.content)):
                if url not in seen:
                    seen.add(url)
                    sources.append(url)
    return ChatResponse(message=text, session_id=session_id, sources=sources)


@app.post("/chat/stream")
@limiter.limit(_RATE_LIMIT)
async def chat_stream(
    request: Request,
    body: ChatRequest,
    x_session_id: str | None = Header(default=None, alias="X-Session-Id"),
) -> EventSourceResponse:
    session_id = _validate_session_id(x_session_id)
    await _enforce_daily_cap(request)
    agent = request.app.state.agent
    return EventSourceResponse(_sse_events(agent, body.message, session_id))


async def _sse_events(
    agent: Any, user_input: str, session_id: str
) -> AsyncIterator[dict[str, str]]:
    """Emit the frozen SSE event shape from LangGraph astream_events(v2)."""
    config: dict[str, Any] = {"configurable": {"thread_id": session_id}}
    accumulated: list[str] = []
    sources: list[str] = []
    seen_sources: set[str] = set()
    try:
        await _repair_orphan_tool_calls(agent, config)
        async for event in agent.astream_events(
            {"messages": [HumanMessage(content=user_input)]},
            config=config,
            version="v2",
        ):
            kind = event.get("event")
            if kind == "on_chat_model_stream":
                chunk = event.get("data", {}).get("chunk")
                text = extract_chunk_text(chunk)
                if text:
                    accumulated.append(text)
                    yield {"event": "token", "data": json.dumps({"text": text})}
            elif kind == "on_tool_start":
                tool_name = event.get("name", "?")
                tool_input = event.get("data", {}).get("input", {})
                run_id = str(event.get("run_id", ""))
                yield {
                    "event": "tool_call",
                    "data": json.dumps(
                        {
                            "tool": tool_name,
                            "input": tool_input
                            if isinstance(tool_input, dict)
                            else str(tool_input),
                            "id": run_id,
                        }
                    ),
                }
            elif kind == "on_tool_end":
                tool_name = event.get("name", "?")
                run_id = str(event.get("run_id", ""))
                output = event.get("data", {}).get("output")
                summary = _summarize_tool_output(output)
                ok = _tool_output_is_ok(output)
                if tool_name == _RAG_TOOL_NAME and ok:
                    output_text = str(getattr(output, "content", output))
                    for url in _extract_rag_sources(output_text):
                        if url not in seen_sources:
                            seen_sources.add(url)
                            sources.append(url)
                yield {
                    "event": "tool_result",
                    "data": json.dumps(
                        {
                            "id": run_id,
                            "tool": tool_name,
                            "ok": ok,
                            "summary": summary,
                        }
                    ),
                }
        yield {
            "event": "final",
            "data": json.dumps({"message": "".join(accumulated), "sources": sources}),
        }
    except Exception as exc:
        yield {
            "event": "error",
            "data": json.dumps(_format_error_frame(exc)),
        }
