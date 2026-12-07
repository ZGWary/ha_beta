"""Adapt the firmware's MQTT discovery payloads to Home Assistant's schemas.

The firmware registers a handful of entities itself through MQTT discovery
(see 《禾迈微储MQTT协议开发指南》§1, §3, §5, §6, §8).  Some of those payloads do
not satisfy Home Assistant's per-domain schema, or they miss keys that are
needed for a good user experience (statistics, availability, ...).

Changing a payload normally means re-flashing the device, but discovery is
nothing more than a **retained payload on a topic**.  The integration therefore
patches the payload in place: it subscribes to the discovery topics of its own
device, rewrites the JSON when something is off and republishes it with
``retain=True``.

Every patch is **idempotent and guarded**: a payload that is already compliant is
left untouched and *not* republished.  That makes this layer a no-op as soon as
the firmware itself is fixed, and it can be deleted then.

Patches
-------
``switch/<dev_id>``
    * add ``command_topic`` when it is missing.  Firmware <= 1.3.101 commented
      the key out, which made Home Assistant reject the whole payload with
      ``required key not provided @ data['command_topic']``.
    * remove ``state_topic`` when there is no ``value_template``.  The referenced
      topic (``device/state``) carries a nested JSON document, so the switch
      could never resolve to ``ON``/``OFF`` and its state stayed ``unknown``
      forever.  The entity becomes optimistic, which matches the hardware:
      ``ON`` wakes the device, ``OFF`` puts it to sleep, and there is no
      readable power state to report.
``select/<dev_id>/ems_mode``
    * add ``state_topic`` pointing at an integration owned topic.  The firmware
      select has no state topic at all, so it read ``unknown`` after every Home
      Assistant restart.  ``coordinator.py`` keeps that topic in sync with the
      last commanded value and with the mode the device reports in
      ``system/state``.
``sensor/<dev_id>/soc``, ``sensor/<dev_id>/bat_p``
    * add ``state_class: measurement`` so Home Assistant records long term
      statistics for them.
``number/<dev_id>/phase_output_power``
    * add ``command_template``.  The firmware expects
      ``{"phase_a":..,"phase_b":..,"phase_c":..}``, but a plain ``number``
      entity can only publish the slider value, which made the entity unusable.
      The template wraps the value and applies it to all three phases; per phase
      control is offered by ``number.py`` and ``hoymiles.set_phase_output_power``.
``number/<dev_id>/power_ctrl``, ``number/<dev_id>/output_power``,
``button/<dev_id>/reboot``
    * functionally untouched, only made availability aware.

Stale configs
    * every discovery object listed in
      :data:`const.LEGACY_DISCOVERY_OBJECTS` is **deleted** (empty retained
      payload) instead of patched.  An older firmware shipped a ``text`` entity
      per TOU day (``tou_day1`` .. ``tou_day8``) plus ``tou_week_plan``, using
      ``"mode": "textarea"`` - not a valid Home Assistant ``TextMode``, so the
      config was rejected on every single start.  The current firmware exposes
      the TOU plan through ``sensor/<dev_id>/tou_day_plan/set`` instead, so
      nothing is lost by removing them.

All patched payloads
    * get ``availability_topic`` + ``payload_available`` /
      ``payload_not_available``.  ``coordinator.py`` keeps that topic in sync
      with the data it receives, so the firmware entities turn ``unavailable``
      when the device stops pushing data instead of showing a stale value.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from . import mqtt_util
from .const import (
    CAP_EMS_MODE,
    CAP_FACTORY_RESET,
    CAP_OUTPUT_POWER,
    CAP_PHASE_OUTPUT,
    CAP_POWER_CTRL,
    CAP_REBOOT,
    CAP_RESET_BLE_PIN,
    CAP_SWITCH,
    DISCOVERY_PREFIX,
    FIRMWARE_DISCOVERY_TOPICS,
    LEGACY_DISCOVERY_OBJECTS,
    NODE_PREFIXES,
    PAYLOAD_AVAILABLE,
    PAYLOAD_NOT_AVAILABLE,
    T_AVAILABILITY,
    T_ATTRIBUTES,
    T_EMS_MODE_STATE,
    T_SWITCH_SET,
)

_LOGGER = logging.getLogger(__name__)

# Seconds to wait after the device has proven it is talking to us before any
# retained config is deleted.  Deleting one is irreversible from our side (only
# the firmware can bring it back, and only by reconnecting), so the burst that
# carries the device's own topic set gets time to finish first.
#
# 60 s, not 20 s, because the burst is no longer the first thing that happens on
# a connection: the device announces itself on ``attributes``, Home Assistant
# refreshes its entities, and the online notice it then publishes asks the unit
# to re-emit its whole topic set (see ``HoymilesCoordinator._handle_attributes``).
# The keep-set this delay protects is measured from a full round trip later than
# it used to be, and a hand-over (the device reconnecting) already restarts the
# pass, so waiting longer only costs latency on the very first agreement.
PRUNE_DELAY_SECONDS: float = 20.0

# How long the echo of our own discovery publish is expected to come back.  The
# broker delivers it within milliseconds, but the publish is fire-and-forget, so
# the window is generous while still being short enough that a guard left behind
# by a broker that does not echo can never swallow the device's next publish.
OWN_PUBLISH_GRACE_SECONDS: float = 10.0

# How many successive live connections an object must be missing from before its
# retained config is deleted.  ``1`` is unsafe: a connection may publish only
# part of its object set (measured - the same unit produced 2 objects on one
# pass and 7 on the next), and the prune runs a fixed delay after the start of
# the connection, so a slow tail looks identical to a removed object.  Deleting
# a ``switch`` or ``number`` config costs the user a working entity and its
# statistics, while keeping a dead one for a minute costs nothing, so the
# asymmetry says to wait.  ``2`` tolerates one short round.
PRUNE_CONFIRMATIONS: int = 2

# A live ``attributes`` means one thing: **a new connection, and the Control page
# currently offers what the previous one declared**.  The answer is an immediate
# one, not a delayed comparison.  The page is emptied the moment the marker
# arrives and refilled only by the objects the device publishes afterwards, which
# is exactly the sequence the firmware produces on the wire and the only one that
# survives an MQTT/MQTTS hand-over - the two links genuinely carry different
# object sets, so anything kept from the old link would be a lie.
#
# The clear is one empty retained payload per object: that is the documented way
# to delete a discovery config, and Home Assistant's MQTT integration removes the
# entity together with it.  The device's next publish of the same config creates
# a fresh entity, so nothing here has to call ``async_remove`` or know about the
# registry.
#
# Waiting for a window before acting was tried and rejected: it shows stale rows
# for the length of the window, and it still loses the race it was meant to win -
# a config that arrives *while* the clear is in flight is created and then deleted
# again.  ``_reset_payloads`` repairs that one unavoidable race by replaying the
# device's own payload after the clear, which is why no window is needed.

# The 「维护」 ``button`` objects, by their discovery object name.  Shared by the
# delete decision (``_maintenance_suffix``) and the keep decision
# (``_maintenance_objects``), so the two can never drift apart.
MAINTENANCE_OBJECTS: Final = frozenset(
    {"reboot", "factory_reset", "reset_ble_pin_code"}
)

# A ``number`` command template that turns the slider value into the JSON object
# the firmware parses in ``HmMqttApplyPhaseOutputPowerPayload``.
PHASE_COMMAND_TEMPLATE = (
    '{"phase_a":{{ value }},"phase_b":{{ value }},"phase_c":{{ value }}}'
)

# A patch returns True when it modified the payload.
PatchFn = Callable[[str, dict[str, Any]], bool]


def _patch_switch(dev_id: str, payload: dict[str, Any]) -> bool:
    """Fix the ``switch`` discovery payload (P0-1)."""
    changed = False

    if not payload.get("command_topic"):
        payload["command_topic"] = T_SWITCH_SET.format(dev_id=dev_id)
        changed = True

    # Only drop the state topic when the payload cannot extract ON/OFF from it -
    # if the firmware ever ships a proper value_template we keep it.
    if payload.get("state_topic") and not payload.get("value_template"):
        payload.pop("state_topic", None)
        changed = True

    return changed


def _patch_ems_mode(dev_id: str, payload: dict[str, Any]) -> bool:
    """Point the EMS mode select at a topic that is actually published (P1-1).

    The firmware's retained discovery ships
    ``state_topic: hoymiles/<SN>/ems_mode/state`` but never publishes on it, so
    the select renders as ``unknown`` forever - the presence of a ``state_topic``
    is therefore *not* a reason to skip the patch.  Only the integration's own
    topic carries the mode, so the topic is rewritten unless it already is ours,
    which keeps the patch idempotent.
    """
    if payload.get("value_template"):
        # A template means the firmware extracts the mode from a payload it
        # really does send; leave that alone.
        return False

    wanted = T_EMS_MODE_STATE.format(dev_id=dev_id)
    if payload.get("state_topic") == wanted:
        return False

    payload["state_topic"] = wanted
    return True


def _patch_measurement(dev_id: str, payload: dict[str, Any]) -> bool:
    """Enable statistics for soc / bat_p (P1-2)."""
    del dev_id
    if payload.get("state_class"):
        return False

    payload["state_class"] = "measurement"
    return True


def _patch_phase_output(dev_id: str, payload: dict[str, Any]) -> bool:
    """Make the firmware's phase output number usable (P0-2)."""
    del dev_id
    if payload.get("command_template"):
        return False

    payload["command_template"] = PHASE_COMMAND_TEMPLATE
    return True


def _patch_plain(dev_id: str, payload: dict[str, Any]) -> bool:
    """No functional change, only availability is added."""
    del dev_id, payload
    return False


def _patch_availability(dev_id: str, payload: dict[str, Any]) -> bool:
    """Add an availability topic driven by the integration (P1-4)."""
    if payload.get("availability_topic") or payload.get("availability"):
        return False

    payload["availability_topic"] = T_AVAILABILITY.format(dev_id=dev_id)
    payload["payload_available"] = PAYLOAD_AVAILABLE
    payload["payload_not_available"] = PAYLOAD_NOT_AVAILABLE
    return True
def _managed_patches(dev_id: str) -> dict[str, PatchFn]:
    """Discovery object paths (``<component>/<node>/<object>``) we manage."""
    return {
        f"switch/{dev_id}": _patch_switch,
        f"select/{dev_id}/ems_mode": _patch_ems_mode,
        f"sensor/{dev_id}/soc": _patch_measurement,
        f"sensor/{dev_id}/bat_p": _patch_measurement,
        f"number/{dev_id}/phase_output_power": _patch_phase_output,
        f"number/{dev_id}/power_ctrl": _patch_plain,
        f"number/{dev_id}/output_power": _patch_plain,
        f"button/{dev_id}/reboot": _patch_plain,
    }


def _removed_objects(dev_id: str) -> frozenset[str]:
    """Discovery object paths that must be deleted rather than published.

    Two reasons end up in this set, and **both are unconditional** - a live
    publish does not save them.

    ``LEGACY_DISCOVERY_OBJECTS`` are the retired ``text/<dev_id>/tou_*``
    objects: nothing publishes them any more, and the retained copies the broker
    keeps are what resurrected a dead feature on every restart.

    ``switch/<dev_id>`` is here because it is the one object the integration
    does **not** want even though the firmware keeps offering it.  Removing it
    by pruning instead of deleting was tried and does not work: the firmware
    publishes this config *before* ``attributes`` on every connection, so the
    keep-set reset at that marker drops it, the prune deletes it - and the next
    reconnect publishes it again, leaving 设备开关 on the dashboard for a minute
    after every link-up.  Answering every publish of the topic with an empty
    retained payload instead makes the removal immediate and stable, and it also
    survives a restart because the replayed retained copy is deleted on sight.

    The consequence is deliberate: nothing calls ``switch/<dev_id>/set`` any
    more, so 开机/关机 through this entity is gone.

    The three 「维护」 objects - 重启设备 / 恢复出厂 / 重置蓝牙PIN码 - are
    deliberately **not** here.  They live in :func:`_maintenance_objects` and are
    handled by a different rule: a unit that announces them on the *current*
    connection keeps them, and one that never does loses them to the prune.
    Deleting them unconditionally was wrong, and measurably so: the same serial
    announces **no** button object over plain MQTT and **all three** over MQTTS,
    so 「delete on sight」 hid three working controls on every unit that links over
    TLS.
    """
    return frozenset(
        {obj.format(dev_id=dev_id) for obj in LEGACY_DISCOVERY_OBJECTS}
        | {f"switch/{dev_id}"}
    )


def _object_path(topic: str) -> str | None:
    """Return ``<component>/<node>/<object>`` for a discovery topic."""
    prefix = f"{DISCOVERY_PREFIX}/"
    suffix = "/config"
    if not topic.startswith(prefix) or not topic.endswith(suffix):
        return None
    return topic[len(prefix) : -len(suffix)]


def _node_id(topic: str) -> str | None:
    """Return the node id (the serial) a discovery topic addresses."""
    path = _object_path(topic)
    if path is None:
        return None
    parts = path.split("/")
    if len(parts) < 2:
        return None
    return parts[1]


def _capability_objects(dev_id: str) -> tuple[tuple[str, str], ...]:
    """Discovery objects that prove a capability, as ``(path, capability)``.

    These are the capabilities with no state topic of their own, so the only way
    the device can prove them is by publishing the discovery config.  A config
    that arrived **live** on the current connection is that proof; the ones the
    broker replayed from an earlier connection are not, which is why
    ``_report_object`` drops them.

    Absence is handled separately, in ``_async_prune``: the firmware never
    withdraws a discovery object, so deletion is driven by what the current
    connection did *not* re-publish, not by any list the firmware claims.
    """
    return (
        (f"switch/{dev_id}", CAP_SWITCH),
        (f"select/{dev_id}/ems_mode", CAP_EMS_MODE),
        (f"number/{dev_id}/phase_output_power", CAP_PHASE_OUTPUT),
        (f"number/{dev_id}/power_ctrl", CAP_POWER_CTRL),
        (f"number/{dev_id}/output_power", CAP_OUTPUT_POWER),
        (f"button/{dev_id}/reboot", CAP_REBOOT),
        (f"button/{dev_id}/factory_reset", CAP_FACTORY_RESET),
        (f"button/{dev_id}/reset_ble_pin_code", CAP_RESET_BLE_PIN),
    )


def _maintenance_objects(dev_id: str) -> frozenset[str]:
    """The ``button`` discovery objects of the 「维护」 group.

    「维护」rows - 重启设备 / 恢复出厂 / 重置蓝牙PIN码 - cannot come from this
    integration: it has no ``button`` platform at all (``const.PLATFORMS``), so
    the only source is Home Assistant's own MQTT integration mirroring the
    firmware's ``button/<dev>/<object>/config`` discovery object.

    Those objects are handled by a **conditional** rule, not by
    :func:`_removed_objects`:

    * announced **live on this connection** - the unit really implements the
      action, so the object is kept and the row is offered.  Measured: the same
      serial (``4161A0209FF6``) declares *no* button object when it links over
      plain MQTT and *all three* when it links over MQTTS.  Treating the plain
      link as the only truth used to hide three working controls.
    * **not** announced by the connection that just announced itself - the live
      ``attributes`` marker empties the whole Control page, these three included
      (:meth:`_async_reset_control_page`), and only a config the device publishes
      afterwards brings a row back.  That is what keeps an MQTT/MQTTS switch
      honest: the two links carry different object sets.
    * the **registry row** of an object that never comes back is dropped by
      :meth:`_purge_orphan_entities`, which the prune calls with the live
      evidence in hand.

    The retained flag alone is **not** the signal - the broker replays retained
    configs to every new subscriber, so a unit that published the objects live
    before Home Assistant subscribed looks identical to a zombie.  The set below
    is the shape table the prune and the purge share.
    """
    return frozenset(
        {
            f"button/{dev_id}/reboot",
            f"button/{dev_id}/factory_reset",
            f"button/{dev_id}/reset_ble_pin_code",
        }
    )


def _maintenance_suffix(path: str) -> str | None:
    """The maintenance object name a discovery path addresses, if any.

    Parsed from the path shape instead of a per-device set, so a ghost node's
    copy is recognised with the same call: ``button/<any node>/<object>`` ->
    ``<object>``.  Only the three known names are returned; anything else is
    ``None`` and therefore not a maintenance object.
    """
    parts = path.split("/")
    if len(parts) != 3 or parts[0] != "button":
        return None
    return parts[2] if parts[2] in MAINTENANCE_OBJECTS else None


def _removed_unique_suffixes() -> tuple[str, ...]:
    """``unique_id`` suffixes purged on sight, with no live evidence needed.

    The MQTT integration derives ``unique_id`` from the discovery path by joining
    the node and the object with ``_`` (``button/<dev>/reboot/config`` ->
    ``<dev>_reboot``, ``switch/<dev>/config`` -> ``<dev>_config``), and that is
    what the registry rows of the zombies are keyed by - not the entity id, which
    the user may rename.

    Only ``config`` is here, i.e. only ``switch/<dev>`` (设备开关).  The
    「维护」 buttons must **not** be purged on sight any more: a unit that
    announces them live is supposed to keep them, so their rows may only be
    dropped once the prune has proof that this connection did not publish them.
    That is :func:`_conditional_unique_suffixes`, handled separately below.
    """
    return ("config",)


def _conditional_unique_suffixes() -> tuple[str, ...]:
    """``unique_id`` suffixes purged only when the live burst left them out.

    These are the rows of the three 「维护」 buttons plus the older
    ``reset_ble_pin`` spelling.  They are dropped only after a prune pass has
    live evidence for the connection *and* the matching
    ``homeassistant/button/<node>/<object>/config`` is absent from the keep-set,
    because a row whose config **was** announced live is a working control the
    Control page is expected to offer.

    ``reset_ble_pin`` has no matching object in :data:`MAINTENANCE_OBJECTS`; it
    is only a row prefix some firmware builds left behind, and it is checked
    against ``homeassistant/button/<node>/reset_ble_pin/config`` like any other.
    """
    return tuple(sorted(MAINTENANCE_OBJECTS)) + ("reset_ble_pin",)


def _legacy_node_ids(dev_id: str) -> tuple[str, ...]:
    """Other node ids the same physical unit published discovery under.

    ``dev_id`` is ``<prefix>-<SN>`` and the prefix is a **client** setting
    (``const.py``: "the prefix is a user setting"), so the same hardware can be
    registered under another family prefix and then keeps *two* complete sets of
    retained configs on the broker, each rebuilt on every Home Assistant start.

    Measured on a real unit: ``MSA-4162A0211FDE`` (micro inverter) also had a
    full ``RMI-4162A0211FDE`` set - ``switch``, ``attributes``, ``event/state``
    and all three ``button`` objects.  The earlier implementation only knew
    ``RMI-`` -> ``MI-`` and therefore missed it.  Every variant is derived from
    the **serial body**, which is identical across them, so this can never reach
    another device.
    """
    head, separator, body = dev_id.partition("-")
    if not separator or not body:
        return ()
    return tuple(
        f"{prefix}-{body}" for prefix in NODE_PREFIXES if prefix != head
    )


class FirmwareDiscoveryPatcher:
    """Keep the device's retained discovery payloads HA compliant.

    Termination relies on every patch being **idempotent**: republishing a
    corrected payload makes the device echo it back to us, the patch functions
    then find nothing left to do and stay silent.

    Deliberately *no* "already published" cache: the firmware republishes its
    own retained config on every MQTT reconnect, which overwrites the corrected
    payload on the broker. Such a cache would then suppress the repair and leave
    the broker parked on the unpatched version.
    """

    def __init__(self, hass: HomeAssistant, dev_id: str) -> None:
        self.hass = hass
        self.dev_id = dev_id
        self._patches = _managed_patches(dev_id)
        self._removed = _removed_objects(dev_id)
        # Every node id this unit may hold retained configs under: the current
        # one plus the prefix variants derived from the same serial body.  Used
        # both for the subscriptions below and for ``_is_removed``, so a ghost
        # node's objects are recognised without another lookup table.
        self._node_ids = (dev_id, *_legacy_node_ids(dev_id))
        self._unsubs: list[Callable[[], None]] = []
        # Discovery objects seen for this device.  Some capabilities have no
        # ``supported_topics`` entry at all (the multi phase output limit is one),
        # so the presence of their discovery object is the only signal.  Reported
        # through ``on_object`` so the coordinator can gate entities on it.
        self.on_object: Callable[[str, bool], None] | None = None
        self._seen_objects: set[str] = set()
        # Where each discovery config we saw actually lives, so a stale one can be
        # deleted at its real topic.  Keyed by ``<node>/<component>/<object>``
        # rather than by path, because the same object may be replayed under a
        # retired node id.
        self._object_topics: dict[str, str] = {}
        # Topics the firmware published **live** since this patcher started.
        # A retained replay must never be used to justify deleting or keeping
        # anything on its own.
        self._live_topics: set[str] = set()
        # Objects that were missing from a live connection, keyed by topic, with
        # the number of consecutive connections they have been missing from.
        # One silent connection is not proof of anything: a unit that answers the
        # online notice with only part of its burst, or whose later publishes are
        # slow, would otherwise lose a working entity.  Deleting therefore needs
        # ``PRUNE_CONFIRMATIONS`` successive absences.
        self._missing: dict[str, int] = {}
        # Topics **we** are about to publish, with the monotonic time after which
        # the guard no longer applies.  MQTT delivers our own retained publish
        # back to our own subscription with ``retain=0`` - identical to a genuine
        # device publish - so without this the corrected payload we just wrote
        # would look like the device announcing that object right now.  Expiry
        # matters: the broker may not echo at all, and a stale entry would then
        # swallow the device's own next live publish of that topic.
        self._own_publishes: dict[str, float] = {}
        # The connection whose stale configs were already pruned.  0 = never,
        # which no real session can be (it starts at 1).
        self._pruned_session: int = 0
        self._prune_pending: bool = False
        # The prune task while it is still sleeping out ``PRUNE_DELAY_SECONDS``,
        # so it can be cancelled instead of outliving the integration.  A task
        # parked in ``asyncio.sleep`` is what Home Assistant reports as "was
        # still running after final writes shutdown stage".
        self._prune_task: asyncio.Task[None] | None = None
        # The clear-and-refill pass announced by a live ``attributes``: the pass
        # itself, the topics it empties, whether it is still running, and the
        # live payloads that arrived while it was running.  See
        # ``_on_attributes_message`` and ``_async_reset_control_page``.
        self._reset_task: asyncio.Task[None] | None = None
        self._resetting: bool = False
        self._reset_topics: frozenset[str] = frozenset()
        self._reset_payloads: dict[str, str] = {}

    @callback
    def async_cancel_prune(self) -> None:
        """Cancel a scheduled prune; safe to call at any time.

        Registered with the config entry's unload hooks and with the
        ``homeassistant_stop`` event, because the unload hooks do not run when
        Home Assistant itself is shutting down.
        """
        if self._prune_task is not None:
            self._prune_task.cancel()
            self._prune_task = None
        self._prune_pending = False
        self._cancel_reset()

    @callback
    def _cancel_reset(self) -> None:
        """Cancel a pending clear pass; safe to call at any time.

        The recorded payloads are dropped with it: a cancelling connection is
        either a newer ``attributes`` (whose own devices will re-declare
        everything they still have) or a shutdown, so replaying the old link's
        objects would put rows back that nobody asked for.
        """
        if self._reset_task is not None:
            self._reset_task.cancel()
            self._reset_task = None
        self._resetting = False
        self._reset_topics = frozenset()
        self._reset_payloads.clear()

    async def async_setup(self) -> None:
        """Subscribe to the discovery topics of this device.

        Both the 4 level (``switch``) and the 5 level (``sensor``, ``number``,
        ``select``, ...) discovery topics are watched - missing one of them
        silently leaves that platform unpatched.
        """
        if mqtt_util.mqtt is None:  # pragma: no cover - mqtt is a dependency
            _LOGGER.warning("MQTT integration unavailable, discovery patching disabled")
            return

        # Subscribe for every node id this unit has used: the current serial plus
        # the prefix variants derived from the same serial body.  Without the
        # ghost ids those retained configs are invisible here, so their entities
        # would be recreated on every start and never cleaned up.
        node_ids = self._node_ids
        topics: list[str] = []
        for node in node_ids:
            for pattern in FIRMWARE_DISCOVERY_TOPICS:
                topics.append(pattern.format(dev_id=node))

        for topic in topics:
            unsub = await mqtt_util.mqtt.async_subscribe(
                self.hass, topic, self._on_discovery_message, 1
            )
            self._unsubs.append(unsub)
            _LOGGER.debug("Watching firmware discovery topics on %s", topic)

        # ``attributes`` is what marks a *new connection*: the firmware
        # publishes it exactly once per MQTT session, before its discovery
        # burst.  Watching it here is what makes the evidence from the previous
        # connection expire - without it, ``_seen_objects`` stays populated
        # forever and ``_report_object`` refuses to re-report an object it
        # already saw, so the second reconnect silently grants no capability at
        # all.  The one capability that has no ``supported_topics`` entry (the
        # multi phase output limit) then loses its three entities to the entity
        # gate, destroying their long term statistics.
        unsub = await mqtt_util.mqtt.async_subscribe(
            self.hass,
            mqtt_util.topic(T_ATTRIBUTES, self.dev_id),
            self._on_attributes_message,
            1,
        )
        self._unsubs.append(unsub)

        # Drop the registry rows of 设备开关 unconditionally.
        #
        # Delete-on-sight alone leaves a hole that is easy to hit in the field:
        # it can only act on a **delivered** message, and the broker only
        # replays what it still retains.  Once the retained copy is gone -
        # withdrawn by the firmware, cleared by an earlier prune, or lost with
        # the broker's database - nothing is ever delivered again, so the
        # entity Home Assistant already created for it stays in the registry
        # forever, permanently ``unavailable``, with no state topic and no way
        # for any later publish to clear it.  Measured on this install:
        # ``RMI-4162A02ABFB5`` kept orphaned rows for exactly that reason - a
        # broker-wide subscription confirmed there was no topic left to answer.
        #
        # Only the **unconditional** class is purged here, i.e. ``switch`` (设备
        # 开关).  The three 「维护」 buttons are conditional - a unit that
        # announces them live is supposed to keep them - and at setup time
        # nothing has been published yet, so any decision about them now would be
        # made on an empty keep-set, which is exactly the "delete a working row"
        # bug.  ``_async_prune`` calls this again with the live evidence in hand.
        self._purge_orphan_entities()

    @callback
    def _purge_orphan_entities(self, live: set[str] | None = None) -> None:
        """Drop registry rows for the objects this family never shows.

        The MQTT integration normally removes a row itself when the discovery
        config is withdrawn, and that path is what the delete-on-sight publish
        drives.  This is the fallback for when there is no config left to
        withdraw: without it the row survives every restart and the Control page
        keeps rendering 设备开关 for a device that publishes no such topic.

        Only rows the **MQTT** integration created are touched, and only for
        ``button`` / ``switch``, matched by ``unique_id``.  This family has no
        ``button`` platform of its own, so nothing this integration created can
        ever match.

        Two classes of row, two rules:

        * ``switch`` (设备开关, ``<node>_config``) - **unconditional**.  It is
          deleted on sight whenever it is published and there is no live unit
          that is supposed to keep it, so its row always goes.
        * the three 「维护」 buttons - **conditional**.  A row whose
          ``homeassistant/button/<node>/<object>/config`` is in ``live`` belongs
          to a unit that really announced the action on this connection, and the
          Control card is expected to offer it, so the row is kept.  With no
          evidence (``live`` empty, i.e. the device is offline) nothing is
          decided at all - absence of a live publish proves nothing, exactly as
          in the prune.
        """
        registry = er.async_get(self.hass)
        unconditional = {
            f"{node}_{suffix}"
            for node in self._node_ids
            for suffix in _removed_unique_suffixes()
        }
        conditional: set[str] = set()
        if live:
            for node in self._node_ids:
                for suffix in _conditional_unique_suffixes():
                    if f"{DISCOVERY_PREFIX}/button/{node}/{suffix}/config" in live:
                        continue
                    conditional.add(f"{node}_{suffix}")
        domains = {"button", "switch"}
        dropped = 0
        for entry in list(registry.entities.values()):
            if entry.platform != "mqtt" or entry.domain not in domains:
                continue
            if entry.unique_id not in unconditional | conditional:
                continue
            registry.async_remove(entry.entity_id)
            dropped += 1
        if dropped:
            _LOGGER.warning(
                "Removed %d orphaned MQTT entities for %s", dropped, self.dev_id
            )

    @callback
    def _on_attributes_message(self, msg: Any) -> None:
        """Forget which objects were already reported, for the new connection.

        Only a live copy counts.  The broker replays the retained
        ``attributes`` payload to every new subscriber, and that replay
        describes some earlier connection - resetting on it would throw away
        the live evidence of the connection currently running.

        Both evidence sets are cleared, which is what makes a connection start
        from an empty slate: only what the device publishes **after** this
        marker may justify an entity or keep a retained config on the broker.

        ``_live_topics`` is cleared here as well, and that is deliberate.  It is
        the keep-set the prune compares against, so clearing it turns the prune
        from "objects seen at any point in this process" into "objects this
        connection re-declared **after** announcing itself".  Anything the
        device published *before* ``attributes`` is therefore treated exactly
        like a leftover from an earlier connection, which is what the ordering
        on the wire says it is: measured on four units, ``switch/<dev>/config``
        arrives ~0.2 s **before** ``attributes`` and is never re-published
        afterwards, while ``number`` / ``select`` / ``button`` all are, within
        ~1.5 s of it.

        This is only safe because our **own** patched-payload echoes are now put
        back into ``_live_topics`` (see ``_on_discovery_message``).  They used to
        be dropped there, which is why clearing the set here once shrank the
        keep-set to the unpatched objects and deleted ``switch``, ``ems_mode``,
        ``power_ctrl`` and ``output_power`` - measured as 7 objects down to 2.

        Clearing the sets is not enough to make the page follow the device,
        though: the rows the previous connection justified have to go as well.
        :meth:`_async_reset_control_page` empties them immediately, which is the
        behaviour this marker exists for.
        """
        if getattr(msg, "retain", True) is not False:
            return
        self._seen_objects.clear()
        self._live_topics.clear()
        _LOGGER.debug(
            "New connection announced on %s; object report and keep sets reset",
            msg.topic,
        )

        # Everything that happens next is installed **synchronously**, before the
        # task gets a chance to yield: a config the device publishes while the
        # clear is in flight must be recorded (``_reset_payloads``) instead of
        # being deleted by a clear that has no way to bring it back.
        self._cancel_reset()
        targets = frozenset(
            f"{DISCOVERY_PREFIX}/{path}/config"
            for path, _capability in _capability_objects(self.dev_id)
            if path not in self._removed
        )
        self._reset_topics = targets
        self._reset_payloads = {}
        self._resetting = True
        self._reset_task = self.hass.async_create_task(
            self._async_reset_control_page(targets),
            f"{DISCOVERY_PREFIX} clear {self.dev_id} control page",
        )

    async def _async_reset_control_page(self, targets: frozenset[str]) -> None:
        """Empty the Control page, then keep only what the device re-declares.

        A live ``attributes`` is the firmware saying "new connection".  The
        Control page is a mirror of *one* connection's objects, so it is emptied
        right away: every object in *targets* loses its retained config, and Home
        Assistant's MQTT integration removes the entity together with it.  The
        device then publishes its own set, and each config that arrives creates a
        fresh entity - the page fills up in exactly the order the firmware talks,
        which is what makes an MQTT -> MQTTS switch visible instead of a stale
        mixture of both links.

        The one race this cannot avoid is a config that arrives **while** the
        clear is running: Home Assistant creates the entity, the empty payload we
        had already published deletes it again, and the device has no reason to
        publish it a second time.  ``_reset_payloads`` holds those payloads, and
        they are replayed here once the clear is finished, so a working control
        can never be lost to the ordering.

        ``switch`` is excluded: it lives in ``_removed`` and is answered with an
        empty payload on every publish, so withdrawing it here would only
        duplicate that publish.
        """
        try:
            for topic in sorted(targets):
                await self._async_withdraw(topic)

            payloads = self._reset_payloads
            self._reset_payloads = {}
            self._resetting = False
            for topic, text in sorted(payloads.items()):
                await self._async_readd_config(topic, text)

            if targets:
                _LOGGER.warning(
                    "Cleared %d Control object(s) of %s on its new connection; "
                    "%d of them were re-declared while clearing and restored",
                    len(targets),
                    self.dev_id,
                    len(payloads),
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - clearing is never worth breaking setup
            _LOGGER.debug("Clearing the Control page failed", exc_info=True)
        finally:
            # Only clear the state if it is still *this* pass.  A newer
            # ``attributes`` replaces the task, and the cancelled one finishing
            # afterwards must not drop the reference to its successor - that
            # would leave a task nothing can cancel at unload, and it would also
            # wipe the topic set the newer pass is using.
            if self._reset_task is asyncio.current_task():
                self._reset_task = None
                self._resetting = False
                self._reset_topics = frozenset()

    async def _async_readd_config(self, topic: str, text: str) -> None:
        """Restore a config the device published while the page was cleared.

        The payload is the device's own, re-rendered through the same patches the
        normal path applies, so a restored entity is indistinguishable from one
        that simply arrived after the clear.
        """
        path = _object_path(topic)
        if path is None:
            return
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            return
        if not isinstance(payload, dict):
            return

        patch = self._patches.get(path)
        if patch is not None:
            patch(self.dev_id, payload)
        _patch_availability(self.dev_id, payload)

        rendered = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        self._mark_own_publish(topic)
        try:
            await mqtt_util.async_publish(
                self.hass, topic, rendered, qos=1, retain=True
            )
        except Exception:  # noqa: BLE001 - never break the entry on a publish error
            self._own_publishes.pop(topic, None)
            _LOGGER.warning(
                "Unable to restore discovery config on %s", topic, exc_info=True
            )
            return

        # The device really did publish it on this connection, so the prune must
        # count it as evidence rather than as a leftover.
        self._live_topics.add(topic)
        _LOGGER.debug("Restored discovery config on %s after the clear", topic)

    @callback
    def async_shutdown(self) -> None:
        """Stop watching discovery topics."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _is_removed(self, path: str) -> bool:
        """True when *path* names an object we delete on sight.

        The set is built per node id, because the same physical unit can hold
        retained configs under more than one prefix - measured: an entry named
        ``MSA-4162A0211FDE`` also carried a full ``RMI-4162A0211FDE`` set.  Only
        ``path in self._removed`` was checked before, so every object under the
        ghost node slipped through and its entities came back on each start.

        Matching is by **path shape**, with the node id taken from the path
        itself and required to be one of this unit's own ids, so a path belonging
        to another device can never match.

        The 「维护」 buttons are **not** covered here - see
        :meth:`_is_stale_maintenance`, which only withdraws the copy a *retired*
        node id left behind; whether the current node's copy stays is decided by
        :meth:`_async_reset_control_page`, which empties the page on every live
        ``attributes`` and lets the device's own publishes rebuild it.
        """
        if path in self._removed:
            return True
        node = path.split("/")[1] if path.count("/") >= 1 else None
        if node is None or node == self.dev_id:
            return False
        if node not in self._node_ids:
            return False
        # Re-test the same shape under this unit's own id: whatever we delete for
        # the entry's serial is also deleted when the ghost node carries it.
        component, _, rest = path.partition("/")
        _, _, suffix = rest.partition("/")
        candidate = f"{component}/{self.dev_id}" + (f"/{suffix}" if suffix else "")
        return candidate in self._removed

    @callback
    def _is_stale_maintenance(self, path: str) -> bool:
        """True when a 「维护」 object belongs to a **retired** registration.

        The three 「维护」 buttons - 重启设备 / 恢复出厂 / 重置蓝牙PIN码 - are
        the one conditional case in this module, because the integration has no
        ``button`` platform and the only source is the firmware's own discovery
        object.  Whether the object should exist is decided by exactly the rule
        the rest of the integration uses: **did the current connection announce
        it live?**

        That rule is applied in two places, and deliberately not here:

        * a **live** publish is kept - the unit really implements the action, so
          Home Assistant's MQTT integration is allowed to create the entity and
          the Control card offers the row;
        * **absence** is decided by :meth:`_async_prune`, which needs live
          evidence for the connection and ``PRUNE_CONFIRMATIONS`` successive
          misses before it withdraws a config.  Together with
          :meth:`_purge_orphan_entities` that also drops the registry row.

        This test therefore only answers the one question that can be decided
        from the path alone: **is this copy left over from a node id this entry
        no longer uses?**  A ghost node's payload describes an earlier
        registration, so it is always stale.  The unit's own node id is never
        treated as stale here, and neither is another device's.

        Answering "was it retained" instead was tried and is wrong: the broker
        replays retained configs to every new subscriber, so a unit that
        published the objects live *before* Home Assistant subscribed looks
        identical to a zombie.  Deleting on that signal wiped three working
        configs - measured on ``GLQ-4160A0219B93``, whose ``.../reboot/config``
        was deleted 159 ms after being delivered even though that same unit had
        announced all three objects live.
        """
        if _maintenance_suffix(path) is None:
            return False
        parts = path.split("/")
        node = parts[1] if len(parts) > 1 else None
        # ``node not in self._node_ids`` means another physical unit, which this
        # patcher must never touch even though its subscription patterns would
        # not have delivered the message in the first place.  Same guard as
        # ``_is_removed``.
        return node is not None and node != self.dev_id and node in self._node_ids

    @callback
    def _report_object(self, path: str, live: bool) -> None:
        """Tell the listener that a discovery object exists for this device.

        Only a **live** publish counts as a capability.  The broker replays every
        retained config to each new subscriber, so a config that merely came
        back was published by some earlier connection - possibly days ago, by a
        different firmware build, or over MQTTS by a unit that now links over
        plain MQTT.  Using it as proof is what left ``factory_reset``,
        ``reset_ble_pin_code`` and the ``switch`` object on a device that
        publishes none of them: they were patched onto the broker once and
        replayed on every start ever since.

        The object is still patched when it is replayed (that keeps the broker
        consistent), but it no longer grants an entity.
        """
        if not live:
            return
        if path in self._seen_objects:
            return
        self._seen_objects.add(path)

        if self.on_object is None:
            return
        # Resolve the capability from the very table the cleanup uses, so both
        # directions agree.  Deriving it from ``parts[2]`` only worked for the
        # 5-level objects and silently ignored ``switch`` (which is addressed as
        # ``switch/<dev_id>``); and the retired ``MI-`` node id never matches
        # that table, so a ghost config cannot justify a ghost entity.
        capability = dict(_capability_objects(self.dev_id)).get(path)
        if capability is None:
            return
        self.on_object(capability, True)

    @callback
    def _on_discovery_message(self, msg: Any) -> None:
        """Rewrite or delete a firmware discovery payload when it is not right."""
        path = _object_path(msg.topic)
        if path is None:
            return

        node = _node_id(msg.topic)
        if node is not None:
            # Key by node and *path* together (``<node>|<path>``) so the node can
            # be recovered exactly.  A plain ``/`` join is ambiguous - ``path``
            # already contains ``/`` - and splitting it back apart silently
            # produced an empty stale list, which is why nothing was ever pruned.
            self._object_topics[f"{node}|{path}"] = msg.topic

        # ``retain`` separates the two kinds of delivery: True is the broker
        # playing back what it already had, False is this connection publishing
        # something new.  Only the second may justify an entity.
        live = getattr(msg, "retain", True) is False
        text = mqtt_util.payload_to_text(msg.payload)
        if live and text is not None and self._resetting and msg.topic in self._reset_topics:
            # A config that arrived while the page was being cleared.  Home
            # Assistant is creating the entity for it and the empty payload the
            # clear already published is about to delete it again, so the
            # device's own text is kept here and replayed when the clear is
            # done - see ``_async_reset_control_page``.  Recorded **before** the
            # own-publish test on purpose: our own echo is a valid config too
            # and restoring it is harmless, while missing a real one costs a
            # working row until the next connection.
            self._reset_payloads[msg.topic] = text
        if live and self._is_own_publish(msg.topic):
            # The echo of a payload this integration wrote.  It says nothing
            # about what the device implements, so it is neither proof of a
            # capability nor a reason to *create* an object.
            #
            # It is, however, still an object that exists: ``_async_republish``
            # only ever writes the corrected copy of something the device
            # published, so the topic must stay in the keep-set or the prune
            # will delete the very payload we just fixed.  Leaving it out was a
            # real bug - after a device re-announced itself, the patched
            # objects (``switch``, ``ems_mode``, ``power_ctrl``,
            # ``output_power``) all fell out of the keep-set and were removed
            # from the broker, measured as a 7 -> 2 drop.
            #
            # A deletion echo is the opposite case and must not be kept - the
            # empty payload check below is what tells them apart.
            if text:
                self._live_topics.add(msg.topic)
            return
        if live:
            self._live_topics.add(msg.topic)

        # An empty payload is how a retained config gets deleted - either by us
        # a moment ago or by somebody else.  Nothing left to do, and skipping
        # early also keeps the echo of our own deletion out of the JSON parser.
        if text is None:
            return

        if self._is_removed(path):
            self.hass.async_create_task(self._async_remove(msg.topic))
            return

        # A 「维护」 object under a **retired** node id is withdrawn on sight.
        # The current node id is deliberately not touched here: whether its copy
        # should stay is decided by the prune, which needs live evidence for the
        # connection (see ``_is_stale_maintenance``).
        if self._is_stale_maintenance(path):
            self.hass.async_create_task(self._async_remove(msg.topic))
            return

        # Only the entry's own node id may be patched and only it may justify a
        # capability.  A ghost node's retained payload describes some earlier
        # registration of this unit, so repairing it would keep that registration
        # alive - the opposite of what the cleanup is for.  It is left to the
        # prune, which deletes it once this connection has proven the unit links
        # under its current id.
        if _node_id(msg.topic) != self.dev_id:
            return

        self._report_object(path, live)

        patch = self._patches.get(path)
        if patch is None:
            return

        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            _LOGGER.warning("Ignoring non JSON discovery payload on %s: %s", msg.topic, text)
            return

        if not isinstance(payload, dict):
            return

        # Both patches must run - no short circuit, they touch different keys.
        changed = patch(self.dev_id, payload)
        changed = _patch_availability(self.dev_id, payload) or changed
        if not changed:
            # Already compliant, or this is the echo of our own correction.
            return

        rendered = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        self.hass.async_create_task(self._async_republish(msg.topic, rendered))

    @callback
    def _is_own_publish(self, topic: str) -> bool:
        """True when ``topic`` is the echo of a payload we just wrote.

        Consumed on first match: one publish produces at most one echo.  Expired
        entries are dropped rather than trusted, because a broker that does not
        echo would otherwise leave the guard armed forever and hide the device's
        own next publish of that topic.
        """
        deadline = self._own_publishes.pop(topic, None)
        return deadline is not None and time.monotonic() < deadline

    @callback
    def _mark_own_publish(self, topic: str) -> None:
        """Remember that the next live delivery on ``topic`` is ours."""
        self._own_publishes[topic] = time.monotonic() + OWN_PUBLISH_GRACE_SECONDS

    async def _async_republish(self, topic: str, payload: str) -> None:
        """Publish the corrected payload, retained so it survives HA restarts."""
        self._mark_own_publish(topic)
        try:
            await mqtt_util.async_publish(self.hass, topic, payload, qos=1, retain=True)
        except Exception:  # noqa: BLE001 - never break the entry on a publish error
            self._own_publishes.pop(topic, None)
            _LOGGER.warning("Unable to patch discovery payload on %s", topic, exc_info=True)
            return

        _LOGGER.info("Patched MQTT discovery payload on %s", topic)

    async def _async_remove(self, topic: str) -> None:
        """Delete a stale retained discovery config.

        An empty retained payload is the documented way to remove a discovery
        message from the broker; the topic then simply does not exist any more
        and drops out of the device's discovery topic set.
        """
        self._mark_own_publish(topic)
        try:
            await mqtt_util.async_publish(self.hass, topic, "", qos=1, retain=True)
        except Exception:  # noqa: BLE001 - never break the entry on a publish error
            self._own_publishes.pop(topic, None)
            _LOGGER.warning("Unable to remove stale discovery config on %s", topic, exc_info=True)
            return

        # WARNING, like the prune summary: a custom integration gets no INFO in
        # the default log level, and this is the one line that proves an entity
        # was taken off the broker rather than merely being hidden.
        _LOGGER.warning("Removed stale MQTT discovery config on %s", topic)

    async def _async_withdraw(self, topic: str) -> None:
        """Withdraw a config the page clear is emptying.

        Same mechanism as :meth:`_async_remove` - an empty retained payload is
        what deletes a discovery object, and Home Assistant's MQTT integration
        removes the entity with it - but at ``INFO``: a reconnect legitimately
        empties and rebuilds these rows, so ``WARNING`` per object would read
        like a fault on a unit that is working exactly as intended.  The caller
        logs the summary line instead.
        """
        self._mark_own_publish(topic)
        try:
            await mqtt_util.async_publish(self.hass, topic, "", qos=1, retain=True)
        except Exception:  # noqa: BLE001 - never break the entry on a publish error
            self._own_publishes.pop(topic, None)
            _LOGGER.warning(
                "Unable to withdraw discovery config on %s", topic, exc_info=True
            )
            return

        _LOGGER.info("Withdrew MQTT discovery config on %s", topic)

    # ------------------------------------------------------------------
    # pruning stale retained configs
    # ------------------------------------------------------------------
    @callback
    def async_schedule_prune(self, source: Callable[[], int]) -> None:
        """Delete the retained configs this connection did not publish.

        The rule is the device's own behaviour, not the ``supported_topics`` list:
        when the firmware connects it publishes **its whole discovery topic set**
        in one burst, and that burst - not the list - is what Home Assistant should
        mirror.  The list is demonstrably incomplete (it omits objects the device
        really does publish), so using it as the keep-set dropped working entities
        while keeping dead ones.

        Everything the burst did not include is therefore left over from an
        earlier connection: the broker keeps retained configs forever and replays
        them to every new subscriber, so without this a feature the firmware
        dropped keeps its entities forever, and a retired node id (``MI-<SN>``)
        comes back on every single restart.

        ``source`` yields the connection number.  Deduplication happens
        *synchronously* because the caller is a coordinator listener that fires
        every second: without the early return, one sleeping prune task per update
        would pile up.
        """
        try:
            session = source()
        except Exception:  # noqa: BLE001 - a caller bug must not break setup
            return
        if self._prune_pending or self._pruned_session == session:
            return
        self._prune_pending = True
        self._prune_task = self.hass.async_create_task(
            self._async_prune(source, session),
            f"{DISCOVERY_PREFIX} prune stale configs for {self.dev_id}",
        )

    async def _async_prune(self, source: Callable[[], int], session: int) -> None:
        """Wait for the connect burst to settle, then delete what it left out."""
        handed_over = False
        try:
            await asyncio.sleep(PRUNE_DELAY_SECONDS)
            if source() != session:
                # The device connected while we were waiting, so the evidence this
                # pass would use belongs to a different connection.  Hand over to
                # a fresh pass - simply returning would lose it for good, because
                # the new connection's own scheduling attempt was rejected by
                # ``_prune_pending`` while this task was still alive.
                handed_over = True
                self._prune_task = None
                self._prune_pending = False
                self.async_schedule_prune(source)
                return
            if not self._live_topics:
                # Nothing was published live, so the device is not connected and
                # every config here came from the broker's replay.  Absence of a
                # live publish proves nothing about the device - deleting on it
                # would wipe a working setup the moment it went offline.
                #
                # This must return **without** marking the session handled.  Doing
                # so was a real bug: a connection whose evidence had not arrived
                # inside ``PRUNE_DELAY_SECONDS`` was recorded as "already pruned",
                # so the pass never ran again for that session and nothing was
                # ever deleted - measured as zero occurrences of the "Pruned"
                # summary across 40 000 log lines.  ``_prune_pending`` is cleared
                # by the ``finally`` below, so the next coordinator tick
                # reschedules and the pass retries until the burst arrives.
                _LOGGER.debug(
                    "No live discovery config seen yet for %s, deferring prune",
                    self.dev_id,
                )
                return

            # Mark this connection as handled only once the pass can actually act
            # on its evidence, so an offline device cannot schedule a fresh pass
            # on every tick while a connected one is never starved.
            self._pruned_session = session

            # What the device itself announced this connection is the keep-set.
            live = set(self._live_topics)

            # Now that there is real evidence, drop the registry rows of the
            # objects this connection did **not** announce.  This is the only
            # moment the decision can be made correctly: 设备开关 goes
            # unconditionally, while a 「维护」 button row is kept whenever its
            # ``/config`` is in ``live`` - that unit really implements the
            # action and the Control card is expected to offer the row.
            self._purge_orphan_entities(live)
            # Only objects this integration has *decided to delete* may be
            # deleted here.  This deliberately is NOT ``_capability_objects()``:
            # those are the Control-page objects, and their fate is decided
            # instantly by ``_async_reset_control_page`` on every live
            # ``attributes`` - a row the newest connection did not re-declare is
            # already gone long before this pass runs.  Repeating that decision
            # here would delete on *silence* instead of on a marker, and silence
            # is exactly what an offline or slow unit looks like.
            #
            # Everything already in ``_removed`` is deleted on sight by
            # ``_is_removed()``, so this pass only has real work left to do for
            # objects that never arrive at all; listing ``_removed`` here keeps
            # it a harmless safety net instead of a foot-gun.  Anything else on
            # the discovery topic belongs to the firmware
            # (``sensor/<SN>/soc``, ``sensor/<SN>/bat_p``, ...) and is none of
            # our business - those entities are the device's own and must
            # survive.
            managed = set(self._removed) | set(_maintenance_objects(self.dev_id))
            retired_nodes = set(_legacy_node_ids(self.dev_id))

            stale: list[str] = []
            for key, topic in sorted(self._object_topics.items()):
                if topic in live:
                    # The device published this object on this very connection.
                    continue
                node, _, path = key.partition("|")
                if not (node in retired_nodes or (node == self.dev_id and path in managed)):
                    continue
                # A single silent connection is not proof that the object is gone.
                # See ``PRUNE_CONFIRMATIONS``: the same unit was measured
                # publishing 2 objects on one connection and 7 on the next, so
                # deleting on the first miss removed a working ``switch``.
                misses = self._missing.get(topic, 0) + 1
                self._missing[topic] = misses
                if misses < PRUNE_CONFIRMATIONS:
                    continue
                stale.append(topic)

            removed = 0
            for topic in stale:
                await self._async_remove(topic)
                self._missing.pop(topic, None)
                removed += 1

            # Anything that came back this connection stops counting as missing.
            for topic in live:
                self._missing.pop(topic, None)

            # The evidence belonged to the connection just handled.  Clearing it
            # means the next connection is judged only on what it publishes, so a
            # reconnect that dropped objects loses the entities they justified.
            self._live_topics.clear()

            _LOGGER.warning(
                "Pruned %d stale discovery configs for %s (connection %d, "
                "%d objects published live: %s)",
                removed,
                self.dev_id,
                session,
                len(live),
                ", ".join(sorted(live)),
            )
        except asyncio.CancelledError:
            # Shutdown, reload or a superseding pass cancelled us while sleeping.
            # Nothing was deleted, and the flags are left to whoever cancelled us.
            raise
        except Exception:  # noqa: BLE001 - pruning is never worth breaking setup
            _LOGGER.debug("Pruning discovery configs failed", exc_info=True)
        finally:
            if not handed_over:
                self._prune_task = None
                self._prune_pending = False


__all__ = [
    "PHASE_COMMAND_TEMPLATE",
    "FirmwareDiscoveryPatcher",
]
