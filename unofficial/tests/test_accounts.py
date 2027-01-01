"""Local accounts on an isolated bridge. No printer or external services."""

import http.client
import json
import threading

import pytest

from unofficial.handover import printctl, slicer

KEY = "a" * 64
USER = {"username": "demo", "password": "disposable-test-only"}


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    pytest.importorskip("jwt")
    status = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "standby"},
        "plus4_handover": {"instance": "bench", "colour": None},
    }
    monkeypatch.setattr(printctl, "request", lambda *a, **kw: {"status": status, "eventtime": 1})
    with slicer.Server(tmp_path, KEY, port=0, control=True, accounts=True) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()

        def visit(path, params=None, token=None, verb=None):
            conn = http.client.HTTPConnection(*server.server_address, timeout=6)
            headers = {"Content-Type": "application/json"}
            if token == KEY:
                headers["X-Api-Key"] = KEY
            elif token:
                headers["Authorization"] = "Bearer " + token
            try:
                conn.request(
                    verb or ("POST" if params is not None else "GET"),
                    path,
                    json.dumps(params) if params is not None else None,
                    headers,
                )
                response = conn.getresponse()
                body = json.loads(response.read())
                return (
                    body["result"]
                    if response.status == 200 and "result" in body
                    else body["error"]["code"]
                )
            finally:
                conn.close()

        def rpc(method, args, token=KEY):
            return visit(
                "/server/jsonrpc",
                {"jsonrpc": "2.0", "id": 1, "method": "access." + method, "params": args},
                token,
            )

        try:
            yield visit, rpc, server
        finally:
            server.shutdown()
            thread.join()


def test_stock_user_admin_and_session_boundaries(accounts):
    visit, rpc, _server = accounts
    assert visit("/access/info")["login_required"]
    assert visit("/access/user", USER) == 401
    assert visit("/access/users/list") == 401
    assert visit("/access/login", USER) == 401
    result = rpc("post_user", USER)
    assert result["action"] == "user_created"
    assert rpc("post_user", USER) == 409
    [user] = rpc("users.list", {})["users"]
    assert set(user) == {"username", "source", "created_on"} and user["username"] == "demo"
    login = visit("/access/login", USER)
    token, refresh = login["token"], login["refresh_token"]
    assert rpc("get_user", {}, token) == user
    assert visit("/server/info", token=token)["klippy_connected"]
    assert visit("/server/info", token=refresh) == 401
    assert visit("/access/refresh_jwt", {"refresh_token": token}) == 401
    assert (
        visit(
            "/access/user/password_by_name",
            {"username": "demo", "new_password": "invalid-test"},
            token,
        )
        == 403
    )
    assert rpc("post_user", USER, token) == 403
    assert rpc("delete_user", {"username": "demo"}, token) == 403
    assert rpc("user.password", {"password": "wrong", "new_password": "not-accepted"}, token) == 401
    replacement = "second-disposable-only"
    assert (
        rpc("user.password", {"password": USER["password"], "new_password": replacement}, token)[
            "action"
        ]
        == "user_password_reset"
    )
    assert visit("/server/info", token=token) == 401
    assert visit("/access/refresh_jwt", {"refresh_token": refresh}) == 401
    assert visit("/access/login", USER) == 401
    other = visit("/access/login", dict(USER, password=replacement))
    renewed = visit("/access/refresh_jwt", {"refresh_token": other["refresh_token"]})
    assert renewed["action"] == "user_jwt_refresh"
    assert visit("/access/logout", {}, renewed["token"])["action"] == "user_logged_out"
    assert visit("/server/info", token=renewed["token"]) == 401
    assert (
        rpc("user.password_by_name", {"username": "demo", "new_password": USER["password"]})[
            "action"
        ]
        == "user_password_reset_by_name"
    )
    login = visit("/access/login", USER)
    assert rpc("delete_user", {"username": "demo"})["action"] == "user_deleted"
    assert visit("/server/info", token=login["token"]) == 401
    assert rpc("users.list", {}) == {"users": []}


def test_websocket_user_is_revoked_across_ticket_and_identify(accounts):
    connect = pytest.importorskip("websockets.sync.client").connect
    closed = pytest.importorskip("websockets.exceptions").ConnectionClosed
    visit, rpc, server = accounts
    token = rpc("post_user", USER)["token"]
    base = f"ws://127.0.0.1:{server.server_port}/websocket"
    ticket = visit("/access/oneshot_token", token=token)

    def call(ws, method, params):
        ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
        return json.loads(ws.recv(timeout=2))

    with connect(base, proxy=None) as app, connect(base + "?token=" + ticket, proxy=None) as camera:
        info = {
            "client_name": "fixture",
            "version": "1",
            "type": "desktop",
            "url": "local",
            "access_token": token,
        }
        assert "result" in call(app, "server.connection.identify", info)
        for ws in (app, camera):
            assert call(ws, "access.get_user", {})["result"]["username"] == "demo"
            assert call(ws, "access.delete_user", {"username": "demo"})["error"]["code"] == 403
        assert rpc("delete_user", {"username": "demo"})["action"] == "user_deleted"
        for ws in (app, camera):
            with pytest.raises(closed):
                ws.recv(timeout=2)


def test_users_require_control(tmp_path):
    with pytest.raises(ValueError, match="control"):
        slicer.Server(tmp_path, KEY, port=0, accounts=True)


def test_only_direct_key_can_manage_accounts(accounts, monkeypatch):
    monkeypatch.setattr(
        slicer, "power_available", lambda *args: pytest.fail("Unexpected permission query")
    )
    monkeypatch.setattr(slicer, "systemctl", lambda *args: pytest.fail("Unexpected host command"))
    visit, rpc, server = accounts
    ticket = visit("/access/oneshot_token", token=KEY)
    connect = pytest.importorskip("websockets.sync.client").connect
    with connect(f"ws://127.0.0.1:{server.server_port}/websocket?token={ticket}", proxy=None) as ws:
        ws.send(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "access.post_user", "params": USER})
        )
        assert json.loads(ws.recv(timeout=2))["error"]["code"] == 403
    assert rpc("users.list", {}) == {"users": []}
    assert visit("/access/login?username=demo", {}) == 400
    assert visit("/access/user", dict(USER, source="external"), KEY) == 400
    assert visit("/access/user", {"username": "demo"}, KEY, "DELETE") == 404
    token = rpc("post_user", USER)["token"]
    server.host_power = server.client_restarts = True
    server.user_services = {"fixture"}
    for path, params in (
        ("/server/restart", {}),
        ("/machine/shutdown", {}),
        ("/machine/services/stop", {"service": "fixture"}),
    ):
        assert visit(path, params, token) == 403


def test_login_throttle_does_not_disable_key_or_token(accounts, monkeypatch):
    from unofficial.handover import accounts as auth

    visit, rpc, _ = accounts
    token = rpc("post_user", USER)["token"]
    # Exercise the limit without running ten extra slow password verifications.
    monkeypatch.setattr(auth, "password_hash", lambda *args: b"mismatch")
    for _ in range(10):
        assert visit("/access/login", dict(USER, password="incorrect")) == 401
    assert visit("/access/login", USER) == 429
    assert rpc("get_user", {}, token)["username"] == "demo"
    assert rpc("users.list", {})["users"][0]["username"] == "demo"


def test_restart_keeps_users_but_drops_tokens(accounts):
    from unofficial.handover.accounts import Accounts
    from unofficial.handover.job_library import Failure

    visit, rpc, server = accounts
    assert rpc("post_user", dict(USER, password="short")) == -32602
    old = rpc("post_user", USER)
    new = Accounts(server.library)
    with pytest.raises(Failure):
        new.identify(old["token"])
    assert new.request("POST", "/access/login", USER)["action"] == "user_logged_in"
    assert USER["password"].encode() not in server.library.path.read_bytes()
    assert visit("/access/user", token=old["token"])["username"] == "demo"


def test_logout_revokes_unspent_ticket_and_running_camera(accounts):
    from unofficial.handover import camera

    visit, rpc, server = accounts
    token = rpc("post_user", USER)["token"]
    ticket = visit("/access/oneshot_token", token=token)
    jpeg = b"\xff\xd8\xff\xe0" + bytes(50) + b"\xff\xd9"

    def feed(stop):
        while not stop.is_set():
            yield jpeg
            stop.wait(0.03)

    server.camera = camera.Camera(feed)
    server.resources.callback(server.camera.close)
    conn = http.client.HTTPConnection(*server.server_address, timeout=3)
    try:
        conn.request("GET", "/webcam/?action=stream", headers={"Authorization": "Bearer " + token})
        stream = conn.getresponse()
        assert stream.status == 200 and stream.readline() == b"--plus4\r\n"
        assert visit("/access/logout", {}, token)["action"] == "user_logged_out"
        assert len(stream.read()) < 8192
        assert visit("/webcam/?action=snapshot&token=" + ticket) == 401
    finally:
        conn.close()
