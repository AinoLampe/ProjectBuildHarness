"""PBH-65: a name from the model cannot leave its folder."""

import json
from typing import Any

import pytest

from harness.contracts import EpicPlan, TicketSet, parse_structured
from harness.core.errors import StageError
from harness.stages.concept import extract_phasing_yaml

_BAD = ["../../x", "a/b", "a\\b", "", "Core", "with space", "x" * 81]


def _epic_plan(slug: str) -> dict[str, Any]:
    epic = {
        "id": "E01",
        "slug": slug,
        "goal": "g",
        "capability": "c",
        "acceptance_scenarios": ["s"],
        "definition_of_done": "d",
    }
    return {"overview_md": "o", "epics": [epic]}


def _tickets(slug: str) -> dict[str, Any]:
    return {"tickets": [{"id": "010", "slug": slug, "body": "b", "epic": "E01", "tests": ["t"]}]}


@pytest.mark.parametrize("slug", _BAD)
@pytest.mark.parametrize(("model", "answer"), [(EpicPlan, _epic_plan), (TicketSet, _tickets)])
def test_an_unsafe_name_is_an_invalid_answer(
    slug: str, model: type[EpicPlan | TicketSet], answer: Any
) -> None:
    with pytest.raises(ValueError, match="slug"):
        model.model_validate(answer(slug))


def test_the_model_is_asked_once_more() -> None:
    asked: list[str] = []

    def again(prompt: str) -> str:
        asked.append(prompt)
        return json.dumps(_tickets("login-2"))

    answer = parse_structured(json.dumps(_tickets("../up")), TicketSet, re_ask=again)

    assert answer.tickets[0].slug == "login-2" and "slug" in asked[0]
    with pytest.raises(StageError):
        parse_structured(json.dumps(_tickets("../up")), TicketSet, re_ask=lambda _: "no")


@pytest.mark.parametrize("phase", ["../x", "a/b", ".", "p\x00", "x" * 81])
def test_an_unsafe_phase_name_is_an_invalid_answer(phase: str) -> None:
    answer = _tickets("core")
    answer["tickets"][0]["phase"] = phase

    with pytest.raises(ValueError, match="phase"):
        TicketSet.model_validate(answer)


def test_an_unsafe_phase_id_in_the_concept_is_refused() -> None:
    block = "phases:\n- id: ../../x\n  active: true\nstop_after_active_phase: true"
    concept = f"## Phasing\n```yaml\n{block}\n```\n"

    with pytest.raises(StageError, match="directory"):
        extract_phasing_yaml(concept)


def test_an_id_with_a_line_break_is_invalid() -> None:
    answer = _tickets("core")
    answer["tickets"][0]["id"] = "010\n"

    with pytest.raises(ValueError, match="ticket id"):
        TicketSet.model_validate(answer)
