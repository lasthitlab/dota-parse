package dotaparse.replay;

import skadistats.clarity.model.CombatLogEntry;
import skadistats.clarity.model.Entity;
import skadistats.clarity.model.Vector;
import skadistats.clarity.processor.entities.Entities;
import skadistats.clarity.processor.entities.OnEntityCreated;
import skadistats.clarity.processor.entities.OnEntityDeleted;
import skadistats.clarity.processor.entities.OnEntityUpdated;
import skadistats.clarity.processor.entities.UsesEntities;
import skadistats.clarity.processor.gameevents.OnCombatLogEntry;
import skadistats.clarity.processor.reader.OnMessage;
import skadistats.clarity.processor.reader.OnTickEnd;
import skadistats.clarity.processor.runner.Context;
import skadistats.clarity.processor.stringtables.StringTables;
import skadistats.clarity.processor.stringtables.UsesStringTable;
import skadistats.clarity.wire.dota.common.proto.DOTACombatLog.DOTA_COMBATLOG_TYPES;
import skadistats.clarity.wire.dota.common.proto.DOTAUserMessages.CDOTAUserMsg_OverheadEvent;
import skadistats.clarity.wire.dota.common.proto.DOTAUserMessages.CDOTAUserMsg_SpectatorPlayerUnitOrders;
import skadistats.clarity.wire.dota.common.proto.DOTAUserMessages.CDOTAUserMsg_TE_DotaBloodImpact;
import skadistats.clarity.wire.dota.common.proto.DOTAUserMessages.CDOTAUserMsg_TE_Projectile;
import skadistats.clarity.wire.dota.common.proto.DOTAUserMessages.CDOTAUserMsg_TE_UnitAnimation;

import java.io.BufferedWriter;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.util.Locale;

/**
 * The laning phase of a replay as JSON lines (OUT.jsonl, read by dotaparse.lane): unit states every 0.1 s plus the events
 * that a replay networks, in world coordinates, with t the game time from the horn (GameClock: creeps leave at t = 0,
 * pauses taken out, written with 3 decimals). Lines are written for -90 <= t <= UNTIL; the first tick past UNTIL ends the
 * parse, so a replay truncated after that point still parses completely.
 *
 *   ParseServe runs it together with Items and Abilities; UNTIL is GameClock.UNTIL (-Ddotaparse.until, default 360).
 *
 * The bot scripting API asks the game directly for things a replay only shows indirectly; each line kind below notes what
 * stands in for such a query. Every line is an object {"k":KIND,"t":T,...}:
 *
 *   hero  {"k":"hero","ent","class","team","player"}: one per hero, written with the first frame that has heroes.
 *   f   a frame, every 3 ticks (0.1 s), none while the game is paused:
 *       {"k":"f","t","h":[HERO,..],"c":[CREEP,..],"tw":[TOWER,..],"vis":{"2":[ENT,..],"3":[ENT,..]}}
 *       HERO  [ent, x, y, hp, max hp, mana, level, alive (1/0), activity, yaw, last attack time]: every hero
 *       CREEP [ent, team, kind, x, y, hp, max hp, activity, yaw, last attack time]: the living lane creeps near the mid
 *             lane (within 1800 of the diagonal through the two tier 1 towers, between the high grounds). kind is "m",
 *             "r" or "s" (melee, ranged, siege), from the class and the attack capability, because the creep's unit name
 *             is not networked (m_iUnitNameStringTableIndex does not index EntityNames).
 *       TOWER [ent, team, x, y, hp, attack target ent (-1 none)]: the living towers
 *       A last attack time (m_flLastAttackTime) is on the server's clock: t plus a constant for the replay, which is not
 *       m_flGameStartTime (it can be measured from the units' attack times minus t at the moments they change). No unit's
 *       attack target (GetAttackTarget) is networked except a tower's; for heroes and creeps it is inferred from the
 *       p, a, b and d lines below.
 *       vis: each team's visibility of those units as the game has it (CDOTA_DataRadiant / CDOTA_DataDire
 *       m_bNPCVisibleState: 256 words of 64 bits, one bit per entity index); the entities a team sees are listed. It
 *       agreed with the bot scripting API's visibility about 98% of the time on a recorded game where both were available.
 *   v   with each frame, what gives vision near mid (a replay is recorded from the spectator's view, so no unit's
 *       visibility to a team is networked):
 *       {"k":"v","t","tod":TOD,"u":[[ent, team, x, y, z, day range, night range, kind],..],"tv":[[x, y, radius, type,
 *       obstructed],..]}
 *       tod is the time of day in [0, 1) (m_iNetTimeOfDay / 65536; day from 0.25 to 0.75), 4 decimals. u lists every
 *       living unit of team 2 or 3 with a vision range and a body within |x - y| < 4000 and |x + y| < 7000 (heroes,
 *       creeps, towers, wards, couriers, summons); kind is 1 for an observer ward, 2 for a sentry ward, else 0; z is the
 *       ground height, to tell high ground from low. tv lists the valid fog-of-war temp viewers in the same box
 *       (CDOTAFogOfWarTempViewers m_TempViewerInfo, which carries no team), placed at grid * 64 - 9412 (fitted to the
 *       units they appear at, to within a cell); obstructed is 1/0.
 *   wv  after a v line that lists wards: each team's visibility of those wards (whether an enemy ward is seen),
 *       {"k":"wv","t","2":[ENT,..],"3":[ENT,..]}, from the same m_bNPCVisibleState bits.
 *   s   a hero's or lane creep's attack stats, when they change (written before the frame they appear in):
 *       {"k":"s","t","ent","v":[damage min, damage max, damage bonus, attack range, base attack time, base armor,
 *       agility]}. Damage min/max (m_iDamageMin/Max) include the base and the primary attribute; the bonus
 *       (m_iDamageBonus) is from items; base armor is m_flPhysicalArmorValue; agility is the hero's total (0 for a
 *       creep). Not networked: attack speed (an attack's playback rate in its a line stands in), total armor, attack
 *       point and projectile speed (from the unit's KeyValues).
 *   p   a projectile launched (TE_Projectile): {"k":"p","t","src","tgt","atk","ab"}: source ent, target ent, whether it is
 *       an attack, ability ent. For a ranged unit this gives its attack target at the moment it releases.
 *   a   an animation started (TE_UnitAnimation): {"k":"a","t","e","act","rate","cp"}: ent, activity, playback rate, cast
 *       point. Gives the start of an attack.
 *   b   a blood impact (TE_DotaBloodImpact): {"k":"b","t","e","nx","ny"}: the ent hit and the direction the hit came
 *       from. Gives a melee hit's target and side.
 *   ov  an overhead alert (OverheadEvent): {"k":"ov","t","ty","v","src","tgt","tpl"}: message type, value, source player
 *       ent, target ent, target player ent. For OUTGOING_DAMAGE (type 18), src is the attacker's controlling player and
 *       tgt the victim.
 *   o   a player's order (SpectatorPlayerUnitOrders): {"k":"o","t","pl","type","units","tgt","pos","ab","q"}: player ent,
 *       order type, units, target ent, position [x, y] or null, ability, queued. This is what the human asked for, not
 *       what the unit did.
 *   d   a combat log entry of type DAMAGE, DEATH, ABILITY, ITEM, HEAL, MODIFIER_ADD, GOLD or XP:
 *       {"k":"d","t","type","att","tgt","inf","v","hp","at","tt"}: type, attacker, target and inflictor names (not ents),
 *       value, target health after, attacker team, target team. A hit is matched to its target ent by name and health
 *       after.
 *   k   a lane creep's death (the combat log's DEATH) with its ent:
 *       {"k":"k","t","tick","ent","cls","team","killer","kteam","kent","inf","src","x","y","dt","tie"}: the log's tick,
 *       victim ent, victim name (the log's) and team, killer (attacker) name and team, the src hero's ent (kent; -1 if
 *       src is not a hero), inflictor (dota_unknown for a right-click), src (the damage source: the hero controlling a summon, an
 *       eidolon's Enigma), the victim's x, y. The ent is chosen among the lane creeps of that team and kind (m, r, s)
 *       whose m_lifeState left 0 no more than 2 ticks before the log's tick, or after it, and not claimed by an earlier
 *       DEATH: the nearest in tick (dt = the tick difference). tie counts the candidates that were equally near; on a tie
 *       (about 1% of deaths) the one nearest the kent hero wins, else the lowest ent (the log's own location is 0 for
 *       creeps). If no creep is found within 1 s: ent -1, x and y NaN, dt -1.
 *   lh  a hero's last hits and denies as the game counts them, when they change:
 *       {"k":"lh","t","tick","ent","name","team","slot","lh","dn"} (CDOTA_DataRadiant/Dire
 *       m_vecDataTeam.SLOT.m_iLastHitCount and m_iDenyCount, SLOT being PlayerResource's m_iTeamSlot). The last line in a
 *       span gives the span's count. Neutrals, wards and summons killed are included, so the k lines can be checked
 *       against it but do not add up to it.
 *
 * Positions are cell * 128 + offset - 16384 (Source 2's body component, CBodyComponent.m_cellX / m_vecX).
 */
@UsesEntities
@UsesStringTable("EntityNames")
public class Lane {
    private final BufferedWriter out;
    private final float until;
    private final GameClock clock = new GameClock();
    private boolean metaDone;
    private int lastFrameTick = -100;
    private float lastFrameT = -Float.MAX_VALUE;
    /** Set at the first tick past until: a replay truncated after that point (e.g. a partial download) is complete. */
    boolean done;
    private final java.util.Map<Integer, String> lastStats = new java.util.HashMap<>();

    Lane(BufferedWriter out) { this.out = out; this.until = GameClock.UNTIL; }

    /** Each class's field paths by name, looked up once per class, because by-name lookups otherwise dominate the parse
     *  time. The cache belongs to this Lane (one per demo, since each demo's classes are new objects). The last class's
     *  table is kept at hand, because a frame reads several properties of one entity in a row. */
    private final java.util.IdentityHashMap<skadistats.clarity.model.DTClass, java.util.HashMap<String, Object>> fpMap = new java.util.IdentityHashMap<>();
    private skadistats.clarity.model.DTClass lastCls;
    private java.util.HashMap<String, Object> lastMap;
    private static final Object NONE = new Object();
    private final java.util.IdentityHashMap<skadistats.clarity.model.DTClass, Boolean> wantedMap = new java.util.IdentityHashMap<>();

    private skadistats.clarity.model.FieldPath fp(Entity e, String name) {
        skadistats.clarity.model.DTClass cls = e.getDtClass();
        java.util.HashMap<String, Object> m;
        if (cls == lastCls) m = lastMap;
        else { m = fpMap.computeIfAbsent(cls, k -> new java.util.HashMap<>()); lastCls = cls; lastMap = m; }
        Object f = m.get(name);
        if (f == null) {
            skadistats.clarity.model.FieldPath x = e.getFieldPathForName(name);  // fixed-layout fields: the same path for every entity of the class
            f = x == null ? NONE : x;
            m.put(name, f);
        }
        return f == NONE ? null : (skadistats.clarity.model.FieldPath) f;
    }

    private boolean has(Entity e, String name) { return fp(e, name) != null; }

    @SuppressWarnings("unchecked")
    private <T> T get(Entity e, String name) {
        skadistats.clarity.model.FieldPath f = fp(e, name);
        return f == null ? null : (T) e.getPropertyForFieldPath(f);
    }

    // the field names read on hot paths, by index: a class's paths are kept in an array, so a read needs no by-name lookup
    private static final String[] FN = new String[30 + 256 + 4 * 24 + 1];
    private static final int F_B_M_ANGROTATION = 0;
    private static final int F_B_M_CELLX = 1;
    private static final int F_B_M_CELLY = 2;
    private static final int F_B_M_CELLZ = 3;
    private static final int F_B_M_VECX = 4;
    private static final int F_B_M_VECY = 5;
    private static final int F_B_M_VECZ = 6;
    private static final int F_M_NETWORKACTIVITY = 7;
    private static final int F_M_FLAGILITYTOTAL = 8;
    private static final int F_M_FLBASEATTACKTIME = 9;
    private static final int F_M_FLLASTATTACKTIME = 10;
    private static final int F_M_FLMANA = 11;
    private static final int F_M_FLPHYSICALARMORVALUE = 12;
    private static final int F_M_HREPLICATINGOTHERHEROMODEL = 13;
    private static final int F_M_HTOWERATTACKTARGET = 14;
    private static final int F_M_IATTACKCAPABILITIES = 15;
    private static final int F_M_IATTACKRANGE = 16;
    private static final int F_M_ICURRENTLEVEL = 17;
    private static final int F_M_IDAMAGEBONUS = 18;
    private static final int F_M_IDAMAGEMAX = 19;
    private static final int F_M_IDAMAGEMIN = 20;
    private static final int F_M_IDAYTIMEVISIONRANGE = 21;
    private static final int F_M_IHEALTH = 22;
    private static final int F_M_IMAXHEALTH = 23;
    private static final int F_M_INIGHTTIMEVISIONRANGE = 24;
    private static final int F_M_IPLAYERID = 25;
    private static final int F_M_ITEAMNUM = 26;
    private static final int F_M_IUNITTYPE = 27;
    private static final int F_M_LIFESTATE = 28;
    private static final int F_E_M_NAMESTRINGTABLEINDEX = 29;
    private static final int F_VIS0 = 30, F_SEL0 = F_VIS0 + 256, F_TSLOT0 = F_SEL0 + 24, F_LH0 = F_TSLOT0 + 24, F_DN0 = F_LH0 + 24, F_TOD = F_DN0 + 24;  // (counters: PTD[p] + m_hSelectedHero / m_iTeamSlot, DTS[s] + m_iLastHitCount / m_iDenyCount)
    static { String[] b = {"CBodyComponent.m_angRotation", "CBodyComponent.m_cellX", "CBodyComponent.m_cellY", "CBodyComponent.m_cellZ", "CBodyComponent.m_vecX", "CBodyComponent.m_vecY", "CBodyComponent.m_vecZ", "m_NetworkActivity", "m_flAgilityTotal", "m_flBaseAttackTime", "m_flLastAttackTime", "m_flMana", "m_flPhysicalArmorValue", "m_hReplicatingOtherHeroModel", "m_hTowerAttackTarget", "m_iAttackCapabilities", "m_iAttackRange", "m_iCurrentLevel", "m_iDamageBonus", "m_iDamageMax", "m_iDamageMin", "m_iDayTimeVisionRange", "m_iHealth", "m_iMaxHealth", "m_iNightTimeVisionRange", "m_iPlayerID", "m_iTeamNum", "m_iUnitType", "m_lifeState", "m_pEntity.m_nameStringTableIndex"}; System.arraycopy(b, 0, FN, 0, b.length); for (int i = 0; i < 256; ++i) FN[F_VIS0 + i] = String.format(Locale.ROOT, "m_bNPCVisibleState.%04d", i);
        for (int i = 0; i < 24; ++i) { String q = String.format(Locale.ROOT, "m_vecPlayerTeamData.%04d.", i), r = String.format(Locale.ROOT, "m_vecDataTeam.%04d.", i);
            FN[F_SEL0 + i] = q + "m_hSelectedHero"; FN[F_TSLOT0 + i] = q + "m_iTeamSlot"; FN[F_LH0 + i] = r + "m_iLastHitCount"; FN[F_DN0 + i] = r + "m_iDenyCount"; }
        FN[F_TOD] = "m_pGameRules.m_iNetTimeOfDay"; }
    private final java.util.IdentityHashMap<skadistats.clarity.model.DTClass, Object[]> fpArr = new java.util.IdentityHashMap<>();
    private skadistats.clarity.model.DTClass lastArrCls;
    private Object[] lastArr;

    /** fp(e, FN[k]): the class's path of field k, looked up by name once (NONE: the class has none). */
    private skadistats.clarity.model.FieldPath fp(Entity e, int k) {
        skadistats.clarity.model.DTClass cls = e.getDtClass();
        Object[] a;
        if (cls == lastArrCls) a = lastArr;
        else { a = fpArr.computeIfAbsent(cls, q -> new Object[FN.length]); lastArrCls = cls; lastArr = a; }
        Object f = a[k];
        if (f == null) {
            skadistats.clarity.model.FieldPath x = e.getFieldPathForName(FN[k]);
            f = a[k] = x == null ? NONE : x;
        }
        return f == NONE ? null : (skadistats.clarity.model.FieldPath) f;
    }

    private boolean has(Entity e, int k) { return fp(e, k) != null; }

    @SuppressWarnings("unchecked")
    private <T> T get(Entity e, int k) {
        skadistats.clarity.model.FieldPath f = fp(e, k);
        return f == null ? null : (T) e.getPropertyForFieldPath(f);
    }

    private <T> T prop(Entity e, int k, T otherwise) {
        skadistats.clarity.model.FieldPath f = fp(e, k);
        if (f == null) return otherwise;
        @SuppressWarnings("unchecked") T v = (T) e.getPropertyForFieldPath(f);
        return v;
    }

    private int num(Entity e, int k, int otherwise) { Object v = prop(e, k, otherwise); return v == null ? otherwise : ((Number) v).intValue(); }

    private static final String[] VIS = new String[256], PTD = new String[24], DTS = new String[24];  // (names formatted once)
    static { for (int i = 0; i < 24; ++i) { PTD[i] = String.format(Locale.ROOT, "m_vecPlayerTeamData.%04d.", i); DTS[i] = String.format(Locale.ROOT, "m_vecDataTeam.%04d.", i); } }
    static { for (int i = 0; i < 256; ++i) VIS[i] = String.format(Locale.ROOT, "m_bNPCVisibleState.%04d", i); }

    private void line(String s) {
        try { out.write(s); out.write('\n'); } catch (IOException e) { throw new UncheckedIOException(e); }
    }

    private void line(StringBuilder sb) {
        try { out.append(sb); out.write('\n'); } catch (IOException e) { throw new UncheckedIOException(e); }
    }

    private final StringBuilder statsSb = new StringBuilder(64);
    private final StringBuilder pieceSb = new StringBuilder(128);
    private final StringBuilder hSb = new StringBuilder(1024), cSb = new StringBuilder(2048), twSb = new StringBuilder(512), vSb = new StringBuilder(2048);
    private final StringBuilder tvSb = new StringBuilder(256), visSb = new StringBuilder(512), wvSb = new StringBuilder(128), seenSb = new StringBuilder(256), lineSb = new StringBuilder(4096);
    private int[] entsBuf = new int[256], wardsBuf = new int[32];

    private void stats(Entity e, float t, boolean hero) {
        int ix = e.getIndex();
        if (!statsDirty[ix]) return;
        statsDirty[ix] = false;
        int a0 = prop(e, F_M_IDAMAGEMIN, 0), a1 = prop(e, F_M_IDAMAGEMAX, 0), a2 = prop(e, F_M_IDAMAGEBONUS, 0), a3 = prop(e, F_M_IATTACKRANGE, 0);
        float b0 = prop(e, F_M_FLBASEATTACKTIME, 0f), b1 = prop(e, F_M_FLPHYSICALARMORVALUE, 0f), b2 = hero ? (float) prop(e, F_M_FLAGILITYTOTAL, 0f) : 0f;
        int r4 = Float.floatToRawIntBits(b0), r5 = Float.floatToRawIntBits(b1), r6 = Float.floatToRawIntBits(b2);
        int[] prev = lastRaw[ix];
        if (prev != null && prev[0] == a0 && prev[1] == a1 && prev[2] == a2 && prev[3] == a3 && prev[4] == r4 && prev[5] == r5 && prev[6] == r6 && lastStats.containsKey(ix)) return;
        if (prev == null) prev = lastRaw[ix] = new int[7];
        prev[0] = a0; prev[1] = a1; prev[2] = a2; prev[3] = a3; prev[4] = r4; prev[5] = r5; prev[6] = r6;
        StringBuilder sb = statsSb; sb.setLength(0);
        sb.append(a0).append(',').append(a1).append(',').append(a2).append(',').append(a3).append(',');
        Fmt.append(sb, b0, 2).append(','); Fmt.append(sb, b1, 2).append(','); Fmt.append(sb, b2, 1);
        String v = sb.toString();
        if (v.equals(lastStats.put(ix, v))) return;
        lineSb.setLength(0);
        lineSb.append("{\"k\":\"s\",\"t\":").append(t3(t)).append(",\"ent\":").append(ix).append(",\"v\":[").append(v).append("]}");
        line(lineSb);
    }

    /** stats' last raw values by entity index (int, float bits). */
    private final int[][] lastRaw = new int[1 << 14][];

    private static String f(float v) { return Fmt.str(v, 1); }  // String.format(Locale.ROOT, "%.1f", v)

    /** String.format(Locale.ROOT, "%.3f", t), the last t's kept (every line of a tick has the same t). */
    private float t3Last = Float.NaN; private String t3Str;
    private String t3(float t) {
        if (Float.floatToRawIntBits(t) != Float.floatToRawIntBits(t3Last) || t3Str == null) { t3Last = t; t3Str = Fmt.str(t, 3); }
        return t3Str;
    }

    private float coord(Entity e, char axis) {
        Integer cell = get(e, axis == 'X' ? F_B_M_CELLX : axis == 'Y' ? F_B_M_CELLY : F_B_M_CELLZ);
        Float vec = get(e, axis == 'X' ? F_B_M_VECX : axis == 'Y' ? F_B_M_VECY : F_B_M_VECZ);
        return cell * 128f + vec - 16384f;
    }

    private <T> T prop(Entity e, String name, T otherwise) {
        skadistats.clarity.model.FieldPath f = fp(e, name);
        if (f == null) return otherwise;
        @SuppressWarnings("unchecked") T v = (T) e.getPropertyForFieldPath(f);
        return v;
    }

    private float yaw(Entity e) {
        Vector v = prop(e, F_B_M_ANGROTATION, null);
        return v == null ? 0f : v.getElement(1);
    }

    /** Game time from the horn, pauses taken out (GameClock); NaN before the game rules exist. */
    private float now(Context ctx) { return clock.now(ctx.getTick()); }

    private boolean live(float t) { return !Float.isNaN(t) && t >= -90 && t <= until; }

    private static int ent(int handle) { return handle == 0xFFFFFF ? -1 : handle & 0x3FFF; }

    /** Per-class cached metadata: kind, vision flags, and S2LongFieldPath ids for fast dirty checks in onUpdated. */
    private static final class ClsInfo {
        byte kind;  // 0 other, 1 hero, 2 creep_lane, 3 creep_siege, 4 tower, 5 obs_ward, 6 sentry_ward
        boolean hasVis, wanted;
        long[] statIds;  // null if any stats field is not S2LongFieldPath
        long cxId = -1L, cyId = -1L;  // -1L if not S2LongFieldPath
    }
    private final java.util.IdentityHashMap<skadistats.clarity.model.DTClass, ClsInfo> clsInfoMap = new java.util.IdentityHashMap<>();
    private final ClsInfo[] clsInfoAt = new ClsInfo[1 << 14];
    private final boolean[] statsDirty = new boolean[1 << 14], farAt = new boolean[1 << 14];
    private final char[] creepKindAt = new char[1 << 14];
    private static final int[] STAT_FIELDS = {F_M_IDAMAGEMIN, F_M_IDAMAGEMAX, F_M_IDAMAGEBONUS, F_M_IATTACKRANGE, F_M_FLBASEATTACKTIME, F_M_FLPHYSICALARMORVALUE, F_M_FLAGILITYTOTAL};

    private ClsInfo clsInfo(Entity e) {
        return clsInfoMap.computeIfAbsent(e.getDtClass(), k -> {
            ClsInfo ci = new ClsInfo();
            String n = k.getDtName();
            if (n.startsWith("CDOTA_Unit_Hero_")) ci.kind = 1;
            else if (n.equals("CDOTA_BaseNPC_Creep_Lane")) ci.kind = 2;
            else if (n.equals("CDOTA_BaseNPC_Creep_Siege")) ci.kind = 3;
            else if (n.equals("CDOTA_BaseNPC_Tower")) ci.kind = 4;
            else if (n.equals("CDOTA_NPC_Observer_Ward")) ci.kind = 5;
            else if (n.equals("CDOTA_NPC_Observer_Ward_TrueSight")) ci.kind = 6;
            ci.hasVis = has(e, F_M_IDAYTIMEVISIONRANGE) && has(e, F_B_M_CELLX);
            ci.wanted = ci.hasVis || (ci.kind >= 1 && ci.kind <= 4);
            if (ci.kind >= 1 && ci.kind <= 3) {
                long[] tmp = new long[STAT_FIELDS.length];
                int cnt = 0; boolean ok = true;
                for (int sf : STAT_FIELDS) {
                    skadistats.clarity.model.FieldPath f = fp(e, sf);
                    if (f == null) continue;
                    if (f instanceof skadistats.clarity.model.s2.S2LongFieldPath lf) tmp[cnt++] = lf.id();
                    else { ok = false; break; }
                }
                if (ok) ci.statIds = java.util.Arrays.copyOf(tmp, cnt);
            }
            if (ci.hasVis || ci.kind == 2 || ci.kind == 3) {
                skadistats.clarity.model.FieldPath fx = fp(e, F_B_M_CELLX), fy = fp(e, F_B_M_CELLY);
                if (fx instanceof skadistats.clarity.model.s2.S2LongFieldPath lx && fy instanceof skadistats.clarity.model.s2.S2LongFieldPath ly) {
                    ci.cxId = lx.id(); ci.cyId = ly.id();
                }
            }
            return ci;
        });
    }

    /** A class with vision, or a hero, lane creep or tower: Lane's frame rows (abilities, items, wearables: most entities, not). */
    private boolean wanted(Entity e) { return clsInfo(e).wanted; }

    /** The wanted entities' indices, and each singleton class's indices (the game rules, the temp viewers, the teams' data),
     *  kept up to date by the entity events, so a frame does not walk every entity (thousands) or search them by name. */
    private final java.util.BitSet wantedIdx = new java.util.BitSet(1 << 14);  // iterated in index order, as entities.stream() is
    private final java.util.Map<String, java.util.TreeSet<Integer>> singleIdx = new java.util.HashMap<>();
    private static final java.util.Set<String> SINGLE = java.util.Set.of("CDOTAGamerulesProxy", "CDOTAFogOfWarTempViewers", "CDOTA_DataRadiant", "CDOTA_DataDire", "CDOTA_PlayerResource");

    @OnEntityCreated
    public void onCreated(Context ctx, Entity e) {
        int ix = e.getIndex();
        ver[ix]++; died[ix] = -1; statsDirty[ix] = true; farAt[ix] = false; creepKindAt[ix] = 0;
        ClsInfo ci = clsInfo(e);
        clsInfoAt[ix] = ci;
        creepAt[ix] = ci.kind == 2 || ci.kind == 3;
        wantedClsAt[ix] = e.getDtClass(); wantedAt[ix] = ci.wanted;
        if (ci.wanted) wantedIdx.set(ix);
        String n = e.getDtClass().getDtName();
        if (SINGLE.contains(n)) singleIdx.computeIfAbsent(n, k -> new java.util.TreeSet<>()).add(ix);
    }

    @OnEntityDeleted
    public void onDeleted(Context ctx, Entity e) {
        int ix = e.getIndex();
        ver[ix]++; died[ix] = -1; farAt[ix] = false; creepKindAt[ix] = 0;
        wantedIdx.clear(ix);
        java.util.TreeSet<Integer> x = singleIdx.get(e.getDtClass().getDtName());
        if (x != null) x.remove(ix);
    }

    /** entities.stream().filter(byDtName(name)).findFirst(): the lowest index of the class still there. */
    private Entity single(Entities entities, String name) {
        java.util.TreeSet<Integer> x = singleIdx.get(name);
        if (x == null) return null;
        for (int idx : x) {
            Entity e = entities.getByIndex(idx);
            if (e != null && e.getDtClass().getDtName().equals(name)) return e;
        }
        return null;
    }

    /** Near the mid lane: within 1800 of the diagonal through the two tier 1s, between the high grounds. */
    private static boolean nearMid(float x, float y) { return Math.abs(x - y) < 1800 && x + y > -9000 && x + y < 9000; }

    /** An entity's parts of a frame: its vision source element (v line) and its hero, creep or tower element (kind 1, 2, 3;
     *  0 none). Kept with the entity's version and reused while the entity is unchanged, since a property read decodes the
     *  value each time; not reused before the hero lines have been written. */
    private static final class Piece { int ver; String v; int kind; String part; boolean ward; }
    private final Piece[] pieces = new Piece[1 << 14];
    private String pendingWv;
    private int tvIdx = -1, tvVer; private String tvStr;  // the temp viewers' part of the last v line, by the entity's version
    private final java.util.HashMap<skadistats.clarity.model.FieldPath, String[]> tvNames = new java.util.HashMap<>();
    private skadistats.clarity.model.DTClass tvNamesCls;  // (their field paths' names, split, by path: the walk below)
    private final int[] ver = new int[1 << 14];

    @OnEntityUpdated
    public void onUpdated(Context ctx, Entity e, skadistats.clarity.model.FieldPath[] changed, int n) {
        if (e == clock.rules()) clock.dirty();
        int ix = e.getIndex();
        ClsInfo ci = e.getDtClass() == wantedClsAt[ix] ? clsInfoAt[ix] : clsInfo(e);
        if (farAt[ix]) {
            if (ci.cxId < 0L) {
                ver[ix]++;
            } else {
                long cxId = ci.cxId, cyId = ci.cyId;
                for (int i = 0; i < n; ++i) {
                    if (!(changed[i] instanceof skadistats.clarity.model.s2.S2LongFieldPath lf) || lf.id() == cxId || lf.id() == cyId) {
                        ver[ix]++;
                        break;
                    }
                }
            }
        } else {
            ver[ix]++;
        }
        if (!statsDirty[ix] && ci.kind >= 1 && ci.kind <= 3) {
            long[] sids = ci.statIds;
            if (sids == null) {
                statsDirty[ix] = true;
            } else {
                outer:
                for (int i = 0; i < n; ++i) {
                    if (!(changed[i] instanceof skadistats.clarity.model.s2.S2LongFieldPath lf)) { statsDirty[ix] = true; break; }
                    long id = lf.id();
                    for (int k = 0; k < sids.length; ++k) if (sids[k] == id) { statsDirty[ix] = true; break outer; }
                }
            }
        }
        if (died[ix] == -1 && creepAt[ix] && (int) prop(e, F_M_LIFESTATE, 0) != 0) died[ix] = ctx.getTick();
    }

    /** k lines: a lane creep's death tick (m_lifeState left 0; -1 alive, -2 claimed by a DEATH), the DEATH lines waiting. */
    private final int[] died = new int[1 << 14];
    private final boolean[] creepAt = new boolean[1 << 14], wantedAt = new boolean[1 << 14];
    private final skadistats.clarity.model.DTClass[] wantedClsAt = new skadistats.clarity.model.DTClass[1 << 14];
    { java.util.Arrays.fill(died, -1); }
    private final java.util.IdentityHashMap<skadistats.clarity.model.DTClass, Boolean> creepMap = new java.util.IdentityHashMap<>();
    private record Death(int tick, float t, String tgt, int team, String att, int ateam, String inf, String src) { }
    private final java.util.List<Death> deaths = new java.util.ArrayList<>();
    private final java.util.Map<Integer, String> lhLast = new java.util.HashMap<>();
    private int dataVer = -1;

    private boolean creep(Entity e) {
        return creepMap.computeIfAbsent(e.getDtClass(), k -> k.getDtName().equals("CDOTA_BaseNPC_Creep_Lane") || k.getDtName().equals("CDOTA_BaseNPC_Creep_Siege"));
    }

    /** A lane creep's kind: m (melee, flag bearer), r (ranged), s (siege); by class and attack capability (its unit name is
     *  not networked: m_iUnitNameStringTableIndex indexes neither EntityNames nor CombatLogNames, m_pEntity's name is
     *  npc_dota_creep_lane), and by the combat log's name. */
    private char kind(Entity e) {
        return e.getDtClass().getDtName().endsWith("Siege") ? 's' : (int) prop(e, F_M_IATTACKCAPABILITIES, 1) == 2 ? 'r' : 'm';
    }
    private static char kind(String name) { return name.contains("siege") ? 's' : name.contains("ranged") ? 'r' : 'm'; }
    private static final java.util.regex.Pattern LANE_CREEP = java.util.regex.Pattern.compile("^npc_dota_(creep_(goodguys|badguys)_|(goodguys|badguys)_siege)");

    private String name(Context ctx, Entity e) {
        int i = num(e, F_E_M_NAMESTRINGTABLEINDEX, -1);
        skadistats.clarity.model.StringTable names = ctx.getProcessor(StringTables.class).forName("EntityNames");
        return names == null || i < 0 ? "?" : names.getNameByIndex(i);
    }

    /** The waiting DEATH lines as k lines, each with its creep (all: the pass ends, the unresolved too). */
    private void resolve(Context ctx, Entities entities, boolean all) {
        for (java.util.Iterator<Death> it = deaths.iterator(); it.hasNext(); ) {
            Death d = it.next();
            Entity kh = null;
            for (int idx = wantedIdx.nextSetBit(0); idx >= 0; idx = wantedIdx.nextSetBit(idx + 1)) {
                Entity h = entities.getByIndex(idx);
                if (h != null && GameClock.hero(h) && name(ctx, h).equals(d.src)) { kh = h; break; }
            }
            int best = -1, tie = 0, dt = Integer.MAX_VALUE; double far = 0;
            for (int idx = 0; idx < died.length; ++idx) {  // by index: a tie with no hero killer goes to the lowest
                if (died[idx] < d.tick - 2) continue;  // alive (-1), claimed (-2) or older
                Entity e = entities.getByIndex(idx);
                if (e == null || (int) prop(e, F_M_ITEAMNUM, 0) != d.team || kind(e) != kind(d.tgt)) continue;
                int a = Math.abs(died[idx] - d.tick); double r = kh == null ? 0 : Math.hypot(coord(e, 'X') - coord(kh, 'X'), coord(e, 'Y') - coord(kh, 'Y'));
                if (a < dt) { dt = a; tie = 0; }
                if (a == dt && (++tie == 1 || r < far)) { best = idx; far = r; }
            }
            if (best < 0 && !all && ctx.getTick() - d.tick < 30) continue;  // its creep not yet dead: wait up to 1 s
            Entity v = best < 0 ? null : entities.getByIndex(best);
            if (best >= 0) died[best] = -2;
            line(String.format(Locale.ROOT, "{\"k\":\"k\",\"t\":%.3f,\"tick\":%d,\"ent\":%d,\"cls\":\"%s\",\"team\":%d,\"killer\":\"%s\",\"kteam\":%d,\"kent\":%d,"
                + "\"inf\":\"%s\",\"src\":\"%s\",\"x\":%.0f,\"y\":%.0f,\"dt\":%d,\"tie\":%d}", d.t, d.tick, best, d.tgt, d.team, d.att, d.ateam, kh == null ? -1 : kh.getIndex(),
                d.inf, d.src, v == null ? Float.NaN : coord(v, 'X'), v == null ? Float.NaN : coord(v, 'Y'), best < 0 ? -1 : dt, tie));
            it.remove();
        }
    }

    private int num(Entity e, String name, int otherwise) { Object v = prop(e, name, otherwise); return v == null ? otherwise : ((Number) v).intValue(); }  // null: a field not yet set

    /** lh lines: each hero's counters (the teams' data), those changed. */
    private void counters(Context ctx, Entities entities, float t, int tick) {
        Entity pr = single(entities, "CDOTA_PlayerResource");
        if (pr == null) return;
        for (int p = 0; p < 24; ++p) {  // the player ids
            int hero = ent(num(pr, F_SEL0 + p, 0xFFFFFF)), slot = num(pr, F_TSLOT0 + p, -1);
            Entity h = hero < 0 ? null : entities.getByIndex(hero);
            if (h == null || slot < 0) continue;
            int team = num(h, F_M_ITEAMNUM, 0);
            Entity data = single(entities, team == 2 ? "CDOTA_DataRadiant" : "CDOTA_DataDire");
            if (data == null) continue;
            String r = slot < DTS.length ? null : String.format(Locale.ROOT, "m_vecDataTeam.%04d.", slot);  // (a slot past 23: by name)
            String v = "\"lh\":" + (r == null ? num(data, F_LH0 + slot, 0) : num(data, r + "m_iLastHitCount", 0)) + ",\"dn\":" + (r == null ? num(data, F_DN0 + slot, 0) : num(data, r + "m_iDenyCount", 0));
            if (v.equals(lhLast.put(hero, v))) continue;
            line(String.format(Locale.ROOT, "{\"k\":\"lh\",\"t\":%.3f,\"tick\":%d,\"ent\":%d,\"name\":\"%s\",\"team\":%d,\"slot\":%d,", t, tick, hero, name(ctx, h), team, slot) + v + "}");
        }
    }

    private Piece piece(Entity e, float t, Piece p, ClsInfo ci) {
        if (p == null) p = new Piece();
        else { p.v = null; p.kind = 0; p.part = null; p.ward = false; }
        int ix = e.getIndex();
        byte ck = ci.kind;
        // Fast far-cell check for non-hero, non-tower entities (mostly top/bot lane creeps & wards):
        // skips reading m_vecX/Y, m_lifeState, m_iTeamNum when far outside both v (|x-y|<4000, |x+y|<7000) and nearMid (|x-y|<1800, |x+y|<9000).
        int cellX = 0, cellY = 0; boolean hasCell = false;
        if (ck != 1 && ck != 4 && (ci.hasVis || ck == 2 || ck == 3)) {
            Integer cxo = get(e, F_B_M_CELLX), cyo = get(e, F_B_M_CELLY);
            if (cxo != null && cyo != null) {
                cellX = cxo; cellY = cyo; hasCell = true;
                int cx0 = cellX * 128 - 16384, cy0 = cellY * 128 - 16384;
                if (Math.abs(cx0 - cy0) >= 4128 || Math.abs(cx0 + cy0) >= 9256) {
                    farAt[ix] = true;
                    return p;
                }
                farAt[ix] = false;
            }
        }
        int life = -1;  // -1: not read yet
        int team = -1;  // -1: not read yet
        boolean xy = false; float cx = 0f, cy = 0f;
        if (ci.hasVis) {
            life = prop(e, F_M_LIFESTATE, 0);
            if (life == 0) {
                team = prop(e, F_M_ITEAMNUM, 0);
                if (hasCell) {
                    cx = cellX * 128f + (Float) get(e, F_B_M_VECX) - 16384f;
                    cy = cellY * 128f + (Float) get(e, F_B_M_VECY) - 16384f;
                } else {
                    cx = coord(e, 'X'); cy = coord(e, 'Y');
                }
                xy = true;
                if ((team == 2 || team == 3) && Math.abs(cx - cy) < 4000 && Math.abs(cx + cy) < 7000) {
                    StringBuilder v = pieceSb; v.setLength(0);
                    v.append('[').append(ix).append(',').append(team).append(',').append(Math.round(cx)).append(',')
                        .append(Math.round(cy)).append(',').append(Math.round(coord(e, 'Z'))).append(',')
                        .append((int) prop(e, F_M_IDAYTIMEVISIONRANGE, 0)).append(',').append((int) prop(e, F_M_INIGHTTIMEVISIONRANGE, 0)).append(',')
                        .append(ck == 5 ? 1 : ck == 6 ? 2 : 0).append(']');
                    p.v = v.toString();
                    p.ward = ck == 5 || ck == 6;
                }
            }
        }
        if (ck == 1) {
            if (prop(e, F_M_HREPLICATINGOTHERHEROMODEL, 0xFFFFFF) != 0xFFFFFF) return p;  // an illusion
            if ((int) prop(e, F_M_IUNITTYPE, 0) != 1) return p;  // Beastmaster's boar is a hero class (unit type 128)
            if (!metaDone) {
                if (team < 0) team = prop(e, F_M_ITEAMNUM, 0);
                line(String.format(Locale.ROOT, "{\"k\":\"hero\",\"ent\":%d,\"class\":\"%s\",\"team\":%d,\"player\":%d}",
                    ix, e.getDtClass().getDtName(), team, (int) prop(e, F_M_IPLAYERID, -1)));
            }
            stats(e, t, true);
            if (life < 0) life = prop(e, F_M_LIFESTATE, 0);
            StringBuilder h = pieceSb; h.setLength(0); p.kind = 1;
            h.append('[').append(ix).append(',');
            Fmt.append(h, xy ? cx : coord(e, 'X'), 1).append(',');
            Fmt.append(h, xy ? cy : coord(e, 'Y'), 1).append(',')
                .append((int) prop(e, F_M_IHEALTH, 0)).append(',').append((int) prop(e, F_M_IMAXHEALTH, 0)).append(',');
            Fmt.append(h, prop(e, F_M_FLMANA, 0f), 1).append(',').append((int) prop(e, F_M_ICURRENTLEVEL, 0))
                .append(',').append(life == 0 ? 1 : 0).append(',').append((int) prop(e, F_M_NETWORKACTIVITY, 0)).append(',');
            Fmt.append(h, yaw(e), 1).append(',');
            Fmt.append(h, prop(e, F_M_FLLASTATTACKTIME, 0f), 1).append(']');
            p.part = h.toString();
        } else if (ck == 2 || ck == 3) {
            if (life < 0) life = prop(e, F_M_LIFESTATE, 0);
            if (life != 0) return p;
            float x = xy ? cx : (hasCell ? cellX * 128f + (Float) get(e, F_B_M_VECX) - 16384f : coord(e, 'X'));
            float y = xy ? cy : (hasCell ? cellY * 128f + (Float) get(e, F_B_M_VECY) - 16384f : coord(e, 'Y'));
            if (!nearMid(x, y)) return p;
            char kind = creepKindAt[ix];
            if (kind == 0) creepKindAt[ix] = kind = ck == 3 ? 's' : (int) prop(e, F_M_IATTACKCAPABILITIES, 1) == 2 ? 'r' : 'm';
            stats(e, t, false);
            if (team < 0) team = prop(e, F_M_ITEAMNUM, 0);
            StringBuilder c = pieceSb; c.setLength(0); p.kind = 2;
            c.append('[').append(ix).append(',').append(team).append(",\"").append(kind).append("\",");
            Fmt.append(c, x, 1).append(',');
            Fmt.append(c, y, 1).append(',').append((int) prop(e, F_M_IHEALTH, 0)).append(',')
                .append((int) prop(e, F_M_IMAXHEALTH, 0)).append(',').append((int) prop(e, F_M_NETWORKACTIVITY, 0)).append(',');
            Fmt.append(c, yaw(e), 1).append(',');
            Fmt.append(c, prop(e, F_M_FLLASTATTACKTIME, 0f), 1).append(']');
            p.part = c.toString();
        } else if (ck == 4) {
            if (life < 0) life = prop(e, F_M_LIFESTATE, 0);
            if (life != 0) return p;
            if (team < 0) team = prop(e, F_M_ITEAMNUM, 0);
            StringBuilder tw = pieceSb; tw.setLength(0); p.kind = 3;
            tw.append('[').append(ix).append(',').append(team).append(',');
            Fmt.append(tw, xy ? cx : coord(e, 'X'), 1).append(',');
            Fmt.append(tw, xy ? cy : coord(e, 'Y'), 1).append(',').append((int) prop(e, F_M_IHEALTH, 0)).append(',')
                .append(ent(prop(e, F_M_HTOWERATTACKTARGET, 0xFFFFFF))).append(']');
            p.part = tw.toString();
        }
        return p;
    }

    private static final String[][] TEAMS = {{"2", "CDOTA_DataRadiant"}, {"3", "CDOTA_DataDire"}};

    private void appendVis(Entities entities, int[] buf, int n, StringBuilder dst) {
        dst.setLength(0);
        for (int ti = 0; ti < 2; ++ti) {
            Entity data = single(entities, TEAMS[ti][1]);
            if (data == null) continue;
            StringBuilder seen = seenSb; seen.setLength(0);
            int lastW = -1; long lastWord = 0L;
            for (int i = 0; i < n; ++i) {
                int ent = buf[i];
                int wIdx = ent >>> 6;
                if (wIdx != lastW) {
                    lastW = wIdx;
                    Object w = prop(data, F_VIS0 + wIdx, null);
                    lastWord = w instanceof Number ? ((Number) w).longValue() : 0L;
                }
                if (((lastWord >>> (ent & 63)) & 1L) == 1L) {
                    if (seen.length() > 0) seen.append(',');
                    seen.append(ent);
                }
            }
            if (dst.length() > 0) dst.append(',');
            dst.append('"').append(TEAMS[ti][0]).append("\":[").append(seen).append(']');
        }
    }

    @OnTickEnd
    public void onTickEnd(Context ctx, boolean synthetic) {
        Entities entities = ctx.getProcessor(Entities.class);
        if (!clock.ready()) clock.rules(single(entities, "CDOTAGamerulesProxy"));
        float t = now(ctx);
        if (!deaths.isEmpty()) resolve(ctx, entities, t > until);
        if (t > until) { done = true; throw new Items.Stop(); }  // nothing past until is written: the rest of the file unread
        if (live(t)) {  // the teams' data changed: its counters
            int dv = 0;
            Entity dr = single(entities, "CDOTA_DataRadiant"), dd = single(entities, "CDOTA_DataDire");
            if (dr != null) dv += ver[dr.getIndex()];
            if (dd != null) dv += ver[dd.getIndex()];
            if (dv != dataVer) { dataVer = dv; counters(ctx, entities, t, ctx.getTick()); }
        }
        if (!live(t) || clock.paused() || ctx.getTick() - lastFrameTick < 3 || t <= lastFrameT + 1e-4f) return;  // no frames in a pause: t stands
        lastFrameTick = ctx.getTick(); lastFrameT = t;
        StringBuilder h = hSb, c = cSb, tw = twSb, v = vSb;
        h.setLength(0); c.setLength(0); tw.setLength(0); v.setLength(0);
        int nEnts = 0, nWards = 0;
        for (int idx = wantedIdx.nextSetBit(0); idx >= 0; idx = wantedIdx.nextSetBit(idx + 1)) {  // entities.stream()'s order (by index), over the wanted classes' entities only
            Entity e = entities.getByIndex(idx);
            if (e == null) continue;
            ClsInfo ci = e.getDtClass() == wantedClsAt[idx] ? clsInfoAt[idx] : clsInfo(e);
            if (!ci.wanted) continue;
            Piece p = pieces[idx];
            if (!metaDone || p == null || p.ver != ver[idx]) { p = piece(e, t, p, ci); p.ver = ver[idx]; pieces[idx] = p; }
            if (p.v != null) {
                if (v.length() > 0) v.append(',');
                v.append(p.v);
                if (p.ward) {
                    if (nWards == wardsBuf.length) wardsBuf = java.util.Arrays.copyOf(wardsBuf, nWards * 2);
                    wardsBuf[nWards++] = idx;
                }
            }
            StringBuilder to = p.kind == 1 ? h : p.kind == 2 ? c : p.kind == 3 ? tw : null;
            if (to != null) {
                if (to.length() > 0) to.append(',');
                to.append(p.part);
                if (nEnts == entsBuf.length) entsBuf = java.util.Arrays.copyOf(entsBuf, nEnts * 2);
                entsBuf[nEnts++] = idx;
            }
        }
        StringBuilder tv = tvSb; tv.setLength(0);  // the valid fog-of-war temp viewers near mid
        Entity viewers = single(entities, "CDOTAFogOfWarTempViewers");
        if (viewers != null && viewers.getIndex() == tvIdx && ver[tvIdx] == tvVer) tv.append(tvStr);  // unchanged since the last frame: reuse it and skip the walk below
        else if (viewers != null) {  // its slot array outgrows a name lookup (clarity's field path limit): walk the set fields
            java.util.Map<String, java.util.Map<String, Object>> slots = new java.util.TreeMap<>();
            for (java.util.Iterator<skadistats.clarity.model.FieldPath> it = viewers.getState().fieldPathIterator(); it.hasNext(); ) {
                skadistats.clarity.model.FieldPath fp = it.next();
                if (viewers.getDtClass() != tvNamesCls) { tvNames.clear(); tvNamesCls = viewers.getDtClass(); }
                String[] p = tvNames.computeIfAbsent(fp, q -> viewers.getNameForFieldPath(q).split("\\."));  // (a path's name, split once a class)
                if (p.length == 3 && p[0].equals("m_TempViewerInfo"))
                    slots.computeIfAbsent(p[1], k -> new java.util.HashMap<>()).put(p[2], viewers.getPropertyForFieldPath(fp));
            }
            for (java.util.Map<String, Object> slot : slots.values()) {
                if (!Boolean.TRUE.equals(slot.get("m_bValid")) || slot.get("m_nGridX") == null || slot.get("m_nGridY") == null) continue;
                int x = ((Number) slot.get("m_nGridX")).intValue() * 64 - 9412, y = ((Number) slot.get("m_nGridY")).intValue() * 64 - 9412;
                if (Math.abs(x - y) >= 4000 || Math.abs(x + y) >= 7000) continue;
                if (tv.length() > 0) tv.append(',');
                tv.append('[').append(x).append(',').append(y).append(',').append(((Number) slot.getOrDefault("m_nRadius", 0)).intValue()).append(',')
                    .append(((Number) slot.getOrDefault("m_nViewerType", 0)).intValue()).append(',')
                    .append(Boolean.TRUE.equals(slot.get("m_bObstructedVision")) ? 1 : 0).append(']');
            }
            tvIdx = viewers.getIndex(); tvVer = ver[tvIdx]; tvStr = tv.toString();
        }
        if (h.length() > 0) metaDone = true;
        appendVis(entities, entsBuf, nEnts, visSb);
        boolean hasWv = nWards > 0;
        if (hasWv) appendVis(entities, wardsBuf, nWards, wvSb);
        String ts = t3(t);
        lineSb.setLength(0);
        lineSb.append("{\"k\":\"f\",\"t\":").append(ts).append(",\"h\":[").append(h).append("],\"c\":[").append(c)
            .append("],\"tw\":[").append(tw).append("],\"vis\":{").append(visSb).append("}}");
        line(lineSb);
        int tod = get(clock.rules(), F_TOD);
        lineSb.setLength(0);
        lineSb.append("{\"k\":\"v\",\"t\":").append(ts).append(",\"tod\":");
        Fmt.append(lineSb, tod / 65536f, 4);
        lineSb.append(",\"u\":[").append(v).append("],\"tv\":[").append(tv).append("]}");
        line(lineSb);
        if (hasWv) {
            lineSb.setLength(0);
            lineSb.append("{\"k\":\"wv\",\"t\":").append(ts).append(',').append(wvSb).append('}');
            line(lineSb);
        }
    }

    @OnMessage(CDOTAUserMsg_TE_Projectile.class)
    public void onProjectile(Context ctx, CDOTAUserMsg_TE_Projectile m) {
        float t = now(ctx);
        if (live(t)) line("{\"k\":\"p\",\"t\":" + t3(t) + ",\"src\":" + ent(m.getSource()) + ",\"tgt\":" + ent(m.getTarget()) + ",\"atk\":" + m.getIsAttack()
            + ",\"ab\":" + ent(m.getAbility()) + "}");
    }

    @OnMessage(CDOTAUserMsg_TE_UnitAnimation.class)
    public void onAnimation(Context ctx, CDOTAUserMsg_TE_UnitAnimation m) {
        float t = now(ctx);
        if (live(t)) line("{\"k\":\"a\",\"t\":" + t3(t) + ",\"e\":" + ent(m.getEntity()) + ",\"act\":" + m.getActivity() + ",\"rate\":" + Fmt.str(m.getPlaybackrate(), 3)
            + ",\"cp\":" + Fmt.str(m.getCastpoint(), 3) + "}");
    }

    @OnMessage(CDOTAUserMsg_TE_DotaBloodImpact.class)
    public void onBlood(Context ctx, CDOTAUserMsg_TE_DotaBloodImpact m) {
        float t = now(ctx);
        if (live(t)) line("{\"k\":\"b\",\"t\":" + t3(t) + ",\"e\":" + ent(m.getEntity()) + ",\"nx\":" + Fmt.str(m.getXnormal(), 2) + ",\"ny\":" + Fmt.str(m.getYnormal(), 2) + "}");
    }

    // ov: overhead alerts; for OUTGOING_DAMAGE (18), src is the attacker's controlling player and tgt the victim.
    @OnMessage(CDOTAUserMsg_OverheadEvent.class)
    public void onOverhead(Context ctx, CDOTAUserMsg_OverheadEvent m) {
        float t = now(ctx);
        if (live(t)) line("{\"k\":\"ov\",\"t\":" + t3(t) + ",\"ty\":" + m.getMessageType().getNumber() + ",\"v\":" + m.getValue() + ",\"src\":" + m.getSourcePlayerEntindex()
            + ",\"tgt\":" + m.getTargetEntindex() + ",\"tpl\":" + m.getTargetPlayerEntindex() + "}");
    }

    @OnMessage(CDOTAUserMsg_SpectatorPlayerUnitOrders.class)
    public void onOrder(Context ctx, CDOTAUserMsg_SpectatorPlayerUnitOrders m) {
        float t = now(ctx);
        if (!live(t)) return;
        String pos = m.hasPosition() ? "[" + Fmt.str(m.getPosition().getX(), 0) + "," + Fmt.str(m.getPosition().getY(), 0) + "]" : "null";
        line("{\"k\":\"o\",\"t\":" + t3(t) + ",\"pl\":" + m.getEntindex() + ",\"type\":" + m.getOrderType() + ",\"units\":" + m.getUnitsList() + ",\"tgt\":" + m.getTargetIndex()
            + ",\"pos\":" + pos + ",\"ab\":" + m.getAbilityId() + ",\"q\":" + m.getQueue() + "}");
    }

    @OnCombatLogEntry
    public void onCombatLog(Context ctx, CombatLogEntry e) {
        float t = now(ctx);
        if (!live(t)) return;
        if (e.getType() == DOTA_COMBATLOG_TYPES.DOTA_COMBATLOG_DEATH && LANE_CREEP.matcher(e.getTargetName()).find())  // a k line once its creep is seen dead
            deaths.add(new Death(ctx.getTick(), t, e.getTargetName(), e.getTargetTeam(), e.getAttackerName(), e.getAttackerTeam(), e.getInflictorName(),
                e.getDamageSourceName()));
        switch (e.getType()) {
            case DOTA_COMBATLOG_DAMAGE, DOTA_COMBATLOG_DEATH, DOTA_COMBATLOG_ABILITY, DOTA_COMBATLOG_ITEM, DOTA_COMBATLOG_HEAL,
                 DOTA_COMBATLOG_MODIFIER_ADD, DOTA_COMBATLOG_GOLD, DOTA_COMBATLOG_XP -> line("{\"k\":\"d\",\"t\":" + t3(t) + ",\"type\":\"" + e.getType().name().substring(15)
                + "\",\"att\":\"" + e.getAttackerName() + "\",\"tgt\":\"" + e.getTargetName() + "\",\"inf\":\"" + e.getInflictorName() + "\",\"v\":" + e.getValue()
                + ",\"hp\":" + e.getHealth() + ",\"at\":" + e.getAttackerTeam() + ",\"tt\":" + e.getTargetTeam() + "}");
            default -> { }
        }
    }

}
