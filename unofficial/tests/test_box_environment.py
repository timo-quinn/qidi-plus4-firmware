"""Retained Box sensor validity and isolated cold fan output checks."""

from types import SimpleNamespace

import pytest

from unofficial.handover import box_environment as env


@pytest.fixture
def rig(monkeypatch):
    clock = [11.0]
    mcu = SimpleNamespace(estimated_print_time=lambda t: t + 100)
    events = []
    hooks = {}

    def pin(kind, name):
        assert kind == "digital_out" and name in {"mcu_box1:PA4", "mcu_box1:PA5", "mcu_box1:PA6"}
        return SimpleNamespace(
            get_mcu=lambda: mcu,
            setup_start_value=lambda a, b: events.append((name, a, b)),
            setup_max_duration=lambda limit: events.append((name, limit)),
            set_digital=lambda t, v: events.append((name, t, v)),
        )

    box = SimpleNamespace(changed=7)
    status = {"online": True, "path_occupied": False, "present": [False] * 4}
    box.get_status = lambda now: status
    mutex = SimpleNamespace(held=False)
    mutex.test = lambda: mutex.held
    mutex.lock = lambda: setattr(mutex, "held", True)
    mutex.unlock = lambda *_: setattr(mutex, "held", False)
    objects = {
        "pins": SimpleNamespace(setup_pin=pin),
        "gcode": SimpleNamespace(get_mutex=lambda: mutex),
        "plus4_box box1": box,
        "mcu mcu_box1": mcu,
        "webhooks": SimpleNamespace(register_endpoint=hooks.__setitem__),
    }
    values = {}

    def add(key):
        sensor = SimpleNamespace()
        sensor.setup_callback = lambda cb: setattr(sensor, "callback", cb)
        target = {}
        obj = SimpleNamespace(
            sensor=sensor,
            get_status=lambda t: dict(target),
            temperature_callback=lambda t, v: target.update(temperature=v),
        )
        objects[key] = obj
        values[key] = target

    for key in (
        "temperature_sensor box1",
        "temperature_sensor heater_temp_a_box1",
        "temperature_sensor heater_temp_b_box1",
    ):
        add(key)
    aht = objects["temperature_sensor box1"].sensor
    aht.report_time = 30
    aht.is_calibrated = True
    air = {"temperature": 22, "humidity": 40}
    aht.get_status = lambda t: dict(air)
    objects["aht10 box1"] = aht
    reactor = SimpleNamespace(monotonic=lambda: clock[0], pause=lambda t: clock.__setitem__(0, t))
    printer = SimpleNamespace(
        lookup_object=objects.__getitem__,
        get_reactor=lambda: reactor,
        get_state_message=lambda: ("", "ready"),
    )
    device = SimpleNamespace(instance="unit", slot=None)
    monkeypatch.setattr(env.printing, "idle", lambda p: True)

    def activate(enabled=True):
        monitor = env.Environment(printer, device, enabled)
        for k in values:
            objects[k].sensor.callback(111, 22)
        return monitor

    def pulse(fan="A", **options):
        params = {"instance": "unit", "sample": clock[0], "fan": fan}
        params.update(options)
        replies = []
        hooks["plus4/box_air"](
            SimpleNamespace(
                get_str=params.__getitem__,
                get_float=params.__getitem__,
                send=replies.append,
                error=ValueError,
            )
        )
        return replies[0]

    return SimpleNamespace(**locals())


def test_live_telemetry_checks_callback_age_and_failed_aht_measurements(rig):
    monitor = rig.activate(False)
    assert not rig.events and not rig.hooks
    sample = monitor.samples.pop("a")
    assert monitor.status(11)["sensors"]["a"] == "pending"
    assert monitor.status(13)["sensors"]["a"] == "stale"
    monitor.samples["a"] = sample
    assert monitor.status(11)["sensors"] == {"air": "ok", "a": "ok", "b": "ok"}
    probe = rig.objects["temperature_sensor heater_temp_a_box1"]
    assert probe.get_status(11)["temperature"] == 22
    assert probe.get_status(13)["temperature"] is None
    assert monitor.status(13)["sensors"]["a"] == "stale"
    probe.sensor.callback(113, 24)
    assert probe.get_status(13)["temperature"] == 24
    assert probe.get_status(11)["temperature"] is None
    assert rig.aht.get_status(41)["humidity"] == 40
    assert rig.aht.get_status(44)["humidity"] is None
    rig.air.update(temperature=0, humidity=0)
    assert monitor.status(12)["sensors"]["air"] == "invalid"
    assert rig.objects["temperature_sensor box1"].get_status(12)["temperature"] is None
    rig.air.update(temperature=22, humidity=0)
    assert rig.aht.get_status(12)["humidity"] == 0
    rig.aht.is_calibrated = False
    assert rig.aht.get_status(12)["humidity"] is None


@pytest.mark.parametrize(("fan", "pin"), [("A", "PA4"), ("B", "PA5"), ("BOARD", "PA6")])
def test_air_pulse_is_bounded(rig, fan, pin):
    service = rig.activate()
    assert len(rig.events) == 6 and all(e[1:] in ((0, 0), (2.0,)) for e in rig.events)
    assert rig.pulse(fan) == {"queued": fan}
    assert rig.events[6:] == [("mcu_box1:" + pin, 111.25, 1), ("mcu_box1:" + pin, 112.25, 0)]
    assert not rig.mutex.held and service.status(rig.clock[0])["cooldown"]
    with pytest.raises(ValueError):
        rig.pulse(fan)
    assert len(rig.events) == 8


@pytest.mark.parametrize(
    "case",
    [
        "hot",
        "hot-air",
        "stale",
        "offline",
        "unsettled",
        "loaded",
        "path",
        "clock",
        "instance",
        "invalid",
        "busy",
        "mutex",
        "fault",
        "divergent",
    ],
)
def test_rejected_air_test_never_queues_outputs(rig, case, monkeypatch):
    rig.activate()
    options = {}
    if case == "hot":
        rig.objects["temperature_sensor heater_temp_b_box1"].sensor.callback(111, 35)
    if case == "divergent":
        rig.objects["temperature_sensor heater_temp_b_box1"].sensor.callback(111, 31)
    if case == "hot-air":
        rig.air["temperature"] = 38
    if case == "stale":
        rig.clock[0] += 2
    if case == "offline":
        rig.status["online"] = False
    if case == "unsettled":
        rig.box.changed = 10
    if case == "loaded":
        rig.status["present"][3] = True
    if case == "path":
        rig.status["path_occupied"] = True
    if case == "clock":
        options["sample"] = 8
    if case == "instance":
        options["instance"] = "other"
    if case == "invalid":
        options["fan"] = "BOTH"
    if case == "busy":
        monkeypatch.setattr(env.printing, "idle", lambda p: False)
    if case == "mutex":
        rig.mutex.held = True
    if case == "fault":
        rig.printer.get_state_message = lambda: ("", "shutdown")
    with pytest.raises(ValueError):
        rig.pulse(**options)
    assert len(rig.events) == 6 and rig.mutex.held == (case == "mutex")
