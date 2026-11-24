"""OAuth 2.1 authorization server for the public notes MCP endpoint.

Claude's custom connectors sign in with OAuth: dynamic client registration,
authorization code with PKCE (S256), and refresh tokens. This server has one
owner. Approving a connection needs a request that came over the tailnet
through `tailscale serve`, which sets Tailscale-User-Login (replacing any copy
the client sent) and X-Forwarded-For. Funnel traffic from the internet carries
no identity headers, so it can reach the endpoints but can never approve.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode, urlparse

from aiohttp import web

from study_hub.api_tokens import ApiTokenChecker
from study_hub.auth import iso, now
from study_hub.db import Database

log = logging.getLogger("study_hub.oauth")

# The hosted Claude apps (web, desktop, mobile) all use this callback.
CLAUDE_REDIRECT_URIS = frozenset({"https://claude.ai/api/mcp/auth_callback"})
SCOPE = "notes:read"
SUPPORTED_SCOPES = (SCOPE, "offline_access")
ACCESS_TTL_SEC = 3600
REFRESH_TTL_SEC = 90 * 24 * 3600
CODE_TTL_SEC = 300
CONSENT_TTL_SEC = 600
MAX_CLIENTS = 50
TAILNET_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
STATIC_DIR = Path(__file__).resolve().parents[2] / "static"


class OAuthError(Exception):
    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status

    def response(self) -> web.Response:
        body = {"error": self.error, "error_description": self.description}
        return web.json_response(body, status=self.status, headers=NO_STORE)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def revoke_all(db: Database) -> tuple[int, int]:
    """Delete every OAuth client and token. Claude must then reconnect.

    Static API tokens (api_tokens.py) are separate; `mcp-revoke --all` removes those too."""
    with db.transaction() as conn:
        tokens = conn.execute("DELETE FROM oauth_tokens").rowcount
        clients = conn.execute("DELETE FROM oauth_clients").rowcount
    return clients, tokens


@dataclass(frozen=True)
class AuthRequest:
    client_id: str
    client_name: str
    redirect_uri: str
    code_challenge: str
    state: str
    scope: str
    resource: str

    def form_fields(self) -> dict[str, str]:
        return {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "state": self.state,
            "scope": self.scope,
            "resource": self.resource,
        }


class OAuthServer:
    def __init__(self, db: Database, public_url: str, owner_login: str) -> None:
        self.db = db
        self.issuer = public_url.rstrip("/")
        self.resource = self.issuer + "/mcp"
        self.owner_login = owner_login.strip().lower()
        self._codes: dict[str, tuple[AuthRequest, float]] = {}
        self._secret = secrets.token_bytes(32)
        self.api_tokens = ApiTokenChecker(db)

    # ------------------------------------------------------------- metadata

    @property
    def resource_metadata_url(self) -> str:
        return f"{self.issuer}/.well-known/oauth-protected-resource/mcp"

    def resource_metadata(self) -> dict:
        return {
            "resource": self.resource,
            "authorization_servers": [self.issuer],
            "scopes_supported": [SCOPE],
            "bearer_methods_supported": ["header"],
            "resource_name": "Study Hub notes",
        }

    def server_metadata(self) -> dict:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "registration_endpoint": f"{self.issuer}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(SUPPORTED_SCOPES),
        }

    # ------------------------------------------------------------- identity

    def is_tailnet_owner(self, request: web.Request) -> bool:
        # Funnel marks public-internet requests; they can never carry a trusted identity,
        # whatever identity headers they claim (defense in depth: serve also strips them).
        if request.headers.get("Tailscale-Funnel-Request"):
            return False
        login = request.headers.get("Tailscale-User-Login", "").strip().lower()
        if not login or login != self.owner_login:
            return False
        forwarded = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
        try:
            addr = ipaddress.ip_address(forwarded)
        except ValueError:
            return False
        return any(addr in net for net in TAILNET_NETS)

    # ------------------------------------------------------------- clients

    def register(self, body: object) -> dict:
        if not isinstance(body, dict):
            raise OAuthError("invalid_client_metadata", "Expected a JSON object.")
        uris = body.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
            raise OAuthError("invalid_redirect_uri", "redirect_uris is required.")
        if any(u not in CLAUDE_REDIRECT_URIS for u in uris):
            raise OAuthError("invalid_redirect_uri", "This server only accepts Claude's callback URL.")
        name = str(body.get("client_name") or "MCP client")[:100]
        client_id = secrets.token_urlsafe(24)
        created = now()
        with self.db.transaction() as conn:
            count = conn.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0]
            if count >= MAX_CLIENTS:
                # Drop the oldest registration that never received a token.
                conn.execute(
                    "DELETE FROM oauth_clients WHERE client_id = (SELECT client_id FROM oauth_clients "
                    "WHERE client_id NOT IN (SELECT client_id FROM oauth_tokens) ORDER BY created_at LIMIT 1)"
                )
                count = conn.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0]
            if count < MAX_CLIENTS:
                conn.execute(
                    "INSERT INTO oauth_clients (client_id, client_name, redirect_uris, created_at) VALUES (?, ?, ?, ?)",
                    (client_id, name, json.dumps(uris), iso(created)),
                )
        if count >= MAX_CLIENTS:
            raise OAuthError("invalid_client_metadata", "Too many registered clients.", status=429)
        log.info("registered OAuth client %r", name)
        return {
            "client_id": client_id,
            "client_id_issued_at": int(created.timestamp()),
            "client_name": name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }

    def check_client(self, params: Mapping[str, str]) -> tuple[str, str]:
        """Return (client_name, redirect_uri). Errors here must not redirect."""
        client_id = params.get("client_id", "")
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT client_name, redirect_uris FROM oauth_clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        if row is None:
            raise OAuthError("invalid_client", "Unknown client. Remove the connector in Claude and add it again.")
        redirect_uri = params.get("redirect_uri", "")
        if redirect_uri not in json.loads(row["redirect_uris"]):
            raise OAuthError("invalid_request", "That redirect URI is not registered for this client.")
        return row["client_name"], redirect_uri

    def check_request(self, params: Mapping[str, str], client_name: str, redirect_uri: str) -> AuthRequest:
        """Validate the rest of an authorization request. Errors here redirect to the client."""
        if params.get("response_type") != "code":
            raise OAuthError("unsupported_response_type", "Only response_type=code is supported.")
        challenge = params.get("code_challenge", "")
        if not challenge or params.get("code_challenge_method") != "S256":
            raise OAuthError("invalid_request", "PKCE with code_challenge_method=S256 is required.")
        requested = params.get("scope", "").split() or [SCOPE]
        if any(s not in SUPPORTED_SCOPES for s in requested):
            raise OAuthError("invalid_scope", f"Supported scopes: {' '.join(SUPPORTED_SCOPES)}.")
        scope = " ".join(s for s in SUPPORTED_SCOPES if s in requested or s == SCOPE)
        resource = params.get("resource", "") or self.resource
        if resource.rstrip("/") != self.resource:
            raise OAuthError("invalid_target", f"This server only issues tokens for {self.resource}.")
        return AuthRequest(
            client_id=params["client_id"],
            client_name=client_name,
            redirect_uri=redirect_uri,
            code_challenge=challenge,
            state=params.get("state", ""),
            scope=scope,
            resource=self.resource,
        )

    # ------------------------------------------------------------- consent and codes

    def consent_token(self, req: AuthRequest, issued: int | None = None) -> str:
        issued = int(time.time()) if issued is None else issued
        payload = json.dumps([req.client_id, req.redirect_uri, req.code_challenge, req.state, req.scope, issued])
        mac = hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{issued}.{mac}"

    def check_consent_token(self, req: AuthRequest, token: str) -> bool:
        issued, _, _ = token.partition(".")
        if not issued.isdigit() or time.time() - int(issued) > CONSENT_TTL_SEC:
            return False
        return hmac.compare_digest(self.consent_token(req, int(issued)), token)

    def issue_code(self, req: AuthRequest) -> str:
        clock = time.monotonic()
        self._codes = {c: v for c, v in self._codes.items() if v[1] > clock}
        code = secrets.token_urlsafe(32)
        self._codes[code] = (req, clock + CODE_TTL_SEC)
        return code

    @staticmethod
    def redirect_with(redirect_uri: str, **params: str) -> str:
        sep = "&" if urlparse(redirect_uri).query else "?"
        return redirect_uri + sep + urlencode({k: v for k, v in params.items() if v})

    # ------------------------------------------------------------- tokens

    def token(self, form: Mapping[str, str]) -> dict:
        grant = form.get("grant_type")
        if grant == "authorization_code":
            return self._exchange_code(form)
        if grant == "refresh_token":
            return self._refresh(form)
        raise OAuthError("unsupported_grant_type", "Use authorization_code or refresh_token.")

    def _exchange_code(self, form: Mapping[str, str]) -> dict:
        entry = self._codes.pop(form.get("code", ""), None)
        if entry is None or entry[1] < time.monotonic():
            raise OAuthError("invalid_grant", "Unknown or expired authorization code.")
        req = entry[0]
        if form.get("client_id", "") != req.client_id:
            raise OAuthError("invalid_grant", "The code was issued to a different client.")
        if form.get("redirect_uri") and form["redirect_uri"] != req.redirect_uri:
            raise OAuthError("invalid_grant", "redirect_uri does not match the authorization request.")
        verifier = form.get("code_verifier", "")
        if not verifier or not hmac.compare_digest(pkce_s256(verifier), req.code_challenge):
            raise OAuthError("invalid_grant", "PKCE verification failed.")
        if form.get("resource") and form["resource"].rstrip("/") != self.resource:
            raise OAuthError("invalid_target", f"This server only issues tokens for {self.resource}.")
        return self._issue_tokens(req.client_id, req.scope)

    def _refresh(self, form: Mapping[str, str]) -> dict:
        hashed = token_hash(form.get("refresh_token", ""))
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT client_id, scope, expires_at FROM oauth_tokens WHERE token_hash = ? AND kind = 'refresh'",
                (hashed,),
            ).fetchone()
            if row is None or row["expires_at"] < iso(now()):
                raise OAuthError("invalid_grant", "Unknown or expired refresh token.")
            if form.get("client_id") and form["client_id"] != row["client_id"]:
                raise OAuthError("invalid_grant", "The refresh token was issued to a different client.")
            # Rotate: the old refresh token stops working once the new pair is issued.
            conn.execute("DELETE FROM oauth_tokens WHERE token_hash = ?", (hashed,))
        return self._issue_tokens(row["client_id"], row["scope"])

    def _issue_tokens(self, client_id: str, scope: str) -> dict:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        issued = now()
        rows = [
            (token_hash(access), "access", client_id, scope, iso(issued + timedelta(seconds=ACCESS_TTL_SEC)), iso(issued)),
            (token_hash(refresh), "refresh", client_id, scope, iso(issued + timedelta(seconds=REFRESH_TTL_SEC)), iso(issued)),
        ]
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM oauth_tokens WHERE expires_at < ?", (iso(issued),))
            conn.executemany(
                "INSERT INTO oauth_tokens (token_hash, kind, client_id, scope, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": ACCESS_TTL_SEC,
            "refresh_token": refresh,
            "scope": scope,
        }

    def bearer_identity(self, request: web.Request) -> str | None:
        """Who a valid bearer token belongs to: 'api:<name>' for a static API token,
        'oauth:<client_id>' for an OAuth access token, or None."""
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            return None
        name = self.api_tokens.check(token)
        if name is not None:
            return f"api:{name}"
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT client_id, expires_at FROM oauth_tokens WHERE token_hash = ? AND kind = 'access'",
                (token_hash(token),),
            ).fetchone()
        if row is None or row["expires_at"] < iso(now()):
            return None
        return f"oauth:{row['client_id']}"

    def check_bearer(self, request: web.Request) -> bool:
        return self.bearer_identity(request) is not None

    def unauthorized(self, request: web.Request) -> web.Response:
        challenge = f'Bearer resource_metadata="{self.resource_metadata_url}", scope="{SCOPE}"'
        if request.headers.get("Authorization"):
            challenge += ', error="invalid_token"'
        return web.json_response(
            {"error": "unauthorized", "error_description": "Sign in through your MCP client."},
            status=401,
            headers={"WWW-Authenticate": challenge, **NO_STORE},
        )


# ----------------------------------------------------------------- HTTP handlers

OAUTH = web.AppKey("oauth", OAuthServer)


def _esc(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def page(title: str, content: str, status: int = 200) -> web.Response:
    html = (STATIC_DIR / "oauth_page.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    html = html.replace("{{css}}", css).replace("{{title}}", _esc(title)).replace("{{content}}", content)
    return web.Response(text=html, content_type="text/html", status=status)


def message_page(title: str, message: str, status: int) -> web.Response:
    return page(title, f"<h1>{_esc(title)}</h1><p class='lede'>{_esc(message)}</p>", status)


NOT_OWNER = (
    "Approve connections from a device on this server's tailnet, signed in as its owner: "
    "turn Tailscale on, then click Connect in Claude again. Requests from the public internet can't approve."
)


async def well_known_resource(request: web.Request) -> web.Response:
    return web.json_response(request.app[OAUTH].resource_metadata())


async def well_known_server(request: web.Request) -> web.Response:
    return web.json_response(request.app[OAUTH].server_metadata())


async def register(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except ValueError:
        body = None
    try:
        info = request.app[OAUTH].register(body)
    except OAuthError as exc:
        return exc.response()
    return web.json_response(info, status=201, headers=NO_STORE)


async def _authorize_request(request: web.Request, params: Mapping[str, str]) -> AuthRequest | web.Response:
    server = request.app[OAUTH]
    if not server.is_tailnet_owner(request):
        log.warning(
            "refused /authorize without tailnet owner identity (from %s; login header %s; funnel header %s)",
            request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or "-",
            "present" if request.headers.get("Tailscale-User-Login") else "absent",
            "present" if request.headers.get("Tailscale-Funnel-Request") else "absent",
        )
        return message_page("Approve from your tailnet", NOT_OWNER, 403)
    try:
        client_name, redirect_uri = server.check_client(params)
    except OAuthError as exc:
        return message_page("Can't connect", exc.description, 400)
    try:
        return server.check_request(params, client_name, redirect_uri)
    except OAuthError as exc:
        location = server.redirect_with(
            redirect_uri, error=exc.error, error_description=exc.description, state=params.get("state", "")
        )
        raise web.HTTPSeeOther(location) from exc


async def authorize_get(request: web.Request) -> web.Response:
    req = await _authorize_request(request, request.query)
    if isinstance(req, web.Response):
        return req
    server = request.app[OAUTH]
    fields = {**req.form_fields(), "consent": server.consent_token(req)}
    hidden = "\n".join(f"<input type='hidden' name='{_esc(k)}' value='{_esc(v)}'>" for k, v in fields.items())
    login = _esc(request.headers.get("Tailscale-User-Login", ""))
    content = f"""
<h1>Connect to Study Hub notes?</h1>
<p class="lede"><strong>{_esc(req.client_name)}</strong> is asking for read-only access to the notes
library: list subjects, search notes, and read notes.</p>
<form method="post" action="/authorize">
{hidden}
<div class="row">
  <button type="submit" name="decision" value="approve">Approve</button>
  <button type="submit" name="decision" value="deny" class="secondary">Deny</button>
</div>
</form>
<p class="fine">Approving sends you back to <strong>{_esc(urlparse(req.redirect_uri).hostname or "")}</strong>.
Only approve if you just clicked Connect there. Signed in to the tailnet as {login}.</p>
"""
    return page("Connect to Study Hub notes", content)


async def authorize_post(request: web.Request) -> web.Response:
    form = {k: str(v) for k, v in (await request.post()).items()}
    req = await _authorize_request(request, form)
    if isinstance(req, web.Response):
        return req
    server = request.app[OAUTH]
    if not server.check_consent_token(req, form.get("consent", "")):
        return message_page("This page expired", "Go back to Claude and click Connect again.", 400)
    if form.get("decision") != "approve":
        log.info("denied OAuth client %r", req.client_name)
        raise web.HTTPSeeOther(server.redirect_with(req.redirect_uri, error="access_denied", state=req.state))
    code = server.issue_code(req)
    log.info("approved OAuth client %r", req.client_name)
    raise web.HTTPSeeOther(server.redirect_with(req.redirect_uri, code=code, state=req.state))


async def token(request: web.Request) -> web.Response:
    form = {k: str(v) for k, v in (await request.post()).items()}
    try:
        body = request.app[OAUTH].token(form)
    except OAuthError as exc:
        if exc.error == "invalid_grant":
            log.warning("token request refused: %s", exc.description)
        return exc.response()
    return web.json_response(body, headers=NO_STORE)


def add_oauth_routes(app: web.Application) -> None:
    app.add_routes(
        [
            web.get("/.well-known/oauth-protected-resource", well_known_resource),
            web.get("/.well-known/oauth-protected-resource/mcp", well_known_resource),
            web.get("/.well-known/oauth-authorization-server", well_known_server),
            web.post("/register", register),
            web.get("/authorize", authorize_get),
            web.post("/authorize", authorize_post),
            web.post("/token", token),
        ]
    )
