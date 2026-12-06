from decimal import Decimal

from .errors import APIError


def scaled(value, digits: int) -> str:
    return format(Decimal(str(value)).scaleb(-digits), "f")


def volume_in_cents(units: Decimal, symbol: dict, maximum: Decimal) -> int:
    if not units.is_finite() or units <= 0 or units > maximum:
        raise APIError(422, "VOLUME_LIMIT", "Volume must be positive and within MAX_ORDER_UNITS.")
    cents = units * 100
    if cents != cents.to_integral_value():
        raise APIError(422, "VOLUME_PRECISION", "Units may have at most two decimal places.")
    volume = int(cents)
    # Missing metadata is a reason to refuse trading, not to guess a forex lot size.
    if not all(k in symbol for k in ("minVolume", "maxVolume", "stepVolume")):
        raise APIError(422, "MISSING_VOLUME_RULES", "Broker did not supply complete symbol volume rules.")
    minimum, maximum_raw, step = (int(symbol[k]) for k in ("minVolume", "maxVolume", "stepVolume"))
    if step <= 0 or not minimum <= volume <= maximum_raw or volume % step:
        raise APIError(422, "INVALID_SYMBOL_VOLUME", "Volume violates this symbol's minimum, maximum, or step.")
    return volume


def public_payload(value):
    """Do not leak returned accessToken fields. Preserve large IDs for JavaScript."""
    if isinstance(value, list):
        return [public_payload(x) for x in value]
    if isinstance(value, dict):
        return {k: str(v) if (k.endswith("Id") or k in {"traderLogin", "id"}) and isinstance(v, int) and not isinstance(v, bool)
                else public_payload(v)
                for k, v in value.items() if k.lower() not in {"accesstoken", "refreshtoken", "clientsecret"}}
    return value
