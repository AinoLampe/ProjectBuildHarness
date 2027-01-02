"""The stages of a run as the UI names them."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PipelineStage:
    id: str
    name: str
    # what `--from` rebuilds when a run ended in this stage
    rebuild_from: str


PIPELINE = (
    PipelineStage("requirements", "Requirements", "requirements"),
    PipelineStage("survey", "Survey", "requirements"),
    PipelineStage("concept", "Concept", "concept"),
    PipelineStage("guidelines", "Guidelines", "guidelines"),
    PipelineStage("freeze", "Freeze", "guidelines"),
    PipelineStage("tickets", "Tickets", "tickets"),
    PipelineStage("implement", "Implement", "implement"),
)
NAMES = {stage.id: stage.name for stage in PIPELINE}
