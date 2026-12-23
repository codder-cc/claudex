"""LAN login hand-off: SPAKE2 over a direct TCP connection, announced via mDNS."""

from __future__ import annotations

import json
import os
import socket
import threading
from pathlib import Path

import pytest

from claudex.exceptions import ClaudexError


@pytest.fixture()
def home(tmp_path, monkeypatch):
    import claudex.constants as C
    for name, value in {"CLAUDEX_HOME": tmp_path, "PROFILES_DIR": tmp_path / "profiles",
                        "SHARED_DIR": tmp_path / "shared", "ACTIVE_PROFILE_FILE": tmp_path / ".active",
                        "CURRENT_ENV_BASH": tmp_path / ".env", "CURRENT_ENV_PWSH": tmp_path / ".env.ps1",
                        "GLOBAL_CONFIG_FILE": tmp_path / "config.toml", "IS_MACOS": False}.items():
        monkeypatch.setattr(C, name, value)
    import importlib
    import claudex.core.profile as prof
    importlib.reload(prof)
    store = {}

    class Mem:
        def store(self, p, k, v): store[(p, k)] = v
        def retrieve(self, p, k): return store.get((p, k))
        def delete(self, p, k): store.pop((p, k), None)
    monkeypatch.setattr("claudex.core.auth.get_credential_backend", lambda: Mem())
    return tmp_path, store


def _fake_login(env):
    d = Path(env["CLAUDE_CONFIG_DIR"])
    (d / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "sk-ant-oat01-lan", "refreshToken": "sk-ant-ort01-r", "expiresAt": 1893456000000,
        "scopes": ["user:inference"], "subscriptionType": "max"}}))
    (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "lan@x.y"}}))


def _owner(passphrase="pass word", **kw):
    """Machine B on loopback, without mDNS; serve() runs in a thread."""
    from claudex.core.lan_auth import LanLoginRequest

    req = LanLoginRequest("work", passphrase, host="127.0.0.1", announce=False, **kw)
    out = {}

    def run():
        try:
            out["profile"] = req.serve(timeout_s=10)
        except Exception as e:  # noqa: BLE001
            out["error"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    offer = {"rid": req.rid, "label": "work", "host": req.hostname, "addresses": ["127.0.0.1"], "port": req.port}
    return req, offer, out, t


def test_lan_handoff(home, monkeypatch):
    tmp_path, store = home
    import claudex.core.lan_auth as lan

    wire = []
    real_send = lan._send
    monkeypatch.setattr(lan, "_send", lambda sock, obj: (wire.append(json.dumps(obj)), real_send(sock, obj))[1])
    statuses = []
    req, offer, out, t = _owner(on_status=statuses.append)
    result = lan.fulfill_lan(offer, "pass word", login_runner=_fake_login)
    t.join(10)
    assert "error" not in out, out.get("error")
    assert result == {"label": "work", "host": req.hostname, "email": "lan@x.y"}
    profile = out["profile"]
    creds = json.loads((profile.config_dir / ".credentials.json").read_text())
    assert creds["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-lan" and profile.email == "lan@x.y"
    assert store[("work", "oauth_token")] == "sk-ant-oat01-lan"
    assert any("verified" in s for s in statuses)
    # neither the passphrase nor the credentials ever crossed the wire in the clear
    assert wire and not any("pass word" in f or "sk-ant-oat01" in f for f in wire)
    # the request is over: nobody can connect any more
    with pytest.raises(ClaudexError, match="Could not reach"):
        lan.fulfill_lan(offer, "pass word", login_runner=_fake_login)


def test_wrong_passphrase_cancels_before_login(home):
    from claudex.core.drops import PassphraseMismatch
    from claudex.core.lan_auth import fulfill_lan

    req, offer, out, t = _owner("right one")
    logins = []
    with pytest.raises(PassphraseMismatch):
        fulfill_lan(offer, "wrong one", login_runner=logins.append)
    t.join(10)
    assert isinstance(out.get("error"), PassphraseMismatch) and logins == []
    with pytest.raises(ClaudexError, match="Could not reach"):    # one attempt: the request is gone
        fulfill_lan(offer, "right one", login_runner=_fake_login)


def test_a_connection_that_never_answers_does_not_use_the_attempt(home):
    from claudex.core.lan_auth import _recv, fulfill_lan

    req, offer, out, t = _owner()
    with socket.create_connection(("127.0.0.1", req.port), timeout=5) as stray:
        assert _recv(stray)["t"] == "hello"            # a scanner/port-prober: reads, then hangs up
    result = fulfill_lan(offer, "pass word", login_runner=_fake_login)
    t.join(10)
    assert result["email"] == "lan@x.y" and "profile" in out


def test_second_machine_is_turned_away_while_the_first_logs_in(home):
    from claudex.core.lan_auth import fulfill_lan

    req, offer, out, t = _owner()
    logging_in, release = threading.Event(), threading.Event()

    def slow_login(env):
        logging_in.set()
        release.wait(10)
        _fake_login(env)

    first = {}
    a1 = threading.Thread(target=lambda: first.update(r=fulfill_lan(offer, "pass word", login_runner=slow_login)))
    a1.start()
    assert logging_in.wait(10)
    with pytest.raises(ClaudexError, match="already used"):
        fulfill_lan(offer, "pass word", login_runner=_fake_login)
    release.set()
    a1.join(10)
    t.join(10)
    assert first["r"]["label"] == "work" and "profile" in out


def test_failed_login_cancels_the_owner_at_once(home):
    from claudex.core.lan_auth import fulfill_lan

    req, offer, out, t = _owner()
    with pytest.raises(ClaudexError, match="did not produce"):
        fulfill_lan(offer, "pass word", login_runner=lambda env: None)
    t.join(10)
    assert "cancelled the transfer" in str(out.get("error"))


def test_owner_times_out_when_nobody_comes(home):
    from claudex.core.lan_auth import LanLoginRequest

    req = LanLoginRequest("work", "pass word", host="127.0.0.1", announce=False)
    with pytest.raises(ClaudexError, match="Timed out"):
        req.serve(timeout_s=0.5)
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", req.port), timeout=1)


def test_parse_host_port():
    from claudex.core.lan_auth import parse_host_port

    assert parse_host_port(" 192.168.1.5:53211 ") == {"rid": None, "label": "?", "host": "192.168.1.5",
                                                      "backend": None, "addresses": ["192.168.1.5"],
                                                      "port": 53211}
    for bad in ("192.168.1.5", "host:", ":80", "h:99999", "h:x"):
        with pytest.raises(ClaudexError):
            parse_host_port(bad)


@pytest.mark.skipif(os.environ.get("CLAUDEX_NET_TESTS") != "1", reason="real mDNS on this machine's network")
def test_scan_finds_the_announced_request(home):
    pytest.importorskip("zeroconf")
    from claudex.core.lan_auth import LanLoginRequest, scan

    req = LanLoginRequest("work", "pass word")
    try:
        assert req.announced
        found = [o for o in scan(3.0) if o["rid"] == req.rid]
        assert found and found[0]["label"] == "work" and found[0]["port"] == req.port
    finally:
        req.close()


def test_a_request_for_another_backend_is_refused_without_using_the_attempt(home, monkeypatch):
    """aimux can announce codex/kimi requests on the same service; claudex logs in to Claude only."""
    import claudex.core.lan_auth as lan

    req, offer, out, t = _owner()
    real_send = lan._send
    monkeypatch.setattr(lan, "_send", lambda sock, obj: real_send(sock, {**obj, "backend": "codex"}
                                                                  if obj.get("t") == "hello" else obj))
    logins = []
    with pytest.raises(ClaudexError, match="wants codex credentials"):
        lan.fulfill_lan(offer, "pass word", login_runner=logins.append)
    assert logins == []
    monkeypatch.setattr(lan, "_send", real_send)
    assert lan.fulfill_lan(offer, "pass word", login_runner=_fake_login)["label"] == "work"   # still usable
    t.join(10)
