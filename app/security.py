"""Secret handling: encryption at rest, env references, redaction, token hashing."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets as pysecrets
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from .errors import BadRequest

# Environment variables a secret reference may never point at: the gateway's own credentials
# and platform internals. Otherwise a principal with `config` scope could route them to a provider.
_ENV_DENY_EXACT = {"DATABASE_URL", "PATH", "HOME", "PWD", "USER"}
_ENV_DENY_PREFIX = ("GATEWAY_", "RENDER_", "PG", "PYTHON")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

REDACTED = "********"


def _fernet(key: str) -> Fernet:
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError):
        derived = base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest())
        return Fernet(derived)


class SecretBox:
    def __init__(self, key: str):
        self._f = _fernet(key)

    def encrypt(self, value: str) -> str:
        return self._f.encrypt(value.encode()).decode()

    def decrypt(self, token: str) -> str | None:
        try:
            return self._f.decrypt(token.encode()).decode()
        except InvalidToken:
            return None

    # ---- secret maps -------------------------------------------------------------------
    # Stored form: {"api_key": {"env": "OPENAI_API_KEY"}} or {"api_key": {"enc": "<fernet>"}}
    # Input form:  {"api_key": "env:OPENAI_API_KEY"} | {"api_key": "sk-..."} | {"api_key": None}

    def merge(self, stored: dict | None, incoming: dict | None) -> dict:
        out = dict(stored or {})
        for name, value in (incoming or {}).items():
            if not isinstance(name, str) or not name:
                raise BadRequest("secret names must be non-empty strings")
            if value is None or value == "":
                out.pop(name, None)
                continue
            if isinstance(value, dict) and "env" in value:
                value = "env:" + str(value["env"])
            if not isinstance(value, str):
                raise BadRequest(f"secret '{name}' must be a string or 'env:VAR_NAME'")
            if value.startswith("env:"):
                var = value[4:].strip()
                check_env_ref(var)
                out[name] = {"env": var}
            else:
                out[name] = {"enc": self.encrypt(value)}
        return out

    def resolve(self, stored: dict | None, name: str) -> str | None:
        entry = (stored or {}).get(name)
        if not entry:
            return None
        if "env" in entry:
            return os.environ.get(entry["env"]) or None
        if "enc" in entry:
            return self.decrypt(entry["enc"])
        return None

    @staticmethod
    def redact(stored: dict | None) -> dict:
        out: dict[str, Any] = {}
        for name, entry in (stored or {}).items():
            if "env" in entry:
                out[name] = {"source": "env", "ref": entry["env"], "available": bool(os.environ.get(entry["env"]))}
            else:
                out[name] = {"source": "stored", "value": REDACTED, "available": True}
        return out


def check_env_ref(var: str) -> None:
    if not _ENV_NAME.match(var):
        raise BadRequest(f"invalid environment variable name '{var}'")
    up = var.upper()
    if up in _ENV_DENY_EXACT or up.startswith(_ENV_DENY_PREFIX):
        raise BadRequest(f"environment variable '{var}' is reserved and cannot be used as a provider secret")


def new_token(prefix: str, nbytes: int = 32) -> str:
    return f"{prefix}_{pysecrets.token_urlsafe(nbytes)}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def safe_equals(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode(), b.encode())


def new_id(prefix: str) -> str:
    return f"{prefix}_{pysecrets.token_hex(6)}"
