"""Driving the Java parser: replays (.dem) -> the three raw files of each game.

The parser (parser/, class dotaparse.replay.ParseServe) runs as one long JVM. It reads replay paths from stdin, one a
line, and parses THREADS of them at a time to UNTIL seconds of game time; for REPLAY.dem it writes REPLAY.jsonl (the lane
file), REPLAY.items.jsonl and REPLAY.abil.jsonl (the sidecars) beside it and answers on stdout with
"PARSE OK path seconds bytes" (bytes: how much of the replay the pass read; a replay can be cut there and still parse to
UNTIL) or "PARSE FAIL path why". The raw line format is in docs/raw-format.md.

    p = Parser(until=360, build=6997)           # needs the built parser; the fog file of the build's map (maps.fow_file)
    kind, why = p.run(Path("1234.dem"))         # "OK", "seconds bytes" or "FAIL", the reason
"""
from __future__ import annotations

import os
import queue
import re
import subprocess
import threading
from pathlib import Path

from dotaparse import maps

ROOT = Path(__file__).resolve().parents[1]
CP = f"{ROOT / 'parser/target/classes'}:{ROOT / 'parser/target/deps'}/*"


def dem_build(path: Path) -> int | None:
    """The replay's server build number, from its file header (the game directory ends .../dota_vNNNN/dota).

    Args:
        path: an uncompressed .dem (a truncated one is fine: only the first 64 KiB are read).

    Returns:
        The build number, or None when the header is not a Source 2 demo header or names no build.
    """
    with path.open("rb") as f:
        b = f.read(65536)
    if b[:8] != b"PBDEMS2\0":
        return None

    def varint(i):
        r = sh = 0
        while True:
            c = b[i]; i += 1; r |= (c & 0x7f) << sh; sh += 7
            if c < 0x80:
                return r, i
    try:
        cmd, i = varint(16); _, i = varint(i); size, i = varint(i)
        if cmd != 1:  # DEM_FileHeader, uncompressed
            return None
        m = re.search(rb"dota_v(\d+)", b[i:i + size])
        return int(m.group(1)) if m else None
    except IndexError:
        return None


class Parser:
    """One ParseServe JVM; run() is thread-safe (the JVM parses `threads` replays at a time).

    Args:
        until: game seconds to parse to (the sidecars' horizon too).
        threads: replays the JVM parses at a time.
        fow: the fog file (docs/inputs.md); default maps.fow_file(build): $DOTAPARSE_FOW, else the shipped one of the
            build's map. One JVM reads one fog file, so it parses replays of that map only.
        build: a game build of the replays' map (dem_build of a replay), to pick the shipped fog file.
        xmx: the JVM heap.
        java: the java executable (Java 21 or newer).
    """

    def __init__(self, until: float = 360, threads: int = os.cpu_count() or 2, fow: str | None = None, xmx: str = "12g",
                 java: str = "java", build: int | None = None):
        fow = fow or maps.fow_file(build)
        u = str(until)
        cmd = [java, "--enable-native-access=ALL-UNNAMED", "-XX:+UseParallelGC", f"-Xmx{xmx}", f"-Ddotaparse.until={u}",
               f"-Ddotaparse.fow={fow}", "-cp", CP, "dotaparse.replay.ParseServe", str(threads), u]
        self.wait: dict[str, queue.Queue] = {}
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.wlock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.p.stdout:
            f = line.rstrip("\n").split(" ", 3)
            if len(f) >= 3 and f[0] == "PARSE":
                q = self.wait.pop(f[2], None)
                if q:
                    q.put((f[1], f[3] if len(f) > 3 else ""))
        for q in list(self.wait.values()):  # the JVM died: nobody waits forever
            q.put(("FAIL", "parser JVM died"))

    def run(self, dem: Path) -> tuple[str, str]:
        """Parse one replay; returns ("OK", "seconds bytes") or ("FAIL", why)."""
        q: queue.Queue = queue.Queue(1)
        self.wait[str(dem)] = q
        with self.wlock:
            self.p.stdin.write(f"{dem}\n"); self.p.stdin.flush()
        return q.get()

    def close(self) -> None:
        """End the JVM after its last replay."""
        self.p.stdin.close(); self.p.wait(timeout=120)


def lane_ok(p: Path) -> tuple[bool, bool]:
    """(the frame clock only rises, exactly 10 hero lines) of a lane file: the two cheap integrity checks of a parse."""
    last, ok, heroes = -1e9, True, 0
    with p.open() as f:
        for line in f:
            if line.startswith('{"k":"f"'):
                t = float(line[13:line.index(",", 13)])
                ok = ok and t > last; last = t
            elif line.startswith('{"k":"hero"'):
                heroes += 1
    return ok, heroes == 10
