"""Platform chat-JSONL -> the rows LLaMA-Factory's sharegpt loader reads.

The platform takes OpenAI's chat format, including tool calling: a "tools"
array, assistant turns with "tool_calls" (content null), and "tool" turns
answering them. Each line becomes plain role/content turns, with `arguments`
parsed from its JSON string into an object before rendering; rendered as a
string it is encoded twice and the model learns escaped JSON. The engine's
`openai` formatting also appends "detailed thinking off" to every system
prompt, so a dataset sent to it unconverted trains on text nobody wrote.

    assistant + tool_calls  -> {"role": "function_call",
                                "content": '[{"name": ..., "arguments": {...}}]'}
    consecutive tool turns  -> one {"role": "tool", "content": ...}
    tools                   -> a JSON string column ("" when absent)

The engine's sharegpt loader requires turns to alternate user-side
(user/tool) and assistant-side (assistant/function_call), and silently skips
an example that doesn't; parallel tool results are therefore merged into
one observation, joined the way Qwen's template separates <tool_response>s.

The backend validator has already checked every line; a line this module
cannot convert means the file did not come through it (run-local). The job
is refused: training on the lines that did convert would silently drop data.
"""
import json
from pathlib import Path

# Qwen's template wraps an observation in <tool_response>...</tool_response>;
# several results inside one observation are separated like this (the same
# join LLaMA-Factory's own openai converter uses).
TOOL_RESPONSE_JOIN = "\n</tool_response>\n<tool_response>\n"


class InvalidDataset(ValueError):
    """A line the engine could not train on. Not retryable."""


def convert_example(example: dict) -> dict:
    messages = example.get("messages")
    if not isinstance(messages, list):
        raise InvalidDataset('no "messages" array')

    # Parallel results may arrive in any order of the pending call ids (the
    # validator allows it), and the merged observation keeps no ids, so the
    # results are buffered by tool_call_id and emitted in the order of the
    # assistant turn's tool_calls. Emitted in arrival order, Rome's result
    # trains against the Paris call.
    turns, tool_results, call_ids = [], {}, []

    def flush_tools():
        if not tool_results:
            return
        order = [i for i in call_ids if i in tool_results]
        if len(order) != len(tool_results):
            raise InvalidDataset("a tool result answers no call of the assistant turn before it")
        turns.append({"role": "tool",
                      "content": TOOL_RESPONSE_JOIN.join(tool_results[i] for i in order)})
        tool_results.clear()

    for msg in messages:
        role = msg.get("role")
        if role == "tool":
            call_id = msg.get("tool_call_id")
            if call_id in tool_results:
                raise InvalidDataset(f"two tool results answer call {call_id!r}")
            tool_results[call_id] = msg.get("content") or ""
            continue
        flush_tools()
        if role == "assistant" and msg.get("tool_calls"):
            call_ids = [call.get("id") for call in msg["tool_calls"]]
            calls = []
            for call in msg["tool_calls"]:
                fn = call["function"]
                try:
                    arguments = json.loads(fn["arguments"])
                except (TypeError, json.JSONDecodeError) as exc:
                    raise InvalidDataset(f"tool call arguments are not JSON: {exc}") from None
                calls.append({"name": fn["name"], "arguments": arguments})
            turns.append({"role": "function_call", "content": json.dumps(calls, ensure_ascii=False)})
        else:
            turns.append({"role": role, "content": msg.get("content") or ""})
    flush_tools()

    tools = example.get("tools")
    return {"messages": turns, "tools": json.dumps(tools, ensure_ascii=False) if tools else ""}


def convert_file(src: Path, dst: Path, label: str = "training file") -> int:
    """Convert a chat-JSONL file; returns the number of examples written.
    `label` ("training file", "validation file") names the file in errors."""
    n = 0
    with open(src, encoding="utf-8-sig") as fin, open(dst, "w", encoding="utf-8") as fout:
        try:
            for line_no, line in enumerate(fin, start=1):
                if not line.strip():
                    continue
                try:
                    row = convert_example(json.loads(line))
                except (json.JSONDecodeError, InvalidDataset, KeyError, TypeError, AttributeError) as exc:
                    raise InvalidDataset(
                        f"{label}, line {line_no}: cannot convert for training ({exc})") from None
                fout.write(json.dumps(row, ensure_ascii=False) + "\n")
                n += 1
        except UnicodeDecodeError:
            raise InvalidDataset(f"{label} is not valid UTF-8; re-save it as UTF-8") from None
    return n
