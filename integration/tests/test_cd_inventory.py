"""The hand-filled device inventory the CD adapter checks a device cluster against."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from sdi_pipeline_integration._cd_deployment import DEVICE
from sdi_pipeline_integration._cd_inventory import InventoryError, load_inventory

EXAMPLE = (
    Path(__file__).parents[2]
    / "deployment/jenkins/config/device-inventory.example.yaml"
)


def test_the_example_inventory_is_one_the_loader_accepts() -> None:
    inventory = load_inventory(EXAMPLE)

    assert inventory.sha256 == hashlib.sha256(EXAMPLE.read_bytes()).hexdigest()
    assert {unit.host for unit in inventory.units.values()} == DEVICE.hosts


def _unit(name: str, host: str, machine_id: str) -> str:
    return f"{name}:\n  host: {host}\n  machine_id: {machine_id}\n"


A, B = f'"{"a" * 32}"', f'"{"b" * 32}"'


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            _unit("orin-01", "orin", A) + _unit("pi-01", "waffle", A),
            f"units orin-01, pi-01 the same machine_id {'a' * 32}",
        ),
        (
            _unit("pi-01", "waffle", A) + _unit("pi-02", "waffle", B),
            "the device inventory gives units pi-01, pi-02 the same host waffle",
        ),
        (
            _unit("pi-01", "waffle", "1" * 32),
            "pi-01.machine_id: Input should be a valid string",
        ),
        (
            _unit("pi-01", "waffle", f'"{"A" * 32}"'),
            "pi-01.machine_id: String should match pattern",
        ),
        (
            _unit("pi-01", "waffle", A) + "  serial: x\n",
            "pi-01.serial: Extra inputs are not permitted",
        ),
    ],
    ids=[
        "duplicate-machine-id",
        "duplicate-host",
        "unquoted-machine-id",
        "uppercase-machine-id",
        "unknown-field",
    ],
)
def test_the_loader_rejects_an_inventory_that_names_no_single_machine(
    tmp_path: Path, text: str, message: str
) -> None:
    path = tmp_path / "device-inventory.yaml"
    path.write_text(text)

    with pytest.raises(InventoryError, match=message) as caught:
        load_inventory(path)

    assert "http" not in str(caught.value)
