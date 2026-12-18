"""HTTP client for the claudex profile-sharing API.

Credentials for a sharing endpoint are stored in the system credential backend
under the service name ``claudex-sharing``, keyed by a short hash of the
endpoint URL so multiple endpoints can coexist.

Stored keys (all strings):
  ``<hash>:url``          — canonical endpoint URL (trailing slash stripped)
  ``<hash>:jwt``          — current access token
  ``<hash>:refresh``      — refresh token
  ``<hash>:expires_at``   — ISO-8601 string of access token expiry
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import Any, Dict, List, Optional
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin

from claudex.platform import get_credential_backend

# Credential backend service name (separate from profile credentials)
_SHARING_SERVICE = "claudex-sharing"


def _endpoint_hash(endpoint: str) -> str:
    """Short hash of the endpoint URL used as the credential key prefix."""
    return hashlib.sha256(endpoint.encode()).hexdigest()[:12]


def _http(method: str, url: str, data: Optional[dict] = None,
          headers: Optional[dict] = None) -> dict:
    """Minimal synchronous HTTP helper using stdlib urllib (no extra deps).

    Returns the parsed JSON response body.
    Raises :class:`SharingAPIError` on non-2xx status or network errors.
    """
    body = json.dumps(data).encode() if data is not None else None
    req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)

    req = Request(url, data=body, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except HTTPError as exc:
        err_data = None
        try:
            body_text = exc.read().decode(errors="replace")
            err_data = json.loads(body_text)
            msg = err_data.get("error", body_text)
        except Exception:
            msg = str(exc)
        raise SharingAPIError(exc.code, msg, err_data if isinstance(err_data, dict) else None) from exc
    except URLError as exc:
        raise SharingAPIError(0, f"Network error: {exc.reason}") from exc


class SharingAPIError(Exception):
    """Raised when the sharing API returns a non-2xx response."""

    def __init__(self, status_code: int, message: str, data: Optional[dict] = None):
        super().__init__(f"[{status_code}] {message}")
        self.status_code = status_code
        self.message = message
        self.data = data or {}   # the parsed JSON error body, when there was one


class SharingCredentials:
    """Read/write sharing credentials for a given endpoint from the system keyring."""

    def __init__(self, endpoint: str):
        self._endpoint = endpoint.rstrip("/")
        self._hash = _endpoint_hash(self._endpoint)
        self._backend = get_credential_backend()

    def _k(self, key: str) -> str:
        return f"{self._hash}:{key}"

    def save(self, jwt: str, refresh: str, expires_at: str) -> None:
        self._backend.store(_SHARING_SERVICE, self._k("url"), self._endpoint)
        self._backend.store(_SHARING_SERVICE, self._k("jwt"), jwt)
        self._backend.store(_SHARING_SERVICE, self._k("refresh"), refresh)
        self._backend.store(_SHARING_SERVICE, self._k("expires_at"), expires_at)

    def load_jwt(self) -> Optional[str]:
        return self._backend.retrieve(_SHARING_SERVICE, self._k("jwt"))

    def load_refresh(self) -> Optional[str]:
        return self._backend.retrieve(_SHARING_SERVICE, self._k("refresh"))

    def clear(self) -> None:
        for key in ("url", "jwt", "refresh", "expires_at"):
            try:
                self._backend.delete(_SHARING_SERVICE, self._k(key))
            except Exception:
                pass


# Refresh the access token this long before its `exp` (the server issues 1-hour tokens).
_REFRESH_MARGIN_S = 60


def _jwt_exp(token: str) -> Optional[float]:
    """The ``exp`` claim of a JWT — unverified, only to decide when to refresh."""
    try:
        payload = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _needs_refresh(token: str) -> bool:
    exp = _jwt_exp(token)
    return exp is not None and exp - time.time() < _REFRESH_MARGIN_S


def refresh_session(endpoint: str, creds: Optional[SharingCredentials] = None) -> str:
    """Trade the stored refresh token for a new access token, persist and return it.

    Raises :class:`SharingAPIError` (401) when the session cannot be renewed.
    """
    endpoint = endpoint.rstrip("/")
    creds = creds or SharingCredentials(endpoint)
    expired = SharingAPIError(401, f"Session for {endpoint} expired. Run: claudex share auth")
    refresh = creds.load_refresh()
    if not refresh:
        raise expired
    try:
        result = _http("POST", endpoint + "/api/v1/auth/refresh", data={"refresh_token": refresh})
    except SharingAPIError as e:
        if e.status_code in (400, 401, 403):
            raise expired from e
        raise
    jwt = result.get("access_token") or result.get("token", "")
    if not jwt:
        raise SharingAPIError(0, "Server did not return an access token")
    creds.save(jwt=jwt, refresh=result.get("refresh_token") or refresh,
               expires_at=result.get("expires_at", ""))
    return jwt


def fresh_jwt(endpoint: str) -> Optional[str]:
    """The stored access token for *endpoint*, renewed first if it is (about to
    be) expired. None when not logged in or the session can no longer be renewed."""
    creds = SharingCredentials(endpoint.rstrip("/"))
    jwt = creds.load_jwt()
    if jwt and _needs_refresh(jwt):
        try:
            jwt = refresh_session(endpoint, creds)
        except SharingAPIError as e:
            if e.status_code != 401:
                raise
            return None
    return jwt


class SharingClient:
    """Authenticated client for the claudex sharing API.

    Args:
        endpoint: Base URL of the sharing server (e.g. ``https://codder.cc``).
        jwt_token: Valid site access token (Bearer).
        credentials: Where the session is stored; given, the access token is
            renewed with the refresh token shortly before it expires.
    """

    def __init__(self, endpoint: str, jwt_token: str,
                 credentials: Optional[SharingCredentials] = None):
        self._endpoint = endpoint.rstrip("/")
        self._jwt = jwt_token
        self._credentials = credentials

    @property
    def _auth_header(self) -> dict:
        if self._credentials is not None and _needs_refresh(self._jwt):
            self._jwt = refresh_session(self._endpoint, self._credentials)
        return {"Authorization": f"Bearer {self._jwt}"}

    def _url(self, path: str) -> str:
        return self._endpoint + path

    def create_share(
        self,
        label: str,
        encrypted_data_b64: str,
        share_token: str,
        expires_in_days: Optional[int] = None,
    ) -> str:
        """Upload an encrypted profile bundle.

        Returns the server-side ``token_id`` UUID string.
        """
        payload: Dict[str, Any] = {
            "label": label,
            "encrypted_data": encrypted_data_b64,
            "share_token": share_token,
        }
        if expires_in_days and expires_in_days > 0:
            payload["expires_in_days"] = expires_in_days

        result = _http(
            "POST",
            self._url("/api/v1/claudex/shares"),
            data=payload,
            headers=self._auth_header,
        )
        return result["token_id"]

    def get_share(self, token_id: str) -> str:
        """Download an encrypted profile bundle by ``token_id``.

        Returns the base64-encoded ciphertext string.
        """
        result = _http(
            "GET",
            self._url(f"/api/v1/claudex/shares/{token_id}"),
            headers=self._auth_header,
        )
        return result["encrypted_data"]

    def get_share_by_label(self, label: str) -> dict:
        """Download an encrypted profile bundle by label (no cx_ token needed).

        Returns the full response dict including ``encrypted_data`` and ``share_token``.
        """
        from urllib.parse import quote
        result = _http(
            "GET",
            self._url(f"/api/v1/claudex/shares/by-label/{quote(label, safe='')}"),
            headers=self._auth_header,
        )
        return result

    def list_shares(self) -> List[dict]:
        """Return a list of share metadata dicts for the authenticated user."""
        result = _http(
            "GET",
            self._url("/api/v1/claudex/shares"),
            headers=self._auth_header,
        )
        return result.get("shares", [])

    def revoke_share(self, token_id: str) -> None:
        """Revoke a share. Raises :class:`SharingAPIError` if not found."""
        _http(
            "DELETE",
            self._url(f"/api/v1/claudex/shares/{token_id}"),
            headers=self._auth_header,
        )

    # ── auth drops (remote-login hand-off; see claudex.core.drops) ───────────
    def create_drop(self, label: str, backend: str = "claude", ttl_minutes: int = 15,
                    pake_msg: Optional[str] = None) -> dict:
        """A token drop (returns ``write_token``) or, with *pake_msg*, a code drop (returns ``code``)."""
        payload = {"label": label, "backend": backend, "ttl_minutes": int(ttl_minutes)}
        if pake_msg:
            payload["pake_msg"] = pake_msg
        return _http("POST", self._url("/api/v1/claudex/drops"), data=payload, headers=self._auth_header)

    def get_drop(self, drop_id: str) -> Optional[dict]:
        """The drop's state, or None while there is nothing new for the owner (204).

        Token drops answer only once filled; code drops also report ``claimed``
        (with the other side's ``pake_msg`` + ``confirm`` once it answered) and
        ``confirmed``. 410 (cancelled / expired) raises with ``data["status"]``."""
        data = _http("GET", self._url(f"/api/v1/claudex/drops/{drop_id}"), headers=self._auth_header)
        return data or None

    def delete_drop(self, drop_id: str) -> None:
        _http("DELETE", self._url(f"/api/v1/claudex/drops/{drop_id}"), headers=self._auth_header)

    def confirm_drop(self, drop_id: str, confirm: str) -> dict:
        """Code drop: the other side's confirmation verified; send ours — the drop becomes writable."""
        return _http("POST", self._url(f"/api/v1/claudex/drops/{drop_id}/confirm"),
                     data={"confirm": confirm}, headers=self._auth_header)

    def burn_drop(self, drop_id: str) -> None:
        """Code drop: cancel the transfer for good (e.g. the passphrase did not match)."""
        _http("POST", self._url(f"/api/v1/claudex/drops/{drop_id}/burn"), headers=self._auth_header)

    def list_drops(self) -> List[dict]:
        data = _http("GET", self._url("/api/v1/claudex/drops"), headers=self._auth_header)
        return data.get("drops", [])

    # ── remote fleet jobs (see claudex.fleet.remote) ─────────────────────────
    def register_fleet_host(self, target: str, public_key: str) -> dict:
        return _http("PUT", self._url(f"/api/v1/claudex/fleet/hosts/{target}"),
                     data={"public_key": public_key}, headers=self._auth_header)

    def list_fleet_hosts(self) -> List[dict]:
        data = _http("GET", self._url("/api/v1/claudex/fleet/hosts"), headers=self._auth_header)
        return data.get("hosts", [])

    def submit_fleet_job(self, target: str, submitter_pubkey: str, sealed_prompt_b64: str,
                         label: Optional[str] = None, ttl_minutes: Optional[int] = None) -> dict:
        payload = {"target": target, "submitter_pubkey": submitter_pubkey,
                   "sealed_prompt": sealed_prompt_b64}
        if label:
            payload["label"] = label
        if ttl_minutes:
            payload["ttl_minutes"] = int(ttl_minutes)
        return _http("POST", self._url("/api/v1/claudex/fleet/jobs"),
                     data=payload, headers=self._auth_header)

    def claim_fleet_job(self, target: str) -> Optional[dict]:
        """One claimed job, or None (204) when the target has nothing pending."""
        data = _http("POST", self._url("/api/v1/claudex/fleet/jobs/claim"),
                     data={"target": target}, headers=self._auth_header)
        return data or None

    def complete_fleet_job(self, job_id: str, status: str,
                           sealed_result_b64: Optional[str] = None,
                           error: Optional[str] = None) -> dict:
        payload = {"status": status}
        if sealed_result_b64 is not None:
            payload["sealed_result"] = sealed_result_b64
        if error:
            payload["error"] = error
        return _http("POST", self._url(f"/api/v1/claudex/fleet/jobs/{job_id}/result"),
                     data=payload, headers=self._auth_header)

    def get_fleet_job(self, job_id: str) -> dict:
        return _http("GET", self._url(f"/api/v1/claudex/fleet/jobs/{job_id}"),
                     headers=self._auth_header)

    def list_fleet_jobs(self) -> List[dict]:
        data = _http("GET", self._url("/api/v1/claudex/fleet/jobs"), headers=self._auth_header)
        return data.get("jobs", [])

    def delete_fleet_job(self, job_id: str) -> None:
        _http("DELETE", self._url(f"/api/v1/claudex/fleet/jobs/{job_id}"),
              headers=self._auth_header)


def fill_drop(endpoint: str, drop_id: str, write_token: str, ciphertext: bytes,
              backend: str = "claude") -> dict:
    """Write-once upload from the machine that performed the login. No account
    needed: the single-use write token (header X-Drop-Token) is the credential."""
    import base64

    payload = {"encrypted_data": base64.b64encode(ciphertext).decode("ascii"), "backend": backend}
    return _http("PUT", endpoint.rstrip("/") + f"/api/v1/claudex/drops/{drop_id}", data=payload,
                 headers={"X-Drop-Token": write_token})


# ── code drops, the login machine's side: no account, the write token is all ─
def claim_drop(endpoint: str, code: str) -> dict:
    """Trade a code for ``{drop_id, pake_msg, write_token, label, backend, …}``. The code burns."""
    return _http("POST", endpoint.rstrip("/") + "/api/v1/claudex/drops/claim", data={"code": code})


def answer_drop(endpoint: str, drop_id: str, write_token: str, pake_msg: str, confirm: str) -> dict:
    """Post our SPAKE2 message + key confirmation (accepted once)."""
    return _http("PUT", endpoint.rstrip("/") + f"/api/v1/claudex/drops/{drop_id}/peer",
                 data={"pake_msg": pake_msg, "confirm": confirm}, headers={"X-Drop-Token": write_token})


def peer_drop_status(endpoint: str, drop_id: str, write_token: str) -> dict:
    """``{status, confirm?}``; 410 (cancelled / expired) raises with ``data["status"]``."""
    return _http("GET", endpoint.rstrip("/") + f"/api/v1/claudex/drops/{drop_id}/peer",
                 headers={"X-Drop-Token": write_token})


def peer_burn_drop(endpoint: str, drop_id: str, write_token: str) -> None:
    _http("DELETE", endpoint.rstrip("/") + f"/api/v1/claudex/drops/{drop_id}/peer",
          headers={"X-Drop-Token": write_token})


def login(endpoint: str, username: str, password: str) -> SharingClient:
    """Authenticate to the sharing endpoint and persist credentials.

    Returns a :class:`SharingClient` ready to use.
    """
    endpoint = endpoint.rstrip("/")
    result = _http(
        "POST",
        endpoint + "/api/v1/auth/login",
        data={"username": username, "password": password},
    )
    jwt = result.get("access_token") or result.get("token", "")
    refresh = result.get("refresh_token", "")
    expires_at = result.get("expires_at", "")

    if not jwt:
        raise SharingAPIError(0, "Server did not return an access token")

    creds = SharingCredentials(endpoint)
    creds.save(jwt=jwt, refresh=refresh, expires_at=expires_at)
    return SharingClient(endpoint, jwt, credentials=creds)


def load_client(endpoint: str) -> SharingClient:
    """Load a previously authenticated client for *endpoint*.

    Raises:
        RuntimeError: if no credentials are stored for this endpoint.
    """
    creds = SharingCredentials(endpoint)
    jwt = creds.load_jwt()
    if not jwt:
        raise RuntimeError(
            f"No credentials found for {endpoint}. "
            "Run: claudex share auth"
        )
    return SharingClient(endpoint, jwt, credentials=creds)
