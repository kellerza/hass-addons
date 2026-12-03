"""Tests for control-group discovery loading."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from ha_addon.ha_api.types import HAEntity, HAState
from ha_addon_desired_state.options_discover import (
    ControlGroupOptions,
    discover_control_groups,
    groups_digest,
)


@dataclass
class FakeRest:
    """Fake Home Assistant REST client for discovery tests."""

    states: list[HAState] = field(default_factory=list)

    async def get_states(self) -> list[HAState]:
        """Return preconfigured entity states."""
        return self.states

    async def get_config_entry_template(self, config_entry_id: str) -> str:
        """Return a placeholder template."""
        return "template"


@dataclass
class FakeWs:
    """Fake Home Assistant websocket client for discovery tests."""

    registry: list[HAEntity] = field(default_factory=list)

    async def get_entity_registry(self) -> list[HAEntity]:
        """Return preconfigured entity registry entries."""
        return self.registry


@dataclass
class FakeApi:
    """Minimal API stub for discover_control_groups tests."""

    rest: FakeRest
    ws: FakeWs

    async def connect_rest_ws(self) -> None:
        """No-op connect."""


@pytest.mark.asyncio
async def test_discovery_skips_disabled_helper_without_state() -> None:
    """Tagged registry entry without a state machine entry must not crash."""
    api = FakeApi(
        rest=FakeRest(states=[]),
        ws=FakeWs(
            registry=[
                HAEntity(
                    entity_id="sensor.test_light_state",
                    platform="template",
                    area_id="",
                    labels=["control_group"],
                    disabled_by="user",
                )
            ]
        ),
    )

    found = await discover_control_groups(api)  # type: ignore[arg-type]

    assert found.groups == []
    assert found.uncontrolled_helpers == []


@pytest.mark.asyncio
async def test_discovery_accepts_desired_state_label() -> None:
    """Helpers labelled desired_state are discovered like control_group."""
    api = FakeApi(
        rest=FakeRest(
            states=[
                HAState(
                    entity_id="sensor.porch_light_state",
                    state="off",
                    attributes={"friendly_name": "Porch"},
                ),
                HAState(entity_id="light.porch_light", state="off"),
            ]
        ),
        ws=FakeWs(
            registry=[
                HAEntity(
                    entity_id="sensor.porch_light_state",
                    platform="template",
                    area_id="",
                    labels=["desired_state"],
                    config_entry_id="entry-1",
                )
            ]
        ),
    )

    found = await discover_control_groups(api)  # type: ignore[arg-type]

    assert len(found.groups) == 1
    assert found.groups[0].id == "porch_light_state"
    assert found.groups[0].entities == ["light.porch_light"]
    assert found.uncontrolled_helpers == []


@pytest.mark.asyncio
async def test_discovery_lists_uncontrolled_helper_without_targets() -> None:
    """Tagged helper with no matching light/switch is reported as uncontrolled."""
    api = FakeApi(
        rest=FakeRest(
            states=[
                HAState(entity_id="sensor.orphan_state", state="on"),
            ]
        ),
        ws=FakeWs(
            registry=[
                HAEntity(
                    entity_id="sensor.orphan_state",
                    platform="template",
                    area_id="",
                    labels=["desired_state"],
                )
            ]
        ),
    )

    found = await discover_control_groups(api)  # type: ignore[arg-type]

    assert found.groups == []
    assert found.uncontrolled_helpers == ["sensor.orphan_state"]


@pytest.mark.asyncio
async def test_discovery_resolves_both_light_and_switch() -> None:
    """When both domains exist, both are controlled targets."""
    api = FakeApi(
        rest=FakeRest(
            states=[
                HAState(entity_id="sensor.dual_state", state="on"),
                HAState(entity_id="light.dual", state="off"),
                HAState(entity_id="switch.dual", state="on"),
            ]
        ),
        ws=FakeWs(
            registry=[
                HAEntity(
                    entity_id="sensor.dual_state",
                    platform="template",
                    area_id="",
                    labels=["control_group"],
                )
            ]
        ),
    )

    found = await discover_control_groups(api)  # type: ignore[arg-type]

    assert found.groups[0].entities == ["light.dual", "switch.dual"]


def test_groups_digest_stable_across_order() -> None:
    """Digest ignores group list order."""
    a = ControlGroupOptions(
        id="a",
        src_entity="sensor.a_state",
        entities=["light.a"],
    )
    b = ControlGroupOptions(
        id="b",
        src_entity="sensor.b_state",
        entities=["light.b"],
    )
    assert groups_digest([a, b]) == groups_digest([b, a])


def test_groups_digest_changes_with_targets() -> None:
    """Target entity changes alter the digest."""
    base = ControlGroupOptions(
        id="porch",
        src_entity="sensor.porch_light_state",
        entities=["light.porch_light"],
    )
    other = ControlGroupOptions(
        id="porch",
        src_entity="sensor.porch_light_state",
        entities=["light.other"],
    )
    assert groups_digest([base]) != groups_digest([other])


def test_groups_digest_ignores_template() -> None:
    """Template text is not part of the discovery fingerprint."""
    low = ControlGroupOptions(
        id="porch",
        src_entity="sensor.porch_light_state",
        entities=["light.porch_light"],
        template="{{ states('sensor.porch_light_state') }}",
    )
    high = ControlGroupOptions(
        id="porch",
        src_entity="sensor.porch_light_state",
        entities=["light.porch_light"],
        template="{% if true %}on{% endif %}",
    )
    assert groups_digest([low]) == groups_digest([high])


def test_groups_digest_changes_with_membership() -> None:
    """Adding or removing a group changes the digest."""
    one = ControlGroupOptions(
        id="a",
        src_entity="sensor.a_state",
        entities=["light.a"],
    )
    two = ControlGroupOptions(
        id="b",
        src_entity="sensor.b_state",
        entities=["light.b"],
    )
    assert groups_digest([one]) != groups_digest([one, two])


def test_groups_digest_includes_uncontrolled() -> None:
    """Uncontrolled helper list changes the discovery fingerprint."""
    one = ControlGroupOptions(
        id="a",
        src_entity="sensor.a_state",
        entities=["light.a"],
    )
    base = groups_digest([one], uncontrolled=[])
    with_orphan = groups_digest([one], uncontrolled=["sensor.orphan_state"])
    assert base != with_orphan
