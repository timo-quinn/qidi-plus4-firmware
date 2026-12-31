"""Exercise the geometry checker with synthetic fixtures only."""

import json
import sys

import pytest

from unofficial.printer.__main__ import main
from unofficial.printer.service import ServicePath

FIXTURE = {
    "entry": [10, 10],
    "approach": [12, 10],
    "cut": [13, 10],
    "chute": [10, 15],
    "brush_start": [11, 15],
    "brush_end": [14, 15],
    "z": 10,
    "purge_mm": 1.0,
    "wipes": 2,
    "clearance": [9, 9, 16, 16],
}


@pytest.mark.parametrize(
    "change",
    [
        {"cut": [14, 11]},
        {"brush_end": [15, 14]},
        {"z": True},
        {"entry": [10, float("nan")]},
        {"cut": [17, 10]},
        {"clearance": [10, 10, 309, 13]},
        {"approach": [10, 10]},
        {"purge_mm": 101},
        {"purge_mm": -1},
        {"wipes": True},
        {"command": "G28"},
        {"clearance": [10, 10, 9, 16]},
        {"brush_start": None},
    ],
)
def test_no_unknown_or_invalid_waypoints(change):
    with pytest.raises(ValueError):
        ServicePath(FIXTURE | change)


def test_only_purge_at_chute_and_return_to_same_station():
    path = ServicePath(FIXTURE)
    assert [p for p, _ in path.route("cut")] == [(12, 10), (13, 10), (12, 10), (10, 10)]
    moves = list(path.route("purge"))
    assert [p for p, amount in moves if amount] == [(10, 15)]
    assert moves.count(((14, 15), 0)) == 2 and moves[-1] == ((10, 10), 0)
    assert path.report()["cut_travel_mm"] == 6


def test_geometry_cli_takes_data_only(tmp_path, monkeypatch, capsys):
    p = tmp_path / "fixture.json"
    p.write_text(json.dumps(FIXTURE))
    monkeypatch.setattr(sys, "argv", ["printer", "check-service", str(p)])
    main()
    assert json.loads(capsys.readouterr().out) == ServicePath(FIXTURE).report()
    p.write_text('{"z":1,"z":2}')
    with pytest.raises(SystemExit):
        main()
