"""Minimal OAuth 2.1 authorization server for MCP clients (ChatGPT, Claude, ...).

* RFC 9728 protected resource metadata, RFC 8414 server metadata
* RFC 7591 dynamic client registration
* Authorization code + PKCE (S256) and refresh tokens (rotated)
* The consent page requires the gateway's approval password (defaults to GATEWAY_ADMIN_TOKEN) and lets the
  approver grant a subset of scopes; the approver name is recorded as the principal in the audit log.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import secrets as pysecrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .config import ALL_SCOPES, SCOPE_DESCRIPTIONS
from .models import OAuthClient, OAuthGrant
from .security import hash_token, new_token, safe_equals

CODE_TTL = timedelta(minutes=10)


def _now():
    return datetime.now(timezone.utc)


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _err(code: str, desc: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": code, "error_description": desc}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def _redirect_ok(uri: str) -> bool:
    p = urlparse(uri)
    if p.scheme == "https" and p.netloc:
        return True
    return p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1", "::1")


def build_router(rt) -> APIRouter:
    r = APIRouter()
    s = rt.settings

    def prm() -> dict:
        return {"resource": s.mcp_resource_url, "authorization_servers": [s.public_base_url],
                "scopes_supported": list(ALL_SCOPES), "bearer_methods_supported": ["header"],
                "resource_name": "Voice Agent Gateway"}

    @r.get("/.well-known/oauth-protected-resource")
    @r.get("/.well-known/oauth-protected-resource/mcp")
    async def protected_resource():
        return prm()

    def asm() -> dict:
        b = s.public_base_url
        return {"issuer": b, "authorization_endpoint": f"{b}/oauth/authorize", "token_endpoint": f"{b}/oauth/token",
                "registration_endpoint": f"{b}/oauth/register", "revocation_endpoint": f"{b}/oauth/revoke",
                "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
                "scopes_supported": list(ALL_SCOPES)}

    @r.get("/.well-known/oauth-authorization-server")
    @r.get("/.well-known/oauth-authorization-server/mcp")
    @r.get("/.well-known/openid-configuration")
    async def auth_server_metadata():
        return asm()

    # ------------------------------------------------------------------ registration
    @r.post("/oauth/register")
    async def register(request: Request):
        try:
            body = await request.json()
        except Exception:
            return _err("invalid_client_metadata", "JSON body required")
        uris = body.get("redirect_uris") or []
        if not uris or not all(isinstance(u, str) and _redirect_ok(u) for u in uris):
            return _err("invalid_redirect_uri", "redirect_uris must be https (or http on localhost)")
        method = body.get("token_endpoint_auth_method") or "none"
        if method not in ("none", "client_secret_post", "client_secret_basic"):
            return _err("invalid_client_metadata", f"unsupported token_endpoint_auth_method {method}")
        client_id = "vgc_" + pysecrets.token_urlsafe(16)
        secret = pysecrets.token_urlsafe(32) if method != "none" else None
        name = str(body.get("client_name") or "MCP client")[:200]
        async with rt.session() as db:
            db.add(OAuthClient(client_id=client_id, client_name=name, redirect_uris=uris, auth_method=method,
                               secret_hash=hash_token(secret) if secret else None))
            await db.commit()
        out = {"client_id": client_id, "client_id_issued_at": int(_now().timestamp()), "client_name": name,
               "redirect_uris": uris, "token_endpoint_auth_method": method,
               "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
        if secret:
            out["client_secret"] = secret
            out["client_secret_expires_at"] = 0
        return JSONResponse(out, status_code=201)

    # ------------------------------------------------------------------ authorize
    async def load_client(client_id: str) -> OAuthClient | None:
        async with rt.session() as db:
            return await db.get(OAuthClient, client_id or "")

    def consent_page(client: OAuthClient, q: dict, scopes: list[str], error: str | None = None) -> HTMLResponse:
        hidden = "".join(f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
                         for k, v in q.items() if k != "scope")
        boxes = "".join(
            f'<label><input type="checkbox" name="scope" value="{sc}" {"checked" if sc in scopes else ""}> '
            f'<b>{sc}</b> &mdash; {html.escape(SCOPE_DESCRIPTIONS[sc])}</label><br>' for sc in ALL_SCOPES)
        host = urlparse(q.get("redirect_uri", "")).netloc
        err = f'<p style="color:#b00">{html.escape(error)}</p>' if error else ""
        body = f"""<!doctype html><html><head><meta charset="utf-8"><title>Authorize access</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{{font-family:system-ui,sans-serif;max-width:560px;margin:40px auto;padding:0 16px;line-height:1.5}}
input[type=password],input[type=text]{{width:100%;padding:8px;margin:4px 0 12px}}button{{padding:10px 18px}}</style>
</head><body><h2>Voice Agent Gateway</h2>
<p><b>{html.escape(client.client_name)}</b> (redirects to <code>{html.escape(host)}</code>) is asking for access.</p>
{err}<form method="post" action="/oauth/authorize">{hidden}
<p>Grant these permissions:</p>{boxes}<br>
<label>Your name (recorded in the audit log)<input type="text" name="approver" required maxlength="80"></label>
<label>Gateway approval password<input type="password" name="password" required autocomplete="current-password"></label>
<button type="submit" name="decision" value="approve">Approve</button>
<button type="submit" name="decision" value="deny">Deny</button></form></body></html>"""
        return HTMLResponse(body, headers={"X-Frame-Options": "DENY", "Cache-Control": "no-store"})

    def check_request(client: OAuthClient | None, q: dict) -> str | None:
        if client is None:
            return "unknown client_id"
        if q.get("redirect_uri") not in client.redirect_uris:
            return "redirect_uri is not registered for this client"
        if q.get("response_type") != "code":
            return "response_type must be code"
        if not q.get("code_challenge") or q.get("code_challenge_method", "S256") != "S256":
            return "PKCE with S256 is required"
        return None

    @r.get("/oauth/authorize")
    async def authorize_get(request: Request):
        q = dict(request.query_params)
        client = await load_client(q.get("client_id", ""))
        problem = check_request(client, q)
        if problem:
            return HTMLResponse(f"<h3>Invalid authorization request</h3><p>{html.escape(problem)}</p>", status_code=400)
        req_scopes = [x for x in q.get("scope", "").split() if x in ALL_SCOPES] or ["read", "config", "calls"]
        return consent_page(client, q, req_scopes)

    @r.post("/oauth/authorize")
    async def authorize_post(request: Request):
        form = await request.form()
        q = {k: str(v) for k, v in form.items() if k not in ("scope", "password", "approver", "decision")}
        client = await load_client(q.get("client_id", ""))
        problem = check_request(client, q)
        if problem:
            return HTMLResponse(f"<h3>Invalid authorization request</h3><p>{html.escape(problem)}</p>", status_code=400)
        redirect = q["redirect_uri"]
        sep = "&" if "?" in redirect else "?"
        state = {"state": q["state"]} if q.get("state") else {}
        if form.get("decision") != "approve":
            return RedirectResponse(f"{redirect}{sep}{urlencode({'error': 'access_denied', **state})}", status_code=302)
        scopes = [x for x in form.getlist("scope") if x in ALL_SCOPES]
        password = s.oauth_approval_password or s.admin_token
        if not password or not safe_equals(str(form.get("password", "")), password):
            await asyncio.sleep(1.0)
            return consent_page(client, q, scopes or ["read"], "Wrong approval password.")
        if not scopes:
            return consent_page(client, q, ["read"], "Select at least one permission.")
        approver = str(form.get("approver", "")).strip()[:80] or "unknown"
        code = new_token("vac", 24)
        async with rt.session() as db:
            db.add(OAuthGrant(token_hash=hash_token(code), kind="code", client_id=client.client_id,
                              principal=f"{approver} via {client.client_name}", scopes=scopes,
                              redirect_uri=redirect, code_challenge=q["code_challenge"], resource=q.get("resource"),
                              expires_at=_now() + CODE_TTL))
            await db.commit()
        return RedirectResponse(f"{redirect}{sep}{urlencode({'code': code, **state})}", status_code=302)

    # ------------------------------------------------------------------ token
    async def authenticate_client(request: Request, form) -> tuple[OAuthClient | None, str | None]:
        client_id, secret = form.get("client_id"), form.get("client_secret")
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("basic "):
            try:
                cid, _, sec = base64.b64decode(auth[6:]).decode().partition(":")
                from urllib.parse import unquote
                client_id, secret = unquote(cid), unquote(sec)
            except Exception:
                return None, "malformed basic auth"
        client = await load_client(str(client_id or ""))
        if client is None:
            return None, "unknown client"
        if client.auth_method != "none":
            if not secret or not safe_equals(hash_token(str(secret)), client.secret_hash):
                return None, "client authentication failed"
        return client, None

    async def issue(db, client_id: str, principal: str, scopes: list[str], resource: str | None) -> dict:
        access, refresh = new_token("vat"), new_token("vrt")
        db.add(OAuthGrant(token_hash=hash_token(access), kind="access", client_id=client_id, principal=principal,
                          scopes=scopes, resource=resource, expires_at=_now() + timedelta(seconds=s.oauth_access_ttl)))
        db.add(OAuthGrant(token_hash=hash_token(refresh), kind="refresh", client_id=client_id, principal=principal,
                          scopes=scopes, resource=resource, expires_at=_now() + timedelta(seconds=s.oauth_refresh_ttl)))
        return {"access_token": access, "token_type": "Bearer", "expires_in": s.oauth_access_ttl,
                "refresh_token": refresh, "scope": " ".join(scopes)}

    @r.post("/oauth/token")
    async def token(request: Request):
        form = await request.form()
        client, problem = await authenticate_client(request, form)
        if client is None:
            return _err("invalid_client", problem or "invalid client", 401)
        gt = form.get("grant_type")
        async with rt.session() as db:
            if gt == "authorization_code":
                g = await db.get(OAuthGrant, hash_token(str(form.get("code", ""))))
                if not g or g.kind != "code" or g.revoked or g.client_id != client.client_id or _aware(g.expires_at) < _now():
                    return _err("invalid_grant", "authorization code is invalid or expired")
                if form.get("redirect_uri") and form.get("redirect_uri") != g.redirect_uri:
                    return _err("invalid_grant", "redirect_uri mismatch")
                verifier = str(form.get("code_verifier", ""))
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                if not verifier or not safe_equals(challenge, g.code_challenge):
                    return _err("invalid_grant", "PKCE verification failed")
                g.revoked = True
                out = await issue(db, client.client_id, g.principal, g.scopes, g.resource)
            elif gt == "refresh_token":
                g = await db.get(OAuthGrant, hash_token(str(form.get("refresh_token", ""))))
                if not g or g.kind != "refresh" or g.revoked or g.client_id != client.client_id or _aware(g.expires_at) < _now():
                    return _err("invalid_grant", "refresh token is invalid or expired")
                scopes = g.scopes
                if form.get("scope"):
                    want = str(form["scope"]).split()
                    if not set(want) <= set(g.scopes):
                        return _err("invalid_scope", "cannot widen scopes on refresh")
                    scopes = want
                g.revoked = True  # rotation
                out = await issue(db, client.client_id, g.principal, scopes, g.resource)
            else:
                return _err("unsupported_grant_type", f"grant_type {gt!r} is not supported")
            await db.commit()
        return JSONResponse(out, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @r.post("/oauth/revoke")
    async def revoke(request: Request):
        form = await request.form()
        client, _ = await authenticate_client(request, form)
        async with rt.session() as db:
            g = await db.get(OAuthGrant, hash_token(str(form.get("token", ""))))
            if g and client and g.client_id == client.client_id:
                g.revoked = True
                await db.commit()
        return JSONResponse({}, status_code=200)

    return r
