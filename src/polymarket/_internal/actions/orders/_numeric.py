from decimal import Decimal, InvalidOperation

from polymarket.errors import UserInputError


def coerce_decimal(name: str, value: object) -> Decimal:
    if isinstance(value, bool):
        raise UserInputError(f"{name} must be a number, got bool.")
    result = _to_decimal(name, value)
    if not result.is_finite():
        raise UserInputError(f"{name} must be a finite number.")
    return result


def coerce_positive_decimal(name: str, value: object) -> Decimal:
    if isinstance(value, bool):
        raise UserInputError(f"{name} must be a positive number.")
    result = _to_decimal(name, value)
    if not result.is_finite() or result <= 0:
        raise UserInputError(f"{name} must be a positive number.")
    return result


def _to_decimal(name: str, value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value)
        except (ValueError, InvalidOperation) as error:
            raise UserInputError(f"{name} must be a valid decimal number: {value!r}") from error
    raise UserInputError(f"{name} must be a number, got {type(value).__name__}.")


__all__ = ["coerce_decimal", "coerce_positive_decimal"]
