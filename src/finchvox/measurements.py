"""The span event an agent adds to report a fact Finchvox can't see.

An agent records it on the current span with the OpenTelemetry API, which
LiveKit already installs, so it travels with the trace on the default
``LIVEKIT_OBSERVABILITY_URL`` path as well as through ``finchvox.livekit``::

    trace.get_current_span().add_event("finchvox.measurement", {
        "finchvox.measurement.name": "booking_confirmed",
        "finchvox.measurement.value": 1,
        "finchvox.measurement.id": "R17:O301",
        "finchvox.label.branch": "nasr-city",
    })

The same rules run in the agent's helper, to warn early, and in the server,
which skips an invalid event and drops an unsafe label instead of failing.
Labels follow the rules in ``finchvox.labels``. This module imports nothing
outside the standard library, so the agent side stays light.
"""

import re
from dataclasses import dataclass, field
from math import isfinite

from finchvox import labels as label_rules

EVENT_NAME = "finchvox.measurement"
NAME = "finchvox.measurement.name"
VALUE = "finchvox.measurement.value"
UNIT = "finchvox.measurement.unit"
ID = "finchvox.measurement.id"

MAX_ID_LENGTH = 128
MAX_UNIT_LENGTH = 32
_NAME_PATTERN = re.compile(r"[a-z][a-z0-9_.]{0,63}")
_RESERVED_PREFIXES = ("finchvox.", "lk.")


@dataclass(frozen=True)
class Measurement:
    name: str
    value: float
    unit: str | None
    business_id: str | None
    labels: dict[str, str]
    dropped_labels: list[str] = field(default_factory=list)


def problem(attributes: dict[str, object]) -> str | None:
    """Why the server would skip this event, or None when it would keep it."""
    name = attributes.get(NAME)
    if not isinstance(name, str) or not _NAME_PATTERN.fullmatch(name):
        return f"the name must match {_NAME_PATTERN.pattern}"
    if name.startswith(_RESERVED_PREFIXES):
        return "names starting with finchvox. or lk. are reserved"
    value = attributes.get(VALUE)
    if isinstance(value, bool) or not isinstance(value, int | float) or not isfinite(value):
        return "the value must be a finite number"
    unit = attributes.get(UNIT)
    if unit is not None and (not isinstance(unit, str) or not unit.strip() or len(unit) > MAX_UNIT_LENGTH):
        return f"the unit must be text of at most {MAX_UNIT_LENGTH} characters"
    business_id = attributes.get(ID)
    if business_id is not None and (
        isinstance(business_id, bool) or not isinstance(business_id, str | int)
        or not str(business_id).strip() or len(str(business_id)) > MAX_ID_LENGTH
    ):
        return f"the id must be text or a whole number of at most {MAX_ID_LENGTH} characters"
    for text in (unit, business_id):
        if isinstance(text, str):
            try:
                text.encode("utf-8")
            except UnicodeEncodeError:
                return "text must be valid UTF-8"
    return None


def parse(attributes: dict[str, object]) -> Measurement | None:
    """The measurement in a decoded event, or None for an event Finchvox skips."""
    if problem(attributes) is not None:
        return None
    labels, dropped = label_rules.extract(attributes)
    business_id = attributes.get(ID)
    return Measurement(
        name=attributes[NAME],
        value=float(attributes[VALUE]),
        unit=attributes.get(UNIT),
        business_id=None if business_id is None else str(business_id),
        labels=labels,
        dropped_labels=dropped,
    )


def event_attributes(
    name: str, value: float, *, id: str | int | None = None, unit: str | None = None,
    labels: dict[str, str | int | bool] | None = None,
) -> dict[str, object]:
    attributes: dict[str, object] = {NAME: name, VALUE: value}
    if id is not None:
        attributes[ID] = id
    if unit is not None:
        attributes[UNIT] = unit
    return {**attributes, **label_rules.attributes(labels)}
