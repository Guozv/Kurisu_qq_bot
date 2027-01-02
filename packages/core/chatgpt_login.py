"""Sign in with ChatGPT for the owner's Kurisu public research requests only."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import secrets
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from packages.core import ai_egress, gpt_recovery

AUTH = "https://auth.openai.com"
API = "https://api.openai.com/v1"
TOKEN = AUTH + "/api/accounts/oauth/token"
PLAN = "chatgpt.tokens.use.direct"
SCOPES = "openid profile email offline_access resource.invoke " + PLAN
DEFAULT_DIR = Path("secrets/kurisu-search")
DYNAMIC = "dynamic_agent_client"
_CONNECT_BACKOFF = (0.25, 0.5)


class LoginError(RuntimeError):
    """Only a stable, non-sensitive error code can escape the transport."""


class _Unsent(LoginError):
    """The transport proved that no grant bytes could have reached the issuer."""


def _unconfirmed(data):
    record = data.get("pending")
    return "pending" in data and not (
        isinstance(record, dict)
        and isinstance(record.get("grant"), dict)
        and type(record.get("at")) in (int, float)
    )


@dataclass(frozen=True, repr=False)
class Attempt:
    state: str
    nonce: str
    verifier: str
    redirect: str
    client_id: str
    revision: str
    until: float


@dataclass(frozen=True, repr=False)
class Access:
    token: str
    model: str
    revision: str


def _valid(value):
    return isinstance(value, str) and 0 < len(value) <= 64_000 and value.isascii() and value.isprintable()


class ChatGPTLogin:
    def __init__(self, root=DEFAULT_DIR, *, transport=None):
        self.root = Path(root)
        ai_egress.guard_directory(self.root)
        self.file = self.root / "session.json"
        self.transport = transport

    @contextmanager
    def _guard(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or self.root.stat().st_mode & 0o077:
            raise LoginError("directory_permissions")
        # The short-lived management process and the bot share rotating tokens.
        with (self.root / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _read(self):
        try:
            if self.file.is_symlink() or self.file.stat().st_mode & 0o077:
                raise LoginError("directory_permissions")
            record = json.loads(self.file.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise LoginError("configuration")
            return record
        except FileNotFoundError:
            return {}
        except ValueError:
            raise LoginError("configuration") from None

    def _save(self, record):
        fd, name = tempfile.mkstemp(dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(record, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, self.file)
            # The grant-consumption marker must survive a crash after the POST.
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(name).unlink(missing_ok=True)

    def _request(self, method, url, **kwargs):
        stage = "exchange" if url == TOKEN else "keys" if url.endswith("jwks.json") else "service"
        submitted = False
        try:
            response = None
            route = ai_egress.route()
            for attempt in range(len(_CONNECT_BACKOFF) + 1):
                if ai_egress.route() != route:
                    raise _Unsent(stage + "_network")

                def trace(name, info):
                    nonlocal submitted
                    if name.endswith((".send_request_headers.started", ".send_request_body.started")):
                        if getattr(info.get("request"), "method", None) != b"CONNECT" and not submitted:
                            if ai_egress.route() != route:
                                raise _Unsent(stage + "_network")
                            submitted = True

                try:
                    with httpx.Client(
                        timeout=httpx.Timeout(30, connect=10),
                        # Retry connection establishment only, never replay a one-use
                        # grant after it has been sent to the token endpoint.
                        transport=self.transport or httpx.HTTPTransport(proxy=route[0], retries=0, trust_env=False),
                        follow_redirects=False,
                        trust_env=False,
                    ) as client:
                        response = client.request(method, url, extensions={"trace": trace}, **kwargs)
                    break
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    if submitted or gpt_recovery.certificate_error(exc) or attempt >= len(_CONNECT_BACKOFF):
                        raise
                    time.sleep(_CONNECT_BACKOFF[attempt])
            if response.status_code != 200:
                    try:
                        error = response.json().get("error")
                        code = error.get("code") if isinstance(error, dict) else error
                        if code == "unsupported_country_region_territory":
                            raise LoginError("region")
                        if code in ("invalid_grant", "invalid_client"):
                            raise LoginError(code)
                    except (ValueError, AttributeError):
                        pass
                    raise LoginError(f"{stage}_http_{response.status_code}")
            obj = response.json() if response.content else {}
            if not isinstance(obj, dict):
                raise ValueError
            return obj
        except (httpx.HTTPError, OSError, gpt_recovery.GPTFailure) as exc:
            reason = "_timeout" if isinstance(exc, httpx.TimeoutException) else "_network"
            # Only the stock transport guarantees write traces. An injected
            # transport's missing trace cannot prove a read/write error was safe.
            safe = not submitted and (
                self.transport is None
                or isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, gpt_recovery.GPTFailure))
            )
            error = _Unsent if safe else LoginError
            raise error(stage + reason) from None
        except ValueError:
            raise LoginError(stage + "_json") from None

    def begin(self, port):
        with self._guard():
            data = self._read()
            if not data.get("host"):
                data["host"] = uuid.uuid4().urn
                self._save(data)
            elif not data.get("client_id") and len(data["host"]) == 36:
                # Early attempts stored a bare UUID. Keep the original identity
                # and add the URI scheme required by dynamic client registration.
                host = uuid.UUID(data["host"])
                if host.version != 4:
                    raise LoginError("configuration")
                data["host"] = host.urn
                self._save(data)
            attempt = Attempt(
                secrets.token_urlsafe(32),
                secrets.token_urlsafe(32),
                secrets.token_urlsafe(64),
                f"http://127.0.0.1:{int(port)}/auth/callback",
                data.get("client_id", DYNAMIC),
                data.get("revision", ""),
                time.monotonic() + 600,
            )
            challenge = hashlib.sha256(attempt.verifier.encode("ascii")).digest()
            args = dict(
                response_type="code",
                resource=API,
                scope=SCOPES,
                redirect_uri=attempt.redirect,
                state=attempt.state,
                nonce=attempt.nonce,
                client_id=attempt.client_id,
                ext_agent_host_id=data["host"],
                code_challenge_method="S256",
                code_challenge=base64.urlsafe_b64encode(challenge).decode("ascii").rstrip("="),
            )
            if attempt.client_id == DYNAMIC:
                args["agent_name_hint"] = "Kurisu QQ Bot"
            elif data.get("id_token") and PLAN not in data.get("scopes", []):
                args["prompt"] = "consent"
            return attempt, AUTH + "/api/accounts/authorize?" + urlencode(args)

    def _identity(self, token, client_id, nonce):
        try:
            kid = jwt.get_unverified_header(token)["kid"]
            keys = self._request("GET", AUTH + "/.well-known/jwks.json")["keys"]
            [jwk] = [k for k in keys if k["kid"] == kid and k.get("use", "sig") == "sig"]
            key = jwt.PyJWK.from_dict(jwk, algorithm="RS256")
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=AUTH,
                audience=client_id,
                leeway=30,
                options={"require": ["iss", "aud", "exp", "sub"]},
            )
            if nonce is not None and not secrets.compare_digest(claims["nonce"], nonce):
                raise ValueError
            if claims.get("azp", client_id) != client_id or not _valid(claims["sub"]):
                raise ValueError
            return claims
        except (jwt.PyJWTError, KeyError, ValueError, TypeError, AttributeError):
            raise LoginError("identity") from None

    def _verified(self, old, grant, nonce=None):
        fresh = nonce is not None
        token = grant.get("access_token")
        expiry = grant.get("expires_in")
        if isinstance(expiry, str) and expiry.isascii() and expiry.isdigit() and len(expiry) <= 9:
            expiry = int(expiry)
        if (
            not _valid(token)
            or type(expiry) is not int
            or expiry <= 0
            or str(grant.get("token_type", "bearer")).lower() != "bearer"
        ):
            raise LoginError("token" if not _valid(token) else "token_format")
        data = dict(old)
        if fresh or grant.get("id_token"):
            claims = self._identity(grant.get("id_token"), old["client_id"], nonce)
            if old.get("subject") and old["subject"] != claims["sub"]:
                raise LoginError("identity")
            data.update(subject=claims["sub"], email=claims.get("email", ""), id_token=grant["id_token"])
        if fresh or "scope" in grant:
            scope = grant.get("scope", "")
            if not isinstance(scope, str):
                raise LoginError("scope")
            data["scopes"] = scope.split()
        refresh = grant.get("refresh_token")
        if (refresh is not None or not fresh) and not _valid(refresh):
            raise LoginError("refresh")
        data.update(access_token=token, refresh_token=refresh or "", expires_at=time.time() + expiry)
        data.pop("pending", None)
        return data

    def finish(self, attempt, params):
        if (
            not attempt
            or time.monotonic() > attempt.until
            or not _valid(params.get("state"))
            or not secrets.compare_digest(params["state"], attempt.state)
        ):
            raise LoginError("state")
        if params.get("error") == "unsupported_country_region_territory":
            raise LoginError("region")
        if params.get("error") or not _valid(params.get("code")):
            raise LoginError("denied")
        client = params.get("client_id", attempt.client_id)
        if (
            not _valid(client)
            or client == DYNAMIC
            or len(client) > 256
            or (attempt.client_id != DYNAMIC and client != attempt.client_id)
        ):
            raise LoginError("client")
        with self._guard():
            old = self._read()
            if old.get("revision", "") != attempt.revision or not old.get("host"):
                raise LoginError("state")
            # A new registration and its one-use grant have different lifetimes.
            # Keep the issued ID on exchange failure, without marking it connected.
            if attempt.client_id == DYNAMIC and client.startswith("oaiapp_"):
                old["client_id"] = client
            # Consume this callback before exchanging its one-use code. Even a
            # repeated callback after a lost response must start a new login.
            old["revision"] = secrets.token_hex(16)
            self._save(old)
            grant = self._request(
                "POST",
                TOKEN,
                data=dict(
                    grant_type="authorization_code",
                    code=params["code"],
                    code_verifier=attempt.verifier,
                    client_id=client,
                    redirect_uri=attempt.redirect,
                    resource=API,
                ),
            )
            data = self._verified(dict(old, client_id=client), grant, attempt.nonce)
            data.update(revision=secrets.token_hex(16), model="", models=[])
            self._save(data)
        if PLAN in data["scopes"]:
            self.catalog()

    def _renew(self, data):
        if not data.get("access_token") or PLAN not in data.get("scopes", ()):
            raise LoginError("disconnected")
        if "pending" not in data and data["expires_at"] > time.time() + 120:
            return data
        if _unconfirmed(data):
            raise LoginError("refresh_uncertain")
        if "pending" not in data:
            if not data.get("refresh_token"):
                raise LoginError("expired")
            # The issuer rotates single-use tokens. Do not leave a reusable
            # token on disk while a POST could have been accepted. The caller
            # holds _guard across this transition, including across processes.
            self._save(dict(data, refresh_token="", pending={"state": "unconfirmed"}))
            try:
                grant = self._request(
                    "POST",
                    TOKEN,
                    data=dict(
                        grant_type="refresh_token",
                        client_id=data["client_id"],
                        refresh_token=data["refresh_token"],
                        resource=API,
                    ),
                )
            except _Unsent:
                self._save(data)
                raise
            except LoginError as exc:
                if str(exc) in ("exchange_timeout", "exchange_network", "exchange_json"):
                    raise LoginError("refresh_uncertain") from None
                raise
            # Keep the received grant for validation retries. An outage fetching
            # the signing keys must never require another token exchange.
            data = dict(data, refresh_token="", pending={"grant": grant, "at": time.time()})
            self._save(data)
        record = data["pending"]
        updated = self._verified(data, record["grant"])
        updated["expires_at"] = record["at"] + int(record["grant"]["expires_in"])
        self._save(updated)
        if PLAN not in updated.get("scopes", ()) or updated["expires_at"] <= time.time():
            raise LoginError("expired")
        return updated

    def catalog(self):
        with self._guard():
            data = self._renew(self._read())
            result = self._request(
                "GET", API + "/models", headers={"Authorization": "Bearer " + data["access_token"]}
            )
            entries = result.get("models")
            if not isinstance(entries, list):
                raise LoginError("models")
            models = {
                m["slug"]: str(m.get("display_name") or m["slug"])[:96]
                for m in entries
                if isinstance(m, dict) and m.get("visibility") == "list" and _valid(m.get("slug"))
            }
            if not models:
                raise LoginError("models")
            if not data.get("model"):
                data.update(model=next(iter(models)), revision=secrets.token_hex(16))
            self._save(dict(data, models=models))
            return models

    def select(self, model):
        with self._guard():
            data = self._read()
            if model not in data.get("models", {}):
                raise LoginError("model")
            self._save(dict(data, model=model, revision=secrets.token_hex(16)))

    def status(self):
        data = self._read()
        return dict(
            connected=bool(data.get("access_token")) and not _unconfirmed(data),
            plan=PLAN in data.get("scopes", []) and not _unconfirmed(data),
            model=data.get("model", ""),
            models=data.get("models", {}),
            email=data.get("email", ""),
        )

    def access(self):
        if not self.file.is_file():
            raise LoginError("disconnected")
        with self._guard():
            data = self._renew(self._read())
            if not data.get("model") or data["model"] not in data.get("models", {}):
                raise LoginError("model")
            return Access(data["access_token"], data["model"], data["revision"])

    def current(self, revision):
        data = self._read()
        return bool(
            "pending" not in data
            and data.get("access_token")
            and PLAN in data.get("scopes", [])
            and data.get("revision") == revision
        )

    def logout(self):
        with self._guard():
            data = self._read()
            refresh = data.get("refresh_token")
            if "pending" in data:
                refresh = None if _unconfirmed(data) else data["pending"]["grant"].get("refresh_token")
            # Stop workers before attempting remote revocation.
            keep = {k: data[k] for k in ("host", "client_id", "subject") if k in data}
            self._save(dict(keep, revision=secrets.token_hex(16)))
            if not _valid(refresh):
                return "pending" not in data
            try:
                url = self._request("GET", AUTH + "/.well-known/openid-configuration")["revocation_endpoint"]
                if urlsplit(url).scheme != "https" or urlsplit(url).netloc != "auth.openai.com":
                    return False
                self._request(
                    "POST",
                    url,
                    data=dict(token=refresh, token_type_hint="refresh_token", client_id=data["client_id"]),
                )
                return True
            except (LoginError, ValueError, TypeError, KeyError):
                return False
