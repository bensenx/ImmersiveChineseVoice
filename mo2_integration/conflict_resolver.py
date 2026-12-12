"""Resolve file conflicts using MO2 load order.

Lower `priority` value = higher MO2 priority (priority 0 = top of modlist).
Vanilla sources use a sentinel priority higher than any mod.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

VANILLA_PRIORITY = 999_999


@dataclass(frozen=True)
class VoiceSource:
    """A single voice file from some source (mod folder or BSA)."""
    relative_path: Path    # sound/voice/<plugin>/<voice_type>/<file>.fuz
    source_mod: str        # mod name or "vanilla"
    priority: int          # 0 = highest priority mod
    absolute_path: Path    # resolved on-disk location (may be inside BSA cache)
    from_bsa: bool


@dataclass
class ConflictReport:
    relative_path: Path
    winner_mod: str
    loser_mods: list[str]


def build_winning_files(
    sources: list[VoiceSource],
) -> tuple[list[VoiceSource], list[ConflictReport]]:
    """Given a list of voice sources, return (winners, conflict_reports).

    Winners: list of VoiceSource, one per unique relative_path.
    Conflicts: list of ConflictReport for paths with multiple sources.
    """
    # Group by canonical case-insensitive extensionless voice path
    # (`sound/voice/<plugin>/<voicetype>/<stem>`) so `.wav` / `.xwm` / `.fuz`
    # overrides and mixed-case plugin folders resolve cleanly to a single winner.
    by_path: dict[str, list[VoiceSource]] = {}
    for src in sources:
        canon_key = src.relative_path.with_suffix("").as_posix().lower()
        by_path.setdefault(canon_key, []).append(src)

    winners: list[VoiceSource] = []
    conflicts: list[ConflictReport] = []

    for _canon_key, group in by_path.items():
        # Sort by priority ascending (priority 0 is highest); within the same mod
        # priority, loose files (`from_bsa=False`) beat BSA files (`from_bsa=True`).
        group_sorted = sorted(group, key=lambda s: (s.priority, s.from_bsa))
        winner = group_sorted[0]
        winners.append(winner)
        if len(group_sorted) > 1:
            losers = [s.source_mod for s in group_sorted[1:]]
            conflicts.append(ConflictReport(
                relative_path=winner.relative_path,
                winner_mod=winner.source_mod,
                loser_mods=losers,
            ))

    return winners, conflicts
