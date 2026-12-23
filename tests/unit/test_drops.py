"""Auth drops in claudex: remote `claude /login` hand-off through the sharing server."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from claudex.core import sharing_client as client_mod
from claudex.core.sharing_client import SharingAPIError
from claudex.crypto import decode_drop_token, encode_drop_token, generate_keypair, seal, unseal
from claudex.exceptions import ClaudexError


def test_sealed_box_and_token_roundtrip():
    priv, pub = generate_keypair()
    blob = seal(pub, b"x" * 500)
    assert unseal(priv, blob) == b"x" * 500
    with pytest.raises(ValueError):
        unseal(generate_keypair()[0], blob)
    token = encode_drop_token("https://codder.cc/", "d", "w", pub)
    assert decode_drop_token(token)["e"] == "https://codder.cc" and decode_drop_token(token)["b"] == "claude"
    with pytest.raises(ValueError):
        decode_drop_token("cx_nope")


def test_token_is_compatible_with_aimux_layout():
    """aimux and claudex share the `axd_` format: same JSON keys, same seal."""
    _, pub = generate_keypair()
    token = encode_drop_token("https://codder.cc", "id", "wt", pub, "claude")
    payload = json.loads(base64.urlsafe_b64decode(token[4:] + "=" * ((-len(token[4:])) % 4)))
    assert set(payload) == {"v", "e", "d", "w", "k", "b"} and payload["v"] == 1


class FakeServer:
    def __init__(self):
        self.drops = {}

    def http(self, method, url, data=None, headers=None):
        headers = headers or {}
        path = url.split("/api/v1/claudex", 1)[1]
        if path == "/drops" and method == "POST":
            assert headers.get("Authorization")
            did = str(uuid.uuid4())
            self.drops[did] = {"token": "wt-" + did[:6], "data": None,
                               "expires": datetime.now(timezone.utc) + timedelta(minutes=data["ttl_minutes"])}
            return {"drop_id": did, "write_token": self.drops[did]["token"], "expires_at": "x"}
        did = path.rsplit("/", 1)[-1]
        drop = self.drops.get(did)
        if method == "PUT":
            assert "Authorization" not in headers
            if drop is None:
                raise SharingAPIError(404, "not found")
            if drop["token"] is None or drop["expires"] < datetime.now(timezone.utc):
                raise SharingAPIError(410, "gone")
            if headers.get("X-Drop-Token") != drop["token"]:
                raise SharingAPIError(401, "bad token")
            drop["data"] = data["encrypted_data"]; drop["token"] = None
            return {"status": "filled"}
        if method == "GET":
            if drop is None:
                raise SharingAPIError(404, "not found")
            if drop["data"] is None:
                if drop["expires"] < datetime.now(timezone.utc):
                    raise SharingAPIError(410, "expired")
                return {}
            return {"encrypted_data": drop["data"], "backend": "claude"}
        if method == "DELETE":
            self.drops.pop(did, None)
            return {}
        raise AssertionError(method + url)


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
    # credential backend: in-memory
    store = {}
    class Mem:
        def store(self, p, k, v): store[(p, k)] = v
        def retrieve(self, p, k): return store.get((p, k))
        def delete(self, p, k): store.pop((p, k), None)
    monkeypatch.setattr("claudex.core.auth.get_credential_backend", lambda: Mem())
    fake = FakeServer()
    monkeypatch.setattr(client_mod, "_http", fake.http)
    monkeypatch.setattr(client_mod, "load_client", lambda ep: client_mod.SharingClient(ep, "jwt-b"))
    import claudex.core.drops as drops
    monkeypatch.setattr(drops, "load_client", client_mod.load_client)
    return tmp_path, fake, store


def _fake_login(env):
    from pathlib import Path
    d = Path(env["CLAUDE_CONFIG_DIR"])
    (d / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "sk-ant-oat01-remote", "refreshToken": "sk-ant-ort01-r", "expiresAt": 1893456000000,
        "scopes": ["user:inference"], "subscriptionType": "max"}}))
    (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "me@x.y", "accountUuid": "u"},
                                                "hasCompletedOnboarding": True, "projects": {"/a": {}}}))


def test_remote_login_handoff(home, monkeypatch):
    tmp_path, fake, store = home
    from claudex.core.drops import fulfill_drop, request_drop, wait_for_drop
    from claudex.core.profile import ProfileManager

    req = request_drop("work", "https://codder.cc", ttl_minutes=10)
    pm = ProfileManager()
    assert pm.exists("work")
    cfg = pm.get("work").config_dir
    (cfg / ".claude.json").write_text(json.dumps({"projects": {"/repo": {"hasTrustDialogAccepted": True}}}))

    assert fulfill_drop(req.token, login_runner=_fake_login) == "claude"
    drop = fake.drops[req.drop_id]
    assert drop["token"] is None and b"sk-ant-oat01" not in base64.b64decode(drop["data"])
    assert not (tmp_path / ".drops" / req.drop_id).exists()
    assert not any(k[0].startswith("drop-") for k in store)            # temp creds purged

    profile = wait_for_drop(req, timeout_s=5, poll_s=0)
    assert json.loads((cfg / ".credentials.json").read_text())["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-remote"
    merged = json.loads((cfg / ".claude.json").read_text())
    assert merged["oauthAccount"]["emailAddress"] == "me@x.y" and merged["projects"] == {"/repo": {"hasTrustDialogAccepted": True}}
    assert profile.auth_type == "oauth" and profile.email == "me@x.y"
    assert store[("work", "oauth_token")] == "sk-ant-oat01-remote"
    assert req.drop_id not in fake.drops


def test_fulfill_refuses_other_backends_and_empty_login(home):
    tmp_path, fake, _ = home
    from claudex.core.drops import fulfill_drop, request_drop

    _, pub = generate_keypair()
    with pytest.raises(ClaudexError, match="kimi"):
        fulfill_drop(encode_drop_token("https://codder.cc", "d", "w", pub, "kimi"), login_runner=lambda env: None)
    req = request_drop("p", "https://codder.cc")
    with pytest.raises(ClaudexError, match="did not produce"):
        fulfill_drop(req.token, login_runner=lambda env: None)
    assert fake.drops[req.drop_id]["data"] is None


def test_wait_reports_timeout_and_expiry(home):
    tmp_path, fake, _ = home
    from claudex.core.drops import request_drop, wait_for_drop

    req = request_drop("p", "https://codder.cc")
    with pytest.raises(ClaudexError, match="Timed out"):
        wait_for_drop(req, timeout_s=0, poll_s=0)
    fake.drops[req.drop_id]["expires"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    with pytest.raises(ClaudexError, match="expired"):
        wait_for_drop(req, timeout_s=5, poll_s=0)


# ── code drops: short code + SPAKE2 passphrase, one attempt ──────────────────

import threading

from claudex.crypto import normalize_drop_code


class CodeServer:
    """In-memory stand-in for the code-drop endpoints, with the server's rules:
    the code burns on claim, A answers once, the bundle is writable only once
    the owner confirmed, either side can burn."""

    def __init__(self):
        self.drops = {}
        self.lock = threading.Lock()
        self.seen = []          # every request body, to check what the server learns

    def http(self, method, url, data=None, headers=None):
        headers = headers or {}
        self.seen.append(json.dumps(data or {}))
        path = url.split("/api/v1/claudex", 1)[1]
        with self.lock:
            return self._route(method, path, data or {}, headers)

    def _drop_for_token(self, did, headers):
        drop = self.drops.get(did)
        if drop is None or headers.get("X-Drop-Token") != drop["token"]:
            raise SharingAPIError(404, "not found")
        return drop

    def _route(self, method, path, data, headers):
        if path == "/drops" and method == "POST":
            assert headers.get("Authorization") and data.get("pake_msg")
            did = str(uuid.uuid4())
            code = "K7M2Q" if not self.drops else uuid.uuid4().hex[:5].upper().translate(
                str.maketrans("ILOU", "1100"))
            self.drops[did] = {"code": code, "owner_msg": data["pake_msg"], "token": None, "status": "pending",
                               "peer_msg": None, "peer_confirm": None, "owner_confirm": None, "data": None,
                               "label": data["label"]}
            return {"drop_id": did, "code": code, "status": "pending", "expires_at": "x"}
        if path == "/drops/claim":
            assert "Authorization" not in headers
            for did, d in self.drops.items():
                if d["code"] == data.get("code") and d["status"] == "pending":
                    d["code"], d["status"], d["token"] = None, "claimed", "wt-" + did[:6]
                    return {"drop_id": did, "pake_msg": d["owner_msg"], "write_token": d["token"],
                            "label": d["label"], "backend": "claude", "expires_at": "x"}
            raise SharingAPIError(404, "Unknown, used or expired code")
        did, _, tail = path[len("/drops/"):].partition("/")
        drop = self.drops.get(did)
        if tail == "peer":
            assert "Authorization" not in headers
            drop = self._drop_for_token(did, headers)
            if method == "PUT":
                if drop["status"] != "claimed" or drop["peer_msg"]:
                    raise SharingAPIError(410, "gone")
                drop["peer_msg"], drop["peer_confirm"] = data["pake_msg"], data["confirm"]
                return {"status": "claimed"}
            if method == "GET":
                if drop["status"] == "burned":
                    raise SharingAPIError(410, "Transfer cancelled", {"status": "burned"})
                body = {"status": drop["status"]}
                if drop["owner_confirm"]:
                    body["confirm"] = drop["owner_confirm"]
                return body
            if method == "DELETE":
                drop["status"] = "burned"
                return {"status": "burned"}
        assert headers.get("Authorization") or method == "PUT"
        if tail == "confirm":
            if drop["status"] != "claimed" or not drop["peer_msg"]:
                raise SharingAPIError(409, "not awaiting confirmation")
            drop["status"], drop["owner_confirm"] = "confirmed", data["confirm"]
            return {"status": "confirmed"}
        if tail == "burn":
            drop["status"] = "burned"
            return {"status": "burned"}
        if method == "PUT":
            drop = self._drop_for_token(did, headers)
            if drop["status"] != "confirmed":
                raise SharingAPIError(410, "not writable")
            drop["data"], drop["status"], drop["token"] = data["encrypted_data"], "filled", None
            return {"status": "filled"}
        if method == "GET":
            if drop is None:
                raise SharingAPIError(404, "not found")
            if drop["status"] == "burned":
                raise SharingAPIError(410, "Transfer cancelled", {"status": "burned"})
            if drop["status"] == "pending":
                return {}
            body = {"status": drop["status"], "backend": "claude"}
            if drop["peer_msg"]:
                body["pake_msg"], body["confirm"] = drop["peer_msg"], drop["peer_confirm"]
            if drop["data"]:
                body["encrypted_data"] = drop["data"]
            return body
        if method == "DELETE":
            self.drops.pop(did, None)
            return {}
        raise AssertionError(method + path)


@pytest.fixture()
def code_home(home, monkeypatch):
    tmp_path, _, store = home
    server = CodeServer()
    monkeypatch.setattr(client_mod, "_http", server.http)
    return tmp_path, server, store


def _owner_in_background(req, results, **kw):
    from claudex.core.drops import wait_for_code_drop

    def run():
        try:
            results["profile"] = wait_for_code_drop(req, timeout_s=10, poll_s=0.01, **kw)
        except Exception as e:  # noqa: BLE001
            results["error"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def test_code_normalization():
    assert normalize_drop_code("k7-m2q") == "K7M2Q"
    assert normalize_drop_code(" o1l iu ") == "0111V"      # look-alikes map, separators drop
    for bad in ("", "K7M2", "K7M2QQ", "K7M2!", None):
        assert normalize_drop_code(bad) is None


def test_code_drop_handoff(code_home):
    tmp_path, server, store = code_home
    from claudex.core.drops import fulfill_code, request_code_drop
    from claudex.core.profile import ProfileManager

    req = request_code_drop("work", "https://codder.cc", "blue horse 42", ttl_minutes=10)
    assert req.code == "K7M2Q" and ProfileManager().exists("work")
    results, statuses = {}, []
    t = _owner_in_background(req, results, on_status=statuses.append)

    label = fulfill_code("k7m-2q", "blue horse 42", "https://codder.cc", login_runner=_fake_login, poll_s=0.01)
    t.join(10)
    assert label == "work" and "error" not in results, results.get("error")
    profile = results["profile"]
    cfg = profile.config_dir
    assert json.loads((cfg / ".credentials.json").read_text())["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-remote"
    assert profile.email == "me@x.y" and store[("work", "oauth_token")] == "sk-ant-oat01-remote"
    assert any("verified" in s for s in statuses)
    assert req.drop_id not in server.drops                         # owner deleted it
    # the server never saw the passphrase, nor the credentials in the clear
    assert not any("blue horse" in body or "sk-ant-oat01" in body for body in server.seen)
    assert not (tmp_path / ".drops" / req.drop_id).exists()


def test_wrong_passphrase_burns_before_login(code_home):
    _, server, _ = code_home
    from claudex.core.drops import PassphraseMismatch, fulfill_code, request_code_drop

    req = request_code_drop("work", "https://codder.cc", "right pass")
    results = {}
    t = _owner_in_background(req, results)
    logins = []
    with pytest.raises(PassphraseMismatch):
        fulfill_code(req.code, "wrong pass", "https://codder.cc", login_runner=logins.append, poll_s=0.01)
    t.join(10)
    assert isinstance(results.get("error"), PassphraseMismatch)
    assert logins == []                                             # caught before `claude /login`
    assert server.drops[req.drop_id]["status"] == "burned"
    # no second attempt: the code is gone and so is the drop
    with pytest.raises(ClaudexError, match="Unknown, already used or expired"):
        fulfill_code(req.code, "right pass", "https://codder.cc", login_runner=_fake_login, poll_s=0.01)


def test_failed_login_cancels_the_owner_at_once(code_home):
    _, server, _ = code_home
    from claudex.core.drops import fulfill_code, request_code_drop

    req = request_code_drop("work", "https://codder.cc", "same pass")
    results = {}
    t = _owner_in_background(req, results)
    with pytest.raises(ClaudexError, match="did not produce"):
        fulfill_code(req.code, "same pass", "https://codder.cc", login_runner=lambda env: None, poll_s=0.01)
    t.join(10)
    assert "cancelled on the other machine" in str(results.get("error"))


def test_code_drop_input_checks(code_home):
    from claudex.core.drops import fulfill_code, request_code_drop

    with pytest.raises(ClaudexError, match="at least 4"):
        request_code_drop("work", "https://codder.cc", " ab ")
    with pytest.raises(ClaudexError, match="not a drop code"):
        fulfill_code("nope!", "long enough", "https://codder.cc")
    with pytest.raises(ClaudexError, match="Unknown"):
        fulfill_code("ZZZZZ", "long enough", "https://codder.cc")


def test_owner_can_resume_after_a_restart(code_home):
    """`auth collect` after B died right after confirming re-derives the key
    from the saved SPAKE2 state and the peer message the server keeps."""
    _, server, _ = code_home
    from dataclasses import asdict

    from claudex.core.drops import CodeDropRequest, fulfill_code, request_code_drop, wait_for_code_drop

    req = request_code_drop("work", "https://codder.cc", "pass word")
    saved = json.loads(json.dumps(asdict(req)))          # what --print-only writes to disk

    class Crash(Exception):
        pass

    def crash_after_confirm(message):
        if "verified" in message:
            raise Crash()

    results = {}
    t = _owner_in_background(req, results, on_status=crash_after_confirm)
    fulfill_code(req.code, "pass word", "https://codder.cc", login_runner=_fake_login, poll_s=0.01)
    t.join(10)
    assert isinstance(results.get("error"), Crash)
    assert server.drops[req.drop_id]["status"] == "filled"

    profile = wait_for_code_drop(CodeDropRequest(**saved), timeout_s=5, poll_s=0)
    assert profile.name == "work" and profile.email == "me@x.y"
    assert req.drop_id not in server.drops


def test_access_token_is_refreshed_before_it_expires(monkeypatch):
    import time as _time

    def jwt_with(exp):
        body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
        return f"h.{body}.s"

    saved = {}

    class Creds:
        def load_refresh(self): return "refresh-1"
        def save(self, jwt, refresh, expires_at): saved.update(jwt=jwt, refresh=refresh)

    calls = []

    def fake_http(method, url, data=None, headers=None):
        calls.append((method, url, (headers or {}).get("Authorization")))
        if url.endswith("/api/v1/auth/refresh"):
            assert data == {"refresh_token": "refresh-1"}
            return {"token": jwt_with(_time.time() + 3600), "refresh_token": "refresh-2"}
        return {"drops": []}

    monkeypatch.setattr(client_mod, "_http", fake_http)
    client = client_mod.SharingClient("https://codder.cc", jwt_with(_time.time() - 5), credentials=Creds())
    client.list_drops()
    client.list_drops()
    assert [c[1].rsplit("/", 1)[-1] for c in calls] == ["refresh", "drops", "drops"]   # refreshed once
    assert saved["refresh"] == "refresh-2" and calls[1][2] == f"Bearer {saved['jwt']}"

    def refuse(method, url, data=None, headers=None):
        raise SharingAPIError(401, "Invalid or expired refresh token")
    monkeypatch.setattr(client_mod, "_http", refuse)
    stale = client_mod.SharingClient("https://codder.cc", jwt_with(_time.time() - 5), credentials=Creds())
    with pytest.raises(SharingAPIError, match="share auth"):
        stale.list_drops()


# ── macOS: Claude Code reads the Keychain, not .credentials.json ─────────────

def test_install_syncs_the_macos_keychain(home, monkeypatch):
    """A transferred login must also land in the Keychain entry Claude Code
    reads on macOS, or Claude keeps the old entry and says "Login expired"."""
    import io
    import tarfile

    import claudex.constants as C
    from claudex.core import drops
    from claudex.core.auth import AuthManager
    from claudex.core.profile import ProfileManager

    ProfileManager().create("work")
    oauth = {"accessToken": "sk-ant-oat01-new", "refreshToken": "sk-ant-ort01-new", "expiresAt": 1893456000000,
             "scopes": ["user:inference"], "subscriptionType": "team"}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, payload in ((".credentials.json", {"claudeAiOauth": oauth}),
                              (".claude.json", {"oauthAccount": {"emailAddress": "w@x.y"}})):
            raw = json.dumps(payload).encode()
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    written = []
    monkeypatch.setattr(AuthManager, "_write_macos_keychain_full",
                        lambda self, config_dir, block: written.append((config_dir, block)) or True)
    monkeypatch.setattr(C, "IS_MACOS", True)
    profile = drops._install_into_profile("work", buf.getvalue())
    assert written == [(profile.config_dir, oauth)]

    # no usable token in the file: nothing is written
    written.clear()
    (profile.config_dir / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"subscriptionType": "team"}}))
    assert drops.sync_macos_keychain(AuthManager(), profile.config_dir) is False and written == []


def test_keychain_write_keeps_the_entrys_other_keys(monkeypatch, tmp_path):
    from claudex.core.auth import AuthManager

    stored = []
    monkeypatch.setattr(AuthManager, "_read_macos_keychain_blob",
                        lambda self, d: {"claudeAiOauth": {"subscriptionType": "team"}, "mcpOAuth": {"srv": {"t": 1}}})
    monkeypatch.setattr(AuthManager, "_keychain_add_verified",
                        lambda self, service, account, blob: stored.append(json.loads(blob)) or True)
    assert AuthManager.__new__(AuthManager)._write_macos_keychain_full(tmp_path, {"accessToken": "sk-ant-oat01-x"})
    assert stored == [{"claudeAiOauth": {"accessToken": "sk-ant-oat01-x"}, "mcpOAuth": {"srv": {"t": 1}}}]
