"""Dreame app labels where they differ from Tasshack's names, per model.

Only labels confirmed against the app are listed. The same word can mean different levels on different models
("turbo" is suction level 2 in the L10s app but level 3 in Tasshack's names), so lookups are always per model.
"""

from __future__ import annotations

TASSHACK_SUCTION = ("quiet", "standard", "strong", "turbo")  # levels 0-3

SUCTION_LABELS: dict[str, tuple[str, ...]] = {
    "dreame.vacuum.r2492b": ("quiet", "standard", "intense", "max"),  # L40 Ultra (schedule screenshots)
    "dreame.vacuum.r2338a": ("quiet", "standard", "turbo", "max"),  # L10s Pro Ultra Heat (app, 2026-12-01)
}


def suction_labels(model: str) -> tuple[str, ...]:
    """App labels for suction levels 0-3, or Tasshack's names for models not checked against the app."""
    return SUCTION_LABELS.get(model, TASSHACK_SUCTION)
