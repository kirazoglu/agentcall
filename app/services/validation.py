"""Provider-neutral compatibility check for a (number, provider, agent[, destination]) combination.

Runs before any call is placed and before an inbound route is saved. Nothing here knows a
concrete carrier or provider; adapter-specific rules come in through capabilities(),
check_config() and check_binding().
"""
from __future__ import annotations

from .. import adapters
from ..adapters.base import INBOUND, OUTBOUND, Issue
from ..errors import BadRequest
from ..models import Agent, ConversationProvider, PhoneNumber
from . import resolve
from .views import agent_snapshot, ref_named, ref_number


def _err(code: str, msg: str, **extra) -> dict:
    d = {"code": code, "message": msg, "severity": "error"}
    d.update(extra)
    return d


async def validate(rt, db, direction: str, number: PhoneNumber, provider: ConversationProvider, agent: Agent,
                   destination: str | None = None) -> dict:
    errors: list[dict] = []
    warnings: list[dict] = []

    def take(issues: list[Issue], where: str):
        for i in issues:
            d = i.to_dict()
            d["where"] = where
            (warnings if i.severity == "warning" else errors).append(d)

    if direction not in (INBOUND, OUTBOUND):
        raise BadRequest("direction must be 'inbound' or 'outbound'")

    # number & carrier ------------------------------------------------------------------
    carrier_caps = None
    conn = number.carrier_connection
    if not number.enabled:
        errors.append(_err("number_disabled", f"number {number.e164} is disabled"))
    if "voice" not in (number.capabilities or []):
        errors.append(_err("number_no_voice", f"number {number.e164} has no voice capability"))
    if not conn.enabled:
        errors.append(_err("carrier_disabled", f"carrier connection '{conn.name}' is disabled"))
    try:
        cad = adapters.carrier(conn.adapter)
        carrier_caps = cad.capabilities(conn)
        if direction not in carrier_caps.directions:
            errors.append(_err("carrier_direction_unsupported",
                               f"carrier connection '{conn.name}' does not support {direction} calls"))
        take(cad.check_config(rt, conn), f"carrier:{conn.name}")
    except BadRequest as e:
        errors.append(_err("carrier_adapter_unknown", e.message))

    # provider -----------------------------------------------------------------------------
    provider_caps = None
    if not provider.enabled:
        errors.append(_err("provider_disabled", f"provider '{provider.name}' is disabled"))
    try:
        pad = adapters.provider(provider.adapter)
        provider_caps = pad.capabilities(provider)
        if direction not in provider_caps.directions:
            errors.append(_err("provider_direction_unsupported",
                               f"provider '{provider.name}' does not support {direction} calls"))
        take(pad.check_config(rt, provider), f"provider:{provider.name}")
    except BadRequest as e:
        pad = None
        errors.append(_err("provider_adapter_unknown", e.message))

    # agent & mapping -------------------------------------------------------------------------
    if not agent.enabled:
        errors.append(_err("agent_disabled", f"agent '{agent.name}' is disabled"))
    binding = await resolve.binding_for(db, agent.id, provider.id)
    settings: dict = {}
    if binding is None:
        errors.append(_err("mapping_missing", f"agent '{agent.name}' is not mapped to provider '{provider.name}'"))
    else:
        settings = {**(agent.settings or {}), **(binding.settings or {})}
        if not binding.enabled:
            errors.append(_err("mapping_disabled", f"mapping {agent.name} -> {provider.name} is disabled"))
        if pad is not None:
            take(pad.check_binding(provider, agent_snapshot(agent), binding.remote_agent_ref, settings),
                 f"mapping:{agent.name}->{provider.name}")

    # media path ------------------------------------------------------------------------------
    media_format = None
    if carrier_caps and provider_caps:
        common = [m for m in carrier_caps.media if m in provider_caps.media]
        if common:
            media_format = common[0]
        else:
            errors.append(_err("media_incompatible",
                               f"no common media format between carrier '{conn.name}' and provider '{provider.name}'",
                               carrier_media=carrier_caps.media, provider_media=provider_caps.media))

    # destination (outbound) ---------------------------------------------------------------------
    dest = None
    if direction == OUTBOUND:
        if not destination:
            errors.append(_err("destination_missing", "an outbound call needs a destination number"))
        else:
            try:
                dest = resolve.normalize_e164(destination)
                if dest == number.e164:
                    errors.append(_err("destination_invalid", "destination equals the source number"))
                prefixes = list(rt.settings.outbound_allowed_prefixes) + list((conn.config or {}).get("allowed_destination_prefixes") or [])
                if prefixes and not any(dest.startswith(p) for p in prefixes):
                    errors.append(_err("destination_not_allowed",
                                       f"{dest} is outside the allowed destination prefixes", allowed=prefixes))
            except BadRequest as e:
                errors.append(_err("destination_invalid", e.message))

    return {
        "valid": not errors,
        "direction": direction,
        "errors": errors,
        "warnings": warnings,
        "resolved": {
            "phone_number": ref_number(number),
            "carrier_connection": ref_named(conn),
            "provider": ref_named(provider),
            "agent": ref_named(agent),
            "mapping_id": binding.id if binding else None,
            "remote_agent_ref": binding.remote_agent_ref if binding else None,
            "destination": dest,
        },
        "media_format": media_format,
        "effective_settings": settings,
    }
