"""Black-box checks for the installed command-line interface."""

from __future__ import annotations

import json
import subprocess
from importlib.metadata import version
from pathlib import Path

from sdi_pipeline_integration._stage_registry import STAGES


def test_installed_cli_reports_distribution_version() -> None:
    completed = subprocess.run(
        ["sdi-integration", "--version"],
        check=True,
        capture_output=True,
        text=True,
    )

    distribution_version = version("sdi-pipeline-integration")
    assert completed.stdout == f"sdi-integration {distribution_version}\n"


def test_handoff_cli_exposes_only_non_secret_run_and_output_arguments() -> None:
    completed = subprocess.run(
        ["sdi-integration", "handoff-jenkins", "--help"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "--github-run-id" in completed.stdout
    assert "--github-run-attempt" in completed.stdout
    assert "--bundle-root" in completed.stdout
    assert "--receipt-path" in completed.stdout
    assert "--token" not in completed.stdout
    assert "--username" not in completed.stdout
    assert "--jenkins-url" not in completed.stdout
    assert "--timeout" not in completed.stdout


def test_cli_reads_the_stage_selected_agent_image() -> None:
    completed = subprocess.run(
        [
            "sdi-integration",
            "adapter-image",
            "--repository",
            str(Path(__file__).parents[2]),
            "--stage",
            "composition",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == (
        "docker.io/library/python@"
        "sha256:229a2c5bfa27522db7815ea81f9bed70af17ccb9de9fc7ad142b1877b5830d36\n"
    )


def test_cli_prints_one_agent_image_per_stage_in_order(tmp_path: Path) -> None:
    template = (Path(__file__).parents[2] / STAGES["cd"].jenkins_descriptor).read_text()
    pinned = template.split("@sha256:")[1].split("\n")[0]
    stages = ("cd", "cv")
    images = [f"docker.io/library/python@sha256:{digit * 64}" for digit in "21"]
    for stage, image in zip(stages, images, strict=True):
        descriptor = tmp_path / STAGES[stage].jenkins_descriptor
        descriptor.parent.mkdir(parents=True, exist_ok=True)
        descriptor.write_text(
            template.replace(f"docker.io/library/python@sha256:{pinned}", image)
        )
    arguments = ["sdi-integration", "adapter-image", "--repository", str(tmp_path)]
    for stage in stages:
        arguments += ["--stage", stage]

    completed = subprocess.run(arguments, check=False, capture_output=True, text=True)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "".join(f"{image}\n" for image in images)

    broken = tmp_path / STAGES["cv"].jenkins_descriptor
    for content in (None, "image: [\n", "image: not-an-image\n"):
        if content is None:
            broken.unlink()
        else:
            broken.write_text(content)
        completed = subprocess.run(
            arguments, check=False, capture_output=True, text=True
        )
        assert completed.returncode == 2
        assert completed.stdout == ""
        assert completed.stderr.count(str(broken)) == 1, completed.stderr


FIXTURE_RESULT = (
    Path(__file__).parents[1]
    / "fixtures/cases/image-build-s-04-tc-03-c-05/image-build-result.json"
)


def _image_build_result(images: list[dict[str, object]]) -> dict[str, object]:
    fixture = json.loads(FIXTURE_RESULT.read_text())
    return fixture | {"evidence_basis": "implemented", "images": images}


def _built(service_id: str, digest: str, platforms: list[str]) -> dict[str, object]:
    return {
        "service_id": service_id,
        "status": "built",
        "repository": f"sdi/{service_id}",
        "digest": f"sha256:{digest * 64}",
        "platforms": [
            {"architecture": architecture, "digest": f"sha256:{platform * 64}"}
            for architecture, platform in zip(
                ("amd64", "arm64"), platforms, strict=False
            )
        ],
    }


def _image_pins(result: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sdi-integration", "image-pins", "--result", str(result)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_image_pins_prints_each_built_image_sorted_by_repository(
    tmp_path: Path,
) -> None:
    result = tmp_path / "image-build-result.json"
    result.write_text(
        json.dumps(
            _image_build_result(
                [
                    _built("nav2-navigation", "a", ["b", "c"]),
                    {
                        "service_id": "mission-control",
                        "status": "failed",
                        "reason": "build-failed",
                        "detail": "exit code: 100",
                    },
                    _built("localization", "d", ["e"]),
                ]
            )
        )
    )

    completed = _image_pins(result)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == (
        f"sdi/localization sha256:{'d' * 64} sha256:{'e' * 64}\n"
        f"sdi/nav2-navigation sha256:{'a' * 64} sha256:{'b' * 64} "
        f"sha256:{'c' * 64}\n"
    )


def test_image_pins_refuses_a_result_without_a_pinnable_image(
    tmp_path: Path,
) -> None:
    invalid = tmp_path / "invalid.json"
    invalid.write_text(
        json.dumps(_image_build_result([_built("localization", "z", ["e"])]))
    )
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{")
    for result, reason in (
        (tmp_path / "missing.json", "No such file"),
        (malformed, "malformed.json"),
        (invalid, "contract validation failed"),
        (FIXTURE_RESULT, "no image was built"),
    ):
        completed = _image_pins(result)

        assert completed.returncode == 2
        assert completed.stdout == ""
        assert completed.stderr.startswith("sdi-integration: ")
        assert reason in completed.stderr


def test_fixture_adapter_exposes_only_the_one_shot_run_operation() -> None:
    completed = subprocess.run(
        ["sdi-fixture-adapter", "--help"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "{run}" in completed.stdout
    assert "composition" not in completed.stdout


def test_cli_writes_and_freshness_checks_contract_schemas(tmp_path: Path) -> None:
    write = subprocess.run(
        [
            "sdi-integration",
            "schemas",
            "--write",
            "--directory",
            str(tmp_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert write.returncode == 0, write.stderr

    check = subprocess.run(
        [
            "sdi-integration",
            "schemas",
            "--check",
            "--directory",
            str(tmp_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert check.returncode == 0, check.stderr

    run_schema = json.loads(
        (tmp_path / "pipeline-integration-run-request-v1.schema.json").read_text()
    )
    path_pattern = run_schema["properties"]["requirements_specification"]["pattern"]
    assert "[A-Za-z]:/" in path_pattern

    profile_schema_path = tmp_path / "target-execution-profile-v1.schema.json"
    profile_schema = json.loads(profile_schema_path.read_text())
    assert profile_schema["properties"]["hosts"]["minProperties"] == 1
    profile_schema_text = profile_schema_path.read_text()
    assert '"type": "null"' not in profile_schema_text

    request_schema = json.loads(
        (tmp_path / "stage-adapter-request-v1.schema.json").read_text()
    )
    assert set(request_schema["properties"]) == {
        "schema_version",
        "correlation",
        "work_limit_seconds",
        "inputs",
        "outputs",
        "diagnostic",
    }
    forbidden_request_fields = {
        "jenkins_build",
        "secret",
        "private_endpoint",
        "implementation_mode",
        "final_result",
    }
    assert forbidden_request_fields.isdisjoint(request_schema["properties"])
    output_grant = request_schema["$defs"]["OutputGrant"]
    assert "role" in output_grant["required"]

    receipt_schema = json.loads(
        (tmp_path / "handoff-receipt-v1.schema.json").read_text()
    )
    assert set(receipt_schema["properties"]) == {
        "schema_version",
        "execution_id",
        "github",
        "phase",
        "transitions",
        "queue",
        "build",
        "terminal",
    }
    assert {
        "jenkins_base_url",
        "repository",
        "pipeline_integration_result",
        "token",
        "username",
    }.isdisjoint(receipt_schema["properties"])
