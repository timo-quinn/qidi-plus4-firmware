"""Shared isolated service fixtures."""

import os
import shutil
import socket
import subprocess
import time

import pytest


@pytest.fixture
def loopback_broker(tmp_path):
    if os.name != "posix" or not all(
        shutil.which(cmd) for cmd in ("mosquitto", "openssl", "mosquitto_passwd")
    ):
        pytest.skip("Needs local Mosquitto and OpenSSL")
    import pwd

    pytest.importorskip("paho.mqtt.client")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    ca = tmp_path / "broker-cert.pem"
    key = tmp_path / "broker-key.pem"
    passwords = tmp_path / "users"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(ca),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        timeout=10,
        stderr=subprocess.PIPE,
    )
    subprocess.run(
        ["mosquitto_passwd", "-b", "-c", str(passwords), "fixture", "disposable"],
        check=True,
        timeout=10,
    )
    config = tmp_path / "broker.conf"
    config.write_text(
        f"user {pwd.getpwuid(os.getuid()).pw_name}\nlistener {port} 127.0.0.1\ncertfile {ca}\nkeyfile {key}\npassword_file {passwords}\nallow_anonymous false\n"
    )
    with subprocess.Popen(["mosquitto", "-c", str(config)]) as proc:
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    assert proc.poll() is None and time.monotonic() < deadline
                    time.sleep(0.05)
            yield {"port": port, "ca": str(ca)}
        finally:
            proc.terminate()
            proc.wait(5)
