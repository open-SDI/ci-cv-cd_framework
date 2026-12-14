"""The device inventory, and the check that a placed host's node is a unit in it."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated

from pydantic import Field, StringConstraints, TypeAdapter, ValidationError

from ._contracts import ContractModel, Slug
from ._yaml_input import InputError, parse_yaml

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

MACHINE_ID = re.compile(r"[0-9a-f]{32}")


class DeviceUnit(ContractModel):
    """One physical unit: the host it serves as, and its /etc/machine-id."""

    host: Slug
    machine_id: Annotated[
        str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{32}$")
    ]


_UNITS: TypeAdapter[dict[str, DeviceUnit]] = TypeAdapter(
    Annotated[dict[Slug, DeviceUnit], Field(min_length=1)]
)


class InventoryError(ValueError):
    pass


@dataclass(frozen=True)
class Inventory:
    sha256: str
    units: Mapping[str, DeviceUnit]


def load_inventory(path: Path) -> Inventory:
    """Read the hand-filled inventory, refusing one that names a machine twice."""
    raw = path.read_bytes()
    try:
        units = _UNITS.validate_python(
            parse_yaml(raw, "the device inventory"), strict=True
        )
    except InputError as error:
        raise InventoryError(str(error)) from error
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
            for item in error.errors(include_url=False)
        )
        msg = f"the device inventory is invalid: {problems}"
        raise InventoryError(msg) from error
    for field in ("machine_id", "host"):
        named: dict[str, list[str]] = {}
        for name, unit in units.items():
            named.setdefault(getattr(unit, field), []).append(name)
        for value, names in named.items():
            if len(names) > 1:
                msg = (
                    f"the device inventory gives units {', '.join(names)} "
                    f"the same {field} {value}"
                )
                raise InventoryError(msg)
    return Inventory(hashlib.sha256(raw).hexdigest(), units)


@dataclass(frozen=True)
class Reported:
    """What one node of the device cluster's node read reported about itself."""

    name: str
    label: str
    machine_id: str
    architecture: str


@dataclass(frozen=True)
class Mismatch:
    """Why a placed host's node is not a unit we recognise, one line per cause."""

    lines: tuple[str, ...]


def recognise(
    reported: Sequence[Reported], placed: Mapping[str, str], inventory: Inventory
) -> dict[str, str] | Mismatch:
    """Name the unit behind each placed host, given each host's profile architecture.

    Every node of the read counts toward a shared machine ID or label, since a
    cloned SD card or a mislabelled node anywhere makes a placed host ambiguous.
    """
    units = {unit.machine_id: (name, unit) for name, unit in inventory.units.items()}
    machine_ids = Counter(item.machine_id for item in reported)
    labels = Counter(item.label for item in reported)
    by_name = {item.name: item for item in reported}
    named: dict[str, str] = {}
    lines: list[str] = []
    for host, architecture in sorted(placed.items()):
        node = by_name[host]
        match units.get(node.machine_id):
            case (name, unit) if unit.host == host:
                named[host] = name
            case (name, unit):
                lines.append(
                    f"node {host} reported machine ID {node.machine_id}, which the "
                    f"device inventory gives unit {name} on host {unit.host}"
                )
            case None if MACHINE_ID.fullmatch(node.machine_id) is None:
                lines.append(
                    f"node {host} reported machine ID {node.machine_id[:64]!r}, "
                    "not 32 lowercase hex characters"
                )
            case None:
                lines.append(
                    f"node {host} reported machine ID {node.machine_id}, "
                    "which no unit in the device inventory has"
                )
        if node.architecture != architecture:
            lines.append(
                f"node {host} reported architecture {node.architecture[:64]!r}, "
                f"but the profile host {host} is {architecture}"
            )
        if node.machine_id and machine_ids[node.machine_id] > 1:
            others = sorted(
                item.name
                for item in reported
                if item.machine_id == node.machine_id and item.name != host
            )
            lines.append(
                f"node {host} shares machine ID {node.machine_id[:64]} with node "
                + ", ".join(others)
            )
        if labels[host] > 1:
            labelled = sorted(item.name for item in reported if item.label == host)
            lines.append(f"nodes {', '.join(labelled)} share the sdi/host label {host}")
    return Mismatch(tuple(lines)) if lines else named
