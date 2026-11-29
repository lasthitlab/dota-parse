package dotaparse.replay;

import skadistats.clarity.model.Entity;
import skadistats.clarity.model.FieldPath;

/** The game clock shared by all parsers: seconds from the horn (creeps leave at t = 0), with pauses taken out.
 *
 *  It reads the game rules entity (m_pGameRules.m_flGameStartTime, m_nTotalPausedTicks, m_bGamePaused). The obvious
 *  formula, t = (tick - m_nTotalPausedTicks) / 30 - m_flGameStartTime, is wrong during a pause: m_nTotalPausedTicks grows
 *  only at the unpause, in one step, so t would run on through the pause and then jump back by its length. So while
 *  m_bGamePaused is set, the pause so far (tick minus the replay tick at which the pause began) is subtracted as well.
 *  m_nPauseStartTick cannot be used for that, because it counts server ticks, which are offset from the replay's ticks by
 *  about 1000. The result: t stands still through a pause and resumes within a tick of the unpause.
 *
 *  now() must be called every tick (from OnTickEnd), so that the first tick of a pause is seen. */
final class GameClock {
    static final float TICK = 1f / 30f;
    /** The parse's horizon (s from the horn): -Ddotaparse.until, default 360 as dotaparse's. Every parser writes lines
     *  up to it and the first tick past it ends the pass. */
    static final float UNTIL = Float.parseFloat(System.getProperty("dotaparse.until", "360"));
    private Entity rules;
    private FieldPath fpStart, fpTotal, fpPaused;
    private int pauseBegin = -1;
    private boolean sawRunning;
    private float last = -Float.MAX_VALUE;
    private int cachedTick = Integer.MIN_VALUE;
    private float cachedNow = Float.NaN;
    private boolean rulesDirty = true;

    boolean ready() { return rules != null; }

    void dirty() { rulesDirty = true; }

    void rules(Entity e) {
        if (rules != null || e == null) return;
        rules = e;
        fpStart = e.getFieldPathForName("m_pGameRules.m_flGameStartTime");
        fpTotal = e.getFieldPathForName("m_pGameRules.m_nTotalPausedTicks");
        fpPaused = e.getFieldPathForName("m_pGameRules.m_bGamePaused");
        rulesDirty = true;
    }

    Entity rules() { return rules; }

    /** m_flGameStartTime: the server's game time at the horn (0 before it is set). t + start() is the server's game time,
     *  the clock of the bot scripting API's GameTime(). */
    float start() { return rules == null ? 0f : (float) rules.getPropertyForFieldPath(fpStart); }

    /** The game paused at this tick (the last now() call's view). */
    boolean paused() { return pauseBegin >= 0; }

    /** The game time at this tick; NaN before the game rules exist or the horn's time is set. */
    float now(int tick) {
        if (rules == null) return Float.NaN;
        if (!rulesDirty && tick == cachedTick) return cachedNow;
        rulesDirty = false;
        cachedTick = tick;
        boolean p = fpPaused != null && Boolean.TRUE.equals(rules.getPropertyForFieldPath(fpPaused));
        // only count a pause that was seen to begin: a demo whose game rules report paused from the very first tick (a game
        // stepped tick by tick while paused, m_nTotalPausedTicks 0) runs on normally; a regular replay's rules start unpaused
        if (!p) sawRunning = true;
        p = p && sawRunning;
        if (!p) pauseBegin = -1;
        else if (pauseBegin < 0) pauseBegin = tick;
        float start = rules.getPropertyForFieldPath(fpStart);
        if (start <= 0) { cachedNow = Float.NaN; return Float.NaN; }
        int total = rules.getPropertyForFieldPath(fpTotal);
        float t = (tick - total - (p ? tick - pauseBegin : 0)) * TICK - start;
        // the unpause's step in m_nTotalPausedTicks can be the pause's length + 1, which would move t back by a tick:
        // t never goes back, at the cost of one tick's skew at the end of a pause
        if (t < last) t = last;
        last = t;
        cachedNow = t;
        return t;
    }

    /** True for a real hero: a CDOTA_Unit_Hero_* entity with m_iUnitType 1, not an illusion (m_hReplicatingOtherHeroModel set)
     *  and not a summon of a hero class (Beastmaster's boar, CDOTA_Unit_Hero_Beastmaster_Boar, has m_iUnitType 128). */
    static boolean hero(Entity e) {
        if (!e.getDtClass().getDtName().startsWith("CDOTA_Unit_Hero_")) return false;
        FieldPath ut = e.getFieldPathForName("m_iUnitType");
        Object u = ut == null ? null : e.getPropertyForFieldPath(ut);
        if (!(u instanceof Number n) || n.intValue() != 1) return false;
        FieldPath rep = e.getFieldPathForName("m_hReplicatingOtherHeroModel");
        Object r = rep == null ? null : e.getPropertyForFieldPath(rep);
        return r == null || (Integer) r == 0xFFFFFF;
    }
}
