"""PBH-52: the reviewer's pass/fail bar is the acceptance criteria only."""

import pytest

from harness.contracts import TicketItem
from harness.stages.review import (
    _extract_acceptance_criteria as extract,  # pyright: ignore[reportPrivateUsage]
)
from harness.stages.tickets import render_ticket_md


def _ticket(body: str) -> str:
    return render_ticket_md(
        TicketItem(id="010", slug="login", body=body, epic="E01", tests=["tests/test_a.py"])
    )


@pytest.mark.parametrize("level", ["##", "###"])
@pytest.mark.parametrize("out_of_scope", [True, False])
def test_only_the_criteria_are_extracted(level: str, out_of_scope: bool) -> None:
    body = f"{level} Goal\nlog in\n\n{level} Acceptance criteria\n- a user can log in"
    if out_of_scope:
        body += f"\n\n{level} Out of scope\n- password reset"

    assert extract(_ticket(body)) == "- a user can log in"


def test_sub_headings_and_code_within_the_criteria_are_kept() -> None:
    criteria = "#### Errors\n- shown\n\n```\n# not a heading\n### Tests\n```\n#### Tests\n- run"
    body = f"### Acceptance criteria\n{criteria}\n\n### Out of scope\n- more"

    assert extract(_ticket(body)) == criteria


def test_a_ticket_without_the_section_says_so() -> None:
    assert extract(_ticket("### Goal\nx")).startswith("(no explicit")


@pytest.mark.parametrize(
    "criteria",
    [
        "### Tests\n- a\n### Behaviour\n- b",
        "- ```make test``` passes",
        "~~~sh\n# a comment\n~~~",
    ],
)
def test_other_shapes_of_criteria_are_kept_whole(criteria: str) -> None:
    body = f"## Goal\n```x``` y\n\n##Acceptance criteria\n{criteria}"

    assert extract(_ticket(body)) == criteria
