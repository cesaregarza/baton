"""The event-stream client's request and session-record checks on synthetic requests and records."""

from __future__ import annotations

import json

from baton.experiments.graph.isolation import record_problems, request_problems

DEVELOPER = {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "rules"}]}
USER = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "probe"}]}
EFFORTS = frozenset({"low", "high"})  # what the model's catalog entry advertises
REASONING = {"type": "configuration_update", "reasoning": {"effort": "high"}}
UNADVERTISED = {**REASONING, "reasoning": {"effort": "any text at all"}}
PLAIN = {"type": "response.create", "model": "m", "tool_choice": "auto", "input": [REASONING, DEVELOPER, USER]}


def setting(effort: str) -> dict:
    return {**REASONING, "reasoning": {"effort": effort}}


def test_only_a_plain_turn_holding_baton_text_once_passes_the_request_check() -> None:
    def problems(request, instructions="rules", *, prewarm=False, efforts=EFFORTS):
        return request_problems(request, instructions, "probe", prewarm=prewarm, efforts=efforts)

    # The client reads the instructions file trimmed; a prewarm holds the instructions and no content.
    assert problems(PLAIN, "rules\n") == []
    assert problems({**PLAIN, "input": [DEVELOPER]}, prewarm=True) == []
    for effort in EFFORTS:  # every effort the entry advertises, and no other
        assert problems({**PLAIN, "input": [setting(effort), DEVELOPER, USER]}) == []
    other_text = {**DEVELOPER, "content": [{"type": "input_text", "text": "environment context"}]}
    for changed, problem in (
        ({"tools": []}, "a tools field"),
        ({"input": [DEVELOPER, USER, {"type": "additional_tools", "items": [{"tools": []}]}]}, "of type additional"),
        ({"input": [{**REASONING, "tools": []}, DEVELOPER, USER]}, "a tools field"),
        ({"input": [{**REASONING, "reasoning": {"effort": "high", "x": 1}}, DEVELOPER, USER]}, "of type configuration"),
        ({"input": [UNADVERTISED, DEVELOPER, USER]}, "item 0 of type configuration_update"),
        ({"instructions": "more"}, "the request field instructions"),
        ({"input": [DEVELOPER, USER, USER]}, "the content 2 times"),
        ({"input": [other_text, DEVELOPER, USER]}, "a developer message with other text"),
        ({"input": [USER]}, "no developer message"),
    ):
        found = problems({**PLAIN, **changed})
        assert any(problem in one for one in found), (changed, found)
    assert problems(PLAIN, efforts=frozenset()) == ["input item 0 of type configuration_update"]
    assert "no developer message holding the instructions" in problems({**PLAIN, "input": []}, prewarm=True)


def test_a_session_record_passes_only_with_messages_reasoning_and_the_reasoning_setting() -> None:
    def line(kind, **payload):
        return json.dumps({"type": kind, "payload": payload}, ensure_ascii=False)

    plain = [
        line("session_meta", id="t"),
        line("response_item", **REASONING),
        line("response_item", type="message", role="assistant", content=[{"type": "output_text", "text": "a\u2028b"}]),
        line("response_item", type="reasoning"),
        line("event_msg", type="item_completed", item={"type": "AgentMessage"}),
        line("event_msg", type="token_count"),
    ]
    assert record_problems("\n".join(plain), EFFORTS) == []
    for effort in EFFORTS:
        assert record_problems(line("response_item", **setting(effort)), EFFORTS) == []
    for refused in (
        UNADVERTISED,
        {**REASONING, "text": "more"},
        {**REASONING, "reasoning": {"effort": "high", "summary": "concise"}},
        {**REASONING, "reasoning": {"effort": ["high"]}},
        {"type": "configuration_update"},
    ):
        assert record_problems(line("response_item", **refused), EFFORTS) == ["a configuration_update item at line 1"]
    assert record_problems(line("response_item", **REASONING), frozenset()) == ["a configuration_update item at line 1"]
    assert record_problems(line("response_item", type="function_call", name="exec"), EFFORTS) == [
        "a function_call item at line 1"
    ]
    assert record_problems(line("event_msg", type="item_completed", item={"type": "CommandExecution"}), EFFORTS) == [
        "a CommandExecution item event at line 1"
    ]
    assert record_problems(line("compacted") + "\nnot json", EFFORTS) == [
        "an entry of type compacted at line 1",
        "an unreadable entry at line 2",
    ]
