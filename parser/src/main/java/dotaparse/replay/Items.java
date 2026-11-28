package dotaparse.replay;

import skadistats.clarity.model.DTClass;
import skadistats.clarity.model.Entity;
import skadistats.clarity.model.FieldPath;
import skadistats.clarity.model.StringTable;
import skadistats.clarity.processor.entities.Entities;
import skadistats.clarity.processor.entities.OnEntityCreated;
import skadistats.clarity.processor.entities.OnEntityDeleted;
import skadistats.clarity.processor.entities.UsesEntities;
import skadistats.clarity.processor.modifiers.OnModifierTableEntry;
import skadistats.clarity.processor.reader.OnTickEnd;
import skadistats.clarity.processor.runner.Context;
import skadistats.clarity.processor.runner.SimpleRunner;
import skadistats.clarity.processor.stringtables.StringTables;
import skadistats.clarity.processor.stringtables.UsesStringTable;
import skadistats.clarity.source.MappedFileSource;
import skadistats.clarity.wire.dota.common.proto.DOTAModifiers.CDOTAModifierBuffTableEntry;

import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.File;
import java.io.FileWriter;
import java.io.IOException;
import java.io.InputStreamReader;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/** A sidecar to Lane's file with what Lane leaves out: every hero's inventory, the modifiers on units near mid, resources,
 *  gold, trees, runes and power-rune sight. Written to DEMO.items.jsonl on the same clock as Lane (GameClock, t with 3
 *  decimals), one JSON line per change, for -90 <= t <= UNTIL (-Ddotaparse.until, default 600 s); the parse stops at the
 *  first tick past UNTIL. Read by dotaparse.item_obs, dotaparse.hero_mods and dotaparse.rune_obs. Line kinds:
 *    hero  a hero first seen: {"k":"hero","ent","class","team","pid"}
 *    i   an inventory slot changed (polled every 3 ticks): {"k":"i","t","e","s","n","id","c","cd","cl","pt"}: e hero ent,
 *        s slot (0-5 inventory, 6-8 backpack, 9-14 stash, 15 TP, 16 neutral), n item name or null (then no further
 *        fields), id item ent, c charges, cd cooldown seconds left (0 none), cl the cooldown's length, pt purchase time
 *        (server clock). m_fCooldown counts down by itself, so a line is written only when a cooldown starts or ends;
 *        the seconds left at time t are cd - (t - the line's t).
 *    i2  a slot's secondary state changed: {"k":"i2","t","e","s","id","c2","tg"}: c2 secondary charges (e.g. the ward
 *        dispenser's sentries), tg toggle state (1/0). A kind of its own, so the i lines are unchanged by it.
 *    bs  a bottle's stored rune changed: {"k":"bs","t","e","s","id","sr"}: sr m_iStoredRuneType (-1 none). Also a kind
 *        of its own; bottling a rune refills the charges, which gives an i line as well. Its name deliberately does not
 *        start with "i": item_obs and hero_mods take every line starting {"k":"i as a slot line (an i2 line included,
 *        which is harmless because the i line after it in the same poll restores the slot).
 *    m   a modifier added (or updated: stacks, refresh) or removed on a hero, a lane creep near mid (Lane.nearMid) or a
 *        tower: {"k":"m","t","e","u","a","n","ix","d","ct","st","ca","ab","lv"}: u the unit kind (h, c, t), a 1 added /
 *        0 removed, n modifier name, ix its index on the unit (a removal names it), then for an addition only: d
 *        duration, ct creation time, st stacks, ca caster ent, ab ability ent, lv ability level. Every modifier these
 *        units carry is written. A removal entry carries no modifier class (its class field is 0, which would name the
 *        string table's first entry), so a removal's n is the name of the last addition at the same (e, ix), kept from
 *        every addition in the replay (also those before FROM or on units not written), or "?" when none was seen.
 *    r   a hero's resources, once a second on change: {"k":"r","t","e","mm","hr","mr"}: max mana, health regen, mana
 *        regen (m_flHealthThinkRegen / m_flManaThinkRegen: the totals)
 *    g   the gold of a team's player slot, once a second on change: {"k":"g","t","team","s","rel","unrel","earned","nw"}
 *    w   a 64-bit word of a team's tree bitset, once a second on change: {"k":"w","t","team","i","v"}
 *        (m_bWorldTreeState; the first time, all words)
 *    u   a rune appeared or went: {"k":"u","t","ent","a",...}: a 1 appeared, with ty its m_iRuneType, x, y, z; a 0 went
 *        (picked up, bottled or expired). Runes need lines of their own because Lane's vis bits never cover a rune.
 *        Runes created before the clock is valid (the 0:00 runes can be created at tick 0) get their a 1 line at the
 *        first tick with a valid clock: every live rune not yet written, once per entity, never twice while it lives.
 *    uc  once, at that first valid tick: {"k":"uc","t","gst"}: gst m_flGameStartTime, so t + gst is the server's game
 *        time (the bot scripting API's GameTime(), the clock of GetRuneTimeSinceSeen).
 *    q   each team's sight of the two power-rune spots, when it changes (RuneFog; off with -Ddotaparse.runefog=0):
 *        {"k":"q","t":T,"tm":TEAM,"a":[A0,A1],"r":[[ENT,P],..]}; see RuneFog.
 *
 *  java ... dotaparse.replay.Items [THREADS] < paths: one long-running JVM that reads demo paths from stdin, one per line
 *  (DEMO.dem is written to DEMO.items.jsonl through a .tmp file), and prints "ITEMS OK path seconds" or
 *  "ITEMS FAIL path why" per demo, flushed, so a driver can stream demos through it. ParseServe runs it together with
 *  Lane and Abilities. */
@UsesEntities
@UsesStringTable("ModifierNames")
public class Items {
    private static final float TICK = 1f / 30f, UNTIL = Float.parseFloat(System.getProperty("dotaparse.until", "600")), FROM = -90f;  // -Ddotaparse.until=S: the horizon in seconds
    /** -Ddotaparse.partial=1: a demo that ends before UNTIL is not a failure (for demos of any length). */
    private static final boolean PARTIAL = Boolean.getBoolean("dotaparse.partial") || "1".equals(System.getProperty("dotaparse.partial"));
    private static final int SLOTS = 17, NONE = 0xFFFFFF, TREE_WORDS = 2816 / 2;
    /** Thrown past UNTIL: no stack trace, the parse's normal end. */
    static final class Stop extends RuntimeException { Stop() { super(null, null, false, false); } }

    private final StringBuilder sb = new StringBuilder(1 << 16);
    private final BufferedWriter out;
    private Entity rules, dataR, dataD;
    private final GameClock clock = new GameClock();
    private Context ctx;
    private int lastPoll = -100, lastSecond = -100, lastHeroScan = -1000;
    boolean stopped;
    private final java.util.Set<Integer> runeOpen = new java.util.HashSet<>();  // runes with an a 1 line and no a 0 line yet
    /** The name of each live modifier by (parent ent, index): a removal entry has no class, so its name comes from here. */
    private final Map<Long, String> modName = new HashMap<>();
    private boolean runeSync;  // the live runes written at the first valid tick (u)
    final RuneFog fog = "0".equals(System.getProperty("dotaparse.runefog")) ? null : new RuneFog();  // q lines: the power rune spots' sight per team (-Ddotaparse.runefog=0 turns it off)

    private static final class Hero {
        Entity e; int team; FieldPath[] items = new FieldPath[SLOTS]; FieldPath mm, hr, mr;
        int[] handle = new int[SLOTS], charges = new int[SLOTS]; float[] cd = new float[SLOTS];
        int[] h2 = new int[SLOTS], c2 = new int[SLOTS], tg = new int[SLOTS];  // the i2 line's last (item handle, secondary charges, toggle)
        int[] hb = new int[SLOTS], sr = new int[SLOTS];  // the bs line's last (bottle handle, stored rune)
        float lastMm = -1, lastHr = -1, lastMr = -1;
        int vecTop = -1, readVer = -1;  // m_hItems' first path component (-1: unknown); itemsVer at the last poll
        Object[] ho = new Object[SLOTS];  // the slots' handle values at the last read
        int[] pv = new int[SLOTS];  // each slot's item index's version at the last poll (-1: read it)
    }
    /** Each entity index's version (bumped by creation, deletion and every update) and its m_hItems version (bumped by a
     *  known hero's updates that change a path under m_hItems, and by every update of any other entity). A poll reads 17
     *  slot handles per hero and their items' fields every 3 ticks; a slot whose hero and item index are unchanged since
     *  the last poll would give the same values and no line, so it is skipped. */
    private final int[] ver = new int[1 << 14], itemsVer = new int[1 << 14];
    private final Hero[] heroAt = new Hero[1 << 14];
    /** The trees' words changed since the last second (by team; all at the first), as RuneFog's: a changed path's word. */
    @SuppressWarnings("unchecked") private final Map<FieldPath, Integer>[] treeIdx = new Map[2];
    private final boolean[][] treeDirty = new boolean[2][];
    private final Map<Integer, Hero> heroes = new HashMap<>();
    private final List<Hero> heroList = new ArrayList<>();
    private final Map<DTClass, FieldPath[]> itemFps = new HashMap<>();  // charges, cooldown, length, purchase, name, secondary charges, toggle
    private final Map<Integer, String> itemName = new HashMap<>();
    private final int[][] goldLast = new int[10][4];
    private final FieldPath[][] goldFp = new FieldPath[10][4];
    private final FieldPath[][] treeFp = new FieldPath[2][];
    private final long[][] treeLast = new long[2][];

    Items(BufferedWriter out) { this.out = out; for (int[] g : goldLast) java.util.Arrays.fill(g, Integer.MIN_VALUE); }

    private void flushLine() {
        sb.append('\n');
        if (sb.length() > 1 << 15) drain();
    }
    void drain() {  // package: ParseServe
        try { out.append(sb); } catch (IOException e) { throw new java.io.UncheckedIOException(e); }
        sb.setLength(0);
    }

    private float now(Context c) { return clock.now(c.getTick()); }

    private void t3(float t) { // %.3f, without String.format's cost
        long v = Math.round(Math.abs((double) t) * 1000);
        if (t < 0) sb.append('-');
        sb.append(v / 1000).append('.');
        long f = v % 1000;
        if (f < 100) sb.append('0');
        if (f < 10) sb.append('0');
        sb.append(f);
    }

    private void scanHeroes(Entities es, float t) {
        es.stream().forEach(e -> {
            String cls = e.getDtClass().getDtName();
            if (rules == null && cls.equals("CDOTAGamerulesProxy")) {
                rules = e; clock.rules(e);
            } else if (dataR == null && cls.equals("CDOTA_DataRadiant")) { dataR = e; team(e, 0); }
            else if (dataD == null && cls.equals("CDOTA_DataDire")) { dataD = e; team(e, 1); }
            else if (cls.startsWith("CDOTA_Unit_Hero_") && !heroes.containsKey(e.getIndex())) {
                if (!GameClock.hero(e)) return;  // an illusion, or Beastmaster's boar (a hero class)
                Hero h = new Hero();
                h.e = e; h.team = e.getProperty("m_iTeamNum");
                for (int k = 0; k < SLOTS; ++k) { h.items[k] = e.getFieldPathForName(String.format("m_hItems.%04d", k)); h.handle[k] = NONE; h.pv[k] = -1; }
                int top = -2;  // the slots' common first path component (-1: none or not all S2 paths alike)
                for (FieldPath fp : h.items) {
                    if (fp == null) continue;
                    int q = fp instanceof skadistats.clarity.model.s2.S2FieldPath x ? x.get(0) : -1;
                    top = top == -2 || top == q ? q : -1;
                }
                h.vecTop = top < 0 ? -1 : top;
                heroAt[e.getIndex()] = h;
                h.mm = e.getFieldPathForName("m_flMaxMana"); h.hr = e.getFieldPathForName("m_flHealthThinkRegen"); h.mr = e.getFieldPathForName("m_flManaThinkRegen");
                heroes.put(e.getIndex(), h); heroList.add(h);
                sb.append("{\"k\":\"hero\",\"ent\":").append(e.getIndex()).append(",\"class\":\"").append(cls).append("\",\"team\":").append(h.team)
                  .append(",\"pid\":").append((int) e.getProperty("m_iPlayerID")).append('}');
                flushLine();
            }
        });
    }

    private void team(Entity e, int k) {
        for (int s = 0; s < 5; ++s) {
            String p = String.format("m_vecDataTeam.%04d.", s);
            goldFp[k * 5 + s] = new FieldPath[]{e.getFieldPathForName(p + "m_iReliableGold"), e.getFieldPathForName(p + "m_iUnreliableGold"),
                    e.getFieldPathForName(p + "m_iTotalEarnedGold"), e.getFieldPathForName(p + "m_iNetWorth")};
        }
        List<FieldPath> w = new ArrayList<>();
        for (int i = 0; i < 4096; ++i) {
            FieldPath fp = e.getFieldPathForName(String.format("m_bWorldTreeState.%04d", i));
            if (fp == null) break;
            w.add(fp);
        }
        treeFp[k] = w.toArray(new FieldPath[0]);
        treeIdx[k] = new HashMap<>();
        for (int j = 0; j < treeFp[k].length; ++j) treeIdx[k].put(treeFp[k][j], j);
        treeDirty[k] = new boolean[treeFp[k].length];
        java.util.Arrays.fill(treeDirty[k], true);
        treeLast[k] = new long[treeFp[k].length];
        java.util.Arrays.fill(treeLast[k], Long.MIN_VALUE + 7);
    }

    private FieldPath[] fps(Entity x) {
        return itemFps.computeIfAbsent(x.getDtClass(), d -> new FieldPath[]{x.getFieldPathForName("m_iCurrentCharges"), x.getFieldPathForName("m_fCooldown"),
                x.getFieldPathForName("m_flCooldownLength"), x.getFieldPathForName("m_flPurchaseTime"), x.getFieldPathForName("m_pEntity.m_nameStringTableIndex"),
                x.getFieldPathForName("m_iSecondaryCharges"), x.getFieldPathForName("m_bToggleState"), x.getFieldPathForName("m_iStoredRuneType")});
    }

    private String name(Entity it, FieldPath fp) {
        return itemName.computeIfAbsent(it.getHandle(), h -> {
            StringTable names = ctx.getProcessor(StringTables.class).forName("EntityNames");
            Integer i = fp == null ? null : it.getPropertyForFieldPath(fp);
            return names == null || i == null || i < 0 ? "?" : names.getNameByIndex(i);
        });
    }

    private static long l(Entity e, FieldPath fp) { if (fp == null) return 0; Object o = e.getPropertyForFieldPath(fp); return o == null ? 0 : ((Number) o).longValue(); }
    private static int i(Entity e, FieldPath fp) { if (fp == null) return 0; Object o = e.getPropertyForFieldPath(fp); return o == null ? 0 : ((Number) o).intValue(); }
    private static float f(Entity e, FieldPath fp) { if (fp == null) return 0; Object o = e.getPropertyForFieldPath(fp); return o == null ? 0 : ((Number) o).floatValue(); }

    private void pollItems(Hero h, float t, Entities es) {
        int iv = itemsVer[h.e.getIndex()];
        boolean hfresh = iv != h.readVer;
        h.readVer = iv;
        for (int s = 0; s < SLOTS; ++s) {
            FieldPath fp = h.items[s];
            if (fp == null) continue;
            Object o = hfresh ? (h.ho[s] = h.e.getPropertyForFieldPath(fp)) : h.ho[s];
            int pv = o == null || (Integer) o == NONE ? 0 : ver[(Integer) o & 0x3fff];
            if (!hfresh && h.pv[s] == pv) continue;  // (the same handle, its index unchanged: the same values as the last poll's)
            h.pv[s] = pv;
            int handle = o == null ? NONE : (Integer) o;
            Entity it = handle == NONE ? null : es.getByHandle(handle);
            int charges = 0; float cd = 0;
            FieldPath[] p = null;
            if (it != null) { p = fps(it); charges = i(it, p[0]); cd = f(it, p[1]); }
            else handle = NONE;
            if (it != null) {  // i2: the dispenser's sentries (secondary charges), a toggle's state;
                int c2 = i(it, p[5]); Object tgo = p[6] == null ? null : it.getPropertyForFieldPath(p[6]);  // a kind of its own, so the i lines are unchanged
                int tg = Boolean.TRUE.equals(tgo) ? 1 : 0;
                if (handle != h.h2[s] || c2 != h.c2[s] || tg != h.tg[s]) {
                    h.h2[s] = handle; h.c2[s] = c2; h.tg[s] = tg;
                    sb.append("{\"k\":\"i2\",\"t\":"); t3(t);
                    sb.append(",\"e\":").append(h.e.getIndex()).append(",\"s\":").append(s).append(",\"id\":").append(it.getIndex())
                      .append(",\"c2\":").append(c2).append(",\"tg\":").append(tg).append('}');
                    flushLine();
                }
            }
            if (it != null && p[7] != null) {  // bs: a bottle's stored rune (only CDOTA_Item_EmptyBottle has the field)
                int sr = i(it, p[7]);
                if (handle != h.hb[s] || sr != h.sr[s]) {
                    h.hb[s] = handle; h.sr[s] = sr;
                    sb.append("{\"k\":\"bs\",\"t\":"); t3(t);
                    sb.append(",\"e\":").append(h.e.getIndex()).append(",\"s\":").append(s).append(",\"id\":").append(it.getIndex())
                      .append(",\"sr\":").append(sr).append('}');
                    flushLine();
                }
            }
            float was = h.cd[s];
            h.cd[s] = cd;  // m_fCooldown counts down, so a line only when it starts or ends (seconds left at t: cd - (t - line's t))
            if (handle == h.handle[s] && charges == h.charges[s] && !(cd > was || (cd == 0 && was != 0))) continue;
            h.handle[s] = handle; h.charges[s] = charges;
            sb.append("{\"k\":\"i\",\"t\":"); t3(t);
            sb.append(",\"e\":").append(h.e.getIndex()).append(",\"s\":").append(s);
            if (it == null) sb.append(",\"n\":null}");
            else {
                sb.append(",\"n\":\"").append(name(it, p[4])).append("\",\"id\":").append(it.getIndex()).append(",\"c\":").append(charges)
                  .append(",\"cd\":"); t3(cd); sb.append(",\"cl\":"); t3(f(it, p[2])); sb.append(",\"pt\":"); t3(f(it, p[3])); sb.append('}');
            }
            flushLine();
        }
    }

    private void second(float t) {
        for (Hero h : heroList) {
            float mm = f(h.e, h.mm), hr = f(h.e, h.hr), mr = f(h.e, h.mr);
            if (mm == h.lastMm && hr == h.lastHr && mr == h.lastMr) continue;
            h.lastMm = mm; h.lastHr = hr; h.lastMr = mr;
            sb.append("{\"k\":\"r\",\"t\":"); t3(t); sb.append(",\"e\":").append(h.e.getIndex()).append(",\"mm\":"); t3(mm); sb.append(",\"hr\":"); t3(hr); sb.append(",\"mr\":"); t3(mr); sb.append('}');
            flushLine();
        }
        for (int k = 0; k < 2; ++k) {
            Entity d = k == 0 ? dataR : dataD;
            if (d == null) continue;
            for (int s = 0; s < 5; ++s) {
                FieldPath[] fp = goldFp[k * 5 + s];
                if (fp == null) continue;
                int[] last = goldLast[k * 5 + s];
                int a = i(d, fp[0]), b = i(d, fp[1]), c = i(d, fp[2]), e = i(d, fp[3]);
                if (a == last[0] && b == last[1] && c == last[2] && e == last[3]) continue;
                last[0] = a; last[1] = b; last[2] = c; last[3] = e;
                sb.append("{\"k\":\"g\",\"t\":"); t3(t); sb.append(",\"team\":").append(k + 2).append(",\"s\":").append(s).append(",\"rel\":").append(a).append(",\"unrel\":").append(b)
                  .append(",\"earned\":").append(c).append(",\"nw\":").append(e).append('}');
                flushLine();
            }
            FieldPath[] w = treeFp[k];
            boolean[] dirty = treeDirty[k];
            for (int j = 0; j < w.length; ++j) {
                if (!dirty[j]) continue;  // (its path unchanged since its last read: the same value)
                dirty[j] = false;
                long v = l(d, w[j]);  // a 64-bit word: intValue() would drop its upper 32 trees
                if (v == treeLast[k][j]) continue;
                treeLast[k][j] = v;
                sb.append("{\"k\":\"w\",\"t\":"); t3(t); sb.append(",\"team\":").append(k + 2).append(",\"i\":").append(j).append(",\"v\":").append(v).append('}');
                flushLine();
            }
        }
    }

    @OnTickEnd
    @UsesStringTable("EntityNames")
    public void onTickEnd(Context c, boolean synthetic) {
        ctx = c;
        Entities es = c.getProcessor(Entities.class);
        int tick = c.getTick();
        if (rules == null || heroList.size() < 10 && tick - lastHeroScan >= 30) { lastHeroScan = tick; scanHeroes(es, 0); }
        float t = now(c);
        if (Float.isNaN(t)) return;
        if (t > UNTIL) { stopped = true; throw new Stop(); }
        if (t < FROM) return;
        if (!runeSync) {  // the runes created before the clock was valid (0:00 runes can be created at tick 0): written now, once each
            runeSync = true;
            sb.append("{\"k\":\"uc\",\"t\":"); t3(t); sb.append(",\"gst\":"); t3(clock.start()); sb.append('}'); flushLine();
            es.stream().filter(e -> e.getDtClass().getDtName().equals("CDOTA_Item_Rune")).forEach(e -> runeLine(t, e, true));
        }
        if (fog != null) fog.tick(es, tick, t, this);
        if (tick - lastPoll < 3) return;
        lastPoll = tick;
        for (Hero h : heroList) pollItems(h, t, es);
        int sec = (int) Math.floor(t);
        if (sec != lastSecond) { lastSecond = sec; second(t); }
    }

    private void rune(Context c, Entity e, boolean on) {  // u lines
        if (!e.getDtClass().getDtName().equals("CDOTA_Item_Rune")) return;
        ctx = c;
        float t = now(c);
        if (Float.isNaN(t) || t < FROM || t > UNTIL) return;
        runeLine(t, e, on);
    }

    private void runeLine(float t, Entity e, boolean on) {
        if (on ? !runeOpen.add(e.getIndex()) : !runeOpen.remove(e.getIndex()) && !runeSync) return;  // (a delete before the sync: nothing written)
        sb.append("{\"k\":\"u\",\"t\":"); t3(t); sb.append(",\"ent\":").append(e.getIndex()).append(",\"a\":").append(on ? 1 : 0);
        if (on) {
            Object ty = e.getProperty("m_iRuneType");
            Integer cx = e.getProperty("CBodyComponent.m_cellX"), cy = e.getProperty("CBodyComponent.m_cellY");
            Integer cz = e.getProperty("CBodyComponent.m_cellZ");
            Float vx = e.getProperty("CBodyComponent.m_vecX"), vy = e.getProperty("CBodyComponent.m_vecY"), vz = e.getProperty("CBodyComponent.m_vecZ");
            sb.append(",\"ty\":").append(ty == null ? -1 : ((Number) ty).intValue());
            if (cx != null && cy != null && cz != null && vx != null && vy != null && vz != null)
                sb.append(",\"x\":").append(Math.round(cx * 128f + vx - 16384f)).append(",\"y\":").append(Math.round(cy * 128f + vy - 16384f))
                  .append(",\"z\":").append(Math.round(cz * 128f + vz - 16384f));
        }
        sb.append('}');
        flushLine();
    }

    @OnEntityCreated
    public void onCreated(Context c, Entity e) { ver[e.getIndex()]++; itemsVer[e.getIndex()]++; if (fog != null) fog.created(e); rune(c, e, true); }

    @OnEntityDeleted
    public void onDeleted(Context c, Entity e) { ver[e.getIndex()]++; itemsVer[e.getIndex()]++; if (fog != null) fog.deleted(e); rune(c, e, false); }

    @skadistats.clarity.processor.entities.OnEntityUpdated
    public void onUpdated(Context c, Entity e, FieldPath[] changed, int n) {
        int ix = e.getIndex();
        ver[ix]++;
        Hero h = heroAt[ix];
        if (h == null || h.e != e || h.vecTop < 0) itemsVer[ix]++;
        else for (int i = 0; i < n; ++i)
            if (!(changed[i] instanceof skadistats.clarity.model.s2.S2FieldPath p) || p.get(0) == h.vecTop) { itemsVer[ix]++; break; }
        for (int k = 0; k < 2; ++k)
            if (e == (k == 0 ? dataR : dataD) && treeIdx[k] != null)
                for (int i = 0; i < n; ++i) { Integer j = treeIdx[k].get(changed[i]); if (j != null) treeDirty[k][j] = true; }
        if (fog != null) fog.updated(e, changed, n);
    }

    void rvLine(float t, int team, String body) {  // a q line, for RuneFog
        sb.append("{\"k\":\"q\",\"t\":"); t3(t); sb.append(",\"tm\":").append(team).append(',').append(body).append('}');
        flushLine();
    }

    @OnModifierTableEntry
    public void onModifier(CDOTAModifierBuffTableEntry e) {
        if (ctx == null) return;
        int parent = e.getParent() & 0x3fff;
        boolean removed = e.getEntryType() == skadistats.clarity.wire.dota.common.proto.DOTAModifiers.DOTA_MODIFIER_ENTRY_TYPE.DOTA_MODIFIER_ENTRY_TYPE_REMOVED;
        String n = modName(parent, e.getIndex(), removed, e.getModifierClass());
        char u = 'h';
        if (!heroes.containsKey(parent)) {
            Entity p = ctx.getProcessor(Entities.class).getByIndex(parent);
            if (p == null) return;
            String cls = p.getDtClass().getDtName();
            if (cls.equals("CDOTA_BaseNPC_Tower")) u = 't';
            else if (cls.equals("CDOTA_BaseNPC_Creep_Lane") || cls.equals("CDOTA_BaseNPC_Creep_Siege")) {
                Integer cx = p.getProperty("CBodyComponent.m_cellX"), cy = p.getProperty("CBodyComponent.m_cellY");
                Float vx = p.getProperty("CBodyComponent.m_vecX"), vy = p.getProperty("CBodyComponent.m_vecY");
                if (cx == null || cy == null || vx == null || vy == null) return;
                float x = cx * 128f + vx - 16384f, y = cy * 128f + vy - 16384f;
                if (!(Math.abs(x - y) < 1800 && x + y > -9000 && x + y < 9000)) return;  // Lane.nearMid
                u = 'c';
            } else return;
        }
        float t = now(ctx);
        if (Float.isNaN(t) || t < FROM || t > UNTIL) return;
        sb.append("{\"k\":\"m\",\"t\":"); t3(t); sb.append(",\"e\":").append(parent).append(",\"u\":\"").append(u).append("\",\"a\":").append(removed ? 0 : 1)
          .append(",\"n\":\"").append(n).append("\",\"ix\":").append(e.getIndex());
        if (!removed) {
            sb.append(",\"d\":"); t3(e.getDuration()); sb.append(",\"ct\":"); t3(e.getCreationTime()); sb.append(",\"st\":").append(e.getStackCount())
              .append(",\"ca\":").append(e.getCaster() & 0x3fff).append(",\"ab\":").append(e.getAbility() & 0x3fff).append(",\"lv\":").append(e.getAbilityLevel());
        }
        sb.append('}');
        flushLine();
    }

    /** A modifier entry's name: an addition's from the ModifierNames table by its class, remembered under (parent,
     *  index); a removal's the remembered one (forgotten then), "?" when its addition was not seen. Called for every entry,
     *  before the unit and time filters, so that a removal written later finds its addition. */
    String modName(int parent, int index, boolean removed, int cls) {
        long key = ((long) parent << 32) | (index & 0xffffffffL);
        if (removed) {
            String n = modName.remove(key);
            return n == null ? "?" : n;
        }
        StringTable names = ctx == null ? null : ctx.getProcessor(StringTables.class).forName("ModifierNames");
        String n = names == null ? "?" : names.getNameByIndex(cls);
        modName.put(key, n);
        return n;
    }

    static void one(String dem) throws Exception {
        File tmp = new File(dem.substring(0, dem.length() - 4) + ".items.jsonl.tmp");
        File fin = new File(dem.substring(0, dem.length() - 4) + ".items.jsonl");
        Items p;
        try (BufferedWriter w = new BufferedWriter(new FileWriter(tmp), 1 << 16); MappedFileSource s = new MappedFileSource(dem)) {
            p = new Items(w);
            try {
                new SimpleRunner(s).runWith(p);
            } catch (Throwable e) {  // the Stop, thrown directly or wrapped by clarity's event dispatch; a truncated demo's EOF is fine only past UNTIL
                if (!p.stopped && !PARTIAL) throw e;
            }
            p.drain();
        }
        if (!p.stopped && !PARTIAL) throw new IOException("ended before " + UNTIL);
        if (!tmp.renameTo(fin)) throw new IOException("rename");
    }

    public static void main(String[] args) throws Exception {
        int threads = args.length > 0 ? Integer.parseInt(args[0]) : Runtime.getRuntime().availableProcessors();
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in));
        Thread[] ts = new Thread[threads];
        for (int k = 0; k < threads; ++k) {
            ts[k] = new Thread(() -> {
                while (true) {
                    String dem;
                    try { synchronized (in) { dem = in.readLine(); } } catch (IOException e) { return; }
                    if (dem == null) return;
                    long t0 = System.nanoTime();
                    try {
                        one(dem);
                        synchronized (System.out) { System.out.printf(Locale.ROOT, "ITEMS OK %s %.3f%n", dem, (System.nanoTime() - t0) / 1e9); System.out.flush(); }
                    } catch (Throwable e) {
                        synchronized (System.out) { System.out.println("ITEMS FAIL " + dem + " " + e); System.out.flush(); }
                    }
                }
            });
            ts[k].start();
        }
        for (Thread t : ts) t.join();
    }
}
