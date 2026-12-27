"""Optional JSON Schema validation for provider structured outputs.

The jsonschema package is deliberately an optional extra. Structured-output
requests fail before provider invocation when the validator is unavailable.
"""
from __future__ import annotations

from typing import Any

from age_new.model_registry import StructuredOutputSpec


class StructuredOutputValidatorUnavailable(RuntimeError):
    """The optional JSON Schema validator is not installed."""


class StructuredOutputValidationError(ValueError):
    """A declared schema or provider output failed JSON Schema validation."""


def _jsonschema():
    try:
        import jsonschema
    except ImportError:
        raise StructuredOutputValidatorUnavailable(
            "structured output requires the optional 'structured-output' extra"
        ) from None
    return jsonschema


def validate_schema(spec: StructuredOutputSpec) -> None:
    if not isinstance(spec, StructuredOutputSpec):
        raise TypeError("spec must be StructuredOutputSpec")
    jsonschema = _jsonschema()
    try:
        jsonschema.Draft202012Validator.check_schema(spec.schema())
    except jsonschema.exceptions.SchemaError:
        raise StructuredOutputValidationError("declared JSON Schema is invalid") from None


def validate_instance(value: Any, spec: StructuredOutputSpec) -> None:
    if not isinstance(value, dict):
        raise StructuredOutputValidationError("structured output must be a JSON object")
    validate_schema(spec)
    jsonschema = _jsonschema()
    try:
        jsonschema.Draft202012Validator(
            spec.schema(), format_checker=jsonschema.FormatChecker(),
        ).validate(value)
    except jsonschema.exceptions.ValidationError:
        raise StructuredOutputValidationError(
            "provider output does not satisfy the declared JSON Schema"
        ) from None
    except RecursionError:
        raise StructuredOutputValidationError("structured output exceeds validation depth limits") from None
