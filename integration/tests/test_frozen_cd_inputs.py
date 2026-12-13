"""Check the committed frozen CD inputs against each other and the live profile.

A frozen inputs directory stands in for the Composition and Image-build Stages
of a CD run on its own. Its Image-build result is real evidence and is never
regenerated, so the files are only ever checked, never rewritten.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest
from pydantic import BaseModel

from sdi_pipeline_integration._contracts import RunRequest, TargetExecutionProfile
from sdi_pipeline_integration._domain_contracts import (
    CompositionBlueprint,
    DeploymentSchema,
    ImageBuildResult,
)
from sdi_pipeline_integration._json_input import parse_json
from sdi_pipeline_integration._stage_documents import validate_stage_documents
from sdi_pipeline_integration._stage_registry import (
    EXPECTED_STAGE_INPUT_SLOTS,
    SLOT_BY_NAME,
)
from sdi_pipeline_integration._yaml_input import (
    MAX_INPUT_BYTES,
    InputError,
    parse_yaml,
    validate_contract,
)

REPOSITORY_ROOT = Path(__file__).parents[2]
FROZEN_COMBINATIONS = {
    "C-05": (
        "runs/s-04/cd/c-05",
        "runs/s-04/s-04-tc-03-c-05-fixture.yaml",
        "profiles/s-04/waffle-jetson-arm64.yaml",
    ),
    "C-06": (
        "runs/s-04/cd/c-06",
        "runs/s-04/s-04-tc-03-c-06-fixture.yaml",
        "profiles/s-04/burger-jetson-arm64.yaml",
    ),
}
FROZEN_SLOTS = tuple(
    name
    for name in EXPECTED_STAGE_INPUT_SLOTS["cd"]
    if SLOT_BY_NAME[name].origin != "committed"
)


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _pins(
    document: CompositionBlueprint | DeploymentSchema | ImageBuildResult,
) -> dict[str, str]:
    return {item.slot: item.sha256 for item in document.source_inputs}


def check_frozen_cd_inputs(root: Path, directory: str, run_request_path: str) -> None:
    """Reject frozen CD inputs whose contracts, ID chain, or pinned digests fail."""
    request = validate_contract(
        RunRequest,
        parse_yaml((root / run_request_path).read_bytes(), run_request_path),
        run_request_path,
    )
    profile_path = request.combination.target_profile
    profile_bytes = (root / profile_path).read_bytes()
    profile = validate_contract(
        TargetExecutionProfile, parse_yaml(profile_bytes, profile_path), profile_path
    )
    paths = {
        name: f"{directory}/{SLOT_BY_NAME[name].file_name}" for name in FROZEN_SLOTS
    }
    content = {name: (root / path).read_bytes() for name, path in paths.items()}

    def parse[ModelT: BaseModel](model: type[ModelT], name: str) -> ModelT:
        parsed = parse_json(content[name], paths[name], max_bytes=MAX_INPUT_BYTES)
        return validate_contract(model, parsed, paths[name])

    blueprint = parse(CompositionBlueprint, "composition_blueprint")
    schema = parse(DeploymentSchema, "deployment_schema")
    image_build = parse(ImageBuildResult, "image_build_result")
    if image_build.evidence_basis != "implemented":
        msg = f"{paths['image_build_result']} is not from a real Image-build run"
        raise InputError(msg)

    live_profile = _sha256(profile_bytes)
    for name, document in (
        ("composition_blueprint", blueprint),
        ("deployment_schema", schema),
        ("image_build_result", image_build),
    ):
        if _pins(document)["target_profile"] != live_profile:
            msg = (
                f"{paths[name]} pins a target profile other than {profile_path}; "
                "a changed profile needs a new canonical Image-build run"
            )
            raise InputError(msg)
    built_from = _pins(image_build)
    for name in ("composition_blueprint", "deployment_schema"):
        if built_from[name] != _sha256(content[name]):
            msg = (
                f"{paths['image_build_result']} was built from other bytes than "
                f"{paths[name]}; the frozen files are never edited"
            )
            raise InputError(msg)

    identity = (
        request.scenario_id,
        request.testcase_id,
        request.combination.combination_id,
        profile.profile_id,
    )
    validate_stage_documents(
        "composition",
        {"composition_blueprint": blueprint, "deployment_schema": schema},
        {"target_profile": profile},
        _pins(blueprint),
        identity,
        implementation_mode=blueprint.evidence_basis,
        domain_outcome="succeeded",
    )
    validate_stage_documents(
        "image_build",
        {"image_build_result": image_build},
        {
            "target_profile": profile,
            "composition_blueprint": blueprint,
            "deployment_schema": schema,
        },
        built_from,
        identity,
        implementation_mode=image_build.evidence_basis,
        domain_outcome="succeeded",
    )


def _copy_frozen(tmp_path: Path, combination: str) -> Path:
    for relative in FROZEN_COMBINATIONS[combination]:
        source = REPOSITORY_ROOT / relative
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target)
        else:
            shutil.copyfile(source, target)
    return tmp_path


@pytest.mark.parametrize("combination", sorted(FROZEN_COMBINATIONS))
def test_frozen_cd_inputs_hold_their_chain_and_the_live_profile(
    combination: str,
) -> None:
    directory, run_request, _ = FROZEN_COMBINATIONS[combination]
    assert sorted(
        path.name for path in (REPOSITORY_ROOT / directory).glob("*.json")
    ) == sorted(SLOT_BY_NAME[name].file_name for name in FROZEN_SLOTS)

    check_frozen_cd_inputs(REPOSITORY_ROOT, directory, run_request)


@pytest.mark.parametrize("combination", sorted(FROZEN_COMBINATIONS))
def test_a_changed_profile_fails_the_pinned_profile_hash(
    tmp_path: Path, combination: str
) -> None:
    directory, run_request, profile_path = FROZEN_COMBINATIONS[combination]
    root = _copy_frozen(tmp_path, combination)
    profile = root / profile_path
    profile.write_bytes(profile.read_bytes() + b"# changed\n")

    with pytest.raises(InputError, match="pins a target profile other than"):
        check_frozen_cd_inputs(root, directory, run_request)


@pytest.mark.parametrize("slot", ["composition_blueprint", "deployment_schema"])
def test_a_one_byte_change_fails_the_recorded_hash(tmp_path: Path, slot: str) -> None:
    directory, run_request, _ = FROZEN_COMBINATIONS["C-05"]
    root = _copy_frozen(tmp_path, "C-05")
    frozen = root / directory / SLOT_BY_NAME[slot].file_name
    frozen.write_bytes(frozen.read_bytes() + b" ")

    with pytest.raises(InputError, match="was built from other bytes than"):
        check_frozen_cd_inputs(root, directory, run_request)
