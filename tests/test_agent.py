"""Agent loop tests with a scripted fake client (no API calls)."""

from datetime import date
from types import SimpleNamespace as NS

from real_agent.agent import RealtorAgent
from real_agent.config import Settings
from real_agent.connectors import JsonCRMConnector


def text(t):
    return NS(type="text", text=t)


def tool_use(id, name, input):
    return NS(type="tool_use", id=id, name=name, input=input)


def response(content, stop_reason):
    return NS(content=content, stop_reason=stop_reason, usage=NS(input_tokens=10, output_tokens=5))


class FakeClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        # snapshot the message list as it was at call time
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return self._responses.pop(0)


def make_agent(responses, **settings):
    client = FakeClient(responses)
    agent = RealtorAgent(
        JsonCRMConnector(),
        client=client,
        settings=Settings(api_key="test", **settings),
        today=date(2026, 12, 1),
    )
    return agent, client


def test_tool_loop_then_answer():
    agent, client = make_agent([
        response([tool_use("t1", "search_contacts", {"query": "Linda"})], "tool_use"),
        response([tool_use("t2", "get_contact_details", {"contact_id": "c4"})], "tool_use"),
        response([text("Linda needs a repair request sent before Dec 5.")], "end_turn"),
    ])

    result = agent.ask("What's going on with Linda?")

    assert result.text == "Linda needs a repair request sent before Dec 5."
    assert [c.name for c in result.tool_calls] == ["search_contacts", "get_contact_details"]
    assert result.input_tokens == 30

    # the tool result fed back to the model contains real CRM data
    tool_result = client.calls[2]["messages"][-1]["content"][0]
    assert tool_result["tool_use_id"] == "t2"
    assert "2210 Clinton" in tool_result["content"]
    assert "Tuesday, December 1, 2026" in client.calls[0]["system"]


def test_parallel_tool_calls_answered_together():
    agent, client = make_agent([
        response([
            tool_use("a", "list_deals", {}),
            tool_use("b", "list_listings", {"status": "active"}),
        ], "tool_use"),
        response([text("done")], "end_turn"),
    ])
    agent.ask("pipeline?")
    results = client.calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"]


def test_history_carries_into_follow_up():
    agent, client = make_agent([
        response([text("first")], "end_turn"),
        response([text("second")], "end_turn"),
    ])
    agent.ask("one")
    agent.ask("two")
    sent = client.calls[1]["messages"]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert sent[-1]["content"] == "two"

    agent.reset()
    assert agent.history == []


def test_max_turns_guard():
    loop = [response([tool_use(f"t{i}", "list_deals", {})], "tool_use") for i in range(3)]
    agent, _ = make_agent(loop, max_turns=3)
    result = agent.ask("loop forever")
    assert result.stop_reason == "max_turns"
    assert len(result.tool_calls) == 3
