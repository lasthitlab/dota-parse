"""Layout constants of the built tables and the conversion.

These fix the stored-conversion layout that dotabc reads (dotabc's docs/spec.md, sections 5 and 9): the unit slots and
unit-row features, the global features (the base columns and the whole-game ones after them), and the action space
(order types, move directions and radii). dotabc defines the same values; the two must agree.
"""
from __future__ import annotations

import numpy as np

NF_BASE = 38       # the base unit-row features (the whole-game columns follow: U_FOG ..)
ATTACK_ACTS = (1503, 1504, 1505)  # the attack activities
LAGE_CAP = 3.0     # cap of "seconds since the unit's last attack"
LAST = 7           # globals from here: the standing order (type one-hot, move cos, sin, r / 1200, steps since it changed / 10)
NGROUND = 32       # then the ground height around our hero: 16 directions x (200, 400), relative, / 100
ORDER = LAST + 6 + 4 + NGROUND  # then a scripted order marker (always 0 in replay data)
RAZE = ORDER + 2   # then the Shadow Fiend raze globals: each raze's cooldown left / RAZE_CD, our mana / 1000, learnt
NRAZE = 3
RAZE_CD = 10.0
RAZE_NAMES = ("nevermore_shadowraze1", "nevermore_shadowraze2", "nevermore_shadowraze3")
NG_BASE = RAZE + NRAZE + 2  # the base globals (the whole-game globals follow: G_RAD ..)
# the stored layout: MAXU_STORED unit slots (our hero 0, their hero 1, the two power-rune spots, then creeps nearest
# first: 16 unit slots plus the two spots), NF_STORED unit features (from U_FOG the fog row, U_ABS the world position,
# U_VIT the vitals, U_RUNE the rune spot record), NG_STORED globals (G_RAD the radiant flag, G_TIME the game time,
# G_ALIVE their hero alive)
MAXU_STORED = 18
U_FOG, U_ABS, U_VIT, U_RUNE = 38, 40, 43, 49
NF_STORED = 66
G_RAD, G_TIME, G_ALIVE = NG_BASE, NG_BASE + 1, NG_BASE + 7
NG_STORED = NG_BASE + 8
NTYPE = 6          # action types: noop, move, attack, hold, cast, stop
NDIR = 16          # move directions
RADII = np.array([200.0, 400.0, 800.0, 1200.0])  # move radii: a move cell is (direction, radius)
