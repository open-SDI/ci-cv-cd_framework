"""Black-box checks for `bin/stack run-stage`, the single-Stage run verb."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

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
        printf '{}\n' ;;
    'stop --time 60 '*) kill "$(cat "$DOCKER_LOG.run-pid")" ;;
esac
"""

FAKE_UV = r"""#!/bin/sh
case "$*" in
    *adapter-image*) printf 'docker.io/example/stage@sha256:%064d\n' 1 1 1 1 ;;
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
        tree = _git(self.repository, "rev-parse", "HEAD^{tree}")
        (state / "build-stamp").write_text(
            "\n".join([tree, *(f"sha256:1-{image}" for image in AGENT_IMAGES)]) + "\n"
        )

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

    def calls(self) -> list[str]:
        return [
            line.split("/compose.yaml ", 1)[-1]
            for line in self.docker_log.read_text().splitlines()
        ]

    def stage_runs(self) -> list[str]:
        return [call for call in self.calls() if call.startswith("run --rm --no-deps")]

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
