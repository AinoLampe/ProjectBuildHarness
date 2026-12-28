"""Typer CLI entry points (concept §17): `run`, `status`, `gate`. Wires the
orchestrator (T-220) and config (T-030); `status` reads the journal (T-050);
`gate` drives a gate decision (T-150) directly against the folder.
"""

import hashlib
import io
import json
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal, cast

import typer
import yaml

from harness.adapters.anthropic_text import AnthropicTextAdapter
from harness.adapters.claude_cli import (
    UsageLimitReached,
    preflight_subscription,
    require_effort_support,
)
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.adapters.text import DEFAULT_MAX_TOKENS, TextStageAdapter
from harness.budget import RATE_TABLE, BudgetGuard, ModelRate
from harness.completion import approval_state, unfinished_stages
from harness.config import HarnessConfig, ModelRoute, load_config
from harness.contracts import CheckCommands, InterviewAnswers, InterviewRound, ItemDecision
from harness.core.clock import Clock, SystemClock
from harness.core.errors import (
    AdapterError,
    ConfigError,
    DagCycleError,
    DagReferenceError,
    GateRejected,
    HarnessError,
    SandboxSetupError,
    StageError,
)
from harness.drift import is_open, latest_drift
from harness.editor import edit_text
from harness.folder import ProjectFolder
from harness.freeze import latest_version
from harness.gates import GateResponse, apply_gate
from harness.journal import (
    CLOSING_ACTIONS,
    EscalationRecord,
    GateOutcome,
    ProgressEntry,
    RoundRecord,
    RunLogEntry,
    choose_proposal,
    edited_before_rerun,
    latest_escalation_for,
    latest_gate_outcome,
    latest_run,
    open_escalations,
    read_decisions,
    read_increment,
    read_merges,
    read_progress,
    read_rounds,
    read_run_log,
    read_sessions,
    record_gate_outcome,
    resolve_escalation,
    spend_by_stage,
    spend_total,
)
from harness.orchestrator import Orchestrator
from harness.processes import stop_on_signals
from harness.protected import check_interrupted
from harness.sandbox import Sandbox
from harness.stages.concept import check_phasing, sync_phasing
from harness.stages.implement import (
    FINAL_ACCEPTANCE_MARKER,
    acceptance_unit_id,
    close_unit_id,
    current_unit_bases,
    parse_epic_file,
    parse_ticket_file,
    plan_parallel_batches,
)
from harness.stages.requirements import parse_ambiguity_lines, parse_requirement_lines
from harness.stages.survey import is_greenfield, read_survey_mode

app = typer.Typer(help="AI harness for project initialisation.")


@app.callback()
def _stop_commands_on_signals(ctx: typer.Context) -> None:  # pyright: ignore[reportUnusedFunction]
    # every command: also preflight checks start processes (PBH-55)
    ctx.with_resource(stop_on_signals())
    _print_what_the_output_cannot_show()


def _print_what_the_output_cannot_show() -> None:
    """Redirected output is not UTF-8 on every system (cp1252 on Windows). A
    character it lacks, e.g. in a text of a model, must not end the run: it is
    printed as `?` (PBH-61)."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")


_STAGE_ARTIFACTS = ("requirements", "concept", "guidelines", "tickets", "implement")
# the stages with an approval, which `harness gate` can answer
_GATE_STAGES = ("requirements", "survey", "concept", "guidelines", "tickets")


def interactive_gate_io(artifact: str) -> GateResponse:
    """Ask until there is a usable answer: a typing error or an abandoned edit
    must not reject the result, which would pay for a new one (PBH-53)."""
    typer.echo(artifact)
    while True:
        decision = typer.prompt("approve / edit / reject").strip().lower()
        if decision == "approve":
            return GateResponse(decision="approve")
        if decision == "edit":
            # the whole artifact opens in $EDITOR, not a one-line prompt (T-630)
            edited = edit_text(artifact)
            if edited is not None:
                return GateResponse(decision="edit", edited_artifact=edited)
            typer.echo("The edit was abandoned; nothing was changed.")
        elif decision == "reject":
            return GateResponse(decision="reject", feedback=typer.prompt("feedback"))
        else:
            typer.echo(f"Unknown answer {decision!r}: type approve, edit or reject.")


_ITEM_CHOICES: dict[str, Literal["accept", "reject", "defer"]] = {
    "accept": "accept",
    "reject": "reject",
    "defer": "defer",
}


def _prompt_text(label: str) -> str:
    """One reply; `!edit` opens the editor for multi-line text."""
    reply = typer.prompt(label, default="", show_default=False)
    if reply.strip() == "!edit":
        edited = edit_text("")
        return (edited or "").strip()
    return reply.strip()


def interactive_ask_user(interview: InterviewRound) -> InterviewAnswers:
    """Walk one interview round item by item (T-630): blocking questions need
    text (or `!defer`); assumptions and suggestions take accept / reject /
    defer, blank meaning accept."""
    items: list[ItemDecision] = []
    typer.echo(f"--- interview round {interview.round} ---")
    for item in interview.blocking:
        typer.echo(f"[{item.id}] ({item.severity}) {item.text}")
        reply = _prompt_text("answer (!edit for multi-line, !defer to postpone)")
        while not reply:
            typer.echo("a blocking question needs an answer")
            reply = _prompt_text("answer")
        if reply == "!defer":
            items.append(ItemDecision(id=item.id, decision="defer"))
        else:
            items.append(ItemDecision(id=item.id, decision="answer", text=reply))
    for kind, group in (
        ("assumption", interview.assumptions),
        ("suggestion", interview.suggestions),
    ):
        for item in group:
            typer.echo(f"[{item.id}] ({item.severity}) {kind}: {item.text}")
            reply = typer.prompt("accept / reject / defer", default="accept").strip().lower()
            choice = _ITEM_CHOICES.get(reply)
            if choice is None:
                typer.echo(f"unrecognised {reply!r}; taking it as accept")
                choice = "accept"
            items.append(ItemDecision(id=item.id, decision=choice))
    return InterviewAnswers(items=items)


class AnswersFile:
    """Scripted runs: a JSON list with one `InterviewAnswers` per round of the
    interview, in order. An exhausted file is an error, never silence (T-630).
    A resumed interview skips the entries of the rounds it had saved, so the
    same command can be run again (PBH-29)."""

    def __init__(self, path: Path) -> None:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ConfigError(f"{path} must contain a JSON list of InterviewAnswers objects")
        self.name = path.name
        self.rounds = [
            InterviewAnswers.model_validate(entry) for entry in cast("list[object]", raw)
        ]
        self.used = 0

    def replayed(self) -> None:
        self.used += 1

    def __call__(self, interview: InterviewRound) -> InterviewAnswers:
        if self.used >= len(self.rounds):
            raise StageError(
                f"the answers file {self.name} is exhausted: it has {len(self.rounds)} round(s) "
                f"but interview round {interview.round} needs another"
            )
        self.used += 1
        return self.rounds[self.used - 1]


def answers_file_ask_user(path: Path) -> Callable[[InterviewRound], InterviewAnswers]:
    return AnswersFile(path)


def _echo_escalation_detail(escalation: EscalationRecord) -> None:
    for finding in escalation.ledger:
        typer.echo(f"      finding {finding.render()} [{finding.status}]")
    for proposal in escalation.proposals:
        typer.echo(f"      proposal {proposal.id}: {proposal.title} — {proposal.description}")


def _load_config(
    folder: ProjectFolder, on_warning: Callable[[str], None] | None = None
) -> HarnessConfig:
    """The project's config; a mistake in it ends the command with its
    message, without a traceback (PBH-79)."""
    try:
        return load_config(folder.harness_config_yaml, on_warning=on_warning)
    except ConfigError as exc:
        typer.echo(f"Config error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _merged_rate_table(config: HarnessConfig) -> dict[str, ModelRate]:
    """`budget.model_rates` overrides/extends `RATE_TABLE`'s defaults
    (T-370)."""
    merged = dict(RATE_TABLE)
    for model, rate in config.budget.model_rates.items():
        merged[model] = ModelRate(
            input_per_mtok_usd=rate.input_per_mtok_usd, output_per_mtok_usd=rate.output_per_mtok_usd
        )
    return merged


def _from_route(route: ModelRoute) -> AnthropicTextAdapter:
    return AnthropicTextAdapter.from_api_key(
        route.model, route.max_tokens or DEFAULT_MAX_TOKENS, route.effort
    )


def _text_adapter(config: HarnessConfig, route: ModelRoute) -> TextStageAdapter:
    """The text adapter for one stage route under the configured backend: the
    Anthropic API (`api`) or the `claude` CLI on the subscription (PBH-3)."""
    if config.subscription_mode:
        return ClaudeCodeTextAdapter(
            route.model, route.max_tokens or DEFAULT_MAX_TOKENS, effort=route.effort
        )
    return _from_route(route)


def preflight_backend(config: HarnessConfig, environ: Mapping[str, str] | None = None) -> None:
    """Fail early, before any stage runs, when the subscription backend cannot
    work: `claude` missing/too old/not logged in, or — for the in-container
    agent — the OAuth token the container needs is not set on the host (PBH-3).
    A no-op for the `api` backend."""
    if not config.subscription_mode:
        return
    env = os.environ if environ is None else environ
    try:
        preflight_subscription()
        if config.sandbox.agent_in_container:
            missing = [name for name in config.agent_env_passthrough if not env.get(name)]
            if missing:
                raise AdapterError(
                    f"agent_in_container needs {', '.join(missing)} in the environment — run "
                    "`claude setup-token` and export the token it prints"
                )
    except AdapterError as exc:
        typer.echo(f"Preflight failed (runtime.backend: claude_subscription): {exc}", err=True)
        raise typer.Exit(code=1) from exc


def preflight_effort(folder: ProjectFolder, config: HarnessConfig) -> None:
    """When an effort is configured, fail before the first paid call if the
    `claude` that would receive `--effort` does not know it (PBH-20)."""
    models = config.models
    agent_routes = [models.implement, models.review, models.survey]
    agent_effort = any(route is not None and route.effort for route in agent_routes)
    text_effort = any(route.effort for route in models.text_routes().values())
    try:
        # text stages use the host's `claude` on a subscription, the API otherwise
        host_agent = agent_effort and not config.sandbox.agent_in_container
        if host_agent or (text_effort and config.subscription_mode):
            require_effort_support()
        if agent_effort and config.sandbox.agent_in_container:
            sandbox = Sandbox(root=folder.root, container_image=config.sandbox.container_image)
            require_effort_support(
                command=sandbox.build_docker_command(["claude", "--help"], env=[])
            )
    except AdapterError as exc:
        typer.echo(f"Preflight failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def preflight_sandbox(folder: ProjectFolder, config: HarnessConfig) -> None:
    """Fail before the first paid call when Docker or the container image is
    not usable (PBH-40). Skipped when the configuration runs nothing in a
    container."""
    implementation = config.implementation
    if not (
        implementation.review.require_tests_green
        or implementation.epics.acceptance_tests
        or config.sandbox.agent_in_container
    ):
        return
    sandbox = Sandbox(
        root=folder.root,
        container_image=config.sandbox.container_image,
        default_timeout_s=config.sandbox.command_timeout_s,
        run_as_host_user=config.sandbox.user == "host",
    )
    try:
        sandbox.preflight()
    except SandboxSetupError as exc:
        typer.echo(f"Preflight failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def build_orchestrator(folder: ProjectFolder, config: HarnessConfig, clock: Clock) -> Orchestrator:
    """Build a real, single-provider (v0) orchestrator from config. Tests
    monkeypatch this function to inject fakes instead."""
    concept_adapter = _text_adapter(config, config.models.concept)
    guidelines_adapter = _text_adapter(config, config.models.guidelines)
    tickets_adapter = _text_adapter(config, config.models.tickets)
    requirements_route = config.models.requirements
    requirements_adapter = _text_adapter(config, requirements_route) if requirements_route else None
    sandbox = Sandbox(
        root=folder.root,
        network=config.sandbox.network,
        container_image=config.sandbox.container_image,
        ephemeral=config.sandbox.ephemeral,
        default_timeout_s=config.sandbox.command_timeout_s,
        agent_network=config.sandbox.agent_network,
        run_as_host_user=config.sandbox.user == "host",
    )
    coding_adapter = ClaudeCodeAdapter(
        project_root=folder.root,
        implement_model=config.models.implement.model,
        review_model=config.models.review.model,
        command_timeout_s=config.implementation.agent_timeout_s,
        sandbox=sandbox,
        agent_in_container=config.sandbox.agent_in_container,
        agent_env_passthrough=config.agent_env_passthrough,
        subscription=config.subscription_mode,
        implement_effort=config.models.implement.effort,
        review_effort=config.models.review.effort,
    )
    budget_guard = BudgetGuard(
        max_usd_per_run=config.budget.max_usd_per_run,
        warn_at_usd=config.budget.warn_at_usd,
        rate_table=_merged_rate_table(config),
        enforce=not config.subscription_mode,
    )
    survey_route = config.models.survey
    inspector_adapter = (
        ClaudeCodeAdapter(
            project_root=folder.root,
            implement_model=config.models.implement.model,
            review_model=survey_route.model,
            command_timeout_s=config.implementation.agent_timeout_s,
            sandbox=sandbox,
            agent_in_container=config.sandbox.agent_in_container,
            agent_env_passthrough=config.agent_env_passthrough,
            subscription=config.subscription_mode,
            review_effort=survey_route.effort,
        )
        if survey_route is not None
        else coding_adapter
    )
    return Orchestrator(
        folder=folder,
        inspector_adapter=inspector_adapter,
        config=config,
        clock=clock,
        concept_adapter=concept_adapter,
        guidelines_adapter=guidelines_adapter,
        tickets_adapter=tickets_adapter,
        requirements_adapter=requirements_adapter,
        coding_adapter=coding_adapter,
        reviewer_adapter=coding_adapter,
        sandbox=sandbox,
        gate_io=interactive_gate_io,
        ask_user=interactive_ask_user,
        budget_guard=budget_guard,
        on_warning=lambda message: typer.echo(message, err=True),
        on_notice=typer.echo,
    )


@app.command()
def run(
    project: Path = typer.Option(..., "--project", help="Project folder root."),
    from_stage: str | None = typer.Option(
        None, "--from", help=f"Resume from one of: {', '.join(_STAGE_ARTIFACTS)}."
    ),
    answers_file: Path | None = typer.Option(
        None,
        "--answers-file",
        help="JSON list of InterviewAnswers, one per interview round, for scripted runs. "
        "A resumed interview skips the entries of the rounds already answered.",
    ),
) -> None:
    """Run the full pipeline (or resume — the orchestrator is idempotent).
    `--from <stage>` forces regeneration from that stage onward, moving its
    current artifacts aside rather than discarding them (T-330)."""
    if from_stage is not None and from_stage not in _STAGE_ARTIFACTS:
        typer.echo(f"--from must be one of: {', '.join(_STAGE_ARTIFACTS)}", err=True)
        raise typer.Exit(code=1)

    folder = ProjectFolder(project)
    # before the config is loaded or `--from` moves anything (PBH-70)
    stamp = SystemClock().now().strftime("%Y%m%dT%H%M%SZ")
    if project.is_dir() and (changed := check_interrupted(project, stamp)):
        typer.echo(changed, err=True)
        raise typer.Exit(code=7)
    config = _load_config(folder, on_warning=lambda m: typer.echo(m, err=True))
    preflight_backend(config)
    preflight_sandbox(folder, config)
    preflight_effort(folder, config)
    orchestrator = build_orchestrator(folder, config, SystemClock())
    if answers_file is not None:
        orchestrator.ask_user = answers_file_ask_user(answers_file)
    if from_stage is not None:
        orchestrator.invalidate_from(from_stage)
    result = orchestrator.run()

    typer.echo(f"Completed stages: {', '.join(result.completed_stages)}")

    if result.halted and result.halt_reason == "usage_limit":
        typer.echo("Paused — the Claude subscription limit was reached:")
        for warning in result.warnings:
            typer.echo(f"  - {warning}")
        typer.echo(
            "Nothing is lost: finished stages and tickets are kept. Run `harness run "
            f"--project {project}` again once the limit has reset to resume."
        )
        raise typer.Exit(code=6)

    if result.halted and result.halt_reason == "call_failed":
        typer.echo("Stopped — a model call failed:")
        for warning in result.warnings:
            typer.echo(f"  - {warning}")
        typer.echo(
            "No review round was used. Fix the cause, then run `harness run "
            f"--project {project}` again to resume."
        )
        raise typer.Exit(code=8)

    if result.halted and result.halt_reason == "setup_error":
        typer.echo("Stopped — the setup does not work:")
        for warning in result.warnings:
            typer.echo(f"  - {warning}")
        typer.echo(
            "No review round was used. Fix the setup, then run `harness run "
            f"--project {project}` again to resume."
        )
        raise typer.Exit(code=7)

    if result.halted and result.halt_reason == "escalation":
        typer.echo("Escalated — this run needs human input before it can continue:")
        for warning in result.warnings:
            typer.echo(f"  - {warning}")
        for escalation in open_escalations(folder):
            # several can be open: whose findings and proposals follow
            typer.echo(f"  [{escalation.kind}] {escalation.ticket or 'run'}:")
            _echo_escalation_detail(escalation)
        typer.echo(
            "Run `harness status --project <dir>` to see open escalations, then "
            "`harness resolve --project <dir> --ticket <id> --answer ...` (or `--choose N` "
            "to pick a numbered proposal) to answer one."
        )
        raise typer.Exit(code=5)

    if result.warnings:
        typer.echo("Warnings:")
        for warning in result.warnings:
            typer.echo(f"  - {warning}")

    if result.halted:
        typer.echo(f"Halted: {result.halt_reason}")
        if result.halt_reason == "phase_boundary":
            typer.echo(
                "The active phase is implemented. Run `harness phase --project "
                f"{project} --next` to activate the next phase, or `--activate <id>` "
                "for a specific one (T-540)."
            )
        raise typer.Exit(code=2)

    if result.warnings:
        raise typer.Exit(code=4)


@app.command(name="ui")
def ui_command(
    project: Path = typer.Option(..., "--project", help="Project folder root."),
    port: int = typer.Option(0, "--port", min=0, max=65535, help="0 picks a free port."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Only print the address."),
) -> None:
    """Edit the project's settings on a local web page."""
    # imported here: the other commands do not need the web server
    from harness.ui.server import serve

    try:
        serve(project, port=port, open_browser=not no_browser, echo=typer.echo)
    except HarnessError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except KeyboardInterrupt:
        pass


@app.command()
def status(project: Path = typer.Option(..., "--project", help="Project folder root.")) -> None:
    """Print pipeline position, spend, open escalations, and progress
    (T-560) — what an unattended-run operator needs to know: what this is
    costing, and where it's stuck. Open escalations are shown first —
    they're what's blocking the next `harness run` (T-530)."""
    folder = ProjectFolder(project)
    config = _load_config(folder)
    pending_escalations = open_escalations(folder)
    progress = read_progress(folder)
    decisions = read_decisions(folder)
    run_log = read_run_log(folder)

    if pending_escalations:
        typer.echo(
            f"Open escalations: {len(pending_escalations)} (resolve these before re-running)"
        )
        for escalation in pending_escalations:
            typer.echo(
                f"  - [{escalation.kind}] {escalation.ticket or 'run'}: {escalation.context}"
            )
            _echo_escalation_detail(escalation)
        typer.echo()

    increment = read_increment(folder)
    if increment is None:
        typer.echo("Increment: (none started yet)")
    else:
        typer.echo(
            f"Increment: {increment.id} (requirements sha256 {increment.requirements_sha256[:12]})"
        )
    archived = (
        sorted(p.name for p in folder.spec_history_dir.iterdir() if p.is_dir())
        if folder.spec_history_dir.is_dir()
        else []
    )
    typer.echo(f"Archived increments: {', '.join(archived) or '(none)'}")
    typer.echo(_backend_summary(config))
    typer.echo(_sandbox_summary(config))
    typer.echo(_parallel_summary(config))
    typer.echo(f"Project survey: {read_survey_mode(folder) or '(not run yet)'}")
    frozen_version = latest_version(folder)
    typer.echo(f"Frozen spec version: {frozen_version or '(none frozen yet)'}")
    _echo_requirements(folder)
    _echo_checks(folder)
    typer.echo("Pipeline:")
    # the stages with an approval, in the order a run takes them
    for stage in _GATE_STAGES:
        typer.echo(f"  - {stage}: {_approval_line(folder, config, stage)}")
    typer.echo(f"  - implement: {_implementation_state(folder, progress)}")
    _echo_epics(
        folder,
        {entry.ticket for entry in progress},
        acceptance_enabled=config.implementation.epics.acceptance_tests,
    )
    _echo_parallel(folder, config)
    typer.echo()

    if not run_log:
        typer.echo("Spend: no runs recorded")
    else:
        _echo_spend(config, run_log)
        for stage, cost in spend_by_stage(run_log).items():
            typer.echo(f"  - {stage}: ${cost:.4f}")
    typer.echo()

    typer.echo(f"Progress: {len(progress)} entries")
    for entry in progress:
        rounds = f" [{entry.rounds} round(s)]" if entry.rounds else ""
        typer.echo(f"  - {entry.ticket}{rounds}: {entry.summary}")
    for unit_id, unit_rounds in _units_in_review(folder):
        last = unit_rounds[-1]
        open_count = sum(1 for f in last.findings.findings if f.status == "open")
        disputed = sum(1 for f in last.findings.findings if f.status == "declined_rejected")
        typer.echo(
            f"  - {unit_id}: {len(unit_rounds)} round(s) used, {open_count} open / "
            f"{disputed} declined-rejected finding(s)"
        )

    typer.echo(f"Decisions: {len(decisions)} entries")
    for decision in decisions:
        typer.echo(f"  - {decision.ticket or 'unscoped'}: {decision.resolution}")


def _echo_spend(config: HarnessConfig, run_log: list[RunLogEntry]) -> None:
    """The limit is per run, so it is compared with the latest run (PBH-66)."""
    latest = latest_run(run_log)
    total = spend_total(run_log)
    label = "Usage" if config.subscription_mode else "Spend"
    if latest is None:
        typer.echo(f"{label} (latest run: unknown, the log was written by an older version)")
    else:
        spent = spend_total(latest)
        if config.subscription_mode:
            typer.echo(
                f"Usage (latest run): ${spent:.4f} reported (informational — subscription, "
                "no USD cap enforced)"
            )
        else:
            over = " (over warn threshold)" if spent >= config.budget.warn_at_usd else ""
            cap = config.budget.max_usd_per_run
            typer.echo(f"Spend (latest run): ${spent:.4f} / ${cap:.4f} cap{over}")
    typer.echo(f"{label} (all runs): ${total:.4f}")


def _approval_line(folder: ProjectFolder, config: HarnessConfig, stage: str) -> str:
    """What `status` says about the approval of `stage`."""
    state = approval_state(folder, stage, _gate_artifacts(folder)[stage])
    if stage != "survey" or state == "reject":
        return state
    mode = read_survey_mode(folder)
    if mode is None:  # not surveyed yet: what the survey will find
        mode = config.project.mode
        if mode == "auto":
            mode = "greenfield" if is_greenfield(folder.root) else "existing"
    # a run passes the survey of a greenfield folder without asking (T-610)
    return "not needed (greenfield)" if mode == "greenfield" else state


def _gate_artifacts(folder: ProjectFolder) -> dict[str, Path]:
    """The file that is approved, per stage of `_GATE_STAGES`."""
    return {
        "requirements": folder.spec_requirements_normalised_md,
        "survey": folder.spec_project_state_md,
        "concept": folder.spec_concept_md,
        "guidelines": folder.spec_guidelines_md,
        "tickets": folder.spec_tickets_dir / "000-overview.md",
    }


def _implementation_state(folder: ProjectFolder, progress: list[ProgressEntry]) -> str:
    """Not started, in progress or finished, counting tickets only: epic gates
    and the final check are no tickets (PBH-66)."""
    latest = {entry.ticket: entry for entry in progress}
    try:
        bases, plain = current_unit_bases(folder)
    except StageError as exc:
        return f"unknown ({exc})"

    def counts(unit: str) -> bool:
        entry = latest.get(unit)
        return entry is not None and entry.basis in (None, bases.get(unit), plain.get(unit))

    tickets = [unit for unit in bases if unit.startswith("T-")]
    done = sum(1 for unit in tickets if counts(unit))
    final = latest.get(FINAL_ACCEPTANCE_MARKER)
    drift = latest_drift(folder)
    # a later difference, or an older journal's record without a round
    contested = (
        drift is not None
        and final is not None
        and (drift.timestamp > final.timestamp or final.rounds == 0)
    )
    if (
        done == len(tickets)
        and counts(FINAL_ACCEPTANCE_MARKER)
        and not is_open(drift)
        and not contested
    ):
        state = "finished"
    elif progress or _units_in_review(folder):
        state = "in progress"
    else:
        state = "not started"
    return f"{state} ({done} of {len(tickets)} tickets)"


def _backend_summary(config: HarnessConfig) -> str:
    """One status line: how the models are reached and billed (PBH-3)."""
    if config.subscription_mode:
        return (
            "Backend: claude_subscription (every stage via the claude CLI on the Claude "
            "subscription; USD budget not enforced)"
        )
    return "Backend: api (text stages via the Anthropic API; USD budget enforced)"


def _parallel_summary(config: HarnessConfig) -> str:
    """One status line: whether tickets are implemented concurrently (PBH-4)."""
    implementation = config.implementation
    if implementation.parallel_active:
        sessions = implementation.max_parallel_sessions
        return f"Parallel implementation: on (up to {sessions} sessions)"
    if implementation.parallel_implementation_enabled:
        return "Parallel implementation: off (max_parallel_sessions is 1 — sequential)"
    return "Parallel implementation: off"


def _sandbox_summary(config: HarnessConfig) -> str:
    """One status line: how tests and the coding agent are isolated (T-740)."""
    sandbox = config.sandbox
    access = {"offline": "offline", "full": "full network access"}
    tests = access[sandbox.network]
    if sandbox.agent_in_container:
        agent = f"in container ({access[sandbox.agent_network]})"
    else:
        agent = "on the host (deny-list only)"
    return f"Sandbox: tests {tests}; agent {agent}"


def _echo_checks(folder: ProjectFolder) -> None:
    """The declared check commands on one line (T-700)."""
    text = folder.read_text(folder.spec_checks_yaml, required=False)
    if text is None:
        typer.echo("Checks: (none declared — the Python defaults run)")
        return
    try:
        checks = CheckCommands.model_validate(yaml.safe_load(text))
    except (yaml.YAMLError, ValueError):
        typer.echo("Checks: (spec/checks.yaml is invalid)")
        return
    typer.echo(f"Checks: {checks.summary()}")


def _echo_requirements(folder: ProjectFolder) -> None:
    """The normalised requirements (T-680): count by priority and the
    flagged ambiguities; the gate state is in the pipeline list."""
    text = folder.read_text(folder.spec_requirements_normalised_md, required=False)
    if text is None:
        typer.echo("Requirements: (not normalised yet)")
        return
    lines = parse_requirement_lines(text)
    by_priority = {
        p: sum(1 for ln in lines if ln.priority == p) for p in ("must", "should", "could")
    }
    summary = ", ".join(f"{count} {name}" for name, count in by_priority.items() if count)
    ambiguities = parse_ambiguity_lines(text)
    typer.echo(
        f"Requirements: {len(lines)} ({summary or 'none'}); "
        f"{len(ambiguities)} flagged ambiguity(ies)"
    )
    for ambiguity in ambiguities:
        typer.echo(f"  - {ambiguity}")


def _echo_epics(folder: ProjectFolder, done_ids: set[str], *, acceptance_enabled: bool) -> None:
    """One line per epic (T-640, T-670): its acceptance-test unit state
    (pending / written / activated), tickets done/pending and gate state."""
    if not folder.spec_tickets_epics_dir.is_dir():
        return
    epics = [
        parse_epic_file(p, folder.read_text(p) or "")
        for p in sorted(folder.spec_tickets_epics_dir.glob("E*.md"))
    ]
    if not epics:
        return
    escalated = {e.ticket for e in open_escalations(folder)}
    typer.echo("Epics:")
    for epic in epics:
        done = sum(1 for tid in epic.ticket_ids if tid in done_ids)
        pending = len(epic.ticket_ids) - done
        if not acceptance_enabled:
            acceptance = "disabled"
        elif acceptance_unit_id(epic.id) not in done_ids:
            acceptance = "pending"
        elif folder.tests_e2e_dir(epic.id).is_dir():
            acceptance = "activated"
        else:
            acceptance = "written"
        if close_unit_id(epic.id) in done_ids:
            gate = "passed"
        elif close_unit_id(epic.id) in escalated:
            gate = "escalated"
        else:
            gate = "pending"
        typer.echo(
            f"  - {epic.id}: {done} done / {pending} pending"
            f" | acceptance tests: {acceptance} | gate: {gate}"
        )


def _echo_parallel(folder: ProjectFolder, config: HarnessConfig) -> None:
    """Parallel-mode details (PBH-10): the planned batches, the sessions that
    are active or failed, and how finished units were merged."""
    sessions = read_sessions(folder)
    merges = read_merges(folder)
    if not config.implementation.parallel_active and not sessions and not merges:
        return
    if folder.spec_tickets_dir.is_dir() and folder.spec_tickets_epics_dir.is_dir():
        try:
            specs = [
                parse_ticket_file(p, folder.read_text(p) or "")
                for p in sorted(folder.spec_tickets_dir.glob("*.md"))
                if p.name != "000-overview.md"
            ]
            epics = [
                parse_epic_file(p, folder.read_text(p) or "")
                for p in sorted(folder.spec_tickets_epics_dir.glob("E*.md"))
            ]
            batches = plan_parallel_batches(specs, epics)
        except (StageError, DagCycleError, DagReferenceError, ValueError):
            batches = []
        if batches:
            typer.echo("Planned batches:")
            for epic_id, waves in batches:
                rendered = " -> ".join("[" + ", ".join(wave) + "]" for wave in waves)
                typer.echo(f"  - {epic_id}: {rendered or '(no tickets)'}")
    if sessions:
        typer.echo(f"Sessions: {len(sessions)}")
        for session in sessions:
            rounds = len(read_rounds(folder, session.unit))
            typer.echo(
                f"  - {session.unit}: {session.state} ({rounds} round(s)) in {session.worktree}"
            )
    if merges:
        typer.echo(f"Merge queue outcomes: {len(merges)}")
        for merge in merges:
            files = f" [{', '.join(merge.conflicts)}]" if merge.conflicts else ""
            typer.echo(f"  - {merge.unit}: {merge.status}{files}")


def _units_in_review(folder: ProjectFolder) -> list[tuple[str, list[RoundRecord]]]:
    """Units with recorded rounds that have no progress entry yet."""
    done = {entry.ticket for entry in read_progress(folder)}
    units: list[tuple[str, list[RoundRecord]]] = []
    candidates: list[str] = []
    if folder.journal_tickets_dir.is_dir():
        candidates += sorted(p.name for p in folder.journal_tickets_dir.iterdir() if p.is_dir())
    if folder.journal_epics_dir.is_dir():
        for epic_dir in sorted(p for p in folder.journal_epics_dir.iterdir() if p.is_dir()):
            candidates += [
                f"{epic_dir.name}::{p.name}" for p in sorted(epic_dir.iterdir()) if p.is_dir()
            ]
    for unit_id in candidates:
        if unit_id not in done:
            rounds = read_rounds(folder, unit_id)
            if rounds:
                units.append((unit_id, rounds))
    return units


@app.command(name="survey")
def survey_command(
    project: Path = typer.Option(..., "--project", help="Project folder root."),
) -> None:
    """Run Stage 0 (the project survey) standalone (T-610). The previous
    `project-state.*` is moved aside into `spec/.invalidated/`, never
    deleted."""
    folder = ProjectFolder(project)
    config = _load_config(folder)
    preflight_backend(config)
    if config.sandbox.agent_in_container:
        preflight_sandbox(folder, config)
    preflight_effort(folder, config)
    orchestrator = build_orchestrator(folder, config, SystemClock())
    try:
        orchestrator.rerun_survey()
    except UsageLimitReached as limit:
        typer.echo(f"Paused — the Claude subscription limit was reached: {limit}", err=True)
        raise typer.Exit(code=6) from limit
    except AdapterError as exc:
        typer.echo(f"The survey call failed: {exc}", err=True)
        raise typer.Exit(code=8) from exc
    typer.echo(folder.read_text(folder.spec_project_state_md) or "")


@app.command(name="log")
def log_command(
    project: Path = typer.Option(..., "--project", help="Project folder root."),
    tail: int | None = typer.Option(None, "--tail", help="Show only the last N entries."),
    stage: str | None = typer.Option(None, "--stage", help="Filter to one stage."),
    session: str | None = typer.Option(
        None, "--session", help="Filter to one parallel session (a unit id)."
    ),
) -> None:
    """Pretty-print run.log entries (T-560) — timestamp, stage, model,
    template@version, tokens, and cost — without parsing JSON lines by
    hand."""
    folder = ProjectFolder(project)
    entries = read_run_log(folder)
    if stage is not None:
        entries = [e for e in entries if e.stage == stage]
    if session is not None:
        entries = [e for e in entries if e.session == session]
    if not entries:
        typer.echo("no runs recorded")
        return
    if tail is not None:
        entries = entries[-tail:]
    for entry in entries:
        typer.echo(
            f"{entry.timestamp.isoformat()} [{entry.stage}] {entry.model} "
            f"{entry.prompt_template}@{entry.prompt_version} "
            f"tokens={entry.input_tokens}/{entry.output_tokens} "
            + (f"effort={entry.effort} " if entry.effort else "")
            + f"cost=${entry.estimated_cost_usd:.4f}"
            + (f" session={entry.session}" if entry.session else "")
        )


@app.command()
def resolve(
    project: Path = typer.Option(..., "--project", help="Project folder root."),
    ticket: str | None = typer.Option(
        None, "--ticket", help="Ticket id (e.g. T-010), or omit for a run-level escalation."
    ),
    answer: str | None = typer.Option(None, "--answer", help="The human's answer/decision."),
    choose: int | None = typer.Option(
        None, "--choose", help="Pick numbered proposal N from the escalation instead."
    ),
) -> None:
    """Answer an open escalation (T-530) so the next `harness run` retries
    the affected ticket with the answer folded in and a fresh retry budget,
    instead of refusing to touch it again."""
    if (answer is None) == (choose is None):
        typer.echo("specify exactly one of --answer or --choose", err=True)
        raise typer.Exit(code=1)
    folder = ProjectFolder(project)
    try:
        if choose is not None:
            choose_proposal(folder, ticket, choose, SystemClock().now())
        else:
            assert answer is not None
            resolve_escalation(folder, ticket, answer, SystemClock().now())
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    record = latest_escalation_for(folder, ticket)
    chosen = record.chosen if record is not None else None
    if record is not None and chosen is not None and chosen.action in CLOSING_ACTIONS:
        closed = ", ".join(f.id for f in record.closed)
        closed = closed or "none (failed checks and missing reports cannot be closed)"
        typer.echo(f"Closed findings: {closed}")
    typer.echo(f"Resolved the escalation for {ticket or 'the run'}. Run `harness run` to retry.")


@app.command()
def gate(
    project: Path = typer.Option(..., "--project", help="Project folder root."),
    stage: str = typer.Option(..., help=f"One of: {', '.join(_GATE_STAGES)}."),
    approve: bool = typer.Option(False, "--approve"),
    edit: Path | None = typer.Option(None, "--edit", help="Path to replacement content."),
    reject: str | None = typer.Option(None, "--reject", help="Rejection feedback."),
) -> None:
    """Apply approve / edit / reject to the named stage's primary artifact."""
    folder = ProjectFolder(project)
    artifact_paths = _gate_artifacts(folder)
    if stage not in artifact_paths:
        typer.echo(f"--stage must be one of: {', '.join(_GATE_STAGES)}", err=True)
        raise typer.Exit(code=1)

    chosen = [flag for flag in (approve, edit is not None, reject is not None) if flag]
    if len(chosen) != 1:
        typer.echo("specify exactly one of --approve, --edit, --reject", err=True)
        raise typer.Exit(code=1)

    if approve:
        response = GateResponse(decision="approve")
    elif edit is not None:
        response = GateResponse(decision="edit", edited_artifact=edit.read_text(encoding="utf-8"))
    else:
        response = GateResponse(decision="reject", feedback=reject)

    if stage in unfinished_stages(folder):
        typer.echo(
            f"The {stage} stage has not finished; run `harness run` first, it runs the "
            "stage again.",
            err=True,
        )
        raise typer.Exit(code=1)

    path = artifact_paths[stage]
    if not path.is_file():
        typer.echo(f"There is no {stage} result yet; run `harness run` first.", err=True)
        raise typer.Exit(code=1)
    text = folder.read_text(path) or ""
    for note in edited_before_rerun(folder, stage):
        typer.echo(f"Note: {note}; it is not part of the result you are deciding about.")
    try:
        approved = apply_gate(text, policy="interactive", io=lambda _artifact: response)
    except GateRejected as exc:
        record_gate_outcome(
            folder,
            GateOutcome(
                timestamp=SystemClock().now(),
                stage=stage,
                decision="reject",
                artifact_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                feedback=str(exc),
            ),
        )
        typer.echo(f"Rejected: {exc}")
        typer.echo("The next `harness run` will regenerate this stage with your feedback.")
        raise typer.Exit(code=3) from exc

    policy = ""
    if stage == "concept":
        policy = _load_config(folder).implementation.phasing
        try:
            check_phasing(folder, approved, policy)
        except StageError as exc:
            typer.echo(f"Not approved: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    if approved != text:
        folder.write_text(path, approved)
    if stage == "concept":
        sync_phasing(folder, policy)
    record_gate_outcome(
        folder,
        GateOutcome(
            timestamp=SystemClock().now(),
            stage=stage,
            decision="edit" if approved != text else "approve",
            artifact_hash=hashlib.sha256(approved.encode("utf-8")).hexdigest(),
            feedback=None,
        ),
    )
    typer.echo(f"Gate for {stage}: approved.")


@app.command(name="phase")
def phase_command(
    project: Path = typer.Option(..., "--project", help="Project folder root."),
    next_: bool = typer.Option(False, "--next", help="Activate the next declared phase."),
    activate: str | None = typer.Option(None, "--activate", help="Activate a specific phase id."),
) -> None:
    """Activate the next declared phase (T-540, concept §9.4): refuses
    unless the current phase's tickets are all complete and there are no
    open escalations, then flips `phasing.yaml` and promotes that phase's
    deferred tickets from `spec/tickets/deferred/<id>/` into
    `spec/tickets/` so the next `harness run` implements them."""
    if next_ == (activate is not None):
        typer.echo("specify exactly one of --next or --activate <id>", err=True)
        raise typer.Exit(code=1)

    folder = ProjectFolder(project)
    if _load_config(folder).implementation.phasing == "single":
        typer.echo("phasing is disabled (implementation.phasing: single)", err=True)
        raise typer.Exit(code=1)
    phasing_text = folder.read_text(folder.spec_phasing_yaml, required=False)
    if not phasing_text:
        typer.echo("no phasing declared for this project (spec/phasing.yaml is empty)", err=True)
        raise typer.Exit(code=1)

    loaded = cast("dict[str, object]", yaml.safe_load(phasing_text) or {})
    phases = cast("list[dict[str, object]]", loaded.get("phases") or [])
    if not phases:
        typer.echo("phasing.yaml declares no phases", err=True)
        raise typer.Exit(code=1)

    active_phase = next((p for p in phases if p.get("active") is True), None)
    if active_phase is not None:
        ticket_paths = sorted(
            p for p in folder.spec_tickets_dir.glob("*.md") if p.name != "000-overview.md"
        )
        ticket_ids = [parse_ticket_file(p, folder.read_text(p) or "").id for p in ticket_paths]
        done_ids = {entry.ticket for entry in read_progress(folder)}
        incomplete = [tid for tid in ticket_ids if tid not in done_ids]
        if incomplete:
            typer.echo(
                f"the active phase {active_phase.get('id')!r} is not complete yet "
                f"(pending: {', '.join(incomplete)})",
                err=True,
            )
            raise typer.Exit(code=1)

    blocking_escalations = open_escalations(folder)
    if blocking_escalations:
        typer.echo("resolve open escalations before activating the next phase:", err=True)
        for escalation in blocking_escalations:
            typer.echo(f"  - [{escalation.kind}] {escalation.ticket or 'run'}", err=True)
        raise typer.Exit(code=1)

    if activate is not None:
        target = next((p for p in phases if p.get("id") == activate), None)
    else:
        current_index = phases.index(active_phase) if active_phase is not None else -1
        target = phases[current_index + 1] if current_index + 1 < len(phases) else None

    if target is None:
        typer.echo("no phase to activate", err=True)
        raise typer.Exit(code=1)

    # activating changes these results, which would pass for an edit by the
    # user and drop the feedback of the rejection (PBH-77)
    for stage in ("concept", "tickets"):
        outcome = latest_gate_outcome(folder, stage)
        if outcome is not None and outcome.decision == "reject" and not outcome.feedback_used:
            typer.echo(
                f"the {stage} stage was rejected and has not been generated again yet; "
                "run `harness run` first",
                err=True,
            )
            raise typer.Exit(code=1)

    for candidate in phases:
        candidate["active"] = candidate is target
    loaded["phases"] = phases
    folder.write_text(folder.spec_phasing_yaml, yaml.safe_dump(loaded, sort_keys=False))

    target_id = str(target.get("id"))
    deferred_dir = folder.spec_tickets_deferred_phase_dir(target_id)
    promoted: list[str] = []
    if deferred_dir.is_dir():
        for ticket_path in sorted(deferred_dir.glob("*.md")):
            destination = folder.spec_tickets_dir / ticket_path.name
            ticket_path.rename(destination)
            folder.note_moved(ticket_path, destination)
            promoted.append(ticket_path.name)

    typer.echo(f"Activated phase {target_id!r}.")
    typer.echo(f"Promoted tickets: {', '.join(promoted) if promoted else '(none found)'}")
    typer.echo("Run `harness run` to implement them.")
