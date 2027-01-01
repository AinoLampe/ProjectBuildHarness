"""The shared pieces of the text stages and the ticket writing (PBH-101)."""

from harness.stages.text_call import rejection_feedback, with_rejection_feedback
from harness.stages.tickets import next_ticket_number


def test_rejection_feedback_is_appended_under_its_heading() -> None:
    assert with_rejection_feedback("prompt", None) == "prompt"
    assert with_rejection_feedback("prompt", "too long") == (
        "prompt\n\n## Human feedback from a rejected prior attempt — address it:\ntoo long"
    )
    assert rejection_feedback("too long") == (
        "Human feedback from a rejected prior attempt — address it:\ntoo long"
    )


def test_the_next_ticket_number_starts_the_next_block_of_ten() -> None:
    assert next_ticket_number([]) == "010"
    assert next_ticket_number([10, 19]) == "020"
    assert next_ticket_number([20]) == "030"
