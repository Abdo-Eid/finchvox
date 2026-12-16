"""Labels: names an agent gives its calls, to group analysis by.

An agent opts a value in by naming its attribute ``finchvox.label.<key>``,
at whichever scope fits:

- deployment: ``OTEL_RESOURCE_ATTRIBUTES=finchvox.label.environment=staging``;
- program: ``init(metadata=...)`` or LiveKit's ``set_tracer_provider(..., metadata=...)``;
- call: ``trace.get_current_span().set_attribute("finchvox.label.variant", "b")``;
- event: ``record_measurement(..., labels=...)``.

A question asks for one as ``labels.<key>``. Labels are returned and can be
grouped, so anyone with a timing or content key can read them. Finchvox doesn't
inspect their values: what the agent sends is the agent's choice, and LiveKit's
``lk.pii`` marking with ``allow_pii=False`` is the privacy control for content.
The rules here only keep the shape sane. This module imports nothing outside
the standard library, so the agent side stays light.
"""

import re

PREFIX = "finchvox.label."
MAX_LABELS = 8
MAX_LENGTH = 64
KEY_PATTERN = r"[a-z][a-z0-9_]{0,31}"
_KEY = re.compile(KEY_PATTERN)


def _value(value: object) -> str | None:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_LENGTH:
        return None
    try:
        value.encode("utf-8")  # Stored as UTF-8, so text with a lone surrogate is refused.
    except UnicodeEncodeError:
        return None
    return value


def extract(attributes: dict[str, object]) -> tuple[dict[str, str], list[str]]:
    """The labels among one place's attributes, and the keys of those dropped.

    Only ``finchvox.label.<key>`` attributes count; anything else is ignored. A
    label is dropped for a bad key, a value that isn't short text, a whole number
    or true/false, or once the place already has ``MAX_LABELS``.
    """
    labels, dropped = {}, []
    for name in sorted(name for name in attributes if name.startswith(PREFIX)):
        key = name.removeprefix(PREFIX)
        value = _value(attributes[name])
        if not _KEY.fullmatch(key) or value is None or len(labels) >= MAX_LABELS:
            dropped.append(key)
            continue
        labels[key] = value
    return labels, dropped


def attributes(labels: dict[str, str | int | bool] | None) -> dict[str, object]:
    """Labels written as the attributes an agent sends."""
    return {f"{PREFIX}{key}": value for key, value in (labels or {}).items()}
