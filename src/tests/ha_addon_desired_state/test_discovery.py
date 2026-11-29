"""Tests for control-group discovery loading."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from ha_addon.ha_api.types import HAEntity, HAState
from ha_addon_desired_state.options_discover import discover_control_groups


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

    groups = await discover_control_groups(api)  # type: ignore[arg-type]

    assert groups == []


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
                )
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

    groups = await discover_control_groups(api)  # type: ignore[arg-type]

    assert len(groups) == 1
    assert groups[0].id == "porch_light_state"
    assert groups[0].entities == ["light.porch_light"]
