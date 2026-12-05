"""Domain errors shared by REST and MCP layers."""
from __future__ import annotations

from typing import Any


class GatewayError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str, details: Any = None):
        super().__init__(message)
        self.message = message
        self.details = details

    def to_dict(self) -> dict:
        d = {"error": self.code, "message": self.message}
        if self.details is not None:
            d["details"] = self.details
        return d


class BadRequest(GatewayError):
    status = 400
    code = "bad_request"


class NotFound(GatewayError):
    status = 404
    code = "not_found"


class Conflict(GatewayError):
    status = 409
    code = "conflict"


class Forbidden(GatewayError):
    status = 403
    code = "forbidden"


class Unauthorized(GatewayError):
    status = 401
    code = "unauthorized"


class InvalidCombination(GatewayError):
    """Raised when a number/provider/agent combination fails validation."""
    status = 422
    code = "invalid_combination"


class CarrierError(GatewayError):
    status = 502
    code = "carrier_error"
