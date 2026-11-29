package dotaparse.replay;

import skadistats.clarity.model.DTClass;
import skadistats.clarity.model.Entity;
import skadistats.clarity.model.FieldPath;
import skadistats.clarity.model.StringTable;
import skadistats.clarity.processor.entities.Entities;
import skadistats.clarity.processor.entities.OnEntityCreated;
import skadistats.clarity.processor.entities.OnEntityDeleted;
import skadistats.clarity.processor.entities.OnEntityUpdated;
import skadistats.clarity.processor.entities.UsesEntities;
import skadistats.clarity.processor.reader.OnTickEnd;
import skadistats.clarity.processor.runner.Context;
import skadistats.clarity.processor.stringtables.StringTables;
import skadistats.clarity.processor.stringtables.UsesStringTable;

import java.io.BufferedWriter;
import java.io.IOException;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.IdentityHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/** A sidecar to Lane's file with every hero's abilities: DEMO.abil.jsonl, on Lane's clock (GameClock, t with 3 decimals),
 *  one JSON line per change, for -90 <= t <= UNTIL (GameClock.UNTIL: -Ddotaparse.until, default 360 s); the parse stops at the first tick
 *  past UNTIL. The slots are read every tick, because an ability phase can be cancelled within a few ticks. The fields
 *  cover what the bot scripting API shows of a visible enemy's ability (IsInAbilityPhase, level, mana cost,
 *  IsFullyCastable from cooldown and mana) and more. Line kinds:
 *    hero  a hero first seen: {"k":"hero","ent","class","team","pid"}
 *    ab    a slot of a hero's m_vecAbilities changed:
 *          {"k":"ab","t","e","s","ai","n","l","ph","mc","cl","cd","tg","au","hd","ac","ch","cr","cs"}: e hero ent, s slot,
 *          ai the ability's entity index (what Lane's o lines name as ab), n ability name, l level, ph in ability phase
 *          (1/0), mc mana cost, cl cooldown length, cd cooldown left (seconds), tg toggle, au autocast, hd hidden,
 *          ac activated, ch charges, cr charge restore time left, cs cast start time (server clock).
 *          cd counts down by itself, so a line is written only when another field changes or cd leaves its predicted
 *          countdown by more than 0.15 s (a new cooldown, a refresh, a reduction); a reader takes cd - (t - t_line),
 *          floored at 0. cr and cs are not watched: their values are those at the line's tick (cs changes together with
 *          ph, cr counts down between lines).
 *    gone  a slot emptied: {"k":"gone","t","e","s"}
 *
 *  ParseServe runs it together with Lane and Items. */
@UsesEntities
public class Abilities {
    private static final float UNTIL = GameClock.UNTIL, FROM = -90f;
    private static final int SLOTS = 35, NONE = 0xFFFFFF;
    static final class Stop extends RuntimeException { Stop() { super(null, null, false, false); } }

    private final StringBuilder sb = new StringBuilder(1 << 16);
    private final BufferedWriter out;
    private Entity rules;
    private final GameClock clock = new GameClock();
    private Context ctx;
    private StringTable entityNamesTable;
    private int lastHeroScan = -1000;
    boolean stopped;

    /** An ability class's field paths, looked up once. */
    private static final String[] FIELDS = {"m_iLevel", "m_bInAbilityPhase", "m_iManaCost", "m_flCooldownLength", "m_fCooldown",
        "m_bToggleState", "m_bAutoCastState", "m_bHidden", "m_bActivated", "m_nAbilityCurrentCharges",
        "m_fAbilityChargeRestoreTimeRemaining", "m_flCastStartTime", "m_pEntity.m_nameStringTableIndex"};
    private final Map<DTClass, FieldPath[]> fps = new IdentityHashMap<>();

    private static final class Slot {
        int handle = NONE; String name; int[] state = new int[9]; boolean hasState; float cd, cdAt;
        int readVer = -1; final int[] rv = new int[9]; float rcd, rcr, rcs;  // the ability's values at its last read, and its entity's version then
        Entity a; FieldPath[] f; int aVer = -1;  // the slot's ability entity as last looked up by its handle, and its index's version then
        boolean quiet;  // its last tick wrote nothing with cd 0 and none predicted: so every tick until its handle or entity changes
    }
    private static final class Hero {
        Entity e; int team; FieldPath[] slots = new FieldPath[SLOTS]; Slot[] last = new Slot[SLOTS];
        int readVer = -1; Object[] hv = new Object[SLOTS];  // its slots' handles at its last read
        int vecTop = -1;  // m_vecAbilities' top-level field index (its paths' first component; -1 unknown: every change counts)
    }

    /** Each entity index's version: bumped by its creation, deletion and every update. A property of an entity unchanged
     *  since its last read keeps that read's value, so it is not read (decoded) again every tick. */
    private final int[] ver = new int[1 << 14];

    /** Each entity index's m_vecAbilities version: bumped by its creation, deletion and, for a known hero, the updates that
     *  change a path under m_vecAbilities (any update of an entity that is not a known hero). A hero's slot handles are
     *  read again only when this version moved, not on every update of the hero (which is nearly every tick). */
    private final int[] slotVer = new int[1 << 14];
    private final Hero[] heroAt = new Hero[1 << 14];

    @OnEntityCreated
    public void onCreated(Context c, Entity e) { ver[e.getIndex()]++; slotVer[e.getIndex()]++; }

    @OnEntityDeleted
    public void onDeleted(Context c, Entity e) { ver[e.getIndex()]++; slotVer[e.getIndex()]++; }

    @OnEntityUpdated
    public void onUpdated(Context c, Entity e, FieldPath[] changed, int n) {
        if (e == rules) clock.dirty();
        int ix = e.getIndex();
        ver[ix]++;
        Hero h = heroAt[ix];
        if (h == null || h.e != e || h.vecTop < 0) { slotVer[ix]++; return; }
        for (int i = 0; i < n; ++i)
            if (!(changed[i] instanceof skadistats.clarity.model.s2.S2FieldPath p) || p.get(0) == h.vecTop) { slotVer[ix]++; return; }
    }
    private final Map<Integer, Hero> heroes = new HashMap<>();
    private final List<Hero> heroList = new ArrayList<>();

    Abilities(BufferedWriter out) { this.out = out; }

    private void flushLine() {
        sb.append('\n');
        if (sb.length() > 1 << 15) drain();
    }
    void drain() {  // package: ParseServe
        try { out.append(sb); } catch (IOException e) { throw new java.io.UncheckedIOException(e); }
        sb.setLength(0);
    }

    private float now(Context c) { return clock.now(c.getTick()); }

    private void t3(float t) {
        long v = Math.round(Math.abs((double) t) * 1000);
        if (t < 0) sb.append('-');
        sb.append(v / 1000).append('.');
        long f = v % 1000;
        if (f < 100) sb.append('0');
        if (f < 10) sb.append('0');
        sb.append(f);
    }

    private void scanHeroes(Entities es) {
        es.stream().forEach(e -> {
            String cls = e.getDtClass().getDtName();
            if (rules == null && cls.equals("CDOTAGamerulesProxy")) {
                rules = e; clock.rules(e);
            } else if (cls.startsWith("CDOTA_Unit_Hero_") && !heroes.containsKey(e.getIndex())) {
                if (!GameClock.hero(e)) return;  // an illusion, or Beastmaster's boar (a hero class)
                Hero h = new Hero();
                h.e = e; h.team = e.getProperty("m_iTeamNum");
                for (int k = 0; k < SLOTS; ++k) h.slots[k] = e.getFieldPathForName(String.format(Locale.ROOT, "m_vecAbilities.%04d", k));
                int top = -2;  // the slots' common first path component (-1: none or not all S2 paths alike)
                for (FieldPath fp : h.slots) {
                    if (fp == null) continue;
                    int q = fp instanceof skadistats.clarity.model.s2.S2FieldPath p ? p.get(0) : -1;
                    top = top == -2 || top == q ? q : -1;
                }
                h.vecTop = top < 0 ? -1 : top;
                heroes.put(e.getIndex(), h); heroList.add(h); heroAt[e.getIndex()] = h;
                sb.append("{\"k\":\"hero\",\"ent\":").append(e.getIndex()).append(",\"class\":\"").append(cls).append("\",\"team\":").append(h.team)
                  .append(",\"pid\":").append((int) e.getProperty("m_iPlayerID")).append('}');
                flushLine();
            }
        });
    }

    private Object get(Entity a, FieldPath[] f, int i) { return f[i] == null ? null : a.getPropertyForFieldPath(f[i]); }
    private static int i0(Object o) { return o instanceof Number n ? n.intValue() : 0; }
    private static float f0(Object o) { return o instanceof Number n ? n.floatValue() : 0f; }
    private static int b0(Object o) { return Boolean.TRUE.equals(o) ? 1 : 0; }

    private String name(Entity a, FieldPath[] f) {
        if (entityNamesTable == null && ctx != null) entityNamesTable = ctx.getProcessor(StringTables.class).forName("EntityNames");
        int i = i0(get(a, f, 12));
        return entityNamesTable == null || i < 0 ? "?" : entityNamesTable.getNameByIndex(i);
    }

    @OnTickEnd
    @UsesStringTable("EntityNames")
    public void onTickEnd(Context c, boolean synthetic) {
        ctx = c;
        Entities es = c.getProcessor(Entities.class);
        int tick = c.getTick();
        if (rules == null || heroList.size() < 10 && tick - lastHeroScan >= 30) { lastHeroScan = tick; scanHeroes(es); }
        float t = now(c);
        if (Float.isNaN(t)) return;
        if (t > UNTIL) { stopped = true; throw new Stop(); }
        if (t < FROM) return;
        for (Hero h : heroList) {
            int hver = slotVer[h.e.getIndex()];
            boolean hfresh = hver != h.readVer;
            h.readVer = hver;
            for (int k = 0; k < SLOTS; ++k) {
                if (h.slots[k] == null) continue;
                Object hv = hfresh ? (h.hv[k] = h.e.getPropertyForFieldPath(h.slots[k])) : h.hv[k];
                int handle = hv instanceof Integer x ? x : NONE;
                Slot s = h.last[k];
                if (s != null && s.quiet && handle == s.handle && s.a != null && s.readVer == ver[handle & 0x3fff]) continue;  // quiet slot, same handle, entity unchanged: nothing to write
                Entity a = handle == NONE || handle <= 0 ? null : es.getByHandle(handle);
                if (a == null) {
                    if (s != null && s.handle != NONE) {
                        sb.append("{\"k\":\"gone\",\"t\":"); t3(t); sb.append(",\"e\":").append(h.e.getIndex()).append(",\"s\":").append(k).append('}');
                        flushLine();
                        s.handle = NONE;
                    }
                    if (s != null) s.quiet = false;
                    continue;
                }
                if (s == null) { s = new Slot(); h.last[k] = s; }
                FieldPath[] f;
                if (a == s.a && s.aVer == ver[a.getIndex()]) f = s.f;  // (the same entity, unchanged: its class's paths as last time)
                else {
                    f = fps.computeIfAbsent(a.getDtClass(), d -> {
                        FieldPath[] x = new FieldPath[FIELDS.length];
                        for (int i = 0; i < FIELDS.length; ++i) x[i] = a.getFieldPathForName(FIELDS[i]);
                        return x;
                    });
                    s.a = a; s.f = f; s.aVer = ver[a.getIndex()];
                }
                if (handle != s.handle) { s.handle = handle; s.name = name(a, f); s.hasState = false; s.readVer = -1; }
                int aver = ver[a.getIndex()];
                if (aver != s.readVer) {
                    s.readVer = aver;
                    int[] rv = s.rv;
                    rv[0] = i0(get(a, f, 0)); rv[1] = b0(get(a, f, 1)); rv[2] = i0(get(a, f, 2)); rv[3] = Float.floatToIntBits(f0(get(a, f, 3)));
                    rv[4] = b0(get(a, f, 5)); rv[5] = b0(get(a, f, 6)); rv[6] = b0(get(a, f, 7)); rv[7] = b0(get(a, f, 8)); rv[8] = i0(get(a, f, 9));
                    s.rcd = f0(get(a, f, 4)); s.rcr = f0(get(a, f, 10)); s.rcs = f0(get(a, f, 11));
                }
                int[] v = s.rv;
                float cd = s.rcd;
                float predicted = Math.max(0f, s.cd - (t - s.cdAt));
                boolean cdJump = Math.abs(cd - predicted) > 0.15f;
                if (!cdJump && s.hasState && java.util.Arrays.equals(v, s.state)) { s.quiet = cd == 0f && predicted == 0f; continue; }
                s.quiet = false;
                System.arraycopy(v, 0, s.state, 0, 9); s.hasState = true; s.cd = cd; s.cdAt = t;
                sb.append("{\"k\":\"ab\",\"t\":"); t3(t);
                sb.append(",\"e\":").append(h.e.getIndex()).append(",\"s\":").append(k).append(",\"ai\":").append(handle & 0x3fff).append(",\"n\":\"").append(s.name).append('"')
                  .append(",\"l\":").append(v[0]).append(",\"ph\":").append(v[1]).append(",\"mc\":").append(v[2]).append(",\"cl\":").append(Float.intBitsToFloat(v[3]))
                  .append(",\"cd\":"); t3(cd);
                sb.append(",\"tg\":").append(v[4]).append(",\"au\":").append(v[5]).append(",\"hd\":").append(v[6]).append(",\"ac\":").append(v[7])
                  .append(",\"ch\":").append(v[8]).append(",\"cr\":"); t3(Math.max(-1f, s.rcr));
                sb.append(",\"cs\":"); t3(s.rcs);
                sb.append('}');
                flushLine();
            }
        }
    }

}
