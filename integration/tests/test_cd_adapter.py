"""The CD adapter's run sequence against a kubectl that replays recorded state.

The fake kubectl logs each call and answers `get nodes` with a node list
recorded from the virtual cluster, and `get pods` with JSON shaped like a
K3s v1.33.5 reply. It proves the calls the adapter makes and
the bounds it keeps, not that it drives a cluster; the k3s tier proves that.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import time
import uuid
from dataclasses import replace
from functools import partial
from operator import methodcaller
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from sdi_pipeline_integration import _cd_adapter
from sdi_pipeline_integration._adapter_kit import serve
from sdi_pipeline_integration._cd_adapter import (
    KUBECTL_TIMEOUT_SECONDS,
    TEARDOWN_MARGIN_SECONDS,
    WORK_LIMIT_DETAIL,
    deploy,
)
from sdi_pipeline_integration._cd_deployment import (
    DEVICE,
    VIRTUAL,
    Cluster,
    manifest_yaml,
)
from sdi_pipeline_integration._domain_contracts import FailedPlacement
from sdi_pipeline_integration._stage_registry import STAGES

from ._cd_stage import CdRun, CdStage, built

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

SERVER = "https://k3s-xycar:6443"
AMD64 = f"sha256:{'a' * 64}"
ARM64 = f"sha256:{'b' * 64}"
PLACED = {"cd-waffle": "waffle", "cd-xycar": "xycar"}
DIGESTS = {"cd-waffle": ARM64, "cd-xycar": AMD64}
FAKE_KUBECTL = """#!{python}
import json, os, sys, time
from pathlib import Path

state = Path({state!r})
arguments = sys.argv[1:]
call = {{"argv": arguments, "environment": sorted(os.environ)}}
call["stdin"] = sys.stdin.read()
with (state / "calls.jsonl").open("a") as log:
    log.write(json.dumps(call) + "\\n")
verb = arguments[7]
kinds = [kind for kind in ("nodes", "pods", "events") if kind in arguments]
for name in [verb, *kinds]:
    if (state / f"{{name}}.fails").exists():
        sys.stderr.write((state / f"{{name}}.fails").read_text())
        sys.exit(1)
for name in [verb, *kinds]:
    count = state / f"{{name}}.count"
    calls = int(count.read_text()) + 1 if count.exists() else 1
    count.write_text(str(calls))
    if (state / f"{{name}}.slow").exists():
        seconds, first = (state / f"{{name}}.slow").read_text().split()
        if calls >= int(first):
            time.sleep(float(seconds))
for kind in kinds:
    sys.stdout.write((state / f"{{kind}}.json").read_text())
"""


RECORDED_NODES = json.loads(
    (Path(__file__).parent / "data" / "cd-nodes" / "nodes.json").read_text()
)


def _nodes(ready: Collection[str]) -> dict[str, Any]:
    """Answer with the recorded virtual node list, cut to the Ready hosts."""
    return RECORDED_NODES | {
        "items": [
            node
            for node in RECORDED_NODES["items"]
            if node["metadata"]["name"] in ready
        ]
    }


def _pods(waiting: Mapping[str, str] | None = None) -> dict[str, Any]:
    waiting = waiting or {}
    return {
        "items": [
            {
                "metadata": {
                    "name": f"{service_id}-pod",
                    "labels": {"sdi/service": service_id},
                },
                "spec": {"nodeName": host},
                "status": _waiting(waiting[service_id])
                if service_id in waiting
                else _running(service_id),
            }
            for service_id, host in PLACED.items()
        ]
    }


def _running(service_id: str) -> dict[str, Any]:
    return {
        "phase": "Running",
        "containerStatuses": [
            {
                "imageID": f"registry:5000/sdi/{service_id}@{DIGESTS[service_id]}",
                "restartCount": 0,
                "state": {"running": {"startedAt": "2026-10-24T00:00:00Z"}},
                "lastState": {},
            }
        ],
    }


def _waiting(reason: str) -> dict[str, Any]:
    return {
        "phase": "Pending",
        "containerStatuses": [
            {
                "imageID": "",
                "restartCount": 0,
                "state": {"waiting": {"reason": reason}},
                "lastState": {},
            }
        ],
    }


class _FakeCluster:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        root.mkdir()
        binary = root / "bin" / "kubectl"
        binary.parent.mkdir()
        binary.write_text(FAKE_KUBECTL.format(python=sys.executable, state=str(root)))
        binary.chmod(0o755)
        monkeypatch.setenv("PATH", f"{binary.parent}:/usr/bin:/bin")
        self.answer(nodes=_nodes(VIRTUAL.hosts), pods=_pods(), events={"items": []})

    def answer(self, **replies: dict[str, Any]) -> None:
        for kind, reply in replies.items():
            (self.root / f"{kind}.json").write_text(json.dumps(reply))

    def refuse(
        self, name: str, stderr: str = "error: the fake cluster refused"
    ) -> None:
        (self.root / f"{name}.fails").write_text(f"{stderr}\n")

    def slow(self, name: str, seconds: float, *, from_call: int = 1) -> None:
        (self.root / f"{name}.slow").write_text(f"{seconds} {from_call}")

    def cluster(self, **timing: float) -> Cluster:
        return replace(VIRTUAL, kubeconfig=self.root / "kubeconfig.yaml", **timing)

    def calls(self) -> list[dict[str, Any]]:
        log = self.root / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeCluster:
    return _FakeCluster(tmp_path / "fake", monkeypatch)


def _stage(tmp_path: Path, **request: int) -> CdStage:
    stage = CdStage(tmp_path / "stage", str(uuid.uuid4()))
    stage.write(
        PLACED,
        [built(service_id, {"amd64": AMD64, "arm64": ARM64}) for service_id in PLACED],
        profile="waffle-xycar-amd64",
        **request,
    )
    return stage


def test_cd_every_kubectl_call_names_the_cluster_and_a_cache_directory(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    stage = _stage(tmp_path)

    run = stage.run(
        serve("cd", partial(deploy, cluster=fake.cluster(settle_seconds=0)))
    )

    assert run.evidence is not None
    assert run.evidence.domain_outcome == "succeeded"
    calls = fake.calls()
    assert [call["argv"][7:9] for call in calls] == [
        ["get", "nodes"],
        ["create", "namespace"],
        ["apply", "-n"],
        ["get", "pods"],
        ["get", "pods"],
        ["get", "events"],
        ["delete", "namespace"],
    ]
    for call in calls:
        argv = call["argv"]
        assert argv[:4] == [
            "--kubeconfig",
            str(fake.root / "kubeconfig.yaml"),
            "--server",
            SERVER,
        ]
        assert argv[4] == "--cache-dir"
        assert Path(argv[5]).is_absolute()
        assert call["environment"] == ["HOME", "LC_ALL", "PATH"]
    assert len({call["argv"][5] for call in calls}) == 1
    apply = calls[2]
    assert apply["argv"][8:] == ["-n", stage.namespace, "-f", "-"]
    assert apply["stdin"].encode() == manifest_yaml(run.evidence.manifest or {})
    assert calls[-1]["argv"][8:] == [
        "namespace",
        stage.namespace,
        "--wait=false",
        "--ignore-not-found",
    ]


def test_cd_the_node_read_that_proves_readiness_names_each_placed_hosts_node(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    nodes = _nodes(VIRTUAL.hosts)
    waffle = next(
        item for item in nodes["items"] if item["metadata"]["name"] == "waffle"
    )
    waffle["status"]["nodeInfo"] |= {"machineID": "0f3c5b9e8d7a4c2e9b1a6d5c4e3f2a10"}
    fake.answer(nodes=nodes)

    run = _stage(tmp_path).run(
        serve("cd", partial(deploy, cluster=fake.cluster(settle_seconds=0)))
    )

    assert run.evidence is not None
    assert [call["argv"][7:9] for call in fake.calls()].count(["get", "nodes"]) == 1
    recorded = {
        "os_image": "K3s v1.33.5+k3s1",
        "kernel_version": "6.18.33.2-microsoft-standard-WSL2",
        "architecture": "amd64",
        "kubelet_version": "v1.33.5+k3s1",
    }
    assert [
        item.model_dump(exclude_none=True) for item in run.evidence.nodes or []
    ] == [
        {"host": "waffle", "machine_id": "0f3c5b9e8d7a4c2e9b1a6d5c4e3f2a10"} | recorded,
        {"host": "xycar", "machine_id": ""} | recorded,
    ]


@pytest.mark.parametrize(
    ("slack", "outcome"), [(3, "succeeded"), (-3, "failed")], ids=["fits", "cut"]
)
def test_cd_the_adapter_deadline_is_the_invocation_deadline_less_the_margin(
    tmp_path: Path, fake: _FakeCluster, slack: int, outcome: str
) -> None:
    settle = 5
    stage = _stage(
        tmp_path, work_limit_seconds=TEARDOWN_MARGIN_SECONDS + settle + slack
    )

    run = stage.run(
        serve("cd", partial(deploy, cluster=fake.cluster(settle_seconds=settle)))
    )

    assert run.response.execution_conclusion == "succeeded"
    assert run.evidence is not None
    assert run.evidence.domain_outcome == outcome
    if outcome == "failed":
        assert {item.status for item in run.evidence.placements} == {"failed"}
        assert {getattr(item, "detail", None) for item in run.evidence.placements} == {
            WORK_LIMIT_DETAIL
        }
        assert {
            getattr(item, "k8s_reason", None) for item in run.evidence.placements
        } == {"other"}
        assert f"short of the {settle} s settle window" in run.diagnostic
    assert fake.calls()[-1]["argv"][7] == "delete"


def test_cd_a_placement_gap_is_not_evaluated_without_calling_kubectl(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    stage = CdStage(tmp_path / "stage", str(uuid.uuid4()))
    stage.write(
        PLACED,
        [
            built("cd-waffle", {"amd64": AMD64}),
            built("cd-xycar", {"amd64": AMD64}),
        ],
        profile="waffle-xycar-amd64",
    )

    run = stage.run(serve("cd", partial(deploy, cluster=fake.cluster())))

    assert fake.calls() == []
    assert run.response.domain_outcome == "not_evaluated"
    assert run.evidence is not None
    assert run.evidence.manifest is None
    assert [
        (item.service_id, getattr(item, "reason", None))
        for item in run.evidence.placements
    ] == [("cd-waffle", "no-image-for-architecture"), ("cd-xycar", "blocked")]


def _gaps(run: CdRun) -> list[tuple[str, str | None]]:
    assert run.evidence is not None
    return [
        (item.service_id, getattr(item, "reason", None))
        for item in run.evidence.placements
    ]


def test_cd_a_mounted_device_kubeconfig_selects_the_device_cluster(
    tmp_path: Path, fake: _FakeCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    kubeconfig = tmp_path / "cd-device-kubeconfig"
    kubeconfig.write_text("apiVersion: v1\n")
    monkeypatch.setattr(_cd_adapter, "DEVICE", replace(DEVICE, kubeconfig=kubeconfig))

    run = _stage(tmp_path).run(_cd_adapter.main)

    assert fake.calls() == []
    assert run.evidence is not None
    assert run.evidence.cluster_kind == "device"
    assert "cluster_kind: device" in run.diagnostic.splitlines()
    assert _gaps(run) == [("cd-waffle", "blocked"), ("cd-xycar", "host-not-in-cluster")]


@pytest.mark.parametrize(
    ("written", "problem"),
    [
        (("", 0o600), "is empty"),
        (("\n  \n", 0o600), "is empty"),
        (("apiVersion: v1\n", 0o000), "is unreadable: PermissionError"),
    ],
    ids=["empty", "blank", "unreadable"],
)
def test_cd_an_unusable_device_kubeconfig_stops_before_any_deploy(
    tmp_path: Path,
    fake: _FakeCluster,
    monkeypatch: pytest.MonkeyPatch,
    written: tuple[str, int],
    problem: str,
) -> None:
    contents, mode = written
    kubeconfig = tmp_path / "cd-device-kubeconfig"
    kubeconfig.write_text(contents)
    kubeconfig.chmod(mode)
    monkeypatch.setattr(_cd_adapter, "DEVICE", replace(DEVICE, kubeconfig=kubeconfig))
    stage = CdStage(tmp_path / "stage", str(uuid.uuid4()))
    stage.write(
        ON_DEVICE,
        [built(service_id, {"arm64": ARM64}) for service_id in ON_DEVICE],
        profile="waffle-jetson-arm64",
    )

    run = stage.run(_cd_adapter.main)

    assert fake.calls() == []
    assert run.evidence is None
    assert run.response.execution_conclusion == "failed"
    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.device-kubeconfig-unusable"
    assert run.response.reason.summary == f"The device kubeconfig {problem}."


def test_cd_without_a_device_kubeconfig_the_virtual_cluster_is_used(
    tmp_path: Path, fake: _FakeCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    absent = replace(DEVICE, kubeconfig=tmp_path / "cd-device-kubeconfig")
    monkeypatch.setattr(_cd_adapter, "DEVICE", absent)
    stage = CdStage(tmp_path / "stage", str(uuid.uuid4()))
    stage.write(
        PLACED,
        [built(service_id, {"amd64": AMD64}) for service_id in PLACED],
        profile="waffle-xycar-amd64",
    )

    run = stage.run(_cd_adapter.main)

    assert fake.calls() == []
    assert run.evidence is not None
    assert run.evidence.cluster_kind == "virtual"
    assert "cluster_kind: virtual" in run.diagnostic.splitlines()
    assert _gaps(run) == [
        ("cd-waffle", "no-image-for-architecture"),
        ("cd-xycar", "blocked"),
    ]


def test_cd_hosts_without_a_ready_node_fail_execution_without_evidence(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.answer(nodes=_nodes(["xycar"]))
    stage = _stage(tmp_path)

    run = stage.run(
        serve("cd", partial(deploy, cluster=fake.cluster(node_wait_seconds=1)))
    )

    assert run.response.execution_conclusion == "failed"
    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.nodes-not-ready"
    assert run.evidence is None
    assert "no Ready node for every placed host" in run.diagnostic
    assert {call["argv"][7] for call in fake.calls()} == {"get"}


@pytest.mark.parametrize(
    ("stderr", "line"),
    [
        (
            (
                'E1213 06:30:00.000000 1 memcache.go:265] "Unhandled Error" '
                "err=\"couldn't get current server API group list: Get "
                '\\"https://k3s-xycar:6443/api?timeout=20s\\": dial tcp: lookup '
                'k3s-xycar on 10.89.0.1:53: no such host"\n'
                "Unable to connect to the server: dial tcp: lookup k3s-xycar on "
                "10.89.0.1:53: no such host"
            ),
            (
                "Unable to connect to the server: dial tcp: lookup k3s-xycar on "
                "<address>:53: no such host"
            ),
        ),
        (
            (
                "Unable to connect to the server: dial tcp 192.168.77.2:6443: "
                "connect: connection refused"
            ),
            (
                "Unable to connect to the server: dial tcp <address>:6443: "
                "connect: connection refused"
            ),
        ),
        (
            (
                'Get "https://k3s-xycar:6443/api/v1/nodes?labelSelector=sdi%2Fhost": '
                "tls: failed to verify certificate: x509: certificate is valid for "
                "k3s-orin, not k3s-xycar"
            ),
            (
                "Get <url> tls: failed to verify certificate: x509: certificate is "
                "valid for k3s-orin, not k3s-xycar"
            ),
        ),
        (
            "error: You must be logged in to the server (Unauthorized)",
            "error: You must be logged in to the server (Unauthorized)",
        ),
    ],
)
def test_cd_nodes_not_ready_names_the_last_kubectl_error_masked(
    tmp_path: Path, fake: _FakeCluster, stderr: str, line: str
) -> None:
    fake.refuse("get", stderr)
    stage = _stage(tmp_path)

    run = stage.run(
        serve("cd", partial(deploy, cluster=fake.cluster(node_wait_seconds=1)))
    )

    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.nodes-not-ready"
    assert run.response.reason.summary == (
        "The cluster had no Ready node for every placed host in time."
    )
    assert f"the last node read failed: {line}\n" in run.diagnostic
    assert "unrecorded" not in run.diagnostic
    assert VIRTUAL.server not in run.diagnostic


def test_cd_a_kubectl_failure_is_machinery_and_still_deletes_the_namespace(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.refuse("apply")
    stage = _stage(tmp_path)

    run = stage.run(serve("cd", partial(deploy, cluster=fake.cluster())))

    assert run.response.execution_conclusion == "failed"
    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.cluster-error"
    assert run.response.reason.summary == "kubectl failed against the cluster."
    assert run.evidence is None
    assert "error: the fake cluster refused" in run.diagnostic
    assert [call["argv"][7] for call in fake.calls()][-2:] == ["apply", "delete"]


def test_cd_a_pod_still_starting_at_the_deadline_fails_on_the_work_limit(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.answer(
        pods=_pods({"cd-waffle": "ErrImagePull", "cd-xycar": "ContainerCreating"})
    )
    stage = _stage(tmp_path, work_limit_seconds=TEARDOWN_MARGIN_SECONDS + 3)

    run = stage.run(
        serve("cd", partial(deploy, cluster=fake.cluster(settle_seconds=0)))
    )

    assert run.response.execution_conclusion == "succeeded"
    assert run.evidence is not None
    assert run.evidence.domain_outcome == "failed"
    assert [
        (
            item.service_id,
            item.status,
            getattr(item, "detail", None),
            getattr(item, "k8s_reason", None),
        )
        for item in run.evidence.placements
    ] == [
        ("cd-waffle", "failed", "ErrImagePull", "ErrImagePull"),
        ("cd-xycar", "failed", WORK_LIMIT_DETAIL, "other"),
    ]
    assert "the work limit ran out in the wait for Running pods: cd-xycar" in (
        run.diagnostic
    )
    assert fake.calls()[-1]["argv"][7] == "delete"


def test_cd_the_work_limit_cut_replaces_a_kubernetes_reason_with_other(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    pods = _pods({"cd-xycar": "ContainerCreating"})
    (restarted,) = pods["items"][1]["status"]["containerStatuses"]
    restarted["restartCount"] = 1
    fake.answer(pods=pods)
    stage = _stage(tmp_path, work_limit_seconds=TEARDOWN_MARGIN_SECONDS + 3)

    run = stage.run(
        serve("cd", partial(deploy, cluster=fake.cluster(settle_seconds=0)))
    )

    assert run.evidence is not None
    assert [
        (item.service_id, getattr(item, "detail", None), item.k8s_reason)
        for item in run.evidence.placements
        if isinstance(item, FailedPlacement)
    ] == [
        ("cd-waffle", WORK_LIMIT_DETAIL, "other"),
        ("cd-xycar", WORK_LIMIT_DETAIL, "other"),
    ]


@pytest.mark.parametrize(
    ("work_seconds", "round_trip"),
    [(work, trip) for trip in (0.5, 1.5, 4) for work in range(3, 11)],
)
def test_cd_a_poll_the_work_limit_cuts_off_fails_the_cd_with_evidence(
    tmp_path: Path, fake: _FakeCluster, work_seconds: int, round_trip: float
) -> None:
    fake.answer(pods=_pods({"cd-xycar": "ContainerCreating"}))
    fake.slow("pods", round_trip)
    stage = _stage(tmp_path, work_limit_seconds=TEARDOWN_MARGIN_SECONDS + work_seconds)

    run = stage.run(serve("cd", partial(deploy, cluster=fake.cluster())))

    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.failed", run.diagnostic
    assert run.evidence is not None
    assert [
        (item.service_id, getattr(item, "detail", None))
        for item in run.evidence.placements
    ] == [("cd-waffle", WORK_LIMIT_DETAIL), ("cd-xycar", WORK_LIMIT_DETAIL)]
    assert fake.calls()[-1]["argv"][7] == "delete"


def test_cd_a_poll_the_work_limit_cuts_off_keeps_the_last_observation(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.answer(
        pods=_pods({"cd-waffle": "ErrImagePull", "cd-xycar": "ContainerCreating"})
    )
    fake.slow("pods", 3, from_call=2)
    stage = _stage(tmp_path, work_limit_seconds=TEARDOWN_MARGIN_SECONDS + 4)

    run = stage.run(serve("cd", partial(deploy, cluster=fake.cluster())))

    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.failed", run.diagnostic
    assert run.evidence is not None
    assert [
        (item.service_id, getattr(item, "detail", None))
        for item in run.evidence.placements
    ] == [("cd-waffle", "ErrImagePull"), ("cd-xycar", WORK_LIMIT_DETAIL)]
    assert "kubectl get: its deadline passed before it answered" in run.diagnostic
    assert "the work limit ran out in the wait for Running pods: cd-xycar" in (
        run.diagnostic
    )
    assert "no pull lines: kubectl get: no time left to run it" in run.diagnostic
    assert [call["argv"][7] for call in fake.calls()] == [
        "get",
        "create",
        "apply",
        "get",
        "get",
        "get",
        "delete",
    ]


def test_cd_a_cluster_silent_past_the_call_cap_with_time_left_is_machinery(
    tmp_path: Path, fake: _FakeCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cd_adapter, "KUBECTL_TIMEOUT_SECONDS", 4)
    monkeypatch.setattr(_cd_adapter, "TEARDOWN_MARGIN_SECONDS", 12)
    fake.slow("pods", 13)
    stage = _stage(tmp_path, work_limit_seconds=12 + 30)

    started = time.monotonic()
    run = stage.run(serve("cd", partial(deploy, cluster=fake.cluster())))

    assert time.monotonic() - started < 2 * 4
    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.cluster-error"
    assert run.evidence is None
    assert "kubectl get did not answer within 4 s" in run.diagnostic
    assert [call["argv"][7] for call in fake.calls()] == [
        "get",
        "create",
        "apply",
        "get",
        "delete",
    ]


def test_cd_a_slow_cluster_cannot_carry_the_adapter_past_its_work_limit(
    tmp_path: Path, fake: _FakeCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cd_adapter, "KUBECTL_TIMEOUT_SECONDS", 4)
    monkeypatch.setattr(_cd_adapter, "TEARDOWN_MARGIN_SECONDS", 12)
    work_limit = 15
    fake.slow("pods", 13)
    fake.slow("delete", 13)
    stage = _stage(tmp_path, work_limit_seconds=work_limit)

    started = time.monotonic()
    run = stage.run(serve("cd", partial(deploy, cluster=fake.cluster())))

    assert time.monotonic() - started < work_limit
    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.cluster-error"
    assert run.evidence is None
    assert [call["argv"][7] for call in fake.calls()] == [
        "get",
        "create",
        "apply",
        "get",
        "get",
        "delete",
    ]
    assert "kubectl get: its deadline passed before it answered" in run.diagnostic
    assert "kubectl get did not answer within 4 s" in run.diagnostic
    assert "the namespace delete failed: kubectl delete did not answer within 4 s" in (
        run.diagnostic
    )
    assert "the work limit" not in run.diagnostic


def test_cd_a_cluster_silent_after_its_pods_ran_names_no_work_limit(
    tmp_path: Path, fake: _FakeCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cd_adapter, "KUBECTL_TIMEOUT_SECONDS", 4)
    monkeypatch.setattr(_cd_adapter, "TEARDOWN_MARGIN_SECONDS", 12)
    fake.slow("pods", 13, from_call=2)
    stage = _stage(tmp_path, work_limit_seconds=12 + 5)

    run = stage.run(serve("cd", partial(deploy, cluster=fake.cluster())))

    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.cluster-error"
    assert run.evidence is None
    assert "kubectl get did not answer within 4 s" in run.diagnostic
    assert "the work limit" not in run.diagnostic


def test_cd_the_minimum_work_limit_fits_the_longest_node_wait_and_two_calls() -> None:
    assert STAGES["cd"].grant.minimum_work_limit_seconds == (
        TEARDOWN_MARGIN_SECONDS
        + VIRTUAL.node_wait_seconds
        + 2 * KUBECTL_TIMEOUT_SECONDS
    )


def _pulled(service_id: str, message: str) -> dict[str, Any]:
    return {
        "involvedObject": {"kind": "Pod", "name": f"{service_id}-pod"},
        "reason": "Pulled",
        "message": message,
        "firstTimestamp": "2026-12-13T11:09:47Z",
    }


def test_cd_the_diagnostic_names_each_placements_pull(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.answer(
        events={
            "items": [
                _pulled(
                    "cd-waffle",
                    'Successfully pulled image "registry:5000/sdi/cd-waffle@'
                    f'{ARM64}" in 1m2.5s (1m2.5s including waiting).',
                ),
                _pulled(
                    "cd-xycar",
                    'Container image "registry:5000/sdi/cd-xycar@'
                    f'{AMD64}" already present on machine',
                ),
            ]
        }
    )
    stage = _stage(tmp_path)

    run = stage.run(
        serve("cd", partial(deploy, cluster=fake.cluster(settle_seconds=0)))
    )

    assert "cd-waffle: pulled in 1m2.5s\ncd-xycar: image already present\n" in (
        run.diagnostic
    )


@pytest.mark.parametrize(
    ("fail", "line"),
    [
        (
            methodcaller("refuse", "events"),
            "no pull lines: error: the fake cluster refused",
        ),
        (
            methodcaller("slow", "events", 13),
            "no pull lines: kubectl get did not answer within 4 s",
        ),
        (
            methodcaller("answer", events={"kind": "Status"}),
            "no pull lines: kubectl get events printed no event list",
        ),
    ],
    ids=["refused", "silent", "no-event-list"],
)
def test_cd_a_failed_events_read_is_no_cluster_error_and_keeps_the_teardown(
    tmp_path: Path,
    fake: _FakeCluster,
    monkeypatch: pytest.MonkeyPatch,
    fail: methodcaller,
    line: str,
) -> None:
    monkeypatch.setattr(_cd_adapter, "KUBECTL_TIMEOUT_SECONDS", 4)
    monkeypatch.setattr(_cd_adapter, "TEARDOWN_MARGIN_SECONDS", 12)
    fail(fake)
    stage = _stage(tmp_path, work_limit_seconds=12 + 10)

    run = stage.run(
        serve("cd", partial(deploy, cluster=fake.cluster(settle_seconds=0)))
    )

    assert run.response.execution_conclusion == "succeeded"
    assert run.evidence is not None
    assert run.evidence.domain_outcome == "succeeded"
    assert f"{line}\n" in run.diagnostic
    assert [call["argv"][7:9] for call in fake.calls()][-2:] == [
        ["get", "events"],
        ["delete", "namespace"],
    ]


ON_DEVICE = {"cd-waffle": "waffle", "cd-orin": "orin"}
MACHINE_IDS = {"burger": "c" * 32, "orin": "a" * 32, "waffle": "b" * 32}
INVENTORY = "".join(
    f'{host}-01:\n  host: {host}\n  machine_id: "{machine_id}"\n'
    for host, machine_id in MACHINE_IDS.items()
)


def _device_nodes(**reported: dict[str, Any]) -> dict[str, Any]:
    """Answer with the recorded nodes as arm64 units, changed as `reported` says."""
    nodes = copy.deepcopy(_nodes(DEVICE.hosts))
    for item in nodes["items"]:
        name = item["metadata"]["name"]
        item["status"]["nodeInfo"] |= {
            "machineID": MACHINE_IDS[name],
            "architecture": "arm64",
        }
        change = reported.get(name, {})
        item["metadata"]["labels"] |= change.get("labels", {})
        item["status"]["nodeInfo"] |= change.get("nodeInfo", {})
    return nodes


def _device_run(
    tmp_path: Path, fake: _FakeCluster, inventory: str | None = INVENTORY
) -> CdRun:
    path = tmp_path / "cd-device-inventory"
    if inventory is not None:
        path.write_text(inventory)
    cluster = replace(
        DEVICE,
        kubeconfig=fake.root / "kubeconfig.yaml",
        inventory=path,
        settle_seconds=0,
    )
    stage = CdStage(tmp_path / "stage", str(uuid.uuid4()))
    stage.write(
        ON_DEVICE,
        [built(service_id, {"arm64": ARM64}) for service_id in ON_DEVICE],
        profile="waffle-jetson-arm64",
    )
    return stage.run(serve("cd", partial(deploy, cluster=cluster)))


def _refused_before_the_namespace(run: CdRun, fake: _FakeCluster) -> str:
    assert run.response.execution_conclusion == "failed"
    assert run.response.reason is not None
    assert run.response.reason.code == "sdi.cd.node-identity-mismatch"
    assert run.evidence is None
    assert "create" not in [call["argv"][7] for call in fake.calls()]
    return run.diagnostic


def test_cd_a_device_run_names_the_unit_behind_each_placed_host(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.answer(
        nodes=_device_nodes(),
        pods={
            "items": [
                {
                    "metadata": {
                        "name": f"{service_id}-pod",
                        "labels": {"sdi/service": service_id},
                    },
                    "spec": {"nodeName": host},
                    "status": {
                        "phase": "Running",
                        "containerStatuses": [
                            {
                                "imageID": f"registry:5000/sdi/{service_id}@{ARM64}",
                                "restartCount": 0,
                                "state": {"running": {}},
                                "lastState": {},
                            }
                        ],
                    },
                }
                for service_id, host in ON_DEVICE.items()
            ]
        },
    )

    run = _device_run(tmp_path, fake)

    assert run.evidence is not None
    assert run.evidence.domain_outcome == "succeeded"
    assert run.evidence.cluster_kind == "device"
    assert [
        (item.host, item.unit, item.machine_id) for item in run.evidence.nodes or []
    ] == [("orin", "orin-01", "a" * 32), ("waffle", "waffle-01", "b" * 32)]
    digest = hashlib.sha256(INVENTORY.encode()).hexdigest()
    assert f"inventory_sha256: {digest}" in run.diagnostic.splitlines()


def test_cd_a_device_node_missing_from_the_inventory_stops_before_deploying(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.answer(nodes=_device_nodes(waffle={"nodeInfo": {"machineID": "d" * 32}}))

    run = _device_run(tmp_path, fake)

    assert (
        f"node waffle reported machine ID {'d' * 32}, which no unit in the device "
        "inventory has\n"
    ) in _refused_before_the_namespace(run, fake)


def test_cd_a_device_node_on_another_units_machine_id_stops_before_deploying(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    inventory = INVENTORY.replace("host: waffle", "host: xycar")
    fake.answer(nodes=_device_nodes())

    run = _device_run(tmp_path, fake, inventory)

    assert (
        f"node waffle reported machine ID {'b' * 32}, which the device inventory "
        "gives unit waffle-01 on host xycar\n"
    ) in _refused_before_the_namespace(run, fake)


def test_cd_a_device_node_of_another_architecture_stops_before_deploying(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.answer(nodes=_device_nodes(orin={"nodeInfo": {"architecture": "amd64"}}))

    run = _device_run(tmp_path, fake)

    assert (
        "node orin reported architecture 'amd64', but the profile host orin is arm64\n"
    ) in _refused_before_the_namespace(run, fake)


def test_cd_two_device_nodes_sharing_a_machine_id_stop_before_deploying(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.answer(nodes=_device_nodes(burger={"nodeInfo": {"machineID": "b" * 32}}))

    run = _device_run(tmp_path, fake)

    assert (
        f"node waffle shares machine ID {'b' * 32} with node burger\n"
    ) in _refused_before_the_namespace(run, fake)


def test_cd_two_device_nodes_sharing_a_host_label_stop_before_deploying(
    tmp_path: Path, fake: _FakeCluster
) -> None:
    fake.answer(nodes=_device_nodes(burger={"labels": {"sdi/host": "orin"}}))

    run = _device_run(tmp_path, fake)

    assert (
        "nodes burger, orin share the sdi/host label orin\n"
    ) in _refused_before_the_namespace(run, fake)


@pytest.mark.parametrize(
    "machine_id", ["uninitialized", "A" * 32, ""], ids=["literal", "upper", "empty"]
)
def test_cd_a_device_machine_id_the_contract_rejects_is_a_mismatch_not_a_crash(
    tmp_path: Path, fake: _FakeCluster, machine_id: str
) -> None:
    fake.answer(nodes=_device_nodes(orin={"nodeInfo": {"machineID": machine_id}}))

    run = _device_run(tmp_path, fake)

    assert (
        f"node orin reported machine ID {machine_id!r}, not 32 lowercase hex "
        "characters\n"
    ) in _refused_before_the_namespace(run, fake)


@pytest.mark.parametrize(
    ("inventory", "line"),
    [
        (None, "the device inventory is not mounted"),
        (
            INVENTORY.replace("c" * 32, "a" * 32),
            (
                "the device inventory gives units burger-01, orin-01 the same "
                f"machine_id {'a' * 32}"
            ),
        ),
    ],
    ids=["absent", "duplicate-machine-id"],
)
def test_cd_a_device_run_without_a_usable_inventory_stops_before_deploying(
    tmp_path: Path, fake: _FakeCluster, inventory: str | None, line: str
) -> None:
    fake.answer(nodes=_device_nodes())

    run = _device_run(tmp_path, fake, inventory)

    assert f"{line}\n" in _refused_before_the_namespace(run, fake)
