"""Conservative privacy classification for model routing.

The classifier is deliberately fail-closed for cloud routing.  It is not a
 guarantee that text is safe; private or uncertain data must be kept local.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_PRIVATE_FLAGS = {
    "private",
    "sensitive",
    "confidential",
    "contains_pii",
    "contains_private_data",
    "pii",
}
_PRIVATE_CLASSIFICATIONS = {"private", "confidential", "sensitive", "restricted"}

# These patterns are intentionally conservative: a possible credential or
# identifier is enough to keep a request away from a cloud provider.
_PRIVATE_PATTERNS = (
    re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I),
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    re.compile(
        r"(?i)\b(?:api[_ -]?key|access[_ -]?token|secret|password|passwd|authorization)"
        r"\b\s*[:=]\s*\S+"
    ),
    re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}(?!\d)"),
    re.compile(r"(?<!\d)(?:\d[ -]*?){13,19}(?!\d)"),
)


def _true_flag(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "private", "sensitive"}
    return False


def contains_private_data(value: Any) -> bool:
    """Return whether explicit flags or common identifier patterns are present.

    Mappings are inspected recursively so a private flag in ``context`` cannot be
    bypassed by nesting it.  Unknown/ambiguous content is left to the operator's
    ``private=True`` override in :class:`ModelRouter`.
    """
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = str(key).strip().lower().replace("-", "_")
            if normalized in _PRIVATE_FLAGS and _true_flag(item):
                return True
            if normalized in {"data_classification", "classification", "data_class"}:
                if str(item).strip().lower() in _PRIVATE_CLASSIFICATIONS:
                    return True
            if contains_private_data(item):
                return True
        return False
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(contains_private_data(item) for item in value)
    if not isinstance(value, str):
        return False
    return any(pattern.search(value) for pattern in _PRIVATE_PATTERNS)


def explicit_cloud_consent(observation: Mapping[str, Any], supplied: bool | None = None) -> bool:
    """Read an explicit boolean cloud consent without trusting model output."""
    if supplied is not None:
        return supplied is True
    for key in ("cloud_consent", "allow_cloud"):
        if key in observation:
            return observation[key] is True
    context = observation.get("context")
    if isinstance(context, Mapping):
        for key in ("cloud_consent", "allow_cloud"):
            if key in context:
                return context[key] is True
    return False


__all__ = ["contains_private_data", "explicit_cloud_consent"]
