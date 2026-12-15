"""Black-box checks for `bin/stack run-stage` and the device stack it runs CD on."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).parents[2]
STACK = REPOSITORY_ROOT / "deployment" / "jenkins" / "bin" / "stack"
PROJECT = "sdi-jenkins-verify"
AGENT_IMAGES = (
    "sdi-jenkins-controller:2.568.3",
    *(
        f"sdi-jenkins-agent-{agent}:3391.va-37fa-305d6d-2"
        for agent in ("integration", "ci", "image-build", "cv", "cd")
    ),
)
RUN_REQUEST = "runs/s-04/s-04-tc-03-c-05-fixture.yaml"
FROZEN_INPUTS = "runs/s-04/cd/c-05"
RUN_STAGE = (
    "run-stage",
    "image_build",
    "--run-request",
    RUN_REQUEST,
    "--frozen-inputs",
    FROZEN_INPUTS,
)
RUN_CD = ("run-stage", "cd", *RUN_STAGE[2:])
DEVICE_OVERRIDE = "compose.device.yaml"
DEVICE_INVENTORY = (
    REPOSITORY_ROOT / "deployment/jenkins/config/device-inventory.example.yaml"
)

FAKE_DOCKER = r"""#!/bin/sh
case "$*" in
    'compose '*' run --rm --no-deps '*) printf '%s\n' "$$" > "$DOCKER_LOG.run-pid" ;;
esac
printf '%s' "$*" | tr '\n' ' ' >> "$DOCKER_LOG"
printf '\n' >> "$DOCKER_LOG"
case "$*" in
    'version --format {{.Server.Os}}/{{.Server.Arch}}') printf 'linux/amd64\n' ;;
    'image inspect --format {{.Id}} '*)
        shift 4
        for image do printf 'sha256:%s-%s\n' "${FAKE_IMAGE_ID:-1}" "$image"; done ;;
    'run --rm --network none --entrypoint id '*)
        printf '%s\n' "${FAKE_CONTAINER_UID:-$(id -u)}" ;;
    'ps --filter label=com.docker.compose.project='*)
        all='registry buildkitd cv-engine k3s-xycar k3s-burger k3s-waffle k3s-orin'
        for service in ${FAKE_RUNNING-$all}; do
            printf '%s %s-container\n' "$service" "$service"
        done ;;
    'exec registry-container sh -c '*)
        shift 6
        for ref do
            case " ${FAKE_MISSING:-} " in
                *" $ref "*) printf '%s\n' "$ref" ;;
            esac
        done ;;
    'compose '*' run --rm --no-deps -T --entrypoint kubectl cd '*)
        if [ -n "${FAKE_UNREACHABLE:-}" ]; then
            printf 'dial tcp 192.168.77.2:6443: i/o timeout\n' >&2
            exit 1
        fi
        printf '%b' "${FAKE_NAMESPACES:-default Active\nkube-system Active\n}" ;;
    'compose '*' run --rm --no-deps '*)
        [ -z "${FAKE_HANG:-}" ] || exec sleep 30
        for argument do
            case "$argument" in
                *:/run/sdi/evidence) evidence=${argument%:/run/sdi/evidence} ;;
            esac
        done
        mkdir "$evidence/attempt"
        printf '%s\n' '{"correlation":{"execution_id":"single-stage-run"},'\
'"domain_outcome":"passed","execution_conclusion":"succeeded"}' \
            > "$evidence/attempt/accepted-attempt.json"
        if [ -n "${FAKE_CLUSTER_KIND:-}" ]; then
            mkdir "$evidence/attempt/outputs"
            printf '{"cluster_kind":"%s"}\n' "$FAKE_CLUSTER_KIND" \
                > "$evidence/attempt/outputs/deployment-result.json"
        fi
        printf '{}\n' ;;
    'stop --time 60 '*) kill "$(cat "$DOCKER_LOG.run-pid")" ;;
esac
"""

FAKE_UV = r"""#!/bin/sh
case "$*" in
    *adapter-image*) printf 'docker.io/example/stage@sha256:%064d\n' 1 1 1 1 ;;
    *" image-pins --result /"*/repository/runs/s-04/cd/c-05/image-build-result.json)
        printf '%s\n' \
            'sdi/nav2-localization sha256:a0 sha256:a1 sha256:a2' \
            'sdi/nav2-navigation sha256:b0 sha256:b1 sha256:b2' ;;
    *) exit 2 ;;
esac
"""

# A launcher that backgrounds pytest leaves SIGINT ignored, and sh can trap no
# signal it inherits as ignored, so start the stack with SIGINT at its default,
# as a terminal's foreground job has it.
WITH_DEFAULT_SIGINT = (
    sys.executable,
    "-c",
    (
        "import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); "
        "os.execv(sys.argv[1], sys.argv[1:])"
    ),
)


def _git(checkout: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(checkout), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class _Checkout:
    """A committed local main holding bin/stack, and a stack config beside it."""

    def __init__(self, root: Path) -> None:
        self.repository = root / "repository"
        stack = self.repository / "deployment" / "jenkins" / "bin" / "stack"
        stack.parent.mkdir(parents=True)
        shutil.copy2(STACK, stack)
        (self.repository / ".gitignore").write_text("/artifacts/\n")
        _git(self.repository, "init", "--quiet", "--initial-branch=main")
        _git(self.repository, "add", ".")
        _git(
            self.repository,
            "-c",
            "user.name=SDI",
            "-c",
            "user.email=sdi@example.test",
            "commit",
            "--quiet",
            "--message=checkout",
        )
        _git(
            self.repository,
            "remote",
            "add",
            "origin",
            "https://github.com/example/repository.git",
        )
        _git(self.repository, "update-ref", "refs/remotes/origin/main", "HEAD")

        fake_bin = root / "bin"
        fake_bin.mkdir()
        for name, script in (("docker", FAKE_DOCKER), ("uv", FAKE_UV)):
            (fake_bin / name).write_text(script)
            (fake_bin / name).chmod(0o755)
        self.path = f"{fake_bin}:{os.environ['PATH']}"
        self.docker_log = root / "docker.log"

        state = root / "state"
        state.mkdir()
        secrets: dict[str, Path] = {}
        for index, name in enumerate(
            ("admin", "handoff", "openai", "integration", "ci", "ib", "cv", "cd"),
            start=1,
        ):
            secrets[name] = state / f"{name}-secret"
            secrets[name].write_text(f"{index:x}" * 64)
            secrets[name].chmod(0o600)
        self.config = state / "controller.env"
        self.config.write_text(
            "JENKINS_HTTP_PORT=8080\n"
            "JENKINS_ADMIN_ID=administrator\n"
            "JENKINS_HANDOFF_ID=github-handoff\n"
            "JENKINS_REPOSITORY_URL=https://github.com/example/repository.git\n"
            "JENKINS_FORK_REPOSITORY_URL=https://github.com/example-fork/repository.git\n"
            "JENKINS_AGENT_CONTROLLER_URL=http://controller:8080\n"
            f"JENKINS_ADMIN_PASSWORD_FILE={secrets['admin']}\n"
            f"JENKINS_HANDOFF_PASSWORD_FILE={secrets['handoff']}\n"
            f"JENKINS_OPENAI_API_KEY_FILE={secrets['openai']}\n"
            f"JENKINS_INTEGRATION_AGENT_SECRET_FILE={secrets['integration']}\n"
            f"JENKINS_CI_AGENT_SECRET_FILE={secrets['ci']}\n"
            f"JENKINS_IMAGE_BUILD_AGENT_SECRET_FILE={secrets['ib']}\n"
            f"JENKINS_CV_AGENT_SECRET_FILE={secrets['cv']}\n"
            f"JENKINS_CD_AGENT_SECRET_FILE={secrets['cd']}\n"
        )
        self.kubeconfig = state / "orin-kubeconfig"
        self.inventory = state / "device-inventory.yaml"
        tree = _git(self.repository, "rev-parse", "HEAD^{tree}")
        (state / "build-stamp").write_text(
            "\n".join([tree, *(f"sha256:1-{image}" for image in AGENT_IMAGES)]) + "\n"
        )

    def make_device(
        self, mode: int = 0o600, *, inventory: bool = True, inventory_mode: int = 0o600
    ) -> None:
        self.kubeconfig.write_text("apiVersion: v1\nkind: Config\n")
        self.kubeconfig.chmod(mode)
        with self.config.open("a") as config:
            config.write(f"JENKINS_CD_DEVICE_KUBECONFIG_FILE={self.kubeconfig}\n")
        if inventory:
            self.add_inventory(inventory_mode)

    def add_inventory(self, mode: int = 0o600) -> None:
        self.inventory.write_bytes(DEVICE_INVENTORY.read_bytes())
        self.inventory.chmod(mode)
        with self.config.open("a") as config:
            config.write(f"JENKINS_CD_DEVICE_INVENTORY_FILE={self.inventory}\n")

    def command(
        self, *arguments: str, checkout: Path | None = None
    ) -> list[str | Path]:
        stack = (checkout or self.repository) / "deployment/jenkins/bin/stack"
        return [stack, "--config", self.config, *arguments]

    def environment(self, **state: str) -> dict[str, str]:
        return {"DOCKER_LOG": str(self.docker_log), "PATH": self.path} | state

    def run(
        self, *arguments: str, checkout: Path | None = None, **state: str
    ) -> subprocess.CompletedProcess[str]:
        self.docker_log.write_text("")
        return subprocess.run(
            self.command(*arguments, checkout=checkout),
            check=False,
            capture_output=True,
            env=self.environment(**state),
            text=True,
        )

    def compose_calls(self) -> list[str]:
        return [
            line
            for line in self.docker_log.read_text().splitlines()
            if line.startswith("compose ")
        ]

    def calls(self) -> list[str]:
        return [
            re.split(r"/compose(?:\.device)?\.yaml ", line)[-1]
            for line in self.docker_log.read_text().splitlines()
        ]

    def stage_runs(self) -> list[str]:
        return [
            call
            for call in self.calls()
            if call.startswith("run --rm --no-deps -T --name")
        ]

    def namespace_checks(self) -> list[str]:
        return [call for call in self.calls() if "--entrypoint kubectl" in call]

    def evidence(self) -> list[Path]:
        return sorted((self.repository / "artifacts" / "stage-runs").glob("*"))


def _refused(completed: subprocess.CompletedProcess[str], checkout: _Checkout) -> str:
    assert completed.returncode == 2
    assert not checkout.stage_runs()
    return completed.stderr


def test_runs_the_stage_with_only_git_and_evidence_mounted(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)

    completed = checkout.run("--project-name", PROJECT, *RUN_STAGE)

    assert completed.returncode == 0, completed.stderr
    [stage_run] = checkout.stage_runs()
    [evidence] = checkout.evidence()
    pid = evidence.name.rsplit("-", 1)[-1]
    assert stage_run.startswith(
        f"run --rm --no-deps -T --name {PROJECT}-run-stage-{pid}"
        " --env HOME=/nonexistent"
        f" --volume {checkout.repository}/.git:/run/sdi/checkout.git:ro"
        f" --volume {evidence}:/run/sdi/evidence"
        " --entrypoint /bin/sh image-build -c "
    )
    assert stage_run.count("--volume") == 2
    commit = _git(checkout.repository, "rev-parse", "HEAD")
    assert stage_run.endswith(
        f" run-stage {commit} {RUN_REQUEST}"
        f" deployment/jenkins/adapters/image-build-v1.yaml {FROZEN_INPUTS}"
        " service-repository"
    )
    assert (evidence / "commit.txt").read_text() == (f"{commit}\non origin/main: yes\n")
    assert (evidence / "project.txt").read_text() == f"{PROJECT}\n"
    assert (
        (evidence / "command.txt")
        .read_text()
        .endswith(f"--project-name {PROJECT} {' '.join(RUN_STAGE)}\n")
    )
    assert json.loads((evidence / "attempt" / "accepted-attempt.json").read_text())
    assert completed.stdout == (
        "run-stage: execution single-stage-run succeeded passed\n"
        f"run-stage: evidence in {evidence}\n"
    )
    assert DEVICE_OVERRIDE not in checkout.docker_log.read_text()


def test_refuses_the_live_project(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)

    completed = checkout.run(*RUN_STAGE)

    assert "refuses the live sdi-jenkins project" in _refused(completed, checkout)


def test_refuses_a_stale_agent_image(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)

    completed = checkout.run("--project-name", PROJECT, *RUN_STAGE, FAKE_IMAGE_ID="2")

    assert "images were not built from this checkout" in _refused(completed, checkout)


def test_refuses_a_dirty_checkout(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)
    (checkout.repository / "notes.txt").write_text("uncommitted\n")

    completed = checkout.run("--project-name", PROJECT, *RUN_STAGE)

    assert "refuses a dirty checkout" in _refused(completed, checkout)


def test_refuses_a_head_other_than_local_main(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)
    _git(checkout.repository, "switch", "--quiet", "--create", "feature")

    completed = checkout.run("--project-name", PROJECT, *RUN_STAGE)

    assert "runs only the commit at local main" in _refused(completed, checkout)


def test_refuses_a_checkout_owned_by_another_uid(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)

    completed = checkout.run(
        "--project-name", PROJECT, *RUN_STAGE, FAKE_CONTAINER_UID="4242"
    )

    stderr = _refused(completed, checkout)
    assert f"owned by uid {os.getuid()}" in stderr
    assert "agent runs as uid 4242" in stderr


def test_refuses_a_claude_worktree_checkout(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)
    worktree = checkout.repository / ".claude" / "worktrees" / "unit"
    _git(checkout.repository, "worktree", "add", "--quiet", "--detach", str(worktree))

    completed = checkout.run("--project-name", PROJECT, *RUN_STAGE, checkout=worktree)

    assert "refuses a .claude/worktrees/ checkout" in _refused(completed, checkout)


def test_interrupting_a_run_stops_the_container_with_sigterm(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)
    checkout.docker_log.write_text("")
    started = subprocess.Popen(
        [
            *WITH_DEFAULT_SIGINT,
            *checkout.command("--project-name", PROJECT, *RUN_STAGE),
        ],
        env=checkout.environment(FAKE_HANG="1"),
        stderr=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        start_new_session=True,
        text=True,
    )
    deadline = time.monotonic() + 20
    while not checkout.stage_runs():
        assert started.poll() is None, "run-stage ended before the Stage ran"
        assert time.monotonic() < deadline, "the Stage never ran"
        time.sleep(0.1)

    os.killpg(started.pid, signal.SIGINT)

    assert started.wait(timeout=20) == 130
    calls = checkout.calls()
    [stage_run] = checkout.stage_runs()
    container = stage_run.split()[5]
    assert calls[calls.index(stage_run) + 1 :] == [
        f"stop --time 60 {container}",
        f"rm {container}",
    ]
    assert started.stderr is not None
    assert "run-stage interrupted; evidence in" in started.stderr.read()


def test_a_device_stack_checks_namespaces_and_layers_the_override(
    tmp_path: Path,
) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device()

    completed = checkout.run(
        "--project-name", "sdi-cd-device", *RUN_CD, FAKE_CLUSTER_KIND="device"
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith(
        "run-stage: no sdi-* namespaces left on the device cluster\n"
    )
    [check] = checkout.namespace_checks()
    assert check == (
        "run --rm --no-deps -T --entrypoint kubectl cd"
        " --kubeconfig /run/secrets/cd-device-kubeconfig"
        " --server https://k3s-orin:6443 --cache-dir /tmp/kubectl-cache"
        " --request-timeout=20s get namespaces --no-headers"
        " --output custom-columns=NAME:.metadata.name,PHASE:.status.phase"
    )
    assert len(checkout.stage_runs()) == 1
    compose_calls = checkout.compose_calls()
    assert len(compose_calls) == 2
    assert all(
        f"/compose.yaml --file {checkout.repository}/deployment/jenkins/"
        f"{DEVICE_OVERRIDE} run " in call
        for call in compose_calls
    )


@pytest.mark.parametrize(
    "action",
    [
        ("start",),
        ("register-runner", "upstream"),
        ("start-controller",),
        ("reconcile-agent", "cd"),
        ("resume",),
    ],
    ids=lambda action: action[0],
)
def test_a_device_stack_is_never_started(
    tmp_path: Path, action: tuple[str, ...]
) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device()

    completed = checkout.run("--project-name", "sdi-cd-device", *action)

    assert completed.returncode == 2
    assert completed.stderr == (
        f"stack: {action[0]} refuses a device stack, whose controller.env sets"
        " JENKINS_CD_DEVICE_KUBECONFIG_FILE; run CD on it with run-stage cd\n"
    )
    assert checkout.calls() == []


def test_refuses_a_device_kubeconfig_readable_by_others(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device(mode=0o644)

    completed = checkout.run("--project-name", "sdi-cd-device", *RUN_CD)

    assert "must not be accessible by group or other users" in _refused(
        completed, checkout
    )
    assert not checkout.namespace_checks()


@pytest.mark.parametrize(
    "action", [("validate",), ("setup",), RUN_CD], ids=lambda action: action[0]
)
def test_a_device_stack_without_an_inventory_is_refused(
    tmp_path: Path, action: tuple[str, ...]
) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device(inventory=False)

    completed = checkout.run("--project-name", "sdi-cd-device", *action)

    assert completed.stderr == (
        "stack: a device stack sets JENKINS_CD_DEVICE_INVENTORY_FILE as well as"
        " JENKINS_CD_DEVICE_KUBECONFIG_FILE; see"
        " deployment/jenkins/config/device-inventory.example.yaml\n"
    )
    assert _refused(completed, checkout) == completed.stderr
    assert checkout.calls() == []


def test_an_inventory_without_a_device_kubeconfig_is_refused(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)
    checkout.add_inventory()

    completed = checkout.run("--project-name", PROJECT, *RUN_STAGE)

    assert "JENKINS_CD_DEVICE_INVENTORY_FILE applies only to a device stack" in (
        _refused(completed, checkout)
    )


def test_refuses_a_device_inventory_readable_by_others(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device(inventory_mode=0o644)

    completed = checkout.run("--project-name", "sdi-cd-device", *RUN_CD)

    assert "must not be accessible by group or other users" in _refused(
        completed, checkout
    )
    assert not checkout.namespace_checks()


def test_refuses_a_device_cluster_with_sdi_namespaces_left(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device()

    completed = checkout.run(
        "--project-name",
        "sdi-cd-device",
        *RUN_CD,
        FAKE_NAMESPACES=(
            "default Active\\nsdi-c05-a Active\\nsdi-c05-b Terminating\\n"
        ),
    )

    assert _refused(completed, checkout) == (
        "stack: run-stage refuses a device cluster that still has sdi-* namespaces:"
        " sdi-c05-a (Active) sdi-c05-b (Terminating); clear them on the Orin with:"
        " sudo k3s kubectl delete namespace sdi-c05-a sdi-c05-b\n"
    )
    assert checkout.evidence() == []


def test_tells_an_unreachable_device_cluster_apart(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device()

    completed = checkout.run(
        "--project-name", "sdi-cd-device", *RUN_CD, FAKE_UNREACHABLE="1"
    )

    stderr = _refused(completed, checkout)
    assert "cannot reach the cluster at https://k3s-orin:6443" in stderr
    assert "namespaces left" not in completed.stdout + stderr


@pytest.mark.parametrize(
    ("device", "result_kind", "stack_kind"),
    [(True, "virtual", "device"), (False, "device", "virtual")],
)
def test_fails_when_the_result_names_another_cluster_kind(
    tmp_path: Path, *, device: bool, result_kind: str, stack_kind: str
) -> None:
    checkout = _Checkout(tmp_path)
    if device:
        checkout.make_device()

    completed = checkout.run(
        "--project-name", PROJECT, *RUN_CD, FAKE_CLUSTER_KIND=result_kind
    )

    assert completed.returncode == 2
    [evidence] = checkout.evidence()
    assert completed.stderr == (
        f"stack: the CD result's cluster_kind is {result_kind},"
        f" but this is a {stack_kind} stack; evidence in {evidence}\n"
    )


def test_a_cd_attempt_without_a_result_leaves_the_kind_unchecked(
    tmp_path: Path,
) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device()

    completed = checkout.run("--project-name", "sdi-cd-device", *RUN_CD)

    assert completed.returncode == 0, completed.stderr
    assert (
        "run-stage: the CD attempt wrote no deployment result,"
        " so its cluster_kind is unchecked\n"
    ) in completed.stdout


def test_a_device_stack_checks_no_namespaces_for_other_stages(
    tmp_path: Path,
) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device()

    completed = checkout.run("--project-name", "sdi-cd-device", *RUN_STAGE)

    assert completed.returncode == 0, completed.stderr
    assert not checkout.namespace_checks()
    assert len(checkout.stage_runs()) == 1


@pytest.mark.parametrize(
    ("stage", "stopped"),
    [
        ("image_build", "registry buildkitd"),
        ("cv", "registry cv-engine"),
        ("cd", "registry k3s-xycar k3s-burger k3s-waffle k3s-orin"),
    ],
)
def test_refuses_a_stopped_stack(tmp_path: Path, stage: str, stopped: str) -> None:
    checkout = _Checkout(tmp_path)

    completed = checkout.run(
        "--project-name", PROJECT, "run-stage", stage, *RUN_STAGE[2:], FAKE_RUNNING=""
    )

    assert _refused(completed, checkout) == (
        f"stack: run-stage {stage} needs these services of the stack {PROJECT}"
        f" running: {stopped}; start it with: deployment/jenkins/bin/stack"
        f" --config {checkout.config} --project-name {PROJECT} start\n"
    )
    assert checkout.evidence() == []


def test_names_only_the_stopped_services(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)

    completed = checkout.run(
        "--project-name", PROJECT, *RUN_CD, FAKE_RUNNING="registry k3s-xycar"
    )

    assert "running: k3s-burger k3s-waffle k3s-orin; start it with:" in _refused(
        completed, checkout
    )


def test_refuses_cd_when_the_registry_lacks_a_frozen_digest(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)

    completed = checkout.run(
        "--project-name",
        PROJECT,
        *RUN_CD,
        FAKE_MISSING="sdi/nav2-localization@sha256:a1 sdi/nav2-navigation@sha256:b0",
    )

    assert _refused(completed, checkout) == (
        f"stack: the pipeline registry of {PROJECT} is missing"
        " sdi/nav2-localization@sha256:a1 sdi/nav2-navigation@sha256:b0;"
        " seed the frozen images with: deployment/jenkins/bin/frozen-images"
        f" --project-name {PROJECT} seed"
        f" --result {FROZEN_INPUTS}/image-build-result.json"
        f" --archive DIR, where DIR is the archive that {FROZEN_INPUTS}/provenance.md"
        " names\n"
    )
    assert checkout.evidence() == []


def test_a_seeded_stack_runs_cd_after_checking_every_pin(tmp_path: Path) -> None:
    checkout = _Checkout(tmp_path)

    completed = checkout.run(
        "--project-name", PROJECT, *RUN_CD, FAKE_CLUSTER_KIND="virtual"
    )

    assert completed.returncode == 0, completed.stderr
    [query] = [call for call in checkout.calls() if call.startswith("exec ")]
    assert query.split()[-6:] == [
        f"sdi/nav2-{service}@sha256:{letter}{index}"
        for service, letter in (("localization", "a"), ("navigation", "b"))
        for index in range(3)
    ]
    assert len(checkout.stage_runs()) == 1


def test_a_device_stack_checks_neither_the_stack_nor_the_registry(
    tmp_path: Path,
) -> None:
    checkout = _Checkout(tmp_path)
    checkout.make_device()

    completed = checkout.run(
        "--project-name",
        "sdi-cd-device",
        *RUN_CD,
        FAKE_CLUSTER_KIND="device",
        FAKE_RUNNING="",
    )

    assert completed.returncode == 0, completed.stderr
    assert not [call for call in checkout.calls() if call.startswith(("ps ", "exec "))]
