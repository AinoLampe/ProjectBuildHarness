"""Changing harness.config.yaml without losing comments or manual edits (PBH-21)."""

import os
import stat
from pathlib import Path
from typing import cast

import pytest
import yaml

from harness.config import load_config
from harness.config_store import Change, InvalidChanges, load, preview, save
from harness.core.errors import ConfigError, HarnessError
from harness.file_store import EditConflict, write_unchanged_since

CONFIG = """\
# the project
project:
  name: demo      # its name
  root: .
  requirements: requirements.md

runtime:
  backend: claude_subscription

# one row per stage
models:
  concept:    { model: opus }     # thinking
  guidelines: { model: sonnet, max_tokens: 9000 }
  tickets:    { model: opus }
  implement:  { agent: claude-code, model: sonnet }
  review:     { agent: claude-code, model: opus }

budget:
  # plenty
  max_usd_per_run: 25   # cap
  warn_at_usd: 15

implementation:
  blocking_severities:   # which block
    - blocker
    - major
  max_review_rounds: 4

# end
"""


def write(tmp_path: Path, text: str = CONFIG) -> Path:
    path = tmp_path / "harness.config.yaml"
    path.write_bytes(text.encode("utf-8"))
    return path


def change(tmp_path: Path, text: str, *changes: Change) -> str:
    path = write(tmp_path, text)
    save(path, list(changes), load(path).fingerprint)
    load_config(path)
    return path.read_bytes().decode("utf-8")


def put(dotted: str, value: object) -> Change:
    return Change(tuple(dotted.split(".")), value)


def unset(dotted: str) -> Change:
    return Change(tuple(dotted.split(".")), unset=True)


@pytest.mark.parametrize(
    ("changes", "old", "new"),
    [
        ([put("project.name", "other")], "name: demo      #", "name: other      #"),
        ([put("budget.max_usd_per_run", 40)], "max_usd_per_run: 25 ", "max_usd_per_run: 40 "),
        (
            [put("models.concept.model", "sonnet")],
            "{ model: opus }     #",
            "{ model: sonnet }     #",
        ),
        (
            [put("models.concept.effort", "high")],
            "{ model: opus }     #",
            "{ model: opus, effort: high }     #",
        ),
        ([unset("models.guidelines.max_tokens")], "sonnet, max_tokens: 9000 }", "sonnet }"),
        (
            [unset("models.guidelines.model"), put("models.guidelines.model", "haiku")],
            "{ model: sonnet, max_tokens: 9000 }",
            "{ max_tokens: 9000, model: haiku }",
        ),
        ([unset("budget.warn_at_usd")], "  warn_at_usd: 15\n", ""),
        ([unset("budget.max_usd_per_run")], "  max_usd_per_run: 25   # cap\n", ""),
        (
            [put("budget.session_reserve_usd", 1.5)],
            "  warn_at_usd: 15\n",
            "  warn_at_usd: 15\n  session_reserve_usd: 1.5\n",
        ),
        (
            [put("implementation.blocking_severities", ["blocker"])],
            "blocking_severities:   # which block\n    - blocker\n    - major\n",
            "blocking_severities:   # which block\n    - blocker\n",
        ),
        (
            [put("implementation.review.require_llm_review", False)],
            "  max_review_rounds: 4\n",
            "  max_review_rounds: 4\n  review:\n    require_llm_review: false\n",
        ),
        (
            [put("gates.concept", "auto_approve")],
            "# end\n",
            "# end\n\ngates:\n  concept: auto_approve\n",
        ),
    ],
)
def test_only_the_edited_text_changes(
    tmp_path: Path, changes: list[Change], old: str, new: str
) -> None:
    assert CONFIG.count(old) == 1

    assert change(tmp_path, CONFIG, *changes) == CONFIG.replace(old, new)


def test_a_section_left_empty_is_removed_and_its_neighbours_comments_stay(tmp_path: Path) -> None:
    result = change(tmp_path, CONFIG, unset("budget.max_usd_per_run"), unset("budget.warn_at_usd"))

    assert "budget:" not in result
    assert "implementation:" in result and "# end" in result


def test_a_string_that_looks_like_something_else_stays_a_string(tmp_path: Path) -> None:
    for value in ("on", "123", "null", "a: b", "# no", "ümlaut"):
        result = change(tmp_path, CONFIG, put("project.name", value))
        assert yaml.safe_load(result)["project"]["name"] == value


def test_crlf_and_a_byte_order_mark_are_kept(tmp_path: Path) -> None:
    text = "\ufeff" + CONFIG.replace("\n", "\r\n")

    result = change(
        tmp_path, text, put("budget.session_reserve_usd", 3), put("gates.survey", "auto_approve")
    )

    assert result.startswith("\ufeff")
    assert result.count("\n") == result.count("\r\n")


def test_a_file_without_a_final_newline(tmp_path: Path) -> None:
    text = CONFIG.removesuffix("\n\n# end\n")

    result = change(tmp_path, text, put("implementation.order", "dependency_graph"))

    assert result == text + "\n  order: dependency_graph\n"


@pytest.mark.parametrize(
    ("section", "changes", "expected"),
    [
        ("sandbox:\n", [put("sandbox.network", "full")], "sandbox:\n  network: full\n"),
        ("sandbox: # keep\n", [put("sandbox.user", "image")], "sandbox: # keep\n  user: image\n"),
        ("sandbox: {}\n", [put("sandbox.user", "image")], "sandbox: {user: image}\n"),
        (
            "gates: {concept: interactive, tickets: interactive}\n",
            [unset("gates.tickets")],
            "gates: {concept: interactive}\n",
        ),
        (
            "gates: {concept: interactive, tickets: interactive}\n",
            [unset("gates.concept")],
            "gates: {tickets: interactive}\n",
        ),
        (
            "brainstorm:\n  max_rounds:\n",
            [put("brainstorm.max_rounds", 1)],
            "brainstorm:\n  max_rounds: 1\n",
        ),
    ],
)
def test_empty_and_flow_sections(
    tmp_path: Path, section: str, changes: list[Change], expected: str
) -> None:
    base = CONFIG.removesuffix("\n# end\n")

    path = write(tmp_path, base + "\n" + section)

    assert preview(path, changes).text == base + "\n" + expected


def test_the_deprecated_retry_budget_is_replaced(tmp_path: Path) -> None:
    text = CONFIG.replace("max_review_rounds: 4", "retry_budget: 2")

    result = change(tmp_path, text, put("implementation.max_review_rounds", 5))

    assert "retry_budget" not in result and "max_review_rounds: 5" in result


def test_an_unset_key_stays_unset(tmp_path: Path) -> None:
    result = change(tmp_path, CONFIG, put("sandbox.ephemeral", False))

    assert "agent_env_passthrough" not in result
    document = load(tmp_path / "harness.config.yaml")
    assert document.effective is not None
    sandbox = cast("dict[str, object]", document.effective["sandbox"])
    assert sandbox["agent_env_passthrough"] == ["CLAUDE_CODE_OAUTH_TOKEN"]
    assert document.values["sandbox"] == {"ephemeral": False}


def test_a_manual_edit_in_between_is_never_overwritten(tmp_path: Path) -> None:
    path = write(tmp_path)
    loaded = load(path).fingerprint
    edited = CONFIG.replace("demo", "edited by hand")
    write(tmp_path, edited)

    for changes in ([put("budget.max_usd_per_run", 40)], []):
        with pytest.raises(EditConflict):
            save(path, changes, loaded)

    assert path.read_text(encoding="utf-8") == edited


def test_an_invalid_change_leaves_the_file_alone(tmp_path: Path) -> None:
    path = write(tmp_path)

    with pytest.raises(InvalidChanges) as error:
        save(path, [put("budget.warn_at_usd", 99)], load(path).fingerprint)

    assert [issue.field for issue in error.value.issues] == ["budget.warn_at_usd"]
    assert path.read_text(encoding="utf-8") == CONFIG
    assert list(tmp_path.iterdir()) == [path]


def test_a_file_with_errors_can_be_loaded_and_repaired(tmp_path: Path) -> None:
    path = write(tmp_path, CONFIG.replace("warn_at_usd: 15", "warn_at_usd: 99"))
    document = load(path)

    assert document.effective is None
    assert [issue.field for issue in document.issues] == ["budget.warn_at_usd"]
    assert document.values["budget"] == {"max_usd_per_run": 25, "warn_at_usd": 99}
    save(path, [put("budget.warn_at_usd", 5)], document.fingerprint)
    load_config(path)


@pytest.mark.parametrize("content", [b"models: [\n", b"\xff\xfe"])
def test_a_broken_file_is_reported_and_never_written(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "harness.config.yaml"
    path.write_bytes(content)

    if content.startswith(b"models"):
        assert "line" in (load(path).yaml_error or "")
    with pytest.raises(ConfigError):
        save(path, [put("budget.warn_at_usd", 5)], load(path).fingerprint)
    assert path.read_bytes() == content


def test_an_anchor_shared_with_another_stage_is_not_changed_silently(tmp_path: Path) -> None:
    text = CONFIG.replace("concept:    { model: opus }", "concept:    &big { model: opus }")
    path = write(tmp_path, text.replace("tickets:    { model: opus }", "tickets:    *big"))

    with pytest.raises(ConfigError, match="by hand"):
        save(path, [put("models.concept.model", "sonnet")], load(path).fingerprint)


def new_project() -> list[Change]:
    return [
        put("project.name", "demo"),
        put("project.root", "."),
        put("project.requirements", "requirements.md"),
        put("runtime.backend", "claude_subscription"),
        *(put(f"models.{s}.model", "opus") for s in ("concept", "guidelines", "tickets")),
        *(
            put(f"models.{s}.{k}", v)
            for s in ("implement", "review")
            for k, v in (("agent", "claude-code"), ("model", "opus"))
        ),
    ]


def test_a_new_file_is_created_without_defaults(tmp_path: Path) -> None:
    path = tmp_path / "harness.config.yaml"
    assert not load(path).exists

    save(path, new_project(), None)

    assert not load_config(path).budget.model_rates
    assert "budget" not in path.read_text(encoding="utf-8")


def test_a_file_that_appeared_meanwhile_is_not_replaced(tmp_path: Path) -> None:
    path = write(tmp_path, "# mine\n")

    with pytest.raises(HarnessError):
        save(path, new_project(), None)

    assert path.read_text(encoding="utf-8") == "# mine\n"


@pytest.mark.parametrize("error", [OSError("no links"), FileExistsError()])
def test_creating_without_hard_links_or_after_a_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    def refuse(source: object, target: object) -> None:
        raise error

    monkeypatch.setattr(os, "link", refuse)
    path = tmp_path / "f"

    if isinstance(error, FileExistsError):
        with pytest.raises(EditConflict):
            write_unchanged_since(path, b"x", None)
        assert not path.exists()
    else:
        write_unchanged_since(path, b"x", None)
        assert path.read_bytes() == b"x"
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and links")
def test_permissions_and_a_symlink_are_kept(tmp_path: Path) -> None:
    target = write(tmp_path)
    target.chmod(0o640)
    link = tmp_path / "link.yaml"
    link.symlink_to(target)

    save(link, [put("budget.warn_at_usd", 5)], load(link).fingerprint)

    assert link.is_symlink()
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert "warn_at_usd: 5" in target.read_text(encoding="utf-8")


def test_the_preview_shows_the_difference_and_writes_nothing(tmp_path: Path) -> None:
    path = write(tmp_path)

    result = preview(path, [put("budget.warn_at_usd", 5)])

    assert "-  warn_at_usd: 15\n+  warn_at_usd: 5\n" in result.diff
    assert not result.issues
    assert path.read_text(encoding="utf-8") == CONFIG


def test_the_example_config_survives_edits(tmp_path: Path) -> None:
    example = Path(__file__).parents[2] / "examples" / "harness.config.subscription.yaml"
    text = example.read_text(encoding="utf-8")

    result = change(tmp_path, text, put("models.tickets.effort", "low"))

    assert result == text.replace(
        "tickets:      { model: opus }", "tickets:      { model: opus, effort: low }"
    )


def test_comments_inside_a_replaced_list_or_table_stay(tmp_path: Path) -> None:
    text = CONFIG.replace(
        "    - blocker\n    - major\n",
        "    # about blocker\n    - blocker   # b\n    # about major\n    - major\n",
    ).replace(
        "  warn_at_usd: 15\n",
        "  warn_at_usd: 15\n"
        "  model_rates:\n"
        "    # negotiated price\n"
        "    my-model:\n"
        "      input_per_mtok_usd: 1   # q3\n"
        "      output_per_mtok_usd: 2\n",
    )
    rates = {"my-model": {"input_per_mtok_usd": 3, "output_per_mtok_usd": 2}}

    result = change(
        tmp_path,
        text,
        put("budget.model_rates", rates),
        put("implementation.blocking_severities", ["blocker", "minor"]),
    )

    assert "# negotiated price" in result and "input_per_mtok_usd: 3   # q3" in result
    assert "# about blocker\n    - blocker   # b\n" in result
    assert "- minor" in result and "- major" not in result and "# about major" in result


def test_comments_of_a_removed_section_stay(tmp_path: Path) -> None:
    text = CONFIG + "gates:\n  # why\n  concept: auto_approve\n"

    result = change(tmp_path, text, Change(("gates", "concept"), unset=True))

    assert "# why" in result and "gates" not in result


def test_an_emptied_list_keeps_its_comments(tmp_path: Path) -> None:
    text = CONFIG.replace("    - major\n", "    # why\n    - major\n")

    result = change(tmp_path, text, put("implementation.blocking_severities", []))

    assert "# why" in result and "blocking_severities: []" in result


def test_a_replaced_anchor_is_refused_clearly(tmp_path: Path) -> None:
    text = CONFIG + "brainstorm:\n  max_rounds: &n 2\nsandbox:\n  command_timeout_s: *n\n"
    path = write(tmp_path, text)

    with pytest.raises(ConfigError, match="edit it by hand"):
        preview(path, [put("brainstorm.max_rounds", 5)])


def test_an_outside_change_is_a_conflict_even_when_it_broke_the_file(tmp_path: Path) -> None:
    path = write(tmp_path)
    before = load(path).fingerprint
    path.write_text("models: [\n", encoding="utf-8")

    with pytest.raises(EditConflict):
        save(path, [put("budget.warn_at_usd", 1)], before)


def test_infinite_amounts_are_reported_and_can_be_listed(tmp_path: Path) -> None:
    path = write(tmp_path, CONFIG.replace("max_usd_per_run: 25", "max_usd_per_run: .inf"))

    document = load(path)

    assert [i.field for i in document.issues] == ["budget.max_usd_per_run"]
    assert cast("dict[str, object]", document.values["budget"])["max_usd_per_run"] == "inf"


def test_a_secret_cannot_be_written_as_an_agent_variable(tmp_path: Path) -> None:
    path = write(tmp_path)

    issues = preview(path, [put("sandbox.agent_env_passthrough", ["KEY=secret-value"])]).issues

    assert [i.field for i in issues] == ["sandbox.agent_env_passthrough"]
    assert "secret-value" not in issues[0].message


@pytest.mark.parametrize("shared", ["b: *r", "b: {<<: *r}"])
def test_a_price_shared_through_an_anchor_can_still_be_changed(tmp_path: Path, shared: str) -> None:
    text = CONFIG.replace(
        "  warn_at_usd: 15\n",
        "  warn_at_usd: 15\n"
        "  model_rates:\n"
        "    a: &r\n"
        "      input_per_mtok_usd: 1\n"
        "      output_per_mtok_usd: 2\n"
        f"    {shared}\n"
        "    c: {input_per_mtok_usd: 7, output_per_mtok_usd: 7}\n",
    )
    one = {"input_per_mtok_usd": 1, "output_per_mtok_usd": 2}
    rates = {
        "a": one,
        "b": {"input_per_mtok_usd": 5, "output_per_mtok_usd": 2},
        "c": {"input_per_mtok_usd": 7, "output_per_mtok_usd": 7},
    }
    path = write(tmp_path, text)

    save(path, [put("budget.model_rates", rates)], load(path).fingerprint)

    assert load_config(path).budget.model_rates["b"].input_per_mtok_usd == 5
    assert load_config(path).budget.model_rates["a"].input_per_mtok_usd == 1


def test_a_list_over_several_lines_with_comments_is_left_alone(tmp_path: Path) -> None:
    text = CONFIG.replace(
        "blocking_severities:   # which block\n    - blocker\n    - major\n",
        "blocking_severities: [blocker,  # keep me\n    major]\n",
    )
    path = write(tmp_path, text)

    with pytest.raises(ConfigError, match="edit it by hand"):
        preview(path, [put("implementation.blocking_severities", ["major"])])
