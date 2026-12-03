"""Control group discovery from Home Assistant helper metadata."""

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from mqtt_entity.utils import slug
from prettytable import PrettyTable

from ha_addon.all_apis import HaAllApis
from ha_addon.ha_api.types import HAState

from .options_file import OPT_FILE

_LOG = logging.getLogger(__name__)

# Home Assistant label ids (not display names).
DISCOVERY_LABELS = frozenset({"desired_state", "control_group"})


DEFAULT_MODE = "enabled"


@dataclass
class ControlGroupOptions:
    """Options for a control group."""

    id: str
    name: str = ""
    src_entity: str = ""
    entities: list[str] = field(default_factory=list)
    template: str = ""
    call_script: str = ""

    def __post_init__(self) -> None:
        """Init."""
        self.id = slug(self.id).lower()
        if not self.id:
            raise ValueError("Group ID cannot be empty.")


@dataclass
class DiscoverResult:
    """Outcome of scanning tagged template helpers."""

    groups: list[ControlGroupOptions] = field(default_factory=list)
    uncontrolled_helpers: list[str] = field(default_factory=list)


async def discover_control_groups(
    api: HaAllApis[Any],
    *,
    tags: frozenset[str] = DISCOVERY_LABELS,
) -> DiscoverResult:
    """Discover control groups from tagged template sensor helpers."""
    await api.connect_rest_ws()

    states = await api.rest.get_states()
    registry = await api.ws.get_entity_registry()

    _LOG.debug(
        [
            (t.entity_id, t.platform, t.labels)
            for t in registry
            if t.platform == "template"
        ]
    )

    registry_map = {
        r.entity_id: r
        for r in registry
        if r.entity_id.startswith("sensor.")
        and (r.platform == "template")
        and any(label in tags for label in r.labels)
    }
    state_map = {s.entity_id: s for s in states if isinstance(s.entity_id, str)}

    if not registry_map:
        _LOG.warning(
            "No tagged template sensor helpers found for labels %s.",
            sorted(tags),
        )

    groups: list[ControlGroupOptions] = []
    uncontrolled_helpers: list[str] = []
    for eid, reg in registry_map.items():
        state = state_map.get(eid)
        if state is None:
            detail = "disabled" if reg.disabled_by else "no state in Home Assistant"
            _LOG.warning(
                "Skipping helper '%s' (%s); re-enable the entity or remove the label.",
                eid,
                detail,
            )
            continue
        group = _to_group(state, state_map)
        if not group:
            _LOG.warning("Skipping helper with invalid entity id: %s", eid)
            continue

        if group.entities:
            groups.append(group)
        else:
            uncontrolled_helpers.append(state.entity_id)

    _LOG.info(
        "Loaded %d control groups from HA template helpers (labels %s).",
        len(groups),
        sorted(tags),
    )
    return DiscoverResult(groups=groups, uncontrolled_helpers=uncontrolled_helpers)


def _candidate_control_ids(sensor_entity_id: str) -> tuple[str, str] | None:
    """Map sensor.foo_state to light.foo and switch.foo entity ids."""
    if not sensor_entity_id.startswith("sensor.") or not sensor_entity_id.endswith(
        "_state"
    ):
        return None
    stem = sensor_entity_id[len("sensor.") : -len("_state")]
    return f"light.{stem}", f"switch.{stem}"


def _resolve_control_targets(
    sensor_entity_id: str, state_map: dict[str, HAState]
) -> list[str]:
    """Return light/switch entities that exist in Home Assistant."""
    cand = _candidate_control_ids(sensor_entity_id)
    if not cand:
        return []
    return [e for e in cand if e in state_map]


def _to_group(state: HAState, state_map: dict[str, HAState]) -> ControlGroupOptions | None:
    """Convert a helper state to a control-group option object."""
    _, _, raw_id = state.entity_id.partition(".")
    raw_id = raw_id.strip()
    if not raw_id:
        return None

    if not state.entity_id.endswith("_state"):
        _LOG.warning(
            "Helper '%s' does not follow expected naming convention (should end with '_state'). Skipping.",
            state.entity_id,
        )
        return None

    entities = _resolve_control_targets(state.entity_id, state_map)

    # If you want to store something in attributes, yaml overrides
    attrs = state.attributes or {}

    # call_script = str(
    #     attrs.get("control_group_call_script") or attrs.get("call_script") or ""
    # ).strip()

    # Use helper state as template source by default.
    # template = str(attrs.get("control_group_template") or "").strip()
    # if not template:
    #     template =

    return ControlGroupOptions(
        id=raw_id,
        name=str(attrs.get("friendly_name") or "").strip(),
        src_entity=state.entity_id,
        entities=entities,
        template="{{ states('" + state.entity_id + "') }}",
        # call_script=call_script,
    )


def groups_digest(
    groups: list[ControlGroupOptions],
    *,
    uncontrolled: list[str] | None = None,
) -> str:
    """Stable hash of helper sources, targets, and uncontrolled helpers."""
    payload = {
        "groups": [
            {
                "id": g.id,
                "src_entity": g.src_entity,
                "entities": sorted(g.entities),
            }
            for g in sorted(groups, key=lambda x: x.id)
        ],
        "uncontrolled": sorted(uncontrolled or []),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _mode_for_group(
    group_id: str, mode_by_id: dict[str, str] | None = None
) -> str:
    """Resolve persisted or runtime mode for a control group."""
    if mode_by_id and group_id in mode_by_id:
        return mode_by_id[group_id]

    fo = OPT_FILE.groups.get(group_id)
    if fo and fo.mode:
        return fo.mode
    return DEFAULT_MODE


def log_groups_table(
    groups: list[ControlGroupOptions],
    digest: str,
    *,
    uncontrolled: list[str] | None = None,
    mode_by_id: dict[str, str] | None = None,
) -> None:
    """Log discovered helpers, targets, and modes as a table."""
    table = PrettyTable()
    table.field_names = ("source", "targets", "mode")
    table.align = "l"
    for g in sorted(groups, key=lambda x: x.id):
        table.add_row(
            [
                g.src_entity,
                ",".join(g.entities),
                _mode_for_group(g.id, mode_by_id),
            ]
        )
    parts = [f"Control groups digest={digest[:12]}", table.get_string()]
    orphans = sorted(uncontrolled or [])
    if orphans:
        orphan_table = PrettyTable()
        orphan_table.field_names = ("source", "expected_targets")
        orphan_table.align = "l"
        for src in orphans:
            cand = _candidate_control_ids(src)
            expected = (
                ",".join(cand) if cand else "(invalid name; must end with _state)"
            )
            orphan_table.add_row([src, expected])
        parts.append(
            "Tagged helpers with no controllable entity:\n"
            + orphan_table.get_string()
        )
    _LOG.info("\n".join(parts))
