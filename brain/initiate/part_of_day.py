"""The one part-of-day vocabulary for persona-facing text (#519).

brain/chat/compaction.py and brain/initiate/reflection.py each grew their
own boundary set and disagreed at 05:00, 17:00 and 21:00-23:00, so the same
local hour could be called two different things in two surfaces she shows
the user. Both now use this function.
"""
from __future__ import annotations


def part_of_day(hour: int) -> str:
    """The part of day for a local hour: morning 5-12, afternoon 12-17,
    evening 17-21, night otherwise."""
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 21:
        return "evening"
    return "night"
