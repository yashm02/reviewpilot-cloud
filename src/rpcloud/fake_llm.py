"""A stand-in for the LLM, for load tests and CI.

It behaves like a real review conversation from the system's point of view:
two turns (one tool call, then submit_review), each taking a configurable time,
and a small token count. So load tests measure the SERVICE (webhooks, queue,
workers, GitHub calls), with LLM latency simulated, at zero API cost.
"""

import time

from reviewpilot.providers import ToolCall, Turn


class FakeLLM:
    name = "fake"
    model = "fake-llm"

    def __init__(self, seconds: float = 2.0, run_tests: bool = False):
        self.seconds = seconds
        self.run_tests = run_tests  # exercise the real sandbox (Docker) path too
        self._turn = 0
        self.tool_output = ""

    def start(self, system, user, tools) -> None:
        self._turn = 0

    def next_turn(self) -> Turn:
        self._turn += 1
        time.sleep(self.seconds / 2)
        usage = {"input_tokens": 3000, "output_tokens": 200}
        if self._turn == 1:
            call = ToolCall("t1", "run_tests", {"target": ""}) if self.run_tests else ToolCall(
                "t1", "list_changed_files", {})  # fmt: skip
            return Turn("", [call], usage)
        first_line = next((ln for ln in self.tool_output.splitlines() if ln.strip()), "")
        return Turn(
            "",
            [ToolCall("t2", "submit_review", {
                "summary": f"Load-test review. Tool said: {first_line[:200]}",
                "verdict": "comment", "findings": []})],
            usage,
        )  # fmt: skip

    def add_results(self, results, note=None) -> None:
        self.tool_output = "\n".join(out for _call, out, _err in results)

    def add_user(self, text) -> None:
        pass
