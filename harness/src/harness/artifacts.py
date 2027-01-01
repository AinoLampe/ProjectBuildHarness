"""Which files belong to which stage (PBH-98), in pipeline order. A new
artifact of a stage is added here and nowhere else."""

from dataclasses import dataclass
from pathlib import Path

from harness.folder import ProjectFolder


@dataclass(frozen=True)
class StageArtifacts:
    # the file that is approved at the stage's gate
    gate: Path
    # what the stage writes: set aside if it was interrupted, moved on a rebuild
    outputs: tuple[Path, ...]
    # read and extended by a rerun of an interrupted stage, but moved on a rebuild
    inputs_kept_on_rerun: tuple[Path, ...] = ()
    # written from the approved text: stays on `--from`, and the rerun rewrites it
    stays_on_rebuild: tuple[Path, ...] = ()
    # written by the harness only: a change is no edit of the user's
    not_editable: tuple[Path, ...] = ()
    # the output that is written from the gate artifact, so an edit does not last
    derived_from_gate: Path | None = None

    @property
    def all_files(self) -> tuple[Path, ...]:
        return (*self.inputs_kept_on_rerun, *self.outputs)

    @property
    def moved_on_rebuild(self) -> tuple[Path, ...]:
        return tuple(p for p in self.all_files if p not in self.stays_on_rebuild)

    def editable_files(self) -> list[Path]:
        """The files of the result a user may edit; a directory stands for all
        files in it."""
        files: list[Path] = []
        for path in self.outputs:
            if path in self.not_editable:
                continue
            files += sorted(path.rglob("*")) if path.is_dir() else [path]
        return files


def stage_artifacts(folder: ProjectFolder) -> dict[str, StageArtifacts]:
    return {
        "requirements": StageArtifacts(
            gate=folder.spec_requirements_normalised_md,
            outputs=(
                folder.spec_requirements_normalised_md,
                folder.spec_requirements_normalised_json,
            ),
        ),
        "survey": StageArtifacts(
            gate=folder.spec_project_state_md,
            outputs=(folder.spec_project_state_md, folder.spec_project_state_json),
        ),
        "concept": StageArtifacts(
            gate=folder.spec_concept_md,
            inputs_kept_on_rerun=(folder.spec_interview_json,),
            outputs=(
                folder.spec_concept_md,
                folder.spec_open_questions_md,
                folder.spec_phasing_yaml,
            ),
            derived_from_gate=folder.spec_phasing_yaml,
        ),
        "guidelines": StageArtifacts(
            gate=folder.spec_guidelines_md,
            outputs=(folder.spec_guidelines_md, folder.spec_checks_yaml),
            stays_on_rebuild=(folder.spec_checks_yaml,),
            derived_from_gate=folder.spec_checks_yaml,
        ),
        "tickets": StageArtifacts(
            gate=folder.spec_tickets_overview_md,
            outputs=(folder.spec_tickets_dir, folder.tickets_zip),
            not_editable=(folder.tickets_zip,),
        ),
    }


# the stages `harness run --from` accepts; the survey has its own command
REBUILD_STAGES = ("requirements", "concept", "guidelines", "tickets", "implement")


def rebuilt_from(stage: str) -> list[str]:
    """The stages whose files `harness run --from <stage>` moves aside. The
    survey reads the requirements, and nothing after it is rebuilt for it."""
    order = ["requirements", "survey", "concept", "guidelines", "tickets"]
    if stage not in order or stage not in REBUILD_STAGES:
        return []
    return [s for s in order[order.index(stage) :] if s != "survey" or stage == "requirements"]
