"""Black-box checks for the language-neutral Stage-adapter process seam."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from sdi_pipeline_integration._git_input import GitRepository
from sdi_pipeline_integration._run_input import identify_committed_run
from sdi_pipeline_integration._stage_registry import STAGES
from sdi_pipeline_integration._stage_runtime import SuppliedInputs, stage_inputs
from tests._fixture_inputs import (
    COMPOSITION_DESCRIPTOR,
    FIXTURE_COMPOSITION_CONFIG,
    FIXTURE_SERVICE_REPOSITORY,
    STAGE_DESCRIPTORS,
    SUPPLIED_INPUT_ARGUMENTS,
    write_fixture_composition_descriptor,
    write_scripted_adapter,
)

if TYPE_CHECKING:
    from sdi_pipeline_integration._stage_registry import StageName

SOURCE_ROOT = Path(__file__).resolve().parents[2]
COMMITTED_FILES = (
    "runs/s-04/s-04-tc-03-c-05-fixture.yaml",
    "requirements/s-04/deliver-book-to-joe.md",
    "profiles/s-04/waffle-jetson-arm64.yaml",
    "integration/stage-profiles/composition-v1.yaml",
    "integration/stage-profiles/image-build-v1.yaml",
    "integration/stage-profiles/cv-v1.yaml",
    "integration/stage-profiles/cd-v1.yaml",
    *STAGE_DESCRIPTORS,
    FIXTURE_COMPOSITION_CONFIG,
)
FIXTURE_CASES = SOURCE_ROOT / "integration/fixtures/cases"
# The Fixture outputs the C-05 cases chain, which the CD Fixture recognizes.
FROZEN_FILES = {
    "composition-blueprint.json": (
        FIXTURE_CASES / "composition-s-04-tc-03-c-05/composition-blueprint.json"
    ).read_bytes(),
    "deployment-schema.json": (
        FIXTURE_CASES / "composition-s-04-tc-03-c-05/deployment-schema.json"
    ).read_bytes(),
    "image-build-result.json": (
        FIXTURE_CASES / "image-build-s-04-tc-03-c-05/image-build-result.json"
    ).read_bytes(),
}
FROZEN_DIRECTORY = "frozen-inputs"
FROZEN_ARGUMENTS = ("--frozen-inputs", FROZEN_DIRECTORY)


def _git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _commit_fixture_repository(tmp_path: Path) -> tuple[Path, str]:
    repository = tmp_path / "repository"
    repository.mkdir()
    _git(repository, "init", "--initial-branch=main")
    _git(repository, "config", "user.name", "Test Operator")
    _git(repository, "config", "user.email", "operator@example.test")
    _git(
        repository,
        "remote",
        "add",
        "origin",
        "https://github.com/example/sdi-fixture.git",
    )
    for relative_path in COMMITTED_FILES:
        destination = repository / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((SOURCE_ROOT / relative_path).read_bytes())
    write_fixture_composition_descriptor(repository)
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Add composition Fixture")
    return repository, _git(repository, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        (
            "composition",
            [
                "run_request",
                "requirements_specification",
                "target_profile",
                "service_repository",
                "composition_settings",
            ],
        ),
        ("image_build", ["target_profile", "service_repository"]),
        ("cv", ["requirements_specification", "target_profile", "service_repository"]),
        ("cd", ["target_profile"]),
    ],
)
def test_each_stage_receives_only_its_granted_run_inputs(
    tmp_path: Path, stage: StageName, expected: list[str]
) -> None:
    repository_path, commit_sha = _commit_fixture_repository(tmp_path)
    identified = identify_committed_run(
        repository_path=repository_path,
        requested_ref="refs/heads/main",
        resolved_commit=commit_sha,
        run_request_path=COMMITTED_FILES[0],
    )
    supplied = (
        SuppliedInputs(
            service_repository=FIXTURE_SERVICE_REPOSITORY,
            composition_config=FIXTURE_COMPOSITION_CONFIG,
        )
        if stage == "composition"
        else SuppliedInputs(service_repository=FIXTURE_SERVICE_REPOSITORY)
        if stage in {"image_build", "cv"}
        else SuppliedInputs()
    )

    inputs = stage_inputs(
        GitRepository(repository_path, commit_sha),
        identified,
        supplied,
        stage=stage,
    )

    assert list(inputs) == expected


def _execute(
    repository: Path,
    commit_sha: str,
    attempt_root: Path,
    supplied: tuple[str, ...] = SUPPLIED_INPUT_ARGUMENTS,
    descriptor: str = "deployment/jenkins/adapters/composition-v1.yaml",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "sdi-integration",
            "execute-stage",
            "--repository",
            str(repository),
            "--requested-ref",
            "refs/heads/main",
            "--resolved-commit",
            commit_sha,
            "--run-request-path",
            "runs/s-04/s-04-tc-03-c-05-fixture.yaml",
            "--descriptor-path",
            descriptor,
            "--attempt-root",
            str(attempt_root),
            *supplied,
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def test_executes_the_committed_composition_fixture_deterministically(
    tmp_path: Path,
) -> None:
    repository, commit_sha = _commit_fixture_repository(tmp_path)
    first_root = tmp_path / "accepted-first"
    second_root = tmp_path / "accepted-second"

    first = _execute(repository, commit_sha, first_root)
    second = _execute(repository, commit_sha, second_root)

    assert first.returncode == second.returncode == 0, first.stderr + second.stderr
    first_envelope = json.loads(first.stdout)
    second_envelope = json.loads(second.stdout)
    assert (
        first_envelope["correlation"]["execution_id"]
        != second_envelope["correlation"]["execution_id"]
    )
    assert first_envelope["lifecycle_state"] == "completed"
    assert first_envelope["execution_conclusion"] == "succeeded"
    assert first_envelope["implementation_mode"] == "fixture"
    assert first_envelope["domain_outcome"] == "not_evaluated"
    assert first_envelope["process"]["exit_code"] == 0
    assert [item["slot"] for item in first_envelope["accepted_files"]] == [
        "composition_blueprint",
        "deployment_schema",
        "diagnostic",
    ]

    for relative_path in (
        "outputs/composition-blueprint.json",
        "outputs/deployment-schema.json",
        "diagnostic.txt",
    ):
        assert (first_root / relative_path).read_bytes() == (
            second_root / relative_path
        ).read_bytes()
    assert json.loads((first_root / "accepted-attempt.json").read_text()) == (
        first_envelope
    )


def test_composition_requires_a_supplied_service_repository(tmp_path: Path) -> None:
    repository, commit_sha = _commit_fixture_repository(tmp_path)
    attempt_root = tmp_path / "accepted"

    completed = _execute(
        repository,
        commit_sha,
        attempt_root,
        ("--composition-config", FIXTURE_COMPOSITION_CONFIG),
    )

    assert completed.returncode == 2
    assert "composition Stage requires a supplied service repository" in (
        completed.stderr
    )
    assert not attempt_root.exists()


def test_a_stage_not_granted_the_service_repository_rejects_it(
    tmp_path: Path,
) -> None:
    repository, commit_sha = _commit_fixture_repository(tmp_path)
    attempt_root = tmp_path / "accepted"

    completed = _execute(
        repository,
        commit_sha,
        attempt_root,
        ("--service-repository", str(FIXTURE_SERVICE_REPOSITORY)),
        descriptor=STAGES["cd"].jenkins_descriptor,
    )

    assert completed.returncode == 2
    assert "the cd Stage is not granted a supplied service repository" in (
        completed.stderr
    )
    assert not attempt_root.exists()


def test_records_an_undeclared_candidate_without_salvaging_files(
    tmp_path: Path,
) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    adapter = tmp_path / "nonconforming-adapter"
    write_scripted_adapter(
        adapter,
        """(output / "undeclared.txt").write_text("must not be accepted")
response = {
    "schema_version": "sdi.stage-adapter-response/v1",
    "correlation": request["correlation"],
    "execution_conclusion": "succeeded",
    "domain_outcome": "not_evaluated",
    "reason": {
        "category": "fixture",
        "code": "sdi.fixture.nonconforming",
        "summary": "A deliberately invalid conformance candidate.",
    },
    "consumed_inputs": [item["slot"] for item in request["inputs"]],
    "produced_outputs": [],
    "diagnostic": {"present": False, "truncated": False},
}
(output / "response.json").write_text(json.dumps(response))
""",
    )
    write_fixture_composition_descriptor(repository, entrypoint=adapter)
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Select conformance adapter")
    commit_sha = _git(repository, "rev-parse", "HEAD")
    attempt_root = tmp_path / "must-not-exist"

    completed = _execute(repository, commit_sha, attempt_root)

    assert completed.returncode == 0, completed.stderr
    envelope = json.loads(completed.stdout)
    assert envelope["execution_conclusion"] == "failed"
    assert envelope["adapter_response_accepted"] is False
    assert envelope["reason"]["code"] == "sdi.adapter.undeclared-output"
    assert envelope["accepted_files"] == []
    assert {path.name for path in attempt_root.iterdir()} == {"accepted-attempt.json"}
    assert not any(
        path.read_bytes() == b"must not be accepted"
        for path in tmp_path.rglob("undeclared.txt")
        if path.is_file()
    )


def test_classifies_off_contract_output_by_its_contract_failure(
    tmp_path: Path,
) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    adapter = tmp_path / "off-contract-adapter"
    # Pydantic quotes the offending input, so the failure text names a device.
    write_scripted_adapter(
        adapter,
        """(output / "outputs").mkdir()
(output / "outputs/composition-evidence.json").write_text(
    json.dumps({"devices": ["camera"]})
)
response = {
    "schema_version": "sdi.stage-adapter-response/v1",
    "correlation": request["correlation"],
    "execution_conclusion": "succeeded",
    "domain_outcome": "failed",
    "reason": {
        "category": "domain",
        "code": "sdi.fixture.off-contract",
        "summary": "The candidate evidence is outside its contract.",
    },
    "consumed_inputs": [item["slot"] for item in request["inputs"]],
    "produced_outputs": ["composition_evidence"],
    "diagnostic": {"present": False, "truncated": False},
}
(output / "response.json").write_text(json.dumps(response))
""",
    )
    write_fixture_composition_descriptor(repository, entrypoint=adapter)
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Select off-contract adapter")
    commit_sha = _git(repository, "rev-parse", "HEAD")

    completed = _execute(repository, commit_sha, tmp_path / "attempt")

    assert completed.returncode == 0, completed.stderr
    envelope = json.loads(completed.stdout)
    assert envelope["adapter_response_accepted"] is False
    assert envelope["reason"]["code"] == "sdi.adapter.schema-mismatch"


def test_records_a_replaced_candidate_root_without_accepting_its_response(
    tmp_path: Path,
) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    adapter = tmp_path / "root-replacing-adapter"
    write_scripted_adapter(
        adapter,
        """output.rmdir()
replacement = output.parent / "replacement"
replacement.mkdir()
output.symlink_to(replacement, target_is_directory=True)
response = {
    "schema_version": "sdi.stage-adapter-response/v1",
    "correlation": request["correlation"],
    "execution_conclusion": "succeeded",
    "domain_outcome": "not_evaluated",
    "reason": {
        "category": "fixture",
        "code": "sdi.fixture.nonconforming",
        "summary": "The candidate root was replaced.",
    },
    "consumed_inputs": [item["slot"] for item in request["inputs"]],
    "produced_outputs": [],
    "diagnostic": {"present": False, "truncated": False},
}
(replacement / "response.json").write_text(json.dumps(response))
""",
    )
    write_fixture_composition_descriptor(repository, entrypoint=adapter)
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Select root-replacing adapter")
    commit_sha = _git(repository, "rev-parse", "HEAD")
    attempt_root = tmp_path / "must-not-exist"

    completed = _execute(repository, commit_sha, attempt_root)

    assert completed.returncode == 0, completed.stderr
    envelope = json.loads(completed.stdout)
    assert envelope["execution_conclusion"] == "failed"
    assert envelope["adapter_response_accepted"] is False
    assert envelope["reason"]["code"] == "sdi.adapter.response-race"
    assert envelope["accepted_files"] == []
    assert {path.name for path in attempt_root.iterdir()} == {"accepted-attempt.json"}


def test_rejects_a_hand_edited_profile_before_invocation(tmp_path: Path) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    profile = repository / "integration/stage-profiles/composition-v1.yaml"
    profile.write_text(
        profile.read_text().replace("max_bytes: 262144", "max_bytes: 262145"),
        encoding="utf-8",
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Widen an output grant by hand")
    commit_sha = _git(repository, "rev-parse", "HEAD")
    attempt_root = tmp_path / "must-not-exist"

    completed = _execute(repository, commit_sha, attempt_root)

    assert completed.returncode == 2
    assert completed.stdout == ""
    assert completed.stderr == (
        "sdi-integration: integration/stage-profiles/composition-v1.yaml does not "
        "match the composition profile rendered from the registry; run "
        "sdi-integration stage-profiles --write\n"
    )
    assert not attempt_root.exists()


def _commit_frozen_inputs(repository: Path, files: dict[str, bytes]) -> str:
    directory = repository / FROZEN_DIRECTORY
    directory.mkdir()
    for name, content in files.items():
        (directory / name).write_bytes(content)
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Freeze Stage inputs")
    return _git(repository, "rev-parse", "HEAD")


def _frozen_inputs(envelope: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {
        item["slot"]: (item["source_path"], item["sha256"])
        for item in envelope["accepted_inputs"]
        if item["source_path"].startswith(f"{FROZEN_DIRECTORY}/")
    }


def _expected_frozen_inputs(*names: str) -> dict[str, tuple[str, str]]:
    return {
        name.removesuffix(".json").replace("-", "_"): (
            f"{FROZEN_DIRECTORY}/{name}",
            hashlib.sha256(FROZEN_FILES[name]).hexdigest(),
        )
        for name in names
    }


def test_cd_runs_on_frozen_inputs_and_ignores_other_files(tmp_path: Path) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    commit_sha = _commit_frozen_inputs(
        repository, {**FROZEN_FILES, "notes.txt": b"not an input"}
    )

    completed = _execute(
        repository,
        commit_sha,
        tmp_path / "attempt",
        FROZEN_ARGUMENTS,
        descriptor=STAGES["cd"].local_descriptor,
    )

    assert completed.returncode == 0, completed.stderr
    envelope = json.loads(completed.stdout)
    assert envelope["execution_conclusion"] == "succeeded"
    assert envelope["reason"]["code"] == "sdi.fixture.cd-executed"
    assert _frozen_inputs(envelope) == _expected_frozen_inputs(*FROZEN_FILES)


def test_cd_reads_frozen_inputs_at_the_commit_not_the_working_tree(
    tmp_path: Path,
) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    commit_sha = _commit_frozen_inputs(repository, FROZEN_FILES)
    (repository / FROZEN_DIRECTORY / "composition-blueprint.json").write_bytes(b"{")

    completed = _execute(
        repository,
        commit_sha,
        tmp_path / "attempt",
        FROZEN_ARGUMENTS,
        descriptor=STAGES["cd"].local_descriptor,
    )

    assert completed.returncode == 0, completed.stderr
    envelope = json.loads(completed.stdout)
    assert envelope["reason"]["code"] == "sdi.fixture.cd-executed"
    assert _frozen_inputs(envelope) == _expected_frozen_inputs(*FROZEN_FILES)


def test_image_build_ignores_a_frozen_result_it_is_not_granted(
    tmp_path: Path,
) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    commit_sha = _commit_frozen_inputs(
        repository, {**FROZEN_FILES, "image-build-result.json": b"{"}
    )

    completed = _execute(
        repository,
        commit_sha,
        tmp_path / "attempt",
        (
            *FROZEN_ARGUMENTS,
            "--service-repository",
            str(FIXTURE_SERVICE_REPOSITORY),
        ),
        descriptor=STAGES["image_build"].local_descriptor,
    )

    assert completed.returncode == 0, completed.stderr
    envelope = json.loads(completed.stdout)
    assert envelope["execution_conclusion"] == "succeeded"
    assert _frozen_inputs(envelope) == _expected_frozen_inputs(
        "composition-blueprint.json", "deployment-schema.json"
    )


def test_cd_implemented_stage_runs_on_a_frozen_fixture_blueprint(
    tmp_path: Path,
) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    adapter = tmp_path / "silent-adapter"
    write_scripted_adapter(adapter, "pass\n")
    descriptor = repository / STAGES["cd"].jenkins_descriptor
    descriptor.write_text(
        descriptor.read_text().replace(
            "entrypoint: sdi-cd-adapter", f"entrypoint: {adapter}"
        ),
        encoding="utf-8",
    )
    commit_sha = _commit_frozen_inputs(repository, FROZEN_FILES)

    completed = _execute(
        repository,
        commit_sha,
        tmp_path / "attempt",
        FROZEN_ARGUMENTS,
        descriptor=STAGES["cd"].jenkins_descriptor,
    )

    assert completed.returncode == 0, completed.stderr
    envelope = json.loads(completed.stdout)
    assert envelope["implementation_mode"] == "implemented"
    assert envelope["lifecycle_state"] == "completed"
    assert envelope["reason"]["code"] == "sdi.adapter.response-absent"
    assert _frozen_inputs(envelope) == _expected_frozen_inputs(*FROZEN_FILES)


def _with_sensitive_capability(content: bytes) -> bytes:
    document = json.loads(content)
    document["services"][0]["capability"] = "jenkins.internal"
    return json.dumps(document).encode()


@pytest.mark.parametrize(
    ("blueprint", "message"),
    [
        (
            b'{"schema_version": "sdi.composition-blueprint/v1"}',
            f"{FROZEN_DIRECTORY}/composition-blueprint.json",
        ),
        (
            _with_sensitive_capability(FROZEN_FILES["composition-blueprint.json"]),
            "contains sensitive material",
        ),
    ],
    ids=["malformed", "sensitive"],
)
def test_cd_rejects_a_frozen_input_outside_its_contract(
    tmp_path: Path, blueprint: bytes, message: str
) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    commit_sha = _commit_frozen_inputs(
        repository, {**FROZEN_FILES, "composition-blueprint.json": blueprint}
    )
    attempt_root = tmp_path / "attempt"

    completed = _execute(
        repository,
        commit_sha,
        attempt_root,
        FROZEN_ARGUMENTS,
        descriptor=STAGES["cd"].local_descriptor,
    )

    assert completed.returncode == 2
    assert message in completed.stderr
    assert not attempt_root.exists()


def test_cd_rejects_frozen_inputs_missing_a_granted_file(tmp_path: Path) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    files = dict(FROZEN_FILES)
    del files["deployment-schema.json"]
    commit_sha = _commit_frozen_inputs(repository, files)
    attempt_root = tmp_path / "attempt"

    completed = _execute(
        repository,
        commit_sha,
        attempt_root,
        FROZEN_ARGUMENTS,
        descriptor=STAGES["cd"].local_descriptor,
    )

    assert completed.returncode == 2
    assert f"{FROZEN_DIRECTORY}/deployment-schema.json" in completed.stderr
    assert not attempt_root.exists()


def test_composition_rejects_frozen_inputs(tmp_path: Path) -> None:
    repository, _ = _commit_fixture_repository(tmp_path)
    commit_sha = _commit_frozen_inputs(repository, FROZEN_FILES)
    attempt_root = tmp_path / "attempt"

    completed = _execute(
        repository,
        commit_sha,
        attempt_root,
        (*SUPPLIED_INPUT_ARGUMENTS, *FROZEN_ARGUMENTS),
        descriptor=COMPOSITION_DESCRIPTOR,
    )

    assert completed.returncode == 2
    assert (
        "the composition Stage is not granted a Stage-produced input to freeze"
        in completed.stderr
    )
    assert not attempt_root.exists()
