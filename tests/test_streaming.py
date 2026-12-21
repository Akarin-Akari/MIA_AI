"""Streaming & explicit thinking tests.

Verifies:
- _ThinkTagSplitter boundary handling across fragmented chunks
- OpenAIClient.chat_stream() native reasoning_content + content + fragmented tool_calls
- AgentExecutor.run_stream() full event ordering (thinking, tool_call, tool_result, content, done)
- H5 invariant under streaming: await verify() -> emit 'revised' -> persist revised answer
- Graceful fallback when injected LLMClient only implements chat()
- SSE frame serialization format
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent.core import AgentExecutor
from app.agent.verifier import SelfVerifier, VerificationResult
from app.api.routes import _format_sse
from app.llm.base import CanonicalMessage, LLMChunk, LLMResponse, ToolCall
from app.llm.openai_client import OpenAIClient, _ThinkTagSplitter
from app.memory.manager import MemoryManager
from app.memory.markdown_store import MarkdownMemory
from app.memory.retriever import NoOpRetriever
from app.memory.sqlite_store import SQLiteStore
from app.memory.working import WorkingMemory
from app.tools.dummy import DummyTool
from app.tools.registry import ToolRegistry


# ── _ThinkTagSplitter Tests ──────────────────────────────────────


def test_think_tag_splitter_fragmented_tags() -> None:
    """Tags split arbitrarily across chunks must still separate thinking and content cleanly."""
    splitter = _ThinkTagSplitter()
    fragments = ["<thi", "nk>step ", "1 + 1", "</th", "ink>Answer: 2"]

    events: list[tuple[str, str]] = []
    for frag in fragments:
        events.extend(splitter.feed(frag))
    events.extend(splitter.flush())

    thinking = "".join(t for k, t in events if k == "thinking")
    content = "".join(t for k, t in events if k == "content")

    assert thinking == "step 1 + 1"
    assert content == "Answer: 2"


def test_think_tag_splitter_flush_preserves_unclosed_tag() -> None:
    """Trailing partial '<' or unclosed text must never be dropped on flush."""
    splitter = _ThinkTagSplitter()
    events = splitter.feed("a < b") + splitter.flush()
    assert "".join(t for _, t in events) == "a < b"
    assert all(k == "content" for k, _ in events)


# ── OpenAIClient.chat_stream() Tests ─────────────────────────────


async def _async_iter(items):
    for item in items:
        yield item


def _make_chunk(content=None, reasoning_content=None, tool_calls=None, finish_reason=None):
    delta = SimpleNamespace(
        content=content,
        reasoning_content=reasoning_content,
        tool_calls=tool_calls,
    )
    choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice])


@pytest.mark.asyncio
async def test_openai_stream_native_reasoning_and_content() -> None:
    """OpenAIClient.chat_stream() must yield thinking deltas from delta.reasoning_content."""
    client = OpenAIClient(api_key="test-key", model="qwen4-35b-a3b")

    raw_chunks = [
        _make_chunk(reasoning_content="Let me "),
        _make_chunk(reasoning_content="calculate."),
        _make_chunk(content="The answer "),
        _make_chunk(content="is 2.", finish_reason="stop"),
    ]
    client._client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(return_value=_async_iter(raw_chunks)),
            )
        )
    )

    collected = [
        chunk
        async for chunk in client.chat_stream(
            messages=[CanonicalMessage(role="user", content="1+1?")]
        )
    ]

    thinking = "".join(c.delta for c in collected if c.type == "thinking")
    content = "".join(c.delta for c in collected if c.type == "content")
    done_chunks = [c for c in collected if c.type == "done"]

    assert thinking == "Let me calculate."
    assert content == "The answer is 2."
    assert len(done_chunks) == 1
    assert done_chunks[0].response is not None
    assert done_chunks[0].response.thinking == "Let me calculate."
    assert done_chunks[0].response.content == "The answer is 2."
    assert done_chunks[0].response.stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_openai_stream_reassembles_fragmented_tool_calls() -> None:
    """OpenAIClient.chat_stream() must reassemble multiple fragmented tool_calls by index."""
    client = OpenAIClient(api_key="test-key", model="qwen4-35b-a3b")

    tc_chunk_1 = _make_chunk(
        reasoning_content="Need two tools.",
        tool_calls=[
            SimpleNamespace(
                index=0,
                id="call_a",
                function=SimpleNamespace(name="write_note", arguments='{"title":'),
            ),
            SimpleNamespace(
                index=1,
                id="call_b",
                function=SimpleNamespace(name="read_notes", arguments="{"),
            ),
        ],
    )
    tc_chunk_2 = _make_chunk(
        tool_calls=[
            SimpleNamespace(
                index=0,
                id=None,
                function=SimpleNamespace(name=None, arguments=' "T", "content": "C"}'),
            ),
            SimpleNamespace(
                index=1,
                id=None,
                function=SimpleNamespace(name=None, arguments="}"),
            ),
        ],
        finish_reason="tool_calls",
    )

    client._client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(return_value=_async_iter([tc_chunk_1, tc_chunk_2])),
            )
        )
    )

    collected = [
        chunk
        async for chunk in client.chat_stream(
            messages=[CanonicalMessage(role="user", content="do stuff")]
        )
    ]

    done = [c for c in collected if c.type == "done"][0].response
    assert done is not None
    assert done.stop_reason == "tool_use"
    assert len(done.tool_calls) == 2
    assert done.tool_calls[0].id == "call_a"
    assert done.tool_calls[0].name == "write_note"
    assert done.tool_calls[0].input == {"title": "T", "content": "C"}
    assert done.tool_calls[1].id == "call_b"
    assert done.tool_calls[1].name == "read_notes"
    assert done.tool_calls[1].input == {}


# ── AgentExecutor.run_stream() Tests ─────────────────────────────


class _StreamingFakeLLM:
    """Fake streaming LLM: step 1 calls dummy tool, step 2 produces final answer."""

    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, messages, tools=None, system=None, tool_choice=None) -> LLMResponse:
        return LLMResponse(content="fallback", stop_reason="end_turn")

    async def chat_stream(self, messages, tools=None, system=None, tool_choice=None):
        self.calls += 1
        if self.calls == 1:
            yield LLMChunk(type="thinking", delta="Checking dummy tool...")
            tc = ToolCall(id="tc-1", name="dummy", input={"text": "ping"})
            yield LLMChunk(
                type="done",
                response=LLMResponse(
                    content="",
                    tool_calls=[tc],
                    stop_reason="tool_use",
                    thinking="Checking dummy tool...",
                ),
            )
        else:
            yield LLMChunk(type="thinking", delta="Tool succeeded.")
            yield LLMChunk(type="content", delta="Draft ")
            yield LLMChunk(type="content", delta="answer")
            yield LLMChunk(
                type="done",
                response=LLMResponse(
                    content="Draft answer",
                    tool_calls=[],
                    stop_reason="end_turn",
                    thinking="Tool succeeded.",
                ),
            )


async def _make_memory(tmp_path):
    working = WorkingMemory(maxlen=50)
    markdown = MarkdownMemory(memory_dir=str(tmp_path / "memory"))
    sqlite = SQLiteStore(db_path=str(tmp_path / "stream.db"))
    await sqlite.initialize()
    memory = MemoryManager(
        working=working,
        markdown=markdown,
        sqlite=sqlite,
        retriever=NoOpRetriever(),
    )
    return memory, working, sqlite


@pytest.mark.asyncio
async def test_agent_run_stream_events_and_h5_revised_persistence(tmp_path) -> None:
    """run_stream() must stream thinking/tools/content, block on verify, emit revised, and persist revised."""
    memory, working, sqlite = await _make_memory(tmp_path)
    registry = ToolRegistry()
    registry.register(DummyTool())

    call_order: list[str] = []

    mock_verifier = AsyncMock(spec=SelfVerifier)

    async def tracked_verify(*args, **kwargs):
        call_order.append("verify")
        return VerificationResult(
            is_valid=False,
            confidence=0.95,
            issues=["draft adjusted"],
            revised_answer="Verified final answer",
        )

    mock_verifier.verify = tracked_verify

    original_after_turn = memory.after_turn

    async def tracked_after_turn(*args, **kwargs):
        call_order.append("after_turn")
        return await original_after_turn(*args, **kwargs)

    memory.after_turn = tracked_after_turn

    agent = AgentExecutor(
        llm_client=_StreamingFakeLLM(),
        tool_registry=registry,
        memory_manager=memory,
        verifier=mock_verifier,
    )

    events = [ev async for ev in agent.run_stream("run dummy", "conv-stream-1")]
    await asyncio.sleep(0.3)

    types = [e.type for e in events]
    assert "thinking" in types
    assert "tool_call" in types
    assert "tool_result" in types
    assert "content" in types
    assert "revised" in types
    assert types[-1] == "done"

    # Revised event & done event carry final revised answer
    revised_ev = next(e for e in events if e.type == "revised")
    assert revised_ev.data["content"] == "Verified final answer"
    assert events[-1].data["content"] == "Verified final answer"
    assert events[-1].data["revised"] is True

    # H5 ordering: verify MUST happen before after_turn
    assert call_order.index("verify") < call_order.index("after_turn")

    # Persistence stores revised answer, NOT draft
    history = await sqlite.get_history("conv-stream-1")
    assistant_msgs = [h for h in history if h["role"] == "assistant"]
    assert assistant_msgs[-1]["content"] == "Verified final answer"
    wm_assistant = [m for m in working.get_messages("conv-stream-1") if m.role == "assistant"]
    assert wm_assistant[-1].content == "Verified final answer"


@pytest.mark.asyncio
async def test_agent_run_stream_falls_back_to_non_streaming_llm(tmp_path) -> None:
    """run_stream() must gracefully fall back to llm.chat() if chat_stream is absent."""
    memory, _, _ = await _make_memory(tmp_path)

    class _ChatOnlyLLM:
        async def chat(self, messages, tools=None, system=None, tool_choice=None) -> LLMResponse:
            return LLMResponse(content="plain reply", thinking="quick thought", stop_reason="end_turn")

    verifier = SelfVerifier(enabled=False)
    agent = AgentExecutor(
        llm_client=_ChatOnlyLLM(),
        tool_registry=ToolRegistry(),
        memory_manager=memory,
        verifier=verifier,
    )

    events = [ev async for ev in agent.run_stream("hi", "conv-fallback")]
    assert any(e.type == "thinking" and e.delta == "quick thought" for e in events)
    assert any(e.type == "content" and e.delta == "plain reply" for e in events)
    assert events[-1].type == "done"
    assert events[-1].data["content"] == "plain reply"


def test_format_sse_utf8_json() -> None:
    """SSE helper must emit valid event + UTF-8 JSON data frame terminated by blank line."""
    frame = _format_sse("thinking", {"type": "thinking", "delta": "思考中"})
    assert frame.startswith("event: thinking\ndata: ")
    assert frame.endswith("\n\n")
    data_line = frame.splitlines()[1][len("data: "):]
    assert json.loads(data_line) == {"type": "thinking", "delta": "思考中"}
