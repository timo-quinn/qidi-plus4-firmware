"""Virtual Klipper host with no serial ports, pin writes or G-code dispatch."""

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from unofficial.box import plus4_box, plus4_box_air, plus4_box_drive, plus4_box_rfid


class Command:
    def __init__(self, **params):
        self.params = params
        self.responses = []

    error = ValueError

    def get(self, key):
        return self.params[key]

    def get_command_parameters(self):
        return self.params

    def get_int(self, key, minval, maxval):
        value = int(self.params[key])
        if not minval <= value <= maxval:
            raise ValueError("outside limits")
        return value

    def respond_info(self, message):
        self.responses.append(message)


@pytest.fixture
def bench():
    registrations = {}
    events = {}
    buttons = Mock()
    clock = SimpleNamespace(now=10)
    states = {"print_stats": "standby", "idle_timeout": "Ready"}
    gcode = SimpleNamespace(
        register_mux_command=lambda name, key, value, callback, desc: registrations.update(
            {(name, key, value): callback}
        )
    )
    objects = {
        "gcode": gcode,
        "print_stats": SimpleNamespace(get_status=lambda _: {"state": states["print_stats"]}),
        "idle_timeout": SimpleNamespace(get_status=lambda _: {"state": states["idle_timeout"]}),
        "toolhead": Mock(),
    }
    printer = SimpleNamespace(
        register_event_handler=events.__setitem__,
        lookup_object=objects.get,
        load_object=lambda cfg, kind: {"buttons": buttons}[kind],
        get_reactor=lambda: SimpleNamespace(monotonic=lambda: clock.now),
        config_error=ValueError,
    )
    config = SimpleNamespace(
        get_name=lambda: "plus4_box box1", get_printer=lambda: printer, error=ValueError
    )
    box = objects["plus4_box box1"] = plus4_box.load_config_prefix(config)
    pins, sample = buttons.register_buttons.call_args.args
    return SimpleNamespace(
        events=events,
        objects=objects,
        box=box,
        sample=sample,
        printer=printer,
        pins=pins,
        clock=clock,
        states=states,
        commands=registrations,
    )


@pytest.fixture
def air(bench):
    pins = bench.objects["pins"] = Mock()

    def output(kind, name):
        assert kind == "digital_out" and name in ("mcu_box1:PA4", "mcu_box1:PA5", "mcu_box1:PA6")
        pin = Mock()
        pin.get_mcu.return_value.estimated_print_time.return_value = 100.0
        return pin

    pins.setup_pin.side_effect = output
    config = SimpleNamespace(
        get_name=lambda: "plus4_box_air box1",
        get_printer=lambda: bench.printer,
        error=ValueError,
        getsection=lambda _: {"serial": "/dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO-if00"},
        has_section=lambda key: key == "plus4_box box1",
        get_prefix_sections=lambda key: [],
    )
    bench.events["klippy:ready"]()
    bench.sample(1, 63)
    for side in "ab":
        sensor = bench.objects[f"temperature_sensor heater_temp_{side}_box1"] = Mock()
        sensor.get_status.return_value = {"temperature": 21}
    return plus4_box_air.load_config_prefix(config)


@pytest.mark.parametrize("fan", ["A", "B", "BOARD"])
def test_one_fixed_cold_air_pulse_and_shared_cooldown(air, fan):
    cmd = Command(BOX="box1", FAN=fan, CONFIRM="COLD_EMPTY")
    air.pulse(cmd)
    with pytest.raises(ValueError, match="Wait"):
        air.pulse(cmd)
    for key, output in air.outputs.items():
        output.setup_start_value.assert_called_once_with(0, 0)
        output.setup_max_duration.assert_called_once_with(2.0)
        assert output.set_digital.call_args_list == (
            [call(100.25, 1), call(101.25, 0)] if key == fan else []
        )


@pytest.mark.parametrize(
    "bits,temperature,params",
    [
        (62, 20, {}),
        (47, 20, {}),
        (63, 35, {}),
        (63, float("nan"), {}),
        (63, 0, {}),
        (63, True, {}),
        (63, 22, {"FAN": "PA3"}),
        (63, 22, {"CONFIRM": "OK"}),
        (63, 22, {"TIME": "30"}),
    ],
)
def test_box_air_refusals_never_write(bench, air, bits, temperature, params):
    bench.sample(2, bits)
    bench.objects["temperature_sensor heater_temp_b_box1"].get_status.return_value = {
        "temperature": temperature
    }
    with pytest.raises(ValueError):
        air.pulse(Command(**({"BOX": "box1", "FAN": "A", "CONFIRM": "COLD_EMPTY"} | params)))
    for output in air.outputs.values():
        output.set_digital.assert_not_called()


def test_lane_counters_preserve_a_swap_between_queries(bench):
    bench.events["klippy:ready"]()
    assert bench.box.get_status(0)["lane_changes"] is None
    bench.sample(1, 0b111110)
    before = bench.box.get_status(1)
    bench.sample(2, 0b011111)  # A removed and encoder edge
    bench.sample(3, 0b101110)  # A present again and path occupied
    after = bench.box.get_status(3)
    assert before["present"] == after["present"]
    assert before["lane_changes"] == [0, 0, 0, 0]
    assert after["lane_changes"] == [2, 0, 0, 0]
    bench.sample(4, 0b100000)
    assert bench.box.get_status(4)["lane_changes"] == [2, 1, 1, 1]
    bench.events["klippy:disconnect"]()
    assert bench.box.get_status(5)["lane_changes"] is None
    bench.events["klippy:ready"]()
    bench.sample(6, 0b111111)
    assert bench.box.get_status(6)["lane_changes"] == [0] * 4


def test_grouped_samples_insertion_and_disconnect(bench):
    assert bench.pins == [
        "mcu_box1:PA0",
        "mcu_box1:PB3",
        "mcu_box1:PA13",
        "mcu_box1:PA7",
        "^mcu_box1:PB1",
        "^mcu_box1:PB0",
    ]
    assert set(bench.commands) == {("PLUS_FOUR_BOX_STATUS", "BOX", "box1")}
    bench.events["klippy:ready"]()
    assert bench.box.get_status(0)["present"] == [None] * 4
    bench.sample(0, 0b111111)
    before = bench.box.get_status(0)
    bench.sample(1, 0b111110)
    bench.sample(2, 0b011110)
    bench.sample(3, 0b101110)
    after = bench.box.get_status(3)
    assert before["present"] == [False] * 4
    assert before["motion_edges"] == 0
    assert after["present"] == [True, False, False, False]
    assert after["path_occupied"] is True
    assert after["motion_edges"] == 2
    assert after["auto_insert"] is False
    cmd = Command()
    bench.commands["PLUS_FOUR_BOX_STATUS", "BOX", "box1"](cmd)
    assert "A=present B=empty" in cmd.responses[0]
    assert not bench.objects["toolhead"].mock_calls
    bench.events["klippy:shutdown"]()
    assert bench.box.get_status(4)["online"] is False
    assert bench.box.get_status(4)["present"] == [None] * 4


@pytest.fixture
def reader(bench):
    bench.events["klippy:ready"]()
    bench.sample(0, 0b111110)
    mcu = Mock()
    mcu.create_oid.return_value = 11
    spi = Mock()
    spi.get_mcu.return_value = mcu
    spi.get_oid.return_value = 7
    cfg = SimpleNamespace(
        get_name=lambda: "plus4_box_rfid reader1",
        get_printer=lambda: bench.printer,
        error=ValueError,
        get={"cs_pin": "mcu_box1:PC6", "spi_bus": "spi2"}.get,
        getboolean=lambda key, default: key == "retained_protocol",
    )
    driver = plus4_box_rfid.BoxReader(
        cfg, SimpleNamespace(MCU_SPI_from_config=lambda *args, **kw: spi)
    )
    return driver


def make_spi_reader(bench, reader_id, cs):
    cfg = SimpleNamespace(
        get_name=lambda: f"plus4_box_rfid reader{reader_id}",
        get_printer=lambda: bench.printer,
        error=ValueError,
        get={"cs_pin": f"mcu_box1:{cs}", "spi_bus": "spi2"}.get,
        getboolean=lambda key, default: default,
    )
    spi, bus = Mock(), Mock()
    spi.get_oid.return_value = reader_id
    bus.MCU_SPI_from_config.return_value = spi
    reader = plus4_box_rfid.BoxReader(cfg, bus)
    bus.MCU_SPI_from_config.assert_called_once_with(cfg, 0, default_speed=1_000_000)
    assert not spi.mock_calls
    return reader


def test_two_independent_spi_readers_fixed_version_reads_only(bench):
    bench.events["klippy:ready"]()
    bench.sample(0, 63)
    for reader_id, cs in ((1, "PC6"), (2, "PC7")):
        reader = make_spi_reader(bench, reader_id, cs)
        spi = reader.spi
        scan = bench.commands["PLUS_FOUR_BOX_READER_ID", "READER", f"reader{reader_id}"]
        spi.spi_transfer.return_value = {"oid": reader_id, "response": b"\x00\xa1"}
        scan(Command())
        assert reader.get_status(10) == {"state": "identified", "version": 161}
        assert spi.spi_transfer.call_args_list == [call([0xEE, 0]), call([0xEE, 0])]
        spi.spi_transfer.return_value = {"oid": reader_id, "response": b"\xff\xff"}
        with pytest.raises(ValueError, match="Unrecognized"):
            scan(Command())
        assert reader.get_status(10) == {"state": "failed", "version": None}
        spi.get_mcu.assert_not_called()
        spi.spi_send.assert_not_called()


@pytest.mark.parametrize(
    "status",
    [None, {}, {"is_paused": True}, {"is_paused": None}, {"is_paused": 0}, {"is_paused": "False"}],
)
def test_pause_or_unknown_pause_state_blocks_spi_and_drive_while_standby(bench, status):
    bench.events["klippy:ready"]()
    bench.sample(0, 63)
    bench.objects["pause_resume"] = SimpleNamespace(get_status=lambda _: status)
    reader = make_spi_reader(bench, 1, "PC6")
    with pytest.raises(ValueError, match="pause"):
        reader.scan(Command())
    assert not reader.spi.mock_calls
    drive = Mock(printer=bench.printer, box="box1", commanded_pos=0)
    with pytest.raises(ValueError, match="pause"):
        plus4_box_drive.bench_move(
            drive, Command(STEPPER="plus4_lane0", CONFIRM="EMPTY_BOX", MOVE=1)
        )
    assert not drive.mock_calls


def test_pause_after_first_spi_sample_prevents_second_read(bench):
    bench.events["klippy:ready"]()
    bench.sample(0, 63)
    bench.objects["pause_resume"] = SimpleNamespace(
        get_status=Mock(side_effect=[{"is_paused": False}, {"is_paused": True}])
    )
    reader = make_spi_reader(bench, 1, "PC6")
    reader.spi.spi_transfer.return_value = {"oid": 1, "response": b"\x00\xa1"}
    with pytest.raises(ValueError, match="pause"):
        reader.scan(Command())
    reader.spi.spi_transfer.assert_called_once_with([0xEE, 0])
    assert reader.get_status(10) == {"state": "failed", "version": None}


@pytest.mark.parametrize(
    "reply", [None, {"oid": 7, "response": b"\x00\xa1"}, {"oid": 1, "response": b"\xa1"}]
)
def test_misdirected_or_truncated_spi_response(reply):
    spi = Mock()
    spi.get_oid.return_value = 1
    spi.spi_transfer.return_value = reply
    with pytest.raises(ValueError):
        plus4_box_rfid.version(spi)


def test_no_rfid_commands_on_mainline_without_extension(reader):
    reader.mcu.try_lookup_command.return_value = None
    with pytest.raises(ValueError, match="FM17550"):
        reader.configure()
    reader.mcu.add_config_cmd.assert_not_called()
    reader.mcu.lookup_query_command.assert_not_called()


def test_verified_pair_and_invalidated_tag_on_next_failure(bench, reader):
    reader.configure()
    reader.mcu.lookup_query_command.assert_called_once_with(
        plus4_box_rfid.READ, plus4_box_rfid.REPLY, oid=11, cq=reader.spi.get_command_queue()
    )
    assert reader.mcu.add_config_cmd.call_args_list == [
        call("config_fm17550 oid=11 spi_oid=7"),
        call("query_fm17550 oid=11 rest_ticks=0", on_restart=True),
    ]
    scan = bench.commands["PLUS_FOUR_BOX_RFID", "READER", "reader1"]
    good = {"oid": 11, "status": 1, "data": bytearray([99, 24, 1])}
    reader.query.send.side_effect = [good, good, good, {**good, "data": bytes([99, 24, 2])}]
    scan(Command())
    assert reader.get_status(0) == {"state": "verified", "material": 99, "color": 24}
    with pytest.raises(ValueError, match="disagree"):
        scan(Command())
    assert reader.get_status(0) == {"state": "failed", "material": None, "color": None}
    assert reader.query.send.call_count == 4
    assert not bench.objects["toolhead"].mock_calls


@pytest.mark.parametrize(
    "params",
    [
        None,
        {"oid": 6},
        {"oid": 11, "status": 0, "data": bytes([2, 1])},
        *(
            {"oid": 11, "status": 1, "data": payload}
            for payload in ("12", b"", b"\x01", b"\x00\x01", b"\x01\x19", b"\x64\x01")
        ),
    ],
)
def test_unknown_rfid_frames_rejected(params):
    with pytest.raises(ValueError):
        plus4_box_rfid.decode(11, params)


@pytest.mark.parametrize(
    "state,idle,bits,when",
    [
        ("printing", "Ready", 63, 0),
        ("paused", "Idle", 63, 0),
        ("standby", "Printing", 63, 0),
        ("standby", "Idle", 47, 0),
        ("standby", "Idle", 63, 9),
        (None, None, 63, 0),
    ],
)
def test_guard_blocks_before_query_or_movement(bench, reader, state, idle, bits, when):
    reader.configure()
    bench.states.update(print_stats=state, idle_timeout=idle)
    bench.sample(when, bits)
    with pytest.raises(ValueError):
        reader.scan(Command())
    reader.query.send.assert_not_called()
    drive = Mock(printer=bench.printer, box="box1", commanded_pos=0)
    with pytest.raises(ValueError):
        plus4_box_drive.bench_move(
            drive, Command(STEPPER="plus4_lane0", CONFIRM="EMPTY_BOX", MOVE=1)
        )
    assert not drive.mock_calls


@pytest.mark.parametrize("force_move", [False, True])
def test_only_guarded_drive_command_remains_for_box_lanes(force_move):
    names = [f"plus4_box_drive plus4_lane{i}" for i in range(16)]
    commands = ["SET_STEPPER_ENABLE", "STEPPER_BUZZ"]
    if force_move:
        commands.append("FORCE_MOVE")
    other = {"stepper_x": object(), "manual_stepper spare": object()}
    mux = {cmd: ("STEPPER", {**other, **dict.fromkeys(names, object())}) for cmd in commands}
    guarded = {name.split()[1]: plus4_box_drive.bench_move for name in names}
    mux["MANUAL_STEPPER"] = ("STEPPER", guarded.copy())
    for name in names:
        plus4_box_drive.restrict_lane(mux, name, ValueError)
    for cmd in commands:
        assert mux[cmd] == ("STEPPER", other)
    assert mux["MANUAL_STEPPER"] == ("STEPPER", guarded)


@pytest.mark.parametrize("unexpected", [None, ("STEPPER", {}), ("AXIS", {"lane": object()})])
def test_drive_rejects_unknown_klipper_registration(unexpected):
    mux = {"SET_STEPPER_ENABLE": ("STEPPER", {"lane": object()})}
    if unexpected:
        mux["STEPPER_BUZZ"] = unexpected
    with pytest.raises(ValueError, match="STEPPER_BUZZ"):
        plus4_box_drive.restrict_lane(mux, "lane", ValueError)


def test_drive_accepts_only_one_empty_bench_step_and_disables_after_fault(bench):
    bench.events["klippy:ready"]()
    drive = Mock(printer=bench.printer, box="box1", commanded_pos=0)
    args = {"STEPPER": "plus4_lane0", "CONFIRM": "EMPTY_BOX", "MOVE": 1}
    for bits in (None, 62):
        if bits is not None:
            bench.sample(0, bits)
        with pytest.raises(ValueError):
            plus4_box_drive.bench_move(drive, Command(**args))
    bench.sample(1, 63)
    for override in (
        {"CONFIRM": "no"},
        {"SPEED": 500},
        {"SET_POSITION": 1},
        {"MOVE": 0},
        {"MOVE": 2},
    ):
        with pytest.raises(ValueError):
            plus4_box_drive.bench_move(drive, Command(**(args | override)))
    assert not drive.mock_calls
    drive.do_move.side_effect = RuntimeError("simulated disconnect")
    with pytest.raises(RuntimeError):
        plus4_box_drive.bench_move(drive, Command(**args))
    assert drive.mock_calls == [
        call.do_enable(True),
        call.do_move(1, speed=1.0, accel=5.0, sync=True),
        call.do_enable(False),
    ]
