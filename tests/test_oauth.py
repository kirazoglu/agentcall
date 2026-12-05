"""OAuth 2.1 flow used by remote MCP clients such as ChatGPT: discovery, DCR, consent with scope
selection, PKCE, token use on /mcp, refresh rotation and audit attribution."""
import base64
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from conftest import ADMIN
from mcp_client import ToolFailed, mcp_client

REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


async def authorize(c: httpx.AsyncClient, client_id: str, scopes: list[str], password=ADMIN, approver="Mehmet"):
    verifier, challenge = pkce()
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "code_challenge": challenge,
         "code_challenge_method": "S256", "state": "xyz", "scope": "read config calls",
         "resource": str(c.base_url) + "/mcp"}
    page = await c.get("/oauth/authorize", params=q)
    assert page.status_code == 200 and "Gateway approval password" in page.text
    form = {k: v for k, v in q.items() if k != "scope"}
    form.update({"approver": approver, "password": password, "decision": "approve"})
    form["scope"] = list(scopes)
    r = await c.post("/oauth/authorize", data=form)
    return r, verifier


async def test_oauth_flow_with_scoped_consent(live):
    async with httpx.AsyncClient(base_url=live.base, follow_redirects=False) as c:
        meta = (await c.get("/.well-known/oauth-authorization-server")).json()
        assert meta["code_challenge_methods_supported"] == ["S256"] and meta["registration_endpoint"].endswith("/oauth/register")
        reg = (await c.post("/oauth/register", json={"client_name": "ChatGPT", "redirect_uris": [REDIRECT],
                                                      "token_endpoint_auth_method": "none"})).json()
        cid = reg["client_id"]

        bad, _ = await authorize(c, cid, ["read"], password="wrong")
        assert bad.status_code == 200 and "Wrong approval password" in bad.text

        r, verifier = await authorize(c, cid, ["read", "config"])
        assert r.status_code == 302
        loc = urlparse(r.headers["location"])
        q = parse_qs(loc.query)
        assert loc.netloc == "chatgpt.com" and q["state"] == ["xyz"]
        code = q["code"][0]

        bad = await c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                                  "redirect_uri": REDIRECT, "code_verifier": "wrong-verifier"})
        assert bad.status_code == 400
        tok = (await c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                                   "redirect_uri": REDIRECT, "code_verifier": verifier})).json()
        assert tok["scope"] == "read config"
        replay = await c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                                     "redirect_uri": REDIRECT, "code_verifier": verifier})
        assert replay.status_code == 400  # codes are single-use

    async with mcp_client(live.base, tok["access_token"]) as m:
        await m.call("create_carrier_connection", name="Sim", adapter="test")
        with pytest.raises(ToolFailed) as e:
            await m.call("simulate_inbound_call", to="+4969000000")
        assert e.value.data["details"]["required"] == "calls"
        audit = await m.call("list_audit_log")
        assert audit["items"][0]["actor"] == "Mehmet via ChatGPT" and audit["items"][0]["actor_kind"] == "oauth"

    async with httpx.AsyncClient(base_url=live.base) as c:
        new = (await c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                                   "client_id": cid})).json()
        assert new["access_token"] != tok["access_token"]
        again = await c.post("/oauth/token", data={"grant_type": "refresh_token",
                                                    "refresh_token": tok["refresh_token"], "client_id": cid})
        assert again.status_code == 400  # rotated
        widen = await c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": new["refresh_token"],
                                                    "client_id": cid, "scope": "read calls"})
        assert widen.status_code == 400

        # admin can revoke everything granted to the client
        h = {"Authorization": f"Bearer {ADMIN}"}
        assert (await c.delete(f"/api/v1/oauth-clients/{cid}", headers=h)).status_code == 200
        r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                         headers={"Authorization": f"Bearer {new['access_token']}"})
        assert r.status_code == 401


async def test_confidential_client_and_redirect_checks(live):
    async with httpx.AsyncClient(base_url=live.base, follow_redirects=False) as c:
        r = await c.post("/oauth/register", json={"client_name": "x", "redirect_uris": ["http://evil.example/cb"]})
        assert r.status_code == 400
        reg = (await c.post("/oauth/register", json={"client_name": "Confidential", "redirect_uris": [REDIRECT],
                                                      "token_endpoint_auth_method": "client_secret_basic"})).json()
        r, verifier = await authorize(c, reg["client_id"], ["read"])
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        no_secret = await c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                                        "client_id": reg["client_id"], "code_verifier": verifier})
        assert no_secret.status_code == 401
        tok = await c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                                  "code_verifier": verifier, "redirect_uri": REDIRECT},
                           auth=(reg["client_id"], reg["client_secret"]))
        assert tok.status_code == 200 and tok.json()["scope"] == "read"
        # unregistered redirect_uri on authorize
        page = await c.get("/oauth/authorize", params={"response_type": "code", "client_id": reg["client_id"],
                                                        "redirect_uri": "https://other.example/cb",
                                                        "code_challenge": "abc", "code_challenge_method": "S256"})
        assert page.status_code == 400 and re.search("not registered", page.text)
