"""Pure-stdlib Debezium CDC JSON envelope validation."""

from __future__ import annotations

import json
import re
import time
from typing import Any

TOPIC_ID_PATTERNS: dict[str, re.Pattern[str]] = {
    "vin.crm.accounts": re.compile(r"^C-\d+$"),
    "vin.erp.orders": re.compile(r"^O-\d+$"),
    "vin.erp.credit_requests": re.compile(r"^R-\d+$"),
}


def validate_cdc_envelope(
    topic: str,
    key_obj: Any,
    value_obj: Any,
) -> tuple[str, dict[str, Any] | str | None]:
    """Validate a Debezium JSON event envelope.

    Returns:
        ("tombstone", None) when value_obj is None.
        ("valid", row_dict) when envelope is valid.
        ("invalid", reason) when malformed.
    """
    if value_obj is None:
        return ("tombstone", None)

    if not isinstance(value_obj, dict):
        return ("invalid", "Envelope value is not a JSON object")

    op = value_obj.get("op")
    if op not in ("c", "u", "d", "r"):
        return ("invalid", f"Unsupported op: {op!r}")

    after = value_obj.get("after")
    before = value_obj.get("before")
    if op in ("c", "u", "r") and not isinstance(after, dict):
        return ("invalid", f"Missing 'after' object for op={op}")

    key_id = None
    if isinstance(key_obj, dict):
        key_id = key_obj.get("id")
    if key_id is None and isinstance(after, dict):
        key_id = after.get("id")
    if key_id is None and isinstance(before, dict):
        key_id = before.get("id")

    pattern = TOPIC_ID_PATTERNS.get(topic)
    if not isinstance(key_id, str) or (pattern is not None and not pattern.match(key_id)):
        return ("invalid", f"Invalid key_id {key_id!r} for topic {topic}")

    source = value_obj.get("source")
    source_ms = None
    if isinstance(source, dict):
        source_ms = source.get("ts_ms")
    if source_ms is None:
        source_ms = value_obj.get("ts_ms")
    if source_ms is None:
        source_ms = int(time.time() * 1000)

    # Invalid timestamps belong in quarantine, not an exception that aborts
    # the whole Bronze batch. Match the non-negative Arrow int64 range.
    if isinstance(source_ms, bool) or not isinstance(source_ms, (int, str)):
        return ("invalid", "Invalid source timestamp: expected integer milliseconds")
    try:
        source_ms = int(source_ms)
    except ValueError:
        return ("invalid", "Invalid source timestamp: expected integer milliseconds")
    if not 0 <= source_ms < 2**63:
        return ("invalid", "Invalid source timestamp: outside non-negative int64 range")

    after_json = json.dumps(after, ensure_ascii=False) if isinstance(after, dict) else None
    return (
        "valid",
        {
            "key_id": key_id,
            "op": op,
            "after_json": after_json,
            "source_ms": source_ms,
        },
    )
