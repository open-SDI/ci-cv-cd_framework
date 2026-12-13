"""`bin/frozen-images` round-trips real images through throwaway registries."""

from __future__ import annotations

import json
import shutil
import subprocess
import tarfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from sdi_pipeline_integration._domain_contracts import ImageBuildResult

if TYPE_CHECKING:
    from collections.abc import Iterator

REPOSITORY_ROOT = Path(__file__).parents[2]
FROZEN_IMAGES = REPOSITORY_ROOT / "deployment" / "jenkins" / "bin" / "frozen-images"
FIXTURE_RESULT = (
    Path(__file__).parents[1]
    / "fixtures/cases/image-build-s-04-tc-03-c-05/image-build-result.json"
)
CRANE = (
    "gcr.io/go-containerregistry/crane:v0.22.1@sha256:"
    "1f968817b95790bed063f71175aa6b8ff879fa17064020415f3e18bb6e6a36e1"
)
REGISTRY = (
    "docker.io/library/registry:3.1.2@sha256:"
    "ddf754342cfc8acc51a56d5d0ab6af06826461864460636d8bd5c546dab2a7b8"
)
PARTS = "sdi/frozen-parts"
MULTI = "sdi/frozen-multi"
SINGLE = "sdi/frozen-single"
TAG = "s-04-tc-03-c-05-image-build-aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ABSENT = f"sha256:{'f' * 64}"


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(arguments, check=False, capture_output=True, text=True)


def _docker(*arguments: str) -> str:
    completed = _run("docker", *arguments)
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _crane(
    registry: str, *arguments: str, layers: Path | None = None
) -> subprocess.CompletedProcess[str]:
    mount = [f"--volume={layers}:/layers:ro"] if layers else []
    return _run(
        "docker",
        "run",
        "--rm",
        f"--network=container:{registry}",
        *mount,
        CRANE,
        *arguments,
        "--insecure",
    )


@dataclass(frozen=True)
class _Pin:
    repository: str
    digest: str
    platforms: dict[str, str]


@dataclass
class _Host:
    project: str
    root: Path
    containers: list[str]

    @property
    def network(self) -> str:
        return f"{self.project}_k3s-registry"

    def registry(self, name: str, *options: str) -> str:
        container = f"{self.project}-{name}"
        _docker(
            "run",
            "--detach",
            "--name",
            container,
            "--env",
            "OTEL_TRACES_EXPORTER=none",
            *options,
            REGISTRY,
        )
        self.containers.append(container)
        for _ in range(30):
            if _crane(container, "catalog", "localhost:5000").returncode == 0:
                return container
            time.sleep(0.5)
        pytest.fail(f"{container} did not answer")

    def pipeline_registry(self) -> str:
        return self.registry(
            f"registry-{uuid.uuid4().hex[:6]}",
            f"--network={self.network}",
            "--network-alias=registry",
            f"--label=com.docker.compose.project={self.project}",
            "--label=com.docker.compose.service=registry",
        )

    def frozen_images(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return _run(str(FROZEN_IMAGES), "--project-name", self.project, *arguments)


@pytest.fixture
def host(tmp_path: Path) -> Iterator[_Host]:
    project = f"frozen-{uuid.uuid4().hex[:8]}"
    created = _Host(project, tmp_path, [])
    _docker("network", "create", "--internal", created.network)
    try:
        yield created
    finally:
        leftovers = _docker(
            "ps", "--all", "--quiet", "--filter", f"name=^{project}-"
        ).split()
        if leftovers:
            _docker("rm", "--force", *leftovers)
        _run("docker", "network", "rm", created.network)
        shutil.rmtree(tmp_path, ignore_errors=True)


def _platform_digests(registry: str, reference: str) -> dict[str, str]:
    completed = _crane(registry, "manifest", reference)
    assert completed.returncode == 0, completed.stderr
    return {
        item["platform"]["architecture"]: item["digest"]
        for item in json.loads(completed.stdout)["manifests"]
        if item["platform"]["architecture"] in {"amd64", "arm64"}
        and item["platform"]["os"] == "linux"
    }


def _crane_ok(registry: str, *arguments: str, layers: Path | None = None) -> str:
    completed = _crane(registry, *arguments, layers=layers)
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _fill(registry: str, layers: Path) -> tuple[_Pin, _Pin]:
    layers.mkdir()
    parts: list[str] = []
    for architecture in ("amd64", "arm64"):
        content = layers / architecture
        content.write_text(f"{architecture}\n")
        with tarfile.open(layers / f"{architecture}.tar", "w") as layer:
            layer.add(content, arcname="architecture")
        part = f"localhost:5000/{PARTS}:{architecture}"
        _crane_ok(
            registry,
            "append",
            "-f",
            f"/layers/{architecture}.tar",
            "-t",
            part,
            layers=layers,
        )
        _crane_ok(registry, "mutate", part, "--set-platform", f"linux/{architecture}")
        parts.append(f"{part.rsplit(':', 1)[0]}@{_crane_ok(registry, 'digest', part)}")
    multi = f"localhost:5000/{MULTI}:{TAG}"
    _crane_ok(registry, "index", "append", "-m", parts[0], "-m", parts[1], "-t", multi)
    _crane_ok(registry, "copy", parts[0], f"localhost:5000/{SINGLE}:{TAG}")
    platforms = _platform_digests(registry, multi)
    assert set(platforms) == {"amd64", "arm64"}, platforms
    amd64 = platforms["amd64"]
    return (
        _Pin(MULTI, _crane_ok(registry, "digest", multi), platforms),
        _Pin(SINGLE, amd64, {"amd64": amd64}),
    )


def _result(directory: Path, *pins: _Pin) -> Path:
    fixture = json.loads(FIXTURE_RESULT.read_text())
    images = [
        {
            "service_id": pin.repository.removeprefix("sdi/"),
            "status": "built",
            "repository": pin.repository,
            "digest": pin.digest,
            "platforms": [
                {"architecture": architecture, "digest": digest}
                for architecture, digest in pin.platforms.items()
            ],
        }
        for pin in pins
    ]
    result = ImageBuildResult.model_validate(
        fixture | {"evidence_basis": "implemented", "images": images}
    )
    path = directory / f"image-build-result-{uuid.uuid4().hex[:6]}.json"
    path.write_text(result.model_dump_json())
    return path


def _assert_holds(registry: str, *pins: _Pin) -> None:
    for pin in pins:
        for digest in (pin.digest, *pin.platforms.values()):
            reference = f"localhost:5000/{pin.repository}@{digest}"
            completed = _crane(registry, "manifest", reference)
            assert completed.returncode == 0, f"{registry} lacks {reference}"
        completed = _crane(registry, "digest", f"localhost:5000/{pin.repository}:{TAG}")
        assert completed.stdout.strip() == pin.digest, completed.stderr


@pytest.mark.slow
def test_export_and_seed_round_trip_pinned_images(host: _Host) -> None:
    pipeline = host.pipeline_registry()
    pins = _fill(pipeline, host.root / "layers")
    result = _result(host.root, *pins)
    archive = host.root / "archive" / "s-04-cd-c-05"

    for _ in range(2):
        exported = host.frozen_images(
            "export", "--result", str(result), "--archive", str(archive)
        )
        assert exported.returncode == 0, exported.stderr
        assert "export verified 2 images" in exported.stdout
    assert {path.name for path in archive.rglob("*") if path.parent.name == "sdi"} == {
        "frozen-multi",
        "frozen-single",
    }

    _docker("rm", "--force", pipeline)
    empty_pipeline = host.pipeline_registry()
    seeded = host.frozen_images(
        "seed", "--result", str(result), "--archive", str(archive)
    )
    assert seeded.returncode == 0, seeded.stderr
    _assert_holds(empty_pipeline, *pins)

    _docker("rm", "--force", empty_pipeline)
    _docker("network", "rm", host.network)
    stopped = host.frozen_images(
        "export", "--result", str(result), "--archive", str(archive)
    )
    assert stopped.returncode == 2
    assert f"the stack {host.project} is not running" in stopped.stderr

    device = host.registry("device")
    address = _docker(
        "inspect",
        "--format",
        "{{.NetworkSettings.Networks.bridge.IPAddress}}",
        device,
    )
    target = f"{address}:5000"
    seeded = host.frozen_images(
        "seed", "--result", str(result), "--archive", str(archive), "--target", target
    )
    assert seeded.returncode == 0, seeded.stderr
    assert f"seed verified 2 images in {target}" in seeded.stdout
    _assert_holds(device, *pins)

    multi, single = pins
    for broken, message in (
        (
            _Pin(MULTI, ABSENT, multi.platforms),
            f"holds no tag for {MULTI}@{ABSENT}",
        ),
        (
            _Pin("sdi/frozen-absent", ABSENT, {"amd64": ABSENT}),
            "cannot list the tags of sdi/frozen-absent in the archive",
        ),
        (
            _Pin(MULTI, multi.digest, multi.platforms | {"arm64": ABSENT}),
            f"{target} is missing {MULTI}@{ABSENT}",
        ),
    ):
        failed = host.frozen_images(
            "seed",
            "--result",
            str(_result(host.root, broken, single)),
            "--archive",
            str(archive),
            "--target",
            target,
        )
        assert failed.returncode == 2
        assert message in failed.stderr

    assert not _docker(
        "ps", "--all", "--quiet", "--filter", f"name=^{host.project}-frozen-images"
    )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--project-name", "Bad", "export"], "project name must start"),
        (["publish"], "unknown action publish"),
        (["seed", "--archive", "a"], "seed requires --result PATH"),
        (["export", "--result", "r"], "export requires --archive DIR"),
        (
            ["export", "--result", "r", "--archive", "a", "--target", "h:1"],
            "--target applies only to seed",
        ),
        (
            ["seed", "--result", "r", "--archive", "a", "--target", "orin"],
            "--target must be HOST:PORT",
        ),
        *(
            (
                ["seed", "--result", "r", "--archive", "a", "--target", target],
                "a loopback host reaches the container itself",
            )
            for target in ("localhost:5000", "LOCALHOST:5000", "127.0.0.1:5000")
        ),
        (
            ["seed", "--result", "r", "--archive", "a", "--target", "-h:5000"],
            "--target host must not start with -",
        ),
        *(
            (
                ["seed", "--result", "r", "--archive", "a", "--target", target],
                "--target port must be between 1 and 65535",
            )
            for target in ("h:0", "h:65536", "h:999999")
        ),
    ],
)
def test_frozen_images_refuses_malformed_arguments(
    arguments: list[str], message: str
) -> None:
    completed = _run(str(FROZEN_IMAGES), *arguments)

    assert completed.returncode == 2
    assert message in completed.stderr
