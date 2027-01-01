"""Stock 2.1.3 xindi method names. Exercise routing without a live host."""

from types import SimpleNamespace

import pytest

from unofficial.handover import bridge_rpc, updates
from unofficial.handover.job_library import Failure

# Public API identifiers grouped independently of their order in the client.
ROUTES = {
    "access": "delete_user get_user post_user user.password user.password_by_name users.list",
    "connection": "send_event",
    "machine": "proc_stats reboot shutdown system_info timelapse.get_settings",
    "machine.device_power": "devices get_device off on post_device status",
    "machine.services": "restart start stop",
    "machine.update": "client full klipper moonraker recover status system",
    "machine.wled": "get_strip off on status strips toggle",
    "printer": "emergency_stop firmware_restart gcode.help gcode.script info query_endstops.status restart",
    "printer.objects": "list query subscribe",
    "printer.print": "cancel pause resume start",
    "server": "config connection.identify gcode_store info restart temperature_store websocket.id",
    "server.announcements": "delete_feed dismiss feeds list post_feed update",
    "server.database": "config.delete config.select config.update delete_item get_item list post_item",
    "server.extensions": "list request",
    "server.files": "copy delete_directory delete_file get_directory list metadata move post_directory",
    "server.history": "delete_job get_job list reset_totals totals update.one_job_id",
    "server.job_queue": "delete_job pause post_job start status",
    "server.mqtt": "connect disconnect mqtt_status publish server_change subscribe",
    "server.webcams": "delete_item get_item list post_item test",
}


def test_stock_client_method_inventory():
    server = SimpleNamespace(
        invoke=lambda *args, **kwargs: {},
        events=bridge_rpc.Notifications(),
        control=True,
        snapshot=lambda: {"eventtime": 2, "status": {}},
    )
    params = {
        "server.connection.identify": {
            "client_name": "fixture",
            "url": "local",
            "version": "1",
            "type": "desktop",
        },
        "server.files.delete_file": {"path": "gcodes/example.gcode"},
        "printer.objects.query": {"objects": {"print_stats": None}},
        "printer.objects.subscribe": {"objects": {"print_stats": None}},
    }
    methods = {
        prefix + "." + suffix for prefix, values in ROUTES.items() for suffix in values.split()
    }
    assert len(methods) == 100
    unknown = set()
    for method in methods | {"machine.example_missing"}:
        session = bridge_rpc.Session(server, live=True)
        server.events.connect(session)
        reply = session.respond(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params.get(method, {})}
        )
        server.events.disconnect(session)
        if reply.get("error", {}).get("code") == -32601:
            unknown.add(method)
    assert unknown == {"machine.example_missing"}


@pytest.mark.parametrize(
    "bad",
    [
        b"null",
        b"{}",
        b"x" * 32769,
        b'{"a":{},"a":{}}',
        b'{"full":{"version":"1","remote_version":"2","rollback_version":null}}',
        b'{"../service":{"version":"1","remote_version":"2","rollback_version":null}}',
        b'{"ui":{"version":"1","remote_version":"file:///candidate","rollback_version":null}}',
    ],
)
def test_installer_inventory_validation(tmp_path, bad):
    path = tmp_path / "update.json"
    path.write_bytes(bad)
    with pytest.raises(Failure):
        updates.Manager(path, bridge_rpc.Notifications())


def test_installer_names_pinned_and_recovery_requires_a_previous_version(tmp_path):
    path = tmp_path / "state.json"
    data = '{"clientui":{"version":"1","remote_version":"2","rollback_version":null}}'
    path.write_text(data)
    manager = updates.Manager(path, bridge_rpc.Notifications())
    with pytest.raises(Failure) as exc:
        manager.apply("recover", {"name": "clientui"}, None)
    assert exc.value.status == 409 and not manager.lock.locked()
    path.write_text(data.replace("clientui", "other"))
    with pytest.raises(Failure) as exc:
        manager.apply("full", {}, None)
    assert exc.value.status == 409
