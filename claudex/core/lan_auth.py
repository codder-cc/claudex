"""LAN login hand-off — log in on one machine, the credentials land on another,
straight over the local network.

The code-drop flow (claudex.core.drops) without the server: machine B — the one
that needs the login — runs ``claudex auth add <profile> --lan``, picks a
passphrase, listens on a TCP port and announces the request via mDNS. Machine A
runs ``claudex auth scan``: it finds the request, connects straight to B and both
run the same SPAKE2 exchange on the passphrase, with key confirmations BEFORE
the login. Then A runs ``claude /login`` and sends the bundle encrypted under the
SPAKE2 key. No server and no account on either machine.

B accepts exactly one passphrase attempt per request: a wrong one — or anyone
else on the LAN racing in first — cancels the request; start again for a new
one. Connections that never answer do not use the attempt up.

Same protocol as aimux (``aimux auth add --lan`` / ``aimux auth scan``): either
tool can fulfil the other's request, claudex for Claude requests only. A request
without a ``backend`` field is a Claude request.

Wire protocol: 4-byte big-endian length + JSON frames.

    B -> A  hello    {v, rid, label, host, backend, pake}   B's SPAKE2 message
    A -> B  answer   {pake, confirm}               the one attempt
    B -> A  confirm  {confirm} | mismatch | gone
    A -> B  bundle   {data} | cancel {reason}      after `claude /login` on A
    B -> A  done     {email}
"""

from __future__ import annotations

import base64
import errno
import json
import secrets
import socket
import struct
import sys
import threading
import time
from typing import Callable, List, Optional

from claudex.core.drops import PassphraseMismatch, _install_into_profile, _login_and_pack, check_passphrase
from claudex.crypto import pake_finish, pake_start
from claudex.exceptions import ClaudexError

SERVICE_TYPE = "_claudex-auth._tcp.local."
PROTOCOL_VERSION = 1
_MAX_FRAME = 4 * 1024 * 1024     # the bundle is a few KB
_ANSWER_TIMEOUT_S = 60           # a connection must answer this fast or it is dropped
_LOGIN_WINDOW_S = 600            # once verified, the login on A may take this long
_CONNECT_TIMEOUT_S = 2.5
_UNREACHABLE = {errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EPERM, errno.EACCES}


# ── framing ──────────────────────────────────────────────────────────────────
def _send(sock: socket.socket, obj: dict) -> None:
    raw = json.dumps(obj).encode("utf-8")
    sock.sendall(struct.pack(">I", len(raw)) + raw)


def _send_quietly(sock: socket.socket, obj: dict) -> None:
    try:
        _send(sock, obj)
    except OSError:
        pass


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("connection closed by the other machine")
        buf += chunk
    return bytes(buf)


def _recv(sock: socket.socket) -> dict:
    (length,) = struct.unpack(">I", _recv_exact(sock, 4))
    if length > _MAX_FRAME:
        raise ConnectionError("frame too large")
    obj = json.loads(_recv_exact(sock, length).decode("utf-8"))
    if not isinstance(obj, dict):
        raise ConnectionError("unexpected frame")
    return obj


# ── addresses + mDNS ─────────────────────────────────────────────────────────
def _hostname() -> str:
    name = socket.gethostname()
    return name[:-len(".local")] if name.endswith(".local") else name


def lan_addresses() -> List[str]:
    """This machine's IPv4 addresses, the default-route one first."""
    from claudex.fleet.peer_stream import _local_ip

    primary = _local_ip()
    ordered = [] if primary.startswith("127.") else [primary]
    try:
        import ifaddr

        for adapter in ifaddr.get_adapters():
            for ip in adapter.ips:
                if (isinstance(ip.ip, str) and not ip.ip.startswith(("127.", "169.254."))
                        and ip.ip not in ordered):
                    ordered.append(ip.ip)
    except Exception:  # noqa: BLE001 — ifaddr ships with zeroconf; without it the primary is enough
        pass
    return ordered or ["127.0.0.1"]


def _announce(rid: str, port: int, label: str, host: str, addresses: List[str]):
    """Announce a request via mDNS. Returns a handle, or None when zeroconf or
    the mDNS port is unavailable (the other machine can still use --host)."""
    try:
        from zeroconf import ServiceInfo, Zeroconf
    except ImportError:
        return None
    try:
        info = ServiceInfo(
            SERVICE_TYPE,
            f"claudex-{rid}.{SERVICE_TYPE}",
            addresses=[socket.inet_aton(ip) for ip in addresses],
            port=port,
            properties={"v": str(PROTOCOL_VERSION), "rid": rid, "label": label[:60], "host": host[:60],
                        "backend": "claude"},
        )
        zc = Zeroconf()
        zc.register_service(info)
        return zc, info
    except Exception:  # noqa: BLE001
        return None


def _withdraw(handle) -> None:
    if not handle:
        return
    zc, info = handle
    try:
        zc.unregister_service(info)
    except Exception:  # noqa: BLE001
        pass
    try:
        zc.close()
    except Exception:  # noqa: BLE001
        pass


def scan(timeout: float = 3.0) -> List[dict]:
    """Login requests announced on the local network (claudex's and aimux's):
    ``[{rid, label, host, backend, addresses, port}, …]``."""
    try:
        from zeroconf import ServiceBrowser, Zeroconf
    except ImportError:
        raise ClaudexError("LAN discovery needs the zeroconf package (`claudex update` installs it); "
                           "or connect directly with --host HOST:PORT")
    names: set = set()

    class _Listener:
        def add_service(self, zc, type_, name):
            names.add(name)

        def update_service(self, zc, type_, name):
            names.add(name)

        def remove_service(self, zc, type_, name):
            names.discard(name)

    try:
        zc = Zeroconf()
    except OSError as e:
        raise ClaudexError(f"mDNS is unavailable here ({e}); connect directly with --host HOST:PORT")
    try:
        browser = ServiceBrowser(zc, SERVICE_TYPE, _Listener())
        time.sleep(timeout)
        browser.cancel()
        offers = []
        for name in sorted(names):
            info = zc.get_service_info(SERVICE_TYPE, name, timeout=1500)
            if info is None:
                continue
            props = {k.decode("utf-8", "replace"): (v.decode("utf-8", "replace") if isinstance(v, bytes) else v)
                     for k, v in (info.properties or {}).items()}
            if props.get("v") != str(PROTOCOL_VERSION) or not props.get("rid"):
                continue
            offers.append({"rid": props["rid"], "label": props.get("label") or "?",
                           "host": props.get("host") or "?", "backend": props.get("backend") or "claude",
                           "addresses": list(info.parsed_addresses()), "port": info.port})
        return offers
    finally:
        zc.close()


def parse_host_port(text: str) -> dict:
    """``HOST:PORT`` (as printed on the other machine) as an offer for :func:`fulfill_lan`."""
    host, sep, port = str(text).strip().rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ClaudexError(f"Expected HOST:PORT, got '{text}'")
    return {"rid": None, "label": "?", "host": host, "backend": None, "addresses": [host], "port": int(port)}


# ── machine B: the one that needs the login ──────────────────────────────────
class LanLoginRequest:
    """Listen on the LAN, announce the request, accept one passphrase attempt."""

    def __init__(self, profile_name: str, passphrase: str, host: str = "0.0.0.0", port: int = 0,
                 announce: bool = True, on_status: Optional[Callable[[str], None]] = None):
        from claudex.core.profile import ProfileManager

        check_passphrase(passphrase)
        pm = ProfileManager()
        if not pm.exists(profile_name):
            pm.create(profile_name)
        self.profile_name = profile_name
        self.rid = secrets.token_hex(6)
        self.hostname = _hostname()
        self._pake, self._pake_msg = pake_start("B", passphrase)
        self._on_status = on_status
        self._lock = threading.Lock()
        self._attempted = False
        self._done = threading.Event()
        self._profile = None
        self._error: Optional[BaseException] = None
        self._sock = socket.create_server((host, port))
        self.port = self._sock.getsockname()[1]
        self.addresses = lan_addresses() if host in ("", "0.0.0.0") else [host]
        self._announcement = (_announce(self.rid, self.port, profile_name, self.hostname, self.addresses)
                              if announce else None)

    @property
    def announced(self) -> bool:
        return self._announcement is not None

    def serve(self, timeout_s: float):
        """Accept connections until the hand-off succeeds or fails; returns the Profile.

        *timeout_s* bounds the wait for the passphrase attempt; once verified,
        the login on the other machine gets its own window.
        """
        deadline = time.monotonic() + timeout_s
        self._sock.settimeout(0.3)
        try:
            while not self._done.is_set():
                if not self._attempted and time.monotonic() >= deadline:
                    raise ClaudexError("Timed out waiting for the other machine")
                try:
                    conn, addr = self._sock.accept()
                except socket.timeout:
                    continue
                threading.Thread(target=self._handle, args=(conn, addr[0]), daemon=True).start()
        finally:
            self.close()
        if self._error is not None:
            raise self._error
        return self._profile

    def close(self) -> None:
        _withdraw(self._announcement)
        self._announcement = None
        try:
            self._sock.close()
        except OSError:
            pass

    def _finish(self, profile=None, error: Optional[BaseException] = None) -> None:
        if not self._done.is_set():
            self._profile, self._error = profile, error
            self._done.set()

    def _say(self, message: str) -> None:
        if self._on_status:
            self._on_status(message)

    def _handle(self, conn: socket.socket, peer_ip: str) -> None:
        mine = False
        try:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            conn.settimeout(_ANSWER_TIMEOUT_S)
            if self._attempted:
                _send_quietly(conn, {"t": "gone"})
                return
            _send(conn, {"t": "hello", "v": PROTOCOL_VERSION, "rid": self.rid, "label": self.profile_name,
                         "host": self.hostname, "backend": "claude", "pake": self._pake_msg})
            msg = _recv(conn)
            if msg.get("t") != "answer":
                return                       # not one of ours: the attempt stays unused
            with self._lock:
                if self._attempted:
                    _send_quietly(conn, {"t": "gone"})
                    return
                self._attempted = mine = True
            self._say(f"Connection from {peer_ip} — checking the passphrase…")
            try:
                keys = pake_finish(self._pake, str(msg.get("pake") or ""), self.rid)
                ok = keys.verify("A", msg.get("confirm"))
            except ValueError:
                ok = False
            if not ok:
                _send_quietly(conn, {"t": "mismatch"})
                self._finish(error=PassphraseMismatch("The passphrase did not match — the request is cancelled. "
                                                      "Start again for a new one."))
                return
            _send(conn, {"t": "confirm", "confirm": keys.confirm("B")})
            self._say("Passphrase verified — waiting for the login on the other machine…")
            conn.settimeout(_LOGIN_WINDOW_S)
            msg = _recv(conn)
            if msg.get("t") == "cancel":
                reason = str(msg.get("reason") or "no reason given")[:200]
                self._finish(error=ClaudexError(f"The other machine cancelled the transfer ({reason})"))
                return
            if msg.get("t") != "bundle":
                raise ConnectionError(f"unexpected message {msg.get('t')!r}")
            bundle = keys.open(base64.b64decode(str(msg.get("data") or ""), validate=True))
            profile = _install_into_profile(self.profile_name, bundle)
            _send_quietly(conn, {"t": "done", "email": profile.email or ""})
            self._finish(profile=profile)
        except Exception as e:  # noqa: BLE001 — timeouts, broken sockets, bad frames: never hang B
            if mine:
                self._finish(error=ClaudexError(f"The transfer broke off: {e}"))
        finally:
            try:
                conn.close()
            except OSError:
                pass


# ── machine A: the one that logs in ──────────────────────────────────────────
def _connect(offer: dict) -> socket.socket:
    errors, unreachable = [], False
    for addr in offer.get("addresses") or []:
        try:
            return socket.create_connection((addr, int(offer["port"])), timeout=_CONNECT_TIMEOUT_S)
        except OSError as e:
            unreachable = unreachable or e.errno in _UNREACHABLE or isinstance(e, socket.timeout)
            errors.append(f"{addr}: {e.strerror or e}")
    hint = ""
    if unreachable and sys.platform == "darwin":
        hint = (" — on macOS, allow Local Network access for your terminal app "
                "(System Settings → Privacy & Security → Local Network)")
    raise ClaudexError(f"Could not reach {offer.get('host') or 'the other machine'} "
                       f"({'; '.join(errors) or 'no address'}){hint}")


def fulfill_lan(offer: dict, passphrase: str, login_runner: Optional[Callable[[dict], None]] = None,
                on_status: Optional[Callable[[str], None]] = None) -> dict:
    """Machine A's side: prove the passphrase to B, log in here, send the bundle.

    Returns ``{label, host, email}``. Raises :class:`PassphraseMismatch` when
    the passphrase was wrong (B has then cancelled the request for good).
    """
    check_passphrase(passphrase)
    sock = _connect(offer)
    try:
        sock.settimeout(15)
        hello = _recv(sock)
        if hello.get("t") == "gone":
            raise ClaudexError("That request was already used — start a new one on the other machine")
        if hello.get("t") != "hello" or hello.get("v") != PROTOCOL_VERSION:
            raise ClaudexError("That is not a claudex login request (or a different claudex version)")
        if offer.get("rid") and hello.get("rid") != offer["rid"]:
            raise ClaudexError("The other machine answered with a different request — scan again")
        rid = str(hello.get("rid") or "")
        host = str(hello.get("host") or offer.get("host") or "the other machine")
        if (hello.get("backend") or "claude") != "claude":
            raise ClaudexError(f"That request wants {hello['backend']} credentials; claudex can only log in "
                               "to Claude (use `aimux auth scan`)")
        state, msg = pake_start("A", passphrase)
        keys = pake_finish(state, str(hello.get("pake") or ""), rid)
        _send(sock, {"t": "answer", "pake": msg, "confirm": keys.confirm("A")})
        if on_status:
            on_status("Checking the passphrase with the other machine…")
        sock.settimeout(30)
        reply = _recv(sock)
        if reply.get("t") == "mismatch":
            raise PassphraseMismatch(f"The passphrase did not match — the request on {host} is cancelled. "
                                     "Start again there.")
        if reply.get("t") == "gone":
            raise ClaudexError("That request was already used — start a new one on the other machine")
        if reply.get("t") != "confirm" or not keys.verify("B", reply.get("confirm")):
            _send_quietly(sock, {"t": "cancel", "reason": "it could not prove the passphrase"})
            raise ClaudexError("The other machine could not prove the passphrase — cancelled")
        if on_status:
            on_status("Passphrase verified.")
        try:
            bundle = _login_and_pack(rid, login_runner, on_status)
        except BaseException:
            _send_quietly(sock, {"t": "cancel", "reason": "the login there did not complete"})
            raise
        if on_status:
            on_status(f"Sending the encrypted credentials to {host}…")
        _send(sock, {"t": "bundle", "data": base64.b64encode(keys.seal(bundle)).decode("ascii")})
        sock.settimeout(60)
        done = _recv(sock)
        if done.get("t") != "done":
            raise ClaudexError(f"{host} did not confirm the delivery")
        return {"label": str(hello.get("label") or ""), "host": host, "email": str(done.get("email") or "")}
    except (OSError, ValueError) as e:
        raise ClaudexError(f"The connection to the other machine failed: {e}") from e
    finally:
        sock.close()
