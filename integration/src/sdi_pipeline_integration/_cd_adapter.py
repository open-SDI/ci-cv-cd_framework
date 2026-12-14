from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from ._adapter_kit import SUCCEEDED, Outcome, Verdict, serve
from ._cd_deployment import (
    DEVICE,
    HOST_LABEL,
    SERVICE_LABEL,
    VIRTUAL,
    CdInputs,
    Evaluated,
    Gap,
    deployment_result,
    judge,
    manifest_yaml,
    pin,
    render,
)
from ._cd_inventory import (
    InventoryError,
    Mismatch,
    Reported,
    load_inventory,
    recognise,
)
from ._contracts import TargetExecutionProfile
from ._domain_contracts import (
    CompositionBlueprint,
    DeployedPlacement,
    DeploymentSchema,
    FailedPlacement,
    ImageBuildResult,
    NodeIdentity,
    SourceInputDigest,
    UndeployedPlacement,
)
from ._image_build_redaction import failure_text
from ._json_input import canonical_json, parse_json
from ._yaml_input import parse_yaml, validate_contract

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ._adapter_kit import Diagnostic, Invocation, Succeeded
    from ._cd_deployment import Cluster, Manifest, Pin
    from ._domain_contracts import DeploymentResult, PlacementRecord

KUBECTL_TIMEOUT_SECONDS = 20
EVIDENCE_SECONDS = 20
TEARDOWN_MARGIN_SECONDS = 2 * KUBECTL_TIMEOUT_SECONDS + EVIDENCE_SECONDS
POLL_SECONDS = 2
STARTING = frozenset({"", "ContainerCreating", "PodInitializing"})
WORK_LIMIT_DETAIL = "the work limit ran out before the settle window ended"
PULLED = re.compile(r'Successfully pulled image "[^"]*" in (\S+)')
PRESENT = 'Container image "'
UNDATED = datetime.max.replace(tzinfo=UTC)

NODES_NOT_READY = Outcome(
    "nodes-not-ready",
    "failed",
    "not_evaluated",
    "dependency",
    "The cluster had no Ready node for every placed host in time.",
)
NODE_IDENTITY_MISMATCH = Outcome(
    "node-identity-mismatch",
    "failed",
    "not_evaluated",
    "dependency",
    "A node selected to host a service is not a unit the device inventory names.",
)
CLUSTER_ERROR = Outcome(
    "cluster-error",
    "failed",
    "not_evaluated",
    "dependency",
    "kubectl failed against the cluster.",
)


class KubectlError(Exception):
    pass


class OutOfTimeError(KubectlError):
    pass


@dataclass(frozen=True)
class Kubectl:
    binary: str
    cluster: Cluster
    scratch: Path
    deadline: float

    def __call__(self, *arguments: str, stdin: bytes = b"") -> bytes:
        command = f"kubectl {arguments[0]}"
        left = self.deadline - time.monotonic()
        if left <= 0:
            msg = f"{command}: no time left to run it"
            raise OutOfTimeError(msg)
        argv = [
            self.binary,
            "--kubeconfig",
            str(self.cluster.kubeconfig),
            "--server",
            self.cluster.server,
            "--cache-dir",
            str(self.scratch / "cache"),
            f"--request-timeout={KUBECTL_TIMEOUT_SECONDS}s",
            *arguments,
        ]
        try:
            completed = subprocess.run(  # noqa: S603
                argv,
                input=stdin,
                capture_output=True,
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
                    "HOME": str(self.scratch),
                },
                timeout=min(KUBECTL_TIMEOUT_SECONDS, left),
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            if left < KUBECTL_TIMEOUT_SECONDS:
                msg = f"{command}: its deadline passed before it answered"
                raise OutOfTimeError(msg) from error
            msg = f"{command} did not answer within {KUBECTL_TIMEOUT_SECONDS} s"
            raise KubectlError(msg) from error
        except OSError as error:
            msg = f"{command}: {type(error).__name__}"
            raise KubectlError(msg) from error
        if completed.returncode != 0:
            lines = completed.stderr.decode("utf-8", errors="replace").splitlines()
            fallback = f"{command} exited {completed.returncode}"
            text = failure_text(lines[-1] if lines else "", fallback=fallback)
            raise KubectlError(text)
        return completed.stdout


class _Kubernetes(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, frozen=True)


class _Metadata(_Kubernetes):
    name: str = ""
    labels: dict[str, str] = {}


class _Condition(_Kubernetes):
    type: str
    status: str
    reason: str = ""


class _Waiting(_Kubernetes):
    reason: str = ""


class _State(_Kubernetes):
    waiting: _Waiting | None = None


class _ContainerStatus(_Kubernetes):
    state: _State = _State()


class _Status(_Kubernetes):
    phase: str = ""
    conditions: list[_Condition] = []
    container_statuses: list[_ContainerStatus] = []


class _Object(_Kubernetes):
    metadata: _Metadata
    status: _Status = _Status()


class _List(_Kubernetes):
    items: list[_Object]


class _NodeInfo(BaseModel):
    """Kubernetes spells these IDs in capitals, which to_camel would miss."""

    model_config = ConfigDict(frozen=True)

    machine_id: str = Field(alias="machineID")
    os_image: str = Field(alias="osImage")
    kernel_version: str = Field(alias="kernelVersion")
    architecture: str
    kubelet_version: str = Field(alias="kubeletVersion")


class _NodeStatus(_Kubernetes):
    conditions: list[_Condition] = []
    node_info: _NodeInfo


class _Node(_Kubernetes):
    metadata: _Metadata
    status: _NodeStatus


class _Nodes(_Kubernetes):
    items: list[_Node]


class _InvolvedObject(_Kubernetes):
    kind: str = ""
    name: str = ""


class _Event(_Kubernetes):
    involved_object: _InvolvedObject
    reason: str = ""
    message: str = ""
    first_timestamp: datetime | None = None
    event_time: datetime | None = None


class _Events(_Kubernetes):
    items: list[_Event]


def deploy(invocation: Invocation, *, cluster: Cluster) -> Verdict:
    diagnostic = invocation.diagnostic
    diagnostic.fact("cluster_kind", cluster.kind)
    inputs = _read(invocation)
    pins = pin(inputs, cluster)
    if isinstance(pins, Gap):
        return _verdict(diagnostic, deployment_result(inputs, cluster, pins.placements))
    manifest = _as_published(render(pins))
    deadline = invocation.deadline_monotonic - TEARDOWN_MARGIN_SECONDS
    namespace = f"sdi-{invocation.request.correlation.execution_id}"
    diagnostic.fact("namespace", namespace)
    binary = shutil.which("kubectl", path=os.environ.get("PATH"))
    if binary is None:
        diagnostic.line("kubectl is not on PATH")
        return Verdict(CLUSTER_ERROR)
    with tempfile.TemporaryDirectory(prefix="sdi-cd-") as scratch:
        kubectl = Kubectl(binary, cluster, Path(scratch), deadline)
        ending = replace(kubectl, deadline=invocation.deadline_monotonic)
        nodes = _placed_nodes(kubectl, cluster, inputs, pins, diagnostic)
        if isinstance(nodes, Outcome):
            return Verdict(nodes)
        try:
            kubectl("create", "namespace", namespace)
            kubectl("apply", "-n", namespace, "-f", "-", stdin=manifest_yaml(manifest))
            starting = _still_starting(kubectl, namespace, pins, diagnostic)
            left = deadline - time.monotonic()
            held = not starting and left >= cluster.settle_seconds
            if held:
                time.sleep(cluster.settle_seconds)
                diagnostic.line(f"settled for {cluster.settle_seconds:g} s")
            pods = ending("get", "pods", "-n", namespace, "-o", "json")
            records = judge(pins, pods)
            _report_pulls(kubectl, namespace, pins, pods, diagnostic)
            if starting:
                diagnostic.line(
                    "the work limit ran out in the wait for Running pods: "
                    + ", ".join(sorted(starting))
                )
            elif not held:
                diagnostic.line(
                    f"the work limit left {left:.0f} s, short of the "
                    f"{cluster.settle_seconds:g} s settle window"
                )
        except KubectlError as error:
            diagnostic.line(str(error))
            return Verdict(CLUSTER_ERROR)
        finally:
            _delete(ending, namespace, diagnostic)
    if not held:
        records = tuple(_cut(item, starting) for item in records)
    evaluated = Evaluated(manifest, nodes)
    return _verdict(diagnostic, deployment_result(inputs, cluster, records, evaluated))


def _as_published(manifest: Manifest) -> Manifest:
    """Sort keys as the canonical-JSON evidence will, so its YAML equals the applied."""
    return cast("Manifest", json.loads(canonical_json(manifest)))


def _read(invocation: Invocation) -> CdInputs:
    paths = {item.slot: item.path for item in invocation.request.inputs}
    contents = invocation.inputs

    def document[ModelT: BaseModel](model: type[ModelT], slot: str) -> ModelT:
        content = contents[slot]
        return validate_contract(
            model, parse_json(content, paths[slot], max_bytes=len(content)), paths[slot]
        )

    return CdInputs(
        validate_contract(
            TargetExecutionProfile,
            parse_yaml(contents["target_profile"], paths["target_profile"]),
            paths["target_profile"],
        ),
        document(CompositionBlueprint, "composition_blueprint"),
        document(DeploymentSchema, "deployment_schema"),
        document(ImageBuildResult, "image_build_result"),
        tuple(
            SourceInputDigest(slot=item.slot, sha256=item.sha256)
            for item in invocation.request.inputs
        ),
    )


def _placed_nodes(
    kubectl: Kubectl,
    cluster: Cluster,
    inputs: CdInputs,
    pins: Sequence[Pin],
    diagnostic: Diagnostic,
) -> list[NodeIdentity] | Outcome:
    """Wait for each placed host's node, then name the machine behind it."""
    waited = time.monotonic()
    until = min(kubectl.deadline, waited + cluster.node_wait_seconds)
    hosts = {item.host for item in pins}
    read = _ready_nodes(replace(kubectl, deadline=until), hosts, diagnostic)
    if read is None:
        diagnostic.line(
            f"no Ready node for every placed host after "
            f"{round(time.monotonic() - waited)} s"
        )
        return NODES_NOT_READY
    diagnostic.line(f"nodes Ready after {round(time.monotonic() - waited)} s")
    nodes = _identities(read, hosts, inputs, cluster, diagnostic)
    if isinstance(nodes, Mismatch):
        for line in nodes.lines:
            diagnostic.line(line)
        return NODE_IDENTITY_MISMATCH
    return nodes


def _ready_nodes(
    kubectl: Kubectl, hosts: set[str], diagnostic: Diagnostic
) -> list[_Node] | None:
    """Wait for a Ready node named after every host; a silent cluster has none yet.

    The one read that proves readiness also carries each node's identity. It
    returns every labelled node, since keying them by name would hide two
    nodes that share a label.
    """
    while True:
        error = ""
        try:
            nodes = _Nodes.model_validate_json(
                kubectl("get", "nodes", "-l", HOST_LABEL, "-o", "json")
            ).items
        except KubectlError as caught:
            nodes, error = [], str(caught)
        except ValidationError:
            nodes, error = [], "kubectl get nodes printed no node list"
        ready = {
            node.metadata.name: node
            for node in nodes
            if HOST_LABEL in node.metadata.labels
            and any(
                item.type == "Ready" and item.status == "True"
                for item in node.status.conditions
            )
        }
        if hosts <= ready.keys():
            return nodes
        if time.monotonic() + POLL_SECONDS > kubectl.deadline:
            if error:
                diagnostic.line(f"the last node read failed: {error}")
            return None
        time.sleep(POLL_SECONDS)


def _identities(
    read: Sequence[_Node],
    hosts: set[str],
    inputs: CdInputs,
    cluster: Cluster,
    diagnostic: Diagnostic,
) -> list[NodeIdentity] | Mismatch:
    """Name each placed host's node, checked against the inventory when there is one.

    The check reads the raw machine ID, so a kubelet whose ID the contract
    rejects is a mismatch rather than a crash.
    """
    by_name = {node.metadata.name: node for node in read}
    units: dict[str, str] = {}
    if cluster.inventory is not None:
        try:
            inventory = load_inventory(cluster.inventory)
        except FileNotFoundError:
            return Mismatch(("the device inventory is not mounted",))
        except OSError as error:
            return Mismatch((f"the device inventory: {type(error).__name__}",))
        except InventoryError as error:
            return Mismatch((str(error),))
        diagnostic.fact("inventory_sha256", inventory.sha256)
        architectures = {
            host: inputs.profile.hosts[host].architecture for host in hosts
        }
        named = recognise(
            [
                Reported(
                    node.metadata.name,
                    node.metadata.labels.get(HOST_LABEL, ""),
                    node.status.node_info.machine_id,
                    node.status.node_info.architecture,
                )
                for node in read
            ],
            architectures,
            inventory,
        )
        if isinstance(named, Mismatch):
            return named
        units = named
    return [_identity(by_name[host], units.get(host)) for host in sorted(hosts)]


def _identity(node: _Node, unit: str | None) -> NodeIdentity:
    info = node.status.node_info
    return NodeIdentity.model_validate(
        {
            "host": node.metadata.name,
            "machine_id": info.machine_id,
            "os_image": info.os_image,
            "kernel_version": info.kernel_version,
            "architecture": info.architecture,
            "kubelet_version": info.kubelet_version,
        }
        | ({} if unit is None else {"unit": unit})
    )


def _still_starting(
    kubectl: Kubectl, namespace: str, pins: Sequence[Pin], diagnostic: Diagnostic
) -> frozenset[str]:
    started = time.monotonic()
    running: set[str] = set()
    services = frozenset(item.service_id for item in pins)
    starting = services
    while True:
        try:
            pods = _List.model_validate_json(
                kubectl("get", "pods", "-n", namespace, "-o", "json")
            ).items
        except OutOfTimeError as error:
            diagnostic.line(str(error))
            return starting
        for pod in pods:
            service = pod.metadata.labels.get(SERVICE_LABEL, "")
            if pod.status.phase == "Running" and service not in running:
                running.add(service)
                elapsed = round(time.monotonic() - started)
                diagnostic.line(f"{service}: Running after {elapsed} s")
        present = {pod.metadata.labels.get(SERVICE_LABEL, "") for pod in pods}
        starting = (services - present) | {
            pod.metadata.labels.get(SERVICE_LABEL, "")
            for pod in pods
            if not _settled(pod)
        }
        if not starting or time.monotonic() + POLL_SECONDS > kubectl.deadline:
            return starting
        time.sleep(POLL_SECONDS)


def _settled(pod: _Object) -> bool:
    status = pod.status
    if status.phase in {"Running", "Succeeded", "Failed"}:
        return True
    if any(
        item.type == "PodScheduled" and item.reason == "Unschedulable"
        for item in status.conditions
    ):
        return True
    return any(
        item.state.waiting is not None and item.state.waiting.reason not in STARTING
        for item in status.container_statuses
    )


def _report_pulls(
    kubectl: Kubectl,
    namespace: str,
    pins: Sequence[Pin],
    pods: bytes,
    diagnostic: Diagnostic,
) -> None:
    """Read the events within the pre-margin deadline, so teardown keeps its time."""
    services = [item.service_id for item in pins]
    try:
        lines = pull_lines(
            services, pods, kubectl("get", "events", "-n", namespace, "-o", "json")
        )
    except KubectlError as error:
        diagnostic.line(f"no pull lines: {error}")
        return
    except ValidationError:
        diagnostic.line("no pull lines: kubectl get events printed no event list")
        return
    for line in lines:
        diagnostic.line(line)


def pull_lines(services: Sequence[str], pods: bytes, events: bytes) -> list[str]:
    """Describe each service's first image pull from its pods' Pulled events."""
    pod_service = {
        pod.metadata.name: pod.metadata.labels.get(SERVICE_LABEL, "")
        for pod in _List.model_validate_json(pods).items
    }
    first: dict[str, _Event] = {}
    for event in _Events.model_validate_json(events).items:
        service = pod_service.get(event.involved_object.name)
        if (
            service is None
            or event.involved_object.kind != "Pod"
            or event.reason != "Pulled"
            or not (PULLED.match(event.message) or event.message.startswith(PRESENT))
        ):
            continue
        earlier = first.get(service)
        if earlier is None or _when(event) < _when(earlier):
            first[service] = event
    return [f"{service}: {_pull(first.get(service))}" for service in services]


def _when(event: _Event) -> datetime:
    """Kubelet dates an event by firstTimestamp; events.k8s.io dates it by eventTime."""
    return event.first_timestamp or event.event_time or UNDATED


def _pull(event: _Event | None) -> str:
    if event is None:
        return "no pull event recorded"
    pulled = PULLED.match(event.message)
    return f"pulled in {pulled[1]}" if pulled else "image already present"


def _delete(kubectl: Kubectl, namespace: str, diagnostic: Diagnostic) -> None:
    try:
        kubectl("delete", "namespace", namespace, "--wait=false", "--ignore-not-found")
    except KubectlError as error:
        diagnostic.line(f"the namespace delete failed: {error}")


def _cut(
    record: DeployedPlacement | FailedPlacement, starting: frozenset[str]
) -> FailedPlacement:
    if isinstance(record, FailedPlacement) and record.service_id not in starting:
        return record
    return FailedPlacement.model_validate(
        record.model_dump(mode="json", exclude_none=True)
        | {"status": "failed", "detail": WORK_LIMIT_DETAIL, "k8s_reason": "other"}
    )


def _verdict(diagnostic: Diagnostic, result: DeploymentResult) -> Verdict:
    for item in result.placements:
        diagnostic.line(f"{item.service_id}: {_describe(item)}")
    return Verdict(_outcome(result), {"deployment_result": result})


def _describe(record: PlacementRecord) -> str:
    match record:
        case DeployedPlacement():
            return f"deployed on {record.node} as {record.image_id}"
        case FailedPlacement():
            return f"failed: {record.detail}"
        case UndeployedPlacement():
            return f"not evaluated: {record.reason}"


def _outcome(result: DeploymentResult) -> Outcome | Succeeded:
    match result.domain_outcome:
        case "succeeded":
            return SUCCEEDED
        case "failed":
            failed = next(
                item for item in result.placements if isinstance(item, FailedPlacement)
            )
            summary = f"{failed.service_id} failed: {failed.detail}."
            return Outcome("failed", "succeeded", "failed", "domain", summary)
        case "not_evaluated":
            gap = next(
                item
                for item in result.placements
                if isinstance(item, UndeployedPlacement) and item.reason != "blocked"
            )
            summary = f"{gap.service_id} is not evaluated: {gap.reason}."
            return Outcome(
                "not-evaluated", "succeeded", "not_evaluated", "dependency", summary
            )


def chosen_cluster() -> Cluster | Outcome:
    if not DEVICE.kubeconfig.is_file():
        return VIRTUAL
    try:
        content = DEVICE.kubeconfig.read_bytes()
    except OSError as error:
        return _unusable_device_kubeconfig(f"is unreadable: {type(error).__name__}")
    if not content.strip():
        return _unusable_device_kubeconfig("is empty")
    return DEVICE


def _unusable_device_kubeconfig(problem: str) -> Outcome:
    return Outcome(
        "device-kubeconfig-unusable",
        "failed",
        "not_evaluated",
        "dependency",
        f"The device kubeconfig {problem}.",
    )


def _deploy_on_chosen_cluster(invocation: Invocation) -> Verdict:
    cluster = chosen_cluster()
    if isinstance(cluster, Outcome):
        return Verdict(cluster)
    return deploy(invocation, cluster=cluster)


main = serve("cd", _deploy_on_chosen_cluster)
