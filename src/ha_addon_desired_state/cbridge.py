"""Control group add-on."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from mqtt_entity import MQTTClient, MQTTDevice, MQTTSelectEntity, MQTTSensorEntity
from mqtt_entity.utils import slug

from ha_addon.helpers import onoff

from .options import API
from .options_discover import (
    ControlGroupOptions,
    groups_digest,
    log_groups_table,
)
from .options_file import OPT_FILE, FileGroupOption

_LOG = logging.getLogger(__name__)
ACHANGE = asyncio.Event()
SCAN_INTERVAL_S = 3600


def _watched_entity_ids(cgs: list[CGroupBridge]) -> set[str]:
    """Entity ids used for state trigger subscriptions."""
    ids: set[str] = set()
    for cg in cgs:
        ids.update(cg.opt.entities)
        ids.add(cg.opt.src_entity)
    return ids


@dataclass
class AddonState:
    """Main addon state."""

    cgs: list[CGroupBridge] = field(default_factory=list)
    groups_digest: str = ""
    trigger_sub_id: int | None = None
    mqtt_ready: bool = False

    dev: MQTTDevice = field(init=False)
    debug_sensor: MQTTSensorEntity = field(init=False)
    debug_sensor_state: str = ""

    async def connect_mqtt(self) -> None:
        """Init MQTT entities and connect."""
        self.dev = MQTTDevice(
            name=f"Control group {API.opt.name}",
            identifiers=[OPT_FILE.uuid],
            components={},
            manufacturer=" ",
            model=" ",
        )
        API.mqtt = MQTTClient(
            availability_topic=f"cg/{API.opt.ha_prefix}_status",
            devs=[self.dev],
            origin_name=f"Control Group add-on {API.opt.name}",
        )

        debug_id = "debug"

        self.debug_sensor = self.dev.components[debug_id] = MQTTSensorEntity(
            name=f"Template states {API.opt.name}",
            unique_id=f"{self.dev.id}_{debug_id}",
            default_entity_id=f"sensor.{API.opt.ha_prefix}_debug",
            state_topic=f"cg/{API.opt.ha_prefix}/template_states",
            entity_category="diagnostic",
        )
        for cg in self.cgs:
            cg.register_mqtt(self.dev)

        await API.mqtt.connect(API.opt)
        await API.mqtt.monitor_homeassistant_status()

        await API.mqtt.wait_connected()
        await asyncio.sleep(0.2)
        for cg in self.cgs:
            # Retain so HA keeps the mode across rediscovery / HA restarts
            # (non-retained publishes leave the select as "unknown").
            await cg.mode_entity.send_state(API.mqtt, cg.mode, retain=True)
        self.mqtt_ready = True

    async def apply_discovered_groups(self, groups: list[ControlGroupOptions]) -> None:
        """Log and hot-apply when discovered helpers or targets change."""
        digest = groups_digest(
            groups,
            uncontrolled=API.opt.uncontrolled_helpers,
        )
        if digest == self.groups_digest:
            return
        mode_by_id = {cg.opt.id: cg.mode for cg in self.cgs}
        log_groups_table(
            groups,
            digest,
            uncontrolled=API.opt.uncontrolled_helpers,
            mode_by_id=mode_by_id,
        )
        self.groups_digest = digest

        old_by_id = {cg.opt.id: cg for cg in self.cgs}
        new_by_id = {g.id: g for g in groups}
        membership_changed = set(old_by_id) != set(new_by_id)
        watched_before = _watched_entity_ids(self.cgs)

        for gid, opt in new_by_id.items():
            if cg := old_by_id.get(gid):
                cg.opt = opt

        for gid, opt in new_by_id.items():
            if gid in old_by_id:
                continue
            cg = CGroupBridge(opt=opt)
            self.cgs.append(cg)
            if self.mqtt_ready:
                cg.register_mqtt(self.dev)
                await cg.mode_entity.send_state(API.mqtt, cg.mode, retain=True)
                await cg.render_template()

        for gid in set(old_by_id) - set(new_by_id):
            if self.mqtt_ready and gid in self.dev.components:
                del self.dev.components[gid]
        self.cgs = [cg for cg in self.cgs if cg.opt.id in new_by_id]
        self.cgs.sort(key=lambda cg: cg.opt.id)

        watched_after = _watched_entity_ids(self.cgs)
        if membership_changed and self.mqtt_ready:
            await API.mqtt.publish_discovery_info()

        if watched_before != watched_after or membership_changed:
            await self.websocket_on_connect()

    async def websocket_on_connect(self, *, ws_reconnect: bool = False) -> None:
        """Subscribe to helper and target state changes.

        Repeat after a re-connect or when the watched entity set changes.
        """
        if not ws_reconnect and self.trigger_sub_id is not None:
            await API.ws.unsubscribe_events(self.trigger_sub_id)
            self.trigger_sub_id = None

        for cg in self.cgs:
            await cg.register_ws()

        entities = _watched_entity_ids(self.cgs)
        triggers = [{"platform": "state", "entity_id": e} for e in sorted(entities)]

        async def _cb(msg: dict[str, Any]) -> None:
            eid = msg["variables"]["trigger"]["entity_id"]
            state = msg["variables"]["trigger"]["to_state"]["state"]
            for cg in self.cgs:
                if eid == cg.opt.src_entity:
                    await cg.on_render(state, msg)
                    continue
                # Disabled: leave target entities alone so they stay UI-operable.
                if cg.mode == "disabled" or cg.state is None:
                    continue
                if state == cg.state:
                    continue
                if eid in cg.opt.entities:
                    _LOG.info("CG %s: Reset %s to %s", cg.opt.id, eid, cg.state)
                    await API.rest.set_entity_state(eid, cg.state)

        self.trigger_sub_id = await API.ws.subscribe_triggers(
            trigger=triggers, callback=_cb
        )

    async def run_loop(self) -> None:
        """Run the main loop."""
        if ACHANGE.is_set():
            ACHANGE.clear()
            tgtg_text = "- " + "\n- ".join(
                f"{g.name}={g.state} {g.state_reason}".strip() for g in STATE.cgs
            )
            if tgtg_text != self.debug_sensor_state:
                self.debug_sensor_state = tgtg_text
                if len(self.debug_sensor_state) > 255:
                    self.debug_sensor_state = self.debug_sensor_state[:255]
                # await self.debug_sensor.send_state(API.mqtt, self.debug_sensor_state)


STATE = AddonState()
MODE_OPTIONS = [
    "enabled",
    "disabled",
    "on",
    "off",
]


@dataclass
class CGroupBridge:
    """Control group bridge."""

    opt: ControlGroupOptions
    state_reason: str = ""
    state: str | None = None
    mode_entity: MQTTSelectEntity = field(init=False)

    file_opt: FileGroupOption = field(init=False)

    def __post_init__(self) -> None:
        """Post-initialization processing."""
        if opt := OPT_FILE.groups.get(self.opt.id):
            self.file_opt = opt
        else:
            self.file_opt = OPT_FILE.groups[self.opt.id] = FileGroupOption(
                mode=MODE_OPTIONS[0] if self.opt.template else MODE_OPTIONS[1]
            )

    @property
    def name(self) -> str:
        """Get the name of the control group."""
        return self.opt.name or self.opt.id

    @property
    def mode(self) -> str:
        """Get the mode of the control group."""
        return self.file_opt.mode or MODE_OPTIONS[0]

    @mode.setter
    def mode(self, value: str) -> None:
        """Set the mode of the control group."""
        if value not in self.mode_entity.options:
            _LOG.error(
                "Invalid mode value '%s' for control group '%s'",
                value,
                self.opt.id,
            )
        if value != self.file_opt.mode:
            self.file_opt.mode = value
            OPT_FILE.save_file()

    async def on_render(self, text: str, msg: dict[str, Any]) -> None:
        """Handle template rendered callback."""
        state, _, self.state_reason = text.strip().partition(",")
        match self.mode:
            case "enabled":
                self.state = onoff(state)
                if self.state is None:
                    _LOG.error("CG %s: Invalid state '%s'", self.opt.id, state)
                    return
            case "on":
                self.state_reason = f"FORCED {self.state_reason}"
                self.state = "on"
            case "off":
                self.state_reason = f"FORCED {self.state_reason}"
                self.state = "off"
            case "disabled":
                # Stop controlling targets; clear desired state so UI changes stick.
                self.state = None
                self.state_reason = f"DISABLED {self.state_reason}"
                ACHANGE.set()
                return
            case _:
                _LOG.warning("CG %s: Unknown mode value '%s'", self.opt.id, self.mode)
                return

        if self.opt.call_script:
            # await API.ws.call_service(self.opt.call_script, {"msg": msg})
            await API.rest.call_service(self.opt.call_script, {"msg": text})

        # sync the state
        current_state = [await API.rest.get_state(e) for e in self.opt.entities]
        diff = [s for s in current_state if s and s.state != self.state]
        if diff:
            ents = ",".join(s.entity_id for s in diff)
            _LOG.info("CG %s: set %s=%s", self.opt.id, ents, self.state)

        # set the values
        for st in diff:
            await API.rest.set_entity_state(st.entity_id, self.state)
        # _LOG.info("CG %s: listeners %s", self.opt.id, msg.get("listeners"))
        ACHANGE.set()

    async def render_template(self) -> None:
        """Render template with REST API."""
        state = await API.rest.get_state(self.opt.src_entity)
        if state:
            return await self.on_render(state.state, msg={})
        self.state_reason = "Source entity state not found"

    #     template = await API.rest.render_template(self.opt.template)
    #     if template:
    #         return await self.on_render(template, msg={})
    #     self.state_reason = "Template rendering failed"

    async def register_ws(self) -> None:
        """Register the control group with the websocket."""
        # await API.ws.render_template(self.opt.template, self.on_render)

    # async def expand_entities(self) -> None:
    #     """Expand entities in the control group."""
    #     for ent in list(self.opt.entities):
    #         if "{{" in ent and "}}" in ent:
    #             res = await API.rest.render_template(ent)
    #             self.opt.entities.remove(ent)
    #             try:
    #                 if res:
    #                     resl = literal_eval(res)  # from ast import literal_eval
    #                     self.opt.entities.extend(resl)
    #                     _LOG.info(
    #                         "CG %s: expand '%s' \nto '%s'", self.opt.id, ent, resl
    #                     )
    #             except Exception as e:
    #                 _LOG.error(
    #                     "CG %s: could not expand '%s': %s %s", self.opt.id, ent, e, res
    #                 )

    async def on_command_state(self, payload: str) -> None:
        """Handle state changes."""
        self.mode = payload.strip()
        if self.mode == "disabled":
            # Immediately release control; don't wait for a template re-render.
            self.state = None
            ACHANGE.set()
        await self.mode_entity.send_state(API.mqtt, self.mode, retain=True)
        await self.render_template()

    def register_mqtt(self, mq_dev: MQTTDevice) -> None:
        """Register the control group with the MQTT broker."""

        async def _cb(msg: str, _: str) -> None:
            await self.on_command_state(msg)

        self.mode_entity = mq_dev.components[self.opt.id] = MQTTSelectEntity(
            name=f"{self.name} mode",
            unique_id=mq_dev.id + f"_{self.opt.id}",
            # default_entity_id=f"select.{API.opt.ha_prefix}_{slug(self.name).lower()}_mode",
            default_entity_id=f"select.{slug(self.name).lower()}",
            options=MODE_OPTIONS,
            state_topic=f"cg/{API.opt.ha_prefix}/{self.opt.id}",
            command_topic=f"cg/{API.opt.ha_prefix}/{self.opt.id}_set",
            on_command=_cb,
        )
