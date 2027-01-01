"""Behavioural tests for the implementer <-> reviewer dialogue (T-660):
rounds, resolution reports, the findings ledger, persistence and resume,
and escalation with proposals — all against scripted fakes."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.adapters.text import TokenUsage
from harness.cli import app
from harness.contracts import ReviewFindings
from harness.core.errors import EscalationRequired
from harness.folder import ProjectFolder
from harness.journal import (
    latest_escalation_for,
    read_decisions,
    read_progress,
    read_rounds,
)
from harness.stages.implement import ImplementStage
from tests.fakes.configs import VALID_CONFIG
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_inspector import FakeInspector, inspect_result
from tests.fakes.fake_reviewer import ScriptedReviewer, finding
from tests.fakes.scripts import coding, result_of
from tests.fakes.stages import make_dialogue_stage as make_stage
from tests.fakes.stages import make_stage_from

FIXED = datetime(2026, 1, 1, tzinfo=UTC)


def test_fix_and_argue_dialogue_passes_in_two_rounds_and_persists_every_round(
    tmp_path: Path,
) -> None:
    round_one = result_of(finding("F-001", "major", "bug"), finding("F-002", "minor", "style"))
    round_two = result_of(
        finding("F-001", "major", "bug", status="resolved"),
        finding("F-002", "minor", "style", status="declined_accepted"),
        verdict="pass",
        round_number=2,
    )
    reviewer = ScriptedReviewer([round_one, round_two])
    stage, folder = make_stage(tmp_path, reviewer)
    agent = coding(
        ScriptedRun(
            agent_ok(
                "first try",
                decisions=[("concept vs guidelines", "followed concept", "concept wins")],
            )
        ),
        ScriptedRun(
            agent_ok(
                "second try",
                responses=[("F-001", "fixed", "patched"), ("F-002", "declined", "house style")],
                deviations=["used a helper"],
            )
        ),
    )

    stage.run(folder, agent, "")

    round_dir = folder.journal_dir / "tickets" / "T-010"
    for name in (
        "round-01-resolution.json",
        "round-01-resolution.md",
        "round-01-review.json",
        "round-01-review.md",
        "round-02-resolution.json",
        "round-02-review.md",
    ):
        assert (round_dir / name).is_file(), name
    rounds = read_rounds(folder, "T-010")
    assert [r.findings.verdict for r in rounds] == ["changes_requested", "pass"]
    progress = {e.ticket: e for e in read_progress(folder)}
    assert progress["T-010"].rounds == 2
    assert progress["T-010"].deviations == ["used a helper"]
    assert progress["T-010"].summary == "second try"
    # the report's decisions are written by the harness (single writer)
    decisions = [d for d in read_decisions(folder) if d.ticket is not None]
    assert [(d.ticket, d.resolution) for d in decisions] == [("T-010", "followed concept")]
    # round 2: the IA prompt lists the open findings; the RA prompt carries the report
    second_ia_prompt = agent.calls[1][1]
    assert "F-001" in second_ia_prompt and "F-002" in second_ia_prompt
    assert "round 2 of" in second_ia_prompt
    assert "second try" not in reviewer.prompts[0]
    assert "house style" in reviewer.prompts[1]


def test_no_ia_prompt_tells_the_agent_to_write_decisions_md_or_embeds_an_earlier_prompt(
    tmp_path: Path,
) -> None:
    reviewer = ScriptedReviewer(
        [
            result_of(finding("F-001", "major", "bug")),
            result_of(finding("F-001", "major", "bug", status="resolved"), round_number=2),
        ]
    )
    stage, folder = make_stage(tmp_path, reviewer)
    agent = coding(ScriptedRun(agent_ok("a")), ScriptedRun(agent_ok("b")))

    stage.run(folder, agent, "")

    round_one, round_two = agent.calls[0][1], agent.calls[1][1]
    assert "Do **not** write" in round_one
    assert "log it to" not in round_one
    assert "Read, in this order" in round_one
    assert "Read, in this order" not in round_two  # no nested/previous prompt
    assert round_one not in round_two


def test_exhaustion_makes_exactly_n_rounds_one_proposals_call_and_an_actionable_escalation(
    tmp_path: Path,
) -> None:
    always_bad = [
        result_of(finding("F-001", "major", "still wrong", status="open"), round_number=n)
        for n in (1, 2)
    ]
    reviewer = ScriptedReviewer(always_bad)
    proposals = json.dumps(
        {
            "proposals": [
                {
                    "id": 1,
                    "title": "Waive",
                    "description": "waive F-001",
                    "action": "waive",
                    "finding_ids": ["F-001"],
                },
                {
                    "id": 2,
                    "title": "Split",
                    "description": "split it",
                    "action": "split_ticket",
                    "finding_ids": ["F-001"],
                },
            ]
        }
    )
    inspector = FakeInspector([inspect_result(proposals)])
    stage, folder = make_stage(tmp_path, reviewer, max_rounds=2, inspector=inspector)
    agent = coding(ScriptedRun(agent_ok("t1")), ScriptedRun(agent_ok("t2")))

    with pytest.raises(EscalationRequired):
        stage.run(folder, agent, "")

    assert len(agent.calls) == 2
    assert len(reviewer.prompts) == 2
    assert len(inspector.prompts) == 1
    assert "still wrong" in inspector.prompts[0]
    escalation = latest_escalation_for(folder, "T-010")
    assert escalation is not None and escalation.kind == "review_exhausted"
    assert [f.id for f in escalation.ledger] == ["F-001"]
    assert [p.id for p in escalation.proposals] == [1, 2]
    text = (folder.journal_dir / "ESCALATIONS.md").read_text(encoding="utf-8")
    assert "F-001" in text and "1. Waive" in text and "2. Split" in text


def test_unparseable_proposals_fall_back_to_the_fixed_list(tmp_path: Path) -> None:
    reviewer = ScriptedReviewer([result_of(finding("F-001", "major", "x"))])
    inspector = FakeInspector([inspect_result("no json here")])
    stage, folder = make_stage(tmp_path, reviewer, max_rounds=1, inspector=inspector)

    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(ScriptedRun(agent_ok("t"))), "")

    escalation = latest_escalation_for(folder, "T-010")
    assert escalation is not None
    assert [p.action for p in escalation.proposals] == [
        "accept_argument",
        "waive",
        "split_ticket",
        "change_approach",
        "amend_criteria",
    ]


def test_an_objective_red_round_skips_the_reviewer_and_counts_toward_the_cap(
    tmp_path: Path,
) -> None:
    reviewer = ScriptedReviewer([])
    stage, folder = make_stage(tmp_path, reviewer, max_rounds=3, red_pytest_runs=1)

    stage.run(folder, coding(ScriptedRun(agent_ok("a")), ScriptedRun(agent_ok("b"))), "")

    rounds = read_rounds(folder, "T-010")
    assert [r.findings.verdict for r in rounds] == ["changes_requested", "pass"]
    assert [f.id for f in rounds[0].findings.findings] == ["F-OBJ-1"]
    assert rounds[0].findings.findings[0].severity == "blocker"
    assert reviewer.tickets.count("T-010") == 1  # round 1 never reached the reviewer


def test_a_missing_report_adds_f_rpt_1_to_the_reviewer_prompt(tmp_path: Path) -> None:
    reviewer = ScriptedReviewer([])
    stage, folder = make_stage(tmp_path, reviewer, max_rounds=2)
    prose_only = AgentResultLike("I did the work, no JSON here")
    agent = coding(ScriptedRun(prose_only), ScriptedRun(agent_ok("proper report")))

    stage.run(folder, agent, "")

    assert "F-RPT-1" in reviewer.prompts[0]
    first = read_rounds(folder, "T-010")[0]
    assert first.report is None
    assert any(f.id == "F-RPT-1" for f in first.findings.findings)
    assert first.findings.verdict == "changes_requested"  # a major finding blocks the pass


def AgentResultLike(summary: str):  # noqa: N802, ANN201 -- tiny builder for a non-JSON agent reply
    from harness.adapters.coding import AgentResult

    return AgentResult(success=True, summary=summary, usage=TokenUsage(1, 1), cost_usd=0.0)


def test_open_questions_escalate_as_ambiguity_before_any_review(tmp_path: Path) -> None:
    reviewer = ScriptedReviewer([])
    stage, folder = make_stage(tmp_path, reviewer)
    agent = coding(ScriptedRun(agent_ok("blocked", open_questions=["JWT or sessions?"])))

    with pytest.raises(EscalationRequired):
        stage.run(folder, agent, "")

    assert reviewer.prompts == []
    escalation = latest_escalation_for(folder, "T-010")
    assert escalation is not None and escalation.kind == "ambiguity"
    assert "JWT or sessions?" in escalation.context


def test_a_crash_after_round_one_resumes_at_round_two_with_the_ledger_from_disk(
    tmp_path: Path,
) -> None:
    reviewer = ScriptedReviewer([result_of(finding("F-001", "major", "disk-ledger-marker"))])
    stage, folder = make_stage(tmp_path, reviewer)
    crashing = FakeCodingAgent([ScriptedRun(agent_ok("r1")), RuntimeError("crash in round 2")])
    with pytest.raises(Exception, match="crash in round 2"):
        stage.run(folder, crashing, "")
    assert len(read_rounds(folder, "T-010")) == 1

    # a brand-new stage run (fresh process) resumes from the files
    resumed_reviewer = ScriptedReviewer(
        [
            result_of(
                finding("F-001", "major", "disk-ledger-marker", status="resolved"), round_number=2
            )
        ]
    )
    stage2, _ = make_stage_from(folder, resumed_reviewer, stage)
    agent = coding(ScriptedRun(agent_ok("r2")))
    stage2.run(folder, agent, "")

    assert "round 2 of" in agent.calls[0][1]
    assert "disk-ledger-marker" in agent.calls[0][1]
    assert [r.round for r in read_rounds(folder, "T-010")] == [1, 2]


def _escalated(tmp_path: Path) -> tuple[ImplementStage, ProjectFolder]:
    reviewer = ScriptedReviewer([result_of(finding("F-001", "major", "x"))])
    stage, folder = make_stage(tmp_path, reviewer, max_rounds=1)
    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(ScriptedRun(agent_ok("t"))), "")
    folder.write_text(folder.harness_config_yaml, VALID_CONFIG)
    return stage, folder


def test_resolve_choose_records_the_proposal_and_restarts_the_unit_at_round_one(
    tmp_path: Path,
) -> None:
    stage, folder = _escalated(tmp_path)

    outcome = CliRunner().invoke(
        app, ["resolve", "--project", str(tmp_path), "--ticket", "T-010", "--choose", "4"]
    )

    assert outcome.exit_code == 0, outcome.output
    escalation = latest_escalation_for(folder, "T-010")
    assert escalation is not None and escalation.resolution is not None
    assert "Chosen proposal 4: Retry with a different approach" in escalation.resolution
    # round files were archived, not deleted
    assert read_rounds(folder, "T-010") == []
    assert list((folder.journal_dir / "tickets" / "T-010").glob("archive-*/round-01-review.json"))

    agent = coding(ScriptedRun(agent_ok("fresh start")))
    stage.reviewer = ScriptedReviewer([])
    stage.run(folder, agent, "")
    first_prompt = agent.calls[0][1]
    assert "Chosen proposal 4" in first_prompt
    assert "Read, in this order" in first_prompt  # round 1 again, fresh cap


def test_resolve_choose_and_answer_together_exit_one(tmp_path: Path) -> None:
    _escalated(tmp_path)
    outcome = CliRunner().invoke(
        app,
        [
            "resolve",
            "--project",
            str(tmp_path),
            "--ticket",
            "T-010",
            "--choose",
            "1",
            "--answer",
            "x",
        ],
    )
    assert outcome.exit_code == 1


def test_resolve_choose_with_an_unknown_proposal_number_exits_one(tmp_path: Path) -> None:
    _stage, folder = _escalated(tmp_path)
    outcome = CliRunner().invoke(
        app, ["resolve", "--project", str(tmp_path), "--ticket", "T-010", "--choose", "9"]
    )
    assert outcome.exit_code == 1
    assert "no proposal 9" in outcome.output
    latest = latest_escalation_for(folder, "T-010")
    assert latest is not None and latest.resolution is None


def test_validate_against_flags_missing_responses() -> None:
    from harness.contracts import ResolutionReport

    prior = ReviewFindings(
        verdict="changes_requested",
        findings=[
            finding("F-001", "major"),
            finding("F-002", "minor", status="declined_rejected"),
            finding("F-003", "major", status="resolved"),
        ],
    )
    report = ResolutionReport(summary="s").validate_against(prior)
    assert [(r.finding_id, r.action) for r in report.finding_responses] == [
        ("F-001", "declined"),
        ("F-002", "declined"),
    ]
    assert report.finding_responses[0].explanation == "(no response given)"
