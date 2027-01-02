"""Fixed, public fault labels shared by the local panel and desktop clients."""

from typing import NamedTuple


class Fault(NamedTuple):
    kind: str
    identity: object
    label: str


BOX = {
    "box_start": "Service",
    "box_heat": "Heating",
    "box_feed": "Feed",
    "box_settle": "Feed",
    "box_cut": "Cut",
    "box_withdraw": "Unload",
    "box_clear": "Unload",
    "box_purge": "Purge",
    "box_return": "Return",
    "box_done": "Service",
    "box_eject": "Eject",
    "box_eject_settle": "Eject",
    "box_insert_wait": "Insertion",
    "box_insert": "Insertion",
    "box_insert_back": "Parking",
    "box_insert_settle": "Parking",
    "priming": "Prime",
    "end_parking": "Parking",
    "end_cutting": "Cut",
    "end_withdrawing": "Unload",
    "end_clear": "Unload",
    "end_return": "Return",
    "runout_wait": "Runout recovery",
    "spare_wait": "Spare check",
    "draining": "Tail removal",
    "cleared": "Tail removal",
    "parking": "Parking",
    "cutting": "Cut",
    "unloading": "Unload",
    "loading": "Feed",
    "stabilizing": "Path check",
    "material_wait": "Heating",
    "purging": "Purge",
    "returning": "Return",
    "restoring": "Return",
    "restored": "Resume",
    "printing": "Print",
}
PREPARATION = {
    "preflight": "Job check",
    "clear": "Bed preparation",
    "bed-heating": "Bed heating",
    "home": "Homing",
    "tram": "Z tilt",
    "home-z": "Z homing",
    "mesh": "Bed mesh",
    "entry": "Station approach",
    "feed": "Initial feed",
    "start": "Print start",
}


def faults(service, stats):
    # Never interpolate a reason, filename, profile, ticket or external label.
    colour = service.get("colour") or {}
    feed = service.get("feed") or {}
    preparation = service.get("preparation") or {}
    if colour.get("phase") == "fault" or feed.get("phase") == "fault":
        if colour.get("phase") == "fault":
            step = BOX.get(colour.get("fault_phase"))
            slot = colour.get("fault_slot")
            key = colour.get("fault_id")
        else:
            step = "Feed"
            slot = service.get("slot")
            key = service.get("feed_fault_id")
        prefix = "Box"
        if slot in ("slot0", "slot1", "slot2", "slot3"):
            prefix += f" lane {int(slot[-1]) + 1}"
        label = f"{prefix} - {step} stopped" if step else f"{prefix} service stopped"
        yield Fault("box", key, label)
    if preparation.get("phase") == "fault":
        step = PREPARATION.get(preparation.get("step"), "Preparation")
        yield Fault("preparation", service.get("preparation_fault_id"), step + " stopped")
    if stats.get("state") == "error" and all(
        op.get("phase") != "fault" for op in (colour, feed, preparation)
    ):
        yield Fault("print", stats.get("total_duration"), "Print stopped - Check printer")
