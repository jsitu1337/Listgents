"""Claude 5.5 models reject forced tool use, so structured calls offer the tool with tool_choice "auto"."""

from types import SimpleNamespace as NS

import pytest

from listgents.config import Settings
from listgents.inbox.llm import call_structured

TOOL = {"name": "record_x", "description": "d", "input_schema": {"type": "object", "properties": {}}}


class Fake:
    def __init__(self, replies):
        self.replies, self.sent = list(replies), []
        self.messages = self

    def create(self, **kw):
        self.sent.append(kw)
        return self.replies.pop(0)


def tool_reply(data):
    return NS(content=[NS(type="tool_use", name="record_x", input=data)], usage=NS(input_tokens=10, output_tokens=5))


def text_reply():
    return NS(content=[NS(type="text", text="Sure! Here's what I found...")], usage=NS(input_tokens=8, output_tokens=4))


def test_never_forces_the_tool():
    c = Fake([tool_reply({"a": 1})])
    data, tokens = call_structured(c, Settings(api_key="k", model="claude-sonnet-5-5"), system="S", user="U", tool=TOOL)
    assert data == {"a": 1} and tokens == {"input": 10, "output": 5}
    sent = c.sent[0]
    assert sent["tool_choice"] == {"type": "auto"} and sent["tools"] == [TOOL]
    assert "Answer only by calling the `record_x` tool" in sent["system"]
    assert not any(k in sent for k in ("temperature", "top_p", "top_k", "thinking"))


def test_asks_again_once_if_it_answers_in_text():
    c = Fake([text_reply(), tool_reply({"ok": True})])
    data, tokens = call_structured(c, Settings(api_key="k"), system="S", user="U", tool=TOOL)
    assert data == {"ok": True} and tokens == {"input": 18, "output": 9}
    assert c.sent[1]["messages"][-1]["content"] == "Please answer by calling the `record_x` tool."
    with pytest.raises(RuntimeError):
        call_structured(Fake([text_reply(), text_reply()]), Settings(api_key="k"), system="S", user="U", tool=TOOL)
