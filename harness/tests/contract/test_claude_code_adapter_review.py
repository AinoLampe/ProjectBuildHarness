"""Behavioural tests for `ClaudeCodeAdapter.review()` (T-140, T-340, T-650): fresh
session, read-only tools, the configured review model, and a structured
findings ledger — exercised against an injected process runner, no real `claude`
process.

The verdict JSON lives *inside* the real CLI envelope's `result` text, not
at the envelope's top level (T-340) — `make_adapter_recording_commands`
builds that real envelope shape around each scripted verdict."""

import json
import subprocess
from pathlib import Path

from harness.adapters.claude_code import ClaudeCodeAdapter


def _envelope(result_text: str, *, input_tokens: int = 5, output_tokens: int = 7) -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": result_text,
            "total_cost_usd": 0.01,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        }
    )


def make_adapter_recording_commands(
    stdout: str,
) -> tuple[ClaudeCodeAdapter, list[list[str]]]:
    recorded: list[list[str]] = []

    def recording_runner(
        command: list[str], cwd: Path, stdin: str
    ) -> "subprocess.CompletedProcess[str]":
        # the prompt travels on stdin (PBH-49); keep it next to its argv
        assert stdin not in command
        recorded.append([*command, stdin])
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")

    adapter = ClaudeCodeAdapter(
        project_root=Path("/project"),
        implement_model="claude-sonnet-4-6",
        review_model="claude-opus-4-8",
        process_runner=recording_runner,
    )
    return adapter, recorded


PASSING = json.dumps({"round": 1, "verdict": "pass", "findings": [], "summary": "ok"})
FAILING = json.dumps(
    {
        "round": 1,
        "verdict": "changes_requested",
        "summary": "needs work",
        "findings": [
            {
                "id": "F-001",
                "severity": "major",
                "category": "tests",
                "location": "src/a.py:3",
                "description": "missing edge case test",
                "required_action": "add one",
            },
            {
                "id": "F-002",
                "severity": "nit",
                "description": "naming",
                "status": "resolved",
            },
        ],
    }
)


def test_review_uses_a_fresh_session_with_no_resume_or_continue_flags() -> None:
    adapter, recorded = make_adapter_recording_commands(_envelope(PASSING))
    adapter.review("T-080", [], "criteria", "tests green", "orchestrator-built prompt")

    command = recorded[0]
    assert "--resume" not in command
    assert "--continue" not in command


def test_review_uses_read_only_tools_only() -> None:
    adapter, recorded = make_adapter_recording_commands(_envelope(PASSING))
    adapter.review("T-080", [], "criteria", "tests green", "prompt")

    command = recorded[0]
    tools = command[command.index("--allowedTools") + 1]
    assert set(tools.split(",")) == {"Read", "Glob", "Grep"}


def test_review_uses_the_configured_review_model_and_exact_prompt() -> None:
    adapter, recorded = make_adapter_recording_commands(_envelope(PASSING))
    adapter.review("T-080", [], "criteria", "tests green", "the exact orchestrator prompt")

    command = recorded[0]
    assert command[command.index("--model") + 1] == "claude-opus-4-8"
    assert command[-1] == "the exact orchestrator prompt"


def test_review_returns_a_passing_ledger() -> None:
    adapter, _ = make_adapter_recording_commands(_envelope(PASSING))
    result = adapter.review("T-080", [], "criteria", "tests green", "prompt")
    assert result.passed is True
    assert result.reasons == []
    assert result.findings.summary == "ok"


def test_review_returns_a_failing_ledger_with_derived_reasons() -> None:
    adapter, _ = make_adapter_recording_commands(_envelope(FAILING))
    result = adapter.review("T-080", [], "criteria", "tests green", "prompt")
    assert result.passed is False
    assert [f.id for f in result.findings.findings] == ["F-001", "F-002"]
    # only unresolved findings are rendered as reasons
    assert result.reasons == ["F-001 [major] src/a.py:3 — missing edge case test"]


def test_review_extracts_usage_and_real_cost_from_the_envelope() -> None:
    adapter, _ = make_adapter_recording_commands(
        _envelope(PASSING, input_tokens=42, output_tokens=99)
    )
    result = adapter.review("T-080", [], "criteria", "tests green", "prompt")
    assert result.usage.input_tokens == 42
    assert result.usage.output_tokens == 99
    assert result.cost_usd == 0.01


def test_ledger_embedded_in_prose_or_fencing_is_still_parsed() -> None:
    stdout = _envelope(f"Here is my assessment:\n```json\n{PASSING}\n```\nDone.")
    adapter, _ = make_adapter_recording_commands(stdout)
    result = adapter.review("T-080", [], "criteria", "tests green", "prompt")
    assert result.passed is True


def test_unparseable_top_level_stdout_is_a_failed_review_not_an_exception() -> None:
    adapter, recorded = make_adapter_recording_commands("not json at all")
    result = adapter.review("T-080", [], "criteria", "tests green", "prompt")
    assert result.passed is False
    assert result.findings.findings[0].id == "F-RPT-1"
    assert len(recorded) == 1


def test_unparseable_ledger_gets_a_synthetic_report_finding_and_no_second_process() -> None:
    stdout = _envelope("I looked at it and it seems okay, no structured ledger here.")
    adapter, recorded = make_adapter_recording_commands(stdout)
    result = adapter.review("T-080", [], "criteria", "tests green", "prompt")
    assert result.passed is False
    finding = result.findings.findings[0]
    assert (finding.id, finding.severity) == ("F-RPT-1", "blocker")
    assert len(recorded) == 1  # no re-ask process (000-overview §6)
    assert result.cost_usd == 0.01  # the spend is still accounted for


def test_inspect_is_read_only_fresh_and_uses_the_review_model() -> None:
    adapter, recorded = make_adapter_recording_commands(_envelope("summary text"))

    result = adapter.inspect("survey this")

    command = recorded[0]
    assert "--resume" not in command
    assert "--continue" not in command
    tools = command[command.index("--allowedTools") + 1]
    assert set(tools.split(",")) == {"Read", "Glob", "Grep"}
    assert command[command.index("--model") + 1] == "claude-opus-4-8"
    assert command[-1] == "survey this"
    assert result.success is True
    assert result.summary == "summary text"
    assert result.cost_usd == 0.01
    assert result.usage.input_tokens == 5
