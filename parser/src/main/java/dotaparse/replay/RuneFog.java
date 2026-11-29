package dotaparse.replay;

import skadistats.clarity.model.DTClass;
import skadistats.clarity.model.Entity;
import skadistats.clarity.model.FieldPath;
import skadistats.clarity.processor.entities.Entities;

import java.io.DataInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.UncheckedIOException;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.HashMap;
import java.util.IdentityHashMap;
import java.util.Map;

/** Each team's sight of the two power-rune spots, written as Items' q lines.
 *
 *  Visibility comes from a grid shadow-casting model of the fog of war: 64-unit cells, a blocker/height byte per cell,
 *  and, per viewer, angular occluder intervals built from a precomputed per-offset table. The tables are a required input
 *  file (-Ddotaparse.fow=FILE, see docs/inputs.md). The model was validated against the stock client's displayed fog on
 *  recorded games.
 *
 *  Only two questions are asked of the fog: whether a spot's area is visible (any visible cell of its +-100 box) and
 *  whether a rune's point is visible (its cell). They are evaluated once per fog frame (m_iFoWFrameNumber, every 2 ticks),
 *  for those cells only and only with the viewers that can reach them. A viewer's occluder intervals are kept while its
 *  cell, radius and height level stay the same, and dropped when a tree within its reach changes.
 *
 *  Viewers: every entity of team 2 or 3 with a vision range and a body (heroes, creeps, buildings, wards, summons,
 *  neutrals) that is alive (m_lifeState 0, health > 0), with its day or night range chosen by m_iNetTimeOfDay; and the
 *  fog-of-war temp viewers (CDOTAFogOfWarTempViewers m_TempViewerInfo: grid cell, radius, obstructed; an obstructed one
 *  uses its own cell's height level, an unobstructed one sees over everything).
 *
 *  The grid: the fog map file's N x N cells of 64 units centred on the origin (the stock map's 296 x 296, -9472 to
 *  9472); viewers are clamped into cells [1, W-2], and the outer ring of cells is never counted as visible.
 *
 *  The cell byte: the low 5 bits (0x1f) are the height level, the top three bits (0x80, 0x40, 0x20) blocker flags. A
 *  tree's cell has its 0x80 bit cleared while the tree is down (CDOTA_DataRadiant m_bWorldTreeState).
 *
 *  q line, written per team when that team's view changes:
 *    {"k":"q","t":T,"tm":TEAM,"a":[A0,A1],"r":[[ENT,P],..]}
 *  Ak is 1 if spot k's area is visible; r lists the live runes within ASSOC of a power spot, each with P = 1 if the rune's
 *  point is visible. The kind "q" is chosen so that no reader's prefix match picks it up (item_obs takes lines starting
 *  {"k":"r as r lines). */
final class RuneFog {
    // the rune spawners of the fog map file: SPOTS the two power spots (top, bottom: RUNE_POWERUP_1, _2), ALL_SPOTS them
    // and the two bounty spots, each {x, y}
    static final double[][] SPOTS, ALL_SPOTS;
    static final double AREA = 100.0, ASSOC = 400.0;
    static final float FROM = -10f;
    static final int FULLP = 0xFFFF, WIN = 8;

    // the fog map (-Ddotaparse.fow, gzip-compressed when its name ends .gz), loaded once per JVM. Layout, little-endian:
    // int magic "FOW3", int N (grid side), int nt (trees); N * N cell bytes; nt trees (int state bit, int gx, int gy);
    // int ns (4) rune spawners (double x, y, z): the power spots top and bottom, then the bounty spots.
    // The per-offset occluder intervals (within +-CROP cells) are computed analytically at startup from circle-tangent
    // cell geometry.
    static final int CROP = 80, S = 2 * CROP + 1;
    static final int N;
    static final byte[] BLOCKER;
    static final int[] TREE_BIT, TREE_GX, TREE_GY;
    static final double[] R_ANG, R_A0, R_A1, R_B0, R_B1;
    static final float[] R_BASE, R_BASEB;
    private static double normAng(double a) {
        double tau = 2.0 * Math.PI;
        a %= tau;
        if (a < 0) a += tau;
        return a >= tau ? 0.0 : a;
    }
    static {
        String path = System.getProperty("dotaparse.fow");
        if (path == null) throw new IllegalStateException("-Ddotaparse.fow=FILE (the fog map file, docs/inputs.md) is required");
        try (InputStream f = new java.io.FileInputStream(path); InputStream in0 = path.endsWith(".gz") ? new java.util.zip.GZIPInputStream(f) : f) {
            ByteBuffer b = ByteBuffer.wrap(new DataInputStream(in0).readAllBytes()).order(ByteOrder.LITTLE_ENDIAN);
            if (b.getInt() != 0x33574f46) throw new IOException(path + ": bad magic (expected FOW3)");
            N = b.getInt(); int nt = b.getInt();
            BLOCKER = new byte[N * N]; b.get(BLOCKER);
            TREE_BIT = new int[nt]; TREE_GX = new int[nt]; TREE_GY = new int[nt];
            for (int i = 0; i < nt; ++i) { TREE_BIT[i] = b.getInt(); TREE_GX[i] = b.getInt(); TREE_GY[i] = b.getInt(); }
            int ns = b.getInt();
            if (ns != 4) throw new IOException(path + ": " + ns + " rune spawners (expected 4)");
            ALL_SPOTS = new double[ns][];
            for (int i = 0; i < ns; ++i) { ALL_SPOTS[i] = new double[]{b.getDouble(), b.getDouble()}; b.getDouble(); }
            SPOTS = new double[][]{ALL_SPOTS[0], ALL_SPOTS[1]};
        } catch (IOException e) { throw new UncheckedIOException(e); }
        int nr = S * S;
        R_ANG = new double[nr]; R_A0 = new double[nr]; R_A1 = new double[nr]; R_B0 = new double[nr]; R_B1 = new double[nr];
        R_BASE = new float[nr]; R_BASEB = new float[nr];
        // smallB: the tree interval's half-angle when the viewer stands inside the tree's 90-unit circle (no tangent), a round value
        double radA = Math.sqrt(0.5), radB = 90.0 / 64.0, smallB = 1.0;
        for (int dx = -CROP; dx <= CROP; ++dx) for (int dy = -CROP; dy <= CROP; ++dy) {
            int r = (dx + CROP) * S + dy + CROP;
            double bx = dx - 0.5, by = dy - 0.5, db2 = bx * bx + by * by, db = Math.sqrt(db2);
            double cb = Math.atan2(by, bx), dab = db > radB ? Math.asin(radB / db) : smallB;
            R_B0[r] = normAng(cb - dab); R_B1[r] = normAng(cb + dab); R_BASEB[r] = (float) db2;
            if (dx == 0 && dy == 0) { R_ANG[r] = -1.0; R_BASE[r] = Float.NaN; continue; }
            double d2 = (double) dx * dx + (double) dy * dy, d = Math.sqrt(d2), c = Math.atan2(dy, dx);
            R_ANG[r] = d2 > 5.0 ? normAng(c) : -1.0;
            double da = d > radA ? Math.asin(radA / d) : Math.PI / 4.0;
            R_A0[r] = normAng(c - da); R_A1[r] = normAng(c + da); R_BASE[r] = (float) d2;
        }
    }

    final double o; final int W, H;
    private final byte[] blk;
    private final int[] treeCell, treeBit;  // the trees inside this grid: cell gx * H + gy, their state bit
    private final long[] words = new long[256];
    private boolean wordsInit;
    // each spot's target window: cells sx - WIN .. sx + WIN (memo index), its area box's cells
    private final int[] wx0 = new int[2], wy0 = new int[2], bx0 = new int[2], bx1 = new int[2], by0 = new int[2], by1 = new int[2];

    RuneFog() {
        o = -32.0 * N; W = H = N;
        blk = new byte[W * H];
        for (int gx = 0; gx < W; ++gx) System.arraycopy(BLOCKER, gx * N, blk, gx * H, H);
        int n = 0;
        for (int i = 0; i < TREE_BIT.length; ++i) if (in(TREE_GX[i], TREE_GY[i])) n++;
        treeCell = new int[n]; treeBit = new int[n]; n = 0;
        for (int i = 0; i < TREE_BIT.length; ++i) {
            int gx = TREE_GX[i], gy = TREE_GY[i];
            if (in(gx, gy)) { treeCell[n] = gx * H + gy; treeBit[n++] = TREE_BIT[i]; }
        }
        for (int k = 0; k < 2; ++k) {
            int cx = cell(SPOTS[k][0]), cy = cell(SPOTS[k][1]);
            wx0[k] = cx - WIN; wy0[k] = cy - WIN;
            bx0[k] = cell(SPOTS[k][0] - AREA); bx1[k] = cell(SPOTS[k][0] + AREA); by0[k] = cell(SPOTS[k][1] - AREA); by1[k] = cell(SPOTS[k][1] + AREA);
        }
    }

    /** A viewer at cell (gx, gy) of radius r might see a cell of spot k's window (View.reaches, loosened by a cell). */
    private boolean near(int gx, int gy, int r, int k) {
        int x0 = wx0[k], x1 = x0 + 2 * WIN, y0 = wy0[k], y1 = y0 + 2 * WIN;
        int dx = gx < x0 ? x0 - gx : gx > x1 ? gx - x1 : 0, dy = gy < y0 ? y0 - gy : gy > y1 ? gy - y1 : 0;
        double rc = r / 64.0 + 1;
        return dx * dx + dy * dy <= Math.max(5, rc * rc);
    }

    private int runeSig() { int h = runes.size(); for (int k : runes.keySet()) h = 31 * h + k; return h; }

    private boolean in(int gx, int gy) { return gx >= 0 && gx < W && gy >= 0 && gy < H; }
    int cell(double v) { return (int) Math.floor((v - o) / 64); }
    /** A cell that may count as visible: the grid's outer ring never does (units can stand in it). */
    private boolean target(int gx, int gy) { return gx >= 1 && gx < W - 1 && gy >= 1 && gy < H - 1; }

    /** One viewer's visibility mask: its occluder intervals are built at the first query and cells are answered lazily. */
    final class View {
        final int gx, gy, vh, half, radius; final double r2; boolean dead;
        double[] s, e; int[] p; int n = -1;
        final byte[] memo = new byte[2 * (2 * WIN + 1) * (2 * WIN + 1)];  // 0 unknown, 1 hidden, 2 visible
        View(int gx, int gy, double radius, int vh) {
            this.gx = gx; this.gy = gy; this.vh = vh & 0x1f; this.radius = (int) radius;
            double rc = radius / 64.0; r2 = rc * rc;
            half = (((int) ((64.0 + 2.0 * radius - 1.0) / 64.0)) | 1) / 2;
        }
        private static final double TAU = 2.0 * Math.PI;
        private int sp(double v) { double x = v / r2 * FULLP; int q = (int) x; return q < FULLP ? q : FULLP; }
        private void add(double a, double b, int pr) {
            if (Math.abs(a - b) < 0.0001) return;
            // R_A0/A1/B0/B1 are already normalized to [0, TAU) by normAng()
            if (n + 2 > s.length) { s = java.util.Arrays.copyOf(s, 2 * s.length); e = java.util.Arrays.copyOf(e, 2 * e.length); p = java.util.Arrays.copyOf(p, 2 * p.length); }
            if (a <= b) { s[n] = a; e[n] = b; p[n++] = pr; }
            else { s[n] = a; e[n] = TAU; p[n++] = pr; s[n] = 0.0; e[n] = b; p[n++] = pr; }
        }
        private void build() {
            s = new double[512]; e = new double[512]; p = new int[512]; n = 0;
            int h = Math.min(half, CROP);
            int dxLo = Math.max(-h, -gx), dxHi = Math.min(h, W - 1 - gx);
            byte[] bArr = blk;
            int vhLocal = vh;
            for (int dx = dxLo; dx <= dxHi; ++dx) {
                int dx2 = dx * dx;
                double rem = r2 - dx2;
                if (rem < 0) continue;
                int dyLim = Math.min(h, (int) Math.sqrt(rem) + 1);
                int dyLo = Math.max(-dyLim, -gy), dyHi = Math.min(dyLim, H - 1 - gy);
                int rowBlk = (gx + dx) * H;
                int rowR = (dx + CROP) * S + CROP;
                for (int dy = dyLo; dy <= dyHi; ++dy) {
                    if (dx2 + dy * dy > r2) continue;
                    int c = bArr[rowBlk + gy + dy] & 0xff, fl = c & 0xe0; if (fl == 0) continue;
                    int ch = c & 0x1f;
                    if ((fl & 0x80) != 0) {
                        if (ch + 1 >= vhLocal) { int r = rowR + dy; add(R_B0[r], R_B1[r], sp(R_BASEB[r])); }
                        else if ((fl & 0x40) != 0) { int r = rowR + dy; add(R_A0[r], R_A1[r], sp(R_BASE[r])); }
                    } else if (ch <= vhLocal) {
                        if ((fl & 0x40) != 0) { int r = rowR + dy; add(R_A0[r], R_A1[r], sp(R_BASE[r])); }
                    } else if ((fl & 0x20) != 0) {
                        int r = rowR + dy; add(R_A0[r], R_A1[r], sp(R_BASE[r]));
                    }
                }
            }
        }
        /** Cell (x, y) of the grid in this viewer's mask. */
        boolean sees(int x, int y, int mi) {
            if (mi >= 0 && memo[mi] != 0) return memo[mi] == 2;
            boolean v = compute(x, y);
            if (mi >= 0) memo[mi] = (byte) (v ? 2 : 1);
            return v;
        }
        private boolean compute(int x, int y) {
            int dx = x - gx, dy = y - gy, d2 = dx * dx + dy * dy;
            if (d2 <= 5) return true;
            if (dx < -half || dx > half || dy < -half || dy > half || d2 > r2 || Math.abs(dx) > CROP || Math.abs(dy) > CROP) return false;
            int r = (dx + CROP) * S + dy + CROP;
            if (R_ANG[r] < 0) return true;
            if (n < 0) build();
            int dp = sp(d2), cov = FULLP; double a = R_ANG[r];
            for (int k = 0; k < n; ++k) if (s[k] <= a && a < e[k] && p[k] < cov) cov = p[k];
            return dp < cov;
        }
        /** Can any cell of spot k's window be in this mask? */
        boolean reaches(int k) {
            int x0 = wx0[k], x1 = x0 + 2 * WIN, y0 = wy0[k], y1 = y0 + 2 * WIN;
            int dx = gx < x0 ? x0 - gx : gx > x1 ? gx - x1 : 0, dy = gy < y0 ? y0 - gy : gy > y1 ? gy - y1 : 0;
            int d2 = dx * dx + dy * dy;
            return d2 <= 5 || d2 <= r2 && dx <= half && dy <= half;
        }
    }

    private final HashMap<Long, View> cache = new HashMap<>();
    private View view(int gx, int gy, int radius, int vh) {
        long key = ((long) gx << 48) | ((long) gy << 32) | ((long) (vh & 0x1f) << 24) | (radius & 0xffffffL);
        View v = cache.get(key);
        if (v == null) { v = new View(gx, gy, radius, vh); cache.put(key, v); }
        return v;
    }

    // entities
    private static final class Fps { FieldPath team, cx, cy, vx, vy, life, hp, day, night; final HashMap<FieldPath, Integer> rel = new HashMap<>(); long[] ids; int[] bits; }  // rel: 1 the body's 128 cell, 8 its offset in it, 2 team / life / health, 4 a vision range
    private final IdentityHashMap<DTClass, Fps> fps = new IdentityHashMap<>();
    private final boolean[] isView = new boolean[1 << 14];
    private final int[] viewIdx = new int[1 << 14]; private int nView;
    // a viewer's state (team, alive with health, day / night range, clamped cell), read again when it changed (dirty)
    private final byte[] dirty = new byte[1 << 14];  // Fps.rel's bits: what changed since the last frame
    private final int[] eTeam = new int[1 << 14], eR = new int[1 << 14], eDay = new int[1 << 14], eNight = new int[1 << 14], eGx = new int[1 << 14], eGy = new int[1 << 14];
    private final boolean[] eNear = new boolean[1 << 14];
    private final View[] eView = new View[1 << 14];
    private final boolean[] eFar = new boolean[1 << 14];
    private final int[] eCx = new int[1 << 14], eCy = new int[1 << 14];
    private boolean blkChanged = true, lastDay;
    private int lastRunes = -1;
    private final HashMap<FieldPath, Integer> treeSet = new HashMap<>();  // a tree word's path -> its index
    private boolean treeDirty = true, treeAll = true;
    private final boolean[] wordDirty = new boolean[256];
    private boolean tvDirty = true;
    private int[][] tvList = new int[0][];  // the valid temp viewers: team, gx, gy, radius, obstructed
    private HashMap<FieldPath, Integer> tvSlot;  // a slot field's path -> its slot
    private final HashMap<Integer, boolean[]> tvSlotDirty = new HashMap<>();  // per temp viewer entity: its slots changed
    private final HashMap<Integer, int[][]> tvSlots = new HashMap<>();  // per temp viewer entity: its slots (null: not valid)
    private boolean tvAll = true;
    private final Map<Integer, double[]> runes = new HashMap<>();  // power-spot runes: ent -> (x, y, spot)
    private final java.util.Set<Integer> runeNew = new java.util.HashSet<>();
    private Entity rules, dataR;
    private final java.util.List<Entity> tempViewers = new java.util.ArrayList<>();
    private FieldPath[][] tvFp;  // per slot: valid, grid x, grid y, radius, obstructed
    private FieldPath tvTeam;
    private FieldPath fpFrame, fpTod;
    private final FieldPath[] fpTree = new FieldPath[256];
    private int lastFrame = Integer.MIN_VALUE, lastTick = Integer.MIN_VALUE;
    private final String[] last = new String[2];

    /** fpsOf by entity index: the class each index's entity had at its creation, so an update needs no map lookup. */
    private final DTClass[] clsAt = new DTClass[1 << 14];
    private final Fps[] fpsAt = new Fps[1 << 14];
    private Fps fpsAt(Entity e) {
        int ix = e.getIndex();
        return e.getDtClass() == clsAt[ix] ? fpsAt[ix] : fpsOf(e);
    }

    private Fps fpsOf(Entity e) {
        return fps.computeIfAbsent(e.getDtClass(), c -> {
            if (e.getFieldPathForName("m_iDayTimeVisionRange") == null || e.getFieldPathForName("CBodyComponent.m_cellX") == null) return null;
            Fps f = new Fps();
            f.team = e.getFieldPathForName("m_iTeamNum"); f.cx = e.getFieldPathForName("CBodyComponent.m_cellX"); f.cy = e.getFieldPathForName("CBodyComponent.m_cellY");
            f.vx = e.getFieldPathForName("CBodyComponent.m_vecX"); f.vy = e.getFieldPathForName("CBodyComponent.m_vecY");
            f.life = e.getFieldPathForName("m_lifeState"); f.hp = e.getFieldPathForName("m_iHealth");
            f.day = e.getFieldPathForName("m_iDayTimeVisionRange"); f.night = e.getFieldPathForName("m_iNightTimeVisionRange");
            for (FieldPath x : new FieldPath[] {f.cx, f.cy}) if (x != null) f.rel.put(x, 1);
            for (FieldPath x : new FieldPath[] {f.vx, f.vy}) if (x != null) f.rel.put(x, 8);
            for (FieldPath x : new FieldPath[] {f.team, f.life, f.hp}) if (x != null) f.rel.put(x, 2);
            for (FieldPath x : new FieldPath[] {f.day, f.night}) if (x != null) f.rel.put(x, 4);
            if (f.rel.keySet().stream().allMatch(x -> x instanceof skadistats.clarity.model.s2.S2LongFieldPath)) {  // (the S2 paths' ids: a scan, no hashing)
                f.ids = new long[f.rel.size()]; f.bits = new int[f.rel.size()]; int i = 0;
                for (Map.Entry<FieldPath, Integer> q : f.rel.entrySet()) { f.ids[i] = ((skadistats.clarity.model.s2.S2LongFieldPath) q.getKey()).id(); f.bits[i++] = q.getValue(); }
            }
            return f;
        });
    }

    void created(Entity e) {
        String n = e.getDtClass().getDtName();
        int ix = e.getIndex();
        if (n.equals("CDOTA_Item_Rune")) runeNew.add(ix);
        else if (n.equals("CDOTAGamerulesProxy")) { rules = e; fpFrame = e.getFieldPathForName("m_pGameRules.m_iFoWFrameNumber"); fpTod = e.getFieldPathForName("m_pGameRules.m_iNetTimeOfDay"); }
        else if (n.equals("CDOTA_DataRadiant")) { dataR = e; for (int w = 0; w < 256; ++w) { fpTree[w] = e.getFieldPathForName(String.format(java.util.Locale.ROOT, "m_bWorldTreeState.%04d", w)); if (fpTree[w] != null) treeSet.put(fpTree[w], w); } treeDirty = treeAll = true; }
        else if (n.equals("CDOTAFogOfWarTempViewers")) { tempViewers.add(e); tvDirty = tvAll = true; }
        else if (fpsOf(e) != null && !isView[ix]) { isView[ix] = true; viewIdx[nView++] = ix; dirty[ix] = 15; }
        clsAt[ix] = e.getDtClass(); fpsAt[ix] = fpsOf(e);
    }

    void updated(Entity e, FieldPath[] changed, int n) {
        int ix = e.getIndex();
        if (isView[ix]) {
            if (dirty[ix] == 15) return;
            Fps f = fpsAt(e);
            int d = dirty[ix];
            if (f.ids != null) {
                long[] ids = f.ids;
                for (int i = 0; i < n && d != 15; ++i) {
                    if (!(changed[i] instanceof skadistats.clarity.model.s2.S2LongFieldPath c)) { Integer b = f.rel.get(changed[i]); if (b != null) d |= b; continue; }
                    long id = c.id();
                    for (int k = 0; k < ids.length; ++k) if (ids[k] == id) { d |= f.bits[k]; break; }
                }
            } else for (int i = 0; i < n && d != 15; ++i) { Integer b = f.rel.get(changed[i]); if (b != null) d |= b; }
            dirty[ix] = (byte) d;
        } else if (e == dataR) { for (int i = 0; i < n; ++i) { Integer w = treeSet.get(changed[i]); if (w != null) { treeDirty = true; wordDirty[w] = true; } } }
        else if (tempViewers.contains(e)) {
            if (tvSlot == null) { tvDirty = true; return; }
            boolean[] sd = tvSlotDirty.computeIfAbsent(ix, q -> new boolean[64]);
            for (int i = 0; i < n; ++i) { Integer k = tvSlot.get(changed[i]); if (k != null) { tvDirty = true; sd[k] = true; } else if (changed[i].equals(tvTeam)) tvDirty = tvAll = true; }
        }
    }

    void deleted(Entity e) {
        int ix = e.getIndex();
        runes.remove(ix); runeNew.remove(ix);
        if (isView[ix]) {
            isView[ix] = false;
            for (int i = 0; i < nView; ++i) if (viewIdx[i] == ix) { viewIdx[i] = viewIdx[--nView]; break; }
        }
        if (tempViewers.remove(e)) { tvDirty = tvAll = true; tvSlots.remove(ix); tvSlotDirty.remove(ix); }
    }

    private static int num(Entity e, FieldPath f, int d) {
        if (f == null) return d;
        Object v = e.getPropertyForFieldPath(f);
        return v instanceof Number x ? x.intValue() : v instanceof Boolean b ? (b ? 1 : 0) : d;
    }
    private static double coord(Entity e, FieldPath c, FieldPath v) {
        return ((Number) e.getPropertyForFieldPath(c)).intValue() * 128f + ((Number) e.getPropertyForFieldPath(v)).floatValue() - 16384f;
    }

    private void trees() {
        if (dataR == null || !treeDirty) return;
        treeDirty = false; boolean all = treeAll; treeAll = false;
        boolean changed = false;
        for (int w = 0; w < 256; ++w) {
            if (fpTree[w] == null || !all && !wordDirty[w]) continue;
            wordDirty[w] = false;
            Object x = dataR.getPropertyForFieldPath(fpTree[w]);
            long v = x instanceof Number q ? q.longValue() : 0L;
            if (wordsInit && v == words[w]) continue;
            long diff = wordsInit ? v ^ words[w] : -1L;
            words[w] = v; changed = true;
            for (int i = 0; i < treeBit.length; ++i) {
                int b = treeBit[i];
                if ((b >> 6) != w || ((diff >>> (b & 63)) & 1L) == 0) continue;
                int c = treeCell[i], base = BLOCKER[(c / H) * N + c % H] & 0xff;
                boolean alive = ((v >>> (b & 63)) & 1L) == 1L;
                byte nb = (byte) (alive ? base : base & 0x7f);
                if (blk[c] == nb) continue;
                blk[c] = nb;
                if (wordsInit) {  // the viewers whose reach covers the cell
                    int gx = c / H, gy = c % H;
                    cache.values().removeIf(vw -> { boolean d = Math.abs(vw.gx - gx) <= vw.half && Math.abs(vw.gy - gy) <= vw.half; if (d) vw.dead = true; return d; }); blkChanged = true;
                }
            }
        }
        if (changed && !wordsInit) { for (View vw : cache.values()) vw.dead = true; cache.clear(); blkChanged = true; }
        wordsInit = true;
    }

    /** Each fog frame from FROM: both teams' view of the power spots; a line per team that changed. */
    void tick(Entities es, int tick, float t, Items out) {
        if (rules == null || t < FROM) return;
        int frame = num(rules, fpFrame, -1);
        if (frame >= 0 ? frame == lastFrame : tick - lastTick < 2) return;
        lastFrame = frame; lastTick = tick;
        for (Integer ix : runeNew) {  // a new rune's place (its first tick: its body set)
            Entity r = es.getByIndex(ix);
            if (r == null) continue;
            double x = coord(r, r.getFieldPathForName("CBodyComponent.m_cellX"), r.getFieldPathForName("CBodyComponent.m_vecX"));
            double y = coord(r, r.getFieldPathForName("CBodyComponent.m_cellY"), r.getFieldPathForName("CBodyComponent.m_vecY"));
            int best = -1; double bd = Double.MAX_VALUE;
            for (int k = 0; k < ALL_SPOTS.length; ++k) { double d = Math.hypot(x - ALL_SPOTS[k][0], y - ALL_SPOTS[k][1]); if (d < bd) { bd = d; best = k; } }
            if (best < 2 && bd <= ASSOC) runes.put(ix, new double[] {x, y, best});
        }
        runeNew.clear();
        trees();
        int tod = num(rules, fpTod, -1);
        boolean day = tod < 0 || (tod / 65536.0 >= 0.25 && tod / 65536.0 < 0.75);
        // the targets: each spot's area box cells, the runes' cells
        int nr = runes.size();
        int[] rEnt = new int[nr], rx = new int[nr], ry = new int[nr], rk = new int[nr];
        int j = 0;
        for (Map.Entry<Integer, double[]> r : new java.util.TreeMap<>(runes).entrySet()) {
            rEnt[j] = r.getKey(); rx[j] = cell(r.getValue()[0]); ry[j] = cell(r.getValue()[1]); rk[j++] = (int) r.getValue()[2];
        }
        boolean any = blkChanged || tvDirty || day != lastDay || runeSig() != lastRunes;  // anything that can change the answer
        blkChanged = false; lastDay = day; lastRunes = runeSig();
        for (int i = 0; i < nView; ++i) {  // the viewers changed since the last frame: their state read again
            int ix = viewIdx[i];
            int d = dirty[ix];
            if (d == 0 || eFar[ix] && (d & 5) == 0) continue;  // (far: an offset or state change waits)
            Entity e = es.getByIndex(ix);
            if (e == null) { dirty[ix] = 0; any |= eNear[ix]; eR[ix] = 0; eNear[ix] = false; continue; }
            Fps f = fpsAt(e);
            boolean was = eNear[ix]; long sig = (long) eTeam[ix] << 56 ^ (long) eR[ix] << 55 ^ (long) eDay[ix] << 40 ^ (long) eNight[ix] << 24 ^ eGx[ix] << 12 ^ eGy[ix];
            if ((d & 4) != 0) { eDay[ix] = num(e, f.day, 0); eNight[ix] = num(e, f.night, 0); d = (d & ~4) | 1; }  // (its reach: the far test again)
            int rr = Math.max(eDay[ix], eNight[ix]);
            if ((d & 1) != 0) { eCx[ix] = num(e, f.cx, 0); eCy[ix] = num(e, f.cy, 0); }  // the body's 128-unit cell
            if ((d & 1) != 0) {  // beyond its reach of both spots' windows: far, its offset not read
                double cx = eCx[ix] * 128.0 - 16384 + 64, cy = eCy[ix] * 128.0 - 16384 + 64;
                double reach = rr + 64.0 * WIN * 1.4143 + 64 * 1.4143 + 2 * 64 * 1.4143 + 1;  // range, window half-diagonal, its cell, a 128-cell's half-diagonal
                eFar[ix] = rr <= 0 || Math.min(Math.hypot(cx - SPOTS[0][0], cy - SPOTS[0][1]), Math.hypot(cx - SPOTS[1][0], cy - SPOTS[1][1])) > reach;
                d &= ~1; if (!eFar[ix]) d |= 8;
            }
            if (!eFar[ix] && (d & 8) != 0) {
                double x = eCx[ix] * 128f + ((Number) e.getPropertyForFieldPath(f.vx)).floatValue() - 16384f, y = eCy[ix] * 128f + ((Number) e.getPropertyForFieldPath(f.vy)).floatValue() - 16384f;
                eGx[ix] = Math.min(Math.max(cell(x), 1), W - 2); eGy[ix] = Math.min(Math.max(cell(y), 1), H - 2);
                d &= ~8;
            }
            if (eFar[ix]) { dirty[ix] = (byte) d; any |= was; eNear[ix] = false; continue; }
            dirty[ix] = 0;
            if ((d & 2) != 0) {
                eTeam[ix] = num(e, f.team, 0);
                eR[ix] = num(e, f.life, 0) == 0 && num(e, f.hp, 1) > 0 ? 1 : 0;
            }
            eNear[ix] = rr > 0 && (near(eGx[ix], eGy[ix], rr, 0) || near(eGx[ix], eGy[ix], rr, 1));
            if ((was || eNear[ix]) && sig != ((long) eTeam[ix] << 56 ^ (long) eR[ix] << 55 ^ (long) eDay[ix] << 40 ^ (long) eNight[ix] << 24 ^ eGx[ix] << 12 ^ eGy[ix])) any = true;
        }
        if (tvDirty) { tvDirty = false; tvList = temps(); }
        if (!any) return;
        for (int team = 2; team <= 3; ++team) {
            boolean[] area = new boolean[2]; boolean[] pt = new boolean[nr];
            int left = 2 + nr;
            for (int i = 0; i < nView && left > 0; ++i) {
                int ix = viewIdx[i];
                if (eTeam[ix] != team || eR[ix] <= 0 || !eNear[ix]) continue;
                int r = day ? eDay[ix] : eNight[ix];
                if (r <= 0) continue;
                View v = eView[ix];
                int vh = blk[eGx[ix] * H + eGy[ix]] & 0x1f;
                if (v == null || v.dead || v.gx != eGx[ix] || v.gy != eGy[ix] || v.radius != r || v.vh != vh) eView[ix] = v = view(eGx[ix], eGy[ix], r, vh);
                left = look(v, area, pt, rx, ry, rk, left);
            }
            for (int[] q : tvList) {
                if (left <= 0) break;
                if (q[0] == team) left = look(view(q[1], q[2], q[3], q[4] != 0 ? blk[q[1] * H + q[2]] : 0x1f), area, pt, rx, ry, rk, left);
            }
            StringBuilder s = new StringBuilder();
            s.append("\"a\":[").append(area[0] ? 1 : 0).append(',').append(area[1] ? 1 : 0).append("],\"r\":[");
            for (int q = 0; q < nr; ++q) { if (q > 0) s.append(','); s.append('[').append(rEnt[q]).append(',').append(pt[q] ? 1 : 0).append(']'); }
            s.append(']');
            String str = s.toString();
            if (str.equals(last[team - 2])) continue;
            last[team - 2] = str;
            out.rvLine(t, team, str);
        }
    }

    private int look(View v, boolean[] area, boolean[] pt, int[] rx, int[] ry, int[] rk, int left) {
        for (int k = 0; k < 2; ++k) {
            boolean needA = !area[k], needP = false;
            for (int q = 0; q < pt.length; ++q) if (rk[q] == k && !pt[q]) needP = true;
            if (!needA && !needP || !v.reaches(k)) continue;
            int base = k * (2 * WIN + 1) * (2 * WIN + 1);
            if (needA)
                outer:
                for (int x = bx0[k]; x <= bx1[k]; ++x) for (int y = by0[k]; y <= by1[k]; ++y)
                    if (target(x, y) && v.sees(x, y, base + (x - wx0[k]) * (2 * WIN + 1) + y - wy0[k])) { area[k] = true; left--; break outer; }
            for (int q = 0; q < pt.length; ++q) {
                if (rk[q] != k || pt[q] || !target(rx[q], ry[q])) continue;
                int mx = rx[q] - wx0[k], my = ry[q] - wy0[k];
                int mi = mx >= 0 && mx <= 2 * WIN && my >= 0 && my <= 2 * WIN ? base + mx * (2 * WIN + 1) + my : -1;
                if (v.sees(rx[q], ry[q], mi)) { pt[q] = true; left--; }
            }
        }
        return left;
    }

    private int[][] temps() {
        java.util.List<int[]> out = new java.util.ArrayList<>();
        boolean all = tvAll; tvAll = false;
        for (int j = 0; j < tempViewers.size(); ++j) {
            Entity tv = tempViewers.get(j);
            if (tvFp == null) {  // the slots' field paths, by name until one is missing
                java.util.List<FieldPath[]> l = new java.util.ArrayList<>();
                for (int k = 0; k < 64; ++k) {
                    String q = String.format(java.util.Locale.ROOT, "m_TempViewerInfo.%04d.", k);
                    FieldPath fv = tv.getFieldPathForName(q + "m_bValid");
                    if (fv == null) break;
                    l.add(new FieldPath[] {fv, tv.getFieldPathForName(q + "m_nGridX"), tv.getFieldPathForName(q + "m_nGridY"), tv.getFieldPathForName(q + "m_nRadius"),
                        tv.getFieldPathForName(q + "m_bObstructedVision")});
                }
                tvFp = l.toArray(new FieldPath[0][]); tvTeam = tv.getFieldPathForName("m_iTeamNum");
            }
            if (tvSlot == null) {  // a slot field's path -> the slot (the class's: every temp viewer entity the same paths)
                tvSlot = new HashMap<>();
                for (int k = 0; k < tvFp.length; ++k) for (FieldPath x : tvFp[k]) if (x != null) tvSlot.put(x, k);
                all = true;
            }
            int team = num(tv, tvTeam, 0);
            boolean[] sd = tvSlotDirty.computeIfAbsent(tv.getIndex(), q -> new boolean[64]);
            int[][] slots = tvSlots.computeIfAbsent(tv.getIndex(), q -> new int[64][]);
            for (int k = 0; k < tvFp.length; ++k) {
                if (all || sd[k]) {
                    sd[k] = false;
                    FieldPath[] f = tvFp[k];
                    slots[k] = null;
                    if (num(tv, f[0], 0) == 0) continue;
                    int gx = num(tv, f[1], 0), gy = num(tv, f[2], 0), r = num(tv, f[3], 0);
                    if (!in(gx, gy) || r <= 0) continue;
                    slots[k] = new int[] {team, gx, gy, r, num(tv, f[4], 1) != 0 ? 1 : 0};
                }
                if (slots[k] != null) { slots[k][0] = team; out.add(slots[k]); }
            }
        }
        return out.toArray(new int[0][]);
    }
}
