"""The base layout of the unit and ground tables, and the codes clicks.parquet uses.

dotaparse.build writes an episode's tables as parquet files (zstd, small integer columns), one episode being one
window of one hero's game sampled every STEP seconds. This module defines the base columns (build adds its own after
them: dotaparse.obs.EXTRA_COLS and STAT_COLS on units, the world-frame columns) and the observation radius.

  units.parquet   a row per unit per step: ep (episode index), step, ent (entity index; -1 our hero, -2 their hero),
                  kind (0 our hero, 1 their hero, 2 melee, 3 ranged, 4 siege creep; build adds 5 tower and 6 rune
                  spot), side (0 us, 1 them), x y z (lane frame, world units: +x toward their tower, +y to the left;
                  z the height), hp (health fraction x 255), health (raw health, creeps and towers only), seen (a hero:
                  visible to the other team; other rows 1), fx fy (facing in the lane frame x 100)
  ground          obs.Demo.episode's rows: ep, step, g0..g31 (the ground height at 16 directions x 200 and 400 units
                  around our hero), mana (our hero's mana); build keeps ep step mana

What the network sees at a step (positions relative to our hero, changes since the previous step) is derived at load
time, not stored. Step labels are derived downstream (dota-bc-bot's dotabc.labels).
"""
from __future__ import annotations

import os

STEP = 0.1  # s between steps
KIND = {"m": 2, "r": 3, "s": 4}
# clicks.parquet fate. The build sets only pre_window (before the episode's start: the pre-horn part), no_frame
# (before the replay's first frame of the window) and no_type (every other click, as the build runs no label path);
# the other codes are those of the label cleaning, which now runs downstream.
FATE = {"label": 0, "overwritten": 1, "attack_rep": 2, "windup": 3, "clean_rep": 4, "no_type": 5, "no_pos": 6,
        "outside": 7, "pre_window": 8, "no_frame": 9,
        "inserted": 10}  # (an attack label the cleaning inserted, not a click)
UNIT_COLS = ("ep", "step", "ent", "kind", "side", "x", "y", "z", "hp", "health", "seen", "fx", "fy")
NGROUND = 32  # the ground around our hero: 16 directions x (200, 400)
GROUND_COLS = ("ep", "step") + tuple(f"g{i}" for i in range(NGROUND)) + ("mana",)


def schemas():
    """The parquet schemas of the base columns.

    Returns:
        (units, ground) pyarrow schemas: UNIT_COLS and GROUND_COLS with their integer types.
    """
    import pyarrow as pa
    u = pa.schema([("ep", pa.int32()), ("step", pa.uint16()), ("ent", pa.int16()), ("kind", pa.uint8()), ("side", pa.uint8()),
                   ("x", pa.int16()), ("y", pa.int16()), ("z", pa.int16()), ("hp", pa.uint8()), ("health", pa.uint16()),
                   ("seen", pa.uint8()), ("fx", pa.int8()), ("fy", pa.int8())])
    g = pa.schema([("ep", pa.int32()), ("step", pa.uint16())] + [(f"g{i}", pa.int16()) for i in range(NGROUND)]
                  + [("mana", pa.int16())])
    return u, g


def i16(v: float) -> int:
    """v rounded and clipped to the int16 range."""
    return max(-32768, min(32767, int(round(v))))


VIEW = int(os.environ.get("DOTAPARSE_VIEW", "3200"))  # v2 default 3200 (covers mid + river runes); override via DOTAPARSE_VIEW


def get_view() -> int:
    """Return active creep observation radius (reads DOTAPARSE_VIEW env override dynamically)."""
    env = os.environ.get("DOTAPARSE_VIEW")
    return int(env) if env else VIEW
