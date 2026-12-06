"""Validation bookkeeping shared by the source parsers."""

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

MAX_EXAMPLES = 10


@dataclass
class ValidationReport:
    """Counts only (plus a few row keys as examples): never the rejected data itself."""

    received: int = 0
    accepted: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    flags: Counter[str] = field(default_factory=Counter)
    duplicates_dropped: int = 0
    unexpected_fields: list[str] = field(default_factory=list)
    examples: list[dict[str, str]] = field(default_factory=list)

    @property
    def rejected_total(self) -> int:
        return sum(self.rejected.values())

    def reject(self, reason: str, key: str) -> None:
        self.rejected[reason] += 1
        if len(self.examples) < MAX_EXAMPLES:
            self.examples.append({"reason": reason, "key": key[:64]})

    def as_dict(self) -> dict[str, Any]:
        return {
            "received": self.received,
            "accepted": self.accepted,
            "rejected": dict(self.rejected),
            "flags": dict(self.flags),
            "duplicates_dropped": self.duplicates_dropped,
            "unexpected_fields": self.unexpected_fields,
            "examples": self.examples,
        }
