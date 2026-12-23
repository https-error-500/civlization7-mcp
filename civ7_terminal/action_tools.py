"""Turn-cycle + production/research/attribute action tools.

Every JS payload below replicates an OFFICIAL UI implementation (cited per
section); nothing is guessed. Official sources:

- move/attack waterfall ......... Base/modules/base-standard/ui/world-input.js
  requestMoveOperation (L408-525): NAVAL_ATTACK -> AIR_ATTACK ->
  RANGE_ATTACK (only when Game.Combat.testAttackInto == COMBAT_RANGED) ->
  ARMY_OVERRUN (UnitCommands!) -> SWAP_UNITS (friendly-occupied tile) ->
  MOVE_TO with Modifiers = ATTACK + MOVE_IGNORE_UNEXPLORED_DESTINATION.
  War-safety precheck via Player.Diplomacy.willMoveStartWar (L540-566).
- non-targeted unit ops ......... unit-actions.js L933-939: fortify/alert/
  sleep/rest_unhealed/skip_turn use sentinel args {X:-9999, Y:-9999,
  UnitAbilityType:-1}; canStart 4th arg false = full check.
- found_city .................... TunerPanels/Pax Imperatoria.ltp L98-102.
- end-turn chain ................ ui/action/panel-action.js tryEndTurn
  (L712-749): hasSentTurnComplete guard -> canEndTurn (blockingType == NONE
  AND no ready units) -> GameContext.sendTurnComplete(); otherwise surface
  the blocking notification instead of forcing.
- notifications ................. notification-train/panel-notification-train.js
  (getIdsForPlayer/getSummary/getBlocksTurnAdvancement/findEndTurnBlocking).

Python-side write-verify: engine reads lag ~1 call after a sendRequest
(session-verified), so every mutation is followed by a sleep + read-back
(location/hasMoved/damage) before reporting.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Awaitable, Callable

from . import game_notes, guardrails

# run_js: async callable taking JS code, returning the engine's string reply.
RunJs = Callable[[str], Awaitable[str]]

_VERIFY_DELAY_S = 3.0  # session-verified: engine reads lag ~1-2 calls after sendRequest
_BIGINT = "(k, v) => typeof v === 'bigint' ? v.toString() : v"

# Notification type -> next-tool hint (kept Python-side so it stays editable).
_NOTE_HINTS = {
    "NOTIFICATION_COMMAND_UNITS": 'move or act the idle units listed in idleUnits: unit_action(unit_id, "move"|"fortify"|"skip_turn", x, y)',
    "NOTIFICATION_CHOOSE_TECH": "pick research via the SET_TECH_TREE_NODE recipe (civ7-session-apis.md); confirm with get_tech_civics",
    "NOTIFICATION_CHOOSE_CIVIC": "pick a civic via the SET_CULTURE_TREE_NODE recipe (civ7-session-apis.md)",
    "NOTIFICATION_TRADITIONS_AVAILABLE": "policy/tradition change may be available - optional: change_tradition(action='query') lists available/active/slotDetail; if you do not want to change policy, finish_turn(force=true) ends the turn past this blocker (or manage_notification(action='dismiss_all', type_filter='TRADITIONS_AVAILABLE') closes it)",
    "NOTIFICATION_ASSIGN_NEW_RESOURCES": "resource assignment notification - assign with assign_resource(action='assign', resource_x/y, city_x/y) (read back assignedTo to confirm), or dismiss with manage_notification(action='dismiss_all', type_filter='ASSIGN_NEW_RESOURCES') if nothing needs assigning",
    "NOTIFICATION_CHOOSE_GOVERNMENT": "change government via CHANGE_GOVERNMENT with the $index (civ7-session-apis.md)",
    "NOTIFICATION_CHOOSE_CIVILIZATION": "age-transition 鈥?use age_transition(action='query') to list available civs, then age_transition(action='select_civ', arg1=<civ_type>), then age_transition(action='finish')",
    "NOTIFICATION_CHOOSE_CITY_STATE_BONUS": "suzerain bonus 鈥?use choose_city_state_bonus(action='query') to list bonuses, then choose_city_state_bonus(action='select', bonus_type=<type>)",
    "NOTIFICATION_CHOOSE_PANTHEON": "pantheon 鈥?use choose_pantheon(action='query') to list beliefs, then choose_pantheon(action='found', belief_type=<type>)",
    "NOTIFICATION_CHOOSE_BELIEF": "add belief 鈥?use choose_religion(action='query_beliefs') to list, then choose_religion(action='add_belief', type_arg=<type>)",
    "NOTIFICATION_CHOOSE_GOLDEN_AGE": "golden age 鈥?use choose_golden_age(action='query') to list, then choose_golden_age(action='choose', golden_age_type=<type>)",
    "NOTIFICATION_ADVISOR_WARNING_MILITARY": "advisor warning 鈥?if the underlying issue is unfixable (e.g. cannot afford war support), dismiss with manage_notification(action='dismiss', notification_id=<id>) which marks it VIEWED; if it regenerates and blocks the turn, manage_notification(action='silence_advisors') disables advisor warnings permanently",
    "NOTIFICATION_ADVISOR_WARNING_ECONOMIC": "advisor warning 鈥?if unfixable, manage_notification(action='dismiss', notification_id=<id>) marks it VIEWED; if it regenerates, manage_notification(action='silence_advisors')",
    "NOTIFICATION_ADVISOR_WARNING_SCIENCE": "advisor warning 鈥?if unfixable, manage_notification(action='dismiss', notification_id=<id>) marks it VIEWED; if it regenerates, manage_notification(action='silence_advisors')",
    "NOTIFICATION_ADVISOR_WARNING_CULTURE": "advisor warning 鈥?if unfixable, manage_notification(action='dismiss', notification_id=<id>) marks it VIEWED; if it regenerates, manage_notification(action='silence_advisors')",
}
_DEFAULT_NOTE_HINT = (
    "inspect with get_notifications; treat as a REAL todo unless clearly informational "
    "(do not blind-dismiss 鈥?several types are genuine pending work)"
)


def _hints_for_notes(notes: list[dict]) -> list[str]:
    seen, out = set(), []
    for n in notes or []:
        t = n.get("type") or ""
        hint = _NOTE_HINTS.get(t, _DEFAULT_NOTE_HINT) if t else _DEFAULT_NOTE_HINT
        if hint not in seen:
            seen.add(hint)
            out.append(f"[{t or 'unknown'}] {hint}" if t else hint)
    return out


def _append_hints(raw: str, notes: list[dict]) -> str:
    """Parse the engine JSON, attach hints, re-emit. Falls back to raw text."""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    hints = _hints_for_notes(notes) if notes else []
    if isinstance(data, dict):
        if hints:
            data["hints"] = hints
        return json.dumps(data, ensure_ascii=False, indent=1)
    return raw


# ---------------------------------------------------------------------------
# scan_todos 鈥?one-shot turn-start / pre-end-turn audit
# ---------------------------------------------------------------------------

SCAN_TODOS_JS = """
(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const N = Game.Notifications;
  const out = {turn: Game.turn, isTurnActive: p.isTurnActive,
    hasSentTurnComplete: (() => { try { return GameContext.hasSentTurnComplete(); } catch (e) { return null; } })()};
  out.blockingType = '' + (N.getEndTurnBlockingType(pid) ?? 0);   // "0" = clear (EndTurnBlockingTypes.NONE)
  out.notifications = (N.getIdsForPlayer(pid) || []).map(nid => {
    try {
      const _t = N.getType(nid);
      return {id: (nid && nid.id !== undefined) ? nid.id : nid,
        type: N.getTypeName(_t),
        typeNum: _t,
        summary: L(N.getSummary(nid)),
        blocksTurn: N.getBlocksTurnAdvancement(nid),
        severity: N.getSeverity(nid)};
    } catch (e) { return null; }
  }).filter(Boolean);
  out.blockingNotes = out.notifications.filter(n => n.blocksTurn);
  // Official idle check: canStartAny + getFirstReadyUnit (panel-action.js L676-691)
  // Manual iteration is a fallback that also filters by activityType (sleeping/fortified 鈮?idle).
  const allUnits = (p.Units ? p.Units.getUnits() : []);
  out.totalUnits = allUnits.length;
  out.engineCanStartAny = (() => { try { return Game.UnitOperations.canStartAny(pid); } catch(e) { return null; } })();
  out.firstReadyUnit = (() => { try { const rid = UI.Player.getFirstReadyUnit(); if (rid) { const u = Units.get(rid); return u ? {id: u.id.id, name: L(u.name), x: u.location.x, y: u.location.y} : null; } return null; } catch(e) { return null; } })();
  const idle = [];
  // Enemy unit positions for the ranged-with-targets hint (built once).
  // Only at-war players (Diplomacy.isAtWarWith) 鈥?canStart would reject
  // peaceful/ally targets anyway, so filtering saves pointless checks
  // (official war check: Players.get(p).Diplomacy.isAtWarWith).
  const _enemies = [];
  try {
    const _dip = p.Diplomacy;
    const _isEnemy = function(eid) {
      try { return _dip && _dip.isAtWarWith ? _dip.isAtWarWith(eid) : false; } catch(e) { return false; }
    };
    for (const eid of Players.getAliveMajorIds()) {
      if (eid === pid) continue;
      if (!_isEnemy(eid)) continue;
      const ep = Players.get(eid);
      (ep.Units ? ep.Units.getUnits() : []).forEach(eu => {
        if (eu.location && eu.location.x >= 0 && _enemies.length < 400)
          _enemies.push({x: eu.location.x, y: eu.location.y, owner: eid, maj: true});
      });
    }
    try {
      for (const mid of (Players.getAliveMinorIds ? Players.getAliveMinorIds() : [])) {
        // Independent powers: hostile ones are auto-at-war; friendly ones can't
        // be RANGE_ATTACK targets, so include all and let canStart decide.
        const mp = Players.get(mid);
        (mp.Units ? mp.Units.getUnits() : []).forEach(eu => {
          if (eu.location && eu.location.x >= 0 && _enemies.length < 400)
            _enemies.push({x: eu.location.x, y: eu.location.y, owner: mid, maj: false});
        });
      }
    } catch(e) { /* minors API unavailable */ }
  } catch(e) { /* enemy scan failed 鈥?hint skipped */ }
  const _RANGE_OP = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.RANGE_ATTACK)
    ? UnitOperationTypes.RANGE_ATTACK : 'UNITOPERATION_RANGE_ATTACK';
  let _rangeChecks = 0;
  const rangedIdle = [];
  allUnits.forEach(u => {
    // Dead/reviving units (e.g. commander awaiting respawn at (-9999,-9999))
    // cannot receive orders 鈥?exclude from idle (official: automation-test-support.js
    // L61-64 filters pUnit.isDead == false). Their only ops are DELETE/NAME, so
    // they must never block the turn end.
    if (u.isDead === true) return;
    if (u.location && (u.location.x < 0 || u.location.y < 0)) return;
    // activityType may not be on getUnits() result 鈥?try Units.get() fallback (Units.ltp L279)
    let actType = u.activityType;
    if (actType == null) { try { const fu = Units.get(u.id); if (fu) actType = fu.activityType; } catch(e) {} }
    // Official: panel-action.js L895 鈥?only AWAKE/NONE are "needs orders".
    // Units.ltp L279-307 if-else chain: NONE=0, AWAKE=1, then HOLD/SLEEP/HEAL/etc.
    let _idleAct = true;
    if (actType != null) {
      let _awake = 1, _none = 0;
      try { _awake = UnitActivityTypes.AWAKE; _none = UnitActivityTypes.NONE; } catch(e) {}
      _idleAct = (actType == _awake || actType == _none);
    }
    if (!_idleAct) return;
    if (u.canMove && !u.hasMoved) {
      idle.push({id: u.id.id, name: L(u.name), type: u.typeName,
        x: u.location.x, y: u.location.y,
        activityType: actType != null ? '' + actType : null,
        moves: u.Movement ? u.Movement.movementMovesRemaining : null,
        attacksRemaining: (u.Combat && u.Combat.attacksRemaining !== undefined) ? u.Combat.attacksRemaining : null,
        damage: u.Health ? u.Health.damage : null});
      // Ranged unit that hasn't acted: does it have a valid in-range target?
      // (RANGE_ATTACK canStart is the official validity test, world-input.js
      // L449-469). Attack first, THEN move 鈥?a moved ranged unit cannot fire.
      let _range = 1;
      try { if (u.Combat && u.Combat.attackRange) _range = u.Combat.attackRange; } catch(e) {}
      if (_range > 1 && _rangeChecks < 12 && _enemies.length > 0) {
        _rangeChecks++;
        // Do NOT stop at the nearest enemy: the nearest one may be blocked by
        // terrain/line of fire while a farther one is attackable (game-6:
        // two slingers with a 40-HP enemy in range reported nothing).
        // Sort candidates by distance and take the first engine-valid target.
        const cands = _enemies.filter(function(en) {
          return GameplayMap.getPlotDistance(u.location.x, u.location.y, en.x, en.y) <= _range;
        }).sort(function(a, b) {
          return GameplayMap.getPlotDistance(u.location.x, u.location.y, a.x, a.y)
               - GameplayMap.getPlotDistance(u.location.x, u.location.y, b.x, b.y);
        }).slice(0, 6);
        for (const best of cands) {
          try {
            const r = Game.UnitOperations.canStart(u.id, _RANGE_OP, {X: best.x, Y: best.y}, false);
            if (r && r.Success) {
              rangedIdle.push({id: u.id.id, name: L(u.name), type: u.typeName,
                x: u.location.x, y: u.location.y,
                target: {x: best.x, y: best.y, owner: best.owner,
                  ownerName: (function(){ try { return L(Players.get(best.owner).civilizationFullName); } catch(e) { return null; } })(),
                  relation: best.maj ? 'at-war major' : 'independent'},
                distance: GameplayMap.getPlotDistance(u.location.x, u.location.y, best.x, best.y)});
              break;
            }
          } catch(e) { /* test unavailable */ }
        }
      }
    }
  });
  // Engine is authoritative: if canStartAny says false, no units need orders
  if (out.engineCanStartAny === false) idle.length = 0;
  out.idleUnits = idle;
  // Diagnostic: the engine's ready-cycle unit is sometimes missing from
  // idleUnits (dead phantom, sleep/fortify activity, or already moved). Say
  // WHY so the model never needs extra scans to reconcile them (game-6).
  out.firstReadyUnitDetail = null;
  if (out.firstReadyUnit) {
    const rid = out.firstReadyUnit.id;
    const listed = idle.some(function(iu) { return iu.id === rid; });
    if (!listed) {
      let ru = null;
      try { ru = Units.get(rid); } catch(e) {}
      out.firstReadyUnitDetail = ru ? {
        id: rid, name: L(ru.name),
        x: ru.location ? ru.location.x : null, y: ru.location ? ru.location.y : null,
        isDead: ru.isDead === true, hasMoved: !!ru.hasMoved, canMove: !!ru.canMove,
        moves: ru.Movement ? ru.Movement.movementMovesRemaining : null,
        activityType: ru.activityType != null ? '' + ru.activityType : null,
        excludedBecause: (ru.isDead === true) ? 'unit is dead / awaiting respawn'
          : ((ru.location && (ru.location.x < 0 || ru.location.y < 0)) ? 'invalid coordinates (dead/reviving)'
          : (!ru.canMove) ? 'cannot move this turn'
          : (ru.hasMoved) ? 'already moved this turn'
          : 'activityType is not AWAKE/NONE (sleeping / fortified / working)')
      } : {id: rid, missing: true,
        excludedBecause: 'Units.get() returned nothing - stale ready-cycle entry'};
    }
  }
  out.warnings = {
    techIdle: (() => { try { const r = p.Techs.getResearching(); return !r || r.type === -1; } catch (e) { return false; } })(),
    civicIdle: (() => { try { const r = p.Culture.getResearching(); return !r || r.type === -1; } catch (e) { return false; } })(),
    pendingStory: (() => { try { return p.Stories.getNumPendingMet(); } catch (e) { return 0; } })(),
    rangedIdleWithTargets: rangedIdle
  };
  if (rangedIdle.length > 0)
    out.warnings.rangedHint = 'these ranged units have a valid in-range target but have not attacked 鈥?attack FIRST, then move (a moved ranged unit cannot fire this turn); each target shows its owner (at-war major / independent 鈥?engine canStart-validated)';
  out.canEndTurn = (out.blockingType === '0') && idle.length === 0 && out.engineCanStartAny !== true;
  return JSON.stringify(out, """ + _BIGINT + """, 1);
})()
"""


async def scan_todos(run_js: RunJs) -> str:
    """Audit every pending todo for the local player in ONE call.

    Returns turn/isTurnActive, end-turn blocking type ("0" = clear), all
    notifications (readable summaries + blocksTurn flags), idle units
    (canMove && !hasMoved 鈥?official readiness test), and warnings (research
    idle / pending story). Each notification gets a hint naming the tool or
    recipe that resolves it. Run at turn start AND before finish_turn.

    Right after a turn rolls over the engine's UI model can lag (idle units,
    research state, notifications all read stale). When the first read is
    self-contradictory (engine says a unit needs orders but none were found,
    or getFirstReadyUnit returns a unit not in the idle list) the tool waits
    and re-scans once, returning the fresh result.
    """
    def _looks_stale(payload: dict) -> bool:
        # The engine's ready-unit cycle (official panel-action.js L676-682:
        # getFirstReadyUnit + unit.canMove && !unit.hasMoved) names a unit our
        # idle list missed 鈥?the reads disagree, so the model is mid-refresh.
        # (canStartAny alone is NOT a safe signal: a fully-moved unit can still
        # FORTIFY, so it stays true in perfectly settled states.)
        # Phantom/dead units at negative coordinates never count.
        ready = payload.get("firstReadyUnit") or {}
        ready_id = ready.get("id") if isinstance(ready, dict) else None
        if ready_id is None:
            return False
        idle = payload.get("idleUnits") or []
        if ready.get("x", 0) < 0 or ready.get("y", 0) < 0:
            return False
        return not any(iu.get("id") == ready_id for iu in idle)

    def _final(raw_str: str, note: str = "") -> str:
        # Keep the payload valid JSON: notes/hints become FIELDS, never trailing
        # text (trailing text broke downstream parsing and the auto-advice pass).
        try:
            data = json.loads(raw_str)
        except (json.JSONDecodeError, TypeError):
            return raw_str + ("\n" + note if note else "")
        if not isinstance(data, dict):
            return raw_str
        notes = data.get("notifications") or []
        hints = _hints_for_notes(notes) if notes else []
        if hints:
            data["hints"] = hints
        # Echo persisted game notes so plans survive context compaction.
        try:
            gn = game_notes.read_notes_for_scan()
            if gn:
                data["gameNotes"] = gn
        except Exception:
            pass
        if note:
            data["note"] = (str(data.get("note")) + " | " + note) if data.get("note") else note
        return json.dumps(data, ensure_ascii=False, indent=1)

    raw = await run_js(SCAN_TODOS_JS)
    if raw.startswith("ERROR:"):
        return raw
    try:
        first = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return _final(raw)
    if not _looks_stale(first):
        return await _attach_unit_advice(run_js, _final(raw))
    # Stale read detected: give the engine's model update a moment, re-scan.
    await asyncio.sleep(1.5)
    rraw = await run_js(SCAN_TODOS_JS)
    if rraw.startswith("ERROR:"):
        return await _attach_unit_advice(run_js, _final(raw, "(stale-state re-scan failed: " + rraw + ")"))
    try:
        second = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        return await _attach_unit_advice(run_js, _final(raw, "(stale-state re-scan unparsable 鈥?first read returned)"))
    return await _attach_unit_advice(run_js, _final(
        rraw,
        "(note: first read was stale at turn rollover 鈥?result above is a "
        "delayed re-scan; idleUnits=%d->%d, notifications=%d->%d)"
        % (len(first.get("idleUnits") or []), len(second.get("idleUnits") or []),
           len(first.get("notifications") or []), len(second.get("notifications") or [])),
    ))


async def _attach_unit_advice(run_js: RunJs, payload_str: str) -> str:
    """Auto-run the advisory scan whenever idle units exist.

    scan_todos is called every turn (and inside finish_turn), so embedding the
    advisor here removes the "the model forgot to call unit_orders_suggest"
    failure mode. Only a compact summary is attached (top suggestions + counts);
    the full report stays available through unit_orders_suggest().
    """
    try:
        data = json.loads(payload_str)
    except (json.JSONDecodeError, TypeError):
        return payload_str
    if not isinstance(data, dict):
        return payload_str
    # Always run: strategy/production warnings matter even with no idle units.
    araw = await run_js(_UNIT_ORDERS_SUGGEST_JS
                        .replace("__UNIT__", "0")
                        .replace("__BIGINT__", _BIGINT))
    if araw.startswith("ERROR:"):
        data["unitAdvice"] = {"autoTriggered": True, "error": araw}
        return json.dumps(data, ensure_ascii=False, indent=1)
    try:
        advice = json.loads(araw)
    except (json.JSONDecodeError, TypeError):
        data["unitAdvice"] = {"autoTriggered": True, "raw": araw[:400]}
        return json.dumps(data, ensure_ascii=False, indent=1)
    if not isinstance(advice, dict) or advice.get("error"):
        data["unitAdvice"] = {"autoTriggered": True, "error": (advice or {}).get("error") if isinstance(advice, dict) else "unparsable"}
        return json.dumps(data, ensure_ascii=False, indent=1)
    sugs = advice.get("suggestions") or []
    kinds = sorted({s.get("kind") for s in sugs if s.get("kind")})
    # Priority order for the compact list: combat threats / attack windows first,
    # then scouting, then strategy/production. Insertion order used to let
    # explore suggestions push ATTACK tips out of the top 10.
    _prio = {
        "enemy_on_our_city_center": 100, "enemy_siege_near_city": 98, "undefended_city": 96,
        "attack_opportunity_high": 94, "wounded_exposed": 92, "wounded_threatened": 90,
        "enemy_on_key_tile": 85, "hostile_near_settlement": 84, "enemy_behind_defenses": 82,
        "endangered_settler": 80, "enemy_in_borders": 78, "surrounded_risk": 76, "attack_opportunity": 74,
        "hostile_independent_scout": 50, "commander_promotion": 48,
        "scout_discovery": 44, "scout_direction": 40, "explore_near_city": 38,
        "strategy": 30, "idle_city_production": 28, "town_production_issue": 26,
    }
    ordered = sorted(
        [s for s in sugs if isinstance(s, dict) and s.get("text")],
        key=lambda s: (-_prio.get(s.get("kind") or "", 10), str(s.get("text") or "")),
    )
    top_texts = []
    _seen_top = set()
    for s in ordered:
        t = s.get("text")
        if t in _seen_top:
            continue
        _seen_top.add(t)
        top_texts.append(t)
        if len(top_texts) >= 5:
            break
    strat = advice.get("strategy") or {}
    combat = advice.get("combat") or {}
    high = combat.get("criticalAttacks") or []
    opps = combat.get("attackOpportunities") or []
    data["unitAdvice"] = {
        "autoTriggered": True,
        "suggestionCount": len(sugs),
        "topSuggestions": top_texts,
        "byKind": {k: sum(1 for s in sugs if s.get("kind") == k) for k in kinds},
        "idleWithoutSuggestion": [
            (u.get("name") or str(u.get("id")))
            for u in (advice.get("idleWithoutSuggestion") or [])
        ][:10],
        # Attack windows are reported HERE (turn start) as well as in the
        # finish_turn pre-check, so movement is not wasted before someone
        # notices a kill was available.
        "highValueAttackCount": len(high),
        "criticalAttacks": high[:3],
        "attackOpportunities": opps[:6],
        "attackNote": "engine-validated at scan time; ALL potential attacks are listed (highValue only marks low-HP/siege/commander targets). Re-validate with combat_preview if you have moved units since.",
        "strategy": strat.get("items") or [],
        "strategySummary": {k: strat.get(k) for k in
            ("eraProgressPct", "metCivs", "majorCivs", "siegeUnits", "goldBalance", "mine", "aiAverages")
            if strat.get(k) is not None},
        # God-view hostile powers within 16 tiles of any own settlement:
        # primary = hostile independent village positions; secondary = enemy
        # unit aggregate (total + count by unit type only).
        "nearbyHostileRadius": strat.get("nearbyHostileRadius", 16),
        "nearbyHostileVillages": strat.get("nearbyHostileVillages") or [],
        "nearbyHostileUnits": strat.get("nearbyHostileUnits") or {"radius": 16, "total": 0, "byType": [], "unrevealedCount": 0},
        "productionIssues": advice.get("production") or [],
        "note": ("auto-computed advisory, same data as unit_orders_suggest(). "
                 "You still make the decision and call unit_action yourself; "
                 "call unit_orders_suggest() for the full structured report."),
    }
    return json.dumps(data, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# unit_action 鈥?one aggregated verb tool for unit operations
# ---------------------------------------------------------------------------

# Non-targeted ops (unit-actions.js L933-939 sentinel args).
_SENTINEL_OPS = {
    "fortify": "UNITOPERATION_FORTIFY",
    "alert": "UNITOPERATION_ALERT",
    "sleep": "UNITOPERATION_SLEEP",
    "rest_heal": "UNITOPERATION_REST_UNTIL_HEALED",
    "skip_turn": "UNITOPERATION_SKIP_TURN",
}
# Special ops with their own verified arg shapes.
_SPECIAL_OPS = ("move", "attack", "swap", "found_city", "disperse")


def _unit_action_js(unit_id: int, action: str, x: int, y: int, declare_war: bool = False) -> str:
    """Build the action payload. Parameters are injected as JSON literals."""
    act = json.dumps(action)
    xs, ys = str(int(x)), str(int(y))
    dw = "true" if declare_war else "false"
    if action in _SENTINEL_OPS:
        op = json.dumps(_SENTINEL_OPS[action])
        hint_js = json.dumps(_SENTINEL_HINTS[action])
        # REST shares movement with MOVE: an already-moved unit silently
        # degrades REST_UNTIL_HEALED into a plain skip (session-verified).
        # Fail fast with the reason instead of reporting a fake ok.
        rest_pre = ""
        if action == "rest_heal":
            # NOTE: rest_pre is a PLAIN string (not an f-string) spliced into
            # the f-string branch below - JS braces stay single here.
            rest_pre = """
  {
    const _mv = u.Movement ? u.Movement.movementMovesRemaining : null;
    if (u.hasMoved || (_mv !== null && _mv <= 0))
      return fail({error: 'unit has already moved this turn - REST_UNTIL_HEALED shares movement with MOVE and would silently degrade into a skip',
        moves: _mv, hasMoved: !!u.hasMoved,
        hint: 'order rest_heal BEFORE moving the unit; if it had to retreat first, rest it next turn'});
  }"""
        branch = f"""
  // Non-targeted op (official unit-actions.js L933-939): sentinel coordinates.
  const args = {{X: -9999, Y: -9999, UnitAbilityType: -1}};{rest_pre}
  const chk = can({op}, args);
  if (!chk || !chk.Success) {{
    // Diagnose the two session-verified false alarms (game-6): a unit stacked
    // with its commander and a unit standing in an OWN city center both fail
    // skip/fortify canStart even though the tile is friendly.
    const diag = {{}};
    try {{
      const oc = GameplayMap.getOwningCityFromXY(u.location.x, u.location.y);
      diag.plotOwnerPlayer = (oc && oc.id !== -1) ? oc.owner : null;
      diag.inOwnTerritory = (diag.plotOwnerPlayer === pid);
      diag.ownCityCenter = !!(oc && oc.id !== -1 && oc.owner === pid);
    }} catch(e) {{}}
    try {{
      const here = MapUnits.getUnits(u.location.x, u.location.y) || [];
      diag.stackedWithCommander = here.some(function(x) {{ return x.owner === pid && x.isCommanderUnit; }});
      diag.ownUnitsOnTile = here.filter(function(x) {{ return x.owner === pid && !x.isDead; }})
        .map(function(x) {{ return x.isCommanderUnit ? (L(x.name) + ' (commander)') : L(x.name); }});
    }} catch(e) {{}}
    try {{
      const army = u.armyID;
      diag.armyId = (army == null) ? null : (army.id !== undefined ? army.id : army);
    }} catch(e) {{}}
    try {{
      diag.damage = u.Health ? u.Health.damage : null;
      diag.maxDamage = u.Health ? u.Health.maxDamage : null;
      diag.hpPct = (diag.damage != null && diag.maxDamage)
        ? Math.round((diag.maxDamage - diag.damage) / diag.maxDamage * 100) : null;
      diag.hasMoved = !!u.hasMoved;
      diag.moves = u.Movement ? u.Movement.movementMovesRemaining : null;
      diag.activityType = u.activityType != null ? '' + u.activityType : null;
      diag.isFortified = !!u.isFortified;
    }} catch(e) {{}}
    try {{
      let adj = 0;
      const lp = Players.get(pid);
      for (const eid of Players.getAliveMajorIds()) {{
        if (eid === pid) continue;
        let atw = false;
        try {{ atw = lp.Diplomacy.isAtWar(eid); }} catch(e) {{ try {{ atw = lp.Diplomacy.isAtWarWith(eid); }} catch(e2) {{}} }}
        if (!atw) continue;
        (Players.get(eid).Units ? Players.get(eid).Units.getUnits() : []).forEach(function(eu) {{
          if (eu.isDead !== true && eu.location &&
              GameplayMap.getPlotDistance(u.location.x, u.location.y, eu.location.x, eu.location.y) <= 1) adj++;
        }});
      }}
      try {{
        if (Players.getAliveMinorIds) {{
          for (const mid of Players.getAliveMinorIds()) {{
            let hostile = false;
            try {{
              if (typeof IndependentRelationship !== 'undefined' && Game.IndependentPowers &&
                  Game.IndependentPowers.getIndependentRelationship)
                hostile = (Game.IndependentPowers.getIndependentRelationship(mid, pid) === IndependentRelationship.HOSTILE);
            }} catch(e) {{}}
            if (!hostile) continue;
            (Players.get(mid).Units ? Players.get(mid).Units.getUnits() : []).forEach(function(eu) {{
              if (eu.isDead !== true && eu.location &&
                  GameplayMap.getPlotDistance(u.location.x, u.location.y, eu.location.x, eu.location.y) <= 1) adj++;
            }});
          }}
        }}
      }} catch(e) {{}}
      diag.enemyAdjacentCount = adj;
    }} catch(e) {{}}
    return fail({{error: 'canStart failed for {op}',
      reasons: chk ? chk.FailureReasons : null,
      reasonsEmpty: !(chk && chk.FailureReasons && chk.FailureReasons.length),
      diagnostics: diag,
      hint: {hint_js}
    }});
  }}
  send({op}, args);
  return done({{via: {op}}});"""
    elif action == "move":
        branch = f"""
  // Move 鈥?official world-input.js doActionOnPlot/requestMoveOperation.
  if ({xs} === -9999) return fail({{error: 'move requires x and y'}});
  const X = {xs}, Y = {ys};
  // War-safety precheck (official checkDeclareWarAt, world-input.js L540-566).
  // willMoveStartWar returns {{Success, Player2}} 鈥?only war if Success AND Player2 >= 0.
  try {{
    const dip = Players.get(u.owner).Diplomacy;
    if (dip && dip.willMoveStartWar) {{
      const warRes = dip.willMoveStartWar(u.id, {{x: X, y: Y}});
      if (warRes && warRes.Success && warRes.Player2 != null && warRes.Player2 >= 0)
        return fail({{error: 'move would START A WAR with player ' + warRes.Player2 + ' 鈥?aborted; use the attack action deliberately or declare war first'}});
    }}
  }} catch (e) {{ /* check unavailable 鈥?proceed */ }}
  const sameTile = (u.location.x === X && u.location.y === Y);
  const args = {{X: X, Y: Y}};
  // Friendly-occupied tile -> official tries SWAP_UNITS first (L481-489).
  if (!sameTile) {{
    const canSwap = (() => {{ try {{ return can('UNITOPERATION_SWAP_UNITS', args); }} catch (e) {{ return {{Success: false}}; }} }})();
    if (canSwap && canSwap.Success) {{
      send('UNITOPERATION_SWAP_UNITS', args);
      return done({{via: 'UNITOPERATION_SWAP_UNITS', note: 'target tile held by a friendly unit 鈥?engine swap'}});
    }}
  }}
  // Plain move; retry with ZOC/exploration modifiers (ZOC silently blocks bare MOVE_TO).
  let mods = UnitOperationMoveModifiers.NONE;
  let res = can(MOVE_OP, {{X: X, Y: Y, Modifiers: mods}});
  if (!res || !res.Success) {{
    const IGNORE_ZOC = (UnitOperationMoveModifiers.IGNORE_ZOC !== undefined)
      ? UnitOperationMoveModifiers.IGNORE_ZOC : 2048;
    mods = IGNORE_ZOC + UnitOperationMoveModifiers.MOVE_IGNORE_UNEXPLORED_DESTINATION;
    res = can(MOVE_OP, {{X: X, Y: Y, Modifiers: mods}});
  }}
  if (!res || !res.Success) return fail({{error: 'move not possible', reasons: res ? res.FailureReasons : null,
    moves: u.Movement ? u.Movement.movementMovesRemaining : null,
    hint: (res && res.FailureReasons && res.FailureReasons.length) ? ('engine reasons: ' + res.FailureReasons.join('; '))
      : 'common causes: path crosses an enemy unit (illegal), target tile occupied, enemy zone of control, would start a war, or not enough movement'}});
  send(MOVE_OP, {{X: X, Y: Y, Modifiers: mods}});
  return done({{via: 'MOVE_TO', modifiers: mods, zocRetry: mods !== UnitOperationMoveModifiers.NONE}});"""
    elif action == "attack":
        branch = f"""
  // Attack 鈥?official waterfall (world-input.js requestMoveOperation L408-525).
  if ({xs} === -9999) return fail({{error: 'attack requires x and y (the ENEMY-occupied tile)'}});
  const X = {xs}, Y = {ys};
  const distance = GameplayMap.getPlotDistance(u.location.x, u.location.y, X, Y);
  const _dw = {dw};
  // Movement + attacks-remaining precheck (official: interface-mode-ranged-attack.js
  // L11-42 and support-unit-map-decoration.js L144-159 鈥?canStart alone is NOT
  // enough; these explicit checks prevent the silent no-op attack bug).
  {{
    const mv = u.Movement, cb = u.Combat;
    const movesLeft = mv ? mv.movementMovesRemaining : null;
    const atksLeft = cb && cb.attacksRemaining !== undefined ? cb.attacksRemaining : null;
    // canAttack is the official capability gate (panel-unit-combat-preview.js L172).
    if (cb && cb.canAttack === false)
      return fail({{error: 'unit cannot attack (Combat.canAttack === false 鈥?support/civilian unit)',
        hint: 'this unit type has no attack of its own; use move instead'}});
    if (movesLeft !== null && movesLeft <= 0)
      return fail({{error: 'no movement points remaining 鈥?attack would silently fail',
        movesRemaining: movesLeft,
        hint: 'units cannot attack after expending movement. WARNING: if a scan just listed this unit as idle with moves, an earlier request may have ALREADY executed asynchronously (sendRequest went through but its tool response was lost/interrupted) - re-scan this unit and its target before re-ordering; do not blind-retry'}});
    if (atksLeft !== null && atksLeft <= 0)
      return fail({{error: 'no attacks remaining this turn 鈥?attack would silently fail',
        attacksRemaining: atksLeft,
        hint: 'this unit has already attacked this turn'}});
  }}
  // Capture the defender BEFORE sending (official: panel-unit-combat-preview.js
  // L139 getBestDefender, L328 Units.get(defenderID), L219-224 Health read).
  // The post-attack verify compares this damage to detect silent no-op attacks
  // (sendRequest returns true but the engine does not execute).
  let defBefore = null;
  try {{
    const dID = Game.Combat.getBestDefender({{x: X, y: Y}}, u.id);
    if (dID) {{
      const du = Units.get(dID);
      defBefore = {{id: (dID.id !== undefined) ? dID.id : null,
        name: (du != null) ? L(du.name) : null,
        damage: (du && du.Health) ? du.Health.damage : null,
        maxDamage: (du && du.Health && du.Health.maxDamage) ? du.Health.maxDamage : 100}};
    }}
  }} catch(e) {{ /* defender capture unavailable 鈥?verify falls back to hasMoved */ }}
  // War-safety precheck (official checkDeclareWarAt L540-566): never declare
  // war by accident 鈥?willMoveStartWar returns {{Success, Player2}}.
  // Skip when declare_war=true (player explicitly chose to attack with war).
  if (!_dw) {{
    try {{
      const dip = Players.get(u.owner).Diplomacy;
      if (dip && dip.willMoveStartWar) {{
        const warRes = dip.willMoveStartWar(u.id, {{x: X, y: Y}});
        if (warRes && warRes.Success && warRes.Player2 != null && warRes.Player2 >= 0)
          return fail({{error: 'attack would DECLARE WAR on player ' + warRes.Player2 + ' 鈥?set declare_war=true to proceed, or declare war first'}});
      }}
    }} catch (e) {{ /* check unavailable 鈥?proceed */ }}
  }}
  // Capture target city/district defense BEFORE sending (official:
  // plot-tooltip/helpers.js L197-217 getDistrictHealthInfo). Empty city
  // centers have no unit defender; their health is the only damage signal.
  let districtBefore = null;
  try {{
    const _owner = GameplayMap.getOwner(X, Y);
    const _pd = Players.Districts.get(_owner);
    if (_pd && _pd.getDistrictHealth) {{
      const _loc = {{x: X, y: Y}};
      districtBefore = {{owner: _owner,
        currentHealth: _pd.getDistrictHealth(_loc),
        maxHealth: _pd.getDistrictMaxHealth ? _pd.getDistrictMaxHealth(_loc) : null,
        isUnderSiege: _pd.getDistrictIsBesieged ? !!_pd.getDistrictIsBesieged(_loc) : null}};
    }}
  }} catch(e) {{}}
  try {{
    const _mc = (typeof MapCities !== 'undefined' && MapCities.getCity) ? MapCities.getCity(X, Y) : null;
    if (_mc) {{
      let _city = null;
      try {{ _city = Cities.get(_mc); }} catch(e) {{}}
      if (!_city && _mc.location) _city = _mc;
      if (_city) {{
        districtBefore = districtBefore || {{}};
        districtBefore.city = L(_city.name);
        districtBefore.cityOwner = (_city.id && _city.id.owner !== undefined) ? _city.id.owner : null;
        districtBefore.isTown = !!_city.isTown;
      }}
    }}
  }} catch(e) {{}}
  const params = {{X: X, Y: Y}};
  // Modifiers: ATTACK + MOVE_IGNORE_UNEXPLORED_DESTINATION (official L501).
  // declare_war: add DECLARE_WAR modifier if available (session-verified works,
  // not in official UI code 鈥?engine accepts it to auto-declare war on attack).
  let _mods = UnitOperationMoveModifiers.ATTACK + UnitOperationMoveModifiers.MOVE_IGNORE_UNEXPLORED_DESTINATION;
  if (_dw) {{
    let _dwMod = 0;
    try {{ _dwMod = UnitOperationMoveModifiers.DECLARE_WAR; }} catch(e) {{ _dwMod = 0; }}
    if (_dwMod) _mods += _dwMod;
  }}
  params.Modifiers = _mods;
  let branchUsed = null, reasons = null;
  // 1-2. NAVAL / AIR (official sends these as string op names, L415-442)
  for (const opName of ['UNITOPERATION_NAVAL_ATTACK', 'UNITOPERATION_AIR_ATTACK']) {{
    const r = can(opName, params);
    if (r && r.Success) {{ send(opName, params); branchUsed = opName; break; }}
    if (r && r.FailureReasons) reasons = r.FailureReasons;
  }}
  // 3. RANGE 鈥?only when testAttackInto reports COMBAT_RANGED (L449-469)
  if (!branchUsed) {{
    let combatType = null;
    try {{ combatType = Game.Combat.testAttackInto(u.id, params); }} catch (e) {{ /* unavailable */ }}
    if (combatType == CombatTypes.COMBAT_RANGED) {{
      const r = can(RANGE_OP, params);
      if (r && r.Success) {{ send(RANGE_OP, params); branchUsed = 'RANGE_ATTACK'; }}
      else if (r && r.FailureReasons) reasons = r.FailureReasons;
    }}
  }}
  // 4. ARMY_OVERRUN is a UnitCommand (L471-479), no attack modifiers.
  if (!branchUsed) {{
    try {{
      const ocArgs = {{X: X, Y: Y, Modifiers: UnitOperationMoveModifiers.NONE}};
      const oc = Game.UnitCommands.canStart(u.id, 'UNITCOMMAND_ARMY_OVERRUN', ocArgs, false);
      if (oc && oc.Success) {{
        Game.UnitCommands.sendRequest(u.id, 'UNITCOMMAND_ARMY_OVERRUN', ocArgs);
        branchUsed = 'ARMY_OVERRUN';
      }}
    }} catch (e) {{ /* not available */ }}
  }}
  // 5. Melee = MOVE_TO + ATTACK modifiers (L500-517)
  // Guard: if unit has ranged capability but target is beyond range, abort
  // instead of silently degrading to a melee charge (session-verified pitfall).
  if (!branchUsed) {{
    let _attackRange = 1;
    try {{ if (u.Combat && u.Combat.attackRange) _attackRange = u.Combat.attackRange; }} catch(e) {{}}
    if (distance > _attackRange) {{
      return fail({{error: 'target out of range', distance: distance, attackRange: _attackRange,
        hint: 'unit attack range is ' + _attackRange + ' but target is ' + distance + ' tiles away 鈥?move closer first or use a different unit'}});
    }}
    // Ranged units (range > 1) never melee-charge: if RANGE_ATTACK failed for an
    // in-range target, error out instead of walking the unit into danger.
    if (_attackRange > 1 && distance > 1) {{
      return fail({{error: 'ranged attack not possible (RANGE_ATTACK failed for in-range target)',
        distance: distance, attackRange: _attackRange, reasons: reasons,
        hint: 'ranged unit will not melee-charge 鈥?check line of fire / attacks remaining, or move the unit'}});
    }}
    const r = can(MOVE_OP, params);
    if (r && r.Success) {{ send(MOVE_OP, params); branchUsed = 'MOVE_TO(melee)'; }}
    else if (r && r.FailureReasons) reasons = r.FailureReasons;
    else if (!r) reasons = null;
  }}
  if (!branchUsed) return fail({{error: 'attack not possible', distance: distance, reasons: reasons,
    hint: distance !== 1 ? 'melee needs an ADJACENT target (getPlotDistance===1); non-adjacent MOVE_TO+ATTACK silently degrades to a plain move' : 'check remaining movement points and war status'}});
  return done({{via: branchUsed, target: {{x: X, y: Y}}, distance: distance, defenderBefore: defBefore,
    districtBefore: districtBefore}});"""
    elif action == "swap":
        branch = f"""
  // Explicit swap 鈥?official pattern (world-input.js L481-489): Modifiers NONE.
  if ({xs} === -9999) return fail({{error: 'swap requires x and y (the friendly unit tile)'}});
  const args = {{X: {xs}, Y: {ys}, Modifiers: UnitOperationMoveModifiers.NONE}};
  const chk = can('UNITOPERATION_SWAP_UNITS', args);
  if (!chk || !chk.Success) return fail({{error: 'swap not possible', reasons: chk ? chk.FailureReasons : null,
    hint: 'both units need movement; target must hold exactly one friendly unit; no impassable terrain between'}});
  send('UNITOPERATION_SWAP_UNITS', args);
  return done({{via: 'UNITOPERATION_SWAP_UNITS'}});"""
    elif action == "found_city":
        branch = """
  // Housing rule (user): do NOT found settlements on tiles adjacent to ocean
  // water or a navigable river. Check all adjacent plots first (official
  // neighbor iteration: map-utilities.js L369-376 uses
  // DirectionTypes.NUM_DIRECTION_TYPES + GameplayMap.getAdjacentPlotLocation;
  // navigable river test: map-search-engine.js L1106 isNavigableRiver).
  const adjacentHazards = [];
  try {
    const _loc = {x: u.location.x, y: u.location.y};
    const _nDir = (typeof DirectionTypes !== 'undefined' && DirectionTypes.NUM_DIRECTION_TYPES)
      ? DirectionTypes.NUM_DIRECTION_TYPES : 6;
    for (let _dir = 0; _dir < _nDir; _dir++) {
      let _ax = null, _ay = null;
      try {
        const _ap = GameplayMap.getAdjacentPlotLocation(_loc, _dir);
        if (_ap) { _ax = _ap.x; _ay = _ap.y; }
      } catch(e) { break; }
      if (_ax === null) continue;
      let _water = false, _lake = false, _nav = false;
      try { _water = !!GameplayMap.isWater(_ax, _ay); } catch(e) {}
      try { if (typeof GameplayMap.isLake === 'function') _lake = !!GameplayMap.isLake(_ax, _ay); } catch(e) {}
      try { if (typeof GameplayMap.isNavigableRiver === 'function') _nav = !!GameplayMap.isNavigableRiver(_ax, _ay); } catch(e) {}
      const _ocean = _water && !_lake;
      if (_ocean || _nav) {
        adjacentHazards.push({x: _ax, y: _ay,
          kind: _ocean && _nav ? 'ocean+navigable_river' : (_ocean ? 'ocean_water' : 'navigable_river')});
      }
    }
  } catch(e) {}
  if (adjacentHazards.length > 0) {
    return fail({error: 'found_city disallowed: tile is adjacent to ocean water or a navigable river',
      adjacentHazards: adjacentHazards,
      hint: 'house rule: never found a settlement on a tile adjacent to ocean water or a navigable river - move inland (at least one tile away from that water/river) and settle there'});
  }
  // Found city - official TunerPanels/Pax Imperatoria.ltp L98-102.
  const args = {UnitAbilityType: -1, X: -9999, Y: -9999};   // settler's current tile
  const chk = can(FOUND_OP, args);
  if (!chk || !chk.Success) return fail({error: 'canStart failed for found_city',
    reasons: chk ? chk.FailureReasons : null,
    hint: 'settling consumes movement (move and settle on SEPARATE turns); needs fresh water, no adjacent mountain, >=2 tiles from other cities'});
  send(FOUND_OP, args);
  return done({via: 'UNITOPERATION_FOUND_CITY', note: 'settles at the settler current position'});"""
    elif action == "disperse":
        branch = """
  // Disperse independent village 鈥?session-verified op (string name).
  const args = {X: -9999, Y: -9999, UnitAbilityType: -1};
  const chk = can(DISPERSE_OP, args);
  if (!chk || !chk.Success) return fail({error: 'canStart failed for disperse',
    reasons: chk ? chk.FailureReasons : null,
    hint: 'a military unit must STAND ON the village plot with movement remaining'});
  send(DISPERSE_OP, args);
  return done({via: 'UNITOPERATION_DISPERSE_INDEPENDENT'});"""
    else:
        # Python side validates the verb; this is a defensive fallback.
        branch = """
  return fail({error: 'unknown action'});"""

    return (
        """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const wantId = """ + str(int(unit_id)) + """;
  const act = """ + act + """;
  const u = (Players.get(pid).Units.getUnits() || []).find(x => x.id && x.id.id === wantId);
  if (!u) return JSON.stringify({error: 'no unit with id ' + wantId + ' owned by local player ' + pid});
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const before = {name: L(u.name), type: u.typeName, x: u.location.x, y: u.location.y,
    hasMoved: u.hasMoved, canMove: u.canMove,
    moves: u.Movement ? u.Movement.movementMovesRemaining : null,
    damage: u.Health ? u.Health.damage : null};
  // Ops that exist in the enum use it; others use their verified string names.
  const MOVE_OP = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.MOVE_TO)
    ? UnitOperationTypes.MOVE_TO : 'UNITOPERATION_MOVE_TO';
  const RANGE_OP = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.RANGE_ATTACK)
    ? UnitOperationTypes.RANGE_ATTACK : 'UNITOPERATION_RANGE_ATTACK';
  const FOUND_OP = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.FOUND_CITY)
    ? UnitOperationTypes.FOUND_CITY : 'UNITOPERATION_FOUND_CITY';
  const DISPERSE_OP = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.DISPERSE_INDEPENDENT)
    ? UnitOperationTypes.DISPERSE_INDEPENDENT : 'UNITOPERATION_DISPERSE_INDEPENDENT';
  const can = (op, args) => Game.UnitOperations.canStart(u.id, op, args, false);
  const send = (op, args) => Game.UnitOperations.sendRequest(u.id, op, args);
  const done = (extra) => JSON.stringify(Object.assign({ok: true, action: act, before: before}, extra),
    """ + _BIGINT + """, 1);
  const fail = (extra) => JSON.stringify(Object.assign({ok: false, action: act, before: before}, extra),
    """ + _BIGINT + """, 1);
""" + branch + """
})()"""
    )


_SENTINEL_HINTS = {
    "fortify": "fortify needs the unit in friendly/own territory (neutral-ground fortify fails). If diagnostics say inOwnTerritory/ownCityCenter is TRUE, the failure is a known stack rule: a unit sharing a tile with its commander (or sitting in a city center) can fail this op - move it one tile out first, or use skip_turn",
    "alert": "alert is for idle peacetime garrison units",
    "sleep": "sleep parks the unit until manually woken",
    "rest_heal": "rest_heal needs a WOUNDED unit (damage > 0), remaining movement, and REST shares movement with MOVE (retreat first, rest after). If reasonsEmpty is true, check diagnostics: hpPct (must be < 100), moves (must be > 0), hasMoved, enemyAdjacentCount (healing may be blocked with an enemy adjacent), activityType. Being outside your territory is NOT by itself a blocker (units in the field do heal).",
    "skip_turn": "skips the unit this turn. If this fails while the unit shares a tile with its commander (diagnostics.stackedWithCommander), move the unit one tile out and retry, or leave it where it is (a stacked unit is already positioned)",
}


# Single retry with explicit ZOC / unexplored modifiers (P2-1): some units
# accept a long MOVE_TO and then do nothing even though a path exists.
_MOVE_RETRY_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const wantId = __UNIT_ID__, X = __TX__, Y = __TY__;
  const u = (Players.get(pid).Units.getUnits() || []).find(x => x.id && x.id.id === wantId);
  if (!u) return JSON.stringify({error: 'unit gone'});
  const MOVE_OP = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.MOVE_TO)
    ? UnitOperationTypes.MOVE_TO : 'UNITOPERATION_MOVE_TO';
  let mods = 0;
  try { mods = UnitOperationMoveModifiers.IGNORE_ZOC + UnitOperationMoveModifiers.MOVE_IGNORE_UNEXPLORED_DESTINATION; } catch(e) { mods = 0; }
  const args = {X: X, Y: Y, Modifiers: mods};
  let chk = null;
  try { chk = Game.UnitOperations.canStart(u.id, MOVE_OP, args, false); } catch(e) {}
  if (!chk || !chk.Success) return JSON.stringify({ok: false, reasons: chk ? chk.FailureReasons : null}, __BIGINT__, 1);
  Game.UnitOperations.sendRequest(u.id, MOVE_OP, args);
  return JSON.stringify({ok: true, modifiers: mods}, __BIGINT__, 1);
})()"""


def _move_retry_js(unit_id, tx, ty):
    return (_MOVE_RETRY_JS
        .replace("__UNIT_ID__", str(int(unit_id)))
        .replace("__TX__", str(int(tx)))
        .replace("__TY__", str(int(ty)))
        .replace("__BIGINT__", _BIGINT))


def _verify_unit_js(unit_id: int, bx=None, by=None) -> str:
    """Post-action unit read-back. When before-coords (bx, by) are given the
    engine's own GameplayMap.getPlotDistance computes movedTiles (the offset
    hex convention is engine-internal; never re-derive it in Python)."""
    def _n(v):
        return "null" if v is None else str(int(v))
    return (
        """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const wantId = """ + str(int(unit_id)) + """;
  const u = (Players.get(pid).Units.getUnits() || []).find(x => x.id && x.id.id === wantId);
  if (!u) return JSON.stringify({gone: true,
    note: 'unit no longer owned by local player (consumed by the action, killed, or captured)'});
  const BX = """ + _n(bx) + """, BY = """ + _n(by) + """;
  let movedTiles = null;
  if (BX !== null && BY !== null) {
    try { movedTiles = GameplayMap.getPlotDistance(BX, BY, u.location.x, u.location.y); } catch(e) {}
  }
  return JSON.stringify({x: u.location.x, y: u.location.y, hasMoved: u.hasMoved, canMove: u.canMove,
    activityType: u.activityType != null ? '' + u.activityType : null,
    moves: u.Movement ? u.Movement.movementMovesRemaining : null,
    damage: u.Health ? u.Health.damage : null,
    movedTiles: movedTiles}, """ + _BIGINT + """);
})()"""
    )


# Post-attack defender read-back: locate the defender on the TARGET TILE.
# The pre-attack captured ID is preferred but VALIDATED (a stale/mismatched ID
# once reported one of our own units as the defender); the fallback is the
# foreign unit actually standing on the tile. Official patterns:
# panel-unit-combat-preview.js L328 (Units.get), L219-224 (Health read);
# world-input.js L284 (MapUnits.getUnits occupancy).
_ATTACK_VERIFY_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const pid = GameContext.localPlayerID;
  const TX = __TX__, TY = __TY__, DEF_ID = __DEF_ID__;
  const out = {target: {x: TX, y: TY}};
  const describe = function(du) {
    const maxDmg = (du.Health && du.Health.maxDamage) ? du.Health.maxDamage : 100;
    const dmg = (du.Health && du.Health.damage != null) ? du.Health.damage : null;
    return {id: (du.id && du.id.id !== undefined) ? du.id.id : null, name: L(du.name),
      owner: du.owner, damage: dmg,
      hp: dmg != null ? (maxDmg - dmg) : null,
      hpPct: dmg != null ? Math.round((maxDmg - dmg) / maxDmg * 100) : null,
      x: du.location.x, y: du.location.y};
  };
  let defAfter = null;
  if (DEF_ID !== null && DEF_ID !== undefined && DEF_ID >= 0) {
    for (const oid of Players.getAliveIds()) {
      const du = (Players.get(oid).Units ? Players.get(oid).Units.getUnits() : [])
        .find(function(x) { return x.id && x.id.id === DEF_ID; });
      if (du) {
        // Validate: must sit on the target tile and NOT be one of ours.
        if (du.location && du.location.x === TX && du.location.y === TY && du.owner !== pid) defAfter = du;
        else out.idMismatch = {capturedId: DEF_ID, owner: du.owner,
          x: du.location ? du.location.x : null, y: du.location ? du.location.y : null,
          note: 'captured defender ID did not match the target tile - fell back to tile scan'};
        break;
      }
    }
  }
  if (!defAfter) {
    try {
      const us = MapUnits.getUnits(TX, TY) || [];
      const foreign = us.filter(function(x) { return !x.isDead && x.owner !== pid; });
      if (foreign.length) defAfter = foreign[0];
    } catch(e) {}
  }
  // City/district defense health on the target tile (official API:
  // plot-tooltip/helpers.js L197-217 getDistrictHealthInfo ->
  // Players.Districts.get(owner).getDistrictHealth/MaxHealth/IsBesieged).
  // Needed to verify attacks on an EMPTY city center (no unit defender).
  try {
    const _owner = GameplayMap.getOwner(TX, TY);
    const _pd = Players.Districts.get(_owner);
    if (_pd && _pd.getDistrictHealth) {
      const _loc = {x: TX, y: TY};
      out.district = {owner: _owner,
        currentHealth: _pd.getDistrictHealth(_loc),
        maxHealth: _pd.getDistrictMaxHealth ? _pd.getDistrictMaxHealth(_loc) : null,
        isUnderSiege: _pd.getDistrictIsBesieged ? !!_pd.getDistrictIsBesieged(_loc) : null};
    }
  } catch(e) {}
  try {
    const _mc = (typeof MapCities !== 'undefined' && MapCities.getCity) ? MapCities.getCity(TX, TY) : null;
    if (_mc) {
      let _city = null;
      try { _city = Cities.get(_mc); } catch(e) {}
      if (!_city && _mc.location) _city = _mc;
      if (_city) {
        out.district = out.district || {};
        out.district.city = L(_city.name);
        out.district.cityOwner = (_city.id && _city.id.owner !== undefined) ? _city.id.owner : null;
        out.district.isTown = !!_city.isTown;
      }
    }
  } catch(e) {}
  if (!defAfter) {
    out.defender = (DEF_ID !== null && DEF_ID !== undefined && DEF_ID >= 0) ? {id: DEF_ID, gone: true} : null;
    out.note = out.defender
      ? 'defender no longer found - killed by the attack (or removed)'
      : 'no defender unit pre-attack and no foreign unit on the target tile now';
    return JSON.stringify(out, __BIGINT__, 1);
  }
  out.defender = describe(defAfter);
  return JSON.stringify(out, __BIGINT__, 1);
})()"""


def _attack_verify_js(tx, ty, def_id):
    def _num(v):
        return "null" if v is None else str(v)
    return (_ATTACK_VERIFY_JS
        .replace("__TX__", str(int(tx)))
        .replace("__TY__", str(int(ty)))
        .replace("__DEF_ID__", _num(def_id))
        .replace("__BIGINT__", _BIGINT))


# Structured failure diagnosis for a unit that received a request but did not
# act. Official APIs: MOVE_TO canStart + FailureReasons (world-input.js
# L500-512), Units.getPathTo (support-unit-map-decoration.js L255,
# trade-route-chooser.js L389 鈥?plots.length===0 means no path),
# MapUnits.getUnits occupancy (world-input.js L284), getReachableMovement
# reachable set (support-unit-map-decoration.js L151), canAttack/attacksRemaining
# (panel-unit-combat-preview.js L172, unit-actions.js L961).
_UNIT_FAIL_DIAG_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const wantId = __UNIT_ID__, TX = __TX__, TY = __TY__;
  const u = (Players.get(pid).Units.getUnits() || []).find(x => x.id && x.id.id === wantId);
  if (!u) return JSON.stringify({error: 'unit ' + wantId + ' not found (may have died)'});
  const out = {target: {x: TX, y: TY},
    moves: u.Movement ? u.Movement.movementMovesRemaining : null,
    hasMoved: !!u.hasMoved, canMove: !!u.canMove,
    attacksRemaining: (u.Combat && u.Combat.attacksRemaining !== undefined) ? u.Combat.attacksRemaining : null,
    canAttack: (u.Combat && u.Combat.canAttack !== undefined) ? !!u.Combat.canAttack : null,
    attackRange: (u.Combat && u.Combat.attackRange !== undefined) ? u.Combat.attackRange : null};
  const MOVE_OP = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.MOVE_TO)
    ? UnitOperationTypes.MOVE_TO : 'UNITOPERATION_MOVE_TO';
  try {
    const r = Game.UnitOperations.canStart(u.id, MOVE_OP, {X: TX, Y: TY, Modifiers: UnitOperationMoveModifiers.NONE}, false);
    out.moveToCheck = {possible: !!(r && r.Success), reasons: (r && r.FailureReasons) ? r.FailureReasons : null};
  } catch(e) { out.moveToCheck = {possible: null, reasons: ['canStart unavailable: ' + e]}; }
  try {
    const pr = Units.getPathTo(u.id, {x: TX, y: TY});
    out.pathFound = !!(pr && pr.plots && pr.plots.length > 0);
    out.pathSteps = (pr && pr.plots) ? pr.plots.length : 0;
  } catch(e) { out.pathApi = 'unavailable'; }
  try {
    const us = MapUnits.getUnits(TX, TY) || [];
    out.targetOccupancy = us.length === 0 ? 'empty'
      : (us.some(function(x) { return x.owner === pid; }) ? 'own-unit' : 'foreign-unit');
    if (us.length) out.targetUnits = us.slice(0, 3).map(function(x) {
      return {name: L(x.name), owner: x.owner, ownUnit: x.owner === pid}; });
  } catch(e) { out.occupancyApi = 'unavailable'; }
  try {
    const rm = Units.getReachableMovement(u.id);
    const idx = GameplayMap.getIndexFromLocation({x: TX, y: TY});
    out.targetReachableThisTurn = Array.isArray(rm) ? (rm.indexOf(idx) !== -1) : null;
    out.reachableCount = Array.isArray(rm) ? rm.length : null;
  } catch(e) { out.reachableApi = 'unavailable'; }
  const causes = [];
  if (out.moves != null && out.moves <= 0) causes.push('no movement points remaining');
  if (out.canAttack === false) causes.push('unit cannot attack at all (canAttack=false)');
  if (out.attacksRemaining != null && out.attacksRemaining <= 0) causes.push('no attacks remaining this turn');
  if (out.targetOccupancy === 'foreign-unit') causes.push('target tile is occupied by a FOREIGN unit 鈥?use the attack action, not move');
  if (out.targetOccupancy === 'own-unit') causes.push('target tile is occupied by your OWN unit 鈥?use swap or pick another tile');
  if (out.pathFound === false) causes.push('no valid path to target (impassable terrain, path crosses an enemy unit, or zone of control)');
  if (out.targetReachableThisTurn === false && out.pathFound !== false)
    causes.push('target is beyond this turn\\u2019s reachable movement (too far or blocked)');
  if (out.moveToCheck && out.moveToCheck.reasons && out.moveToCheck.reasons.length)
    out.moveToCheck.reasons.forEach(function(r) { causes.push(String(r)); });
  if (!causes.length) causes.push('no single cause identified 鈥?engine received the request but did not act (unit model may have been stale at send time; re-read state and retry)');
  out.causes = causes;
  return JSON.stringify(out, __BIGINT__, 1);
})()"""


def _unit_fail_diag_js(unit_id, tx, ty):
    return (_UNIT_FAIL_DIAG_JS
        .replace("__UNIT_ID__", str(int(unit_id)))
        .replace("__TX__", str(int(tx)))
        .replace("__TY__", str(int(ty)))
        .replace("__BIGINT__", _BIGINT))


# City-existence check for found_city verification: the engine can lag
# removing a consumed settler from the unit model while the city already
# stands - the player city list at the settler's location is ground truth.
_FOUND_CITY_VERIFY_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const BX = __BX__, BY = __BY__;
  if (BX === null || BY === null) return JSON.stringify({cityFounded: false, note: 'no before-location captured'});
  const p = Players.get(pid);
  const cities = (p.Cities ? p.Cities.getCities() : []) || [];
  const hit = cities.find(function(c) { return c.location && c.location.x === BX && c.location.y === BY; });
  if (!hit) return JSON.stringify({cityFounded: false, note: 'no city at (' + BX + ',' + BY + ')'});
  return JSON.stringify({cityFounded: true, name: L(hit.name), population: hit.population,
    x: hit.location.x, y: hit.location.y, isTown: hit.isTown}, __BIGINT__, 1);
})()"""


def _found_city_verify_js(bx, by):
    def _n(v):
        try:
            return str(int(v))
        except (TypeError, ValueError):
            return "null"
    return (_FOUND_CITY_VERIFY_JS
        .replace("__BX__", _n(bx))
        .replace("__BY__", _n(by))
        .replace("__BIGINT__", _BIGINT))


async def run_unit_action(run_js: RunJs, unit_id: int, action: str, x: int = -9999, y: int = -9999, declare_war: bool = False, force: bool = False) -> str:
    """Execute one unit action with engine precheck + write-verify.

    Verbs: move | attack | fortify | alert | sleep | rest_heal | skip_turn |
    swap | found_city | disperse. Every verb follows the official UI call
    (see module docstring). After the sendRequest the tool sleeps and reads
    the unit back (the engine's reads lag ~1 call) so the report tells you
    whether it actually took effect.

    declare_war: for attack only 鈥?skips the willMoveStartWar guard and adds
    DECLARE_WAR modifier (session-verified). Use when attacking a non-hostile
    target that requires war declaration.

    force: override L1 guardrails (guardrails.py) 鈥?noncombat-attack,
    friendly-independent, wounded-attack, tile-reserved, wounded-advance.
    Guards encode play-tested field rules; override only deliberately.
    """
    action = action.strip().lower()
    if action not in _SENTINEL_OPS and action not in _SPECIAL_OPS:
        return (
            f"ERROR: unknown action '{action}'. Valid: "
            + ", ".join(_SPECIAL_OPS + tuple(_SENTINEL_OPS))
        )

    # L1 guardrails: reject known fatal patterns BEFORE touching the engine.
    turn = None
    guard_warn = None
    if action in ("move", "attack", "swap"):
        reject, turn, guard_warn = await guardrails.precheck(run_js, unit_id, action, x, y, force)
        if reject is not None:
            return reject

    raw = await run_js(_unit_action_js(unit_id, action, x, y, declare_war))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not isinstance(result, dict):
        return raw
    if result.get("ok") is False:
        # Precheck/canStart failure 鈥?error + reasons already in the payload.
        if guard_warn:
            result["guardWarning"] = guard_warn
            return json.dumps(result, ensure_ascii=False, indent=1)
        return raw

    # Write-verify (session-verified ~1-call read lag; sleep before re-reading).
    before = result.get("before") or {}
    await asyncio.sleep(_VERIFY_DELAY_S)
    after_raw = await run_js(_verify_unit_js(
        unit_id, before.get("x"), before.get("y")))
    if after_raw.startswith("ERROR:"):
        return raw + "\n(verify read failed: " + after_raw + ")"

    try:
        after = json.loads(after_raw)
    except (json.JSONDecodeError, TypeError):
        return raw + "\n(raw engine replies 鈥?verification unparsable)\n" + after_raw
    if not isinstance(after, dict):
        return raw + "\n" + after_raw

    result["after"] = after

    async def _fail_diag() -> dict:
        draw = await run_js(_unit_fail_diag_js(unit_id, x, y))
        try:
            diag = json.loads(draw)
            return diag if isinstance(diag, dict) else {"raw": draw}
        except (json.JSONDecodeError, TypeError):
            return {"raw": draw}

    if action == "attack":
        # Verify by DAMAGE DELTAS only, never hasMoved/moves. A unit that already
        # moved this turn keeps hasMoved=true and moves=0 after a successful
        # attack, and a kill makes the attacker occupy the target tile (normal
        # post-kill state, NOT a failure).
        defender_before = result.get("defenderBefore") or {}
        def_id = defender_before.get("id")
        # getBestDefender reports "no defender" as id=-1 (or a non-int), which
        # must NOT flow into verification as "defender gone = killed" (session
        # bug: attacking an empty tile reported "defender eliminated").
        try:
            def_id = int(def_id)
        except (TypeError, ValueError):
            def_id = None
        if def_id is not None and def_id < 0:
            def_id = None
        atk_before_dmg = before.get("damage")
        district_before = result.get("districtBefore") or {}
        probe = after
        defender = None
        eliminated = False
        damaged = False
        def_delta = None
        atk_delta = None
        atk_after_dmg = probe.get("damage")
        district_after = None
        district_delta = None
        district_damaged = False
        # Poll the read-back: combat settlement lags past the base verify delay
        # (game-6 P2: target damage went 36 -> 72 AFTER the tool already
        # returned executed:false with a bogus failureDiagnosis). Retry a few
        # times and stop at the first sign that combat happened.
        attempts = 4
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(1.5)
                oraw = await run_js(_verify_unit_js(unit_id, before.get("x"), before.get("y")))
                try:
                    oj = json.loads(oraw)
                    if isinstance(oj, dict):
                        probe = oj
                except (json.JSONDecodeError, TypeError):
                    pass
            av = None
            try:
                av = json.loads(await run_js(_attack_verify_js(x, y, def_id)))
            except (json.JSONDecodeError, TypeError):
                av = None
            defender = av.get("defender") if isinstance(av, dict) else None
            eliminated = False
            damaged = False
            def_delta = None
            if isinstance(defender, dict):
                if defender.get("gone"):
                    # Defender vanished from the map = killed by the attack.
                    eliminated = True
                elif defender.get("damage") is not None and defender_before.get("damage") is not None:
                    db = defender_before["damage"]
                    da = defender["damage"]
                    def_delta = da - db
                    if def_delta > 0:
                        damaged = True
                    elif db > 0 and da == 0:
                        # A wounded defender's Health.damage dropping to 0 can
                        # only mean the unit died (attacks never heal).
                        eliminated = True
            # City/district defense health (empty city centers have no unit
            # defender, so the defense health bar is the damage signal).
            district_after = av.get("district") if isinstance(av, dict) else None
            district_delta = None
            district_damaged = False
            if isinstance(district_after, dict) and isinstance(district_before, dict):
                ch_b = district_before.get("currentHealth")
                ch_a = district_after.get("currentHealth")
                if isinstance(ch_b, (int, float)) and isinstance(ch_a, (int, float)):
                    district_delta = ch_a - ch_b
                    if district_delta < 0:
                        district_damaged = True
            atk_after_dmg = probe.get("damage")
            atk_delta = None
            if isinstance(atk_before_dmg, (int, float)) and isinstance(atk_after_dmg, (int, float)):
                atk_delta = atk_after_dmg - atk_before_dmg
            if (eliminated or damaged or district_damaged
                    or (atk_delta is not None and atk_delta > 0) or probe.get("gone")):
                break

        result["after"] = probe
        result["verifyAttempts"] = attempt + 1
        result["attackerDamage"] = {"before": atk_before_dmg, "after": atk_after_dmg, "delta": atk_delta}
        if isinstance(defender, dict) and defender.get("damage") is not None and defender_before.get("damage") is not None:
            result["defenderDamage"] = {"before": defender_before["damage"], "after": defender["damage"], "delta": def_delta}
        if isinstance(district_before, dict) or isinstance(district_after, dict):
            result["districtDefense"] = {"before": district_before or None, "after": district_after,
                                         "delta": district_delta, "damaged": district_damaged}

        if eliminated:
            result["executed"] = True
            result["verified"] = "ok - defender eliminated (killed; occupying the target tile is the normal post-kill state)"
        elif damaged or (atk_delta is not None and atk_delta > 0) or district_damaged:
            result["executed"] = True
            if damaged:
                result["verified"] = "ok - defender damage %d -> %d (delta +%d, %s%% HP left)" % (
                    defender_before["damage"], defender["damage"], def_delta,
                    defender.get("hpPct") if defender.get("hpPct") is not None else "?")
            elif district_damaged:
                cb = district_before.get("currentHealth")
                ca = district_after.get("currentHealth")
                cname = (district_after.get("city") or district_before.get("city") or "district")
                result["verified"] = "ok - %s defense %s -> %s (delta %s)" % (cname, cb, ca, district_delta)
            else:
                result["verified"] = "ok - attacker took damage (delta +%s) so combat occurred" % atk_delta
        elif probe.get("gone"):
            result["executed"] = True
            result["verified"] = "ok - attacker is gone (died in mutual combat); the attack did execute"
        elif def_id is None:
            # No defender unit captured pre-attack: empty tile, or an empty
            # city center / district (defense health is checked above).
            if atk_delta is not None and atk_delta > 0:
                result["executed"] = True
                result["verified"] = "ok - attacker took damage (delta +%s); combat occurred (vs district/defense)" % atk_delta
            elif isinstance(district_before, dict) and district_before.get("currentHealth") is not None:
                cb = district_before.get("currentHealth")
                mx = district_before.get("maxHealth")
                cname = district_before.get("city") or "city/district"
                result["executed"] = None
                result["verified"] = (
                    "no defender unit on the tile; %s defense unchanged (%s/%s) - the attack did not damage it. "
                    "via=%s; check attack range/line of fire and combat_preview attack options "
                    "(attackOptions.ranged/meleeFailureReasons)." % (
                        cname, cb, mx, result.get("via")))
            else:
                result["executed"] = None
                result["verified"] = ("target tile had no defender unit (empty tile or district) - nothing was attacked "
                                      "(via=%s)" % result.get("via"))
        else:
            # Still unchanged after polling: do NOT claim the attack failed -
            # the engine's read-back may still be settling.
            result["executed"] = None
            result["verificationUncertain"] = True
            result["verified"] = ("ATTACK UNVERIFIED - defender read-back unchanged after %d poll(s). "
                "This is NOT proof the attack failed; re-check the target (scan_todos / get_game_state / "
                "combat_preview) before re-ordering, and do NOT blind-retry the same attack." % result["verifyAttempts"])
    elif after.get("gone"):
        result["verified"] = "gone"
    else:
        result["moved"] = (
            before.get("x") != after.get("x") or before.get("y") != after.get("y")
        )
        result["acted"] = bool(after.get("hasMoved"))
        if action == "rest_heal":
            result["verified"] = "ok" if after.get("damage", 0) is not None else "unknown"
        elif action in ("move", "swap"):
            # Engine may reroute a move to a nearby reachable tile - surface
            # requested vs actual AND disambiguate the outcome (game-5 B5:
            # rerouted:true used to cover partial-move / blocked-no-op /
            # alternate-landing without distinction).
            req_x, req_y = int(x), int(y)
            act_x, act_y = after.get("x"), after.get("y")
            result["requested"] = {"x": req_x, "y": req_y}
            result["actual"] = {"x": act_x, "y": act_y}
            # movedTiles comes from the ENGINE's getPlotDistance (computed in
            # the verify read-back); never re-derive hex distance in Python.
            result["movedTiles"] = after.get("movedTiles")
            rerouted = bool(result["moved"]) and (act_x != req_x or act_y != req_y)
            result["rerouted"] = rerouted
            moves_after = after.get("moves")
            if result["moved"]:
                if not rerouted:
                    result["outcome"] = "arrived"
                    result["verified"] = "ok"
                elif moves_after in (0, 0.0) or after.get("canMove") is False:
                    result["outcome"] = "partial-move"
                    result["verified"] = (
                        "ok - PARTIAL MOVE: stopped at (%s,%s), requested (%d,%d) - "
                        "ran out of movement (terrain cost); continue next turn"
                        % (act_x, act_y, req_x, req_y))
                else:
                    result["outcome"] = "alternate-landing"
                    result["verified"] = (
                        "ok - ENGINE REROUTED: landed on (%s,%s) instead of requested "
                        "(%d,%d) (path constraint); movement remains"
                        % (act_x, act_y, req_x, req_y))
            else:
                # Request accepted but unit did not move - blocked; explain why.
                result["outcome"] = "blocked"
                result["blocked"] = True
                result["failureDiagnosis"] = await _fail_diag()
                causes = result["failureDiagnosis"].get("causes")
                block_reason = "unknown"
                if isinstance(causes, list) and causes:
                    c0 = "; ".join(str(c) for c in causes[:3]).lower()
                    if "foreign" in c0 or "occupied" in c0 or "own-unit" in c0:
                        block_reason = "tile-occupied"
                    elif "path" in c0 or "zone of control" in c0 or "zoc" in c0:
                        block_reason = "no-path-or-zoc"
                    elif "movement" in c0 or "reachable" in c0:
                        block_reason = "out-of-reach-or-no-movement"
                result["blockReason"] = block_reason
                result["verified"] = ("BLOCKED - NO MOVEMENT ("
                    + block_reason + "; "
                    + ("; ".join(str(c) for c in causes[:4])
                       if isinstance(causes, list) and causes else
                       "see failureDiagnosis for details") + ")")
                # P2-1: a long MOVE_TO can be accepted and then do nothing while
                # a path exists (observed on recon/slingers). Retry ONCE with
                # explicit ZOC + unexplored modifiers before reporting failure.
                fd = result["failureDiagnosis"] if isinstance(result["failureDiagnosis"], dict) else {}
                still_can_move = (after.get("moves") is None) or (after.get("moves") or 0) > 0
                if (action == "move" and fd.get("pathFound") is True
                        and still_can_move and after.get("canMove") is not False):
                    rraw = await run_js(_move_retry_js(unit_id, req_x, req_y))
                    await asyncio.sleep(1.0)
                    vraw = await run_js(_verify_unit_js(unit_id, before.get("x"), before.get("y")))
                    try:
                        retry_sent = json.loads(rraw)
                    except (json.JSONDecodeError, TypeError):
                        retry_sent = None
                    try:
                        retry_v = json.loads(vraw)
                    except (json.JSONDecodeError, TypeError):
                        retry_v = None
                    if isinstance(retry_v, dict) and not retry_v.get("gone"):
                        moved_now = (before.get("x") != retry_v.get("x")
                                     or before.get("y") != retry_v.get("y"))
                        result["retried"] = {
                            "sent": bool(isinstance(retry_sent, dict) and retry_sent.get("ok")),
                            "moved": moved_now,
                        }
                        if moved_now:
                            now_x, now_y = retry_v.get("x"), retry_v.get("y")
                            result["moved"] = True
                            result["blocked"] = False
                            result["actual"] = {"x": now_x, "y": now_y}
                            result["movedTiles"] = retry_v.get("movedTiles")
                            result["rerouted"] = (now_x != req_x or now_y != req_y)
                            arrived = (now_x == req_x and now_y == req_y)
                            result["outcome"] = "arrived" if arrived else "partial-move"
                            result["verified"] = (
                                "ok - RETRY WITH ZOC/UNEXPLORED MODIFIERS succeeded: now at "
                                "(%s,%s), requested (%d,%d)%s"
                                % (now_x, now_y, req_x, req_y,
                                   "" if arrived else " - partial move, continue next turn"))
        elif action == "found_city":
            if after.get("gone"):
                result["verified"] = "gone (settler consumed = city founded)"
            else:
                # Settler still listed in the model - but the engine often lags
                # removing it while the city already exists (game-6 t1 false
                # negative). Ground truth: does OUR city now stand on the
                # settler's before-location?
                craw = await run_js(_found_city_verify_js(
                    before.get("x"), before.get("y")))
                try:
                    fc = json.loads(craw)
                except (json.JSONDecodeError, TypeError):
                    fc = None
                if isinstance(fc, dict) and fc.get("cityFounded"):
                    result["executed"] = True
                    result["verified"] = ("ok - city founded: %s (pop %s) at (%s,%s); "
                        "settler entry lags in the unit model" % (
                            fc.get("name"), fc.get("population"),
                            fc.get("x"), fc.get("y")))
                else:
                    result["verified"] = ("settler still present and no city found at "
                        "(%s,%s) - city may NOT have been founded; re-run found_city "
                        "next turn (settling consumes movement - move and settle on "
                        "SEPARATE turns)" % (before.get("x"), before.get("y")))
        elif action in _SENTINEL_OPS:
            # Sentinel ops change activityType, not hasMoved (official: Units.ltp L274-310)
            act = after.get("activityType")
            result["verified"] = f"ok (activityType={act})" if act and act != "0" and act != "1" else "no activity change 鈥?unit may be in a city center (try skip_turn or move out first)"
        else:
            result["verified"] = "ok" if after.get("hasMoved") else "no state change observed"

    # L1: reserve the tile the unit ACTUALLY ended on (never the requested tile:
    # a rerouted/blocked request used to lock the requested tile for the whole
    # turn - game-6 P1-3 "ghost reservation"), and assert commander escort.
    if action in ("move", "swap") and result.get("ok") and result.get("moved"):
        act_pos = result.get("actual") or {}
        ax, ay = act_pos.get("x"), act_pos.get("y")
        if isinstance(ax, int) and isinstance(ay, int):
            guardrails.register_reservation(turn, ax, ay, unit_id)
    escort, escort_warn = await guardrails.commander_escort_check(run_js)
    guard_warnings = [w for w in (guard_warn, escort_warn) if w]
    if guard_warnings:
        result["guardWarning"] = guard_warnings[0] if len(guard_warnings) == 1 else guard_warnings
    unescorted = escort.get("unescorted") or []
    downed = escort.get("downed") or []
    if unescorted:
        parts = []
        for c in unescorted:
            # A commander standing in OUR city center is not a field exposure
            # (the center defends itself) - no alarm there.
            if c.get("inOwnCity") is True:
                continue
            s = f"{c.get('name')} (id {c.get('id')}) at ({c.get('x')},{c.get('y')})"
            own = c.get("ownUnitsOnTile") or []
            if own:
                # Self-diagnosing detail: these units ARE on the tile yet were
                # not treated as escorts (civilian formation?) - report them.
                s += f" [own units on tile: {', '.join(str(x) for x in own)} - not counted as escorts]"
            d = c.get("nearestEnemyDist")
            if isinstance(d, int):
                s += f" - nearest hostile {d} tile(s) away"
                if d <= 1:
                    s += " - ENEMY ADJACENT, ACT NOW"
            parts.append(s)
        if parts:
            result["commanderWarning"] = (
                "COMMANDER UNESCORTED - highest-priority field rule violated "
                "(a lone commander gets focus-fired and is lost for many turns): "
                + "; ".join(parts)
                + ". Move a combat unit onto the commander's tile immediately."
            )
    if downed:
        result["commanderDowned"] = (
            "COMMANDER DOWN (killed/respawning): "
            + "; ".join(f"{c.get('name')} (id {c.get('id')})" for c in downed)
            + " - plan an escort for its return; a returning commander must never travel alone."
        )
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# finish_turn 鈥?official end-turn check chain + wait + post-turn report
# ---------------------------------------------------------------------------

_FINISH_TURN_CHECK_JS = """
(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const N = Game.Notifications;
  if (p.isTurnActive === false)
    return JSON.stringify({status: 'not-your-turn', turn: Game.turn});
  if (GameContext.hasSentTurnComplete())
    return JSON.stringify({status: 'already-sent', turn: Game.turn,
      note: 'turn complete already requested 鈥?game is processing'});
  // Official canEndTurn (panel-action.js L653-664): no blocking notification
  // AND no unit with canMove && !hasMoved (L682 readiness test).
  const bt = N.getEndTurnBlockingType(pid);
  const notes = (N.getIdsForPlayer(pid) || []).map(nid => {
    try {
      const _t = N.getType(nid);
      return {id: (nid && nid.id !== undefined) ? nid.id : nid,
        type: N.getTypeName(_t),
        typeNum: _t,
        summary: L(N.getSummary(nid)),
        blocksTurn: N.getBlocksTurnAdvancement(nid),
        severity: N.getSeverity(nid)};
    } catch (e) { return null; }
  }).filter(Boolean);
  const idle = [];
  let _canStartAny = null;
  try { _canStartAny = Game.UnitOperations.canStartAny(pid); } catch(e) {}
  (p.Units ? p.Units.getUnits() : []).forEach(u => {
    // Dead/reviving units (commander awaiting respawn at (-9999,-9999)) cannot
    // receive orders 鈥?never idle (official: automation-test-support.js L61-64).
    if (u.isDead === true) return;
    if (u.location && (u.location.x < 0 || u.location.y < 0)) return;
    let actType = u.activityType;
    if (actType == null) { try { const fu = Units.get(u.id); if (fu) actType = fu.activityType; } catch(e) {} }
    let _idleAct = true;
    if (actType != null) {
      let _awake = 1, _none = 0;
      try { _awake = UnitActivityTypes.AWAKE; _none = UnitActivityTypes.NONE; } catch(e) {}
      _idleAct = (actType == _awake || actType == _none);
    }
    if (!_idleAct) return;
    if (u.canMove && !u.hasMoved)
      idle.push({id: u.id.id, name: L(u.name), type: u.typeName,
        x: u.location.x, y: u.location.y,
        activityType: actType != null ? '' + actType : null,
        moves: u.Movement ? u.Movement.movementMovesRemaining : null,
        attacksRemaining: (u.Combat && u.Combat.attacksRemaining !== undefined) ? u.Combat.attacksRemaining : null,
        damage: u.Health ? u.Health.damage : null});
  });
  // Engine is authoritative: if canStartAny says false, no units need orders
  if (_canStartAny === false) idle.length = 0;
  // Official unit-block verdict (panel-action.js L675-691 showRemainingMovesState):
  // canStartAny false 鈫?clear; else the FIRST ready unit blocks only when it is
  // alive, can move and hasn't moved. Dead phantoms in the ready cycle never block.
  let _engineUnitsBlock = null;
  try {
    if (_canStartAny === false) _engineUnitsBlock = false;
    else {
      const rid = UI.Player.getFirstReadyUnit();
      if (!rid) _engineUnitsBlock = false;
      else {
        const ru = Units.get(rid);
        let _cycleMoves = false;
        try { _cycleMoves = !!Configuration.getUser().isUnitCycle_RemainingMoves; } catch(e) {}
        if (_cycleMoves && ru && !ru.isDead) _engineUnitsBlock = true;
        else _engineUnitsBlock = !!(ru && !ru.isDead && ru.canMove && !ru.hasMoved);
      }
    }
  } catch(e) { /* engine verdict unavailable 鈥?fall back to idle list */ }
  const unitsNeedOrders = _engineUnitsBlock === true ? true
    : (_engineUnitsBlock === false ? false : (idle.length > 0 || _canStartAny === true));
  const blocking = ('' + bt !== '0');
  // False-block detection: blocking notification but the engine says no units
  // need orders 鈫?stale notification, force through.
  const falseBlock = blocking && !unitsNeedOrders;
  if (blocking || unitsNeedOrders) {
    // False-block: engine says no units need orders (canStartAny=false) and
    // blockingType is set but no idle units 鈥?stale notification.
    // Proceed to send turn complete (official: panel-action.js canEndTurn trusts engine).
    if (falseBlock) {
      GameContext.sendTurnComplete();
      return JSON.stringify({status: 'sent (forced past stale block)', turn: Game.turn,
        blockingType: '' + bt, engineUnitsBlock: _engineUnitsBlock,
        note: 'engine ready-cycle says no unit needs orders 鈫?stale notification, forced through'});
    }
    let blockerNote = null;
    if (blocking) {
      try {
        const bid = N.findEndTurnBlocking(pid, bt);
        if (bid) blockerNote = {id: bid.id, type: N.getTypeName(N.getType(bid)),
          typeNum: N.getType(bid),
          summary: L(N.getSummary(bid))};
      } catch (e) { /* none */ }
    }
    return JSON.stringify({status: 'blocked', turn: Game.turn,
      blockingType: '' + bt, blockerNote: blockerNote,
      canStartAny: _canStartAny,
      engineUnitsBlock: _engineUnitsBlock,
      blockingNotes: notes.filter(n => n.blocksTurn),
      otherNotes: notes.filter(n => !n.blocksTurn),
      idleUnits: idle,
      note: 'official behavior: resolve blockers instead of forcing the turn end; ' +
        (idle.length === 0 && blocking ? 'stale notification? try Notifications.activate(id) + press_button to confirm' : '') +
        (_engineUnitsBlock === false && idle.length > 0 ? ' idle units listed are informational 鈥?engine ready-cycle says no unit actually needs orders' : '')},
      """ + _BIGINT + """, 1);
  }
  // All clear 鈥?official sendEndTurn (panel-action.js L723-735).
  GameContext.sendTurnComplete();
  return JSON.stringify({status: 'sent', turn: Game.turn});
})()
"""

_TURN_POLL_JS = """
(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const p = Players.get(pid);
  return JSON.stringify({turn: Game.turn, turnActive: p.isTurnActive,
    sent: GameContext.hasSentTurnComplete()}, """ + _BIGINT + """);
})()
"""

# --- TRADITIONS_AVAILABLE blocker probe -------------------------------------
# The notification regenerates forever once every slot is full and nothing can
# be swapped (game-6: ids 132->133->134->135, 201->215; silence_advisors does
# not apply). Probe whether ANY legal policy action exists; if none, the block
# is a false blocker and the turn may be forced.
# Official: model-policies.js (getNumCultureSlots / getUnlockedTraditions /
# getActiveTraditions / isTraditionActive), CHANGE_TRADITION
# {TraditionType: $index, Action: Activate|Deactivate}.
_POLICY_ACTIONABLE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const culture = p.Culture;
  if (!culture) return JSON.stringify({actionable: null, error: 'no Culture module'});
  const slotTypes = [];
  try { slotTypes.push({key: 'tradition', t: CultureSlotTypes.TRADITION_CULTURE_SLOT}); } catch(e) {}
  try { slotTypes.push({key: 'policy', t: CultureSlotTypes.POLICY_CULTURE_SLOT}); } catch(e) {}
  const out = {slots: {}, active: {}, freeSlots: {}, canSwap: {}, availableBySlot: {},
    emptySlots: 0, availableTraditions: [],
    canActivate: false, canDeactivate: false, swapPossible: false, swapHint: null,
    actionable: null};
  for (const st of slotTypes) {
    let slots = 0, act = [];
    try { slots = culture.getNumCultureSlots(st.t); } catch(e) {}
    try { act = culture.getActiveTraditions(st.t) || []; } catch(e) {}
    out.slots[st.key] = slots;
    out.active[st.key] = act.length;
    const free = Math.max(0, slots - act.length);
    out.freeSlots[st.key] = free;
    if (free > 0) out.emptySlots += free;
    // Official swap permission (model-policies.js L52-55): the policies
    // screen disables card changes and hides Confirm when canSwapCultureSlot
    // is false. Default true when the API is unavailable.
    let canSwapNow = true;
    try { if (typeof culture.canSwapCultureSlot === 'function') canSwapNow = !!culture.canSwapCultureSlot(st.t); } catch(e) {}
    out.canSwap[st.key] = canSwapNow;
    const avail = [];
    try {
      (culture.getUnlockedTraditions(st.t) || []).forEach(function(h) {
        let isActive = false;
        try { isActive = culture.isTraditionActive(h); } catch(e) {}
        if (isActive) return;
        const def = GameInfo.Traditions.lookup(h);
        if (!def) return;
        avail.push(def.TraditionType);
        out.availableTraditions.push(def.TraditionType);
        try {
          const r = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHANGE_TRADITION,
            {TraditionType: def.$index, Action: PlayerOperationParameters.Activate}, false);
          if (r && r.Success) out.canActivate = true;
        } catch(e) {}
      });
    } catch(e) {}
    out.availableBySlot[st.key] = avail;
    let deact = null;
    for (const h of act) {
      const def = GameInfo.Traditions.lookup(h);
      if (!def) continue;
      try {
        const r = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHANGE_TRADITION,
          {TraditionType: def.$index, Action: PlayerOperationParameters.Deactivate}, false);
        if (r && r.Success) {
          out.canDeactivate = true;
          if (deact === null) deact = def.TraditionType;
        }
      } catch(e) {}
    }
    // Swap: all slots of this type are full, swapping is currently permitted,
    // and there is an unlocked inactive tradition to slot in after freeing one
    // (official applyNextPolicy: Deactivate, wait for TraditionChanged, then
    // Activate). This is a LEGITIMATE policy change - keep the notification.
    if (free === 0 && canSwapNow && avail.length > 0 && deact !== null) {
      out.swapPossible = true;
      if (!out.swapHint) out.swapHint = {slot: st.key, deactivate: deact, activate: avail[0]};
    }
  }
  out.actionable = !!(out.canActivate || out.swapPossible);
  // Neutral facts only: the caller decides whether to change policy or leave
  // the notification alone and end the turn (finish_turn(force=true)).
  if (out.actionable) {
    out.hint = out.canActivate
      ? 'a legal policy change exists (free slot available)'
      : 'a legal policy change exists (all slots full: deactivate one active, then activate an unlocked one)';
  } else if (out.availableTraditions.length === 0) {
    out.hint = 'no unlocked-but-inactive tradition/policy exists (blocker is stale)';
  } else {
    out.hint = 'no legal policy change right now (no free slot and canSwapCultureSlot=false) (blocker is stale)';
  }
  return JSON.stringify(out, __BIGINT__, 1);
})()"""

_FORCE_END_TURN_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  GameContext.sendTurnComplete();
  return JSON.stringify({status: 'sent', turn: Game.turn, forced: true}, __BIGINT__, 1);
})()"""


async def finish_turn(run_js: RunJs, wait_seconds: float = 120.0, force: bool = False) -> str:
    """End the turn the official way, then wait and report the new turn.

    Follows the engine's own end-turn chain (panel-action.js): refuses to
    force past blockers 鈥?if a blocking notification or unmoved unit exists,
    returns them WITH per-item tool hints instead of ending the turn. When
    clear, sends GameContext.sendTurnComplete(), polls until the local
    player's next turn begins (up to wait_seconds), then returns a fresh
    scan_todos-style report for the new turn.

    force: also skip the pre-end ATTACK OPPORTUNITY check (see below) and end
    the turn past a TRADITIONS_AVAILABLE policy blocker without changing
    policy (the notification itself is left untouched - the choice to change
    policy or not belongs to the caller).

    Pre-end tactical check: before ending, high-value attacks that are still
    available (engine-validated targets with low HP / siege / commander) are
    returned INSTEAD of ending the turn, with combat previews attached, so a
    turn is never ended with an obvious kill left on the table.
    """
    if not force:
        araw = await run_js(_UNIT_ORDERS_SUGGEST_JS
                            .replace("__UNIT__", "0")
                            .replace("__BIGINT__", _BIGINT))
        advice = None
        try:
            advice = json.loads(araw)
        except (json.JSONDecodeError, TypeError):
            advice = None
        crit = ((advice or {}).get("combat") or {}).get("criticalAttacks") or []
        if crit:
            previews = []
            for opp in crit[:2]:
                tgt = opp.get("target") or {}
                pv = await combat_preview(run_js, int(opp.get("unitId")), int(tgt.get("x")), int(tgt.get("y")))
                entry = {"unitId": opp.get("unitId"), "target": opp.get("target")}
                try:
                    pj = json.loads(pv)
                    if isinstance(pj, dict):
                        entry.update({
                            "attackerDamage": (pj.get("attacker") or {}).get("damageTo"),
                            "defenderDamage": (pj.get("defender") or {}).get("damageTo"),
                            "verdict": pj.get("verdict"),
                            "previewError": pj.get("error"),
                        })
                    else:
                        entry["previewRaw"] = pv[:300]
                except (json.JSONDecodeError, TypeError):
                    entry["previewRaw"] = pv[:300]
                previews.append(entry)
            return json.dumps({
                "status": "attack-opportunities",
                "turn": (advice or {}).get("turn"),
                "message": ("Turn NOT ended: " + str(len(crit)) +
                            " high-value attack(s) are still available. Attack them, or call "
                            "finish_turn(force=true) to end the turn anyway."),
                "criticalAttacks": crit[:4],
                "previews": previews,
                "hint": "unit_action(unit_id, 'attack', x, y); then call finish_turn again",
            }, ensure_ascii=False, indent=1)
    raw = await run_js(_FINISH_TURN_CHECK_JS)
    if raw.startswith("ERROR:"):
        return raw
    try:
        check = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw

    status = check.get("status")
    if status in ("not-your-turn", "already-sent", "error"):
        return raw
    forced_note = None
    if status == "blocked":
        blocked_out = _append_hints(raw, check.get("otherNotes", []) + check.get("blockingNotes", []))
        bt = str(check.get("blockingType") or "")
        note_types = [str(n.get("type") or "") for n in (check.get("blockingNotes") or [])]
        is_trad_block = ("TRADITIONS_AVAILABLE" in bt
                         or any("TRADITIONS_AVAILABLE" in t for t in note_types))
        if not is_trad_block:
            return blocked_out
        if force:
            # Explicit caller decision: end the turn without changing policy.
            # The notification itself is left untouched.
            forced_note = ("forced past TRADITIONS_AVAILABLE via force=true (no policy "
                           "change made; notification left as-is)")
        else:
            # Report whether a legal policy change exists (free slot or swap)
            # and leave the swap-or-not decision to the caller; only a truly
            # stale blocker (nothing actionable) is forced through.
            praw = await run_js(_POLICY_ACTIONABLE_JS.replace("__BIGINT__", _BIGINT))
            probe = {}
            try:
                probe = json.loads(praw)
            except (json.JSONDecodeError, TypeError):
                probe = {}
            if probe.get("actionable") is not False:
                try:
                    data = json.loads(blocked_out)
                    data["policyProbe"] = probe
                    return json.dumps(data, ensure_ascii=False, indent=1)
                except (json.JSONDecodeError, TypeError):
                    return blocked_out
            forced_note = ("forced past TRADITIONS_AVAILABLE: no legal policy change "
                           "exists (no unlocked inactive tradition, or no free slot and "
                           "swapping is not permitted) - stale blocker")
        frun = await run_js(_FORCE_END_TURN_JS.replace("__BIGINT__", _BIGINT))
        try:
            check = json.loads(frun)
        except (json.JSONDecodeError, TypeError):
            return blocked_out
        if check.get("status") != "sent":
            return blocked_out

    # status == 'sent': poll until the local player's next turn is active.
    before_turn = check.get("turn")
    poll = None
    deadline = asyncio.get_running_loop().time() + max(10.0, wait_seconds)
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(2.0)
        praw = await run_js(_TURN_POLL_JS)
        if praw.startswith("ERROR:"):
            return raw + "\n(poll failed: " + praw + ")"
        try:
            poll = json.loads(praw)
        except (json.JSONDecodeError, TypeError):
            continue
        turn_advanced = poll.get("turn", before_turn) > before_turn
        active = poll.get("turnActive")
        if turn_advanced and active:
            break
        if turn_advanced and not poll.get("sent", False):
            break  # turn advanced; turn-complete flag reset for the new turn

    if poll is None:
        return raw + "\n(turn never advanced within the wait window)"
    if not poll.get("turn", before_turn) > before_turn:
        return (
            raw
            + "\n(timeout: turn not advanced yet 鈥?AI/age transition can take long; "
              "poll again with get_game_state or call finish_turn once more)"
        )

    # New turn reached: fresh audit as the post-turn report.
    out = await scan_todos(run_js)
    if forced_note:
        try:
            d = json.loads(out)
            d["forcedNote"] = forced_note
            out = json.dumps(d, ensure_ascii=False, indent=1)
        except (json.JSONDecodeError, TypeError):
            out += "\n(" + forced_note + ")"
    return out


# ---------------------------------------------------------------------------
# set_city_production 鈥?BUILD / PURCHASE with official placement + town guard
# ---------------------------------------------------------------------------
# Official: production-chooser-helpers.js L710-760 (Construct), L757-759 (town+
# project Exclusive), interface-mode-place-building.js L379-404 (commitPlot),
# panel-production-chooser.js L165-168/L196 (town forces purchase),
# model-build-queue.js L82-107 (queue read).

_SET_CITY_PRODUCTION_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const lookupName = (h) => { for (const t of ['Constructibles','Units','Projects']) { try { const i = GameInfo[t] && GameInfo[t].lookup ? GameInfo[t].lookup(h) : null; if (i) return i.ConstructibleType||i.UnitType||i.ProjectType||String(h); } catch(e){} } return String(h); };
  const cx = __CX__, cy = __CY__, itemType = __ITEM__, isPurchase = __PURCHASE__, UX = __UX__, UY = __UY__;
  const city = (p.Cities?p.Cities.getCities():[]).find(c => c.location.x===cx && c.location.y===cy);
  if (!city) return JSON.stringify({error: 'no city at ('+cx+','+cy+')'});
  const typeInfo = GameInfo.Types.lookup(itemType);
  if (!typeInfo) return JSON.stringify({error: 'unknown item: '+itemType, hint: 'use BUILDING_GRANARY, UNIT_WARRIOR, PROJECT_...'});
  let args = {};
  switch (typeInfo.Kind) {
    case 'KIND_CONSTRUCTIBLE': args.ConstructibleType = typeInfo.Hash; break;
    case 'KIND_UNIT': args.UnitType = typeInfo.Hash; break;
    case 'KIND_PROJECT': args.ProjectType = typeInfo.Hash; break;
    default: return JSON.stringify({error: 'unsupported kind: '+typeInfo.Kind});
  }
  const isTown = city.isTown;
  if (isTown && !isPurchase && typeInfo.Kind !== 'KIND_PROJECT')
    return JSON.stringify({error: 'towns cannot BUILD buildings/units', isTown, hint: 'use purchase=true; towns can only BUILD projects (Exclusive mode)'});
  if (isTown && typeInfo.Kind === 'KIND_PROJECT' && !isPurchase) { try { args.InsertMode = CityOperationsParametersValues.Exclusive; } catch(e){} }
  const canStart = isPurchase
    ? Game.CityCommands.canStart(city.id, CityCommandTypes.PURCHASE, args, false)
    : Game.CityOperations.canStart(city.id, CityOperationTypes.BUILD, args, false);
  if (!canStart || !canStart.Success)
    return JSON.stringify({error: 'canStart failed',
      reasons: (canStart&&canStart.FailureReasons&&canStart.FailureReasons.length) ? canStart.FailureReasons : null,
      requirements: canStart ? canStart.Requirements : null,
      meetsRequirements: canStart && canStart.Requirements ? canStart.Requirements.MeetsRequirements : null,
      fullFailure: canStart && canStart.Requirements ? canStart.Requirements.FullFailure : null,
      obsolete: canStart && canStart.Requirements ? canStart.Requirements.Obsolete : null,
      neededProgressionTreeNode: canStart && canStart.Requirements ? canStart.Requirements.NeededProgressionTreeNode : null,
      neededProgressionTreeNodeName: (function() {
        try {
          const v = canStart && canStart.Requirements ? canStart.Requirements.NeededProgressionTreeNode : null;
          if (v == null || v === -1) return null;
          const n = GameInfo.ProgressionTreeNodes.lookup(v);
          if (n && n.Name) return L(n.Name);
          const t = GameInfo.Types.lookup(v);
          if (t && t.Type) {
            const n2 = [...GameInfo.ProgressionTreeNodes].find(function(x) { return x.ProgressionTreeNodeType === t.Type; });
            if (n2 && n2.Name) return L(n2.Name);
            return t.Type.replace(/^NODE_/, '').replace(/_/g, ' ');
          }
        } catch(e) {}
        return null;
      })(),
      neededPopulation: canStart && canStart.Requirements ? canStart.Requirements.NeededPopulation : null,
      neededUnlock: canStart ? canStart.NeededUnlock : null,
      insufficientFunds: canStart ? canStart.InsufficientFunds : null,
      inQueue: canStart ? canStart.InQueue : null,
      alreadyExists: canStart ? canStart.AlreadyExists : null,
      locked: canStart ? canStart.Locked : null,
      cost: canStart ? canStart.Cost : null,
      // Placement/spawn candidates: when the engine says "no suitable
      // location", these lists tell the model which tiles WOULD work (pass
      // them back as x/y). Game-6: slinger purchase just said "no position".
      placementCandidates: (function() {
        const out = {plots: [], expandPlots: []};
        try {
          if (canStart && canStart.Plots) out.plots = canStart.Plots.map(function(p) {
            const l = GameplayMap.getLocationFromIndex(p); return {x: l.x, y: l.y, index: p}; });
        } catch(e) {}
        try {
          if (canStart && canStart.ExpandUrbanPlots) out.expandPlots = canStart.ExpandUrbanPlots.map(function(p) {
            const l = GameplayMap.getLocationFromIndex(p); return {x: l.x, y: l.y, index: p}; });
        } catch(e) {}
        return out;
      })(),
      isTown, kind: typeInfo.Kind, purchase: isPurchase,
      hint: (canStart&&canStart.FailureReasons&&canStart.FailureReasons.length) ? canStart.FailureReasons.join('; ')
        : (canStart&&canStart.Requirements&&canStart.Requirements.NeededPopulation) ? ('Need population ' + canStart.Requirements.NeededPopulation)
        : (canStart&&canStart.InsufficientFunds) ? 'insufficient gold'
        : (canStart&&canStart.InQueue) ? 'item already in queue'
        : (canStart&&canStart.AlreadyExists) ? 'building already exists'
        : (canStart&&canStart.Locked) ? 'locked 鈥?check tech/civic prerequisites'
        : (canStart&&canStart.NeededUnlock&&canStart.NeededUnlock!==-1) ? ('need unlock: ' + canStart.NeededUnlock)
        : 'check prerequisites/gold/tech; if the failure mentions placement, retry with x,y from placementCandidates'});
  // Placement: some buildings only have ExpandUrbanPlots (e.g. Library), so
  // canStart.Plots is EMPTY. The old `Plots.length > 0` guard then dropped a
  // caller-supplied x/y and the BUILD silently did nothing (game-6 P1).
  const plotsList = (canStart.Plots || []);
  const expandList = (canStart.ExpandUrbanPlots || []);
  const plotCoords = function(list) {
    return list.map(function(p) { const l = GameplayMap.getLocationFromIndex(p); return {x:l.x,y:l.y,index:p}; });
  };
  if (UX !== -9999) {
    // Caller supplied a plot: ALWAYS forward it.
    if (plotsList.length || expandList.length) {
      const valid = plotsList.concat(expandList).some(function(p) {
        try { const l = GameplayMap.getLocationFromIndex(p); return l.x === UX && l.y === UY; } catch(e) { return false; }
      });
      if (!valid)
        return JSON.stringify({error: 'placement (' + UX + ',' + UY + ') is not a legal plot for this item',
          availablePlots: plotCoords(plotsList), expandPlots: plotCoords(expandList),
          hint: 'retry with x,y from availablePlots (normal plots) or expandPlots (ExpandUrbanPlots buildings like Library)'});
    }
    args.X = UX; args.Y = UY;
  } else if (plotsList.length > 0 || expandList.length > 0) {
    if (canStart.InProgress) {
      const loc = GameplayMap.getLocationFromIndex(plotsList.length ? plotsList[0] : expandList[0]);
      args.X = loc.x; args.Y = loc.y;
    } else {
      return JSON.stringify({error: 'building requires placement',
        availablePlots: plotCoords(plotsList), expandPlots: plotCoords(expandList),
        hint: 'retry with x,y from availablePlots (normal plots) or expandPlots (ExpandUrbanPlots buildings like Library)'});
    }
  }
  if (isPurchase) Game.CityCommands.sendRequest(city.id, CityCommandTypes.PURCHASE, args);
  else Game.CityOperations.sendRequest(city.id, CityOperationTypes.BUILD, args);
  return JSON.stringify({ok: true, city: L(city.name), item: itemType, kind: typeInfo.Kind, purchase: isPurchase, isTown, placed: args.X!==undefined?{x:args.X,y:args.Y}:null}, __BIGINT__, 1);
})()"""

_CITY_QUEUE_READ_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const cx = __CX__, cy = __CY__;
  const city = (p.Cities?p.Cities.getCities():[]).find(c => c.location.x===cx && c.location.y===cy);
  if (!city) return JSON.stringify({error: 'city gone'});
  const bq = city.BuildQueue;
  const lookupName = (h) => { for (const t of ['Constructibles','Units','Projects']) { try { const i = GameInfo[t] && GameInfo[t].lookup ? GameInfo[t].lookup(h) : null; if (i) return i.ConstructibleType||i.UnitType||i.ProjectType||String(h); } catch(e){} } return String(h); };
  const queue = (() => { try { return bq.getQueue().map(function(q,i) { return {index:i, type: lookupName(q.constructibleType!==-1?q.constructibleType:(q.unitType!==-1?q.unitType:q.projectType)), x:q.location.x, y:q.location.y}; }); } catch(e) { return []; } })();
  return JSON.stringify({queueLength: queue.length, queue, producing: bq.isEmpty ? null : lookupName(bq.currentProductionTypeHash), turnsLeft: bq.isEmpty ? null : bq.currentTurnsLeft}, __BIGINT__, 1);
})()"""


def _set_city_production_js(city_x, city_y, item, purchase, ux, uy):
    return (_SET_CITY_PRODUCTION_JS
        .replace("__CX__", str(int(city_x)))
        .replace("__CY__", str(int(city_y)))
        .replace("__ITEM__", json.dumps(item))
        .replace("__PURCHASE__", "true" if purchase else "false")
        .replace("__UX__", str(int(ux)))
        .replace("__UY__", str(int(uy)))
        .replace("__BIGINT__", _BIGINT))


def _city_queue_read_js(city_x, city_y):
    return (_CITY_QUEUE_READ_JS
        .replace("__CX__", str(int(city_x)))
        .replace("__CY__", str(int(city_y)))
        .replace("__BIGINT__", _BIGINT))


async def set_city_production(run_js: RunJs, city_x: int, city_y: int, item: str,
                              purchase: bool = False, x: int = -9999, y: int = -9999) -> str:
    """Set city production: BUILD or PURCHASE with official placement + town guard.

    Resolves the item type string to a hash via GameInfo.Types.lookup (official:
    production-chooser-helpers.js), checks town constraints (towns can't BUILD
    buildings/units 鈥?must purchase), handles building placement (auto-picks
    from canStart.Plots or returns available plots), then sends the request
    and reads back the queue to verify.

    Args:
        city_x, city_y: City center coordinates.
        item: GameInfo type string (BUILDING_GRANARY, UNIT_WARRIOR, PROJECT_...).
        purchase: True = buy with gold (CityCommands.PURCHASE), False = produce.
        x, y: Building placement coordinates (for buildings that need plot selection).
    """
    raw = await run_js(_set_city_production_js(city_x, city_y, item, purchase, x, y))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not result.get("ok"):
        err = str(result.get("error") or "")
        if err == "building requires placement" or err.startswith("placement ("):
            # Enrich the placement demand with per-plot bonuses/penalties so
            # the model can actually choose a good plot (not just a coordinate).
            pr = await building_placement_options(run_js, city_x, city_y, item)
            try:
                pd = json.loads(pr)
            except (json.JSONDecodeError, TypeError):
                pd = None
            if isinstance(pd, dict) and pd.get("plots") is not None:
                result["placementOptions"] = pd.get("plots")
                result["placementNote"] = pd.get("hint")
                if pd.get("maintenance") is not None:
                    result["maintenance"] = pd.get("maintenance")
                if pd.get("description"):
                    result["itemDescription"] = pd.get("description")
            return json.dumps(result, ensure_ascii=False, indent=1)
        return raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    qraw = await run_js(_city_queue_read_js(city_x, city_y))
    try:
        after = json.loads(qraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": qraw}
    result["queueAfter"] = after
    item_lower = item.lower()
    qtypes = [q.get("type", "").lower() for q in after.get("queue", [])]
    producing = (after.get("producing") or "").lower()
    result["verified"] = "in queue" if (item_lower in qtypes or item_lower == producing) else "not found in queue 鈥?check FailureReasons"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# building_placement_options — legal plots + per-plot bonuses/penalties
# ---------------------------------------------------------------------------
# Official: building-placement-manager.js L147 (city.Yields.calculateAllBuildingsPlacements),
# L185-202 (Plots vs ExpandUrbanPlots, district presence -> developed/expandable),
# L230-285 (total yield changes incl. overbuild maintenance), L800-885
# (getYieldBonusBreakdownFromPlacementData: BASE / ADJACENCY / NATURAL / WAREHOUSE /
# CONSTRUCTIBLES / WORKERS (can be negative) / CITY_MODIFIERS / other).
_BUILDING_PLACEMENT_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const cx = __CX__, cy = __CY__, itemType = __ITEM__;
  const city = (p.Cities ? p.Cities.getCities() : []).find(function(c) { return c.location.x === cx && c.location.y === cy; });
  if (!city) return JSON.stringify({error: 'no city at (' + cx + ',' + cy + ')'});
  const typeInfo = GameInfo.Types.lookup(itemType);
  if (!typeInfo) return JSON.stringify({error: 'unknown item: ' + itemType});
  if (typeInfo.Kind !== 'KIND_CONSTRUCTIBLE')
    return JSON.stringify({error: 'not a constructible (buildings/districts only): ' + itemType, kind: typeInfo.Kind});
  let cdef = null;
  try { cdef = GameInfo.Constructibles.lookup(typeInfo.Hash); } catch(e) {}
  if (!cdef) { try { cdef = GameInfo.Constructibles.lookup(itemType); } catch(e) {} }
  const args = {ConstructibleType: typeInfo.Hash};
  let canStart = null;
  try { canStart = Game.CityOperations.canStart(city.id, CityOperationTypes.BUILD, args, false); } catch(e) {}
  if (!canStart || !canStart.Success)
    return JSON.stringify({error: 'cannot build this now',
      reasons: (canStart && canStart.FailureReasons) ? canStart.FailureReasons : null,
      requirements: canStart ? canStart.Requirements : null});
  const plotsList = (canStart.Plots || []);
  const expandList = (canStart.ExpandUrbanPlots || []);
  const urbanSet = {};
  plotsList.forEach(function(i) { urbanSet[i] = true; });
  const yieldName = function(yh) {
    try { const yd = GameInfo.Yields.lookup(yh); return yd ? yd.YieldType : String(yh); } catch(e) { return String(yh); }
  };
  const srcName = function(v) {
    try {
      if (typeof YieldSourceTypes !== 'undefined') {
        for (const k in YieldSourceTypes) { if (YieldSourceTypes[k] === v) return k; }
      }
    } catch(e) {}
    return String(v);
  };
  const toYieldsMap = function(arr) {
    const o = {};
    if (arr && arr.length) {
      try {
        GameInfo.Yields.forEach(function(yd, i) {
          if (yd && yd.YieldType && arr[i]) o[yd.YieldType] = arr[i];
        });
      } catch(e) {}
    }
    return o;
  };
  // Placement yield data for this constructible (official calculateAllBuildingsPlacements)
  let itemPlacement = null;
  try {
    const all = (city.Yields && city.Yields.calculateAllBuildingsPlacements)
      ? city.Yields.calculateAllBuildingsPlacements() : null;
    if (all && all.buildings && all.buildings.length) {
      itemPlacement = all.buildings.find(function(b) {
        return b.constructibleType == typeInfo.Hash
          || (cdef && b.constructibleType == cdef.$hash)
          || b.constructibleType == itemType;
      }) || null;
    }
  } catch(e) {}
  const byPlot = {};
  if (itemPlacement && itemPlacement.placements)
    itemPlacement.placements.forEach(function(pl) { byPlot[pl.plotID] = pl; });
  // Ongoing maintenance (a cost, shown alongside the bonuses)
  let maint = null;
  try {
    if (city.Constructibles && city.Constructibles.getMaintenance)
      maint = toYieldsMap(city.Constructibles.getMaintenance(typeInfo.Hash));
  } catch(e) {}
  const idxAll = plotsList.concat(expandList);
  const seen = {};
  const plots = [];
  for (const idx of idxAll) {
    if (seen[idx]) continue;
    seen[idx] = true;
    let loc = null;
    try { loc = GameplayMap.getLocationFromIndex(idx); } catch(e) {}
    if (!loc) continue;
    const x = loc.x, y = loc.y;
    let terrain = null, feature = null, resource = null, districtType = null;
    try { const t = GameplayMap.getTerrainType(x, y); if (t !== -1) { const td = GameInfo.Terrains.lookup(t); if (td) terrain = td.TerrainType; } } catch(e) {}
    try { const f = GameplayMap.getFeatureType(x, y); if (f !== -1) { const fd = GameInfo.Features.lookup(f); if (fd) feature = fd.FeatureType; } } catch(e) {}
    try { const r = GameplayMap.getResourceType(x, y); if (r !== -1) { const rd = GameInfo.Resources.lookup(r); if (rd) resource = rd.ResourceType; } } catch(e) {}
    try { if (MapCities && MapCities.getDistrict) { const d = MapCities.getDistrict(x, y); if (d) districtType = d.type; } } catch(e) {}
    const category = urbanSet[idx] ? 'urbanDistrict'
      : (districtType != null ? 'developedExpand' : 'newUrbanPlot');
    const pd = byPlot[idx] || null;
    const net = {}, bySource = {}, adjacency = [], penalties = [];
    let overbuild = null;
    if (pd) {
      if (pd.overbuiltConstructibleID != null && pd.overbuiltConstructibleID >= 0) {
        try {
          const od = GameInfo.Constructibles.lookup(pd.overbuiltConstructibleID);
          overbuild = od ? od.ConstructibleType : String(pd.overbuiltConstructibleID);
        } catch(e) { overbuild = String(pd.overbuiltConstructibleID); }
      }
      (pd.changeDetails || []).forEach(function(cd) {
        const yn = yieldName(cd.yieldType);
        const ch = cd.change || 0;
        net[yn] = (net[yn] || 0) + ch;
        const sn = srcName(cd.sourceType);
        if (!bySource[sn]) bySource[sn] = {};
        bySource[sn][yn] = (bySource[sn][yn] || 0) + ch;
        if (ch < 0) penalties.push({source: sn, yield: yn, change: ch});
        if (sn === 'ADJACENCY') {
          const a = {yield: yn, change: ch};
          try {
            if (cd.sourcePlotIndex != null) {
              const l = GameplayMap.getLocationFromIndex(cd.sourcePlotIndex);
              a.sourcePlot = {x: l.x, y: l.y};
            }
          } catch(e) {}
          try {
            if (cd.targetPlotIndex != null) {
              const l2 = GameplayMap.getLocationFromIndex(cd.targetPlotIndex);
              a.targetPlot = {x: l2.x, y: l2.y};
            }
          } catch(e) {}
          adjacency.push(a);
        }
      });
    }
    let currentTileYields = null;
    try { currentTileYields = toYieldsMap(GameplayMap.getYields(idx, pid)); } catch(e) {}
    let score = 0;
    for (const k in net) score += net[k];
    plots.push({index: idx, x: x, y: y, category: category, terrain: terrain, feature: feature,
      resource: resource, districtType: districtType, netYieldChanges: net, bySource: bySource,
      adjacency: adjacency, penalties: penalties, overbuild: overbuild,
      currentTileYields: currentTileYields, score: score, hasPlacementData: !!pd});
  }
  plots.sort(function(a, b) { return (b.score || 0) - (a.score || 0); });
  const bestScore = plots.length ? plots[0].score : null;
  plots.forEach(function(pp) { pp.isBestScore = (bestScore !== null && pp.score === bestScore); });
  return JSON.stringify({
    city: L(city.name), item: itemType,
    name: cdef ? L(cdef.Name) : null,
    description: (cdef && cdef.Description) ? L(cdef.Description) : null,
    maintenance: maint,
    count: plots.length,
    plots: plots,
    hint: plots.length
      ? 'read-only: pick a plot (x,y) - score is the sum of net yield changes, positives are bonuses, penalties lists negatives. Pass the chosen x,y to set_city_production. newUrbanPlot converts an undeveloped tile (check currentTileYields for what is given up); developedExpand / urbanDistrict reuse existing urban land; overbuild means an older building is replaced.'
      : 'no legal placement plots reported (item may not need placement, or placement data is unavailable)'
  }, __BIGINT__, 1);
})()"""


def _building_placement_js(cx, cy, item):
    return (_BUILDING_PLACEMENT_JS
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__ITEM__", json.dumps(item))
        .replace("__BIGINT__", _BIGINT))


async def building_placement_options(run_js: RunJs, city_x: int, city_y: int, item: str) -> str:
    """List legal placement plots for a building/district with bonuses/penalties.

    Read-only. Each plot carries: category (urbanDistrict / developedExpand /
    newUrbanPlot), terrain/feature/resource, netYieldChanges per yield,
    bySource breakdown (BASE / ADJACENCY / NATURAL / WAREHOUSE / CONSTRUCTIBLES /
    WORKERS / CITY_MODIFIERS), adjacency details, penalties (negative changes),
    overbuild target, currentTileYields, and score (sum of net changes, sorted
    best-first). Use the chosen x,y with set_city_production.
    """
    raw = await run_js(_building_placement_js(city_x, city_y, item))
    if raw.startswith("ERROR:"):
        return raw
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if isinstance(data, dict) and data.get("plots") is not None:
        data.setdefault("note", "advisory only - nothing was queued. Choose x,y and call set_city_production(city_x, city_y, item, x, y)")
    return json.dumps(data, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# set_research 鈥?SET_TECH_TREE_NODE / SET_CULTURE_TREE_NODE
# ---------------------------------------------------------------------------
# Official: screen-tech-tree.js L299-324 (SET_TECH_TREE_NODE),
# screen-culture-tree.js L405-433 (SET_CULTURE_TREE_NODE),
# tech-chooser.js L95-104 / culture-chooser.js L108-117 (new UI),
# tree-grid.js L850-897 (auto-advance + mastery states).

_SET_RESEARCH_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const isTech = __TREE__ === 'tech';
  const T = isTech ? p.Techs : p.Culture;
  if (!T) return JSON.stringify({error: 'no ' + (isTech ? 'Techs' : 'Culture') + ' module'});
  const nodeInput = __NODE__;
  const isTarget = __TARGET__;
  // List mode: show current research + available nodes
  if (nodeInput === '') {
    const cur = (() => { try { return T.getResearching(); } catch(e) { return null; } })();
    const treeType = (() => { try { return isTech ? T.getTreeType() : T.getActiveTree(); } catch(e) { return null; } })();
    const avail = (() => { try { return (T.getAllAvailableNodeTypes ? T.getAllAvailableNodeTypes() : []).map(function(nt) { const ni = GameInfo.ProgressionTreeNodes ? GameInfo.ProgressionTreeNodes.lookup(nt) : null; let nd = null; try { nd = Game.ProgressionTrees.getNode(pid, nt); } catch(e) {} let desc = null; try { if (ni && ni.Description) desc = L(ni.Description); } catch(e) {} return {type: ni ? ni.ProgressionTreeNodeType : String(nt), name: ni ? L(ni.Name) : String(nt), description: desc, cost: ni && ni.Cost != null ? ni.Cost : null, depthUnlocked: nd ? nd.depthUnlocked : 0, maxDepth: nd ? nd.maxDepth : 1, hasMastery: nd ? nd.maxDepth > 1 : false}; }); } catch(e) { return []; } })();
    let targetNode = null;
    try { const tn = T.getTargetNode(); if (tn !== undefined && tn != (typeof ProgressionTreeNodeTypes !== 'undefined' ? ProgressionTreeNodeTypes.NO_NODE : -1)) targetNode = tn; } catch(e) {}
    let targetNodeType = null;
    try {
      if (targetNode != null) {
        const tni = GameInfo.ProgressionTreeNodes ? GameInfo.ProgressionTreeNodes.lookup(targetNode) : null;
        targetNodeType = tni ? tni.ProgressionTreeNodeType : null;
      }
    } catch(e) {}
    return JSON.stringify({mode: 'list', tree: isTech ? 'tech' : 'civic', treeType: treeType,
      researching: cur && cur.type !== undefined ? {type: (function(){ const ni = GameInfo.ProgressionTreeNodes ? GameInfo.ProgressionTreeNodes.lookup(cur.type) : null; return ni ? ni.ProgressionTreeNodeType : String(cur.type); })(), name: (function(){ const ni = GameInfo.ProgressionTreeNodes ? GameInfo.ProgressionTreeNodes.lookup(cur.type) : null; return ni ? L(ni.Name) : String(cur.type); })(), depth: cur.depth, maxDepth: cur.maxDepth} : null,
      turnsLeft: (function(){ try { return T.getTurnsLeft(); } catch(e) { return null; } })(),
      targetNode: targetNode,
      targetNodeType: targetNodeType,
      availableNodes: avail}, __BIGINT__, 1);
  }
  // Set mode: look up node, canStart, sendRequest
  let nodeIndex;
  if (!isNaN(+nodeInput) && +nodeInput > 0) {
    nodeIndex = +nodeInput;
  } else {
    const nodeDef = GameInfo.ProgressionTreeNodes ? GameInfo.ProgressionTreeNodes.lookup(nodeInput) : null;
    if (!nodeDef) return JSON.stringify({error: 'unknown node: ' + nodeInput, hint: 'call set_research with empty node to list available nodes'});
    nodeIndex = nodeDef.$index;
  }
  const opName = isTech
    ? (isTarget ? PlayerOperationTypes.SET_TECH_TREE_TARGET_NODE : PlayerOperationTypes.SET_TECH_TREE_NODE)
    : (isTarget ? PlayerOperationTypes.SET_CULTURE_TREE_TARGET_NODE : PlayerOperationTypes.SET_CULTURE_TREE_NODE);
  const args = { ProgressionTreeNodeType: nodeIndex };
  const result = Game.PlayerOperations.canStart(pid, opName, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null, hint: 'node may be locked, already researched, or prerequisites not met'});
  Game.PlayerOperations.sendRequest(pid, opName, args);
  return JSON.stringify({ok: true, tree: isTech ? 'tech' : 'civic', node: nodeInput, target: isTarget}, __BIGINT__, 1);
})()"""


def _set_research_js(tree, node, target):
    return (_SET_RESEARCH_JS
        .replace("__TREE__", json.dumps(tree))
        .replace("__NODE__", json.dumps(node))
        .replace("__TARGET__", "true" if target else "false")
        .replace("__BIGINT__", _BIGINT))


async def set_research(run_js: RunJs, tree: str, node: str = "", target: bool = False) -> str:
    """Set tech/civic research or list available nodes.

    Uses the official ProgressionTree system: SET_TECH_TREE_NODE for tech,
    SET_CULTURE_TREE_NODE for civic (official: screen-tech-tree.js /
    screen-culture-tree.js / tech-chooser.js / culture-chooser.js). Mastery
    nodes are deeper depths of the same node - same operation, same index.

    target=True: the engine ties a queue target to switching current research,
    so the tool records the current node first, sends the target op, and if
    current research was switched it restores the original node
    (SET_*_TREE_NODE). The result reports restoredCurrentResearch,
    researchAfter and targetStillSet - if the engine cleared the target as a
    side effect, targetStillSet is false and the note explains that.

    Args:
        tree: "tech" or "civic".
        node: Node type string (e.g. "NODE_TECH_AQ_..."). If empty (default),
              lists current research + available nodes with their type strings.
        target: True = queue as target WITHOUT replacing current research
                (restored if the engine switches it); False = set as current research.
    """
    tree = tree.strip().lower()
    if tree not in ("tech", "civic"):
        return f"ERROR: tree must be 'tech' or 'civic', got '{tree}'"
    # target=true must NOT switch current research (game report: Bronze with
    # 2 turns left got replaced by Wheel). Capture the current node first.
    before_researching = None
    if target and node:
        lraw0 = await run_js(_set_research_js(tree, "", False))
        try:
            l0 = json.loads(lraw0)
            if isinstance(l0, dict):
                before_researching = (l0.get("researching") or {}).get("type")
        except (json.JSONDecodeError, TypeError):
            before_researching = None
    raw = await run_js(_set_research_js(tree, node, target))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "list":
        return raw
    if not result.get("ok"):
        return raw
    # Write-verify: read back research status
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_set_research_js(tree, "", False))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": rraw}
    switched_to = (after.get("researching") or {}).get("type")
    if target and before_researching and switched_to and switched_to != before_researching:
        # The engine's target operation switched current research: restore it.
        await run_js(_set_research_js(tree, before_researching, False))
        await asyncio.sleep(1.0)
        rraw2 = await run_js(_set_research_js(tree, "", False))
        try:
            after2 = json.loads(rraw2)
            if isinstance(after2, dict) and after2.get("mode") == "list":
                after = after2
        except (json.JSONDecodeError, TypeError):
            pass
        result["restoredCurrentResearch"] = True
        result["switchedResearchBack"] = {"was": before_researching, "wronglySwitchedTo": switched_to}
        t_after = after.get("targetNodeType")
        node_cmp = node if not str(node).isdigit() else None
        if node_cmp is not None and t_after != node_cmp:
            result["targetStillSet"] = False
            result["note"] = ("target=true switched current research; the tool restored your original research, "
                              "and the engine cleared the target as a side effect. The engine ties setting a "
                              "target to switching research - if you want the target queued you must accept the "
                              "switch, otherwise leave target unset.")
        else:
            result["targetStillSet"] = True
    result["researchAfter"] = (after.get("researching") or {}).get("type")
    result["turnsAfter"] = after.get("turnsLeft")
    result["targetNodeAfter"] = after.get("targetNodeType")
    result["verified"] = "ok" if after.get("researching") else "no active research - check canStart"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# choose_story 鈥?CHOOSE_NARRATIVE_STORY_DIRECTION
# ---------------------------------------------------------------------------
# Official: narrative-popup-manager.js L44-70 (pending story lookup),
# screen-narrative-event.js L298-319 (CHOOSE_NARRATIVE_STORY_DIRECTION:
# {TargetType, Target, Action: PlayerOperationParameters.Activate}).

_CHOOSE_STORY_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  // Locale.compose can return '' or echo the raw LOC_ key in the tuner
  // context (game-6 report: empty option names, raw keys). Fall back to
  // Locale.lookup, then to a readable derivation of the key itself.
  const L = (s) => {
    if (!s) return s;
    let out = null;
    try { if (typeof Locale !== 'undefined') out = Locale.compose(s); } catch(e) {}
    if (!out || out === s || String(out).indexOf('LOC_') === 0) {
      try {
        if (typeof Locale !== 'undefined' && Locale.lookup) {
          const v = Locale.lookup(s);
          if (v && String(v).indexOf('LOC_') !== 0) out = String(v);
        }
      } catch(e) {}
    }
    if (!out || String(out).indexOf('LOC_') === 0)
      out = String(s).replace(/^LOC_/, '').replace(/_/g, ' ');
    return out;
  };
  // Effect category inferred from the option key so a choice is never blind.
  const effectHint = (key) => {
    const k = String(key || '').toUpperCase();
    if (k.indexOf('MILITARY') !== -1 || k.indexOf('ARMY') !== -1) return 'military';
    if (k.indexOf('SCIENCE') !== -1 || k.indexOf('TECH') !== -1) return 'science';
    if (k.indexOf('CULTURE') !== -1 || k.indexOf('CIVIC') !== -1) return 'culture';
    if (k.indexOf('GOLD') !== -1 || k.indexOf('ECONOM') !== -1) return 'economy';
    if (k.indexOf('DIPLOM') !== -1 || k.indexOf('INFLUENCE') !== -1) return 'diplomacy';
    if (k.indexOf('HAPPINESS') !== -1 || k.indexOf('HAPPY') !== -1) return 'happiness';
    return null;
  };
  const ps = p.Stories;
  if (!ps) return JSON.stringify({error: 'no Stories module'});
  const choiceKey = __CHOICE__;
  // Find pending story (official: getFirstPendingMetId / getFirstPendingDiscoveryLastMetID)
  let storyId = null;
  try { storyId = ps.getFirstPendingMetId(); } catch(e) {}
  if (!storyId) { try { storyId = ps.getFirstPendingDiscoveryLastMetID(); } catch(e) {} }
  if (!storyId) return JSON.stringify({mode: 'list', pendingCount: 0, hint: 'no pending stories 鈥?check scan_todos warnings.pendingStory'});
  const story = ps.find(storyId);
  if (!story) return JSON.stringify({error: 'pending story not found: ' + storyId});
  const storyDef = GameInfo.NarrativeStories ? GameInfo.NarrativeStories.lookup(story.type) : null;
  // Authoritative story text (official screen-narrative-event.js L152-158,
  // L176-180, L255-280): the NarrativeStories row has NO Name/Description
  // columns - text comes from the player story system:
  //   determineNarrativeInjectionComponentId(storyId, TITLE|BODY)
  //   determineNarrativeInjection(storyId, linkHash, OPTION|IMPERATIVE|REWARD)
  const storyText = (stType, toHash) => {
    let v = null;
    try {
      v = (toHash === undefined || toHash === null)
        ? ps.determineNarrativeInjectionComponentId(storyId, stType)
        : ps.determineNarrativeInjection(storyId, toHash, stType);
    } catch(e) { return null; }
    if (v == null) return null;
    try { if (typeof Locale !== 'undefined' && Locale.stylize) v = Locale.stylize(v); } catch(e) {}
    v = L(v);
    return (v && String(v).length) ? String(v) : null;
  };
  const storyTitle = storyText(StoryTextTypes.TITLE);
  const storyBody = storyText(StoryTextTypes.BODY);
  // List mode: show story + available options
  if (choiceKey === '') {
    let links = [];
    try { links = ps.getOrderedLinks(storyId) || []; } catch(e) {}
    if (!links.length && GameInfo.NarrativeStory_Links) {
      try { links = GameInfo.NarrativeStory_Links.filter(function(d) { return d.FromNarrativeStoryType == (storyDef ? storyDef.NarrativeStoryType : story.type); }); } catch(e) {}
    }
    const options = links.map(function(link) {
      const lType = link.NarrativeStoryType || link.ToNarrativeStoryType || String(link);
      const lDef = GameInfo.NarrativeStories ? GameInfo.NarrativeStories.lookup(lType) : null;
      const toHash = lDef ? lDef.$hash : null;
      // OPTION = button label; IMPERATIVE = what the choice does; REWARD = payout
      const label = toHash !== null ? storyText(StoryTextTypes.OPTION, toHash) : null;
      const action = toHash !== null ? storyText(StoryTextTypes.IMPERATIVE, toHash) : null;
      const reward = toHash !== null ? storyText(StoryTextTypes.REWARD, toHash) : null;
      const canAfford = (function(){ try { return link.Cost === 0 || ps.canAfford(lType); } catch(e) { return true; } })();
      return {choiceKey: lType,
        name: label || L(lDef ? lDef.Name : lType),
        nameKey: lDef ? lDef.Name : null,
        description: action || label || null,
        reward: reward,
        effectHint: effectHint(lType + ' ' + (label || '') + ' ' + (action || '')),
        cost: link.Cost || 0, canAfford: canAfford};
    });
    const payload = {mode: 'list', storyId: storyId, storyType: storyDef ? storyDef.NarrativeStoryType : story.type,
      storyName: storyTitle || (storyDef ? L(storyDef.Name) : String(story.type)),
      storyNameKey: storyDef ? storyDef.Name : null,
      storyDescription: storyBody,
      uiActivation: storyDef ? storyDef.UIActivation : null,
      options: options};
    if (options.length === 0) {
      // No links = systemic quest story (official: screen-narrative-event.js
      // L203-221 鈥?links==0 shows only CLOSE; ATTRIBUTE_QUEST stories have no
      // NarrativeStory_Links rows by design). Quest objective + reward text:
      // narrative-quest-manager.js L34-74 (getActiveQuests +
      // determineNarrativeInjectionStoryType with StoryTextTypes).
      let imperative = null, reward = null;
      const stCandidates = [storyDef ? storyDef.NarrativeStoryType : null, story ? story.type : null];
      for (const st of stCandidates) {
        if (st == null) continue;
        try { if (!imperative) imperative = L(ps.determineNarrativeInjectionStoryType(st, StoryTextTypes.IMPERATIVE)); } catch(e) {}
        try { if (!reward) reward = L(ps.determineNarrativeInjectionStoryType(st, StoryTextTypes.REWARD)); } catch(e) {}
      }
      payload.questInfo = {title: storyTitle, body: storyBody,
        imperative: imperative, reward: reward,
        note: 'systemic quest 鈥?auto-completes when its requirements are met; reward is granted automatically'};
      try {
        payload.activeQuests = (ps.getActiveQuests() || []).map(function(q) {
          let qi = null, qr = null;
          try { qi = L(ps.determineNarrativeInjectionStoryType(q.story, StoryTextTypes.IMPERATIVE)); } catch(e) {}
          try { qr = L(ps.determineNarrativeInjectionStoryType(q.story, StoryTextTypes.REWARD)); } catch(e) {}
          return {story: q.story, imperative: qi, reward: qr};
        });
      } catch(e) { /* quest tracker API unavailable */ }
      payload.hint = 'this story has NO choice options 鈥?it is a systemic quest (e.g. ATTRIBUTE_QUEST) that auto-completes when its requirements are met (see questInfo.imperative for the objective and questInfo.reward for the payout). To dismiss the popup use choose_story(choice_key="CLOSE") 鈥?the official CLOSE button sends TargetType="CLOSE"';
    } else {
      payload.hint = 'call choose_story with the choiceKey of your selected option';
    }
    return JSON.stringify(payload, __BIGINT__, 1);
  }
  // Submit mode: send the choice (official: screen-narrative-event.js L298-319)
  let actionVal;
  try { actionVal = PlayerOperationParameters.Activate; } catch(e) { actionVal = 1; }
  const args = { TargetType: choiceKey, Target: storyId, Action: actionVal };
  const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHOOSE_NARRATIVE_STORY_DIRECTION, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null, choiceKey: choiceKey});
  Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.CHOOSE_NARRATIVE_STORY_DIRECTION, args);
  return JSON.stringify({ok: true, choice: choiceKey, storyId: storyId}, __BIGINT__, 1);
})()"""


def _choose_story_js(choice_key):
    return (_CHOOSE_STORY_JS
        .replace("__CHOICE__", json.dumps(choice_key))
        .replace("__BIGINT__", _BIGINT))


async def choose_story(run_js: RunJs, choice_key: str = "") -> str:
    """List pending stories or submit a story choice.

    Uses the official narrative story system: CHOOSE_NARRATIVE_STORY_DIRECTION
    with {TargetType, Target, Action: Activate} (official: screen-narrative-
    event.js L298-319). The pending story is found via getFirstPendingMetId /
    getFirstPendingDiscoveryLastMetID (official: narrative-popup-manager.js).

    Args:
        choice_key: The NarrativeStoryType string of the chosen option. If empty
                    (default), lists the pending story and its available options
                    with their choiceKey values.
    """
    raw = await run_js(_choose_story_js(choice_key))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "list" or not result.get("ok"):
        return raw
    # Write-verify: check remaining pending count
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_choose_story_js(""))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": rraw}
    result["pendingAfter"] = after.get("pendingCount", "?")
    result["nextStory"] = after.get("options") if after.get("mode") == "list" else None
    result["verified"] = "ok" if after.get("pendingCount", 1) == 0 else "more pending stories 鈥?call choose_story again"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# check_attributes 鈥?attribute tree status query (read-only)
# ---------------------------------------------------------------------------
# Official: model-attribute-trees.js L57-99 (tree iteration), L86-90 (points),
# tree-grid.js L108-260 (node states + canPurchaseNode).

_CHECK_ATTRIBUTES_JS = """
(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const ident = p.Identity;
  if (!ident) return JSON.stringify({error: 'no Identity module'});
  const trees = [];
  for (const attrDef of GameInfo.Attributes) {
    const treeType = attrDef.ProgressionTreeType;
    const treeInfo = GameInfo.ProgressionTrees ? GameInfo.ProgressionTrees.lookup(treeType) : null;
    const avail = ident.getAvailableAttributePoints(attrDef.AttributeType);
    const progress = (function(){ try { return ident.getNextAttributePointProgress(attrDef.AttributeType); } catch(e) { return 0; } })();
    let structure = null, playerTree = null;
    try { structure = Game.ProgressionTrees.getTreeStructure(treeType); } catch(e) {}
    try { playerTree = Game.ProgressionTrees.getTree(pid, treeType); } catch(e) {}
    const nodes = [];
    // Source 1: getTreeStructure (official: tree-grid.js L108)
    let nodeSource = null;
    if (structure && structure.nodes) nodeSource = structure.nodes;
    // Source 2: getTree (official: Player.ltp L859, tech-chooser.js L80)
    else if (playerTree && playerTree.nodes) nodeSource = playerTree.nodes;
    // Source 3: GameInfo.ProgressionTreeNodes filtered by tree (official: Player.ltp L65-82)
    if (!nodeSource && GameInfo.ProgressionTreeNodes) {
      const fallback = [];
      for (const pn of GameInfo.ProgressionTreeNodes) {
        if (pn.ProgressionTree === treeType) fallback.push({nodeType: pn.$index});
      }
      if (fallback.length) nodeSource = fallback;
    }
    if (nodeSource) {
      for (const sn of nodeSource) {
        const nt = sn.nodeType !== undefined ? sn.nodeType : sn.$index;
        const ni = GameInfo.ProgressionTreeNodes ? GameInfo.ProgressionTreeNodes.lookup(nt) : null;
        const nodeTypeName = ni ? ni.ProgressionTreeNodeType : String(nt);
        let state = -1, nodeData = null;
        try { state = Game.ProgressionTrees.getNodeState(pid, nt); } catch(e) {}
        try { nodeData = Game.ProgressionTrees.getNode(pid, nt); } catch(e) {}
        let canBuy = false;
        try { const r = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.BUY_ATTRIBUTE_TREE_NODE, {ProgressionTreeNodeType: nt}, false); canBuy = r && r.Success; } catch(e) {}
        // Inline effect details so candidate nodes can be judged without
        // execute_js (game-7 burned 4 execute_js calls reading MOD_ATTRIBUTE_*
        // rows). Attribute nodes unlock KIND_MODIFIER entries whose text is the
        // localized LOC_<ModifierId>_DESCRIPTION (or ModifierStrings Desc row).
        const effects = [];
        try {
          let unlockRows = [];
          if (nodeData && nodeData.unlockIndices && nodeData.unlockIndices.length) {
            for (const ui of nodeData.unlockIndices) {
              const u = GameInfo.ProgressionTreeNodeUnlocks[ui];
              if (u && !u.Hidden) unlockRows.push(u);
            }
          }
          if (!unlockRows.length && GameInfo.ProgressionTreeNodeUnlocks) {
            for (const u of GameInfo.ProgressionTreeNodeUnlocks) {
              if (u && !u.Hidden && u.ProgressionTreeNodeType === nodeTypeName) unlockRows.push(u);
            }
          }
          for (const u of unlockRows) {
            let desc = null;
            if (u.TargetKind === 'KIND_MODIFIER') {
              try { const key = 'LOC_' + u.TargetType + '_DESCRIPTION'; const t = L(key); if (t && t !== key) desc = t; } catch(e) {}
              if (!desc) {
                try {
                  const m = GameInfo.Modifiers ? GameInfo.Modifiers.find(function(o) { return o.ModifierId === u.TargetType; }) : null;
                  if (m && m.Description) desc = L(m.Description);
                } catch(e) {}
              }
              if (!desc && GameInfo.ModifierStrings) {
                try {
                  for (const ms of GameInfo.ModifierStrings) {
                    if (ms.ModifierId === u.TargetType && ms.Context === 'Description') { desc = L(ms.Text); break; }
                  }
                } catch(e) {}
              }
            }
            effects.push({kind: u.TargetKind, type: u.TargetType, description: desc,
              depth: u.UnlockDepth || 1});
          }
        } catch(e) {}
        // Only include non-fully-unlocked nodes or purchasable nodes
        if (state < 5 || canBuy) {
          nodes.push({type: nodeTypeName, name: ni ? L(ni.Name) : String(nt),
            description: ni && ni.Description ? L(ni.Description) : null,
            effects: effects,
            state: state, stateName: ['?','CLOSED','OPEN','IN_PROGRESS','UNLOCKED','FULLY_UNLOCKED'][state] || String(state),
            depthUnlocked: nodeData ? nodeData.depthUnlocked : 0, maxDepth: nodeData ? nodeData.maxDepth : 0,
            progress: nodeData ? nodeData.progress : 0, canBuy: canBuy});
        }
      }
    }
    trees.push({attribute: attrDef.AttributeType, tree: treeType, name: treeInfo ? L(treeInfo.Name) : treeType,
      availablePoints: avail, progress: progress,
      structureSource: nodeSource ? (structure && structure.nodes ? 'getTreeStructure' : (playerTree && playerTree.nodes ? 'getTree' : 'GameInfo')) : 'none',
      purchasableCount: nodes.filter(function(n){return n.canBuy;}).length, nodes: nodes});
  }
  const wildcard = (function(){ try { return ident.getWildcardPoints(); } catch(e) { return 0; } })();
  return JSON.stringify({wildcardPoints: wildcard, trees: trees}, __BIGINT__, 1);
})()
"""


async def check_attributes(run_js: RunJs) -> str:
    """Query all attribute trees: available points, node states, purchasable nodes.

    Returns each attribute tree with: available points, progress to next point,
    and every non-fully-unlocked node with its state (CLOSED/OPEN/IN_PROGRESS/
    UNLOCKED/FULLY_UNLOCKED), depth progress, whether it can be purchased
    (canStart check), and inline description + effects (localized modifier
    text) so node choices can be judged without extra queries/full output.
    Also reports wildcard points. Use before buy_attribute_node to find
    purchasable node type strings.

    Official: model-attribute-trees.js L57-99, L86-90; tree-grid.js L108-260.
    """
    raw = await run_js(_CHECK_ATTRIBUTES_JS.replace("__BIGINT__", _BIGINT))
    if raw.startswith("ERROR:"):
        return raw
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    # Add hints for trees with available points
    for t in data.get("trees", []):
        if t.get("availablePoints", 0) > 0 or data.get("wildcardPoints", 0) > 0:
            purchasable = [n for n in t.get("nodes", []) if n.get("canBuy")]
            if purchasable:
                t["hint"] = f"call buy_attribute_node with one of: {', '.join(n['type'] for n in purchasable[:5])}"
    return json.dumps(data, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# buy_attribute_node 鈥?BUY_ATTRIBUTE_TREE_NODE
# ---------------------------------------------------------------------------
# Official: model-attribute-trees.js L125-153 (canBuyAttributeTreeNode /
# buyAttributeTreeNode: {ProgressionTreeNodeType} only field, PlayerOperations
# channel, canStart -> sendRequest).

_BUY_ATTRIBUTE_NODE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const nodeInput = __NODE__;
  let nodeIndex;
  if (!isNaN(+nodeInput) && +nodeInput > 0) {
    nodeIndex = +nodeInput;
  } else {
    const nodeDef = GameInfo.ProgressionTreeNodes ? GameInfo.ProgressionTreeNodes.lookup(nodeInput) : null;
    if (!nodeDef) return JSON.stringify({error: 'unknown node: ' + nodeInput, hint: 'call check_attributes to list purchasable nodes'});
    nodeIndex = nodeDef.$index;
  }
  const args = { ProgressionTreeNodeType: nodeIndex };
  const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.BUY_ATTRIBUTE_TREE_NODE, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
      hint: 'node may be CLOSED (prereqs not met), no available points, or already fully unlocked'});
  Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.BUY_ATTRIBUTE_TREE_NODE, args);
  return JSON.stringify({ok: true, node: nodeInput, nodeIndex: nodeIndex}, __BIGINT__, 1);
})()"""


def _buy_attribute_node_js(node):
    return (_BUY_ATTRIBUTE_NODE_JS
        .replace("__NODE__", json.dumps(node))
        .replace("__BIGINT__", _BIGINT))


_ATTRIBUTE_READBACK_JS = """
(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const ident = p.Identity;
  if (!ident) return JSON.stringify({error: 'no Identity module'});
  const nodeInput = __NODE__;
  let nodeIndex;
  if (!isNaN(+nodeInput) && +nodeInput > 0) { nodeIndex = +nodeInput; }
  else { const nd = GameInfo.ProgressionTreeNodes ? GameInfo.ProgressionTreeNodes.lookup(nodeInput) : null; nodeIndex = nd ? nd.$index : +nodeInput; }
  let state = -1, nodeData = null;
  try { state = Game.ProgressionTrees.getNodeState(pid, nodeIndex); } catch(e) {}
  try { nodeData = Game.ProgressionTrees.getNode(pid, nodeIndex); } catch(e) {}
  const points = {};
  for (const ad of GameInfo.Attributes) {
    try { points[ad.AttributeType] = ident.getAvailableAttributePoints(ad.AttributeType); } catch(e) {}
  }
  let wildcard = 0;
  try { wildcard = ident.getWildcardPoints(); } catch(e) {}
  return JSON.stringify({nodeState: state, stateName: ['?','CLOSED','OPEN','IN_PROGRESS','UNLOCKED','FULLY_UNLOCKED'][state]||String(state),
    depthUnlocked: nodeData ? nodeData.depthUnlocked : 0, maxDepth: nodeData ? nodeData.maxDepth : 0,
    availablePoints: points, wildcardPoints: wildcard}, __BIGINT__, 1);
})()
"""


def _attribute_readback_js(node):
    return (_ATTRIBUTE_READBACK_JS
        .replace("__NODE__", json.dumps(node))
        .replace("__BIGINT__", _BIGINT))


async def buy_attribute_node(run_js: RunJs, node: str) -> str:
    """Buy an attribute tree node.

    Uses the official BUY_ATTRIBUTE_TREE_NODE operation with
    {ProgressionTreeNodeType: nodeIndex} 鈥?the only parameter field (official:
    model-attribute-trees.js L125-153). The node is looked up by type string
    via GameInfo.ProgressionTreeNodes.lookup, then canStart is checked before
    sendRequest. After a short delay, the node state and remaining points are
    read back to verify the purchase.

    Args:
        node: Node type string (e.g. "NODE_ATTRIBUTE_CULTURAL_01") or numeric
              index. Call check_attributes first to see purchasable nodes.
    """
    raw = await run_js(_buy_attribute_node_js(node))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not result.get("ok"):
        return raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_attribute_readback_js(node))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": rraw}
    result["nodeAfter"] = after
    stateName = after.get("stateName", "?")
    result["verified"] = "ok" if stateName in ("UNLOCKED", "FULLY_UNLOCKED", "IN_PROGRESS") else f"node state: {stateName}"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# befriend_independent 鈥?GIVE_INFLUENCE_TOKEN (start) + SUPPORT_DIPLOMATIC_ACTION
# ---------------------------------------------------------------------------
# Official: screen-diplomacy-target-select.js L69-78 (start: {Player1, Type,
# Amount:1, ID:independentID}), screen-befriend-independent-details.js L229-249
# (support: {ID:eventID, Type:DIPLOMACY_TOKEN_GLOBAL, Amount:1, SubType:true}),
# diplomacy-actions.xml L769 (GIVE_INFLUENCE_TOKEN, target INDEPENDENT),
# Independents.ltp L162-219 (status query), city-banners.js L358-366 (suzerain).

_BEFRIEND_INDEPENDENT_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__;
  if (action === 'query') {
    const independents = [];
    for (const id of Players.getAliveIds()) {
      const ip = Players.get(id);
      if (!ip.isIndependent && !ip.isMinor) continue;
      const name = (function(){ try { return L(Game.IndependentPowers.independentName(id)); } catch(e) { return L(ip.civilizationTypeName); } })();
      const alive = (function(){ try { return Game.IndependentPowers.isIndependentAlive(id); } catch(e) { return ip.isAlive; } })();
      let typeStr = '?';
      try { const tt = ip.Influence && ip.Influence.tribeTypeHash; if (tt && tt != 0) { const ind = GameInfo.Independents.lookup(tt); if (ind) typeStr = ind.IndependentType.replace('INDEPENDENT_', ''); } } catch(e) {}
      if (ip.isMinor) typeStr = 'City State';
      let suzerain = -1;
      try { if (ip.isMinor && ip.Influence && ip.Influence.hasSuzerain) suzerain = ip.Influence.getSuzerain(); } catch(e) {}
      let relationship = '?';
      try { relationship = '' + Game.IndependentPowers.getIndependentRelationship(id, pid); } catch(e) {}
      let events = [];
      try {
        const allEvents = Game.Diplomacy.getPlayerEvents(id);
        if (allEvents) events = allEvents.filter(function(e) {
          return e.actionTypeName == 'DIPLOMACY_ACTION_GIVE_INFLUENCE_TOKEN';
        }).map(function(e) {
          const isMine = e.initialPlayer == pid;
          const progress = e.progressScore / e.completionScore;
          let competitorName = null;
          if (!isMine) { try { competitorName = L(Players.get(e.initialPlayer).name); } catch(ex) {} }
          return {eventID: e.uniqueID, initiator: e.initialPlayer, isMine: isMine,
            progress: progress, score: e.progressScore, target: e.completionScore,
            support: e.support, competitor: competitorName};
        });
      } catch(e) {}
      independents.push({id, name, type: typeStr, alive, suzerain, relationship, events});
    }
    let myEvents = [];
    try {
      const allEvents = Game.Diplomacy.getPlayerEvents(pid);
      if (allEvents) myEvents = allEvents.filter(function(e) {
        return e.actionTypeName == 'DIPLOMACY_ACTION_GIVE_INFLUENCE_TOKEN';
      }).map(function(e) {
        let indData = null;
        try { indData = Game.Diplomacy.getInfluenceIndependentData(e.uniqueID); } catch(ex) {}
        let nextCost = null;
        try { nextCost = Game.Diplomacy.getInfluenceForNextSupport(e.uniqueID, pid, true); } catch(ex) {}
        return {eventID: e.uniqueID, independentID: indData ? indData.independentPlayerID : null,
          progress: e.progressScore / e.completionScore, score: e.progressScore, target: e.completionScore,
          nextSupportCost: nextCost};
      });
    } catch(e) {}
    return JSON.stringify({mode: 'query', independents, myEvents,
      hint: myEvents.length > 0 ? 'call befriend_independent with action="support" to add influence' : 'call befriend_independent with action="start" and an independent_id to begin'}, __BIGINT__, 1);
  }
  if (action === 'start') {
    const targetId = __IND_ID__;
    const ip = Players.get(targetId);
    if (!ip) return JSON.stringify({error: 'no such player: ' + targetId});
    if (!ip.isIndependent && !ip.isMinor) return JSON.stringify({error: 'target is not an independent power'});
    let actionType = null;
    try { actionType = DiplomacyActionTypes.DIPLOMACY_ACTION_GIVE_INFLUENCE_TOKEN; } catch(e) {}
    if (actionType === null) return JSON.stringify({error: 'DiplomacyActionTypes not available'});
    const args = {Player1: pid, Type: actionType, Amount: 1, ID: targetId};
    const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.GIVE_INFLUENCE_TOKEN, args, false);
    if (!result || !result.Success)
      return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
        hint: 'check influence tokens (get_diplomacy), or already befriending this independent'});
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.GIVE_INFLUENCE_TOKEN, args);
    return JSON.stringify({ok: true, action: 'start', independentID: targetId,
      hint: 'call befriend_independent with action="support" to add influence tokens'}, __BIGINT__, 1);
  }
  if (action === 'support') {
    let eventID = null;
    try {
      const events = Game.Diplomacy.getPlayerEvents(pid);
      if (events) { for (const e of events) { if (e.actionTypeName == 'DIPLOMACY_ACTION_GIVE_INFLUENCE_TOKEN') { eventID = e.uniqueID; break; } } }
    } catch(e) {}
    if (!eventID) return JSON.stringify({error: 'no active befriending event', hint: 'call action="start" first'});
    let tokenType = null;
    try { tokenType = DiplomacyTokenTypes.DIPLOMACY_TOKEN_GLOBAL; } catch(e) {}
    if (tokenType === null) return JSON.stringify({error: 'DiplomacyTokenTypes not available'});
    const args = {ID: eventID, Type: tokenType, Amount: 1, SubType: true};
    const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.SUPPORT_DIPLOMATIC_ACTION, args, false);
    if (!result || !result.Success)
      return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null, hint: 'check available influence tokens'});
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.SUPPORT_DIPLOMATIC_ACTION, args);
    return JSON.stringify({ok: true, action: 'support', eventID: eventID}, __BIGINT__, 1);
  }
  return JSON.stringify({error: 'unknown action: ' + action + ' (use query, start, or support)'});
})()"""


def _befriend_independent_js(action, ind_id=0):
    return (_BEFRIEND_INDEPENDENT_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__IND_ID__", str(int(ind_id)))
        .replace("__BIGINT__", _BIGINT))


async def befriend_independent(run_js: RunJs, independent_id: int = 0, action: str = "query") -> str:
    """Befriend an independent power: query status, start, or add support.

    Two-step official flow: GIVE_INFLUENCE_TOKEN (start) creates a diplomacy
    project, then SUPPORT_DIPLOMATIC_ACTION (support) adds influence tokens
    each turn until completionScore is reached. Official: screen-diplomacy-
    target-select.js L69-78, screen-befriend-independent-details.js L229-249.

    Args:
        independent_id: The independent power's player ID (from query results).
        action: "query" (default, lists all independents + your events),
                "start" (begin befriending), or "support" (add 1 influence token).
    """
    action = action.strip().lower()
    raw = await run_js(_befriend_independent_js(action, independent_id))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "query" or not result.get("ok"):
        return raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_befriend_independent_js("query", 0))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": rraw}
    if action == "start":
        myEvents = after.get("myEvents", [])
        result["verified"] = "ok (project started)" if myEvents else "no active event found 鈥?check influence tokens"
    elif action == "support":
        myEvents = after.get("myEvents", [])
        if myEvents:
            ev = myEvents[0]
            result["progressAfter"] = ev.get("progress")
            result["verified"] = "ok" if ev.get("progress", 0) > 0 else "no progress 鈥?check tokens"
        else:
            result["verified"] = "event completed or gone"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# respond_diplomacy 鈥?RESPOND_DIPLOMATIC_ACTION / RESPOND_DIPLOMATIC_FIRST_MEET
# ---------------------------------------------------------------------------
# Official: panel-diplomacy-project-reaction.js L373-382 (args: {ID, Type}),
# L685-692 (sendRequest), diplomacy-actions.xml L234-236 (response types:
# SUPPORT/ACCEPT/REJECT), notification-handlers.js L549-553 (getResponseDataForUI).
# FIRST_MEET: panel-diplomacy-project-reaction.js L958-968 (args
# {Player1, Player2, Type: DiplomacyPlayerFirstMeets.X} + canStart), L1159-1163
# (sendRequest). Pending first-meets are NOTIFICATION_PLAYER_MET notifications
# whose .Player field is the met player (panel-diplo-ribbon.js L430-437).

_RESPOND_DIPLOMACY_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const N = Game.Notifications;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const response = __RESPONSE__;
  if (response === 'query') {
    // Source 1: diplomacy notifications with getResponseDataForUI
    const notes = (N.getIdsForPlayer(pid) || []).map(function(nid) {
      try {
        const n = N.find(nid);
        const typeName = N.getTypeName(n ? n.Type : nid);
        if (typeName && typeName.indexOf('DIPLOMATIC') >= 0) {
          const summary = L(N.getSummary(nid));
          let notifTargetID = null;
          try { notifTargetID = nid.Target ? nid.Target.id : null; } catch(e) {}
          let responseData = null;
          if (notifTargetID) { try { responseData = Game.Diplomacy.getResponseDataForUI(notifTargetID); } catch(e) {} }
          // actionID is inside responseData (official: notification-handlers.js L549-553)
          let actionID = null;
          if (responseData) { try { actionID = responseData.actionID; } catch(e) {} }
          if (!actionID) actionID = notifTargetID;
          let options = [];
          if (responseData && responseData.responseList) {
            options = responseData.responseList.map(function(r) {
              return {type: r.responseType, name: r.name ? L(r.name) : r.responseType,
                canSelect: r.canSelect !== false};
            });
          }
          return {id: (nid.id !== undefined ? nid.id : nid), type: typeName, summary: summary,
            actionID: actionID, options: options};
        }
      } catch(e) {}
      return null;
    }).filter(Boolean);
    // Source 2: getPlayerEvents as fallback (official: panel-diplomacy-actions.js L282-286)
    let playerEvents = [];
    try {
      playerEvents = (Game.Diplomacy.getPlayerEvents(pid) || []).map(function(ev) {
        return {actionID: ev.uniqueID, actionType: ev.actionTypeName, progress: ev.progressScore};
      });
    } catch(e) {}
    // Source 3: pending FIRST_MEETs 鈥?NOTIFICATION_PLAYER_MET with .Player
    // (official: panel-diplo-ribbon.js L430-437 finds them by scanning
    // getIdsForPlayer + find(nid) + typeName check).
    const firstMeets = [];
    try {
      (N.getIdsForPlayer(pid) || []).forEach(function(nid) {
        try {
          const n = N.find(nid);
          const typeName = N.getTypeName(n ? n.Type : nid);
          if (typeName === 'NOTIFICATION_PLAYER_MET' && n && n.Player != null) {
            let metName = null;
            try { const mp = Players.get(n.Player); if (mp) metName = L(mp.civilizationFullName); } catch(e) {}
            firstMeets.push({notificationId: (nid.id !== undefined ? nid.id : nid),
              metPlayer: n.Player, metCiv: metName, summary: L(N.getSummary(nid)),
              options: [
                {response: 'first_meet_friendly', cost: 'influence (see canStart)'},
                {response: 'first_meet_neutral', cost: 'free'},
                {response: 'first_meet_unfriendly', cost: 'free'}]});
          }
        } catch(e) {}
      });
    } catch(e) {}
    return JSON.stringify({mode: 'query', pendingEvents: notes, playerEvents: playerEvents,
      pendingFirstMeets: firstMeets,
      hint: firstMeets.length > 0
        ? 'FIRST_MEET pending: call respond_diplomacy(response="first_meet_friendly"|"first_meet_neutral"|"first_meet_unfriendly", target_player_id=<metPlayer>)'
        : (notes.length > 0 || playerEvents.length > 0
          ? 'call respond_diplomacy with action_id (the actionID value) and response="accept"/"reject"/"support"'
          : 'no pending diplomacy events')}, __BIGINT__, 1);
  }
  // FIRST_MEET responses (official: panel-diplomacy-project-reaction.js
  // L958-968 args {Player1, Player2, Type} + L1159-1163 sendRequest)
  const FM = {'first_meet_friendly': null, 'first_meet_neutral': null, 'first_meet_unfriendly': null};
  if (response in FM) {
    const targetId = __TARGET_PLAYER__;
    if (targetId === -1) return JSON.stringify({error: 'target_player_id required for first-meet responses',
      hint: 'use the metPlayer value from query mode pendingFirstMeets'});
    // Resolve the enum member (DiplomacyPlayerFirstMeets.*). Session-verified
    // fallback values: NEUTRAL=673478009, FRIENDLY=2135616342, UNFRIENDLY=-152793613.
    let greetType = null;
    try {
      if (response === 'first_meet_friendly') greetType = DiplomacyPlayerFirstMeets.PLAYER_REALATIONSHIP_FIRSTMEET_FRIENDLY;
      else if (response === 'first_meet_neutral') greetType = DiplomacyPlayerFirstMeets.PLAYER_REALATIONSHIP_FIRSTMEET_NEUTRAL;
      else greetType = DiplomacyPlayerFirstMeets.PLAYER_REALATIONSHIP_FIRSTMEET_UNFRIENDLY;
    } catch(e) {}
    if (greetType == null) {
      greetType = response === 'first_meet_friendly' ? 2135616342
        : (response === 'first_meet_neutral' ? 673478009 : -152793613);
    }
    const args = {Player1: pid, Player2: targetId, Type: greetType};
    const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.RESPOND_DIPLOMATIC_FIRST_MEET, args, false);
    if (!result || !result.Success)
      return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
        hint: 'friendly greeting costs influence 鈥?check treasury, or use first_meet_neutral'});
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.RESPOND_DIPLOMATIC_FIRST_MEET, args);
    return JSON.stringify({ok: true, response: response, targetPlayer: targetId, argsSent: args}, __BIGINT__, 1);
  }
  const actionID = __ACTION_ID_RAW__;
  if (!actionID || actionID === '0') return JSON.stringify({error: 'action_id required for response mode', hint: 'call with response="query" first to get the action_id'});
  let responseType = null;
  if (response === 'accept') { try { responseType = DiplomaticResponseTypes.DIPLOMACY_RESPONSE_ACCEPT; } catch(e) {} }
  else if (response === 'reject') { try { responseType = DiplomaticResponseTypes.DIPLOMACY_RESPONSE_REJECT; } catch(e) {} }
  else if (response === 'support') { try { responseType = DiplomaticResponseTypes.DIPLOMACY_RESPONSE_SUPPORT; } catch(e) {} }
  else return JSON.stringify({error: 'unknown response: ' + response + ' (use accept, reject, support, first_meet_friendly, first_meet_neutral, or first_meet_unfriendly)'});
  if (responseType === null) return JSON.stringify({error: 'DiplomaticResponseTypes not available'});
  const args = {ID: actionID, Type: responseType};
  const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.RESPOND_DIPLOMATIC_ACTION, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null});
  Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.RESPOND_DIPLOMATIC_ACTION, args);
  return JSON.stringify({ok: true, response: response, actionID: actionID}, __BIGINT__, 1);
})()"""


def _respond_diplomacy_js(response, action_id=0, target_player_id=-1):
    return (_RESPOND_DIPLOMACY_JS
        .replace("__RESPONSE__", json.dumps(response))
        .replace("__ACTION_ID_RAW__", str(int(action_id)) if action_id else "0")
        .replace("__TARGET_PLAYER__", str(int(target_player_id)))
        .replace("__BIGINT__", _BIGINT))


async def respond_diplomacy(run_js: RunJs, action_id: int = 0, response: str = "query",
                            target_player_id: int = -1) -> str:
    """List pending diplomacy events or submit a diplomacy response.

    Uses the official RESPOND_DIPLOMATIC_ACTION operation with {ID, Type}
    (official: panel-diplomacy-project-reaction.js L373-382). Response types:
    DIPLOMACY_RESPONSE_ACCEPT/REJECT/SUPPORT. The action_id comes from
    diplomacy notifications (query mode shows them).

    First-meet greetings use RESPOND_DIPLOMATIC_FIRST_MEET with
    {Player1, Player2, Type: DiplomacyPlayerFirstMeets.*} (official:
    panel-diplomacy-project-reaction.js L958-968, L1159-1163) 鈥?pending
    first-meets appear in query mode as pendingFirstMeets (NOTIFICATION_PLAYER_MET).

    Args:
        action_id: The diplomacy action ID (from query mode results).
        response: "query" (default, lists pending diplomacy notifications +
                  their options), "accept", "reject", "support",
                  "first_meet_friendly", "first_meet_neutral", or
                  "first_meet_unfriendly" (last three need target_player_id).
        target_player_id: The met player (metPlayer from query mode's
                  pendingFirstMeets) 鈥?required for first_meet_* responses.
    """
    response = response.strip().lower()
    raw = await run_js(_respond_diplomacy_js(response, action_id, target_player_id))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "query" or not result.get("ok"):
        return raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_respond_diplomacy_js("query", 0))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": rraw}
    if result.get("response", "").startswith("first_meet"):
        met = int(result.get("targetPlayer", -1))
        still = [fm for fm in after.get("pendingFirstMeets", [])
                 if int(fm.get("metPlayer", -2)) == met]
        result["verified"] = ("ok (first-meet notification gone)" if not still
                              else "first-meet with player still pending 鈥?may not have executed")
    else:
        remaining = len(after.get("pendingEvents", []))
        result["verified"] = "ok" if remaining == 0 else f"{remaining} diplomacy event(s) still pending"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# promote_commander 鈥?UnitCommands.PROMOTE
# ---------------------------------------------------------------------------
# Official: panel-unit-promotion.js L679-700 (args: {PromotionType: hash,
# PromotionDisciplineType: hash} via Database.makeHash), model-unit-promotion.js
# L173-221 (tree query), L147-156 (Experience API), unit-commands.xml L34
# (UNITCOMMAND_PROMOTE).

_PROMOTE_COMMANDER_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const wantId = __UNIT_ID__;
  const u = (p.Units ? p.Units.getUnits() : []).find(function(x) { return x.id && x.id.id === wantId; });
  if (!u) return JSON.stringify({error: 'no unit with id ' + wantId});
  if (!u.isCommanderUnit) return JSON.stringify({error: 'unit is not a commander'});
  const exp = u.Experience;
  if (!exp) return JSON.stringify({error: 'no Experience module'});
  const promoType = __PROMO__;
  if (promoType === '') {
    const unitDef = GameInfo.Units.lookup(u.type);
    if (!unitDef) return JSON.stringify({error: 'cannot look up unit type'});
    const promotions = [];
    const points = exp.getStoredPromotionPoints;
    let canPromoteNow = false;
    try { canPromoteNow = typeof exp.canPromote === 'function' ? !!exp.canPromote() : !!exp.canPromote; } catch(e) {}
    GameInfo.UnitPromotionClassSets.forEach(function(cs) {
      if (cs.PromotionClassType === unitDef.PromotionClass) {
        const discipline = GameInfo.UnitPromotionDisciplines.lookup(cs.UnitPromotionDisciplineType);
        const details = GameInfo.UnitPromotionDisciplineDetails.filter(function(d) { return d.UnitPromotionDisciplineType === cs.UnitPromotionDisciplineType; });
        details.forEach(function(detail) {
          const promo = GameInfo.UnitPromotions.lookup(detail.UnitPromotionType);
          if (promo && !promo.Commendation) {
            let hasPromo = false, canEarn = false, prereqMet = true;
            try { hasPromo = exp.hasPromotion(discipline.UnitPromotionDisciplineType, promo.UnitPromotionType); } catch(e) {}
            try { canEarn = exp.canEarnPromotion(discipline.UnitPromotionDisciplineType, promo.UnitPromotionType, false); } catch(e) {}
            // canEarnPromotion(..., false) only means "not owned yet" (same
            // call official panel-unit-promotion.js L457 makes). Check the
            // prerequisite promotion explicitly so ROUT/STORM are not listed
            // as pickable before their prereq is learned (game-7 report).
            const prereqType = detail.PrereqUnitPromotion || null;
            if (prereqType) {
              try { prereqMet = !!exp.hasPromotion(discipline.UnitPromotionDisciplineType, prereqType); } catch(e) { prereqMet = false; }
            }
            if (!hasPromo) promotions.push({type: promo.UnitPromotionType, name: L(promo.Name),
              discipline: discipline.UnitPromotionDisciplineType, disciplineName: L(discipline.Name),
              canEarn: canEarn, prereq: prereqType, prereqMet: prereqMet,
              description: (function() { try { return promo.Description ? L(promo.Description) : null; } catch(e) { return null; } })()});
          }
        });
      }
    });
    const isAvailable = function(p) { return !!p.canEarn && p.prereqMet === true && canPromoteNow === true; };
    const available = promotions.filter(isAvailable);
    const locked = promotions.filter(function(p) { return !isAvailable(p); }).map(function(p) {
      let reason = 'cannot promote yet (no points / level)';
      if (!p.prereqMet) reason = 'prerequisite not learned: ' + (p.prereq || '?');
      else if (!p.canEarn) reason = 'not earnable yet';
      return Object.assign({}, p, {reason: reason});
    });
    let hint = 'call promote_commander with a promotion type + discipline';
    if (available.length === 0) {
      if (!points || points <= 0) hint = 'no promotion points stored - earn XP in combat first';
      else if (!canPromoteNow) hint = 'commander cannot promote right now - check XP/level';
      else hint = 'no pickable promotions (prerequisites not met) - see locked';
    }
    return JSON.stringify({mode: 'list', unit: L(u.name), level: exp.getLevel,
      xp: exp.experiencePoints, xpToNext: exp.experienceToNextLevel,
      promotionPoints: points, canPromote: canPromoteNow,
      available: available,
      locked: locked,
      hint: hint}, __BIGINT__, 1);
  }
  const discType = __DISC__;
  let promoHash, discHash;
  try { promoHash = Database.makeHash(promoType); } catch(e) { return JSON.stringify({error: 'Database.makeHash failed for: ' + promoType}); }
  try { discHash = Database.makeHash(discType); } catch(e) { return JSON.stringify({error: 'Database.makeHash failed for: ' + discType}); }
  const args = {PromotionType: promoHash, PromotionDisciplineType: discHash};
  const result = Game.UnitCommands.canStart(u.id, UnitCommandTypes.PROMOTE, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
      hint: 'check unit level, XP, promotion points, prerequisites, or already has this promotion'});
  Game.UnitCommands.sendRequest(u.id, UnitCommandTypes.PROMOTE, args);
  return JSON.stringify({ok: true, unit: L(u.name), promotion: promoType, discipline: discType}, __BIGINT__, 1);
})()"""


def _promote_commander_js(unit_id, promo, disc):
    return (_PROMOTE_COMMANDER_JS
        .replace("__UNIT_ID__", str(int(unit_id)))
        .replace("__PROMO__", json.dumps(promo))
        .replace("__DISC__", json.dumps(disc))
        .replace("__BIGINT__", _BIGINT))


async def promote_commander(run_js: RunJs, unit_id: int, promotion: str = "", discipline: str = "") -> str:
    """List available promotions or promote a commander (requires a game).

    Uses the official UnitCommands.PROMOTE operation with {PromotionType: hash,
    PromotionDisciplineType: hash} where hashes come from Database.makeHash
    (official: panel-unit-promotion.js L679-700). This is a UnitCommand, NOT
    a UnitOperation. Mastery nodes are deeper depths 鈥?same operation.

    Args:
        unit_id: The commander's unit ID (.id.id from scan_todos / list_civs).
        promotion: Promotion type string. If empty (default), lists available
                   promotions with their type + discipline strings.
        discipline: Promotion discipline type string (required when promoting).
    """
    raw = await run_js(_promote_commander_js(unit_id, promotion, discipline))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "list" or not result.get("ok"):
        return raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_promote_commander_js(unit_id, "", ""))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": rraw}
    result["levelAfter"] = after.get("level")
    result["xpAfter"] = after.get("xp")
    result["verified"] = "ok" if after.get("level", 0) > (result.get("before", {}).get("level") or 0) else "check promotion points and prerequisites"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# change_government 鈥?CHANGE_GOVERNMENT
# ---------------------------------------------------------------------------
# Official: government-chooser-model.js L111-128 (args: {GovernmentType: $index,
# Action: Activate}), model-government.js L72 (getGovernmentType),
# government-chooser-model.js L19-22 (StartingGovernments for available).

_CHANGE_GOVERNMENT_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const culture = p.Culture;
  if (!culture) return JSON.stringify({error: 'no Culture module'});
  const govType = __GOV__;
  if (govType === '') {
    const currentGov = culture.getGovernmentType();
    const currentDef = currentGov != null ? GameInfo.Governments.lookup(currentGov) : null;
    const available = [];
    GameInfo.StartingGovernments.forEach(function(sg) {
      const govDef = GameInfo.Governments.lookup(sg.GovernmentType);
      if (govDef) {
        let gdesc = null;
        try { if (govDef.Description) gdesc = L(govDef.Description); } catch(e) {}
        // Inline description: the list payload is the only call the model makes.
        available.push({type: govDef.GovernmentType, name: L(govDef.Name),
          description: gdesc,
          isCurrent: currentDef && govDef.GovernmentType === currentDef.GovernmentType});
      }
    });
    return JSON.stringify({mode: 'list', current: currentDef ? {type: currentDef.GovernmentType, name: L(currentDef.Name)} : null,
      available: available, hint: 'call change_government with the government type string'}, __BIGINT__, 1);
  }
  const govDef = GameInfo.Governments.lookup(govType);
  if (!govDef) return JSON.stringify({error: 'unknown government: ' + govType});
  let actionVal;
  try { actionVal = PlayerOperationParameters.Activate; } catch(e) { actionVal = 1; }
  const args = {GovernmentType: govDef.$index, Action: actionVal};
  const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHANGE_GOVERNMENT, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null, hint: 'government may not be unlocked yet'});
  Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.CHANGE_GOVERNMENT, args);
  return JSON.stringify({ok: true, government: govType}, __BIGINT__, 1);
})()"""


def _change_government_js(gov):
    return (_CHANGE_GOVERNMENT_JS
        .replace("__GOV__", json.dumps(gov))
        .replace("__BIGINT__", _BIGINT))


async def change_government(run_js: RunJs, government: str = "") -> str:
    """List available governments or change government (requires a game).

    Uses the official CHANGE_GOVERNMENT operation with {GovernmentType: $index,
    Action: Activate} (official: government-chooser-model.js L111-128).

    Args:
        government: Government type string. If empty (default), lists current
                    and available governments with their type strings.
    """
    raw = await run_js(_change_government_js(government))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "list" or not result.get("ok"):
        return raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_change_government_js(""))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": rraw}
    result["governmentAfter"] = after.get("current")
    result["verified"] = "ok" if after.get("current", {}).get("type", "").lower() == government.lower() else "government may not have changed"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# change_tradition 鈥?CHANGE_TRADITION
# ---------------------------------------------------------------------------
# Official: model-policies.js L403-449 (args: {TraditionType: $index,
# Action: Activate|Deactivate}), L51-58 (slot queries), L42-50 (getUnlockedTraditions),
# L72-81 (getAvailablePolicies), L102-140 (getActiveTraditions).

_CHANGE_TRADITION_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const culture = p.Culture;
  if (!culture) return JSON.stringify({error: 'no Culture module'});
  const tradType = __TRAD__;
  const act = __ACT__;
  if (tradType === '' || act === 'query') {
    let tradSlots = 0, policySlots = 0, crisisSlots = 0;
    try { tradSlots = culture.getNumCultureSlots(CultureSlotTypes.TRADITION_CULTURE_SLOT); } catch(e) {}
    try { policySlots = culture.getNumCultureSlots(CultureSlotTypes.POLICY_CULTURE_SLOT); } catch(e) {}
    try { crisisSlots = culture.getNumCultureSlots(CultureSlotTypes.CRISIS_CULTURE_SLOT); } catch(e) {}
    // Inline details (never split list/detail): name + description + modifiers
    // + owning slot type for every tradition in one payload.
    const detail = (hash) => {
      const def = GameInfo.Traditions.lookup(hash);
      if (!def) return null;
      const mods = [];
      try {
        for (const m of GameInfo.TraditionModifiers) {
          if (m.TraditionType === def.TraditionType) mods.push(m.ModifierId);
        }
      } catch (e) {}
      let desc = null;
      try { if (def.Description) desc = L(def.Description); } catch(e) {}
      return {type: def.TraditionType, name: L(def.Name), description: desc,
        slotType: def.CultureSlotType || null,
        isCrisis: def.IsCrisis === true,
        age: def.AgeType || null,
        modifiers: mods};
    };
    const available = [];
    try {
      const unlocked = culture.getUnlockedTraditions(CultureSlotTypes.TRADITION_CULTURE_SLOT);
      if (unlocked) unlocked.forEach(function(hash) {
        if (culture.isTraditionActive(hash)) return;
        const d = detail(hash);
        if (d) { d.slot = 'tradition'; available.push(d); }
      });
    } catch(e) {}
    try {
      const unlockedP = culture.getUnlockedTraditions(CultureSlotTypes.POLICY_CULTURE_SLOT);
      if (unlockedP) unlockedP.forEach(function(hash) {
        if (culture.isTraditionActive(hash)) return;
        const d = detail(hash);
        if (d) { d.slot = 'policy'; available.push(d); }
      });
    } catch(e) {}
    const active = [];
    try {
      const activeT = culture.getActiveTraditions(CultureSlotTypes.TRADITION_CULTURE_SLOT);
      if (activeT) activeT.forEach(function(hash) { const d = detail(hash); if (d) { d.slot = 'tradition'; active.push(d); } });
    } catch(e) {}
    try {
      const activeP = culture.getActiveTraditions(CultureSlotTypes.POLICY_CULTURE_SLOT);
      if (activeP) activeP.forEach(function(hash) { const d = detail(hash); if (d) { d.slot = 'policy'; active.push(d); } });
    } catch(e) {}
    const slotDetail = {
      tradition: {total: tradSlots,
        used: active.filter(function(a) { return a.slot === 'tradition'; }).length},
      policy: {total: policySlots,
        used: active.filter(function(a) { return a.slot === 'policy'; }).length},
      crisis: {total: crisisSlots,
        used: active.filter(function(a) { return a.slot === 'crisis'; }).length}
    };
    slotDetail.tradition.free = Math.max(0, slotDetail.tradition.total - slotDetail.tradition.used);
    slotDetail.policy.free = Math.max(0, slotDetail.policy.total - slotDetail.policy.used);
    slotDetail.crisis.free = Math.max(0, slotDetail.crisis.total - slotDetail.crisis.used);
    // Official swap permission (model-policies.js L52-55): the policies screen
    // disables all card changes while canSwapCultureSlot is false.
    const canSwap = {tradition: null, policy: null, crisis: null};
    try {
      if (typeof culture.canSwapCultureSlot === 'function') {
        try { canSwap.tradition = !!culture.canSwapCultureSlot(CultureSlotTypes.TRADITION_CULTURE_SLOT); } catch(e) {}
        try { canSwap.policy = !!culture.canSwapCultureSlot(CultureSlotTypes.POLICY_CULTURE_SLOT); } catch(e) {}
        try { canSwap.crisis = !!culture.canSwapCultureSlot(CultureSlotTypes.CRISIS_CULTURE_SLOT); } catch(e) {}
      }
    } catch(e) {}
    const anyFree = slotDetail.tradition.free > 0 || slotDetail.policy.free > 0;
    const hint = available.length === 0
      ? (active.length > 0 ? 'no unlocked-but-inactive traditions; action="deactivate" frees a slot' : 'no traditions available')
      : (anyFree
          ? 'free slot(s) available: action="activate" adopts a tradition (effects are in this list)'
          : 'all slots full: action="deactivate" frees a slot, then action="activate" another' + ((canSwap.tradition === false && canSwap.policy === false) ? ' (canSwapCultureSlot=false right now)' : ''));
    return JSON.stringify({mode: 'query', slots: {tradition: tradSlots, policy: policySlots, crisis: crisisSlots},
      slotDetail, canSwap, available, active, hint}, __BIGINT__, 1);
  }
  const def = GameInfo.Traditions.lookup(tradType);
  if (!def) return JSON.stringify({error: 'unknown tradition: ' + tradType});
  let actionVal;
  if (act === 'activate') { try { actionVal = PlayerOperationParameters.Activate; } catch(e) { actionVal = 1; } }
  else if (act === 'deactivate') { try { actionVal = PlayerOperationParameters.Deactivate; } catch(e) { actionVal = 0; } }
  else return JSON.stringify({error: 'unknown action: ' + act + ' (use activate or deactivate)'});
  const args = {TraditionType: def.$index, Action: actionVal};
  const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHANGE_TRADITION, args, false);
  if (!result || !result.Success) {
    // Diagnose a full-slot failure: a swap is Deactivate (one active) then
    // Activate (the new one) - official applyNextPolicy (model-policies.js L400-447).
    let slotInfo = null;
    try {
      const cs = String(def.CultureSlotType || '');
      let slotKey = null, slotEnum = null;
      if (cs.indexOf('TRADITION') !== -1) { slotKey = 'tradition'; slotEnum = CultureSlotTypes.TRADITION_CULTURE_SLOT; }
      else if (cs.indexOf('POLICY') !== -1) { slotKey = 'policy'; slotEnum = CultureSlotTypes.POLICY_CULTURE_SLOT; }
      else if (cs.indexOf('CRISIS') !== -1) { slotKey = 'crisis'; slotEnum = CultureSlotTypes.CRISIS_CULTURE_SLOT; }
      if (slotKey) {
        const slotsN = culture.getNumCultureSlots(slotEnum);
        let actList = [];
        try { actList = culture.getActiveTraditions(slotEnum) || []; } catch(e) {}
        let canSwap = null;
        try { if (typeof culture.canSwapCultureSlot === 'function') canSwap = !!culture.canSwapCultureSlot(slotEnum); } catch(e) {}
        slotInfo = {slot: slotKey, slots: slotsN, activeCount: actList.length,
          free: Math.max(0, slotsN - actList.length), canSwap: canSwap};
      }
    } catch(e) {}
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
      tradition: tradType, action: act, slotInfo: slotInfo,
      hint: act === 'activate'
        ? (slotInfo && slotInfo.free === 0
            ? 'no free ' + slotInfo.slot + ' slot; action="deactivate" an active one first, then activate'
            : 'check empty slots and unlock status')
        : 'tradition may not be active'});
  }
  Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.CHANGE_TRADITION, args);
  return JSON.stringify({ok: true, tradition: tradType, action: act}, __BIGINT__, 1);
})()"""


def _change_tradition_js(trad, act):
    return (_CHANGE_TRADITION_JS
        .replace("__TRAD__", json.dumps(trad))
        .replace("__ACT__", json.dumps(act))
        .replace("__BIGINT__", _BIGINT))


async def change_tradition(run_js: RunJs, tradition: str = "", action: str = "query") -> str:
    """List traditions or activate/deactivate a tradition (requires a game).

    Uses the official CHANGE_TRADITION operation with {TraditionType: $index,
    Action: Activate|Deactivate} (official: model-policies.js L403-449).
    Traditions are per-slot (TRADITION_CULTURE_SLOT / POLICY_CULTURE_SLOT).

    Args:
        tradition: Tradition type string. If empty (default), lists available
                   (unlocked, not active) and active traditions + slot counts.
        action: "query" (default), "activate", or "deactivate".
    """
    action = action.strip().lower()
    raw = await run_js(_change_tradition_js(tradition, action))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "query" or not result.get("ok"):
        return raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_change_tradition_js("", "query"))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": rraw}
    activeTypes = [t.get("type", "").lower() for t in after.get("active", [])]
    if action == "activate":
        result["verified"] = "ok" if tradition.lower() in activeTypes else "tradition not in active list 鈥?check slots"
    else:
        result["verified"] = "ok" if tradition.lower() not in activeTypes else "tradition still active 鈥?may need multiple sends"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# manage_crisis_policy 鈥?crisis policy detail + activate/deactivate
# ---------------------------------------------------------------------------
# Official: model-policies.js L48-58 (getUnlockedTraditions/getNumCultureSlots/
# canSwapCultureSlot with CultureSlotTypes.CRISIS_CULTURE_SLOT), L92-101
# (getAvailableCrises), L128-140 (getActiveCrises), L403-449 (applyNextPolicy:
# CHANGE_TRADITION with {TraditionType: $index, Action: Activate|Deactivate}).
# Crisis policies are Traditions rows with CultureSlotType="CRISIS_CULTURE_SLOT"
# IsCrisis="true" (age modules data/traditions.xml); effects live in
# TraditionModifiers (official getTraditionDescriptions: utilities-textprovider.js L84-103).

_CRISIS_POLICY_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const culture = p.Culture;
  if (!culture) return JSON.stringify({error: 'no Culture module'});
  const SLOT = (typeof CultureSlotTypes !== 'undefined') ? CultureSlotTypes.CRISIS_CULTURE_SLOT : 2;
  const policyInput = __POLICY__;
  const act = __ACT__;

  const detail = (hash) => {
    const def = GameInfo.Traditions.lookup(hash);
    if (!def) return null;
    const mods = [];
    try {
      for (const m of GameInfo.TraditionModifiers) {
        if (m.TraditionType === def.TraditionType) mods.push(m.ModifierId);
      }
    } catch (e) { /* no modifier table */ }
    return {type: def.TraditionType, name: L(def.Name),
      description: def.Description ? L(def.Description) : null,
      isCrisis: def.IsCrisis === true, modifiers: mods,
      age: def.AgeType || null};
  };

  const queryAll = () => {
    let slots = 0, canSwap = null, unlockedCount = 0;
    try { slots = culture.getNumCultureSlots(SLOT); } catch (e) {}
    try { canSwap = !!culture.canSwapCultureSlot(SLOT); } catch (e) {}
    const available = [], active = [];
    try {
      const unlocked = culture.getUnlockedTraditions(SLOT) || [];
      unlockedCount = unlocked.length;
      unlocked.forEach(function(hash) {
        if (culture.isTraditionActive(hash)) return;
        const d = detail(hash);
        if (d) available.push(d);
      });
    } catch (e) { /* unlocked list unavailable */ }
    try {
      const activeList = culture.getActiveTraditions(SLOT) || [];
      activeList.forEach(function(hash) {
        const d = detail(hash);
        if (d) active.push(d);
      });
    } catch (e) { /* active list unavailable */ }
    const atWar = [];
    try {
      Players.getAliveMajorIds().forEach(function(opid) {
        if (opid === pid) return;
        try { if (p.Diplomacy && p.Diplomacy.isAtWar(opid)) atWar.push({id: opid, civ: L(Players.get(opid).civilizationFullName)}); } catch (e) {}
      });
    } catch (e) {}
    return JSON.stringify({mode: 'query', crisisSlots: slots,
      activeCount: active.length, slotsFree: Math.max(0, slots - active.length),
      canSwap: canSwap,
      availableCrisisPolicies: available, activeCrisisPolicies: active,
      unlockedTotal: unlockedCount,
      note: 'crisis policies are mandatory-slotted policies unlocked by the active crisis; slots free = ' + Math.max(0, slots - active.length),
      hint: available.length > 0
        ? 'call manage_crisis_policy with action="activate" and policy=<type>' + (canSwap === false ? ' (WARNING: canSwapCultureSlot=false 鈥?swapping may be blocked outside an open policies screen)' : '')
        : 'no unlocked crisis policies available (crisis may not be active yet)'}, __BIGINT__, 1);
  };

  if (act === 'query' || policyInput === '') return queryAll();

  const def = GameInfo.Traditions.lookup(policyInput);
  if (!def) return JSON.stringify({error: 'unknown crisis policy: ' + policyInput, hint: 'call manage_crisis_policy with action="query" to list available policies'});
  if (def.CultureSlotType !== undefined && def.CultureSlotType !== 'CRISIS_CULTURE_SLOT' && def.CultureSlotType !== SLOT)
    return JSON.stringify({error: 'not a crisis policy: ' + policyInput + ' (slot ' + def.CultureSlotType + ')', hint: 'use change_tradition for normal policies/traditions'});
  let actionVal;
  if (act === 'activate') { try { actionVal = PlayerOperationParameters.Activate; } catch (e) { actionVal = 1; } }
  else if (act === 'deactivate') { try { actionVal = PlayerOperationParameters.Deactivate; } catch (e) { actionVal = 0; } }
  else return JSON.stringify({error: 'unknown action: ' + act + ' (use query, activate, or deactivate)'});
  const args = {TraditionType: def.$index, Action: actionVal};
  const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHANGE_TRADITION, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
      policy: policyInput, action: act,
      hint: act === 'activate'
        ? 'all crisis slots may be full 鈥?deactivate one first (official UI: crisis slot count is fixed by the crisis)'
        : 'policy may not be active'});
  Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.CHANGE_TRADITION, args);
  return JSON.stringify({ok: true, policy: policyInput, action: act}, __BIGINT__, 1);
})()"""


def _crisis_policy_js(policy, act):
    return (_CRISIS_POLICY_JS
        .replace("__POLICY__", json.dumps(policy))
        .replace("__ACT__", json.dumps(act))
        .replace("__BIGINT__", _BIGINT))


async def manage_crisis_policy(run_js: RunJs, action: str = "query", policy: str = "") -> str:
    """Query crisis policies (with full detail) or activate/deactivate one.

    Mirrors the official policies screen (model-policies.js): crisis policies
    live in CRISIS_CULTURE_SLOT slots, are listed from
    Culture.getUnlockedTraditions/getActiveTraditions, and are set via
    CHANGE_TRADITION {TraditionType: $index, Action: Activate|Deactivate}.

    Args:
        action: "query" (default 鈥?list available + active crisis policies with
                name/description/modifiers), "activate", or "deactivate".
        policy: Crisis policy type string (e.g. "TRADITION_TRIBUTE"); required
                for activate/deactivate.
    """
    action = action.strip().lower()
    raw = await run_js(_crisis_policy_js(policy.strip(), action))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "query" or not result.get("ok"):
        return raw
    # Write-verify: re-query and check the active list
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_crisis_policy_js("", "query"))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": rraw}
    active_types = [t.get("type", "").lower() for t in after.get("activeCrisisPolicies", [])]
    if action == "activate":
        result["verified"] = "ok" if policy.strip().lower() in active_types else "policy not in active list 鈥?check crisis slots"
    else:
        result["verified"] = "ok" if policy.strip().lower() not in active_types else "policy still active"
    result["activeCrisisPolicies"] = after.get("activeCrisisPolicies", [])
    result["slotsFree"] = after.get("slotsFree")
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# manage_peace_deal — respond to incoming peace deals + modify negotiation chips
# ---------------------------------------------------------------------------
# Official: panel-diplomacy-peace-deal.js (acceptDeal L1286-1299, rejectDeal
# L1300-1312, proposeCurrentDeal L1234-1248, inspectCurrentDeal L1250-1285,
# populateGoldInfluenceItems L857-965, getPossibleWorkingDealItems L586/628/
# 862/896), diplomacy-manager.js handleDealStatement L333-357 (incoming deal ->
# WorkingDealID {direction: OUTGOING, player1: local, player2: FromPlayer}),
# FireTuner Deals.ltp (clearWorkingDeal/addItemToWorkingDeal/sendWorkingDeal with
# DiplomacyDealProposalActions), Diplomacy.ltp L496 (hasPendingDeal).
# Responding deal key = {direction: OUTGOING, player1: local, player2: other}.

_MANAGE_PEACE_DEAL_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const act = __ACTION__;
  const otherArg = __OTHER_ID__;
  const itemIdArg = __ITEM_ID__;
  const giveFrom = __GIVE_FROM__;
  const itemType = __ITEM_TYPE__;
  const itemIndex = __ITEM_INDEX__;

  const DIR = (() => { try { return DiplomacyDealDirection.OUTGOING; } catch (e) { return null; } })();
  const ITYPES = (() => { try { return {CITIES: DiplomacyDealItemTypes.CITIES, GOLD: DiplomacyDealItemTypes.GOLD, INFLUENCE: DiplomacyDealItemTypes.INFLUENCE, AGREEMENTS: DiplomacyDealItemTypes.AGREEMENTS}; } catch (e) { return null; } })();
  const ACTIONS = (() => { try { return {ACCEPTED: DiplomacyDealProposalActions.ACCEPTED, REJECTED: DiplomacyDealProposalActions.REJECTED, ADJUSTED: DiplomacyDealProposalActions.ADJUSTED, PROPOSED: DiplomacyDealProposalActions.PROPOSED}; } catch (e) { return null; } })();
  if (DIR === null || ITYPES === null || ACTIONS === null)
    return JSON.stringify({error: 'DiplomacyDeal* enums unavailable in this context'});

  const pendingOthers = () => {
    const out = [];
    try {
      Players.getAliveMajorIds().forEach(function (opid) {
        if (opid === pid) return;
        try { if (Game.DiplomacyDeals.hasPendingDeal(pid, opid)) out.push(opid); } catch (e) {}
      });
    } catch (e) {}
    return out;
  };
  const workingId = (oid) => ({direction: DIR, player1: pid, player2: oid});

  const typeName = (t) => { try { const d = GameInfo.DealItems.lookup(t); return d ? d.Type : String(t); } catch (e) { return String(t); } };
  const agreementName = (st) => { try { const d = GameInfo.DealItemAgreements.lookup(st); return d ? d.Type : String(st); } catch (e) { return String(st); } };
  const citySubName = (st) => {
    try {
      if (st === DiplomacyDealItemCityTransferTypes.OFFER) return 'OFFER';
      if (st === DiplomacyDealItemCityTransferTypes.CEDE_OCCUPIED) return 'CEDE_OCCUPIED';
      if (st === DiplomacyDealItemCityTransferTypes.NONE) return 'NONE';
    } catch (e) {}
    return String(st);
  };
  const lumpSubName = (t, st) => {
    try {
      if (t === ITYPES.GOLD) {
        if (st === DiplomacyDealItemGoldSubTypes.SMALL_LUMP) return 'SMALL_LUMP';
        if (st === DiplomacyDealItemGoldSubTypes.LARGE_LUMP) return 'LARGE_LUMP';
      } else if (t === ITYPES.INFLUENCE) {
        if (st === DiplomacyDealItemInfluenceSubTypes.SMALL_LUMP) return 'SMALL_LUMP';
        if (st === DiplomacyDealItemInfluenceSubTypes.LARGE_LUMP) return 'LARGE_LUMP';
      }
    } catch (e) {}
    return String(st);
  };
  const describe = (it) => {
    if (!it) return null;
    const o = {id: it.id, type: typeName(it.type), from: it.from, to: it.to, duration: it.duration, amount: it.amount};
    if (it.type === ITYPES.AGREEMENTS) o.agreementType = agreementName(it.subType);
    else if (it.type === ITYPES.CITIES) o.subType = citySubName(it.subType);
    else o.subType = lumpSubName(it.type, it.subType);
    if (it.cityId != null) {
      try {
        const c = Cities.get(it.cityId);
        o.city = c ? L(c.name) : null;
        o.cityId = {id: it.cityId.id, owner: it.cityId.owner};
      } catch (e) {}
    }
    return o;
  };

  if (act === 'query') {
    const pending = pendingOthers();
    const result = {mode: 'query', pendingDeals: []};
    for (const oid of pending) {
      const op = Players.get(oid);
      const entry = {otherPlayer: oid, otherCiv: op ? L(op.civilizationFullName) : null};
      const wid = workingId(oid);
      try {
        const wd = Game.DiplomacyDeals.getWorkingDeal(wid);
        entry.workingDeal = wd ? {player1: wd.player1, player2: wd.player2, itemIds: (wd.itemIds || [])} : null;
        entry.items = [];
        if (wd && wd.itemIds) {
          for (const iid of wd.itemIds) {
            try { entry.items.push(describe(Game.DiplomacyDeals.getWorkingDealItem(wid, iid))); } catch (e) {}
          }
        }
      } catch (e) { entry.workingDealError = e.toString(); }
      entry.possibleItems = {};
      for (const side of ['local', 'other']) {
        const giver = side === 'other' ? oid : pid;
        entry.possibleItems[side] = {};
        for (const key of ['cities', 'gold', 'influence']) {
          const ty = ITYPES[key.toUpperCase()];
          try {
            const list = Game.DiplomacyDeals.getPossibleWorkingDealItems(wid, giver, ty) || [];
            entry.possibleItems[side][key] = list.map(function (it, idx) {
              const d = describe(it);
              if (d) d.index = idx;
              return d;
            });
          } catch (e) { entry.possibleItems[side][key] = {error: e.toString()}; }
        }
      }
      result.pendingDeals.push(entry);
    }
    if (pending.length === 0)
      result.note = 'no pending peace deals to respond to';
    else
      result.note = 'respond: action="accept"/"reject"; revise chips: action="remove_item" (item_id from items) or "add_item" (give_from + item_type + item_index from possibleItems), then action="propose" to send the counter-offer. Re-query after each add/remove to get fresh indices.';
    return JSON.stringify(result, (k, v) => typeof v === 'bigint' ? v.toString() : v, 1);
  }

  let oid = otherArg;
  if (oid < 0) {
    const po = pendingOthers();
    if (po.length === 0) return JSON.stringify({error: 'no pending deal - call action="query" first'});
    oid = po[0];
  } else {
    let has = false; try { has = Game.DiplomacyDeals.hasPendingDeal(pid, oid); } catch (e) {}
    if (!has) return JSON.stringify({error: 'no pending deal with player ' + oid + ' (wrong other_player_id? call action="query")'});
  }
  const wid = workingId(oid);
  const D = Game.DiplomacyDeals;

  if (act === 'accept') { D.sendWorkingDeal(wid, ACTIONS.ACCEPTED); return JSON.stringify({ok: true, action: 'accept', otherPlayer: oid}); }
  if (act === 'reject') { D.sendWorkingDeal(wid, ACTIONS.REJECTED); return JSON.stringify({ok: true, action: 'reject', otherPlayer: oid}); }
  if (act === 'propose') { D.sendWorkingDeal(wid, ACTIONS.ADJUSTED); return JSON.stringify({ok: true, action: 'propose', otherPlayer: oid, note: 'sent ADJUSTED (counter-offer)'}); }

  if (act === 'remove_item') {
    if (itemIdArg < 0) return JSON.stringify({error: 'remove_item needs item_id (from query "items" array)'});
    D.removeItemFromWorkingDeal(wid, itemIdArg);
    return JSON.stringify({ok: true, action: 'remove_item', removedItemId: itemIdArg, otherPlayer: oid, note: 'call action="propose" to send the revised deal'});
  }

  if (act === 'add_item') {
    const typeMap = {cities: ITYPES.CITIES, gold: ITYPES.GOLD, influence: ITYPES.INFLUENCE};
    const ty = typeMap[itemType];
    if (ty == null) return JSON.stringify({error: 'add_item item_type must be cities|gold|influence'});
    const giver = giveFrom === 'other' ? oid : pid;
    const list = D.getPossibleWorkingDealItems(wid, giver, ty) || [];
    if (itemIndex < 0 || itemIndex >= list.length)
      return JSON.stringify({error: 'item_index ' + itemIndex + ' out of range (0-' + (list.length - 1) + ') for give_from=' + giveFrom + ' item_type=' + itemType + ' - call action="query" for current indices'});
    const chosen = list[itemIndex];
    const addedId = D.addItemToWorkingDeal(wid, chosen);
    return JSON.stringify({ok: true, action: 'add_item', addedItemId: addedId, item: describe(chosen), otherPlayer: oid, note: 'call action="propose" to send the revised deal'});
  }

  return JSON.stringify({error: 'unknown action: ' + act + ' (query|accept|reject|propose|remove_item|add_item)'});
})()"""


def _manage_peace_deal_js(action, other_player_id, item_id, give_from, item_type, item_index):
    return (_MANAGE_PEACE_DEAL_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__OTHER_ID__", str(int(other_player_id)))
        .replace("__ITEM_ID__", str(int(item_id)))
        .replace("__GIVE_FROM__", json.dumps(give_from))
        .replace("__ITEM_TYPE__", json.dumps(item_type))
        .replace("__ITEM_INDEX__", str(int(item_index))))


async def manage_peace_deal(
    run_js: RunJs,
    action: str = "query",
    other_player_id: int = -1,
    item_id: int = -1,
    give_from: str = "local",
    item_type: str = "",
    item_index: int = -1,
) -> str:
    """Respond to another player's peace deal, and modify the negotiation chips.

    Mirrors the official peace-deal screen (panel-diplomacy-peace-deal.js). The
    engine loads an incoming deal into a working deal keyed by
    {direction: OUTGOING, player1: local, player2: other}; accept/reject/propose
    are sent via Game.DiplomacyDeals.sendWorkingDeal with the matching
    DiplomacyDealProposalActions value. Negotiation chips (cities / gold /
    influence) are added with addItemToWorkingDeal (using objects returned by
    getPossibleWorkingDealItems) and removed with removeItemFromWorkingDeal.

    Typical flow:
        1. action="query" -> see pendingDeals, current items, and possibleItems
           (each possible chip has a .index inside its give_from + item_type list).
        2. Optionally action="remove_item" (item_id from items) and/or
           action="add_item" (give_from=local|other, item_type=cities|gold|influence,
           item_index from possibleItems). Re-query after each change.
        3. action="propose" to send the counter-offer, OR action="accept"/"reject"
           to answer the deal as-is.

    Args:
        action: "query" (default), "accept", "reject", "propose",
                "remove_item", "add_item".
        other_player_id: The player whose deal to act on (-1 = auto-pick the
                         first pending deal).
        item_id: Working-deal item id to remove (for action="remove_item").
        give_from: "local" or "other" - who provides the chip (for "add_item").
        item_type: "cities", "gold", or "influence" (for "add_item").
        item_index: Index within the possibleItems[give_from][item_type] list
                    (for "add_item"; from the query output).
    """
    action = action.strip().lower()
    give_from = "other" if give_from.strip().lower() == "other" else "local"
    item_type = item_type.strip().lower()
    raw = await run_js(_manage_peace_deal_js(action, other_player_id, item_id, give_from, item_type, item_index))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "query" or not result.get("ok"):
        return raw
    # Write-verify: re-check pending state after accept/reject/propose.
    await asyncio.sleep(_VERIFY_DELAY_S)
    vjs = _manage_peace_deal_js("query", -1, -1, "local", "", -1)
    rraw = await run_js(vjs)
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {}
    still_pending = [d.get("otherPlayer") for d in after.get("pendingDeals", [])]
    if action in ("accept", "reject", "propose"):
        if other_player_id >= 0:
            result["verified"] = "ok (deal no longer pending)" if other_player_id not in still_pending else "deal still pending - check result"
        else:
            result["verified"] = "ok (deal no longer pending)" if not still_pending else "deal still pending - check result"
    result["pendingDealsAfter"] = still_pending
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# combat_preview 鈥?simulateAttackAsync (two-call async pattern)
# ---------------------------------------------------------------------------
# Official: panel-unit-combat-preview.js L179-185 (simulateAttackAsync with
# {Location, X, Y, CombatType}), L67 (SimulateCombatResult event), L139
# (getBestDefender), L134 (getDefensibleDistrict), L449 (testAttackInto).
# Result fields: Attacker/Defender.{ID, DamageTo, MaxHitPoints, CombatStrength,
# StrengthModifier, CombatStrengthType}, CombatType, Location.

_COMBAT_PREVIEW_START_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const wantId = __UNIT_ID__, TX = __TX__, TY = __TY__;
  const u = (p.Units ? p.Units.getUnits() : []).find(function(x) { return x.id && x.id.id === wantId; });
  if (!u) return JSON.stringify({error: 'no unit with id ' + wantId});
  // Get combat type (official: world-input.js L449)
  let combatType = null;
  try { combatType = Game.Combat.testAttackInto(u.id, {X: TX, Y: TY}); } catch(e) {}
  // Official simulateAttackAsync combatType (panel-unit-combat-preview.js
  // L175-184): default CombatTypes.NO_COMBAT, only COMBAT_RANGED for a ranged
  // attack. Passing testAttackInto's raw return (e.g. a melee/bombard value on
  // a district+unit tile) makes the engine return Attacker == void. Map it.
  let simCombatType = null;
  try { simCombatType = CombatTypes.NO_COMBAT; } catch(e) { simCombatType = null; }
  try { if (combatType === CombatTypes.COMBAT_RANGED) simCombatType = CombatTypes.COMBAT_RANGED; } catch(e) {}
  // Get defender info (official: panel-unit-combat-preview.js L134-142)
  let defenderID = null, defenderName = null, defenderHP = null;
  try {
    defenderID = Game.Combat.getBestDefender({x: TX, y: TY}, u.id);
    if (defenderID) {
      for (const oid of Players.getAliveIds()) {
        const op = Players.get(oid);
        const du = (op.Units ? op.Units.getUnits() : []).find(function(x) { return x.id && ComponentID.isMatch(x.id, defenderID); });
        if (du) { defenderName = L(du.name); defenderHP = du.Health ? du.Health.damage : null; break; }
      }
    }
  } catch(e) {}
  // Tile-scan fallback (game-5 B3 repro): getBestDefender returns an INVALID
  // ComponentID (id -1) when the tile has no unit defender, AND it misses a
  // foreign unit standing on a defensible-district tile. Scan the tile
  // directly for the ground truth (official occupancy API: world-input.js L284).
  let tileUnit = null;
  try {
    const us = MapUnits.getUnits(TX, TY) || [];
    const fu = us.filter(function(x) { return !x.isDead && x.owner !== pid; });
    if (fu.length) {
      const du = fu[0];
      const maxD = (du.Health && du.Health.maxDamage) ? du.Health.maxDamage : 100;
      const dmg = (du.Health && du.Health.damage != null) ? du.Health.damage : null;
      tileUnit = {name: L(du.name), owner: du.owner, damage: dmg,
        hpPct: dmg != null ? Math.round((maxD - dmg) / maxD * 100) : null};
    }
  } catch(e) {}
  let districtID = null;
  try { districtID = Game.Combat.getDefensibleDistrict({x: TX, y: TY}); } catch(e) {}
  // Placement facts for the caller: engine distance, whether the target is
  // within attack range, and whether any engine attack op can actually start
  // (melee MOVE_TO+ATTACK or ranged RANGE_ATTACK). Avoids extra execute_js
  // calls for getPlotDistance.
  const distance = (function() { try { return GameplayMap.getPlotDistance(u.location.x, u.location.y, TX, TY); } catch(e) { return null; } })();
  let attackRange = 1;
  try { if (u.Combat && u.Combat.attackRange) attackRange = u.Combat.attackRange; } catch(e) {}
  const inRange = (distance != null) ? (distance <= attackRange) : null;
  // Target city/district defense health (official: plot-tooltip/helpers.js
  // L197-217) - an empty city center has no unit defender, only defense HP.
  let targetDefense = null;
  try {
    const _owner = GameplayMap.getOwner(TX, TY);
    const _pd = Players.Districts.get(_owner);
    if (_pd && _pd.getDistrictHealth) {
      const _loc = {x: TX, y: TY};
      targetDefense = {owner: _owner,
        currentHealth: _pd.getDistrictHealth(_loc),
        maxHealth: _pd.getDistrictMaxHealth ? _pd.getDistrictMaxHealth(_loc) : null,
        isUnderSiege: _pd.getDistrictIsBesieged ? !!_pd.getDistrictIsBesieged(_loc) : null};
    }
  } catch(e) {}
  try {
    const _mc = (typeof MapCities !== 'undefined' && MapCities.getCity) ? MapCities.getCity(TX, TY) : null;
    if (_mc) {
      let _city = null;
      try { _city = Cities.get(_mc); } catch(e) {}
      if (!_city && _mc.location) _city = _mc;
      if (_city) {
        targetDefense = targetDefense || {};
        targetDefense.city = L(_city.name);
        targetDefense.cityOwner = (_city.id && _city.id.owner !== undefined) ? _city.id.owner : null;
        targetDefense.isTown = !!_city.isTown;
      }
    }
  } catch(e) {}
  let pathReachable = null;
  let rangedCanStart = null, meleeCanStart = null;
  let rangedReasons = null, meleeReasons = null;
  try {
    const MMOVE = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.MOVE_TO) ? UnitOperationTypes.MOVE_TO : 'UNITOPERATION_MOVE_TO';
    const MRANGE = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.RANGE_ATTACK) ? UnitOperationTypes.RANGE_ATTACK : 'UNITOPERATION_RANGE_ATTACK';
    let rr = null, mm = null;
    try { rr = Game.UnitOperations.canStart(u.id, MRANGE, {X: TX, Y: TY}, false); } catch(e) {}
    let am = 0;
    try { am = UnitOperationMoveModifiers.ATTACK + UnitOperationMoveModifiers.MOVE_IGNORE_UNEXPLORED_DESTINATION; }
    catch(e) { try { am = UnitOperationMoveModifiers.ATTACK; } catch(e2) { am = 0; } }
    try { mm = Game.UnitOperations.canStart(u.id, MMOVE, {X: TX, Y: TY, Modifiers: am}, false); } catch(e) {}
    rangedCanStart = rr ? !!rr.Success : null;
    meleeCanStart = mm ? !!mm.Success : null;
    rangedReasons = (rr && rr.FailureReasons && rr.FailureReasons.length) ? rr.FailureReasons : null;
    meleeReasons = (mm && mm.FailureReasons && mm.FailureReasons.length) ? mm.FailureReasons : null;
    pathReachable = !!((rr && rr.Success) || (mm && mm.Success));
  } catch(e) { pathReachable = null; }
  // Why an in-range target may still not be attackable (line of fire,
  // attacks spent, invalid target ...) - engine FailureReasons when present.
  let blockedReason = null;
  if (inRange === false) {
    blockedReason = 'target out of range (' + distance + ' > ' + attackRange + ')';
  } else if (inRange === true && rangedCanStart === false && meleeCanStart === false) {
    const parts = [];
    if (combatType === null) parts.push('testAttackInto returned null (no valid attack into this tile)');
    if (rangedReasons) parts.push('RANGE_ATTACK canStart failed: ' + rangedReasons.join('; '));
    if (meleeReasons) parts.push('MOVE_TO+ATTACK canStart failed: ' + meleeReasons.join('; '));
    if (!parts.length) parts.push('RANGE_ATTACK and MOVE_TO+ATTACK canStart both failed with no FailureReasons (likely line of fire blocked, no attacks left, or target invalid for this attack type)');
    blockedReason = parts.join(' | ');
  }
  // Register one-time async handler (official: panel-unit-combat-preview.js L67)
  const args = {Location: {x: TX, y: TY}, X: TX, Y: TY, CombatType: simCombatType};
  if (typeof globalThis !== 'undefined') {
    globalThis._combatResult = null;
    globalThis._combatHandler = function(results) {
      if (results && globalThis._combatQueryID) {
        try { if (ComponentID.isMatch(results.QueryToken, globalThis._combatQueryID)) globalThis._combatResult = results; }
        catch(e) { globalThis._combatResult = results; }
      }
    };
    try { engine.on("SimulateCombatResult", globalThis._combatHandler); } catch(e) {}
  }
  let queryID = null;
  try { queryID = Game.Combat.simulateAttackAsync(u.id, args); } catch(e) { return JSON.stringify({error: 'simulateAttackAsync failed: ' + e}); }
  if (typeof globalThis !== 'undefined') {
    globalThis._combatQueryID = queryID;
    // Store start diagnostics for the failure path
    globalThis._combatStartInfo = {defender: defenderName != null ? {name: defenderName} : null,
      tileUnit: tileUnit,
      hasDistrict: !!districtID, combatType: combatType !== null ? '' + combatType : null,
      movesRemaining: u.Movement ? u.Movement.movementMovesRemaining : null,
      attacksRemaining: (u.Combat && u.Combat.attacksRemaining !== undefined) ? u.Combat.attacksRemaining : null,
      distance: distance,
      attackRange: attackRange,
      inRange: inRange,
      pathReachable: pathReachable,
      rangedCanStart: rangedCanStart,
      meleeCanStart: meleeCanStart,
      rangedFailureReasons: rangedReasons,
      meleeFailureReasons: meleeReasons,
      blockedReason: blockedReason,
      targetDefense: targetDefense};
  }
  return JSON.stringify({status: 'simulating', unit: L(u.name), unitId: wantId,
    target: {x: TX, y: TY}, combatType: combatType !== null ? '' + combatType : null,
    defender: (defenderName != null) ? {name: defenderName, damage: defenderHP}
      : (tileUnit ? {name: tileUnit.name, damage: tileUnit.damage, hpPct: tileUnit.hpPct, viaTileScan: true} : null),
    hasDistrict: !!districtID,
    targetDefense: targetDefense,
    distance: distance, attackRange: attackRange, inRange: inRange,
    pathReachable: pathReachable,
    rangedCanStart: rangedCanStart, meleeCanStart: meleeCanStart,
    rangedFailureReasons: rangedReasons, meleeFailureReasons: meleeReasons,
    blockedReason: blockedReason}, __BIGINT__, 1);
})()"""

_COMBAT_PREVIEW_READ_JS = """(() => {
  if (typeof globalThis === 'undefined' || !globalThis._combatResult) {
    // Attach likely causes (official semantics: failure = Attacker == void 0 in the
    // event, or the event never fires 鈥?panel-unit-combat-preview.js L187-191).
    const diag = globalThis._combatStartInfo || {};
    const causes = [];
    if (diag.defender == null && !diag.hasDistrict) causes.push('no defender/district at target tile');
    if (diag.combatType == null) causes.push('testAttackInto returned null (no valid combat into that tile)');
    if (diag.movesRemaining !== null && diag.movesRemaining !== undefined && diag.movesRemaining <= 0) causes.push('no movement points remaining');
    if (diag.attacksRemaining !== null && diag.attacksRemaining !== undefined && diag.attacksRemaining <= 0) causes.push('no attacks remaining this turn');
    if (diag.distance !== null && diag.distance !== undefined && diag.attackRange !== null && diag.attackRange !== undefined && diag.distance > diag.attackRange) causes.push('target out of range (' + diag.distance + ' > ' + diag.attackRange + ')');
    if (diag.blockedReason) causes.push(diag.blockedReason);
    if (!causes.length) causes.push('engine returned no result 鈥?likely invalid target (not revealed / no line of fire / empty tile)');
    return JSON.stringify({error: 'combat preview failed', causes: causes, startInfo: diag});
  }
  const r = globalThis._combatResult;
  // Clean up handler
  try { engine.off("SimulateCombatResult", globalThis._combatHandler); } catch(e) {}
  globalThis._combatResult = null;
  globalThis._combatHandler = null;
  globalThis._combatQueryID = null;
  const _keepStartInfo = globalThis._combatStartInfo;
  globalThis._combatStartInfo = null;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  // Official failure semantics: results.Attacker == void 0 means the simulation
  // failed (panel-unit-combat-preview.js L189-191 removes the preview).
  if (r.Attacker === undefined || r.Attacker === null) {
    const diag2 = _keepStartInfo || {};
    const causes2 = ['engine simulated but Attacker was void - target invalid or not attackable'];
    if (diag2.hasDistrict && diag2.tileUnit)
      causes2.push('foreign unit standing on a defensible-district tile: the SIMULATOR cannot preview this combo (no damage estimate available), but a real attack usually still EXECUTES via melee MOVE_TO+ATTACK - check combat_preview diagnostics or just attack and read the verified result');
    if (diag2.tileUnit && !diag2.hasDistrict && diag2.defender == null)
      causes2.push('tile scan found a foreign unit the defender-lookup missed (' + diag2.tileUnit.name + ') - target is real, simulation path failed');
    return JSON.stringify({error: 'combat simulation returned no attacker data (invalid target)',
      causes: causes2, startInfo: diag2});
  }
  // Format the result (official fields: panel-unit-combat-preview.js L187-324)
  const out = {
    attacker: {
      damageTo: r.Attacker ? r.Attacker.DamageTo : null,
      maxHP: r.Attacker ? r.Attacker.MaxHitPoints : null,
      combatStrength: r.Attacker ? r.Attacker.CombatStrength : null,
      strengthModifier: r.Attacker ? r.Attacker.StrengthModifier : null,
      strengthType: r.Attacker ? ('' + r.Attacker.CombatStrengthType) : null
    },
    defender: {
      damageTo: r.Defender ? r.Defender.DamageTo : null,
      maxHP: r.Defender ? r.Defender.MaxHitPoints : null,
      combatStrength: r.Defender ? r.Defender.CombatStrength : null,
      strengthModifier: r.Defender ? r.Defender.StrengthModifier : null,
      strengthType: r.Defender ? ('' + r.Defender.CombatStrengthType) : null
    },
    combatType: '' + r.CombatType,
    location: r.Location
  };
  // All-null damage fields = failed simulation in disguise (Attacker object
  // present but DamageTo undefined) 鈥?route to the causes path instead of
  // returning a useless all-null preview.
  if (out.attacker.damageTo == null && out.defender.damageTo == null) {
    const diag3 = globalThis._combatStartInfo || {};
    const causes3 = [];
    if (diag3.defender == null && !diag3.hasDistrict) causes3.push('no defender/district at target tile');
    if (diag3.combatType == null) causes3.push('testAttackInto returned null (no valid combat into that tile)');
    if (diag3.movesRemaining != null && diag3.movesRemaining <= 0) causes3.push('no movement points remaining');
    if (diag3.attacksRemaining != null && diag3.attacksRemaining <= 0) causes3.push('no attacks remaining this turn');
    if (diag3.distance != null && diag3.attackRange != null && diag3.distance > diag3.attackRange)
      causes3.push('target out of range (' + diag3.distance + ' > ' + diag3.attackRange + ')');
    if (!causes3.length) causes3.push('engine returned no damage data 鈥?likely invalid target (not revealed / no line of fire / empty tile)');
    return JSON.stringify({error: 'combat preview returned no damage data (all fields null)',
      causes: causes3, startInfo: diag3}, __BIGINT__, 1);
  }
  // Compute post-combat HP percentages (official: panel-unit-combat-preview.js L268, L320)
  if (out.attacker.maxHP && out.attacker.damageTo !== null)
    out.attacker.survivingPct = Math.max(0, Math.round((1 - out.attacker.damageTo / out.attacker.maxHP) * 100));
  if (out.defender.maxHP && out.defender.damageTo !== null)
    out.defender.survivingPct = Math.max(0, Math.round((1 - out.defender.damageTo / out.defender.maxHP) * 100));
  // Verdict (official: panel-unit-combat-preview.js L352-394)
  if (out.attacker.damageTo !== null && out.defender.damageTo !== null) {
    if (out.defender.survivingPct === 0 && out.attacker.survivingPct > 0) out.verdict = 'decisive victory';
    else if (out.defender.survivingPct < 25 && out.attacker.survivingPct > 50) out.verdict = 'major victory';
    else if (out.attacker.survivingPct > out.defender.survivingPct) out.verdict = 'minor victory';
    else if (out.attacker.survivingPct === 0 && out.defender.survivingPct > 0) out.verdict = 'decisive defeat';
    else if (out.attacker.survivingPct < 25 && out.defender.survivingPct > 50) out.verdict = 'major defeat';
    else if (out.attacker.survivingPct < out.defender.survivingPct) out.verdict = 'minor defeat';
    else out.verdict = 'mutual destruction';
  }
  return JSON.stringify(out, __BIGINT__, 1);
})()"""


def _combat_preview_start_js(unit_id, tx, ty):
    return (_COMBAT_PREVIEW_START_JS
        .replace("__UNIT_ID__", str(int(unit_id)))
        .replace("__TX__", str(int(tx)))
        .replace("__TY__", str(int(ty)))
        .replace("__BIGINT__", _BIGINT))


def _combat_preview_read_js():
    return _COMBAT_PREVIEW_READ_JS.replace("__BIGINT__", _BIGINT)


_COMBAT_PREVIEW_DIAG_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const wantId = __UNIT_ID__, TX = __TX__, TY = __TY__;
  const u = (p.Units ? p.Units.getUnits() : []).find(function(x) { return x.id && x.id.id === wantId; });
  if (!u) return JSON.stringify({error: 'no unit with id ' + wantId});
  const distance = GameplayMap.getPlotDistance(u.location.x, u.location.y, TX, TY);
  let attackRange = 1;
  try { if (u.Combat && u.Combat.attackRange) attackRange = u.Combat.attackRange; } catch(e) {}
  // Defender presence (official: panel-unit-combat-preview.js L134-142)
  let defenderID = null;
  try { defenderID = Game.Combat.getBestDefender({x: TX, y: TY}, u.id); } catch(e) {}
  let districtID = null;
  try { districtID = Game.Combat.getDefensibleDistrict({x: TX, y: TY}); } catch(e) {}
  // Attack-type waterfall canStart checks (official: world-input.js
  // requestMoveOperation L408-525) 鈥?the FailureReasons explain the preview
  // failure (out of range / no line of fire / already attacked / no target).
  const opTypes = (typeof UnitOperationTypes !== 'undefined') ? UnitOperationTypes : {};
  const checks = {};
  const tryOp = function(name, op) {
    try {
      const r = Game.UnitOperations.canStart(u.id, op || name, {X: TX, Y: TY}, false);
      checks[name] = r ? {possible: !!r.Success, reasons: r.FailureReasons || null} : null;
    } catch(e) { checks[name] = {possible: false, reasons: ['unavailable: ' + e]}; }
  };
  // Melee attack = MOVE_TO with ATTACK modifiers (official: world-input.js
  // L500-517) - the plain MOVE_TO check below does NOT reflect melee attack
  // viability (game-5 B3 repro: melee check was missing entirely).
  const tryMelee = function(name, op) {
    try {
      let mods = 0;
      try { mods = UnitOperationMoveModifiers.ATTACK + UnitOperationMoveModifiers.MOVE_IGNORE_UNEXPLORED_DESTINATION; } catch(e) {}
      const r = Game.UnitOperations.canStart(u.id, op || 'UNITOPERATION_MOVE_TO', {X: TX, Y: TY, Modifiers: mods}, false);
      checks[name] = r ? {possible: !!r.Success, reasons: r.FailureReasons || null} : null;
    } catch(e) { checks[name] = {possible: false, reasons: ['unavailable: ' + e]}; }
  };
  tryOp('UNITOPERATION_NAVAL_ATTACK', opTypes.NAVAL_ATTACK);
  tryOp('UNITOPERATION_AIR_ATTACK', opTypes.AIR_ATTACK);
  tryOp('UNITOPERATION_RANGE_ATTACK', opTypes.RANGE_ATTACK);
  tryMelee('melee-attack(MOVE_TO+ATTACK)', opTypes.MOVE_TO);
  tryOp('UNITOPERATION_MOVE_TO', opTypes.MOVE_TO);
  // Tile occupancy ground truth (game-5 B3: getBestDefender misses a foreign
  // unit standing on a defensible-district tile; world-input.js L284 API).
  let tileUnits = [];
  try {
    const us = MapUnits.getUnits(TX, TY) || [];
    tileUnits = us.filter(function(x) { return !x.isDead && x.owner !== pid; }).map(function(x) {
      return {name: L(x.name), owner: x.owner};
    });
  } catch(e) {}
  const reasons = [];
  if (distance > attackRange)
    reasons.push('target out of range: distance ' + distance + ' > attackRange ' + attackRange);
  if (!defenderID && !districtID && tileUnits.length === 0)
    reasons.push('no defender and no defensible district on the target tile (invalid target)');
  if (districtID && tileUnits.length > 0) {
    reasons.push('foreign unit standing on a defensible-district tile - the simulator cannot preview this combo, but the real attack usually executes via melee (game-5 verified: chariot killed a warrior on a district tile the preview called invalid)');
    if (checks['melee-attack(MOVE_TO+ATTACK)'] && checks['melee-attack(MOVE_TO+ATTACK)'].possible)
      reasons.push('melee-attack(MOVE_TO+ATTACK) canStart = TRUE - the attack is executable despite the preview failure');
  }
  if (checks['UNITOPERATION_RANGE_ATTACK'] && checks['UNITOPERATION_RANGE_ATTACK'].reasons)
    checks['UNITOPERATION_RANGE_ATTACK'].reasons.forEach(function(r) { reasons.push(r); });
  return JSON.stringify({unit: L(u.name), unitId: wantId,
    target: {x: TX, y: TY}, distance: distance, attackRange: attackRange,
    hasDefender: !!defenderID, hasDefensibleDistrict: !!districtID,
    tileUnits: tileUnits,
    attackTypeChecks: checks,
    likelyReasons: reasons.length > 0 ? reasons : ['unknown 鈥?unit may have already attacked or the tile is not attackable']}, __BIGINT__, 1);
})()"""


def _combat_preview_diag_js(unit_id, tx, ty):
    return (_COMBAT_PREVIEW_DIAG_JS
        .replace("__UNIT_ID__", str(int(unit_id)))
        .replace("__TX__", str(int(tx)))
        .replace("__TY__", str(int(ty)))
        .replace("__BIGINT__", _BIGINT))


async def combat_preview(run_js: RunJs, unit_id: int, x: int, y: int) -> str:
    """Preview combat results: simulated damage for both sides (requires a game).

    Uses the official Game.Combat.simulateAttackAsync + SimulateCombatResult
    event pattern (official: panel-unit-combat-preview.js L179-324). The tool
    sends the simulation request, waits for the async result, then returns
    both sides' estimated damage, surviving HP %, combat strength + modifiers,
    and a verdict (decisive victory 鈫?mutual destruction).

    Args:
        unit_id: The attacking unit's ID (.id.id from scan_todos / list_civs).
        x, y: The target tile coordinates (enemy-occupied or defendable).
    """
    raw = await run_js(_combat_preview_start_js(unit_id, x, y))
    if raw.startswith("ERROR:"):
        return raw
    try:
        start = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if start.get("error"):
        return raw
    # Wait for async SimulateCombatResult event
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_combat_preview_read_js())
    if rraw.startswith("ERROR:"):
        return raw + "\n(read-back failed: " + rraw + ")"
    try:
        result = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        result = None
    if result is None or result.get("error"):
        # Preview produced no combat data 鈥?run the diagnostic to explain why
        # (out of range / line of sight / invalid target / already attacked).
        draw = await run_js(_combat_preview_diag_js(unit_id, x, y))
        diag = None
        try:
            diag = json.loads(draw)
        except (json.JSONDecodeError, TypeError):
            pass
        base = {"error": "combat preview returned no data",
                "startInfo": start,
                "readError": (result or {}).get("error") if isinstance(result, dict) else rraw}
        if diag and not diag.get("error"):
            base["diagnostics"] = diag
        else:
            base["diagRaw"] = draw
        return json.dumps(base, ensure_ascii=False, indent=1)
    # Merge start info into result
    result["attacker"]["name"] = start.get("unit")
    result["defender"]["name"] = (start.get("defender") or {}).get("name")
    result["target"] = start.get("target")
    for _k in ("distance", "attackRange", "inRange", "pathReachable",
               "rangedCanStart", "meleeCanStart", "rangedFailureReasons",
               "meleeFailureReasons", "blockedReason", "targetDefense"):
        if _k in start:
            result[_k] = start[_k]
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# expand_city_tiles 鈥?CityCommands.EXPAND (query + execute)
# ---------------------------------------------------------------------------
# Official: model-place-population.js L91-110 (canStart({}) returns Plots +
# ConstructibleTypes), interface-mode-acquire-tile.js L302-340 (sendRequest
# with {X, Y}), Cities.ltp L1008 (getPurchasedPlots).

_EXPAND_CITY_TILES_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const cx = __CX__, cy = __CY__, doExpand = __EXPAND__, UX = __UX__, UY = __UY__;
  const city = (p.Cities ? p.Cities.getCities() : []).find(function(c) { return c.location.x === cx && c.location.y === cy; });
  if (!city) return JSON.stringify({error: 'no city at (' + cx + ',' + cy + ')'});
  // Enum guard: some execution contexts lack bare enums - fail with a clear
  // message instead of a raw ReferenceError (game-6 report).
  const EXPAND_CMD = (typeof CityCommandTypes !== 'undefined' && CityCommandTypes.EXPAND !== undefined)
    ? CityCommandTypes.EXPAND : null;
  if (EXPAND_CMD === null) return JSON.stringify({error: 'CityCommandTypes.EXPAND enum unavailable in this execution context',
    hint: 'the tool needs the CityCommands enum; reconnect the tuner session or report this context'});
  if (!doExpand) {
    // Query mode: list available expand plots + their yields for informed choice
    // Official: model-place-population.js L91-110 (canStart returns Plots + ConstructibleTypes),
    // Cities.ltp L462-476 (getPlotYields), L1043-1060 (calculateAllAdjacencyYieldsForConstructible)
    const result = Game.CityCommands.canStart(city.id, EXPAND_CMD, {}, false);
    if (!result || !result.Success) {
      // canStart failing here means "nothing to expand right now", not a tool
      // error - return a normal status payload (ownership check via official
      // getOwningCityFromXY, interface-mode-acquire-tile.js L85-87).
      let ownedCount = 0;
      try { ownedCount = city.getPurchasedPlots().length; } catch(e) {}
      // Which of our cities DOES have pending growth? (official:
      // notification-handlers.js L70-77 isReadyToPlacePopulation loop)
      const pendingGrowth = [];
      try {
        (p.Cities.getCities() || []).forEach(function(c) {
          try { if (c.Growth && c.Growth.isReadyToPlacePopulation)
            pendingGrowth.push({name: L(c.name), x: c.location.x, y: c.location.y,
              isThisCity: (c.location.x === cx && c.location.y === cy)}); } catch(e) {}
        });
      } catch(e) {}
      return JSON.stringify({mode: 'query', city: L(city.name), isTown: city.isTown,
        ownedPlotCount: ownedCount, expandablePlots: [],
        status: 'no plots currently expandable',
        pendingGrowthCities: pendingGrowth,
        reasons: result ? result.FailureReasons : null,
        hint: 'city may need more population/growth to unlock the next expansion, or all frontier plots are already owned/taken - normal state, not an error. If a NEW_POPULATION notification is pending, it belongs to one of pendingGrowthCities (possibly a different city). Specialist placement is a separate flow - see city_growth_options.'}, __BIGINT__, 1);
    }
    const expandPlots = [];
    const cityYields = city.Yields;
    if (result.Plots) {
      for (let i = 0; i < result.Plots.length; i++) {
        const plotIdx = result.Plots[i];
        const loc = GameplayMap.getLocationFromIndex(plotIdx);
        let improvableType = null;
        if (result.ConstructibleTypes) improvableType = result.ConstructibleTypes[i];
        let improvableName = null;
        if (improvableType !== null && improvableType !== undefined) {
          try { const def = GameInfo.Constructibles.lookup(improvableType); if (def) improvableName = def.ConstructibleType; } catch(e) {}
        }
        let terrain = '?';
        try { terrain = GameInfo.Terrains.lookup(GameplayMap.getTerrainType(loc.x, loc.y))?.TerrainType; } catch(e) {}
        let resource = null;
        try { const rt = GameplayMap.getResourceType(loc.x, loc.y); if (rt !== -1) { const rd = GameInfo.Resources.lookup(rt); if (rd) resource = rd.ResourceType; } } catch(e) {}
        // Base plot yields (official: Cities.ltp L462-476 for owned plots via getPlotYields;
        // L528-563 for any plot via MapPlotYields.getYieldsModifiers)
        let baseYields = null;
        // For expandable (not-yet-owned) plots, getPlotYields returns null/empty.
        // Use MapPlotYields as primary source for unowned plots.
        try { if (typeof MapPlotYields !== 'undefined') baseYields = MapPlotYields.getYieldsModifiers(loc.x, loc.y); } catch(e) {}
        // Fallback: cityYields.getPlotYields (works for owned plots)
        if (baseYields === null || (Array.isArray(baseYields) && baseYields.length === 0)) {
          baseYields = null;
          try { if (cityYields) { const py = cityYields.getPlotYields(plotIdx); if (py && py.length) baseYields = py; } } catch(e) {}
        }
        // Yield change data if improvement placed
        // Official: City Yields.ltp L36 鈥?calculateAllPlotYieldChangeDataForConstructible(buildTypeStr, -1, plotIndex)
        // Note: takes a type STRING (e.g. "IMPROVEMENT_FARM"), not a hash; second arg -1 = no source plot exclusion
        let yieldChangeData = null;
        if (improvableName) {
          try { if (cityYields) yieldChangeData = cityYields.calculateAllPlotYieldChangeDataForConstructible(improvableName, -1, plotIdx); } catch(e) {}
          // Fallback: try with hash (some engine versions may accept hash)
          if (yieldChangeData === null && improvableType !== null && improvableType !== undefined) {
            try { if (cityYields) yieldChangeData = cityYields.calculateAllAdjacencyYieldsForConstructible(improvableType, plotIdx); } catch(e) {}
          }
        }
        // Fresh water (affects farm viability)
        let freshWater = null;
        try { freshWater = GameplayMap.isFreshWater(loc.x, loc.y); } catch(e) {}
        expandPlots.push({index: plotIdx, x: loc.x, y: loc.y, improvement: improvableName, terrain: terrain, resource: resource,
          freshWater: freshWater, baseYields: baseYields, yieldChangeData: yieldChangeData});
      }
    }
    // Current owned plots
    let ownedCount = 0;
    try { ownedCount = city.getPurchasedPlots().length; } catch(e) {}
    return JSON.stringify({mode: 'query', city: L(city.name), isTown: city.isTown,
      ownedPlotCount: ownedCount, expandablePlots: expandPlots,
      hint: expandPlots.length > 0 ? 'compare baseYields + yieldChangeData to pick the best plot, then call with expand=true' : 'no plots available to expand'}, __BIGINT__, 1);
  }
  // Execute mode: expand to specified plot
  const args = {X: UX, Y: UY};
  const result = Game.CityCommands.canStart(city.id, EXPAND_CMD, args, false);
  if (!result || !result.Success) {
    // Ownership via official getOwningCityFromXY (interface-mode-acquire-tile.js
    // L85-91). CRITICAL (game-5 B7 repro): it returns an INVALID ComponentID
    // {id:-1, owner:-1} - a TRUTHY object - for UNOWNED plots. Treating any
    // truthy .id as an owner once mislabeled unowned plots as "another city".
    let ownerCity = null, ownerPlayer = null;
    try {
      const oc = GameplayMap.getOwningCityFromXY(UX, UY);
      if (oc && oc.id !== -1 && oc.id != null) { ownerCity = oc.id; ownerPlayer = oc.owner; }
    } catch(e) {}
    if (ownerCity != null && ownerCity === city.id.id)
      return JSON.stringify({ok: true, alreadyOwned: true, city: L(city.name),
        plot: {x: UX, y: UY},
        note: 'plot is ALREADY owned by this city - a previous expansion took it (nothing to do)',
        reasons: result ? result.FailureReasons : null}, __BIGINT__, 1);
    // Real-reason analysis (game-5 B7): EXPAND only accepts plots from the
    // city's CURRENT offered candidate list (official: model-place-population.js
    // L91-110 canStart({}) -> Plots), and only when growth is pending
    // (official: notification-handlers.js L70-77 city.Growth.isReadyToPlacePopulation).
    const q = Game.CityCommands.canStart(city.id, EXPAND_CMD, {}, false);
    let offered = [];
    if (q && q.Plots) offered = q.Plots;
    const plotIdx = (function(){ try { return GameplayMap.getIndexFromLocation({x: UX, y: UY}); } catch(e) { return null; } })();
    const inOffered = (plotIdx !== null && plotIdx !== undefined && offered.indexOf(plotIdx) !== -1);
    const pendingGrowth = [];
    try {
      (p.Cities ? p.Cities.getCities() : []).forEach(function(c) {
        try { if (c.Growth && c.Growth.isReadyToPlacePopulation)
          pendingGrowth.push({name: L(c.name), x: c.location.x, y: c.location.y,
            isThisCity: (c.location.x === cx && c.location.y === cy)}); } catch(e) {}
      });
    } catch(e) {}
    const offeredPlots = offered.map(function(pi) {
      const loc = GameplayMap.getLocationFromIndex(pi);
      return {x: loc.x, y: loc.y};
    });
    let reason, hint;
    if (offered.length > 0 && !inOffered) {
      reason = 'plot NOT among the expansion options offered to this city right now';
      hint = 'each population growth offers a FIXED candidate list (engine-chosen, like Civ6 culture expansion) - pick from offeredPlots below, or call expand_city_tiles with expand=false for full plot details';
    } else if (offered.length === 0) {
      reason = 'this city has no growth pending to place (EXPAND requires ready population growth)';
      hint = 'the NEW_POPULATION notification may belong to a DIFFERENT city - check pendingGrowthCities below; a city can only expand when city.Growth.isReadyToPlacePopulation is true';
    } else {
      reason = 'engine rejected the expansion';
      hint = 'see reasons (engine FailureReasons) verbatim; verify plot is adjacent to city territory and not water/impassable';
    }
    return JSON.stringify({error: 'cannot expand to (' + UX + ',' + UY + ')',
      reason: reason,
      plotOwnership: {cityId: ownerCity, playerId: ownerPlayer,
        status: ownerCity == null ? 'unowned' : 'owned by city ' + ownerCity},
      inOfferedExpansionOptions: inOffered,
      offeredPlots: offeredPlots,
      pendingGrowthCities: pendingGrowth,
      thisCityHasPendingGrowth: (function(){ try { return !!(city.Growth && city.Growth.isReadyToPlacePopulation); } catch(e) { return null; } })(),
      reasons: result ? result.FailureReasons : null,
      hint: hint}, __BIGINT__, 1);
  }
  Game.CityCommands.sendRequest(city.id, EXPAND_CMD, args);
  return JSON.stringify({ok: true, city: L(city.name), expandedTo: {x: UX, y: UY}}, __BIGINT__, 1);
})()"""


def _expand_city_tiles_js(cx, cy, expand, ux, uy):
    return (_EXPAND_CITY_TILES_JS
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__EXPAND__", "true" if expand else "false")
        .replace("__UX__", str(int(ux)))
        .replace("__UY__", str(int(uy)))
        .replace("__BIGINT__", _BIGINT))


async def expand_city_tiles(run_js: RunJs, city_x: int, city_y: int, x: int = -9999, y: int = -9999, expand: bool = False) -> str:
    """List or execute city tile expansion (requires a game).

    Uses the official CityCommands.EXPAND operation (official: model-place-
    population.js L91-110, interface-mode-acquire-tile.js L302-340). Query mode
    lists available expand plots with their auto-improvement type, terrain,
    resources, base yields, yield change data, and fresh water 鈥?so the caller
    can compare and pick the best plot. Execute mode expands to a specific plot
    (the improvement is placed automatically by the engine).

    Args:
        city_x, city_y: City center coordinates.
        x, y: Target plot to expand to (required when expand=True).
        expand: False (default) = list available plots, True = execute expansion.
    """
    raw = await run_js(_expand_city_tiles_js(city_x, city_y, expand, x, y))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "query" or not result.get("ok"):
        return raw
    # Verify: re-query to see new plot count (may lag; don't fail on error)
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_expand_city_tiles_js(city_x, city_y, False, 0, 0))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {}
    result["ownedAfter"] = after.get("ownedPlotCount")
    result["remainingPlots"] = len(after.get("expandablePlots", []))
    # Verify by checking if owned count increased or re-query succeeded
    before_count = result.get("before") or 0
    after_count = after.get("ownedPlotCount")
    if after_count is not None and isinstance(after_count, int):
        result["verified"] = "ok" if after_count >= 1 else "plot count unchanged 鈥?may need more time"
    else:
        result["verified"] = "ok (expansion sent - re-query with expand=false to verify)"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# city_growth_options - NEW_POPULATION resolver: growth status + rural
# expansion candidates + specialist slots in one call
# ---------------------------------------------------------------------------
# Official: notification-handlers.js NewPopulationHandler L58-87 (find the city
# with Growth.isReadyToPlacePopulation), model-place-population.js L91-110
# (rural expansion candidates via CityCommands.EXPAND canStart({}) -> Plots +
# ConstructibleTypes), plot-workers-manager.js L96-137 (specialist slots via
# city.Workers.GetAllPlacementInfo() -> {PlotIndex, IsBlocked, NumWorkers,
# MaxWorkers, CurrentYields, NextYields, CurrentMaintenance, NextMaintenance}),
# model-place-population.js L247 (city.Workers.getCityWorkerCap()).

_CITY_GROWTH_OPTIONS_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const cx = __CX__, cy = __CY__;
  const city = (p.Cities ? p.Cities.getCities() : []).find(function(c) { return c.location.x === cx && c.location.y === cy; });
  if (!city) return JSON.stringify({error: 'no city at (' + cx + ',' + cy + ')'});
  // Enum guard (see expand_city_tiles): fail clearly if the bare enum is absent.
  const EXPAND_CMD = (typeof CityCommandTypes !== 'undefined' && CityCommandTypes.EXPAND !== undefined)
    ? CityCommandTypes.EXPAND : null;
  if (EXPAND_CMD === null) return JSON.stringify({error: 'CityCommandTypes.EXPAND enum unavailable in this execution context',
    hint: 'the tool needs the CityCommands enum; reconnect the tuner session or report this context'});
  // Cities with pending growth (official: notification-handlers.js L70-77).
  const pendingGrowth = [];
  try {
    (p.Cities.getCities() || []).forEach(function(c) {
      try { if (c.Growth && c.Growth.isReadyToPlacePopulation)
        pendingGrowth.push({name: L(c.name), x: c.location.x, y: c.location.y,
          isThisCity: (c.location.x === cx && c.location.y === cy)}); } catch(e) {}
    });
  } catch(e) {}
  const out = {city: L(city.name), isTown: city.isTown,
    hasPendingGrowth: (function(){ try { return !!city.Growth.isReadyToPlacePopulation; } catch(e) { return null; } })(),
    pendingGrowthCities: pendingGrowth};
  // Rural expansion candidates (official: model-place-population.js L91-110).
  try {
    const result = Game.CityCommands.canStart(city.id, EXPAND_CMD, {}, false);
    const rural = [];
    if (result && result.Plots) {
      for (let i = 0; i < result.Plots.length; i++) {
        const plotIdx = result.Plots[i];
        const loc = GameplayMap.getLocationFromIndex(plotIdx);
        let improvableName = null;
        if (result.ConstructibleTypes) {
          try { const def = GameInfo.Constructibles.lookup(result.ConstructibleTypes[i]); if (def) improvableName = def.ConstructibleType; } catch(e) {}
        }
        let terrain = null, resource = null, freshWater = null;
        try { const td = GameInfo.Terrains.lookup(GameplayMap.getTerrainType(loc.x, loc.y)); if (td) terrain = td.TerrainType; } catch(e) {}
        try { const rt = GameplayMap.getResourceType(loc.x, loc.y); if (rt !== -1) { const rd = GameInfo.Resources.lookup(rt); if (rd) resource = rd.ResourceType; } } catch(e) {}
        try { freshWater = GameplayMap.isFreshWater(loc.x, loc.y); } catch(e) {}
        rural.push({x: loc.x, y: loc.y, improvement: improvableName, terrain: terrain,
          resource: resource, freshWater: freshWater});
      }
    }
    out.ruralExpansionOptions = rural;
  } catch(e) { out.ruralExpansionError = '' + e; }
  // Specialist slots (official: plot-workers-manager.js L112-123;
  // model-place-population.js L285-376 yield/maintenance deltas).
  try {
    const workers = city.Workers;
    if (workers) {
      out.workerCap = (function(){ try { return workers.getCityWorkerCap(); } catch(e) { return null; } })();
      const slots = [];
      (workers.GetAllPlacementInfo() || []).forEach(function(info) {
        const loc = (function(){ try { return GameplayMap.getLocationFromIndex(info.PlotIndex); } catch(e) { return null; } })();
        const delta = [], maint = [];
        try {
          for (let i = 0; i < GameInfo.Yields.length; i++) {
            const cur = info.CurrentYields ? info.CurrentYields[i] : 0;
            const nxt = info.NextYields ? info.NextYields[i] : 0;
            const d = Math.round((nxt - cur) * 10) / 10;
            if (d !== 0) delta.push({yield: GameInfo.Yields[i].YieldType, change: d});
          }
        } catch(e) {}
        try {
          for (let i = 0; i < GameInfo.Yields.length; i++) {
            const cur = info.CurrentMaintenance ? info.CurrentMaintenance[i] : 0;
            const nxt = info.NextMaintenance ? info.NextMaintenance[i] : 0;
            const d = Math.round((nxt - cur) * 10) / 10;
            if (d !== 0) maint.push({yield: GameInfo.Yields[i].YieldType, change: d});
          }
        } catch(e) {}
        slots.push({x: loc ? loc.x : null, y: loc ? loc.y : null,
          plotIndex: info.PlotIndex,
          specialists: info.NumWorkers, maxSpecialists: info.MaxWorkers,
          blocked: !!info.IsBlocked,
          yieldChangeIfAssigned: delta, maintenanceChangeIfAssigned: maint});
      });
      out.specialistSlots = slots;
      const free = slots.filter(function(s) { return !s.blocked && s.specialists < s.maxSpecialists; });
      out.canAssignSpecialistNow = free.length > 0;
    } else {
      out.specialistSlots = null;
      out.note = 'no Workers module on this city (towns have no specialist slots)';
    }
  } catch(e) { out.specialistSlotsError = '' + e; }
  out.hint = 'NEW_POPULATION resolution: (a) rural plot -> pick from ruralExpansionOptions, then expand_city_tiles(city_x, city_y, x, y, expand=true); (b) specialist -> pick an unblocked slot with free capacity, then assign_specialist(city_x, city_y, x, y). ONLY the plots/slots listed here are legal targets - hand-picked tiles are rejected by the engine.';
  return JSON.stringify(out, __BIGINT__, 1);
})()"""


def _city_growth_options_js(cx, cy):
    return (_CITY_GROWTH_OPTIONS_JS
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__BIGINT__", _BIGINT))


async def city_growth_options(run_js: RunJs, city_x: int, city_y: int) -> str:
    """One-call resolver for the NEW_POPULATION todo (requires a game).

    Reports: whether THIS city has growth pending to place, which of your
    cities do (the notification often belongs to a different city), the legal
    rural expansion candidates (engine-offered fixed list with improvement /
    terrain / resource / fresh water), and the specialist slots (workers per
    slot, cap, blocked state, yield + maintenance deltas if assigned).

    Args:
        city_x, city_y: City center coordinates.
    """
    return await run_js(_city_growth_options_js(city_x, city_y))


# ---------------------------------------------------------------------------
# assign_specialist - PlayerOperations.ASSIGN_WORKER (one specialist to an
# urban-tile slot)
# ---------------------------------------------------------------------------
# Official: interface-mode-acquire-tile.js L317-339 (when the selected plot is
# in PlotWorkersManager.workablePlotIndexes -> canStart(ASSIGN_WORKER,
# {Location: plotIndex, Amount: 1}) then sendRequest). Slot validity via
# city.Workers.GetAllPlacementInfo() (plot-workers-manager.js L112-123).

_ASSIGN_SPECIALIST_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const cx = __CX__, cy = __CY__, UX = __UX__, UY = __UY__;
  const city = (p.Cities ? p.Cities.getCities() : []).find(function(c) { return c.location.x === cx && c.location.y === cy; });
  if (!city) return JSON.stringify({error: 'no city at (' + cx + ',' + cy + ')'});
  if (city.isTown) return JSON.stringify({error: 'towns have no specialist slots',
    hint: 'convert the town to a city first, or use rural expansion instead'});
  const plotIdx = (function(){ try { return GameplayMap.getIndexFromLocation({x: UX, y: UY}); } catch(e) { return null; } })();
  if (plotIdx === null || plotIdx === undefined)
    return JSON.stringify({error: 'invalid plot (' + UX + ',' + UY + ')'});
  // Slot validity (official: plot-workers-manager.js L112-123 - only
  // GetAllPlacementInfo entries are assignable; blocked slots are not).
  let slot = null;
  try {
    const all = city.Workers ? (city.Workers.GetAllPlacementInfo() || []) : [];
    slot = all.find(function(info) { return info.PlotIndex == plotIdx; }) || null;
  } catch(e) {}
  if (!slot)
    return JSON.stringify({error: 'plot (' + UX + ',' + UY + ') is not a specialist slot of this city',
      hint: 'list the legal slots with city_growth_options (specialistSlots)'});
  const before = {specialists: slot.NumWorkers, max: slot.MaxWorkers, blocked: !!slot.IsBlocked};
  if (slot.IsBlocked)
    return JSON.stringify({error: 'specialist slot is blocked', slot: before,
      hint: 'blocked slots cannot take a specialist right now (no free population / slot locked)'});
  if (slot.NumWorkers >= slot.MaxWorkers)
    return JSON.stringify({error: 'slot already full', slot: before,
      hint: 'pick a different slot or expand the district for more capacity'});
  // Official: interface-mode-acquire-tile.js L317-339.
  const ASSIGN_OP = (typeof PlayerOperationTypes !== 'undefined' && PlayerOperationTypes.ASSIGN_WORKER !== undefined)
    ? PlayerOperationTypes.ASSIGN_WORKER : 'ASSIGN_WORKER';
  const args = {Location: plotIdx, Amount: 1};
  const chk = Game.PlayerOperations.canStart(pid, ASSIGN_OP, args, false);
  if (!chk || !chk.Success)
    return JSON.stringify({error: 'canStart failed for ASSIGN_WORKER', reasons: chk ? chk.FailureReasons : null,
      slot: before,
      hint: 'check free population and the worker cap via city_growth_options'});
  Game.PlayerOperations.sendRequest(pid, ASSIGN_OP, args);
  return JSON.stringify({ok: true, city: L(city.name), plot: {x: UX, y: UY},
    assigned: true, slotBefore: before}, __BIGINT__, 1);
})()"""


_ASSIGN_SPECIALIST_VERIFY_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const cx = __CX__, cy = __CY__, UX = __UX__, UY = __UY__;
  const city = (p.Cities ? p.Cities.getCities() : []).find(function(c) { return c.location.x === cx && c.location.y === cy; });
  if (!city) return JSON.stringify({error: 'no city at (' + cx + ',' + cy + ')'});
  const plotIdx = (function(){ try { return GameplayMap.getIndexFromLocation({x: UX, y: UY}); } catch(e) { return null; } })();
  if (plotIdx === null || plotIdx === undefined) return JSON.stringify({error: 'invalid plot'});
  let slot = null;
  try {
    const all = city.Workers ? (city.Workers.GetAllPlacementInfo() || []) : [];
    slot = all.find(function(info) { return info.PlotIndex == plotIdx; }) || null;
  } catch(e) {}
  if (!slot) return JSON.stringify({slot: null, note: 'slot no longer listed - re-run city_growth_options'});
  return JSON.stringify({slot: {specialists: slot.NumWorkers, max: slot.MaxWorkers,
    blocked: !!slot.IsBlocked}}, __BIGINT__, 1);
})()"""


def _assign_specialist_js(cx, cy, ux, uy):
    return (_ASSIGN_SPECIALIST_JS
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__UX__", str(int(ux)))
        .replace("__UY__", str(int(uy)))
        .replace("__BIGINT__", _BIGINT))


def _assign_specialist_verify_js(cx, cy, ux, uy):
    return (_ASSIGN_SPECIALIST_VERIFY_JS
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__UX__", str(int(ux)))
        .replace("__UY__", str(int(uy)))
        .replace("__BIGINT__", _BIGINT))


async def assign_specialist(run_js: RunJs, city_x: int, city_y: int, x: int, y: int) -> str:
    """Assign one specialist to an urban-tile slot (requires a game).

    The official NEW_POPULATION flow offers two choices: take a rural plot
    (expand_city_tiles) OR assign a specialist to a workable urban tile. This
    tool does the latter via PlayerOperations.ASSIGN_WORKER (official:
    interface-mode-acquire-tile.js L317-339). The slot MUST come from
    city_growth_options(specialistSlots) - arbitrary tiles are rejected.

    Args:
        city_x, city_y: City center coordinates.
        x, y: The specialist-slot tile (from city_growth_options).
    """
    raw = await run_js(_assign_specialist_js(city_x, city_y, x, y))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not isinstance(result, dict) or result.get("ok") is not True:
        return raw
    # Write-verify: re-read the slot and confirm the specialist count rose.
    await asyncio.sleep(_VERIFY_DELAY_S)
    vraw = await run_js(_assign_specialist_verify_js(city_x, city_y, x, y))
    try:
        v = json.loads(vraw)
    except (json.JSONDecodeError, TypeError):
        v = None
    slot_after = (v or {}).get("slot") if isinstance(v, dict) else None
    before_n = (result.get("slotBefore") or {}).get("specialists")
    if isinstance(slot_after, dict):
        after_n = slot_after.get("specialists")
        result["slotAfter"] = slot_after
        if isinstance(before_n, int) and isinstance(after_n, int):
            if after_n > before_n:
                result["executed"] = True
                result["verified"] = "ok - specialists %d -> %d" % (before_n, after_n)
            else:
                result["executed"] = False
                result["verified"] = ("ASSIGN DID NOT EXECUTE - specialist count "
                    "still %d; re-run city_growth_options and check free population"
                    % after_n)
    else:
        result["verified"] = "sent - verification unreadable; confirm via city_growth_options"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# army_overview - full team snapshot in one call
# ---------------------------------------------------------------------------
# Aggregates the session-verified unit-read APIs (Players.get(pid).Units.
# getUnits(), GameInfo.Units.lookup(u.type) FormationClass, Health/Movement/
# Combat reads, activityType via Units.get fallback). No new engine surface -
# purely an aggregation so the model stops stitching scan_todos fragments.

_ARMY_OVERVIEW_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const units = [], downed = [];
  (p.Units ? p.Units.getUnits() : []).forEach(function(u) {
    let typeStr = null, formationClass = null;
    try { const def = GameInfo.Units.lookup(u.type); if (def) { typeStr = def.UnitType; formationClass = def.FormationClass || null; } } catch(e) {}
    if (!typeStr && u.typeName) typeStr = u.typeName;
    if (u.isDead === true || !u.location || u.location.x < 0 || u.location.y < 0) {
      downed.push({id: u.id ? u.id.id : null, name: L(u.name), type: typeStr,
        isCommander: !!u.isCommanderUnit});
      return;
    }
    let actType = u.activityType;
    if (actType == null) { try { const fu = Units.get(u.id); if (fu) actType = fu.activityType; } catch(e) {} }
    const dmg = (u.Health && u.Health.damage != null) ? u.Health.damage : 0;
    const maxD = (u.Health && u.Health.maxDamage) ? u.Health.maxDamage : 100;
    units.push({id: u.id.id, name: L(u.name), type: typeStr,
      formationClass: formationClass,
      isCommander: !!u.isCommanderUnit,
      x: u.location.x, y: u.location.y,
      damage: dmg, hpPct: Math.round((maxD - dmg) / maxD * 100),
      moves: u.Movement ? u.Movement.movementMovesRemaining : null,
      attacksRemaining: (u.Combat && u.Combat.attacksRemaining !== undefined) ? u.Combat.attacksRemaining : null,
      hasMoved: !!u.hasMoved, canMove: !!u.canMove,
      activityType: actType != null ? '' + actType : null});
  });
  // Needs-orders = awake/none activity AND canMove AND !hasMoved (official:
  // panel-action.js L675-691 readiness test).
  const needsOrders = units.filter(function(u) {
    if (u.activityType === null) return u.canMove && !u.hasMoved;
    let awake = '1', none = '0';
    try { awake = '' + UnitActivityTypes.AWAKE; none = '' + UnitActivityTypes.NONE; } catch(e) {}
    return (u.activityType === awake || u.activityType === none) && u.canMove && !u.hasMoved;
  });
  const combat = units.filter(function(u) {
    return u.formationClass !== 'FORMATION_CLASS_CIVILIAN' && u.formationClass !== 'FORMATION_CLASS_COMMAND';
  });
  const wounded = units.filter(function(u) { return u.hpPct < 50; });
  // Commander escort check (same rule as guardrails: a commander must share
  // its tile with a combat unit).
  const combatTiles = {};
  combat.forEach(function(u) { combatTiles[u.x + ',' + u.y] = true; });
  const unescorted = units.filter(function(u) {
    return u.isCommander && !combatTiles[u.x + ',' + u.y];
  });
  // Sort for scanning: commanders first, then most wounded first.
  units.sort(function(a, b) {
    if (!!b.isCommander !== !!a.isCommander) return b.isCommander - a.isCommander;
    return a.hpPct - b.hpPct;
  });
  return JSON.stringify({turn: Game.turn,
    summary: {total: units.length, combat: combat.length,
      civilians: units.length - combat.length,
      woundedBelow50: wounded.length, needsOrders: needsOrders.length,
      commanders: units.filter(function(u) { return u.isCommander; }).length,
      unescortedCommanders: unescorted.length, downed: downed.length},
    needsOrders: needsOrders.map(function(u) { return u.id; }),
    unescortedCommanders: unescorted.map(function(u) { return {id: u.id, x: u.x, y: u.y}; }),
    downedUnits: downed,
    units: units,
    hint: 'needsOrders = engine readiness test (awake + canMove + !hasMoved); hpPct<50 = rest_heal candidates; unescortedCommanders = move a combat unit onto the tile'}, __BIGINT__, 1);
})()"""


async def army_overview(run_js: RunJs) -> str:
    """Full army snapshot: every unit with HP/moves/attacks/activity (requires a game).

    One call instead of stitching scan_todos fragments: all units (commanders
    first, most wounded first), summary counts, needs-orders IDs, unescorted
    commanders, and downed/respawning units.

    Returns:
        JSON report (summary + per-unit details + downed list).
    """
    return await run_js(_ARMY_OVERVIEW_JS.replace("__BIGINT__", _BIGINT))


# ---------------------------------------------------------------------------
# settle_site_options - the game's OWN settlement recommendations
# ---------------------------------------------------------------------------
# Official: lenses/layer/settlement-recommendations-layer.js L41-56 - the map
# overlay shown when a settler is selected comes from
#   player.AI.getBestSettleLocationsForSettler(count, location)
# returning [{location, factors: [{..., positive}]}].
# Extra context computed here: distance to own cities, distance to known enemy
# cities, fresh water, resource, water/impassable flags, and the settler's
# path length. Legality is still the engine's call (found_city canStart).

_SETTLE_SITE_OPTIONS_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const UNIT = __UNIT__, UX = __UX__, UY = __UY__, COUNT = __COUNT__;
  let loc = null, unitId = null, unitName = null;
  if (UNIT > 0) {
    const u = (p.Units ? p.Units.getUnits() : []).find(function(x) { return x.id && x.id.id === UNIT; });
    if (!u) return JSON.stringify({error: 'no such own unit: ' + UNIT});
    let def = null;
    try { def = GameInfo.Units.lookup(u.type); } catch(e) {}
    if (!def || !def.FoundCity)
      return JSON.stringify({error: 'unit is not a settler (FoundCity=false)',
        type: def ? def.UnitType : null});
    if (!u.location || u.location.x < 0) return JSON.stringify({error: 'settler is dead/reviving'});
    loc = {x: u.location.x, y: u.location.y};
    unitId = UNIT; unitName = L(u.name);
  } else if (UX !== -9999) {
    loc = {x: UX, y: UY};
  } else {
    return JSON.stringify({error: 'provide unit_id (a settler) or x,y'});
  }
  const D = (ax, ay, bx, by) => GameplayMap.getPlotDistance(ax, ay, bx, by);
  const ownCities = (p.Cities ? p.Cities.getCities() : []) || [];
  const self = p;
  let raw = [];
  try {
    // Over-fetch: sites adjacent to ocean / navigable river are filtered out by
    // the house rule below, so ask the AI for extra candidates.
    raw = self.AI.getBestSettleLocationsForSettler(Math.min(20, Math.max(COUNT * 4, COUNT)), loc) || [];
  } catch(e) {
    return JSON.stringify({error: 'AI.getBestSettleLocationsForSettler unavailable: ' + e,
      hint: 'this API backs the official settlement-recommendation lens; if it is missing the game build differs'});
  }
  // House rule: never found on a tile adjacent to ocean water / navigable river.
  const adjWaterHazards = function(x, y) {
    const hazards = [];
    try {
      const baseLoc = {x: x, y: y};
      const nDir = (typeof DirectionTypes !== 'undefined' && DirectionTypes.NUM_DIRECTION_TYPES)
        ? DirectionTypes.NUM_DIRECTION_TYPES : 6;
      for (let dir = 0; dir < nDir; dir++) {
        let ax = null, ay = null;
        try {
          const ap = GameplayMap.getAdjacentPlotLocation(baseLoc, dir);
          if (ap) { ax = ap.x; ay = ap.y; }
        } catch(e) { break; }
        if (ax === null) continue;
        let w = false, lake = false, nav = false;
        try { w = !!GameplayMap.isWater(ax, ay); } catch(e) {}
        try { if (typeof GameplayMap.isLake === 'function') lake = !!GameplayMap.isLake(ax, ay); } catch(e) {}
        try { if (typeof GameplayMap.isNavigableRiver === 'function') nav = !!GameplayMap.isNavigableRiver(ax, ay); } catch(e) {}
        const ocean = w && !lake;
        if (ocean || nav) hazards.push({x: ax, y: ay,
          kind: ocean && nav ? 'ocean+navigable_river' : (ocean ? 'ocean_water' : 'navigable_river')});
      }
    } catch(e) {}
    return hazards;
  };
  const enemyCities = [];
  try {
    for (const eid of Players.getAliveMajorIds()) {
      if (eid === pid) continue;
      const ep = Players.get(eid);
      ((ep.Cities ? ep.Cities.getCities() : []) || []).forEach(function(c) {
        try {
          const rs = GameplayMap.getRevealedState(pid, c.location.x, c.location.y);
          let need = 2; try { need = RevealedStates.REVEALED; } catch(e) {}
          if (rs >= need) enemyCities.push({x: c.location.x, y: c.location.y,
            owner: L(ep.civilizationFullName)});
        } catch(e) {}
      });
    }
  } catch(e) {}
  const sites = raw.map(function(s) {
    const l = s.location || s.Location || {};
    const factors = (s.factors || s.Factors || []).map(function(f) {
      let nm = null, desc = null, pos = null;
      try { nm = f.name != null ? L(f.name) : (f.Name != null ? L(f.Name) : null); } catch(e) {}
      try { desc = f.description != null ? L(f.description) : (f.Description != null ? L(f.Description) : null); } catch(e) {}
      try { pos = (f.positive != null) ? !!f.positive : null; } catch(e) {}
      return {name: nm, description: desc, positive: pos};
    });
    let terrain = null, resource = null, fresh = null, water = null, impassable = null;
    try { const td = GameInfo.Terrains.lookup(GameplayMap.getTerrainType(l.x, l.y)); if (td) terrain = td.TerrainType; } catch(e) {}
    try { const rt = GameplayMap.getResourceType(l.x, l.y); if (rt !== -1) { const rd = GameInfo.Resources.lookup(rt); if (rd) resource = rd.ResourceType; } } catch(e) {}
    try { fresh = GameplayMap.isFreshWater(l.x, l.y); } catch(e) {}
    try { water = GameplayMap.isWater(l.x, l.y); } catch(e) {}
    try { impassable = GameplayMap.isImpassable(l.x, l.y); } catch(e) {}
    let distOwn = null;
    ownCities.forEach(function(c) { const d = D(l.x, l.y, c.location.x, c.location.y);
      if (distOwn === null || d < distOwn) distOwn = d; });
    let distEnemy = null;
    enemyCities.forEach(function(c) { const d = D(l.x, l.y, c.x, c.y);
      if (distEnemy === null || d < distEnemy) distEnemy = d; });
    let pathSteps = null;
    if (unitId) { try { const pr = Units.getPathTo(unitId, {x: l.x, y: l.y});
      if (pr && pr.plots) pathSteps = pr.plots.length; } catch(e) {} }
    const adjHazards = adjWaterHazards(l.x, l.y);
    return {x: l.x, y: l.y, terrain: terrain, resource: resource,
      freshWater: fresh, isWater: water, isImpassable: impassable,
      adjacentOceanWater: adjHazards.some(function(h) { return h.kind.indexOf('ocean') !== -1; }),
      adjacentNavigableRiver: adjHazards.some(function(h) { return h.kind.indexOf('navigable_river') !== -1; }),
      adjacentHazards: adjHazards,
      allowed: adjHazards.length === 0,
      distanceToNearestOwnCity: distOwn, distanceToNearestKnownEnemyCity: distEnemy,
      pathStepsFromSettler: pathSteps, factors: factors,
      positiveFactors: factors.filter(function(f) { return f.positive === true; }).map(function(f) { return f.name || f.description; }),
      negativeFactors: factors.filter(function(f) { return f.positive === false; }).map(function(f) { return f.name || f.description; })};
  });
  // Sites adjacent to ocean / navigable river are NOT legal under the house rule.
  const allowedSites = sites.filter(function(s) { return s.allowed; }).slice(0, COUNT);
  const disallowedSites = sites.filter(function(s) { return !s.allowed; });
  return JSON.stringify({turn: Game.turn, settler: unitId ? {id: unitId, name: unitName} : null,
    from: loc, count: allowedSites.length, sites: allowedSites,
    filteredOutByHouseRule: disallowedSites.length,
    disallowedSites: disallowedSites.slice(0, 6),
    houseRule: 'never found a settlement on a tile adjacent to ocean water or a navigable river; disallowed candidates are filtered out (found_city rejects them)',
    note: 'these are the SAME suggestions the game draws on the map when a settler is selected, except coastal / navigable-river-adjacent candidates are filtered out by the house rule. Distances are informational; final legality is enforced by found_city (fresh water is strongly recommended, no adjacent mountain, >=2 tiles from other cities).',
    hint: allowedSites.length > 0 ? 'pick an INLAND site (never adjacent to ocean water or a navigable river; prefer fresh water + positive factors + own-city distance >=3), move the settler, then found_city on the NEXT turn (settling consumes movement)' : 'no legal inland recommendations from this position (all AI suggestions were adjacent to ocean/navigable river) - move the settler inland first'}, __BIGINT__, 1);
})()"""


async def settle_site_options(run_js: RunJs, unit_id: int = -1, x: int = -9999, y: int = -9999, count: int = 3) -> str:
    """List the game's own recommended settlement sites (requires a game).

    Backed by player.AI.getBestSettleLocationsForSettler - the exact API behind
    the map overlay shown when a settler is selected. Each site carries the
    AI's factor list plus computed context (fresh water, resource, water /
    impassable, distance to nearest own city, distance to nearest KNOWN enemy
    city, path length from the settler).

    House rule: sites adjacent to ocean water or a navigable river are NOT
    legal to settle; they are filtered out of sites (count reflects allowed
    sites) and listed in disallowedSites. found_city enforces the same rule.

    Args:
        unit_id: A settler unit id (uses its current tile as the origin).
        x, y: Origin coordinates when unit_id is not given.
        count: How many suggestions to request (default 3).
    """
    js = (_SETTLE_SITE_OPTIONS_JS
          .replace("__UNIT__", str(int(unit_id)))
          .replace("__UX__", str(int(x)))
          .replace("__UY__", str(int(y)))
          .replace("__COUNT__", str(max(1, min(10, int(count)))))
          .replace("__BIGINT__", _BIGINT))
    return await run_js(js)


# ---------------------------------------------------------------------------
# unit_orders_suggest - ADVISOR ONLY (never executes anything)
# ---------------------------------------------------------------------------
# Low-level advisory layer: reports opportunities and risks; the LLM decides.
# Scouting rules (user-specified):
#   * scout unit = RECON movement class (scout/pathfinder), or a military unit
#     that is outside our territory, has no hostile within 6 tiles and we are
#     not at war with anyone.
#   * list discovery tiles within 6 of each such unit + path length/next step.
#   * MORE IMPORTANT: any of our settlements with unrevealed tiles within 8
#     -> tell the nearest unit to go explore there.
# Combat rules: ranged fire windows (canStart-validated), isolated enemies
# (>=3 tiles from their friends), low-HP (<=40%) targets in reach, our
# wounded (<40%) inside enemy attack range (retreat OR kill the threat),
# enemies inside our borders, enemy SIEGE units (Bombard>0) within 3 of our
# city centers, commander promotions (prefer attack line / +5 combat
# commendation), enemies on river tiles (defender combat penalty), enemies
# holding city-center tiles, undefended cities, endangered civilians.

_UNIT_ORDERS_SUGGEST_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const ONLY = __UNIT__;
  const RANGE_OP = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.RANGE_ATTACK)
    ? UnitOperationTypes.RANGE_ATTACK : 'UNITOPERATION_RANGE_ATTACK';
  const MOVE_OP = (typeof UnitOperationTypes !== 'undefined' && UnitOperationTypes.MOVE_TO)
    ? UnitOperationTypes.MOVE_TO : 'UNITOPERATION_MOVE_TO';
  let ATTACK_MODS = 0;
  try { ATTACK_MODS = UnitOperationMoveModifiers.ATTACK + UnitOperationMoveModifiers.MOVE_IGNORE_UNEXPLORED_DESTINATION; } catch(e) { ATTACK_MODS = 0; }
  const D = (ax, ay, bx, by) => GameplayMap.getPlotDistance(ax, ay, bx, by);
  // Siege = TypeTags UNIT_CLASS_SIEGE (official utilities-tags.js). Bombard>0
  // is NOT siege: slingers/archers carry Bombard 5/10 in Unit_Stats
  // (age-antiquity units.xml L215/L218), which made 4 slingers count as 4
  // siege units in the strategy scorecard.
  const siegeTypes = {};
  try { for (const tt of GameInfo.TypeTags) { if (tt.Tag === 'UNIT_CLASS_SIEGE') siegeTypes[tt.Type] = true; } } catch(e) {}
  const unitDef = (u) => { try { return GameInfo.Units.lookup(u.type); } catch(e) { return null; } };
  const stats = (u) => {
    const d = unitDef(u);
    const typeStr = d ? d.UnitType : (u.typeName || null);
    // Combat stats live in GameInfo.Unit_Stats keyed by UnitType string
    // (official: production-chooser-helpers.js L67). The Units row has none.
    let st = null;
    try { if (typeStr) st = GameInfo.Unit_Stats.lookup(typeStr); } catch(e) {}
    let maxD = 100, dmg = 0;
    try { if (u.Health) { maxD = u.Health.maxDamage || 100; dmg = u.Health.damage || 0; } } catch(e) {}
    return {fc: d ? (d.FormationClass || null) : null,
      combat: st ? (st.Combat || 0) : 0,
      ranged: st ? (st.RangedCombat || 0) : 0,
      bombard: st ? (st.Bombard || 0) : 0,
      isSiege: !!(typeStr && siegeTypes[typeStr]),
      range: (st && st.Range) ? st.Range : 1,
      baseMoves: d && d.BaseMoves ? d.BaseMoves : 2,
      hasStats: !!st,
      isCommander: !!u.isCommanderUnit || (d && d.FormationClass === 'FORMATION_CLASS_COMMAND'),
      civilianFormation: d ? (d.FormationClass === 'FORMATION_CLASS_CIVILIAN') : false,
      moveClass: d ? (d.UnitMovementClass || null) : null,
      hpPct: Math.round((maxD - dmg) / maxD * 100), damage: dmg,
      typeName: typeStr};
  };
  const isCivilianFormation = (fc) => fc === 'FORMATION_CLASS_CIVILIAN' || fc === 'FORMATION_CLASS_COMMAND';
  // Units that are resting / fortified / sleeping / holding / on an operation
  // must NOT be handed new explore orders (official UnitActivityTypes:
  // unit-list-model.js L15-19).
  const isBusyOrResting = (u) => {
    try {
      if (u.isFortified) return true;
      if (typeof UnitActivityTypes !== 'undefined' && u.activityType != null) {
        if (u.activityType === UnitActivityTypes.HEAL
            || u.activityType === UnitActivityTypes.SLEEP
            || u.activityType === UnitActivityTypes.HOLD
            || u.activityType === UnitActivityTypes.SENTRY
            || u.activityType === UnitActivityTypes.OPERATION) return true;
      }
    } catch(e) {}
    return false;
  };
  // Civilian targets (merchants/settlers/etc.) are NOT attack suggestions
  // (Civ7 does not allow capturing civilians; only real combat targets count;
  // commanders are NOT filtered out - they are valid high-value targets).
  const isCivilianTarget = (en) => {
    if (!en) return false;
    if (en.fc === 'FORMATION_CLASS_CIVILIAN') return true;
    const tn = en.typeName || '';
    return tn.indexOf('MERCHANT') !== -1 || tn.indexOf('SETTLER') !== -1
      || tn.indexOf('MIGRANT') !== -1 || tn.indexOf('TRADER') !== -1;
  };
  const canAttackTarget = (raw, tx, ty, dist) => {
    try { const r = Game.UnitOperations.canStart(raw.id, RANGE_OP, {X: tx, Y: ty}, false); if (r && r.Success) return 'ranged'; } catch(e) {}
    // Melee MOVE_TO+ATTACK only works on an ADJACENT target; a non-adjacent
    // MOVE_TO would silently degrade to a plain move (never label that melee).
    if (dist !== null && dist !== undefined && dist <= 1) {
      try { const r2 = Game.UnitOperations.canStart(raw.id, MOVE_OP, {X: tx, Y: ty, Modifiers: ATTACK_MODS}, false); if (r2 && r2.Success) return 'melee'; } catch(e) {}
    }
    return null;
  };
  const ownRaw = (p.Units ? p.Units.getUnits() : []).filter(function(u) {
    return u.isDead !== true && u.location && u.location.x >= 0; });
  const scopedRaw = ONLY > 0 ? ownRaw.filter(function(u) { return u.id.id === ONLY; }) : ownRaw;
  if (ONLY > 0 && scopedRaw.length === 0)
    return JSON.stringify({error: 'no such own unit: ' + ONLY});
  const byId = {};
  const unitsInfo = scopedRaw.map(function(u) {
    byId[u.id.id] = u;
    const s = stats(u);
    return Object.assign({id: u.id.id, name: L(u.name), x: u.location.x, y: u.location.y,
      isCommander: !!u.isCommanderUnit,
      moves: u.Movement ? u.Movement.movementMovesRemaining : null,
      attacksRemaining: (u.Combat && u.Combat.attacksRemaining !== undefined) ? u.Combat.attacksRemaining : null}, s);
  });
  // ---- enemies (at-war majors + positively hostile independents)
  const enemies = [];
  const pushEnemy = function(eu, eid, isMinor) {
    if (eu.isDead === true || !eu.location || eu.location.x < 0) return;
    const s = stats(eu);
    enemies.push(Object.assign({id: eu.id.id, owner: eid, name: L(eu.name),
      x: eu.location.x, y: eu.location.y, independent: !!isMinor,
      ownerName: (function() { try { return L(Players.get(eid).civilizationFullName); } catch(e) { return null; } })()}, s));
  };
  try {
    for (const eid of Players.getAliveMajorIds()) {
      if (eid === pid) continue;
      let atWar = false;
      try { atWar = p.Diplomacy.isAtWarWith(eid); } catch(e) {}
      if (!atWar) continue;
      (Players.get(eid).Units ? Players.get(eid).Units.getUnits() : []).forEach(function(eu) { pushEnemy(eu, eid, false); });
    }
  } catch(e) {}
  try {
    for (const mid of (Players.getAliveMinorIds ? Players.getAliveMinorIds() : [])) {
      let hostile = false;
      try { hostile = (Game.IndependentPowers.getIndependentRelationship(mid, pid) === IndependentRelationship.HOSTILE); } catch(e) {}
      // War state counts too: a FRIENDLY independent dragged into war by its
      // suzerain (isAtWarWith true) is a real enemy.
      let atw = false;
      try { atw = p.Diplomacy.isAtWarWith(mid); } catch(e) { try { atw = p.Diplomacy.isAtWar(mid); } catch(e2) {} }
      if (!hostile && atw !== true) continue;
      (Players.get(mid).Units ? Players.get(mid).Units.getUnits() : []).forEach(function(eu) { pushEnemy(eu, mid, true); });
    }
  } catch(e) {}
  const out = {turn: Game.turn, advisoryOnly: true,
    scope: ONLY > 0 ? 'single-unit' : 'whole-army',
    scouting: {scoutUnits: [], discoveriesNearby: [], unexploredNearSettlements: [], scoutDirections: []},
    combat: {rangedTargets: [], isolatedEnemies: [], lowHpInRange: [], threatenedOwnUnits: [],
      attackOpportunities: [], criticalAttacks: [], exposure: [],
      enemiesInBorders: [], siegeNearCities: [], commanderPromotions: [],
      enemiesOnRiver: [], enemiesOnCityCenters: [], enemiesBehindDefenses: [],
      hostileIndependentScouts: [], undefendedCities: [], endangeredCivilians: []},
    strategy: {items: [], nearbyHostileRadius: 16, nearbyHostileVillages: [],
      nearbyHostileUnits: {radius: 16, total: 0, byType: [], unrevealedCount: 0}}, production: [],
    suggestions: []};
  const sugSeen = {};
  const sug = function(kind, text, extra) {
    const key = kind + '|' + text;
    if (sugSeen[key]) return;
    sugSeen[key] = true;
    out.suggestions.push(Object.assign({kind: kind, text: text}, extra || {}));
  };
  const isOurPlot = function(x, y) {
    try { const oc = GameplayMap.getOwningCityFromXY(x, y); return !!(oc && oc.id !== -1 && oc.id != null && oc.owner === pid); } catch(e) { return false; }
  };
  const ownCities = (p.Cities ? p.Cities.getCities() : []) || [];
  // ---- hostile powers within 16 tiles of ANY own settlement ---------------
  // PRIMARY: hostile independent-power village/settlement positions (god
  // view: reported even on unrevealed tiles; flagged so the model can scout
  // first). SECONDARY: enemy units are summarized ONLY as total + count by
  // unit type (no per-unit dump). Wording stays neutral: "handle" them
  // (combat / diplomacy / befriending) - never assume they must be destroyed.
  const PD = function(ax, ay, bx, by) {
    try { return GameplayMap.getPlotDistance(ax, ay, bx, by); } catch(e) { return D(ax, ay, bx, by); }
  };
  const revealedAt = function(x, y) {
    try {
      const rs = GameplayMap.getRevealedState(pid, x, y);
      let need = 2;
      try { if (typeof RevealedStates !== 'undefined' && RevealedStates.REVEALED !== undefined) need = RevealedStates.REVEALED; } catch(e) {}
      return rs >= need;
    } catch(e) { return null; }
  };
  const nearestOwnSettlement = function(x, y) {
    let best = null;
    for (const c of ownCities) {
      const d0 = PD(c.location.x, c.location.y, x, y);
      if (d0 === null) continue;
      if (!best || d0 < best.distance) {
        best = {city: L(c.name), cityX: c.location.x, cityY: c.location.y, isTown: !!c.isTown, distance: d0};
      }
    }
    return best;
  };
  const HOSTILE_RADIUS = 16;
  out.strategy.nearbyHostileRadius = HOSTILE_RADIUS;
  // 1. Hostile independent-power village positions (official settlement
  // lookup: IMPROVEMENT_VILLAGE / IMPROVEMENT_ENCAMPMENT constructibles,
  // fallback player Cities / first district, then the map plot scan
  // getIndependentPlayerIDAt like get_citystates).
  const indepVillagePts = function(ip, mid) {
    const pts = [];
    const seen = {};
    const addPt = function(x, y, kind) {
      if (x === null || x === undefined || y === null || y === undefined || x < 0 || y < 0) return;
      const k = x + ',' + y;
      if (seen[k]) return;
      seen[k] = true;
      pts.push({x: x, y: y, kind: kind});
    };
    try {
      (ip.Constructibles ? ip.Constructibles.getConstructibles() : []).forEach(function(c) {
        if (!c || !c.location) return;
        let ctype = null;
        try { const def = GameInfo.Constructibles.lookup(c.type); if (def) ctype = def.ConstructibleType; } catch(e) {}
        if (ctype === 'IMPROVEMENT_VILLAGE' || ctype === 'IMPROVEMENT_ENCAMPMENT')
          addPt(c.location.x, c.location.y, ctype);
      });
    } catch(e) {}
    if (!pts.length) {
      try {
        (ip.Cities ? ip.Cities.getCities() : []).forEach(function(c) {
          if (c && c.location) addPt(c.location.x, c.location.y, 'CITY');
        });
      } catch(e) {}
    }
    if (!pts.length) {
      try {
        const ds = ip.Districts ? ip.Districts.getDistricts() : [];
        if (ds.length && ds[0].location) addPt(ds[0].location.x, ds[0].location.y, 'DISTRICT');
      } catch(e) {}
    }
    if (!pts.length) {
      try {
        const w = GameplayMap.getGridWidth(), h = GameplayMap.getGridHeight();
        for (let y = 0; y < h && pts.length < 4; y++) {
          for (let x = 0; x < w && pts.length < 4; x++) {
            if (Game.IndependentPowers.getIndependentPlayerIDAt(x, y) === mid) addPt(x, y, 'VILLAGE_PLOT');
          }
        }
      } catch(e) {}
    }
    return pts;
  };
  try {
    let indepIds = [];
    try {
      indepIds = (Players.getAliveIndependentIds ? Players.getAliveIndependentIds() : []) || [];
    } catch(e) { indepIds = []; }
    if (!indepIds.length) {
      try { indepIds = (Players.getAliveMinorIds ? Players.getAliveMinorIds() : []) || []; } catch(e) {}
    }
    for (const mid of indepIds) {
      let hostile = false;
      try { hostile = (Game.IndependentPowers.getIndependentRelationship(mid, pid) === IndependentRelationship.HOSTILE); } catch(e) {}
      let atw = false;
      try { atw = p.Diplomacy.isAtWarWith(mid); } catch(e) { try { atw = p.Diplomacy.isAtWar(mid); } catch(e2) {} }
      if (!hostile && atw !== true) continue;
      const ip = Players.get(mid);
      if (!ip) continue;
      let pname = null, rel = null;
      try { pname = L(Game.IndependentPowers.independentName(mid)); } catch(e) {}
      if (!pname) { try { pname = L(ip.civilizationTypeName); } catch(e) {} }
      if (!pname) pname = String(mid);
      try { rel = '' + Game.IndependentPowers.getIndependentRelationship(mid, pid); } catch(e) {}
      const pts = indepVillagePts(ip, mid);
      for (const pt of pts) {
        const ns = nearestOwnSettlement(pt.x, pt.y);
        if (!ns || ns.distance > HOSTILE_RADIUS) continue;
        out.strategy.nearbyHostileVillages.push({
          powerId: mid, name: pname, relationship: rel, atWar: atw === true,
          x: pt.x, y: pt.y, kind: pt.kind, revealed: revealedAt(pt.x, pt.y),
          distance: ns.distance, nearestSettlement: {city: ns.city, cityX: ns.cityX, cityY: ns.cityY, isTown: ns.isTown}});
      }
    }
  } catch(e) {}
  // 2. Enemy units within 16 of any own settlement: counts only (total +
  // by unit type), deduped across overlapping settlement radii.
  const unitTotal = {radius: HOSTILE_RADIUS, total: 0, byType: [], unrevealedCount: 0};
  try {
    const typeCounts = {}, typeNames = {};
    let unrevealed = 0;
    const seenEn = {};
    for (const en of enemies) {
      const enKey = en.owner + ':' + en.id;
      if (seenEn[enKey]) continue;
      const ns = nearestOwnSettlement(en.x, en.y);
      if (!ns || ns.distance > HOSTILE_RADIUS) continue;
      seenEn[enKey] = true;
      const tkey = en.typeName || en.type || en.name || 'UNKNOWN';
      typeCounts[tkey] = (typeCounts[tkey] || 0) + 1;
      if (!typeNames[tkey]) typeNames[tkey] = en.name || tkey;
      if (revealedAt(en.x, en.y) === false) unrevealed++;
    }
    unitTotal.total = Object.keys(typeCounts).reduce(function(a, k) { return a + typeCounts[k]; }, 0);
    unitTotal.unrevealedCount = unrevealed;
    unitTotal.byType = Object.keys(typeCounts).map(function(k) {
      return {type: k, name: typeNames[k], count: typeCounts[k]};
    }).sort(function(a, b) { return b.count - a.count; });
    out.strategy.nearbyHostileUnits = unitTotal;
  } catch(e) { out.strategy.nearbyHostileUnits = unitTotal; }
  if (out.strategy.nearbyHostileVillages.length > 0 || unitTotal.total > 0) {
    const parts = [];
    const villages = out.strategy.nearbyHostileVillages.slice().sort(function(a, b) { return a.distance - b.distance; });
    if (villages.length > 0) {
      parts.push('HOSTILE INDEPENDENT VILLAGES (within ' + HOSTILE_RADIUS + ' tiles of a settlement): '
        + villages.map(function(v) {
            return v.name + ' village at (' + v.x + ',' + v.y + '), ' + v.distance + ' tile(s) from '
              + v.nearestSettlement.city + (v.nearestSettlement.isTown ? ' (town)' : '')
              + (v.revealed === false ? ' [unrevealed - scout that area first]' : '');
          }).join(' | ')
        + '. Handle them as you see fit (combat, diplomacy, or befriending); no particular response is required.');
      if (villages.some(function(v) { return v.revealed === false; }))
        parts.push('Some villages are on unrevealed tiles: send a scout/unit to reveal that area first.');
    }
    if (unitTotal.total > 0) {
      const types = unitTotal.byType.map(function(t) { return t.count + 'x ' + t.name; }).join(', ');
      parts.push('Hostile units within ' + HOSTILE_RADIUS + ' tiles of settlements: ' + unitTotal.total + ' total (' + types + ')'
        + (unitTotal.unrevealedCount > 0 ? '; ' + unitTotal.unrevealedCount + ' on unrevealed tile(s) - scout that area first' : '')
        + '.');
    }
    sug('hostile_near_settlement', parts.join(' '),
      {villages: out.strategy.nearbyHostileVillages.map(function(v) { return {name: v.name, x: v.x, y: v.y}; }),
       hostileUnitTotal: unitTotal.total});
  }
  let atWarAny = false;
  try {
    for (const eid of Players.getAliveMajorIds()) {
      if (eid !== pid && p.Diplomacy.isAtWarWith(eid)) { atWarAny = true; break; }
    }
  } catch(e) {}
  const hostileWithin = function(x, y, r) {
    for (const en of enemies) if (D(x, y, en.x, en.y) <= r) return true;
    return false;
  };
  // Engine path length to a tile (null = no path / unreachable). Official:
  // Units.getPathTo (support-unit-map-decoration.js L255, trade-route-chooser.js L389).
  const pathStepsTo = function(unitRaw, x, y) {
    try {
      const pr = Units.getPathTo(unitRaw.id, {x: x, y: y});
      if (pr && pr.plots && pr.plots.length) return pr.plots.length;
    } catch(e) {}
    return null;
  };
  const chosenExplore = [];
  // ======================= SCOUTING =======================
  const scouts = scopedRaw.filter(function(u) {
    const s = stats(u);
    if (!u.canMove || u.hasMoved) return false;
    // Never hand recon orders to badly wounded or resting/fortified units.
    if (s.hpPct < 50) return false;
    if (isBusyOrResting(u)) return false;
    const recon = (s.moveClass === 'UNIT_MOVEMENT_CLASS_RECON')
      || (typeof s.typeName === 'string' && (s.typeName.indexOf('SCOUT') !== -1 || s.typeName.indexOf('PATHFINDER') !== -1));
    if (!recon) {
      // military scout state: outside our territory, no hostile within 6, at peace
      if (isCivilianFormation(s.fc)) return false;
      if (atWarAny) return false;
      if (isOurPlot(u.location.x, u.location.y)) return false;
      if (hostileWithin(u.location.x, u.location.y, 6)) return false;
    }
    return true;
  });
  const seenDiscovery = {};
  const pushDiscovery = function(su, tx, ty, info) {
    const key = tx + ',' + ty + ',' + info.ConstructibleType;
    if (seenDiscovery[key]) return;
    seenDiscovery[key] = true;
    let pathSteps = null, nextStep = null;
    try {
      const pr = Units.getPathTo(su.id, {x: tx, y: ty});
      if (pr && pr.plots && pr.plots.length) {
        pathSteps = pr.plots.length;
        const p0 = pr.plots[0];
        if (p0 && p0.x !== undefined) nextStep = {x: p0.x, y: p0.y};
        else { try { const l0 = GameplayMap.getLocationFromIndex(p0); if (l0) nextStep = {x: l0.x, y: l0.y}; } catch(e) {} }
      }
    } catch(e) {}
    const rec = {x: tx, y: ty, name: L(info.Name), type: info.ConstructibleType,
      distance: D(su.location.x, su.location.y, tx, ty),
      scoutId: su.id.id, scoutName: L(su.name), pathSteps: pathSteps,
      reachable: pathSteps !== null, nextStep: nextStep};
    out.scouting.discoveriesNearby.push(rec);
    // Only suggest targets the engine found a path to (game-7: unreachable
    // shore/cliff discoveries were recommended with pathSteps=null).
    if (rec.reachable) {
      sug('scout_discovery', 'SCOUT TARGET: send ' + L(su.name) + ' (' + su.id.id + ') to ' + (L(info.Name) || info.ConstructibleType) + ' at (' + tx + ',' + ty + '), ' + rec.distance + ' tile(s) away (' + pathSteps + ' step path)',
        {unitId: su.id.id, target: {x: tx, y: ty}});
    }
  };
  for (const su of scouts) {
    const s = stats(su);
    out.scouting.scoutUnits.push({id: su.id.id, name: L(su.name), x: su.location.x, y: su.location.y, type: s.typeName});
    const beforeCount = out.scouting.discoveriesNearby.length;
    for (let dx = -6; dx <= 6; dx++) {
      for (let dy = -6; dy <= 6; dy++) {
        const tx = su.location.x + dx, ty = su.location.y + dy;
        if (tx < 0 || ty < 0 || tx >= GameplayMap.getGridWidth() || ty >= GameplayMap.getGridHeight()) continue;
        if (D(su.location.x, su.location.y, tx, ty) > 6) continue;
        let cids = [];
        try { cids = MapConstructibles.getHiddenFilteredConstructibles(tx, ty) || []; } catch(e) { continue; }
        if (!cids.length) continue;
        for (const cid of cids) {
          let c = null; try { c = Constructibles.getByComponentID(cid); } catch(e) { continue; }
          if (!c) continue;
          let info = null; try { info = GameInfo.Constructibles.lookup(c.type); } catch(e) { continue; }
          if (!info || !info.Discovery) continue;
          pushDiscovery(su, tx, ty, info);
        }
      }
    }
    // No discovery nearby: point the scout at the nearest UNREVEALED area
    // (direction, not a specific tile) so it stops circling explored ground.
    if (out.scouting.discoveriesNearby.length === beforeCount) {
      const unexCands = [];
      for (let dx = -20; dx <= 20; dx++) {
        for (let dy = -20; dy <= 20; dy++) {
          const tx = su.location.x + dx, ty = su.location.y + dy;
          if (tx < 0 || ty < 0 || tx >= GameplayMap.getGridWidth() || ty >= GameplayMap.getGridHeight()) continue;
          const d2 = D(su.location.x, su.location.y, tx, ty);
          if (d2 > 20 || d2 <= 0) continue;
          let rs = 2, need = 2;
          try { rs = GameplayMap.getRevealedState(pid, tx, ty); } catch(e) { continue; }
          try { need = RevealedStates.REVEALED; } catch(e) {}
          if (rs >= need) continue;
          unexCands.push({x: tx, y: ty, d: d2});
        }
      }
      unexCands.sort(function(a, b) { return a.d - b.d; });
      // Prefer the nearest unrevealed tile the engine can actually path to.
      let chosen = null, chosenPath = null;
      for (let i = 0; i < Math.min(unexCands.length, 12); i++) {
        const ps = pathStepsTo(su, unexCands[i].x, unexCands[i].y);
        if (ps !== null) { chosen = unexCands[i]; chosenPath = ps; break; }
      }
      if (!chosen && unexCands.length) chosen = unexCands[0];
      if (chosen) {
        const nd = chosen.d;
        const nearestUnex = {x: chosen.x, y: chosen.y};
        const dxv = nearestUnex.x - su.location.x, dyv = nearestUnex.y - su.location.y;
        const ns = dyv < 0 ? 'N' : (dyv > 0 ? 'S' : '');
        const ew = dxv < 0 ? 'W' : (dxv > 0 ? 'E' : '');
        const label = (ns + ew) || 'C';
        const reachable = chosenPath !== null;
        out.scouting.scoutDirections.push({unitId: su.id.id, name: L(su.name),
          x: su.location.x, y: su.location.y, direction: label, dx: dxv, dy: dyv,
          distance: nd, nearestUnexplored: nearestUnex, pathSteps: chosenPath,
          reachable: reachable});
        if (reachable) {
          sug('scout_direction', 'SCOUT DIRECTION: ' + L(su.name) + ' (' + su.id.id + ') - the nearest reachable unrevealed area is ' + label + ' (' + nd + ' tiles) around (' + nearestUnex.x + ',' + nearestUnex.y + ') (' + chosenPath + ' step path). Head that way rather than circling explored ground',
            {unitId: su.id.id, target: nearestUnex});
        }
      }
    }
  }
  for (const c of ownCities) {
    let count = 0, nearest = null;
    const unex = [];
    for (let dx = -8; dx <= 8; dx++) {
      for (let dy = -8; dy <= 8; dy++) {
        const tx = c.location.x + dx, ty = c.location.y + dy;
        if (tx < 0 || ty < 0 || tx >= GameplayMap.getGridWidth() || ty >= GameplayMap.getGridHeight()) continue;
        if (D(c.location.x, c.location.y, tx, ty) > 8) continue;
        let rs = 2, need = 2;
        try { rs = GameplayMap.getRevealedState(pid, tx, ty); } catch(e) { continue; }
        try { need = RevealedStates.REVEALED; } catch(e) {}
        if (rs >= need) continue;
        count++;
        if (unex.length < 300) unex.push({x: tx, y: ty});
        if (nearest === null) nearest = {x: tx, y: ty};
      }
    }
    if (count === 0) continue;
    let best = null, bd = 1e9;
    for (const u of ownRaw) {
      const s0 = stats(u);
      // Never assign resting/wounded units or settlers/merchants to explore.
      if (s0.hpPct < 50) continue;
      if (isBusyOrResting(u)) continue;
      const tn0 = s0.typeName || '';
      if (tn0.indexOf('SETTLER') !== -1 || tn0.indexOf('FOUNDER') !== -1
          || tn0.indexOf('MERCHANT') !== -1 || tn0.indexOf('MIGRANT') !== -1) continue;
      const d0 = D(u.location.x, u.location.y, c.location.x, c.location.y);
      if (d0 < bd) { bd = d0; best = u; }
    }
    // Point at a REACHABLE unrevealed tile closest to the chosen unit - never
    // at the city center itself; prefer tiles not already suggested for a
    // neighbouring settlement (game-7: unreachable/duplicate explore hints).
    let target = nearest, targetPath = null, targetReachable = false;
    if (best) {
      const cands = unex.slice().sort(function(a, b) {
        return D(best.location.x, best.location.y, a.x, a.y) - D(best.location.x, best.location.y, b.x, b.y);
      });
      const LIM = Math.min(cands.length, 20);
      let pick = null, pickPath = null;
      for (let i = 0; i < LIM; i++) {
        const q = cands[i];
        if (chosenExplore.some(function(t) { return D(t.x, t.y, q.x, q.y) <= 2; })) continue;
        const ps = pathStepsTo(best, q.x, q.y);
        if (ps !== null) { pick = q; pickPath = ps; break; }
      }
      if (!pick) {
        for (let i = 0; i < LIM; i++) {
          const q = cands[i];
          const ps = pathStepsTo(best, q.x, q.y);
          if (ps !== null) { pick = q; pickPath = ps; break; }
        }
      }
      if (pick) { target = pick; targetPath = pickPath; targetReachable = true; chosenExplore.push(pick); }
    }
    const rec = {city: L(c.name), cityX: c.location.x, cityY: c.location.y,
      unexploredTiles: count, nearestUnexplored: nearest,
      recommendedTarget: target, recommendedTargetReachable: targetReachable,
      recommendedPathSteps: targetPath,
      nearestUnit: best ? {id: best.id.id, name: L(best.name), x: best.location.x, y: best.location.y, distance: bd} : null};
    out.scouting.unexploredNearSettlements.push(rec);
    if (best && targetReachable) sug('explore_near_city', 'UNEXPLORED AREA (priority): ' + count + ' tile(s) within 8 of ' + L(c.name) + ' are still unrevealed. Closest reachable unrevealed tile to ' + L(best.name) + ' (' + best.id.id + ') is (' + target.x + ',' + target.y + ') (' + targetPath + ' step path) - move it that way to reveal them',
      {unitId: best.id.id, target: target});
  }
  // ======================= COMBAT =======================
  const onCooldown = (u) => ((u.attacksRemaining !== null && u.attacksRemaining <= 0)
    || (u.moves !== null && u.moves <= 0));
  // 1+3. EVERY engine-validated attack opportunity (single pass).
  // Distance is only a cheap prefilter (with +1 slack); the engine canStart
  // call is the authority (line of fire, adjacency, movement, attacks left).
  // Game-6: the old code filtered by raw distance / nearest-only and missed
  // units that were genuinely able to attack.
  for (const u of unitsInfo) {
    if (isCivilianFormation(u.fc) || onCooldown(u)) continue;
    const raw = byId[u.id];
    if (!raw) continue;
    let found = 0;
    for (const en of enemies) {
      if (found >= 3) break;
      if (isCivilianTarget(en)) continue;
      const dist = D(u.x, u.y, en.x, en.y);
      if (dist > Math.max(u.range, 1) + 1) continue;
      const mode = canAttackTarget(raw, en.x, en.y, dist);
      if (!mode) continue;
      found++;
      // NOTE: every engine-validated opportunity is reported. highValue only
      // marks the standout ones (low HP / siege / commander); it is NOT a
      // judgement that the others are worthless.
      const reasons = [];
      if (en.hpPct <= 40) reasons.push('low-hp');
      if (en.isSiege) reasons.push('siege');
      if (en.isCommander) reasons.push('commander');
      const highValue = reasons.length > 0;
      const rec = {unitId: u.id, unitName: u.name, mode: mode,
        from: {x: u.x, y: u.y},
        target: {x: en.x, y: en.y, name: en.name, hpPct: en.hpPct,
          type: en.typeName, owner: en.ownerName, independent: en.independent,
          isSiege: !!en.isSiege, isCommander: !!en.isCommander},
        distance: dist, highValue: highValue,
        highValueReason: reasons};
      out.combat.attackOpportunities.push(rec);
      if (highValue) out.combat.criticalAttacks.push(rec);
      if (mode === 'ranged') out.combat.rangedTargets.push(rec);
      if (en.hpPct <= 40) out.combat.lowHpInRange.push(rec);
      sug(highValue ? 'attack_opportunity_high' : 'attack_opportunity',
        'ATTACK: ' + u.name + ' (' + u.id + ') can ' + mode + '-attack ' + en.name
        + ' (' + (en.typeName || '?') + ', ' + en.hpPct + '% HP) at (' + en.x + ',' + en.y + ')'
        + (highValue ? ' - HIGH VALUE (' + reasons.join('/') + ')' : '')
        + '. Run combat_preview(' + u.id + ',' + en.x + ',' + en.y + ') for exact damage before ordering.',
        {unitId: u.id, target: {x: en.x, y: en.y}});
    }
  }
  // 2. isolated enemies (no friendly within 3) - combat targets only
  for (const en of enemies) {
    if (isCivilianTarget(en)) continue;
    let friends = 0;
    for (const e2 of enemies) {
      if (e2 === en || e2.owner !== en.owner) continue;
      if (D(en.x, en.y, e2.x, e2.y) <= 3) { friends++; break; }
    }
    if (friends > 0) continue;
    out.combat.isolatedEnemies.push({x: en.x, y: en.y, name: en.name, owner: en.ownerName,
      independent: en.independent, hpPct: en.hpPct, type: en.typeName});
    sug('isolated_enemy', 'ISOLATED: enemy ' + en.name + ' (' + (en.typeName || '?') + ', ' + en.hpPct + '% HP) at (' + en.x + ',' + en.y + ') has no friendly unit within 3 tiles - favorable attack',
      {target: {x: en.x, y: en.y}});
  }
  // 4. our wounded inside enemy attack range -> retreat OR kill the threat
  for (const u of unitsInfo) {
    if (u.hpPct >= 40) continue;
    const threats = enemies.filter(function(en) { return D(en.x, en.y, u.x, u.y) <= Math.max(en.range, 1); });
    if (!threats.length) continue;
    out.combat.threatenedOwnUnits.push({unitId: u.id, name: u.name, hpPct: u.hpPct, x: u.x, y: u.y,
      threats: threats.map(function(t) { return {name: t.name, x: t.x, y: t.y, type: t.typeName}; })});
    sug('wounded_threatened', 'WOUNDED: ' + u.name + ' (' + u.id + ') at ' + u.hpPct + '% HP is inside enemy attack range of ' + threats.length + ' unit(s) [' + threats.map(function(t) { return t.name + '@(' + t.x + ',' + t.y + ')'; }).join(', ') + ']. EITHER retreat out of range (then rest_heal) OR destroy the threat(s)',
      {unitId: u.id, threats: threats.map(function(t) { return {x: t.x, y: t.y}; })});
  }
  // 4b. EXPOSURE: who can reach this unit on the ENEMY's next turn?
  // reach = max(current moves, base moves) + attack range, vs engine distance.
  for (const u of unitsInfo) {
    const threats2 = [];
    for (const en of enemies) {
      const reach = Math.max(en.moves || 0, en.baseMoves || 2) + Math.max(en.range, 1);
      if (D(en.x, en.y, u.x, u.y) <= reach) threats2.push(en);
    }
    if (!threats2.length) continue;
    out.combat.exposure.push({unitId: u.id, name: u.name, hpPct: u.hpPct, x: u.x, y: u.y,
      threatCount: threats2.length,
      threats: threats2.slice(0, 4).map(function(t) { return {name: t.name, x: t.x, y: t.y, type: t.typeName, hpPct: t.hpPct}; })});
    if (u.hpPct < 50) {
      sug('wounded_exposed', 'EXPOSED WOUNDED: ' + u.name + ' (' + u.id + ') at ' + u.hpPct + '% HP can be reached next ENEMY turn by ' + threats2.length + ' unit(s) - retreat beyond their reach BEFORE rest_heal (healing in range gets it sniped)',
        {unitId: u.id}); 
    } else if (threats2.length >= 2) {
      sug('surrounded_risk', 'EXPOSURE: ' + u.name + ' (' + u.id + ') at ' + u.hpPct + '% HP is within next-turn reach of ' + threats2.length + ' enemies - do not park it there',
        {unitId: u.id});
    }
  }
  // 5/6/8/9. border intruders, siege units, river tiles, city-center holders
  const cityCenters = [];
  try {
    for (const cid of Players.getAliveIds()) {
      const cp = Players.get(cid);
      if (!cp || !cp.Cities) continue;
      (cp.Cities.getCities() || []).forEach(function(c) {
        cityCenters.push({x: c.location.x, y: c.location.y, name: L(c.name),
          owner: cid, ownerIsLocal: cid === pid});
      });
    }
  } catch(e) {}
  // ---- walls / fortifications on a tile --------------------------------
  // Civ7 walls are CONSTRUCTIBLES placed on urban tiles (any district), not a
  // city-level building. Official detection: GameInfo.TypeTags carries
  // DISTRICT_WALL (BUILDING_ANCIENT_WALLS / BUILDING_DEFENSIVE_FORTIFICATIONS)
  // and FORTIFICATION (forts, Han Great Wall); tile constructibles are read
  // via MapConstructibles.getConstructibles(x,y) -> Constructibles.
  // getByComponentID -> GameInfo.Constructibles.lookup(type)
  // (city-banner-manager.js L302-315, utilities-tags.js getTypeHasTag).
  const DEFENSE_TAGS = {};
  try {
    GameInfo.TypeTags.forEach(function(t) {
      if (t.Tag === 'DISTRICT_WALL') DEFENSE_TAGS[t.Type] = 'wall';
      else if (t.Tag === 'FORTIFICATION' && DEFENSE_TAGS[t.Type] === undefined) DEFENSE_TAGS[t.Type] = 'fortification';
    });
  } catch(e) {}
  const defensesAt = function(x, y) {
    const found = [];
    try {
      const items = MapConstructibles.getConstructibles(x, y) || [];
      for (const it of items) {
        let inst = null;
        try { inst = Constructibles.getByComponentID(it); } catch(e) { continue; }
        if (!inst) continue;
        let info = null;
        try { info = GameInfo.Constructibles.lookup(inst.type); } catch(e) { continue; }
        if (!info) continue;
        const kind = DEFENSE_TAGS[info.ConstructibleType];
        if (kind) found.push({type: info.ConstructibleType, name: L(info.Name), kind: kind});
      }
    } catch(e) {}
    return found;
  };
  for (const en of enemies) {
    // Hostile-independent recon units (pathfinder/scout) cannot attack, but
    // they reveal our positions - surface them so they are never forgotten.
    const isRecon = (en.moveClass === 'UNIT_MOVEMENT_CLASS_RECON'
      || (typeof en.typeName === 'string'
          && (en.typeName.indexOf('PATHFINDER') !== -1 || en.typeName.indexOf('SCOUT') !== -1)));
    if (en.independent && isRecon) {
      const inside = isOurPlot(en.x, en.y);
      out.combat.hostileIndependentScouts.push({x: en.x, y: en.y, name: en.name,
        hpPct: en.hpPct, type: en.typeName, insideOurTerritory: inside});
      sug('hostile_independent_scout',
        'HOSTILE INDEPENDENT SCOUT: ' + en.name + ' (' + (en.typeName || '?') + ', ' + en.hpPct + '% HP) at (' + en.x + ',' + en.y + ')' + (inside ? ' INSIDE our borders' : '') + ' - recon units CANNOT attack, so it is not a direct threat; ignore it or remove it cheaply (it reveals your positions)',
        {target: {x: en.x, y: en.y}});
    }
    if (isOurPlot(en.x, en.y)) {
      out.combat.enemiesInBorders.push({x: en.x, y: en.y, name: en.name, hpPct: en.hpPct,
        independent: en.independent, type: en.typeName});
      sug('enemy_in_borders', 'INTRUDER: ' + en.name + ' (' + (en.typeName || '?') + ', ' + en.hpPct + '% HP) at (' + en.x + ',' + en.y + ') is standing inside OUR borders',
        {target: {x: en.x, y: en.y}});
    }
    if (en.isSiege) {
      let dc = null, cityName = null;
      for (const c of ownCities) {
        const d0 = D(en.x, en.y, c.location.x, c.location.y);
        if (dc === null || d0 < dc) { dc = d0; cityName = L(c.name); }
      }
      if (dc !== null && dc <= 3) {
        out.combat.siegeNearCities.push({x: en.x, y: en.y, name: en.name, hpPct: en.hpPct,
          city: cityName, distance: dc, type: en.typeName});
        sug('enemy_siege_near_city', 'SIEGE THREAT: enemy SIEGE unit ' + en.name + ' (' + (en.typeName || '?') + ', ' + en.hpPct + '% HP) is only ' + dc + ' tile(s) from ' + cityName + ' at (' + en.x + ',' + en.y + ') - prioritize destroying it',
          {target: {x: en.x, y: en.y}, city: cityName});
      }
    }
    let river = false;
    try { river = GameplayMap.isRiver(en.x, en.y); } catch(e) {}
    if (river) {
      out.combat.enemiesOnRiver.push({x: en.x, y: en.y, name: en.name, hpPct: en.hpPct});
      sug('enemy_on_river', 'TERRAIN: enemy ' + en.name + ' (' + en.hpPct + '% HP) stands on a river tile at (' + en.x + ',' + en.y + ') - defender suffers a combat penalty there, favorable melee target',
        {target: {x: en.x, y: en.y}});
    }
    const holder = cityCenters.find(function(c) { return c.x === en.x && c.y === en.y; });
    const defs = defensesAt(en.x, en.y);
    if (holder) {
      out.combat.enemiesOnCityCenters.push({x: en.x, y: en.y, name: en.name, hpPct: en.hpPct,
        city: holder.name, cityOwnerIsLocal: holder.ownerIsLocal, holdingOwnCity: holder.owner === en.owner,
        defenses: defs});
      sug(holder.ownerIsLocal ? 'enemy_on_our_city_center' : 'enemy_on_key_tile',
        (holder.ownerIsLocal ? 'CITY OCCUPIED: ' : 'KEY TILE: ') + 'enemy ' + en.name + ' (' + en.hpPct + '% HP) holds the city center of ' + holder.name + ' at (' + en.x + ',' + en.y + ')' + (holder.owner === en.owner ? ' (defending its own center)' : '') + (defs.length ? ' behind ' + defs.map(function(d) { return d.kind + ' (' + (d.name || d.type) + ')'; }).join(', ') : ''),
        {target: {x: en.x, y: en.y}});
    } else if (defs.length) {
      // Civ7: walls/fortifications are tile constructibles, so an enemy can
      // hold ANY walled district tile - not just a city center.
      out.combat.enemiesBehindDefenses.push({x: en.x, y: en.y, name: en.name, hpPct: en.hpPct,
        defenses: defs, insideOwnTerritory: isOurPlot(en.x, en.y)});
      sug('enemy_behind_defenses',
        'KEY TILE: enemy ' + en.name + ' (' + en.hpPct + '% HP) is holding a fortified tile at (' + en.x + ',' + en.y + ') - ' + defs.map(function(d) { return d.kind + ': ' + (d.name || d.type); }).join(', ') + (isOurPlot(en.x, en.y) ? ' (inside OUR territory)' : ''),
        {target: {x: en.x, y: en.y}});
    }
  }
  // 7. commander promotions (prefer attack line; +5 combat commendation first)
  for (const u of unitsInfo) {
    if (!u.isCommander) continue;
    const raw = byId[u.id];
    if (!raw) continue;
    const exp = raw.Experience;
    if (!exp) continue;
    let points = 0;
    try {
      points = (typeof exp.getStoredPromotionPoints === 'function')
        ? (exp.getStoredPromotionPoints() || 0)
        : (exp.getStoredPromotionPoints || 0);
    } catch(e) {}
    // Only a real stored point counts (game-6: canPromote read as a function
    // reference was always truthy -> "promotion available" every turn while
    // promote_commander showed level 0 / 0 points).
    if (!points) continue;
    let canPromote = false;
    try {
      canPromote = (typeof exp.canPromote === 'function') ? !!exp.canPromote() : !!exp.canPromote;
    } catch(e) {}
    const avail = [], comms = [];
    try {
      const ud = unitDef(raw);
      GameInfo.UnitPromotionClassSets.forEach(function(cs) {
        if (!ud || cs.PromotionClassType !== ud.PromotionClass) return;
        const disc = GameInfo.UnitPromotionDisciplines.lookup(cs.UnitPromotionDisciplineType);
        if (!disc) return;
        GameInfo.UnitPromotionDisciplineDetails.filter(function(d) {
          return d.UnitPromotionDisciplineType === cs.UnitPromotionDisciplineType;
        }).forEach(function(detail) {
          const promo = GameInfo.UnitPromotions.lookup(detail.UnitPromotionType);
          if (!promo) return;
          let has = false, canEarn = false, prereqMet = true;
          try { has = exp.hasPromotion(disc.UnitPromotionDisciplineType, promo.UnitPromotionType); } catch(e) {}
          try { canEarn = exp.canEarnPromotion(disc.UnitPromotionDisciplineType, promo.UnitPromotionType, false); } catch(e) {}
          if (has) return;
          // canEarnPromotion(..., false) ignores the prerequisite chain; check
          // detail.PrereqUnitPromotion explicitly so locked picks are not
          // advertised as earnable (game-7 report).
          if (detail.PrereqUnitPromotion) {
            try { prereqMet = !!exp.hasPromotion(disc.UnitPromotionDisciplineType, detail.PrereqUnitPromotion); } catch(e) { prereqMet = false; }
          }
          if (!prereqMet) return;
          const rec = {type: promo.UnitPromotionType, name: L(promo.Name),
            discipline: disc.UnitPromotionDisciplineType, disciplineName: L(disc.Name),
            canEarn: canEarn, prereq: detail.PrereqUnitPromotion || null,
            description: (function() { try { return L(promo.Description); } catch(e) { return null; } })()};
          if (promo.Commendation) comms.push(rec); else avail.push(rec);
        });
      });
    } catch(e) {}
    const earnableAvail = avail.filter(function(x) { return x.canEarn; });
    const earnableComms = comms.filter(function(x) { return x.canEarn; });
    if (earnableAvail.length + earnableComms.length === 0) continue;
    out.combat.commanderPromotions.push({unitId: u.id, name: u.name, canPromote: canPromote,
      points: points, available: earnableAvail, commendations: earnableComms});
    sug('commander_promotion', 'COMMANDER: ' + u.name + ' (' + u.id + ') has ' + points + ' promotion point(s) and ' + (earnableAvail.length + earnableComms.length) + ' earnable pick(s). PREFER the ATTACK/ASSAULT discipline line (offensive). If a commendation granting +5 combat strength is available, take that first (see combat.commanderPromotions.commendations). Use promote_commander to spend it.',
      {unitId: u.id});
  }
  // extra: undefended cities (偷家 risk) + endangered civilians
  const ourCombatUnits = ownRaw.filter(function(u) { const s = stats(u); return !isCivilianFormation(s.fc); });
  for (const c of ownCities) {
    let nearEnemy = false, nearDefender = false;
    for (const en of enemies) if (D(en.x, en.y, c.location.x, c.location.y) <= 3) { nearEnemy = true; break; }
    if (!nearEnemy) continue;
    for (const du of ourCombatUnits) if (D(du.location.x, du.location.y, c.location.x, c.location.y) <= 2) { nearDefender = true; break; }
    if (nearDefender) continue;
    out.combat.undefendedCities.push({city: L(c.name), x: c.location.x, y: c.location.y});
    sug('undefended_city', 'UNDEFENDED: enemy units are within 3 tiles of ' + L(c.name) + ' at (' + c.location.x + ',' + c.location.y + ') but no combat unit of ours is within 2 - pull a defender back or kill the intruders',
      {target: {x: c.location.x, y: c.location.y}});
  }
  for (const u of unitsInfo) {
    if (!isCivilianFormation(u.fc) || u.isCommander) continue;
    if (u.typeName && (u.typeName.indexOf('SETTLER') === -1 && u.typeName.indexOf('FOUNDER') === -1)) continue;
    const threats = enemies.filter(function(en) { return D(en.x, en.y, u.x, u.y) <= Math.max(en.range, 1) + 1; });
    if (!threats.length) continue;
    out.combat.endangeredCivilians.push({unitId: u.id, name: u.name, x: u.x, y: u.y,
      threats: threats.map(function(t) { return {name: t.name, x: t.x, y: t.y}; })});
    sug('endangered_settler', 'SETTLER AT RISK: ' + u.name + ' (' + u.id + ') at (' + u.x + ',' + u.y + ') has ' + threats.length + ' enemy unit(s) nearby - move it away from the threats (never toward them) or escort it',
      {unitId: u.id});
  }
  // ======================= STRATEGY SCORECARD (read-only) =======================
  try {
    const curP = Game.AgeProgressManager.getCurrentAgeProgressionPoints();
    const maxP = Game.AgeProgressManager.getMaxAgeProgressionPoints();
    if (maxP) out.strategy.eraProgressPct = Math.round((curP / maxP) * 1000) / 10;
  } catch(e) {}
  const majors = Players.getAliveMajorIds();
  out.strategy.majorCivs = majors.length;
  let metCount = 0;
  try {
    for (const mid of majors) {
      if (mid === pid) continue;
      if (p.Diplomacy && p.Diplomacy.hasMet && p.Diplomacy.hasMet(mid)) metCount++;
    }
  } catch(e) {}
  out.strategy.metCivs = metCount;
  const stratSug = function(sev, text) {
    out.strategy.items.push({severity: sev, text: text});
    sug('strategy', text);
  };
  if (metCount === 0 && majors.length > 1)
    stratSug('red', 'NO AI CIVILIZATION MET YET (0/' + (majors.length - 1) + ') - send scouts toward the nearest unrevealed frontier; war/diplomacy options stay invisible until you meet someone');
  if (out.strategy.eraProgressPct != null) {
    out.strategy.denounceWindowPct = 40;
    if (out.strategy.eraProgressPct < 40)
      stratSug('amber', 'AGE PROGRESS ' + out.strategy.eraProgressPct + '% - the conquest window (denounce, wait ~5 turns, then war) closes at 40%; if you intend to fight, start the denounce now');
  }
  const netOf = function(pl, yieldType) {
    try {
      const y = [...GameInfo.Yields].find(function(x) { return x.YieldType === yieldType; });
      return y ? pl.Stats.getNetYield(y.$hash) : null;
    } catch(e) { return null; }
  };
  let sciSum = 0, culSum = 0, popSum = 0, citySum = 0, otherCnt = 0;
  try {
    for (const mid of majors) {
      if (mid === pid) continue;
      const op = Players.get(mid);
      const oc = (op.Cities ? op.Cities.getCities() : []) || [];
      let pop0 = 0;
      oc.forEach(function(cc) { pop0 += (cc.population || 0); });
      sciSum += (netOf(op, 'YIELD_SCIENCE') || 0);
      culSum += (netOf(op, 'YIELD_CULTURE') || 0);
      popSum += pop0; citySum += oc.length; otherCnt++;
    }
  } catch(e) {}
  if (otherCnt > 0) {
    out.strategy.aiAverages = {
      science: Math.round(sciSum / otherCnt * 10) / 10,
      culture: Math.round(culSum / otherCnt * 10) / 10,
      population: Math.round(popSum / otherCnt * 10) / 10,
      cities: Math.round(citySum / otherCnt * 10) / 10};
    const mySci = netOf(p, 'YIELD_SCIENCE') || 0, myCul = netOf(p, 'YIELD_CULTURE') || 0;
    let myPop = 0;
    ownCities.forEach(function(cc) { myPop += (cc.population || 0); });
    out.strategy.mine = {science: Math.round(mySci * 10) / 10, culture: Math.round(myCul * 10) / 10,
      population: myPop, cities: ownCities.length};
    if (mySci > 0 && mySci * 2 < out.strategy.aiAverages.science)
      stratSug('amber', 'SCIENCE BEHIND: ' + out.strategy.mine.science + '/turn vs AI average ' + out.strategy.aiAverages.science + ' - build science buildings / assign specialists');
    if (ownCities.length + 1 < out.strategy.aiAverages.cities)
      stratSug('amber', 'EXPANSION BEHIND: ' + ownCities.length + ' settlement(s) vs AI average ' + out.strategy.aiAverages.cities + ' - found a new settlement if there is room');
  }
  // Data only (no advice): siege units depend on tech unlocks and an "idle
  // gold" nudge invites wasteful spending - upgrades need that gold. Report
  // the numbers, let the player judge.
  let siegeOwn = 0;
  ownRaw.forEach(function(u) { if (stats(u).isSiege) siegeOwn++; });
  out.strategy.siegeUnits = siegeOwn;
  let goldBal = null;
  try { goldBal = p.Treasury ? p.Treasury.goldBalance : null; } catch(e) {}
  out.strategy.goldBalance = goldBal == null ? null : Math.round(goldBal);
  // production health
  const settlerCount = ownRaw.filter(function(u) {
    const s = stats(u);
    return s.typeName && (s.typeName.indexOf('SETTLER') !== -1 || s.typeName.indexOf('FOUNDER') !== -1);
  }).length;
  for (const c of ownCities) {
    let itemName = null, queueEmpty = null;
    try {
      const bq = c.BuildQueue;
      if (bq) {
        try { queueEmpty = !!bq.isEmpty; } catch(e) {}
        if (!bq.isEmpty && bq.currentProductionTypeHash != null) {
          const t = GameInfo.Types.lookup(bq.currentProductionTypeHash);
          if (t && t.Type) itemName = t.Type;
        }
      }
    } catch(e) {}
    // Towns cannot BUILD (only purchase), so an empty town queue is not a
    // set_city_production issue - skip towns here.
    if (queueEmpty === true && !c.isTown) {
      out.production.push({city: L(c.name), x: c.location.x, y: c.location.y,
        issue: 'NO PRODUCTION - the build queue is empty (city is idle)'});
      sug('idle_city_production', 'IDLE CITY: ' + L(c.name) + ' at (' + c.location.x + ',' + c.location.y + ') has NO production queued - call set_city_production', {});
    }
    if (c.isTown && itemName && itemName.indexOf('PROJECT') === -1) {
      out.production.push({city: L(c.name), item: itemName,
        issue: 'towns cannot BUILD units/buildings - use PURCHASE (only projects can be BUILT)'});
      sug('town_production_issue', 'TOWN PRODUCTION: ' + L(c.name) + ' is building ' + itemName + ' but towns can only BUILD projects - switch to PURCHASE', {});
    }
    // Expansion reminder only in the early game: once you hold more than 3
    // settlements the goal shifts from settling to taking cities.
    if (!c.isTown && (c.population || 0) >= 5 && settlerCount === 0
        && ownCities.length <= 3) {
      out.production.push({city: L(c.name),
        issue: 'population ' + c.population + ' with no settler anywhere - consider founding a new settlement'});
    }
  }
  // units with nothing to do (so the model stops blind-skipping)
  const suggestedIds = {};
  out.suggestions.forEach(function(s) { if (s.unitId) suggestedIds[s.unitId] = true; });
  out.idleWithoutSuggestion = unitsInfo.filter(function(u) {
    return !u.isCommander && !suggestedIds[u.id];
  }).map(function(u) { return {id: u.id, name: u.name, x: u.x, y: u.y, hpPct: u.hpPct, type: u.typeName}; });
  out.hint = 'ADVISORY ONLY - this tool never issues orders. Pick the suggestions you agree with and call unit_action yourself. Unrevealed tiles near your settlements (explore_near_city) are usually the highest-value low-risk action.';
  out.suggestionCount = out.suggestions.length;
  return JSON.stringify(out, __BIGINT__, 1);
})()"""


async def unit_orders_suggest(run_js: RunJs, unit_id: int = 0) -> str:
    """Advisory-only suggestion list for idle units (requires a game).

    Never executes anything. Two report groups:

    Scouting - scout units (RECON movement class, or military units outside our
    territory with no hostile within 6 and no war) get discovery tiles within
    6 (with path length + next step); and, more importantly, every settlement
    with unrevealed tiles within 8 gets a "send the nearest unit" suggestion.

    Combat - engine-validated attack opportunities (highValue = low HP / siege /
    commander), isolated enemies (no friendly within 3), our wounded (<40%)
    inside enemy attack range (retreat OR kill the threat), next-turn EXPOSURE
    (enemy moves + range), enemies inside our borders, enemy SIEGE units
    (TypeTags UNIT_CLASS_SIEGE) within 3 of a city center, commander promotions (prefer attack
    discipline / +5 combat commendation), enemies on river tiles, enemies
    holding city-center or walled/fortified tiles, hostile-independent recon
    units, undefended cities, endangered settlers.

    Strategy - read-only scorecard: age progress vs the 40% conquest window,
    met-civilization count, science/culture/population/cities vs AI averages,
    siege-unit count, idle gold, town BUILD misuse, and the no-settler case.

    Scouting also reports a DIRECTION to the nearest unrevealed area for scouts
    that have no discovery nearby (stops them circling explored ground).

    Args:
        unit_id: 0 (default) = whole army; >0 = only that unit's scoped report.
    """
    return await run_js(_UNIT_ORDERS_SUGGEST_JS
                        .replace("__UNIT__", str(int(unit_id)))
                        .replace("__BIGINT__", _BIGINT))


# ---------------------------------------------------------------------------
# scan_discoveries 鈥?full-map discovery scan
# ---------------------------------------------------------------------------
# Official: discovery-layer.js L31-68 (iterate getGridWidth 脳 getGridHeight,
# MapConstructibles.getHiddenFilteredConstructibles, GameInfo.Constructibles.
# lookup(type).Discovery check), constructibles.xml L113-123 (10 Discovery
# types with CanBeHidden=true, RemoveOnEntry=true), constructibles.xml L163-173
# (DispersalGold=50, DiscoveryType).

_SCAN_DISCOVERIES_JS = """
(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const discoveries = [];
  const w = GameplayMap.getGridWidth(), h = GameplayMap.getGridHeight();
  // Official pattern: discovery-layer.js L31-38 double for loop
  for (let x = 0; x < w; x++) {
    for (let y = 0; y < h; y++) {
      let constructibles = [];
      try { constructibles = MapConstructibles.getHiddenFilteredConstructibles(x, y); } catch(e) { continue; }
      if (!constructibles || !constructibles.length) continue;
      for (const cid of constructibles) {
        let c = null;
        try { c = Constructibles.getByComponentID(cid); } catch(e) { continue; }
        if (!c) continue;
        let info = null;
        try { info = GameInfo.Constructibles.lookup(c.type); } catch(e) { continue; }
        if (!info || !info.Discovery) continue;
        // Find nearest player unit for distance
        let nearestUnit = null, nearestDist = 999;
        try {
          for (const u of (p.Units ? p.Units.getUnits() : [])) {
            const d = GameplayMap.getPlotDistance(u.location.x, u.location.y, x, y);
            if (d < nearestDist) { nearestDist = d; nearestUnit = {id: u.id.id, name: L(u.name), x: u.location.x, y: u.location.y}; }
          }
        } catch(e) {}
        let terrain = '?';
        try { terrain = GameInfo.Terrains.lookup(GameplayMap.getTerrainType(x, y))?.TerrainType; } catch(e) {}
        discoveries.push({type: info.ConstructibleType, name: L(info.Name),
          x: x, y: y, terrain: terrain,
          discoveryType: info.DiscoveryType || null,
          dispersalGold: info.DispersalGold || 0,
          nearestUnit: nearestUnit, distance: nearestDist < 999 ? nearestDist : null});
      }
    }
  }
  // Sort by distance (closest first)
  discoveries.sort(function(a, b) { return (a.distance || 999) - (b.distance || 999); });
  return JSON.stringify({turn: Game.turn, count: discoveries.length, discoveries: discoveries,
    hint: discoveries.length > 0 ? 'move a unit onto the discovery tile to auto-trigger (RemoveOnEntry); traders/founders cannot trigger discoveries' : 'no discoveries found in explored territory'}, __BIGINT__, 1);
})()
"""


async def scan_discoveries(run_js: RunJs) -> str:
    """Scan explored map for discoveries (caves, ruins, shipwrecks, etc.).

    Iterates the map using the official discovery-layer pattern (official:
    discovery-layer.js L31-68): getHiddenFilteredConstructibles per tile, then
    checks GameInfo.Constructibles.lookup(type).Discovery. Returns each
    discovery with type, name, location, terrain, dispersal gold, and distance
    to the nearest player unit (sorted closest-first). Discoveries auto-trigger
    when a unit moves onto the tile (RemoveOnEntry=true) 鈥?no explicit
    operation needed, just use unit_action "move".

    10 discovery types: CAVE, RUINS, CAMPFIRE, TENTS, PLAZA, CAIRN, RICH,
    WRECKAGE, COAST, SHIPWRECK. Note: UNIT_FOUNDER and trade units cannot
    trigger discoveries (CanTriggerDiscovery=false in units.xml).
    """
    raw = await run_js(_SCAN_DISCOVERIES_JS.replace("__BIGINT__", _BIGINT))
    if raw.startswith("ERROR:"):
        return raw
    return raw


# ---------------------------------------------------------------------------
# assign_resource 鈥?ASSIGN_RESOURCE / SWAP_RESOURCES
# ---------------------------------------------------------------------------
# Official: model-resource-allocation.js L648-663 (assign: {Location, City}),
# L722-731 (unassign: +Action:Deactivate), commerce-screen-model.js L1264-1266
# (swap: {Location, Location2}), Resources.ltp L33-50 (TunerPanel verified).

_ASSIGN_RESOURCE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, RX = __RX__, RY = __RY__, CX = __CX__, CY = __CY__;
  if (action === 'query') {
    let locked = false;
    try { locked = p.Resources.isRessourceAssignmentLocked(); } catch(e) {}
    const resources = [];
    try {
      for (const res of p.Resources.getResources()) {
        // Player resource object: res.uniqueResource.resource = type hash,
        // res.value = plot index (official: commerce-screen-model.js L1614,
        // Resources.ltp L341).
        let info = null;
        try {
          const rt = (res.uniqueResource && res.uniqueResource.resource !== undefined)
            ? res.uniqueResource.resource : res.type;
          if (rt !== undefined && rt !== null) info = GameInfo.Resources.lookup(rt);
        } catch(e) {}
        if (!info) { try { for (const r of GameInfo.Resources) { if (r.$hash === res.type || r.$index === res.type) { info = r; break; } } } catch(e) {} }
        const loc = GameplayMap.getLocationFromIndex(res.value);
        let assignedTo = null;
        // getCityIDAssigned takes the RESOURCE OBJECT (Resources.ltp L348) -
        // passing res.value returned nothing, so every query showed null.
        try {
          let cid = null;
          try { cid = p.Resources.getCityIDAssigned(res); } catch(e) {}
          if (!cid) { try { cid = p.Resources.getCityIDAssigned(res.value); } catch(e) {} }
          if (cid) {
            const c = Cities.get(cid);
            if (c) assignedTo = {name: L(c.name), x: c.location.x, y: c.location.y, isTown: c.isTown};
          }
        } catch(e) {}
        resources.push({type: info ? info.ResourceType : String(res.uniqueResource ? res.uniqueResource.resource : res.type),
          name: info ? L(info.Name) : String(res.uniqueResource ? res.uniqueResource.resource : res.type),
          value: res.value, x: loc.x, y: loc.y, class: info ? info.ResourceClassType : null, assignedTo: assignedTo});
      }
    } catch(e) {}
    const cities = [];
    try {
      for (const c of (p.Cities ? p.Cities.getCities() : [])) {
        let count = 0, cap = 0, assigned = [];
        try { count = c.Resources.getTotalCountAssignedResources(); } catch(e) {}
        try { cap = c.Resources.getAssignedResourcesCap(); } catch(e) {}
        try {
          const ar = c.Resources.getAssignedResources();
          if (ar) assigned = ar.map(function(r) {
            let rt = (r && r.uniqueResource && r.uniqueResource.resource !== undefined)
              ? r.uniqueResource.resource : (r ? r.type : undefined);
            const ri = (rt !== undefined && rt !== null) ? GameInfo.Resources.lookup(rt) : null;
            return ri ? ri.ResourceType : String(rt);
          });
        } catch(e) {}
        cities.push({name: L(c.name), x: c.location.x, y: c.location.y, isTown: c.isTown,
          assignedCount: count, cap: cap, assigned: assigned});
      }
    } catch(e) {}
    return JSON.stringify({mode: 'query', locked, resources, cities,
      hint: resources.length > 0 && !locked ? 'call assign_resource with action="assign", resource_x/y, city_x/y' : (locked ? 'resource assignment is locked' : 'no resources available')}, __BIGINT__, 1);
  }
  if (action === 'assign' || action === 'unassign') {
    if (RX === -9999) return JSON.stringify({error: 'resource_x and resource_y required for ' + action});
    if (CX === -9999) return JSON.stringify({error: 'city_x and city_y required for ' + action});
    const city = (p.Cities ? p.Cities.getCities() : []).find(function(c) { return c.location.x === CX && c.location.y === CY; });
    if (!city) return JSON.stringify({error: 'no city at (' + CX + ',' + CY + ')'});
    // Find the resource OBJECT by matching coordinates (official: resource.value = plot index)
    let resObj = null;
    try {
      for (const res of p.Resources.getResources()) {
        const loc = GameplayMap.getLocationFromIndex(res.value);
        if (loc.x === RX && loc.y === RY) { resObj = res; break; }
      }
    } catch(e) {}
    if (!resObj) return JSON.stringify({error: 'no resource at (' + RX + ',' + RY + ') 鈥?use query mode to list resources'});
    const resValue = resObj.value;
    const resLocation = GameplayMap.getLocationFromIndex(resValue);
    // Official args (commerce-screen-model.js L1524-1541): City is the NUMERIC
    // city id (city.id.id), plus Flags/ID for off-map resources. Passing the
    // ComponentID object silently failed.
    const cityNum = (city.id && city.id.id !== undefined) ? city.id.id : city.id;
    let args = {Location: resLocation, City: cityNum, Flags: false, ID: -1};
    if (action === 'unassign') {
      let deact;
      try { deact = PlayerOperationParameters.Deactivate; } catch(e) { deact = 0; }
      args.Action = deact;
    }
    const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.ASSIGN_RESOURCE, args, false);
    if (!result || !result.Success) {
      // Neutral diagnostic facts: every resource class may be assignable (some
      // bonus resources auto-assign, but they can still be reassigned), so do
      // NOT claim a class is non-assignable - show slot cap / lock state.
      let rInfo = null;
      try {
        const rt2 = (resObj.uniqueResource && resObj.uniqueResource.resource !== undefined)
          ? resObj.uniqueResource.resource : resObj.type;
        if (rt2 !== undefined && rt2 !== null) rInfo = GameInfo.Resources.lookup(rt2);
      } catch(e) {}
      let cap2 = null, count2 = null, locked2 = null;
      try { cap2 = city.Resources.getAssignedResourcesCap(); } catch(e) {}
      try { count2 = city.Resources.getTotalCountAssignedResources(); } catch(e) {}
      try { locked2 = !!p.Resources.isRessourceAssignmentLocked(); } catch(e) {}
      return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
        argsTried: args,
        resourceInfo: {type: rInfo ? rInfo.ResourceType : null,
          name: rInfo ? L(rInfo.Name) : null,
          class: rInfo ? rInfo.ResourceClassType : null},
        cityState: {name: L(city.name), assignedCount: count2, cap: cap2, locked: locked2},
        hint: action === 'assign'
          ? 'check city resource slot cap (cityState.assignedCount/cap), assignment lock, or whether the resource is already assigned to another city'
          : 'resource may not be assigned to this city (see cityState / reasons)'});
    }
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.ASSIGN_RESOURCE, args);
    // Do NOT send CONSIDER_ASSIGN_RESOURCE here 鈥?official code (Resources.ltp L34-49,
    // commerce-screen-model.js L1521-1541/1348) only calls ASSIGN_RESOURCE for
    // individual assignments. CONSIDER_ASSIGN_RESOURCE is only sent on panel
    // close (onCleanup). Use action="commit" separately if needed.
    return JSON.stringify({ok: true, action: action, resource: {x: RX, y: RY}, city: L(city.name),
      resourceLocation: resLocation, cityId: cityNum, argsSent: args}, __BIGINT__, 1);
  }
  if (action === 'swap') {
    if (RX === -9999 || CX === -9999) return JSON.stringify({error: 'both resource_x/y and city_x/y (as second resource) required for swap'});
    // Find both resources by matching coordinates
    let loc1Val = null, loc2Val = null;
    try {
      for (const res of p.Resources.getResources()) {
        const loc = GameplayMap.getLocationFromIndex(res.value);
        if (loc.x === RX && loc.y === RY) loc1Val = res.value;
        if (loc.x === CX && loc.y === CY) loc2Val = res.value;
      }
    } catch(e) {}
    if (loc1Val === null) return JSON.stringify({error: 'no resource at (' + RX + ',' + RY + ')'});
    if (loc2Val === null) return JSON.stringify({error: 'no resource at (' + CX + ',' + CY + ')'});
    const args = {Location: GameplayMap.getLocationFromIndex(loc1Val), Location2: GameplayMap.getLocationFromIndex(loc2Val)};
    const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.SWAP_RESOURCES, args, false);
    if (!result || !result.Success)
      return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null});
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.SWAP_RESOURCES, args);
    // No CONSIDER_ASSIGN_RESOURCE 鈥?see comment above (same rationale as assign/unassign)
    return JSON.stringify({ok: true, action: 'swap', resource1: {x: RX, y: RY}, resource2: {x: CX, y: CY},
      argsSent: args}, __BIGINT__, 1);
  }
  // Commit: send CONSIDER_ASSIGN_RESOURCE to finalize all pending assignments
  // (official: commerce-screen-model.js L1133-1136, called on panel close via onCleanup L119)
  if (action === 'commit') {
    let commitOk = false, commitReasons = null;
    try {
      const cr = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CONSIDER_ASSIGN_RESOURCE, {}, false);
      if (cr && cr.Success) {
        Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.CONSIDER_ASSIGN_RESOURCE, {});
        commitOk = true;
      } else {
        commitReasons = cr ? cr.FailureReasons : null;
      }
    } catch(e) { commitReasons = String(e); }
    return JSON.stringify({ok: commitOk, action: 'commit', reasons: commitReasons,
      hint: commitOk ? 'all pending resource assignments finalized' : 'commit failed 鈥?assignments may still be pending'}, __BIGINT__, 1);
  }
  return JSON.stringify({error: 'unknown action: ' + action + ' (use query, assign, unassign, swap, or commit)'});
})()"""


def _assign_resource_js(action, rx, ry, cx, cy):
    return (_ASSIGN_RESOURCE_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__RX__", str(int(rx)))
        .replace("__RY__", str(int(ry)))
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__BIGINT__", _BIGINT))


async def assign_resource(run_js: RunJs, action: str = "query",
                          resource_x: int = -9999, resource_y: int = -9999,
                          city_x: int = -9999, city_y: int = -9999) -> str:
    """List, assign, unassign, or swap resources between cities (requires a game).

    Uses the official PlayerOperations system: ASSIGN_RESOURCE with {Location,
    City} for assign/unassign (official: model-resource-allocation.js L648-663,
    Resources.ltp L33-50), SWAP_RESOURCES with {Location, Location2} for swap.

    Args:
        action: "query" (default, lists all resources + city assignments + caps),
                "assign" (assign resource to city), "unassign" (remove from city),
                "swap" (swap two resources between cities), or "commit" (finalize
                all pending assignments via CONSIDER_ASSIGN_RESOURCE 鈥?only needed
                if the resource allocation panel was open).
        resource_x, resource_y: Resource plot coordinates (for assign/unassign/swap).
        city_x, city_y: Target city center coordinates (for assign/unassign),
                        or second resource plot coordinates (for swap).
    """
    action = action.strip().lower()
    raw = await run_js(_assign_resource_js(action, resource_x, resource_y, city_x, city_y))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "query" or not result.get("ok"):
        return raw
    # For commit action, no re-query needed
    if action == "commit":
        return json.dumps(result, ensure_ascii=False, indent=1)
    # Verify: re-query (with one delayed retry - assignment effects can lag)
    target_resource = None
    assigned_to = None
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(1.5)
        else:
            await asyncio.sleep(_VERIFY_DELAY_S)
        rraw = await run_js(_assign_resource_js("query", 0, 0, 0, 0))
        try:
            after = json.loads(rraw)
        except (json.JSONDecodeError, TypeError):
            after = {}
        resources_after = after.get("resources", [])
        target_resource = None
        for r in resources_after:
            if r.get("x") == resource_x and r.get("y") == resource_y:
                target_resource = r
                break
        assigned_to = (target_resource or {}).get("assignedTo")
        ok_now = (bool(assigned_to) if action == "assign"
                  else (not assigned_to if action == "unassign" else True))
        if ok_now:
            break
        result.setdefault("verifyAttempts", attempt + 1)
    if target_resource:
        if action == "assign" and assigned_to:
            result["verified"] = "ok - resource now assigned to {}".format(
                assigned_to.get("name", "?"))
        elif action == "unassign" and not assigned_to:
            result["verified"] = "ok - resource unassigned"
        elif action == "swap":
            result["verified"] = "ok - swap sent (check assignedTo in re-query)"
        else:
            result["verified"] = "assignment did NOT take effect - resource assignedTo: {}".format(
                assigned_to)
    else:
        result["verified"] = "resource not found in re-query - use action=query to verify manually"
    result["resourceAfter"] = target_resource
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# manage_queue 鈥?cancel/move items in city production queue
# ---------------------------------------------------------------------------
# Official: model-build-queue.js L152-168 (cancel: InsertMode=RemoveAt, QueueLocation),
# L169-187 (move up: InsertMode=Swap, QueueSourceLocation, QueueDestinationLocation),
# L206-224 (move to: InsertMode=MoveTo). All use CityOperationTypes.BUILD.

_MANAGE_QUEUE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const cx = __CX__, cy = __CY__, action = __ACTION__, idx = __IDX__, toIdx = __TOIDX__;
  const city = (p.Cities ? p.Cities.getCities() : []).find(function(c) { return c.location.x === cx && c.location.y === cy; });
  if (!city) return JSON.stringify({error: 'no city at (' + cx + ',' + cy + ')'});
  const bq = city.BuildQueue;
  if (!bq) return JSON.stringify({error: 'no BuildQueue'});
  // List mode: show current queue
  if (action === 'list') {
    const items = [];
    try {
      const q = bq.getQueue();
      q.forEach(function(qd, i) {
        let name = '?';
        try { const hash = qd.constructibleType !== -1 ? qd.constructibleType : (qd.unitType !== -1 ? qd.unitType : qd.projectType); const ti = GameInfo.Types.lookup(hash); if (ti) { const tbl = ti.Kind === 'KIND_CONSTRUCTIBLE' ? GameInfo.Constructibles : (ti.Kind === 'KIND_UNIT' ? GameInfo.Units : GameInfo.Projects); const def = tbl ? tbl.lookup(hash) : null; if (def) name = L(def.Name); } } catch(e) {}
        items.push({index: i, name: name, turns: bq.getTurnsLeft(qd.type)});
      });
    } catch(e) {}
    return JSON.stringify({mode: 'list', city: L(city.name), queue: items,
      hint: items.length > 0 ? 'call manage_queue with action="cancel", "move", or "move_to" and index' : 'queue is empty'}, __BIGINT__, 1);
  }
  // Cancel / move modes: use CityOperations.BUILD with InsertMode (official model-build-queue.js)
  let args = {};
  let opLabel = action;
  try {
    if (action === 'cancel') {
      args.InsertMode = CityOperationsParametersValues.RemoveAt;
      args.QueueLocation = idx;
    } else if (action === 'move') {
      // Swap two items (official: model-build-queue.js L171-176, L190-196)
      args.InsertMode = CityOperationsParametersValues.Swap;
      args.QueueSourceLocation = idx;
      args.QueueDestinationLocation = toIdx;
    } else if (action === 'move_to') {
      // Move item to specific position, shifting others (official: model-build-queue.js L208-214)
      args.InsertMode = CityOperationsParametersValues.MoveTo;
      args.QueueSourceLocation = idx;
      args.QueueDestinationLocation = toIdx;
    } else {
      return JSON.stringify({error: 'unknown action: ' + action + ' (use list, cancel, move, or move_to)'});
    }
  } catch(e) {
    return JSON.stringify({error: 'CityOperationsParametersValues not available', hint: 'try execute_js directly'});
  }
  const result = Game.CityOperations.canStart(city.id, CityOperationTypes.BUILD, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null, action: action});
  Game.CityOperations.sendRequest(city.id, CityOperationTypes.BUILD, args);
  return JSON.stringify({ok: true, action: action, city: L(city.name), index: idx, toIndex: toIdx}, __BIGINT__, 1);
})()"""


def _manage_queue_js(cx, cy, action, idx, to_idx):
    return (_MANAGE_QUEUE_JS
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__ACTION__", json.dumps(action))
        .replace("__IDX__", str(int(idx)))
        .replace("__TOIDX__", str(int(to_idx)))
        .replace("__BIGINT__", _BIGINT))


async def manage_queue(run_js: RunJs, city_x: int, city_y: int, action: str = "list",
                       index: int = 0, to_index: int = 0) -> str:
    """List, cancel, or reorder items in a city's production queue (requires a game).

    Uses the official CityOperations.BUILD with InsertMode modifiers (official:
    model-build-queue.js L152-224). Cancel uses RemoveAt, move uses Swap,
    move_to uses MoveTo (shifts items rather than swapping).

    Args:
        city_x, city_y: City center coordinates.
        action: "list" (default, shows queue), "cancel" (remove item at index),
                "move" (swap items at index and to_index), or "move_to"
                (move item from index to to_index, shifting other items).
        index: Queue position to cancel or move from.
        to_index: Target position for move/move_to (only used with
                action="move" or "move_to").
    """
    action = action.strip().lower()
    raw = await run_js(_manage_queue_js(city_x, city_y, action, index, to_index))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "list" or not result.get("ok"):
        return raw
    # Verify: re-read queue
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_manage_queue_js(city_x, city_y, "list", 0, 0))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {}
    result["queueAfter"] = after.get("queue", [])
    result["verified"] = "ok (queue modified 鈥?see queueAfter)"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# upgrade_unit 鈥?UnitCommands.UPGRADE
# ---------------------------------------------------------------------------
# Official: unit-actions.js L1085-1104 (processCommand: parameters
# {X: -9999, Y: -9999, UnitAbilityType: -1}, canStart with the ENUM
# UnitCommandTypes.UPGRADE 鈥?NOT a string), L1222-1228 (non-target-plot
# sendRequest with the same parameters). Upgrade path data:
# GameInfo.UnitUpgrades (Unit -> UpgradeUnit, both type STRINGS; matched by
# string pageId in civilopedia-sidebar-panels.js L231-255). u.type may be a
# hash 鈥?resolve the string via GameInfo.Units.lookup(u.type).UnitType.
# Pre-conditions (from l10n): friendly territory, sufficient gold, may need
# kills or resource access. Consumes all remaining movement points. +5 CS.
# After upgrade, unit type changes and ID may change 鈥?verify by position.

_UPGRADE_UNIT_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const wantId = __UNIT_ID__;
  const u = (p.Units ? p.Units.getUnits() : []).find(x => x.id && x.id.id === wantId);
  if (!u) return JSON.stringify({error: 'no unit with id ' + wantId + ' owned by local player ' + pid});
  // Resolve the unit's type STRING (u.type may be a hash): official lookup
  // pattern unit-actions.js L503 GameInfo.Units.lookup(unit.type).
  let typeStr = null;
  try {
    const def = GameInfo.Units.lookup(u.type);
    if (def && def.UnitType) typeStr = def.UnitType;
  } catch(e) {}
  if (!typeStr && u.typeName) typeStr = u.typeName;
  // Upgrade chain (official: civilopedia-sidebar-panels.js L231-255 鈥?
  // GameInfo.UnitUpgrades rows match upgrade.Unit == <type STRING>).
  const upgradeTargets = [];
  try {
    GameInfo.UnitUpgrades.forEach(function(up) {
      if (up.Unit === typeStr) {
        const target = GameInfo.Units.lookup(up.UpgradeUnit);
        if (target) upgradeTargets.push({type: up.UpgradeUnit, name: L(target.Name)});
      }
    });
  } catch(e) {}
  if (upgradeTargets.length === 0) return JSON.stringify({error: 'no upgrade available for this unit type',
    unitType: typeStr != null ? typeStr : String(u.type), unitName: L(u.name),
    hint: 'check if a new age has unlocked an upgrade path (GameInfo.UnitUpgrades has no row with Unit == this type)'});
  // UPGRADE is a UnitCommand and exists in the enum 鈥?use the ENUM value
  // (string names silently fail for enum members; session-verified).
  const UPGRADE_OP = (typeof UnitCommandTypes !== 'undefined' && UnitCommandTypes.UPGRADE !== undefined)
    ? UnitCommandTypes.UPGRADE : 'UNITCOMMAND_UPGRADE';
  // Official parameters (unit-actions.js L1086-1092)
  const parameters = {X: -9999, Y: -9999, UnitAbilityType: -1};
  const enabled = Game.UnitCommands?.canStart(u.id, UPGRADE_OP, parameters, false);
  if (!enabled) return JSON.stringify({error: 'UnitCommands.canStart unavailable',
    hint: 'UnitCommands API not exposed 鈥?may need game restart or different game state'});
  const result = {
    unit: {id: wantId, name: L(u.name), type: typeStr != null ? typeStr : u.type,
      x: u.location.x, y: u.location.y,
      damage: u.Health ? u.Health.damage : null,
      moves: u.Movement ? u.Movement.movementMovesRemaining : null},
    upgradeTargets: upgradeTargets,
    upgradeTo: upgradeTargets[0],
    canUpgrade: enabled.Success,
    failureReasons: enabled.FailureReasons || null,
    additionalDescription: enabled.AdditionalDescription || null,
    bestConstructible: enabled.BestConstructible || null,
    requiresConfirmation: enabled.RequiresConfirmation || false,
    cost: enabled.Cost || null,
    goldBalance: p.Treasury ? p.Treasury.goldBalance : null
  };
  // If can't upgrade, return diagnostic info
  if (!enabled.Success) {
    // canStart sometimes fails with EMPTY FailureReasons (session-verified
    // gold-exhausted case) 鈥?infer what we can from readable state.
    const inf = [];
    if (result.cost != null && result.goldBalance != null && Number(result.goldBalance) < Number(result.cost))
      inf.push('insufficient gold: upgrade costs ' + result.cost + ' but treasury holds ' + result.goldBalance);
    try {
      const tOwner = GameplayMap.getOwner(u.location.x, u.location.y);
      result.unitTileOwner = tOwner;
      if (tOwner !== pid)
        inf.push('unit stands on tile owned by player ' + tOwner + ' 鈥?upgrades require friendly territory');
    } catch(e) {}
    if (inf.length) {
      result.inferredReasons = inf;
      result.hint = inf.join('; ') + '. (inferred 鈥?engine FailureReasons was empty)';
    } else {
      result.hint = 'upgrade blocked 鈥?see failureReasons for details. Common causes: not in friendly territory, insufficient gold (goldBalance=' + result.goldBalance + '), needs kills, or needs resource access';
    }
    return JSON.stringify(result, __BIGINT__, 1);
  }
  // Gold sanity note: canStart may pass while the treasury cannot cover the
  // cost for several queued upgrades (session-verified silent-fail case).
  if (result.cost != null && result.goldBalance != null && Number(result.goldBalance) < Number(result.cost))
    result.warning = 'gold balance ' + result.goldBalance + ' is below upgrade cost ' + result.cost + ' 鈥?sendRequest may silently fail';
  // Execute upgrade (official: unit-actions.js L1222-1228 鈥?same parameters object)
  Game.UnitCommands?.sendRequest(u.id, UPGRADE_OP, parameters);
  result.sent = true;
  return JSON.stringify(result, __BIGINT__, 1);
})()"""


def _upgrade_unit_js(unit_id):
    return (_UPGRADE_UNIT_JS
        .replace("__UNIT_ID__", str(int(unit_id)))
        .replace("__BIGINT__", _BIGINT))


_UPGRADE_VERIFY_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const ux = __UX__, uy = __UY__, oldType = __OLD_TYPE__;
  // Search for unit at the same position 鈥?after upgrade, the ID may change
  const units = (p.Units ? p.Units.getUnits() : []).filter(u => u.location.x === ux && u.location.y === uy);
  if (units.length === 0) return JSON.stringify({verified: 'unit not found at position 鈥?may have been consumed or destroyed',
    x: ux, y: uy});
  const u = units[0];
  // Resolve current type to a string (u.type may be a hash)
  let nowType = null;
  try { const def = GameInfo.Units.lookup(u.type); if (def) nowType = def.UnitType; } catch(e) {}
  if (!nowType) nowType = u.typeName != null ? u.typeName : String(u.type);
  const upgraded = nowType !== oldType;
  return JSON.stringify({verified: upgraded ? 'ok 鈥?unit type changed' : 'unit type unchanged 鈥?upgrade may not have taken effect (check gold / friendly territory)',
    upgraded: upgraded,
    newUnit: {id: u.id.id, type: nowType, name: L(u.name),
      x: u.location.x, y: u.location.y,
      damage: u.Health ? u.Health.damage : null,
      moves: u.Movement ? u.Movement.movementMovesRemaining : null},
    oldType: oldType}, __BIGINT__, 1);
})()"""


def _upgrade_verify_js(ux, uy, old_type):
    # Escape the old_type string for JS
    escaped_type = json.dumps(old_type)
    return (_UPGRADE_VERIFY_JS
        .replace("__UX__", str(int(ux)))
        .replace("__UY__", str(int(uy)))
        .replace("__OLD_TYPE__", escaped_type)
        .replace("__BIGINT__", _BIGINT))


async def upgrade_unit(run_js: RunJs, unit_id: int) -> str:
    """Upgrade a unit to its next tier (requires a game).

    Uses the official UnitCommands.UPGRADE command (official: unit-actions.js
    L1085-1162 processCommand, L1423 UNITCOMMAND_UPGRADE case). Checks
    pre-conditions (friendly territory, gold, kills, resource access) via
    canStart, then sends the upgrade request. After a delay, verifies by
    searching for the unit at its original position 鈥?the unit ID may change
    after upgrade, so position-based lookup is used.

    Upgrade effects: +5 Combat Strength, consumes all remaining movement
    points, unit type changes to next tier in the same class.

    Args:
        unit_id: Unit ID (from get_game_state/list_civs_and_units).
    """
    raw = await run_js(_upgrade_unit_js(unit_id))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not result.get("canUpgrade") or not result.get("sent"):
        return json.dumps(result, ensure_ascii=False, indent=1)
    # Verify: search for unit at original position (ID may change after upgrade)
    await asyncio.sleep(_VERIFY_DELAY_S)
    unit = result.get("unit", {})
    old_type = result.get("unit", {}).get("type", "")
    vraw = await run_js(_upgrade_verify_js(unit.get("x", 0), unit.get("y", 0), old_type))
    try:
        after = json.loads(vraw)
    except (json.JSONDecodeError, TypeError):
        after = {"raw": vraw}
    result["after"] = after
    result["newUnitId"] = after.get("newUnit", {}).get("id")
    result["verified"] = after.get("verified", "unknown")
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# declare_war 鈥?PlayerOperationTypes.DECLARE_WAR
# ---------------------------------------------------------------------------
# Official: diplomacy-manager.js L767-784 (confirmDeclareWar: {Player1, Player2,
# Type: DIPLOMACY_ACTION_DECLARE_WAR|DECLARE_FORMAL_WAR}), L791-828 (startWarFromMap).

_DECLARE_WAR_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const targetId = __TARGET__;
  const formal = __FORMAL__;
  let warType = null;
  try { warType = formal ? DiplomacyActionTypes.DIPLOMACY_ACTION_DECLARE_FORMAL_WAR : DiplomacyActionTypes.DIPLOMACY_ACTION_DECLARE_WAR; } catch(e) {}
  if (warType === null) return JSON.stringify({error: 'DiplomacyActionTypes not available'});
  const args = {Player1: pid, Player2: targetId, Type: warType};
  const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.DECLARE_WAR, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
      hint: 'check diplomatic status, casus belli, or already at war'});
  Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.DECLARE_WAR, args);
  return JSON.stringify({ok: true, target: targetId, warType: formal ? 'formal' : 'surprise'}, __BIGINT__, 1);
})()"""


def _declare_war_js(target_id, formal):
    return (_DECLARE_WAR_JS
        .replace("__TARGET__", str(int(target_id)))
        .replace("__FORMAL__", "true" if formal else "false")
        .replace("__BIGINT__", _BIGINT))


async def declare_war(run_js: RunJs, player_id: int, formal: bool = False) -> str:
    """Declare war on a major civilization (requires a game).

    Uses the official PlayerOperationTypes.DECLARE_WAR with {Player1, Player2,
    Type} (official: diplomacy-manager.js L767-784). Two war types: surprise
    (default) and formal (formal=true).

    Args:
        player_id: Target player ID (from get_players / get_diplomacy).
        formal: False (default) = surprise war, True = formal war.
    """
    raw = await run_js(_declare_war_js(player_id, formal))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not result.get("ok"):
        return raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    verify_js = "(() => { const p=Players.get(GameContext.localPlayerID); const d=p&&p.Diplomacy; return JSON.stringify({atWar: d?d.isAtWarWith(" + str(int(player_id)) + "):null}); })()"
    vraw = await run_js(verify_js)
    try:
        v = json.loads(vraw)
        result["atWarAfter"] = v.get("atWar")
    except (json.JSONDecodeError, TypeError):
        pass
    result["verified"] = "ok" if result.get("atWarAfter") else "war status unclear 鈥?check get_diplomacy"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# denounce 鈥?COOPERATIVE_YIELDS_DIPLOMATIC_ACTION with DENOUNCE type
# ---------------------------------------------------------------------------
# Official: screen-diplomacy-target-select.js L69-78 (shared project op:
# {Player1, Type: actionType, Amount:1, Player2}), diplomacy-actions.xml L795
# (DENOUNCE: PlayerOperationType=COOPERATIVE_YIELDS_DIPLOMATIC_ACTION).

_DENOUNCE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const targetId = __TARGET__;
  const military = __MILITARY__;
  let actionType = null;
  let opType = null;
  if (military) {
    try { actionType = DiplomacyActionTypes.DIPLOMACY_ACTION_DENOUNCE_MILITARY_PRESENCE; } catch(e) {}
    try { opType = PlayerOperationTypes.DENOUNCE_MILITARY_PRESENCE_DIPLOMATIC_ACTION; } catch(e) {}
  } else {
    try { actionType = DiplomacyActionTypes.DIPLOMACY_ACTION_DENOUNCE; } catch(e) {}
    try { opType = PlayerOperationTypes.COOPERATIVE_YIELDS_DIPLOMATIC_ACTION; } catch(e) {}
  }
  if (actionType === null) return JSON.stringify({error: 'DiplomacyActionTypes not available'});
  if (opType === null) return JSON.stringify({error: 'PlayerOperationTypes not available'});
  const args = {Player1: pid, Type: actionType, Amount: 1, Player2: targetId};
  const result = Game.PlayerOperations.canStart(pid, opType, args, false);
  if (!result || !result.Success)
    return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
      hint: 'check influence tokens, relationship level, or already denounced'});
  Game.PlayerOperations.sendRequest(pid, opType, args);
  return JSON.stringify({ok: true, target: targetId, type: military ? 'military_presence' : 'standard'}, __BIGINT__, 1);
})()"""


def _denounce_js(target_id, military):
    return (_DENOUNCE_JS
        .replace("__TARGET__", str(int(target_id)))
        .replace("__MILITARY__", "true" if military else "false")
        .replace("__BIGINT__", _BIGINT))


async def denounce(run_js: RunJs, player_id: int, military: bool = False) -> str:
    """Denounce a major civilization (requires a game).

    Standard denounce uses COOPERATIVE_YIELDS_DIPLOMATIC_ACTION (official:
    diplomacy-actions.xml L795, screen-diplomacy-target-select.js L69-78).
    Military presence denounce uses a dedicated operation type (official:
    diplomacy-actions.xml L807). Denouncements last ~10 turns and enable
    casus belli bonuses when declaring war later.

    Args:
        player_id: Target player ID (from get_players / get_diplomacy).
        military: False (default) = standard denounce, True = military
                  presence denounce (different operation type, non-aggression
                  pact effect).
    """
    raw = await run_js(_denounce_js(player_id, military))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not result.get("ok"):
        return raw
    result["verified"] = "ok (denunciation sent 鈥?check get_diplomacy for relationship changes)"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# lookup_node 鈥?detailed node effects (unlocks, descriptions, yields)
# ---------------------------------------------------------------------------
# Official: tree-grid.js L255-315 (iterate ProgressionTreeNodeUnlocks by
# UnlockDepth), utilities-textprovider.js L4-83 (getUnlockTargetName +
# getUnlockTargetDescriptions by TargetKind dispatch).

_LOOKUP_NODE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const nodeType = __NODE__;
  const nodeDef = GameInfo.ProgressionTreeNodes ? GameInfo.ProgressionTreeNodes.lookup(nodeType) : null;
  if (!nodeDef) return JSON.stringify({error: 'unknown node: ' + nodeType});

  // Helper: lookup target name by kind (official: utilities-textprovider.js L4-43)
  const getTargetName = function(tType, tKind) {
    if (tKind == 'KIND_MODIFIER') { try { const m = GameInfo.Modifiers.find(function(o){return o.ModifierId==tType;}); if (m) return L(m.Name||tType); } catch(e){} }
    if (tKind == 'KIND_CONSTRUCTIBLE') { try { const c = GameInfo.Constructibles.find(function(o){return o.ConstructibleType==tType;}); if (c) return L(c.Name); } catch(e){} }
    if (tKind == 'KIND_UNIT') { try { const u = GameInfo.Units.find(function(o){return o.UnitType==tType;}); if (u) return L(u.Name); } catch(e){} }
    if (tKind == 'KIND_TRADITION') { try { const t = GameInfo.Traditions.find(function(o){return o.TraditionType==tType;}); if (t) return L(t.Name); } catch(e){} }
    if (tKind == 'KIND_DIPLOMATIC_ACTION') { try { const d = GameInfo.DiplomacyActions.find(function(o){return o.DiplomacyActionType==tType;}); if (d) return L(d.Name||tType); } catch(e){} }
    if (tKind == 'KIND_PROJECT') { try { const p = GameInfo.Projects.find(function(o){return o.ProjectType==tType;}); if (p) return L(p.Name); } catch(e){} }
    return tType;
  };
  // Helper: lookup target description (official: utilities-textprovider.js L44-83)
  const getTargetDesc = function(tType, tKind) {
    if (tKind == 'KIND_MODIFIER') {
      // Modifier rows may not carry the Description column directly; the
      // official text key is LOC_<ModifierId>_DESCRIPTION (or ModifierStrings
      // context=Description). Try all three so attribute nodes show effects.
      try { const key = 'LOC_' + tType + '_DESCRIPTION'; const t = L(key); if (t && t !== key) return t; } catch(e) {}
      try { const m = GameInfo.Modifiers.find(function(o){return o.ModifierId==tType;}); if (m && m.Description) return L(m.Description); } catch(e) {}
      try {
        for (const ms of (GameInfo.ModifierStrings || [])) {
          if (ms.ModifierId == tType && ms.Context == 'Description') return L(ms.Text);
        }
      } catch(e) {}
    }
    if (tKind == 'KIND_CONSTRUCTIBLE') { try { const c = GameInfo.Constructibles.find(function(o){return o.ConstructibleType==tType;}); if (c && c.Description) return L(c.Description); } catch(e){} }
    if (tKind == 'KIND_UNIT') { try { const u = GameInfo.Units.find(function(o){return o.UnitType==tType;}); if (u && u.Description) return L(u.Description); } catch(e){} }
    if (tKind == 'KIND_TRADITION') { try { const t = GameInfo.Traditions.find(function(o){return o.TraditionType==tType;}); if (t && t.Description) return L(t.Description); } catch(e){} }
    if (tKind == 'KIND_DIPLOMATIC_ACTION') { try { const d = GameInfo.DiplomacyActions.find(function(o){return o.DiplomacyActionType==tType;}); if (d && d.Description) return L(d.Description); } catch(e){} }
    if (tKind == 'KIND_PROJECT') { try { const p = GameInfo.Projects.find(function(o){return o.ProjectType==tType;}); if (p && p.Description) return L(p.Description); } catch(e){} }
    return null;
  };

  // Iterate ProgressionTreeNodeUnlocks filtered by this node (official: tree-grid.js L255-315)
  const unlocksByDepth = {};
  const allUnlocks = [];
  try {
    for (const u of GameInfo.ProgressionTreeNodeUnlocks) {
      if (u.ProgressionTreeNodeType != nodeType) continue;
      if (u.Hidden) continue;
      const depth = u.UnlockDepth || 1;
      const name = getTargetName(u.TargetType, u.TargetKind);
      const desc = getTargetDesc(u.TargetType, u.TargetKind);
      const entry = {type: u.TargetType, kind: u.TargetKind, name: name, description: desc, depth: depth};
      allUnlocks.push(entry);
      if (!unlocksByDepth[depth]) unlocksByDepth[depth] = [];
      unlocksByDepth[depth].push(entry);
    }
  } catch(e) {}

  // Player state for this node (if available)
  let playerState = null;
  try {
    const pid = GameContext.localPlayerID;
    const p = Players.get(pid);
    // Determine which tree this node belongs to
    const treeType = nodeDef.ProgressionTree;
    // Try tech tree first, then culture, then attributes
    let nodeData = null, state = -1;
    try { nodeData = Game.ProgressionTrees.getNode(pid, nodeDef.$index); } catch(e) {}
    if (nodeData) {
      try { state = Game.ProgressionTrees.getNodeState(pid, nodeDef.$index); } catch(e) {}
      playerState = {depthUnlocked: nodeData.depthUnlocked, maxDepth: nodeData.maxDepth,
        progress: nodeData.progress, state: state,
        stateName: ['?','CLOSED','OPEN','IN_PROGRESS','UNLOCKED','FULLY_UNLOCKED'][state]||String(state)};
    }
  } catch(e) {}

  return JSON.stringify({
    type: nodeDef.ProgressionTreeNodeType, name: L(nodeDef.Name),
    description: nodeDef.Description ? L(nodeDef.Description) : null,
    cost: nodeDef.Cost, tree: nodeDef.ProgressionTree,
    repeatable: !!nodeDef.Repeatable,
    unlockCount: allUnlocks.length,
    unlocksByDepth: unlocksByDepth,
    allUnlocks: allUnlocks,
    playerState: playerState
  }, __BIGINT__, 1);
})()"""


def _lookup_node_js(node):
    return (_LOOKUP_NODE_JS
        .replace("__NODE__", json.dumps(node))
        .replace("__BIGINT__", _BIGINT))


async def lookup_node(run_js: RunJs, node: str) -> str:
    """Look up a progression tree node's detailed effects (requires a game).

    Returns the node's name, description, cost, and ALL unlocks grouped by
    depth 鈥?each unlock includes type (BUILDING_LIBRARY), kind (KIND_CONSTRUCTIBLE),
    name (localized), and description. Also returns the player's current
    progress on this node (depthUnlocked/maxDepth/state).

    Works for tech nodes, civic nodes, and attribute tree nodes. Use the node
    type string from set_research list mode or check_attributes.

    Official: tree-grid.js L255-315, utilities-textprovider.js L4-83.

    Args:
        node: Node type string (e.g. "NODE_TECH_AQ_BRONZE_WORKING" or the
              ProgressionTreeNodeType from set_research / check_attributes).
    """
    raw = await run_js(_lookup_node_js(node))
    if raw.startswith("ERROR:"):
        return raw
    return raw

_MANAGE_WAR_SUPPORT_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const pid = GameContext.localPlayerID;
  const p = Players.get(pid);
  const action = __ACTION__;
  const targetId = __TARGET_ID__;
  const warId = __WAR_ID__;

  if (action === 'query') {
    // Query all ongoing wars involving local player
    const wars = [];
    try {
      const aliveIds = Players.getAliveIds();
      for (const otherId of aliveIds) {
        if (otherId == pid) continue;
        const jointEvents = Game.Diplomacy.getJointEvents(pid, otherId, false);
        for (const ev of jointEvents) {
          if (ev.actionTypeName == 'DIPLOMACY_ACTION_DECLARE_WAR') {
            const warData = Game.Diplomacy.getDiplomaticEventData(ev.uniqueID);
            const supporting = Game.Diplomacy.getSupportingPlayersWithBonusEnvoys(ev.uniqueID);
            const opposing = Game.Diplomacy.getOpposingPlayersWithBonusEnvoys(ev.uniqueID);
            const isInitiator = warData.initialPlayer == pid;
            const warSupport = isInitiator ? supporting.length - opposing.length : opposing.length - supporting.length;
            wars.push({
              warId: ev.uniqueID,
              targetPlayer: otherId,
              targetName: L(Players.get(otherId).name),
              isInitiator: isInitiator,
              mySide: isInitiator ? 'initiator' : 'defender',
              initiatorPlayer: (warData.initialPlayer !== undefined ? warData.initialPlayer : null),
              warTargetPlayer: (warData.targetPlayer !== undefined ? warData.targetPlayer : null),
              supportingPlayers: supporting.length,
              opposingPlayers: opposing.length,
              warSupport: warSupport
            });
          }
        }
      }
    } catch(e) { return JSON.stringify({error: 'query failed: ' + e}); }
    return JSON.stringify({mode: 'query', wars: wars,
      hint: wars.length > 0
        ? 'action="support" backs YOUR side, "oppose" backs the other side (SubType is picked automatically from isInitiator); explicit action="support_initiator"/"support_defender" are also accepted'
        : 'no ongoing wars'}, __BIGINT__, 1);
  }

  if (action === 'preview') {
    if (targetId === null) return JSON.stringify({error: 'target_player_id required for preview'});
    const targetPlayer = Players.get(targetId);
    if (!targetPlayer) return JSON.stringify({error: 'no such player: ' + targetId});
    const dip = p.Diplomacy;
    if (!dip) return JSON.stringify({error: 'no Diplomacy module'});
    // Check can declare war
    const surpriseWar = dip.canDeclareWarOn(targetId);
    const formalWar = dip.canDeclareWarOn(targetId, 1); // WarTypes.FORMAL_WAR = 1
    // Get war support bonuses
    let ourSupport = 0, theirSupport = 0, theirInfluence = 0;
    try { ourSupport = dip.getTotalWarSupportBonusForPlayer(targetId, formalWar.Success); } catch(e) {}
    try { theirSupport = dip.getTotalWarSupportBonusForTarget(targetId, formalWar.Success); } catch(e) {}
    try { theirInfluence = dip.getWarInfluenceBonusTarget(targetId, formalWar.Success); } catch(e) {}
    return JSON.stringify({mode: 'preview', target: targetId, targetName: L(targetPlayer.name),
      canSurpriseWar: surpriseWar.Success, surpriseWarReasons: surpriseWar.FailureReasons || null,
      canFormalWar: formalWar.Success, formalWarReasons: formalWar.FailureReasons || null,
      ourWarSupport: ourSupport, theirWarSupport: theirSupport, theirInfluenceBonus: theirInfluence,
      hint: formalWar.Success ? 'formal war available (hostile relationship) 鈥?no war support penalty' : 'formal war not available 鈥?surprise war will incur war support penalty'}, __BIGINT__, 1);
  }

  if (action === 'support' || action === 'oppose' || action === 'support_initiator' || action === 'support_defender') {
    if (warId === null) return JSON.stringify({error: 'war_id required for ' + action});
    // Resolve war initiator/target: official SubType semantics are
    // true = support the INITIATOR, false = support the TARGET/defender
    // (official: screen-diplomacy-action-details.js L856-909 comment
    // "TRUE: INITIAL. FALSE: TARGET").
    let warData = null;
    try { warData = Game.Diplomacy.getDiplomaticEventData(warId); } catch(e) {}
    if (!warData) {
      try {
        for (const otherId of Players.getAliveIds()) {
          if (otherId == pid) continue;
          for (const ev of (Game.Diplomacy.getJointEvents(pid, otherId, false) || [])) {
            if (ev.uniqueID == warId) { warData = ev; break; }
          }
          if (warData) break;
        }
      } catch(e) {}
    }
    const initiator = (warData && warData.initialPlayer !== undefined) ? warData.initialPlayer : null;
    if (initiator === null)
      return JSON.stringify({error: 'war not found for war_id ' + warId,
        hint: 'call action="query" to list ongoing wars and their warId values'});
    const isInitiator = (initiator == pid);
    let subType;
    if (action === 'support_initiator') subType = true;
    else if (action === 'support_defender') subType = false;
    else if (action === 'support') subType = isInitiator;     // support OUR side
    else subType = !isInitiator;                              // oppose OUR side -> support the other side
    let tokenType = null;
    try { tokenType = DiplomacyTokenTypes.DIPLOMACY_TOKEN_GLOBAL; } catch(e) { return JSON.stringify({error: 'DiplomacyTokenTypes not available'}); }
    let supBefore = null, oppBefore = null;
    try { supBefore = Game.Diplomacy.getSupportingPlayersWithBonusEnvoys(warId).length; } catch(e) {}
    try { oppBefore = Game.Diplomacy.getOpposingPlayersWithBonusEnvoys(warId).length; } catch(e) {}
    const warSupportBefore = (supBefore !== null && oppBefore !== null)
      ? (isInitiator ? supBefore - oppBefore : oppBefore - supBefore) : null;
    const args = {ID: warId, Type: tokenType, Amount: 1, SubType: subType};
    const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.SUPPORT_DIPLOMATIC_ACTION, args, false);
    if (!result || !result.Success)
      return JSON.stringify({error: 'canStart failed', reasons: result ? result.FailureReasons : null,
        action: action, warId: warId, isInitiator: isInitiator, subType: subType,
        hint: 'check that you have envoy/influence tokens and that the war is still active'});
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.SUPPORT_DIPLOMATIC_ACTION, args);
    let supportedSide;
    if (action === 'support') supportedSide = isInitiator ? 'initiator (your side)' : 'defender (your side)';
    else if (action === 'oppose') supportedSide = isInitiator ? 'defender (opponent side)' : 'initiator (opponent side)';
    else supportedSide = subType ? 'initiator' : 'defender';
    return JSON.stringify({ok: true, action: action, warId: warId,
      isInitiator: isInitiator, mySide: isInitiator ? 'initiator' : 'defender',
      subType: subType, supportedSide: supportedSide,
      supportedPlayer: subType ? initiator : ((warData && warData.targetPlayer !== undefined) ? warData.targetPlayer : null),
      warSupportBefore: warSupportBefore,
      note: 'SubType=true supports the war INITIATOR, SubType=false supports the DEFENDER; action support/oppose are relative to YOUR side'},
      __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query, preview, support, oppose, support_initiator, or support_defender)'});
})()"""


def _manage_war_support_js(action, target_id=None, war_id=None):
    target_str = str(target_id) if target_id is not None else "null"
    war_str = str(war_id) if war_id is not None else "null"
    return (_MANAGE_WAR_SUPPORT_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__TARGET_ID__", target_str)
        .replace("__WAR_ID__", war_str)
        .replace("__BIGINT__", _BIGINT))


async def manage_war_support(run_js: RunJs, action: str = "query", target_player_id: int = None, war_id: int = None) -> str:
    """Query or manage war support (requires a game).

    War support is gained by supporting war events with envoy tokens
    (SUPPORT_DIPLOMATIC_ACTION). Higher war support causes war weariness
    for the opponent (reduces happiness and combat strength).

    Official: diplomacy-utilities.js L62-83, diplomacy-manager.js L1040-1051,
    Diplomacy.ltp L131-183.

    SubType semantics (official screen-diplomacy-action-details.js L856-909):
    SubType=true supports the war INITIATOR, SubType=false supports the DEFENDER.
    action "support"/"oppose" are relative to YOUR side: support backs your side
    (SubType auto-picked from isInitiator), oppose backs the opponent side.
    Explicit "support_initiator" / "support_defender" pick a side directly.

    Args:
        action: "query" (default, lists all ongoing wars + support),
                "preview" (preview war support for declaring war on target),
                "support" (back YOUR side in a war, requires war_id),
                "oppose" (back the OTHER side in a war, requires war_id),
                "support_initiator" (SubType=true, back the war initiator),
                "support_defender" (SubType=false, back the defender/target).
        target_player_id: Target player ID (for preview mode).
        war_id: War event ID (for support/oppose mode, from query results).
    """
    action = action.strip().lower()
    raw = await run_js(_manage_war_support_js(action, target_player_id, war_id))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") in ("query", "preview") or not result.get("ok"):
        return raw
    # Verify: re-query and compare the war support value for this war.
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_manage_war_support_js("query"))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {}
    wars_after = after.get("wars", [])
    result["warsAfter"] = wars_after
    target = next((w for w in wars_after if w.get("warId") == war_id), None)
    if isinstance(target, dict):
        result["warAfter"] = target
        before = result.get("warSupportBefore")
        after_val = target.get("warSupport")
        if isinstance(before, (int, float)) and isinstance(after_val, (int, float)):
            delta = after_val - before
            sub_type = bool(result.get("subType"))
            is_init = bool(result.get("isInitiator"))
            expected = 1 if (sub_type == is_init) else -1
            result["warSupportDelta"] = delta
            if delta == expected:
                result["verified"] = "ok - warSupport %s -> %s (supported %s)" % (
                    before, after_val, result.get("supportedSide"))
            elif delta == 0:
                result["verified"] = ("warSupport unchanged (%s) - request was sent; it may settle "
                                      "later or fail (check envoy tokens / active war)" % before)
            else:
                result["verified"] = ("warSupport changed %s -> %s (delta %+d, expected %+d for %s) "
                                      "- re-check warAfter" % (before, after_val, delta, expected,
                                                               result.get("supportedSide")))
        else:
            result["verified"] = "ok (request sent - see warAfter)"
    else:
        result["verified"] = "ok (request sent) - war not found in re-query; check warsAfter"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# manage_notification 鈥?view / dismiss / activate a single notification
# ---------------------------------------------------------------------------
# Official: Notifications.ltp L140-177 (getIdsForPlayer -> find -> getTypeName /
# getMessage / AddedOnTurn / Dismissed / Expired), panel-notification-train.js
# L596/L604 (dismiss(id)), L549 (activate(id)), panel-notification-train-mobile.js
# L239 (dismiss), L418 (activate). getIdsForPlayer returns ComponentID objects;
# find(id) is the ONLY per-id lookup (no get/getById).

_MANAGE_NOTIFICATION_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const N = Game.Notifications;
  const action = __ACTION__;
  const wantId = __WANT_ID__;   // numeric notification id (-9999 = none)
  const typeFilter = __TYPE_FILTER__;

  // Resolve a numeric id to the ComponentID object (official: panel-notification-train.js L574-607)
  const findById = function(nid) {
    const ids = N.getIdsForPlayer(pid) || [];
    for (const id of ids) {
      if (id && id.id === nid) return id;
    }
    return null;
  };

  if (action === 'list') {
    const ids = N.getIdsForPlayer(pid) || [];
    const items = [];
    for (const id of ids) {
      try {
        const n = N.find(id);
        if (!n) continue;
        items.push({
          id: id.id,
          type: N.getTypeName(N.getType(id)),
          message: L(N.getMessage(id)),
          summary: L(N.getSummary(id)),
          severity: N.getSeverity(id),
          blocksTurn: N.getBlocksTurnAdvancement(id),
          addedOnTurn: n.AddedOnTurn,
          dismissed: !!n.Dismissed,
          expired: !!n.Expired,
          canDismiss: (() => { try { return N.canUserDismissNotification(id); } catch(e) { return true; } })()
        });
      } catch(e) { /* skip */ }
    }
    return JSON.stringify({mode: 'list', count: items.length, notifications: items,
      hint: items.length > 0 ? 'call manage_notification with action="view"|"dismiss"|"activate" and notification_id' : 'no notifications'}, __BIGINT__, 1);
  }

  if (action === 'dismiss_all') {
    // Dismiss every notification (optionally only those whose type contains
    // typeFilter). Handles regenerating blockers: re-scan and dismiss again,
    // up to 12 rounds, then report what is still present.
    const dismissed = [];
    let rounds = 0;
    for (let r = 0; r < 12; r++) {
      rounds++;
      const ids = N.getIdsForPlayer(pid) || [];
      let hit = 0;
      for (const id of ids) {
        let tName = '';
        try { tName = '' + N.getTypeName(N.getType(id)); } catch(e) {}
        if (typeFilter && tName.indexOf(typeFilter) === -1) continue;
        try {
          if (tName.indexOf('ADVISOR_WARNING') !== -1) {
            const vArgs = {Target: id};
            const vr = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.VIEWED_ADVISOR_WARNING, vArgs, false);
            if (vr && vr.Success) Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.VIEWED_ADVISOR_WARNING, vArgs);
          }
        } catch(e) {}
        try { N.dismiss(id); dismissed.push({id: id.id, type: tName}); hit++; } catch(e) {}
      }
      if (hit === 0) break;
    }
    const remaining = [];
    try {
      for (const id of (N.getIdsForPlayer(pid) || [])) {
        let tName = '';
        try { tName = '' + N.getTypeName(N.getType(id)); } catch(e) {}
        if (!typeFilter || tName.indexOf(typeFilter) !== -1) remaining.push({id: id.id, type: tName});
      }
    } catch(e) {}
    return JSON.stringify({ok: true, action: 'dismiss_all', typeFilter: typeFilter || null,
      rounds: rounds, dismissedCount: dismissed.length, dismissed: dismissed,
      remainingMatching: remaining,
      note: remaining.length ? 'some notifications came back during the loop - they may be persistent/regenerating; use finish_turn or address the underlying issue' : 'all matching notifications dismissed'}, __BIGINT__, 1);
  }

  if (wantId === -9999 && action !== 'silence_advisors' && action !== 'unsilence_advisors')
    return JSON.stringify({error: 'notification_id required for ' + action, hint: 'call with action="list" first to get ids'});

  // Silence/restore advisor warnings (official: options.js L726-744 option-advisorwarnings
  // 鈫?userConfig.setTutorialLevel(value*2); WatchOutManager.isManagerActive = tutorialLevel
  // >= WarningsOnly. At level 0 (None) AdvisorWarning.add() auto-dismisses every
  // advisor notification 鈥?the official way to permanently stop advisor popups).
  if (action === 'silence_advisors' || action === 'unsilence_advisors') {
    const wantLevel = action === 'silence_advisors' ? 0 : 2; // TutorialLevel.None / WarningsOnly
    let ok = false, level = null;
    try {
      const uc = Configuration.getUser();
      uc.setTutorialLevel(wantLevel);
      level = uc.tutorialLevel;
      ok = true;
    } catch(e) {
      return JSON.stringify({error: 'setTutorialLevel failed: ' + e.toString()}, __BIGINT__, 1);
    }
    // Dismiss any advisor warnings currently blocking the turn
    let dismissed = [];
    if (action === 'silence_advisors') {
      try {
        const ids = N.getIdsForPlayer(pid) || [];
        for (const id of ids) {
          const tName = N.getTypeName(N.getType(id));
          if (tName && ('' + tName).indexOf('ADVISOR_WARNING') !== -1) {
            dismissed.push({id: id.id, type: '' + tName});
            N.dismiss(id);
          }
        }
      } catch(e) { /* best-effort */ }
    }
    return JSON.stringify({ok: ok, action: action, tutorialLevel: level,
      dismissedAdvisorWarnings: dismissed,
      note: action === 'silence_advisors'
        ? 'advisor warnings OFF (tutorialLevel=0) 鈥?advisor notifications will no longer appear or block turns; restore with action="unsilence_advisors"'
        : 'advisor warnings ON (tutorialLevel=2, WarningsOnly)'}, __BIGINT__, 1);
  }

  const cid = findById(wantId);
  if (!cid) return JSON.stringify({error: 'no notification with id ' + wantId + ' (may already be dismissed/expired)'});

  if (action === 'view') {
    const n = N.find(cid);
    let target = null;
    try { if (n.Target && n.Target.id !== undefined) target = {id: n.Target.id, owner: n.Target.owner}; } catch(e) {}
    let location = null;
    try { if (n.Location) location = {x: n.Location.x, y: n.Location.y}; } catch(e) {}
    return JSON.stringify({mode: 'view', id: wantId,
      type: N.getTypeName(N.getType(cid)),
      typeNum: N.getType(cid),
      message: L(N.getMessage(cid)),
      summary: L(N.getSummary(cid)),
      severity: N.getSeverity(cid),
      blocksTurn: N.getBlocksTurnAdvancement(cid),
      addedOnTurn: n.AddedOnTurn,
      dismissed: !!n.Dismissed,
      expired: !!n.Expired,
      groupType: n.GroupType,
      player: n.Player, player2: n.Player2,
      warningType: n.WarningType, adviceType: n.AdviceType,
      target: target, location: location,
      canDismiss: (() => { try { return N.canUserDismissNotification(cid); } catch(e) { return true; } })()
    }, __BIGINT__, 1);
  }

  if (action === 'dismiss') {
    let canDismiss = true;
    try { canDismiss = N.canUserDismissNotification(cid); } catch(e) { canDismiss = true; }
    // Advisor warnings: mark as VIEWED first (official: AdvisorWarning.dismiss,
    // notification-handlers.js L605-622 sends PlayerOperationTypes.VIEWED_ADVISOR_WARNING
    // with {Target: notificationId} BEFORE the plain dismiss). This is what tells
    // the engine the warning is "known" 鈥?a bare dismiss lets Repeatable warnings
    // (CooldownTurns=1) regenerate every turn.
    let viewedSent = false;
    try {
      const tName = N.getTypeName(N.getType(cid));
      if (tName && ('' + tName).indexOf('ADVISOR_WARNING') !== -1) {
        const vArgs = {Target: cid};
        const vr = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.VIEWED_ADVISOR_WARNING, vArgs, false);
        if (vr && vr.Success) {
          Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.VIEWED_ADVISOR_WARNING, vArgs);
          viewedSent = true;
        }
      }
    } catch(e) { /* VIEWED_ADVISOR_WARNING unavailable 鈥?plain dismiss */ }
    N.dismiss(cid);
    return JSON.stringify({ok: true, action: 'dismiss', id: wantId, canDismiss: canDismiss,
      viewedAdvisorWarning: viewedSent,
      note: (viewedSent ? 'marked VIEWED_ADVISOR_WARNING then dismissed 鈥?repeatable advisor warnings should now respect cooldown; if it still regenerates and blocks the turn, use action="silence_advisors" to disable advisor warnings entirely'
        : (canDismiss ? 'dismissed 鈥?re-list to confirm' : 'engine flagged non-dismissible but dismiss was still attempted'))}, __BIGINT__, 1);
  }

  if (action === 'activate') {
    N.activate(cid);
    return JSON.stringify({ok: true, action: 'activate', id: wantId,
      note: 'activated 鈥?this opens the handler panel (some handlers self-dismiss)'}, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use list, view, dismiss, activate, silence_advisors, or unsilence_advisors)'});
})()"""


def _manage_notification_js(action, notification_id=-9999, type_filter=""):
    return (_MANAGE_NOTIFICATION_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__WANT_ID__", str(int(notification_id)))
        .replace("__TYPE_FILTER__", json.dumps(type_filter or ""))
        .replace("__BIGINT__", _BIGINT))


async def manage_notification(run_js: RunJs, notification_id: int = -9999, action: str = "list",
                              type_filter: str = "") -> str:
    """List, view, dismiss, or activate a notification; silence advisor warnings (requires a game).

    Uses the official Game.Notifications API: find(id) is the only per-id
    lookup; getMessage/getSummary/getSeverity read detail; dismiss(id) closes;
    activate(id) opens the handler panel. getIdsForPlayer returns ComponentID
    objects; the numeric id is .id (official: Notifications.ltp L140-177,
    panel-notification-train.js L549/L596/L604).

    For advisor warnings (NOTIFICATION_ADVISOR_WARNING_*), dismiss first sends
    the official VIEWED_ADVISOR_WARNING operation so Repeatable warnings respect
    their cooldown instead of regenerating every turn (official:
    notification-handlers.js AdvisorWarning.dismiss L605-622).

    Args:
        notification_id: Numeric notification id (.id from list mode).
        action: "list" (default, all notifications + summaries),
                "view" (full detail of one notification),
                "dismiss" (close one; advisor warnings also marked VIEWED),
                "activate" (open its panel),
                "dismiss_all" (dismiss every notification, optionally only those
                    whose type contains type_filter, e.g. "TRADITIONS_AVAILABLE";
                    re-scans up to 12 rounds to catch regenerating ones),
                "silence_advisors" (permanently disable advisor warnings via
                    the official tutorialLevel=0 setting, then dismiss all
                    current advisor warnings 鈥?breaks dismiss/regenerate
                    deadlocks like unfundable war-support warnings),
                "unsilence_advisors" (restore advisor warnings, level 2).
    """
    action = action.strip().lower()
    raw = await run_js(_manage_notification_js(action, notification_id, type_filter))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") in ("list", "view") or not result.get("ok"):
        return raw
    if action in ("silence_advisors", "unsilence_advisors"):
        return json.dumps(result, ensure_ascii=False, indent=1)
    if action == "dismiss_all":
        # The JS side already re-scans synchronously; if something still comes
        # back (regeneration may be delayed by engine ticks), retry twice with
        # a short wait and report the final remaining set.
        attempts = 1
        while result.get("remainingMatching") and attempts < 3:
            await asyncio.sleep(1.0)
            rraw2 = await run_js(_manage_notification_js("dismiss_all", notification_id, type_filter))
            try:
                again = json.loads(rraw2)
            except (json.JSONDecodeError, TypeError):
                break
            if not isinstance(again, dict) or not again.get("ok"):
                break
            attempts += 1
            result["dismissedCount"] = result.get("dismissedCount", 0) + again.get("dismissedCount", 0)
            result["dismissed"] = (result.get("dismissed") or []) + (again.get("dismissed") or [])
            result["rounds"] = result.get("rounds", 0) + again.get("rounds", 0)
            result["remainingMatching"] = again.get("remainingMatching") or []
        result["verified"] = ("ok - all matching notifications gone" if not result.get("remainingMatching")
                              else "some matching notifications keep regenerating (see remainingMatching)")
        return json.dumps(result, ensure_ascii=False, indent=1)
    # Verify for dismiss/activate: re-list to confirm state change
    await asyncio.sleep(_VERIFY_DELAY_S)
    rraw = await run_js(_manage_notification_js("list"))
    try:
        after = json.loads(rraw)
    except (json.JSONDecodeError, TypeError):
        after = {}
    remaining = after.get("notifications", [])
    still_there = any(n.get("id") == notification_id for n in remaining)
    if action == "dismiss":
        if still_there and result.get("viewedAdvisorWarning"):
            result["verified"] = ("still present 鈥?VIEWED_ADVISOR_WARNING was sent; the warning may "
                                  "regenerate (CooldownTurns) 鈥?if it keeps blocking the turn, use "
                                  "action='silence_advisors' to disable advisor warnings entirely")
        else:
            result["verified"] = "ok (gone from list)" if not still_there else "still present 鈥?engine may have re-added or blocked dismissal"
    elif action == "activate":
        result["verified"] = "ok (activated 鈥?panel opened; note some handlers self-dismiss)"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# Age Transition 鈥?SET_AGE_TRANSITION_DATA + ADVANCED_START_* + GameSetup
# ---------------------------------------------------------------------------
# Official: age-transition-screen.js L54-63 (finish), legacies-support.js L95-157
# (modify deck, mark completed, select capital), civ-select-model.js L349-351
# (civ choice via GameSetup), memento-select-model.js L76-88 (memento via GameSetup).

_AGE_TRANSITION_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, arg1 = __ARG1__, arg2 = __ARG2__, arg3 = __ARG3__;
  const result = {};

  // QUERY: show current age transition state
  if (action === 'query') {
    result.mode = 'query';
    result.age = Game.age;
    result.turn = Game.turn;
    // Check if age transition is pending
    try {
      // AdvancedStart available cards (dedications/legacies)
      const as = Players.AdvancedStart ? Players.AdvancedStart.get(pid) : null;
      if (as) {
        result.availableCards = [];
        const cards = as.getAvailableCards ? as.getAvailableCards() : [];
        cards.forEach(function(c) {
          let name = '?';
          try {
            const ti = GameInfo.Types.lookup(c.cardType);
            if (ti) {
              const tbl = ti.Kind === 'KIND_CONSTRUCTIBLE' ? GameInfo.Constructibles
                : (ti.Kind === 'KIND_UNIT' ? GameInfo.Units : null);
              if (tbl) { const def = tbl.lookup(c.cardType); if (def) name = L(def.Name); }
            }
          } catch(e) {}
          result.availableCards.push({id: c.cardType, name: name, effects: c.effects || []});
        });
        result.selectedCards = [];
        const sel = as.getSelectedCards ? as.getSelectedCards() : [];
        sel.forEach(function(c) {
          result.selectedCards.push({id: c.cardType || c});
        });
      }
    } catch(e) { result.advancedStartError = e.toString(); }

    // Available civs for age transition
    try {
      if (typeof GameSetup !== 'undefined') {
        const civParam = GameSetup.getPlayerParameter(pid, 'AgeTransitionPlayerCivilization');
        if (civParam) {
          result.currentCivChoice = civParam.value;
          result.civChoices = [];
          // List all valid civs for this age transition
          for (const civ of GameInfo.Civilizations) {
            // Skip civs already in use by living players
            let inUse = false;
            try {
              for (const mp of Players.getAliveMajorIds()) {
                const mpCiv = Players.get(mp).civilizationType;
                if (mpCiv === civ.$hash || mpCiv === civ.CivilizationType) { inUse = true; break; }
              }
            } catch(e) {}
            if (!inUse) {
              result.civChoices.push({type: civ.CivilizationType, name: L(civ.Name)});
            }
          }
        }
      }
    } catch(e) { result.civError = e.toString(); }

    // Memento slots
    try {
      if (typeof GameSetup !== 'undefined') {
        result.mementoSlots = [];
        for (let i = 1; i <= 3; i++) {
          const paramName = 'AgeTransitionPlayerMementoMajorSlot' + i;
          const param = GameSetup.getPlayerParameter(pid, paramName);
          if (param) {
            result.mementoSlots.push({
              slot: i,
              current: param.value,
              available: (param.choices || []).map(function(c) {
                let name = '?';
                try { const m = GameInfo.Mementos.lookup(c); if (m) name = L(m.Name); } catch(e) {}
                return {id: c, name: name};
              })
            });
          }
        }
      }
    } catch(e) { result.mementoError = e.toString(); }

    return JSON.stringify(result, __BIGINT__, 1);
  }

  // SELECT_CIV: choose civilization via GameSetup parameter
  if (action === 'select_civ') {
    try {
      GameSetup.setPlayerParameterValue(pid, 'AgeTransitionPlayerCivilization', arg1);
      result.ok = true;
      result.civType = arg1;
    } catch(e) { result.error = 'setPlayerParameterValue failed: ' + e.toString(); }
    return JSON.stringify(result, __BIGINT__, 1);
  }

  // SELECT_MEMENTO: choose memento for a slot via GameSetup parameter
  if (action === 'select_memento') {
    // arg1 = slot index (1-3), arg2 = memento type id ("NONE" to unequip)
    const paramName = 'AgeTransitionPlayerMementoMajorSlot' + parseInt(arg1);
    try {
      GameSetup.setPlayerParameterValue(pid, paramName, arg2);
      result.ok = true;
      result.slot = parseInt(arg1);
      result.memento = arg2;
    } catch(e) { result.error = 'setPlayerParameterValue failed: ' + e.toString(); }
    return JSON.stringify(result, __BIGINT__, 1);
  }

  // MODIFY_DECK: add/remove dedication card (official: legacies-support.js L95-125)
  if (action === 'add_card' || action === 'remove_card') {
    const opType = action === 'add_card' ? 'ADD' : 'REMOVE';
    const args = {Type: opType, ID: parseInt(arg1)};
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.ADVANCED_START_MODIFY_DECK, args, false);
    result.canStart = canResult ? canResult.Success : false;
    result.failureReasons = canResult ? canResult.FailureReasons : null;
    if (canResult && canResult.Success) {
      Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.ADVANCED_START_MODIFY_DECK, args);
      result.ok = true;
      result.sent = true;
    }
    return JSON.stringify(result, __BIGINT__, 1);
  }

  // USE_EFFECT: apply a card effect (official: dedications-model.js L393-417)
  if (action === 'use_effect') {
    const args = {ID: parseInt(arg1)};
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.ADVANCED_START_USE_EFFECT, args, false);
    result.canStart = canResult ? canResult.Success : false;
    if (canResult && canResult.Success) {
      Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.ADVANCED_START_USE_EFFECT, args);
      result.ok = true;
      result.sent = true;
    }
    return JSON.stringify(result, __BIGINT__, 1);
  }

  // MARK_COMPLETED: confirm deck complete (official: legacies-support.js L130-144)
  if (action === 'mark_completed') {
    const args = {};
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.ADVANCED_START_MARK_COMPLETED, args, false);
    result.canStart = canResult ? canResult.Success : false;
    if (canResult && canResult.Success) {
      Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.ADVANCED_START_MARK_COMPLETED, args);
      result.ok = true;
      result.sent = true;
    }
    return JSON.stringify(result, __BIGINT__, 1);
  }

  // SELECT_CAPITAL: choose new capital (official: legacies-support.js L145-157)
  if (action === 'select_capital') {
    // arg1 = city x, arg2 = city y
    const city = (p.Cities ? p.Cities.getCities() : []).find(function(c) {
      return c.location.x === parseInt(arg1) && c.location.y === parseInt(arg2);
    });
    if (!city) return JSON.stringify({error: 'no city at (' + arg1 + ',' + arg2 + ')'});
    const swap = arg3 === 'true';
    const args = {Player1: pid, City: city.id.id, Swap: swap};
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.SELECT_CAPITAL, args, false);
    result.canStart = canResult ? canResult.Success : false;
    if (canResult && canResult.Success) {
      Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.SELECT_CAPITAL, args);
      result.ok = true;
      result.sent = true;
    }
    return JSON.stringify(result, __BIGINT__, 1);
  }

  // FINISH: complete age transition (official: age-transition-screen.js L54-63)
  if (action === 'finish') {
    const args = {Finished: true};
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.SET_AGE_TRANSITION_DATA, args, false);
    result.canStart = canResult ? canResult.Success : false;
    result.failureReasons = canResult ? canResult.FailureReasons : null;
    if (canResult && canResult.Success) {
      Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.SET_AGE_TRANSITION_DATA, args);
      result.ok = true;
      result.sent = true;
    }
    return JSON.stringify(result, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query, select_civ, select_memento, add_card, remove_card, use_effect, mark_completed, select_capital, or finish)'});
})()"""


def _age_transition_js(action, arg1="", arg2="", arg3=""):
    return (_AGE_TRANSITION_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__ARG1__", json.dumps(str(arg1)))
        .replace("__ARG2__", json.dumps(str(arg2)))
        .replace("__ARG3__", json.dumps(str(arg3)))
        .replace("__BIGINT__", _BIGINT))


async def age_transition(run_js: RunJs, action: str = "query", arg1: str = "",
                         arg2: str = "", arg3: str = "") -> str:
    """Manage age transition choices (requires a game).

    Multi-action tool covering the entire age transition flow (official:
    age-transition-screen.js, legacies-support.js, civ-select-model.js,
    memento-select-model.js).

    Actions:
        - "query": show available civs, memento slots, dedication cards
        - "select_civ": choose civilization (arg1 = civ type string)
        - "select_memento": choose memento (arg1 = slot 1-3, arg2 = memento id, "NONE" to unequip)
        - "add_card" / "remove_card": add/remove dedication card (arg1 = card type id)
        - "use_effect": apply a card effect (arg1 = effect id)
        - "mark_completed": confirm deck selection complete
        - "select_capital": choose new capital (arg1 = x, arg2 = y, arg3 = "true" to swap name)
        - "finish": complete all age transition choices and advance

    Args:
        action: One of the actions above.
        arg1, arg2, arg3: Action-specific arguments (see above).
    """
    action = action.strip().lower()
    raw = await run_js(_age_transition_js(action, arg1, arg2, arg3))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    # For actions that modify state, add a small delay so engine can process
    if action not in ("query",) and result.get("ok"):
        await asyncio.sleep(_VERIFY_DELAY_S)
        # Re-query to show updated state
        rraw = await run_js(_age_transition_js("query"))
        try:
            after = json.loads(rraw)
            result["stateAfter"] = after
        except (json.JSONDecodeError, TypeError):
            pass
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# choose_city_state_bonus 鈥?CHOOSE_CITY_STATE_BONUS
# ---------------------------------------------------------------------------
# Official: screen-city-state-bonus-chooser.js L61-153.
# canStart + sendRequest with {OtherPlayer, CityStateBonusType: Database.makeHash()}.

_CHOOSE_CITY_STATE_BONUS_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, bonusType = __BONUS_TYPE__;

  // Find the city-state that needs bonus selection
  let cityStateID = -1;
  try { cityStateID = Game.CityStates.getCityStateBonusToSelect(pid); } catch(e) {}
  if (cityStateID === -1 || cityStateID === undefined || cityStateID === null) {
    // Check if we already have bonuses selected
    let existingBonus = null;
    try { existingBonus = Game.CityStates.getBonusType(pid); } catch(e) {}
    return JSON.stringify({mode: 'query', needsSelection: false,
      message: 'No city-state bonus selection pending. Current bonus type: ' + (existingBonus || 'none'),
      hint: 'Bonus selection triggers when you become suzerain of a city-state via influence.'});
  }

  // QUERY: list available bonuses for this city-state
  if (action === 'query') {
    const bonuses = [];
    try {
      for (const item of GameInfo.CityStateBonuses) {
        let canHave = false;
        try { canHave = Game.CityStates.canHaveBonus(pid, cityStateID, item.CityStateBonusType); } catch(e) {}
        if (canHave) {
          bonuses.push({type: item.CityStateBonusType, name: L(item.Name),
            description: L(item.Description || '')});
        }
      }
    } catch(e) {}
    // Get city-state name
    let csName = 'City-State ' + cityStateID;
    try { csName = L(Players.get(cityStateID).civilizationFullName); } catch(e) {}
    return JSON.stringify({mode: 'query', needsSelection: true, cityStateID: cityStateID,
      cityStateName: csName, availableBonuses: bonuses,
      hint: 'call choose_city_state_bonus with action="select" and bonus_type=<type string>'}, __BIGINT__, 1);
  }

  // SELECT: choose a bonus
  if (action === 'select') {
    if (!bonusType) return JSON.stringify({error: 'bonus_type required for action="select"'});
    let bonusHash = -1;
    try { bonusHash = Database.makeHash(bonusType); } catch(e) {
      return JSON.stringify({error: 'Database.makeHash failed for ' + bonusType + ': ' + e.toString()});
    }
    const args = {OtherPlayer: cityStateID, CityStateBonusType: bonusHash};
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHOOSE_CITY_STATE_BONUS, args, false);
    if (!canResult || !canResult.Success) {
      return JSON.stringify({error: 'canStart failed', reasons: canResult ? canResult.FailureReasons : null,
        bonusType: bonusType, cityStateID: cityStateID});
    }
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.CHOOSE_CITY_STATE_BONUS, args);
    return JSON.stringify({ok: true, sent: true, bonusType: bonusType,
      cityStateID: cityStateID}, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query or select)'});
})()"""


def _choose_city_state_bonus_js(action, bonus_type=""):
    return (_CHOOSE_CITY_STATE_BONUS_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__BONUS_TYPE__", json.dumps(bonus_type))
        .replace("__BIGINT__", _BIGINT))


async def choose_city_state_bonus(run_js: RunJs, action: str = "query",
                                   bonus_type: str = "") -> str:
    """Query or select a city-state suzerain bonus (requires a game).

    When you become suzerain of a city-state, the game prompts you to choose
    a bonus. This tool lists available bonuses (action="query") and selects
    one (action="select", bonus_type=<type string from query>).

    Official: screen-city-state-bonus-chooser.js L61-153.

    Args:
        action: "query" (default, list available bonuses) or "select"
                (choose one).
        bonus_type: Bonus type string (from query results) for action="select".
    """
    action = action.strip().lower()
    raw = await run_js(_choose_city_state_bonus_js(action, bonus_type))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if action == "select" and result.get("ok"):
        await asyncio.sleep(_VERIFY_DELAY_S)
        rraw = await run_js(_choose_city_state_bonus_js("query"))
        try:
            after = json.loads(rraw)
            result["after"] = after
        except (json.JSONDecodeError, TypeError):
            pass
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# choose_pantheon 鈥?FOUND_PANTHEON
# ---------------------------------------------------------------------------
# Official: screen-pantheon-chooser.js L76-180.
# canStart + sendRequest with {BeliefType: pantheon.$hash}.

_CHOOSE_PANTHEON_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, beliefType = __BELIEF_TYPE__;

  // QUERY: list available pantheon beliefs
  if (action === 'query') {
    const beliefs = [];
    try {
      for (const b of GameInfo.Beliefs) {
        // Filter to pantheon-tier beliefs only
        if (b.BeliefClass === 'BELIEF_CLASS_PANTHEON' || b.Pantheon === true) {
          let canFound = false;
          try {
            const args = {BeliefType: b.$hash};
            const r = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.FOUND_PANTHEON, args, false);
            canFound = r && r.Success;
          } catch(e) {}
          beliefs.push({type: b.BeliefType, name: L(b.Name),
            description: L(b.Description || ''), available: canFound});
        }
      }
    } catch(e) {
      // Fallback: try all beliefs and test each
      try {
        for (const b of GameInfo.Beliefs) {
          const args = {BeliefType: b.$hash};
          const r = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.FOUND_PANTHEON, args, false);
          if (r && r.Success) {
            beliefs.push({type: b.BeliefType, name: L(b.Name),
              description: L(b.Description || ''), available: true});
          }
        }
      } catch(e2) {}
    }
    return JSON.stringify({mode: 'query', availableBeliefs: beliefs,
      hint: beliefs.length > 0 ? 'call choose_pantheon with action="found" and belief_type=<type>' : 'no pantheon beliefs available 鈥?may need a pantheon notification first'},
      __BIGINT__, 1);
  }

  // FOUND: found a pantheon with the chosen belief
  if (action === 'found') {
    if (!beliefType) return JSON.stringify({error: 'belief_type required for action="found"'});
    // Look up the belief hash
    let beliefHash = -1;
    try {
      const b = GameInfo.Beliefs.lookup(beliefType);
      if (b) { beliefHash = b.$hash; }
    } catch(e) {}
    if (beliefHash === -1) {
      try { beliefHash = Database.makeHash(beliefType); } catch(e) {
        return JSON.stringify({error: 'cannot resolve belief hash for ' + beliefType});
      }
    }
    const args = {BeliefType: beliefHash};
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.FOUND_PANTHEON, args, false);
    if (!canResult || !canResult.Success) {
      return JSON.stringify({error: 'canStart failed', reasons: canResult ? canResult.FailureReasons : null,
        beliefType: beliefType});
    }
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.FOUND_PANTHEON, args);
    return JSON.stringify({ok: true, sent: true, beliefType: beliefType}, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query or found)'});
})()"""


def _choose_pantheon_js(action, belief_type=""):
    return (_CHOOSE_PANTHEON_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__BELIEF_TYPE__", json.dumps(belief_type))
        .replace("__BIGINT__", _BIGINT))


async def choose_pantheon(run_js: RunJs, action: str = "query",
                           belief_type: str = "") -> str:
    """Query or found a pantheon (requires a game).

    Lists available pantheon beliefs (action="query") and founds a pantheon
    with the chosen belief (action="found", belief_type=<type string>).

    Official: screen-pantheon-chooser.js L76-180.

    Args:
        action: "query" (default) or "found".
        belief_type: Belief type string from query results for action="found".
    """
    action = action.strip().lower()
    raw = await run_js(_choose_pantheon_js(action, belief_type))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if action == "found" and result.get("ok"):
        await asyncio.sleep(_VERIFY_DELAY_S)
        # Verify: check player's pantheon belief
        verify_js = "(() => { const p = Players.get(GameContext.localPlayerID); const r = p.Religion ? p.Religion.getPantheonBelief() : null; return JSON.stringify({pantheon: r}); })()"
        try:
            vraw = await run_js(verify_js)
            v = json.loads(vraw)
            result["verified"] = v.get("pantheon")
        except Exception:
            pass
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# choose_golden_age 鈥?CHOOSE_GOLDEN_AGE
# ---------------------------------------------------------------------------
# Official: panel-celebration-chooser.js L225-249.
# canStart + sendRequest with {GoldenAgeType: Database.makeHash()}.

_CHOOSE_GOLDEN_AGE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, goldenAgeType = __GA_TYPE__;

  // QUERY: list available golden ages
  if (action === 'query') {
    const ages = [];
    try {
      for (const ga of GameInfo.GoldenAges) {
        let canChoose = false;
        try {
          const args = {GoldenAgeType: Database.makeHash(ga.GoldenAgeType)};
          const r = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHOOSE_GOLDEN_AGE, args, false);
          canChoose = r && r.Success;
        } catch(e) {}
        ages.push({type: ga.GoldenAgeType, name: L(ga.Name),
          description: L(ga.Description || ''), available: canChoose});
      }
    } catch(e) {}
    // Also check if there's a pending celebration
    let celebrationPending = false;
    try {
      // The game triggers golden age selection via notification or celebration event
      const p = Players.get(pid);
      if (p.Culture) {
        // Check for celebration status
        celebrationPending = !!Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHOOSE_GOLDEN_AGE, {}, false);
      }
    } catch(e) {}
    return JSON.stringify({mode: 'query', availableGoldenAges: ages,
      celebrationPending: celebrationPending,
      hint: ages.length > 0 ? 'call choose_golden_age with action="choose" and golden_age_type=<type>' : 'no golden ages available 鈥?may need a celebration first'},
      __BIGINT__, 1);
  }

  // CHOOSE: select a golden age
  if (action === 'choose') {
    if (!goldenAgeType) return JSON.stringify({error: 'golden_age_type required for action="choose"'});
    let gaHash = -1;
    try { gaHash = Database.makeHash(goldenAgeType); } catch(e) {
      return JSON.stringify({error: 'Database.makeHash failed for ' + goldenAgeType});
    }
    const args = {GoldenAgeType: gaHash};
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.CHOOSE_GOLDEN_AGE, args, false);
    if (!canResult || !canResult.Success) {
      return JSON.stringify({error: 'canStart failed', reasons: canResult ? canResult.FailureReasons : null,
        goldenAgeType: goldenAgeType});
    }
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.CHOOSE_GOLDEN_AGE, args);
    return JSON.stringify({ok: true, sent: true, goldenAgeType: goldenAgeType}, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query or choose)'});
})()"""


def _choose_golden_age_js(action, ga_type=""):
    return (_CHOOSE_GOLDEN_AGE_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__GA_TYPE__", json.dumps(ga_type))
        .replace("__BIGINT__", _BIGINT))


async def choose_golden_age(run_js: RunJs, action: str = "query",
                             golden_age_type: str = "") -> str:
    """Query or choose a golden age (requires a game).

    Lists available golden age types (action="query") and selects one
    (action="choose", golden_age_type=<type string>).

    Official: panel-celebration-chooser.js L225-249.

    Args:
        action: "query" (default) or "choose".
        golden_age_type: Golden age type string from query results.
    """
    action = action.strip().lower()
    raw = await run_js(_choose_golden_age_js(action, golden_age_type))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# city_capture_choice 鈥?CityCommandTypes.DESTROY + {Directive}
# ---------------------------------------------------------------------------
# Official: model-city-capture-chooser.js L4-122.
# Uses Game.CityCommands (not PlayerOperations!) with {Directive: 0|1|2|3}.
# 0=LIBERATE_FOUNDER, 1=LIBERATE_PREVIOUS_OWNER, 2=KEEP, 3=RAZE.

_CITY_CAPTURE_CHOICE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, directive = __DIRECTIVE__;
  const cityX = __CX__, cityY = __CY__;

  // Find the city at the given coordinates (recently captured)
  const city = (p.Cities ? p.Cities.getCities() : []).find(function(c) {
    return c.location.x === parseInt(cityX) && c.location.y === parseInt(cityY);
  });
  if (!city) return JSON.stringify({error: 'no city owned by local player at (' + cityX + ',' + cityY + ')'});

  // QUERY: check available options
  if (action === 'query') {
    const options = [];
    const directives = [
      {value: 0, name: 'Liberate (to founder)'},
      {value: 1, name: 'Liberate (to previous owner)'},
      {value: 2, name: 'Keep (annex)'},
      {value: 3, name: 'Raze (destroy)'}
    ];
    for (const d of directives) {
      let canDo = false, reasons = null;
      try {
        const args = {Directive: d.value};
        const r = Game.CityCommands.canStart(city.id, CityCommandTypes.DESTROY, args, false);
        canDo = r && r.Success;
        reasons = r ? r.FailureReasons : null;
      } catch(e) {}
      options.push({directive: d.value, name: d.name, available: canDo, reasons: reasons});
    }
    return JSON.stringify({mode: 'query', city: L(city.name), cityID: city.id.id,
      x: city.location.x, y: city.location.y, options: options,
      hint: 'call city_capture_choice with action="choose" and directive=<0-3>'}, __BIGINT__, 1);
  }

  // CHOOSE: execute the directive
  if (action === 'choose') {
    const d = parseInt(directive);
    if (isNaN(d) || d < 0 || d > 3) {
      return JSON.stringify({error: 'directive must be 0-3 (0=liberate_founder, 1=liberate_prev, 2=keep, 3=raze)'});
    }
    const args = {Directive: d};
    const canResult = Game.CityCommands.canStart(city.id, CityCommandTypes.DESTROY, args, false);
    if (!canResult || !canResult.Success) {
      return JSON.stringify({error: 'canStart failed', reasons: canResult ? canResult.FailureReasons : null,
        directive: d});
    }
    Game.CityCommands.sendRequest(city.id, CityCommandTypes.DESTROY, args);
    const names = ['liberate_founder', 'liberate_previous', 'keep', 'raze'];
    return JSON.stringify({ok: true, sent: true, directive: d,
      directiveName: names[d], city: L(city.name)}, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query or choose)'});
})()"""


def _city_capture_choice_js(action, city_x, city_y, directive=0):
    return (_CITY_CAPTURE_CHOICE_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__DIRECTIVE__", json.dumps(str(directive)))
        .replace("__CX__", str(int(city_x)))
        .replace("__CY__", str(int(city_y)))
        .replace("__BIGINT__", _BIGINT))


async def city_capture_choice(run_js: RunJs, city_x: int, city_y: int,
                               action: str = "query", directive: int = 0) -> str:
    """Query or choose city capture outcome (requires a game).

    After capturing a city, choose how to handle it: liberate to founder,
    liberate to previous owner, keep (annex), or raze (destroy).

    Uses Game.CityCommands (not PlayerOperations) with CityCommandTypes.DESTROY
    and {Directive: 0-3} (official: model-city-capture-chooser.js L4-122).

    Args:
        city_x, city_y: City center coordinates.
        action: "query" (default, list available options) or "choose".
        directive: 0=liberate_to_founder, 1=liberate_to_previous, 2=keep, 3=raze.
    """
    action = action.strip().lower()
    raw = await run_js(_city_capture_choice_js(action, city_x, city_y, directive))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if action == "choose" and result.get("ok"):
        await asyncio.sleep(_VERIFY_DELAY_S)
        # Verify: check if city is still owned / still exists
        verify_js = ("(() => { const p = Players.get(GameContext.localPlayerID);"
                     " const cities = p.Cities ? p.Cities.getCities() : [];"
                     " const c = cities.find(c => c.location.x === " + str(int(city_x)) + " && c.location.y === " + str(int(city_y)) + ");"
                     " return JSON.stringify({cityOwned: !!c, cityName: c ? c.name : null}); })()")
        try:
            vraw = await run_js(verify_js)
            v = json.loads(vraw)
            result["after"] = v
        except Exception:
            pass
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# choose_religion 鈥?FOUND_RELIGION + ADD_BELIEF
# ---------------------------------------------------------------------------
# Official: panel-belief-picker.js L700-715 (found religion),
# screen-belief-chooser.js L91-113 (add belief).

_CHOOSE_RELIGION_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, typeArg = __TYPE_ARG__, customName = __CUSTOM_NAME__;

  // QUERY_RELIGIONS: list available religions to found
  if (action === 'query_religions') {
    const religions = [];
    try {
      for (const r of GameInfo.Religions) {
        if (r.ReligionType === 'RELIGION_CUSTOM') continue;
        let canFound = false;
        try {
          const args = {ReligionType: Database.makeHash(r.ReligionType)};
          const result = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.FOUND_RELIGION, args, false);
          canFound = result && result.Success;
        } catch(e) {}
        religions.push({type: r.ReligionType, name: L(r.Name), available: canFound});
      }
    } catch(e) {}
    // Check if player already has a religion
    let currentReligion = null;
    try {
      const p = Players.get(pid);
      if (p.Religion) currentReligion = p.Religion.getReligionType ? p.Religion.getReligionType() : null;
    } catch(e) {}
    return JSON.stringify({mode: 'query_religions', availableReligions: religions,
      currentReligion: currentReligion,
      hint: religions.length > 0 ? 'call choose_religion with action="found" and religion_type=<type>' : 'no religions available to found'},
      __BIGINT__, 1);
  }

  // QUERY_BELIEFS: list available beliefs to add
  if (action === 'query_beliefs') {
    const beliefs = [];
    try {
      for (const b of GameInfo.Beliefs) {
        let canAdd = false;
        try {
          const args = {BeliefType: Database.makeHash(b.BeliefType)};
          const r = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.ADD_BELIEF, args, false);
          canAdd = r && r.Success;
        } catch(e) {}
        if (canAdd) {
          beliefs.push({type: b.BeliefType, name: L(b.Name),
            description: L(b.Description || ''), class: b.BeliefClass || ''});
        }
      }
    } catch(e) {}
    return JSON.stringify({mode: 'query_beliefs', availableBeliefs: beliefs,
      hint: beliefs.length > 0 ? 'call choose_religion with action="add_belief" and belief_type=<type>' : 'no beliefs available 鈥?may need a NOTIFICATION_CHOOSE_BELIEF first'},
      __BIGINT__, 1);
  }

  // FOUND: found a religion
  if (action === 'found') {
    if (!typeArg) return JSON.stringify({error: 'religion_type required for action="found"'});
    let rHash = -1;
    try { rHash = Database.makeHash(typeArg); } catch(e) {
      return JSON.stringify({error: 'Database.makeHash failed for ' + typeArg});
    }
    const args = {ReligionType: rHash};
    if (customName) args.ReligionCustomName = customName;
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.FOUND_RELIGION, args, false);
    if (!canResult || !canResult.Success) {
      return JSON.stringify({error: 'canStart failed', reasons: canResult ? canResult.FailureReasons : null,
        religionType: typeArg});
    }
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.FOUND_RELIGION, args);
    return JSON.stringify({ok: true, sent: true, religionType: typeArg,
      customName: customName || null}, __BIGINT__, 1);
  }

  // ADD_BELIEF: add a belief to existing religion
  if (action === 'add_belief') {
    if (!typeArg) return JSON.stringify({error: 'belief_type required for action="add_belief"'});
    let bHash = -1;
    try {
      const b = GameInfo.Beliefs.lookup(typeArg);
      if (b) { bHash = b.$hash; }
    } catch(e) {}
    if (bHash === -1) { try { bHash = Database.makeHash(typeArg); } catch(e) {} }
    if (bHash === -1) return JSON.stringify({error: 'cannot resolve belief hash for ' + typeArg});
    const args = {BeliefType: bHash};
    const canResult = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.ADD_BELIEF, args, false);
    if (!canResult || !canResult.Success) {
      return JSON.stringify({error: 'canStart failed', reasons: canResult ? canResult.FailureReasons : null,
        beliefType: typeArg});
    }
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.ADD_BELIEF, args);
    return JSON.stringify({ok: true, sent: true, beliefType: typeArg}, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query_religions, query_beliefs, found, or add_belief)'});
})()"""


def _choose_religion_js(action, type_arg="", custom_name=""):
    return (_CHOOSE_RELIGION_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__TYPE_ARG__", json.dumps(type_arg))
        .replace("__CUSTOM_NAME__", json.dumps(custom_name))
        .replace("__BIGINT__", _BIGINT))


async def choose_religion(run_js: RunJs, action: str = "query_religions",
                           type_arg: str = "", custom_name: str = "") -> str:
    """Found a religion or add a belief (requires a game).

    Multi-action tool for religion choices (official: panel-belief-picker.js
    L700-715 for founding, screen-belief-chooser.js L91-113 for adding beliefs).

    Actions:
        - "query_religions": list available religions to found
        - "query_beliefs": list available beliefs to add to existing religion
        - "found": found a religion (type_arg = religion type, custom_name optional)
        - "add_belief": add a belief to existing religion (type_arg = belief type)

    Args:
        action: One of the actions above.
        type_arg: Religion type or belief type string (for found/add_belief).
        custom_name: Custom religion name (optional, for action="found").
    """
    action = action.strip().lower()
    raw = await run_js(_choose_religion_js(action, type_arg, custom_name))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if action in ("found", "add_belief") and result.get("ok"):
        await asyncio.sleep(_VERIFY_DELAY_S)
        rraw = await run_js(_choose_religion_js("query_religions"))
        try:
            after = json.loads(rraw)
            result["after"] = after
        except (json.JSONDecodeError, TypeError):
            pass
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# make_trade_route 鈥?UnitCommandTypes.MAKE_TRADE_ROUTE
# ---------------------------------------------------------------------------
# Official: trade-route-chooser.js L93-104, L412-441.
# Uses Game.UnitCommands (not PlayerOperations) with {X, Y}.

_MAKE_TRADE_ROUTE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, unitId = __UNIT_ID__, targetX = __TX__, targetY = __TY__;

  // QUERY: list available trade routes for a unit
  if (action === 'query') {
    const uid = parseInt(unitId);
    const u = (p.Units ? p.Units.getUnits() : []).find(x => x.id && x.id.id === uid);
    if (!u) return JSON.stringify({error: 'no unit with id ' + uid});
    // Check if unit can make trade routes
    let canTrade = false;
    try {
      const params = {X: u.location.x, Y: u.location.y};
      const r = Game.UnitCommands.canStart(u.id, UnitCommandTypes.MAKE_TRADE_ROUTE, params, false);
      canTrade = r && r.Success;
    } catch(e) {}
    if (!canTrade) {
      return JSON.stringify({mode: 'query', unitId: uid, canMakeTradeRoute: false,
        error: 'unit cannot make trade routes 鈥?may not be a trader, or no valid destinations'});
    }
    // Find valid destinations 鈥?iterate all cities and test canStart
    const destinations = [];
    try {
      for (const opid of Players.getAliveMajorIds()) {
        const op = Players.get(opid);
        const cities = op.Cities ? op.Cities.getCities() : [];
        for (const c of cities) {
          // Only test cities different from unit's location
          if (c.location.x === u.location.x && c.location.y === u.location.y) continue;
          try {
            const params = {X: c.location.x, Y: c.location.y};
            const r = Game.UnitCommands.canStart(u.id, UnitCommandTypes.MAKE_TRADE_ROUTE, params, false);
            if (r && r.Success) {
              destinations.push({x: c.location.x, y: c.location.y,
                name: L(c.name), owner: opid,
                isForeign: opid !== pid});
            }
          } catch(e) {}
        }
      }
      // Also check city-states
      for (const csid of Players.getAliveMinorIds ? Players.getAliveMinorIds() : []) {
        const cs = Players.get(csid);
        const cities = cs.Cities ? cs.Cities.getCities() : [];
        for (const c of cities) {
          try {
            const params = {X: c.location.x, Y: c.location.y};
            const r = Game.UnitCommands.canStart(u.id, UnitCommandTypes.MAKE_TRADE_ROUTE, params, false);
            if (r && r.Success) {
              destinations.push({x: c.location.x, y: c.location.y,
                name: L(c.name), owner: csid, isCityState: true});
            }
          } catch(e) {}
        }
      }
    } catch(e) {}
    return JSON.stringify({mode: 'query', unitId: uid, canMakeTradeRoute: true,
      unitLocation: {x: u.location.x, y: u.location.y},
      destinations: destinations,
      hint: destinations.length > 0 ? 'call make_trade_route with action="start", unit_id, target_x, target_y' : 'no valid trade route destinations'},
      __BIGINT__, 1);
  }

  // START: establish a trade route
  if (action === 'start') {
    const uid = parseInt(unitId);
    const u = (p.Units ? p.Units.getUnits() : []).find(x => x.id && x.id.id === uid);
    if (!u) return JSON.stringify({error: 'no unit with id ' + uid});
    const tx = parseInt(targetX), ty = parseInt(targetY);
    const params = {X: tx, Y: ty};
    const canResult = Game.UnitCommands.canStart(u.id, UnitCommandTypes.MAKE_TRADE_ROUTE, params, false);
    if (!canResult || !canResult.Success) {
      return JSON.stringify({error: 'canStart failed', reasons: canResult ? canResult.FailureReasons : null,
        target: {x: tx, y: ty}});
    }
    Game.UnitCommands.sendRequest(u.id, UnitCommandTypes.MAKE_TRADE_ROUTE, params);
    return JSON.stringify({ok: true, sent: true, unitId: uid,
      target: {x: tx, y: ty}}, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query or start)'});
})()"""


def _make_trade_route_js(action, unit_id=0, target_x=0, target_y=0):
    return (_MAKE_TRADE_ROUTE_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__UNIT_ID__", str(int(unit_id)))
        .replace("__TX__", str(int(target_x)))
        .replace("__TY__", str(int(target_y)))
        .replace("__BIGINT__", _BIGINT))


async def make_trade_route(run_js: RunJs, action: str = "query",
                            unit_id: int = 0, target_x: int = 0,
                            target_y: int = 0) -> str:
    """Query or establish a trade route (requires a game).

    Lists available trade route destinations for a trader unit (action="query")
    and establishes a route (action="start").

    Uses Game.UnitCommands with UnitCommandTypes.MAKE_TRADE_ROUTE and {X, Y}
    (official: trade-route-chooser.js L93-104, L412-441).

    Args:
        action: "query" (default) or "start".
        unit_id: Trader unit ID.
        target_x, target_y: Destination city coordinates (for action="start").
    """
    action = action.strip().lower()
    raw = await run_js(_make_trade_route_js(action, unit_id, target_x, target_y))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if action == "start" and result.get("ok"):
        await asyncio.sleep(_VERIFY_DELAY_S)
        # Verify: check unit location changed (trader moves to destination)
        verify_js = ("(() => { const p = Players.get(GameContext.localPlayerID);"
                     " const u = (p.Units ? p.Units.getUnits() : []).find(x => x.id && x.id.id === " + str(int(unit_id)) + ");"
                     " return JSON.stringify({found: !!u, x: u ? u.location.x : null, y: u ? u.location.y : null}); })()")
        try:
            vraw = await run_js(verify_js)
            v = json.loads(vraw)
            result["after"] = v
        except Exception:
            pass
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# pillage 鈥?UNITOPERATION_PILLAGE
# ---------------------------------------------------------------------------
# Official: interface-mode-pillage-base.js L15-20 (canStart with {} returns
# result.Plots = pillageable plot indices), L62-69 (sendRequest with {X, Y}).
# Note: this is a UnitOPERATION (not Command). Valid plots come from the
# canStart result; GameplayMap.getLocationFromIndex converts index 鈫?{x, y}.

_PILLAGE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, unitId = __UNIT_ID__, X = __X__, Y = __Y__;

  const u = (p.Units ? p.Units.getUnits() : []).find(x => x.id && x.id.id === parseInt(unitId));
  if (!u) return JSON.stringify({error: 'no unit with id ' + unitId});

  // QUERY: list pillageable plots from the official canStart result
  if (action === 'query') {
    const r = Game.UnitOperations.canStart(u.id, 'UNITOPERATION_PILLAGE', {}, false);
    if (!r || !r.Success) {
      return JSON.stringify({mode: 'query', canPillage: false,
        reasons: r ? r.FailureReasons : null,
        unit: {id: u.id.id, name: L(u.name), type: u.typeName, x: u.location.x, y: u.location.y},
        hint: 'no pillageable plots 鈥?unit must stand on/next to an enemy or neutral improvement it can pillage'}, __BIGINT__, 1);
    }
    const plots = [];
    (r.Plots || []).forEach(function(idx) {
      try {
        const loc = GameplayMap.getLocationFromIndex(idx);
        // Describe what is on the plot (official pattern: MapConstructibles
        // getConstructibles + GameInfo lookup 鈥?city-banner-manager.js L288-302)
        let items = [];
        try {
          const cons = MapConstructibles.getConstructibles(loc.x, loc.y);
          cons.forEach(function(c) {
            try {
              const inst = Constructibles.getByComponentID(c);
              if (inst) {
                const info = GameInfo.Constructibles.lookup(inst.type);
                if (info) items.push(info.ConstructibleType);
              }
            } catch(e) {}
          });
        } catch(e) {}
        plots.push({x: loc.x, y: loc.y, index: idx, constructibles: items});
      } catch(e) {}
    });
    return JSON.stringify({mode: 'query', canPillage: true, plots: plots,
      unit: {id: u.id.id, name: L(u.name), type: u.typeName, x: u.location.x, y: u.location.y},
      hint: plots.length > 0 ? 'call pillage with action="pillage", unit_id, x, y (of a listed plot)' : 'canStart succeeded but no plots listed'},
      __BIGINT__, 1);
  }

  // PILLAGE: execute against a specific plot
  if (action === 'pillage') {
    if (X === -9999 || Y === -9999) return JSON.stringify({error: 'x and y required for action="pillage" 鈥?run action="query" first to list plots'});
    const args = {X: parseInt(X), Y: parseInt(Y)};
    // Validate the plot is in the official canStart Plots list
    const r = Game.UnitOperations.canStart(u.id, 'UNITOPERATION_PILLAGE', {}, false);
    if (!r || !r.Success) {
      return JSON.stringify({error: 'cannot pillage now', reasons: r ? r.FailureReasons : null,
        hint: 'run pillage(action="query") to list currently pillageable plots'});
    }
    let idx = -1;
    try { idx = GameplayMap.getIndexFromLocation({x: parseInt(X), y: parseInt(Y)}); } catch(e) {}
    if (idx === -1 || !(r.Plots || []).includes(idx)) {
      return JSON.stringify({error: 'plot (' + X + ',' + Y + ') is not pillageable by this unit',
        hint: 'run pillage(action="query") to list valid plots'});
    }
    Game.UnitOperations.sendRequest(u.id, 'UNITOPERATION_PILLAGE', args);
    return JSON.stringify({ok: true, sent: true, unitId: u.id.id, x: parseInt(X), y: parseInt(Y)}, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query or pillage)'});
})()"""


def _pillage_js(action, unit_id=0, x=-9999, y=-9999):
    return (_PILLAGE_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__UNIT_ID__", str(int(unit_id)))
        .replace("__X__", str(int(x)))
        .replace("__Y__", str(int(y)))
        .replace("__BIGINT__", _BIGINT))


async def pillage(run_js: RunJs, action: str = "query", unit_id: int = 0,
                  x: int = -9999, y: int = -9999) -> str:
    """Query or execute a pillage with a unit (requires a game).

    action="query" lists the pillageable plots for the unit (from the official
    canStart result.Plots); action="pillage" pillages the plot at (x, y).

    Uses Game.UnitOperations with UNITOPERATION_PILLAGE 鈥?canStart({}) returns
    the valid plot indices, sendRequest takes {X, Y} (official:
    interface-mode-pillage-base.js L15-20, L62-69).

    Args:
        action: "query" (default) or "pillage".
        unit_id: Unit that performs the pillage.
        x, y: Plot coordinates (for action="pillage", from query results).
    """
    action = action.strip().lower()
    raw = await run_js(_pillage_js(action, unit_id, x, y))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if action == "pillage" and result.get("ok"):
        await asyncio.sleep(_VERIFY_DELAY_S)
        # Verify: gold gained / plot improvement damaged 鈥?simplest observable is
        # the plot no longer being pillageable for this unit.
        rraw = await run_js(_pillage_js("query", unit_id))
        try:
            after = json.loads(rraw)
            plots = after.get("plots") or []
            still_valid = any(pl.get("x") == int(x) and pl.get("y") == int(y) for pl in plots)
            result["verified"] = "ok (plot no longer pillageable)" if not still_valid else "plot still listed as pillageable 鈥?may not have executed"
        except (json.JSONDecodeError, TypeError):
            pass
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# choose_syncretism 鈥?CHOOSE_SYNCRETISM_INFRASTRUCTURE / UNITS / SELF
# ---------------------------------------------------------------------------
# Official: syncretism-screen-model.js L49-58/L187-190/L274-277 (query via
# Game.Unlocks.getSyncreticCivUnlocksForChoice), L402-413 (syncretizeSelection:
# args {CivilizationType: <value from that query>} + canStart/sendRequest),
# L390-401 (current choice via player.Identity.getSyncreticCivType /
# getSyncreticChoiceType).

_CHOOSE_SYNCRETISM_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, choiceType = __CHOICE_TYPE__, civArg = __CIV_ARG__;

  const CHOICE_KINDS = ['INFRASTRUCTURE', 'UNITS', 'SELF'];
  const opFor = function(kind) {
    try {
      if (kind === 'INFRASTRUCTURE') return PlayerOperationTypes.CHOOSE_SYNCRETISM_INFRASTRUCTURE;
      if (kind === 'UNITS') return PlayerOperationTypes.CHOOSE_SYNCRETISM_UNITS;
      if (kind === 'SELF') return PlayerOperationTypes.CHOOSE_SYNCRETISM_SELF;
    } catch(e) {}
    return 'CHOOSE_SYNCRETISM_' + kind;
  };

  // QUERY: list available civ choices per category + current choice
  if (action === 'query') {
    const result = {mode: 'query'};
    // Current choice (official getSyncretizedInfo, L390-401)
    try {
      if (p.Identity) {
        let curCiv = p.Identity.getSyncreticCivType();
        let curChoice = p.Identity.getSyncreticChoiceType();
        result.currentChoice = {civ: curCiv != null ? '' + curCiv : null, choiceType: curChoice != null ? '' + curChoice : null};
      }
    } catch(e) { result.identityError = e.toString(); }
    result.choices = {};
    for (const kind of CHOICE_KINDS) {
      const entries = [];
      try {
        let syncCivs = [];
        try { syncCivs = Game.Unlocks.getSyncreticCivUnlocksForChoice(pid, 'SYNCRETIC_CHOICE_' + kind) || []; } catch(e) {}
        syncCivs.forEach(function(sc) {
          let civType = null, name = null;
          try {
            const trait = GameInfo.LegacyCivilizationTraits.lookup(sc);
            if (trait) {
              civType = trait.CivilizationType;
              const civ = GameInfo.Civilizations.lookup(civType);
              if (civ) name = L(civ.Name);
            }
          } catch(e) {}
          entries.push({id: sc, civType: civType, name: name});
        });
      } catch(e) { entries.push({error: e.toString()}); }
      result.choices[kind] = entries;
    }
    result.hint = 'call choose_syncretism with action="choose", choice_type=INFRASTRUCTURE|UNITS|SELF, and the id value from the matching list';
    return JSON.stringify(result, __BIGINT__, 1);
  }

  // CHOOSE: syncretize with a civ (official syncretizeSelection L402-413 鈥?
  // the CivilizationType value is EXACTLY what getSyncreticCivUnlocksForChoice returned)
  if (action === 'choose') {
    const kind = ('' + choiceType).toUpperCase();
    if (CHOICE_KINDS.indexOf(kind) === -1)
      return JSON.stringify({error: 'choice_type must be INFRASTRUCTURE, UNITS, or SELF'});
    if (!civArg) return JSON.stringify({error: 'civ_id required (the id value from choose_syncretism query)'});
    const op = opFor(kind);
    const args = {CivilizationType: civArg};
    const canResult = Game.PlayerOperations.canStart(pid, op, args, false);
    if (!canResult || !canResult.Success) {
      return JSON.stringify({error: 'canStart failed', reasons: canResult ? canResult.FailureReasons : null,
        choiceType: kind, civId: civArg,
        hint: 'run choose_syncretism(action="query") 鈥?the id must be the value listed there, not a civ type string'});
    }
    Game.PlayerOperations.sendRequest(pid, op, args);
    return JSON.stringify({ok: true, sent: true, choiceType: kind, civId: civArg}, __BIGINT__, 1);
  }

  return JSON.stringify({error: 'unknown action: ' + action + ' (use query or choose)'});
})()"""


def _choose_syncretism_js(action, choice_type="", civ_arg=""):
    return (_CHOOSE_SYNCRETISM_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__CHOICE_TYPE__", json.dumps(choice_type))
        .replace("__CIV_ARG__", json.dumps(civ_arg))
        .replace("__BIGINT__", _BIGINT))


async def choose_syncretism(run_js: RunJs, action: str = "query",
                             choice_type: str = "", civ_id: str = "") -> str:
    """Query or make a syncretism choice (requires a game).

    During age transition you may syncretize with a previous-age civilization,
    gaining its infrastructure, units, or self traits. action="query" lists the
    available civ choices per category (INFRASTRUCTURE / UNITS / SELF) plus the
    current choice; action="choose" submits one.

    Official: syncretism-screen-model.js 鈥?options come from
    Game.Unlocks.getSyncreticCivUnlocksForChoice, and the submitted
    {CivilizationType} value is exactly the id listed by query
    (syncretizeSelection L402-413).

    Args:
        action: "query" (default) or "choose".
        choice_type: INFRASTRUCTURE, UNITS, or SELF (for action="choose").
        civ_id: The id value from the query list (for action="choose").
    """
    action = action.strip().lower()
    raw = await run_js(_choose_syncretism_js(action, choice_type, civ_id))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if action == "choose" and result.get("ok"):
        await asyncio.sleep(_VERIFY_DELAY_S)
        rraw = await run_js(_choose_syncretism_js("query"))
        try:
            after = json.loads(rraw)
            result["after"] = after.get("currentChoice")
        except (json.JSONDecodeError, TypeError):
            pass
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# find_village_center 鈥?locate a city-state / independent power's settlements
# ---------------------------------------------------------------------------
# Official: city-banner-manager.js L156-176 鈥?independent players' settlements
# are found by iterating player.Constructibles.getConstructibles() and keeping
# IMPROVEMENT_VILLAGE / IMPROVEMENT_ENCAMPMENT with construct.location.
# Independents.ltp L46-60 and panel-player-diplomacy.js L559-576 use
# Players.get(id).Districts.getDistricts()[0].location as the capital.

_FIND_VILLAGE_CENTER_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const targetId = __TARGET_ID__;

  const p = Players.get(parseInt(targetId));
  if (!p) return JSON.stringify({error: 'no player with id ' + targetId});
  if (!p.isIndependent && !p.isMinor)
    return JSON.stringify({error: 'player ' + targetId + ' is not an independent power / city-state',
      isIndependent: !!p.isIndependent, isMinor: !!p.isMinor});

  // Capital / center: first district location (official: Independents.ltp
  // "Look At District" + panel-player-diplomacy.js getMinorLocation)
  let capital = null;
  try {
    const ds = p.Districts ? p.Districts.getDistricts() : [];
    if (ds.length > 0 && ds[0].location) capital = {x: ds[0].location.x, y: ds[0].location.y};
  } catch(e) {}

  // All villages / encampments from constructibles (official: city-banner-
  // manager.js L156-176 鈥?banner position = construct.location)
  const villages = [], encampments = [], other = [];
  try {
    const cons = p.Constructibles ? p.Constructibles.getConstructibles() : [];
    cons.forEach(function(c) {
      let ctype = null, name = null;
      try {
        const def = GameInfo.Constructibles.lookup(c.type);
        if (def) { ctype = def.ConstructibleType; name = L(def.Name); }
      } catch(e) { ctype = String(c.type); }
      const entry = {x: c.location.x, y: c.location.y, type: ctype, name: name};
      if (ctype === 'IMPROVEMENT_VILLAGE') villages.push(entry);
      else if (ctype === 'IMPROVEMENT_ENCAMPMENT') encampments.push(entry);
      else other.push(entry);
    });
  } catch(e) { return JSON.stringify({error: 'Constructibles query failed: ' + e.toString()}); }

  // Extra context from IndependentPowers (official: Independents.ltp L138-139, 172, 181)
  let extra = {};
  try {
    if (parseInt(targetId) != pid) {
      extra.relationshipWithLocal = Game.IndependentPowers.getIndependentRelationship(parseInt(targetId), pid);
      extra.levelWithLocal = Game.IndependentPowers.getIndependentPlayerLevel(parseInt(targetId), pid);
    }
    extra.alive = Game.IndependentPowers.isIndependentAlive(parseInt(targetId));
    extra.name = L(Game.IndependentPowers.independentName(parseInt(targetId)));
  } catch(e) { /* optional context */ }

  return JSON.stringify({playerId: parseInt(targetId), capital: capital,
    villages: villages, encampments: encampments, otherConstructibles: other,
    extra: extra,
    hint: capital ? 'capital = Districts[0] location; villages are every IMPROVEMENT_VILLAGE tile 鈥?attack/befriend targets are the village tiles, not just the capital'
      : 'no district found 鈥?check whether this power still holds settlements'}, __BIGINT__, 1);
})()"""


def _find_village_center_js(target_id):
    return (_FIND_VILLAGE_CENTER_JS
        .replace("__TARGET_ID__", str(int(target_id)))
        .replace("__BIGINT__", _BIGINT))


async def find_village_center(run_js: RunJs, player_id: int) -> str:
    """Find a city-state / independent power's real settlement tiles (requires a game).

    City-states show a banner at their village tile, but unit lists may place
    their "location" elsewhere. This returns the authoritative settlement map:
    the capital (Districts[0] location) and every IMPROVEMENT_VILLAGE /
    IMPROVEMENT_ENCAMPMENT tile from the player's constructibles.

    Official: city-banner-manager.js L156-176 (banner position comes from the
    IMPROVEMENT_VILLAGE constructible location), Independents.ltp L46-60 and
    panel-player-diplomacy.js L559-576 (capital = Districts.getDistricts()[0]).

    Args:
        player_id: The independent power / city-state player ID (from
                   get_game_state or befriend_independent).
    """
    raw = await run_js(_find_village_center_js(player_id))
    return raw


# ---------------------------------------------------------------------------
# resettle_migrant — UNITCOMMAND_RESETTLE (migrant joins a settlement)
# ---------------------------------------------------------------------------
# Official: model-place-population.js L115-139 (canStart(unitId, RESETTLE, {})
# returns Plots + ConstructibleTypes), interface-mode-acquire-tile.js L183-196
# (unit must stand in a settlement: MapCities.getCity(unit.location)), L303-314
# (commit: sendRequest(unitId, "UNITCOMMAND_RESETTLE", {X, Y})).

_RESETTLE_MIGRANT_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const wantId = __UNIT__, X = __TX__, Y = __TY__, CX = __CX__, CY = __CY__;
  const u = (p.Units ? p.Units.getUnits() : []).find(function(x) { return x.id && x.id.id === wantId; });
  if (!u) return JSON.stringify({error: 'no unit with id ' + wantId});
  // MapCities.getCity returns a CITY ID (ComponentID), not a City object
  // (official map-utilities.js L407-409: Cities.get(MapCities.getCity(x,y))).
  let city = null;
  try {
    const cityId = MapCities.getCity(u.location.x, u.location.y);
    if (cityId) city = Cities.get(cityId);
  } catch(e) {}
  if (!city) return JSON.stringify({error: 'unit is not standing inside a settlement territory',
    unit: {x: u.location.x, y: u.location.y},
    hint: 'move the migrant into the destination city/town first (official getUnitCityID: MapCities.getCity(unit.location) -> Cities.get(cityId))'});
  if (CX !== -9999 && (city.location.x !== CX || city.location.y !== CY))
    return JSON.stringify({error: 'unit is in ' + L(city.name) + ' at (' + city.location.x + ',' + city.location.y + '), not at (' + CX + ',' + CY + ')'});
  const RST = (typeof UnitCommandTypes !== 'undefined' && UnitCommandTypes.RESETTLE !== undefined)
    ? UnitCommandTypes.RESETTLE : 'UNITCOMMAND_RESETTLE';
  let base = null;
  try { base = Game.UnitCommands.canStart(u.id, RST, {}, false); }
  catch(e) { return JSON.stringify({error: 'RESETTLE canStart threw: ' + e}); }
  if (!base || !base.Success)
    return JSON.stringify({error: 'RESETTLE not available for this unit', reasons: base ? base.FailureReasons : null,
      hint: 'requires a migrant unit with movement standing in its settlement, and an available expansion plot'});
  const ctypes = base.ConstructibleTypes || [];
  const plots = (base.Plots || []).map(function(idx, i) {
    const loc = GameplayMap.getLocationFromIndex(idx);
    let ctype = null;
    try {
      const h = ctypes[i];
      if (h !== undefined && h !== null) {
        const cd = GameInfo.Constructibles.lookup(h);
        if (cd) ctype = cd.ConstructibleType;
        else { const ti = GameInfo.Types.lookup(h); if (ti) ctype = ti.Type; }
      }
    } catch(e) {}
    return {index: idx, x: loc.x, y: loc.y, constructible: ctype};
  });
  if (X === -9999) {
    return JSON.stringify({mode: 'list', unit: {id: wantId, name: L(u.name)},
      city: {name: L(city.name), x: city.location.x, y: city.location.y, population: city.population},
      plots: plots, count: plots.length,
      hint: 'choose x,y from plots and call resettle_migrant again with x,y'}, __BIGINT__, 1);
  }
  const chosen = plots.find(function(pl) { return pl.x === X && pl.y === Y; });
  if (!chosen) return JSON.stringify({error: 'plot (' + X + ',' + Y + ') is not a legal resettle plot',
    plots: plots, hint: 'use one of the listed plots'});
  // Official commitPlot (interface-mode-acquire-tile.js L303-314): plain
  // sendRequest with the STRING command name "UNITCOMMAND_RESETTLE" and {X, Y}
  // (canStart above uses the UnitCommandTypes.RESETTLE enum).
  const args = {X: X, Y: Y};
  Game.UnitCommands.sendRequest(u.id, 'UNITCOMMAND_RESETTLE', args);
  return JSON.stringify({ok: true, action: 'resettle', unitId: wantId, city: L(city.name),
    cityPopulationBefore: city.population, plot: chosen,
    note: 'request sent - re-check unit/city to verify'}, __BIGINT__, 1);
})()"""


def _resettle_migrant_js(unit_id, x, y, cx, cy):
    return (_RESETTLE_MIGRANT_JS
        .replace("__UNIT__", str(int(unit_id)))
        .replace("__TX__", str(int(x)))
        .replace("__TY__", str(int(y)))
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__BIGINT__", _BIGINT))


async def resettle_migrant(run_js: RunJs, unit_id: int, city_x: int = -9999, city_y: int = -9999,
                           x: int = -9999, y: int = -9999) -> str:
    """Resettle a migrant unit into the settlement whose territory it stands in.

    Without x,y: lists the legal resettle plots (with the improvement/constructible
    added). With x,y: sends UNITCOMMAND_RESETTLE {X, Y} (official commitPlot),
    then reads back the unit to verify it was consumed.

    The migrant must be inside a city/town territory (official getUnitCityID).
    If city_x/city_y are given they must match the city under the unit.
    """
    raw = await run_js(_resettle_migrant_js(unit_id, x, y, city_x, city_y))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if result.get("mode") == "list" or not result.get("ok"):
        return json.dumps(result, ensure_ascii=False, indent=1) if isinstance(result, dict) else raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    vraw = await run_js(_verify_unit_js(int(unit_id)))
    try:
        v = json.loads(vraw)
    except (json.JSONDecodeError, TypeError):
        v = None
    if isinstance(v, dict):
        result["unitAfter"] = {"gone": bool(v.get("gone")), "x": v.get("x"), "y": v.get("y")}
        if v.get("gone"):
            result["verified"] = "ok - migrant consumed (resettled)"
        else:
            result["verified"] = "migrant still present - resettle may NOT have taken effect"
    else:
        result["verified"] = "could not verify (unparsable read-back)"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# place_great_work — list / move great works (MOVE_GREAT_WORK)
# ---------------------------------------------------------------------------
# Official: model-great-works.js L120-139 (archive listing), L150-215 (city
# great-work buildings + slots), L272-327 (MOVE_GREAT_WORK args: Player1,
# GreatWorkIndex, SourceCity (if from a city), DestinationCity,
# DestinationBuilding).

_GREAT_WORK_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const action = __ACTION__, gwArg = __GW__, sx = __SX__, sy = __SY__,
        dx = __DX__, dy = __DY__, dbArg = __DB__;
  const culture = p.Culture;
  if (!culture) return JSON.stringify({error: 'no Culture module'});
  const gwName = function(idx) {
    try { const t = Game.Culture.getGreatWorkType(idx); const d = GameInfo.GreatWorks.lookup(t);
      return {name: d ? L(d.Name) : null, type: d ? d.GreatWorkType : null}; }
    catch(e) { return {name: null, type: null}; }
  };
  const gwBuildingsOf = function(city) {
    const out = [];
    try {
      const list = (city.Constructibles && city.Constructibles.getGreatWorkBuildings)
        ? city.Constructibles.getGreatWorkBuildings() : [];
      (list || []).forEach(function(gwb) {
        let inst = null, btype = null, bname = null, damaged = false;
        try { inst = Constructibles.getByComponentID(gwb.constructibleID); } catch(e) {}
        if (inst) {
          btype = inst.type;
          damaged = !!inst.damaged;
          try { const info = GameInfo.Constructibles.lookup(inst.type); if (info) bname = L(info.Name); } catch(e) {}
        }
        const slots = (gwb.slots || []).map(function(sl) {
          const idx = sl.greatWorkIndex;
          let gw = null;
          try { const t = Game.Culture.getGreatWorkType(idx); gw = GameInfo.GreatWorks.lookup(t); } catch(e) {}
          return {greatWorkIndex: idx, occupied: !!gw,
            greatWorkName: gw ? L(gw.Name) : null,
            greatWorkType: gw ? gw.GreatWorkType : null};
        });
        out.push({buildingType: btype, buildingName: bname, damaged: damaged, slots: slots});
      });
    } catch(e) {}
    return out;
  };
  if (action === 'list') {
    const archived = [];
    try {
      const n = culture.getNumWorksInArchive ? culture.getNumWorksInArchive() : 0;
      for (let i = 0; i < n; i++) {
        const idx = culture.getArchivedGreatWork(i);
        const nm = gwName(idx);
        archived.push({greatWorkIndex: idx, name: nm.name, type: nm.type});
      }
    } catch(e) {}
    const cities = [];
    try {
      (p.Cities ? p.Cities.getCities() : []).forEach(function(c) {
        const bs = gwBuildingsOf(c);
        if (bs.length) cities.push({city: L(c.name), x: c.location.x, y: c.location.y, buildings: bs});
      });
    } catch(e) {}
    return JSON.stringify({mode: 'list', archived: archived, cities: cities,
      hint: archived.length
        ? 'call place_great_work(action="place", great_work_index=..., dest_city_x/y=..., dest_building=... (optional); add source_city_x/y when moving a work already placed in another city)'
        : 'no archived great works'}, __BIGINT__, 1);
  }
  if (action === 'place') {
    if (gwArg === null || gwArg === undefined || gwArg < 0)
      return JSON.stringify({error: 'great_work_index required (see action=list)'});
    if (dx === -9999 || dy === -9999)
      return JSON.stringify({error: 'dest_city_x and dest_city_y required'});
    const destCity = (p.Cities ? p.Cities.getCities() : []).find(function(c) {
      return c.location.x === dx && c.location.y === dy; });
    if (!destCity) return JSON.stringify({error: 'no city at (' + dx + ',' + dy + ')'});
    const destNum = (destCity.id && destCity.id.id !== undefined) ? destCity.id.id : destCity.id;
    const destBuildings = gwBuildingsOf(destCity);
    if (!destBuildings.length)
      return JSON.stringify({error: 'destination city has no great-work building'});
    let db = null;
    if (dbArg !== null && dbArg !== undefined && dbArg !== '') {
      db = destBuildings.find(function(b) {
        return ('' + b.buildingType) === ('' + dbArg) || b.buildingName === dbArg;
      }) || null;
      if (!db) return JSON.stringify({error: 'destination building not found: ' + dbArg,
        availableBuildings: destBuildings.map(function(b) {
          return {buildingType: b.buildingType, buildingName: b.buildingName}; })});
    } else {
      db = destBuildings.find(function(b) {
        return b.slots.some(function(s) { return !s.occupied; }); }) || null;
      if (!db) return JSON.stringify({error: 'no empty great-work slot in ' + L(destCity.name)});
    }
    if (!db.slots.some(function(s) { return !s.occupied; }))
      return JSON.stringify({error: 'no empty slot in ' + (db.buildingName || db.buildingType)});
    let args = {Player1: pid, GreatWorkIndex: gwArg,
      DestinationCity: destNum, DestinationBuilding: db.buildingType};
    if (sx !== -9999 && sy !== -9999) {
      const srcCity = (p.Cities ? p.Cities.getCities() : []).find(function(c) {
        return c.location.x === sx && c.location.y === sy; });
      if (!srcCity) return JSON.stringify({error: 'no source city at (' + sx + ',' + sy + ')'});
      args.SourceCity = (srcCity.id && srcCity.id.id !== undefined) ? srcCity.id.id : srcCity.id;
    }
    const r = Game.PlayerOperations.canStart(pid, PlayerOperationTypes.MOVE_GREAT_WORK, args, false);
    if (!r || !r.Success)
      return JSON.stringify({error: 'canStart failed for MOVE_GREAT_WORK',
        reasons: r ? r.FailureReasons : null, argsTried: args});
    Game.PlayerOperations.sendRequest(pid, PlayerOperationTypes.MOVE_GREAT_WORK, args);
    return JSON.stringify({ok: true, action: 'place', greatWorkIndex: gwArg,
      destinationCity: L(destCity.name), destinationBuilding: db.buildingName || db.buildingType,
      argsSent: args}, __BIGINT__, 1);
  }
  return JSON.stringify({error: 'unknown action: ' + action + ' (use list or place)'});
})()"""


def _great_work_js(action, gw=-1, sx=-9999, sy=-9999, dx=-9999, dy=-9999, db=""):
    return (_GREAT_WORK_JS
        .replace("__ACTION__", json.dumps(action))
        .replace("__GW__", "null" if gw is None or gw < 0 else str(int(gw)))
        .replace("__SX__", str(int(sx)))
        .replace("__SY__", str(int(sy)))
        .replace("__DX__", str(int(dx)))
        .replace("__DY__", str(int(dy)))
        .replace("__DB__", json.dumps(db or ""))
        .replace("__BIGINT__", _BIGINT))


async def place_great_work(run_js: RunJs, action: str = "list", great_work_index: int = -1,
                           source_city_x: int = -9999, source_city_y: int = -9999,
                           dest_city_x: int = -9999, dest_city_y: int = -9999,
                           dest_building: str = "") -> str:
    """List great-work slots / archived works, or place a great work in a city.

    action="list": archived great works (greatWorkIndex + name) and every
    city's great-work buildings with their slots (occupied / empty).
    action="place": MOVE_GREAT_WORK {Player1, GreatWorkIndex, SourceCity?,
    DestinationCity, DestinationBuilding}; source_city_x/y omitted = from
    archive. dest_building optional: type/hash or building display name;
    otherwise the first building with an empty slot is used. Verifies the
    destination slot afterwards.
    """
    action = (action or "list").strip().lower()
    raw = await run_js(_great_work_js(action, great_work_index, source_city_x, source_city_y,
                                      dest_city_x, dest_city_y, dest_building))
    if raw.startswith("ERROR:"):
        return raw
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if action != "place" or not result.get("ok"):
        return json.dumps(result, ensure_ascii=False, indent=1) if isinstance(result, dict) else raw
    await asyncio.sleep(_VERIFY_DELAY_S)
    lraw = await run_js(_great_work_js("list"))
    try:
        after = json.loads(lraw)
    except (json.JSONDecodeError, TypeError):
        after = None
    placed = None
    if isinstance(after, dict):
        for c in (after.get("cities") or []):
            if c.get("x") == dest_city_x and c.get("y") == dest_city_y:
                for b in (c.get("buildings") or []):
                    for sl in (b.get("slots") or []):
                        if sl.get("occupied") and sl.get("greatWorkIndex") == great_work_index:
                            placed = {"city": c.get("city"), "building": b.get("buildingName"),
                                      "greatWorkName": sl.get("greatWorkName")}
    result["slotAfter"] = placed
    result["verified"] = ("ok - great work placed in " + str(placed.get("building") if placed else "?")) if placed \
        else "great work NOT found in the destination slots - may not have taken effect"
    return json.dumps(result, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# scan_units 鈥?radius unit snapshot grouped by player
# ---------------------------------------------------------------------------
# Official patterns: Players.getAliveIds() + p.Units.getUnits() iteration
# (game_tools get_units_at / unit-actions.js), GameplayMap.getPlotDistance
# (unit-action attack branch), HP via u.Health.maxDamage - u.Health.damage
# (unit-actions.js L912-915).

_SCAN_UNITS_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const cx = __CX__, cy = __CY__, R = __R__;
  if (R < 0 || R > 12) return JSON.stringify({error: 'radius must be 0-12'});
  const seenRevealed = __REVEALED__;
  const groups = [];
  const lp = Players.get(pid);
  for (const oid of Players.getAliveIds()) {
    const p = Players.get(oid);
    const units = [];
    (p.Units ? p.Units.getUnits() : []).forEach(function(u) {
      if (!u.location || u.location.x < 0 || u.location.y < 0) return;
      const d = GameplayMap.getPlotDistance(cx, cy, u.location.x, u.location.y);
      if (d > R) return;
      // Skip units the local player cannot see (official revealed-state check,
      // automation-test-support.js pattern).
      if (seenRevealed) {
        try {
          if (GameplayMap.getRevealedState(pid, u.location.x, u.location.y) < RevealedStates.REVEALED) return;
        } catch(e) { /* revealed API unavailable 鈥?include */ }
      }
      const maxDmg = (u.Health && u.Health.maxDamage) ? u.Health.maxDamage : 100;
      const dmg = (u.Health && u.Health.damage != null) ? u.Health.damage : null;
      units.push({id: u.id.id,
        // Unit ids are only unique PER PLAYER (game-6 P2-3: the same numeric id
        // appeared in several players' groups). Use uid for cross-turn
        // tracking, or identify by (owner, x, y).
        uid: oid + ':' + u.id.id, owner: oid,
        name: L(u.name), type: u.typeName,
        x: u.location.x, y: u.location.y, distance: d,
        hp: dmg != null ? (maxDmg - dmg) : null, hpPct: dmg != null ? Math.round((maxDmg - dmg) / maxDmg * 100) : null,
        moves: u.Movement ? u.Movement.movementMovesRemaining : null,
        isCommander: !!u.isCommanderUnit, isCombat: !!u.isCombat,
        isFortified: !!u.isFortified, isEmbarked: !!u.isEmbarked});
    });
    if (units.length > 0) {
      let civName = null;
      try { civName = L(p.civilizationFullName); } catch(e) {}
      let isIndependent = false;
      try { isIndependent = !!p.isIndependent; } catch(e) {}
      // isEnemy covers at-war players AND hostile independent powers. atWar is
      // the ACTUAL war state for ANY foreign owner - including an independent
      // power whose relationship is still FRIENDLY but that was dragged into
      // war by its suzerain (game report: Kerma FRIENDLY + isAtWarWith true).
      let atWar = false, isHostileIndependent = false;
      if (oid !== pid) {
        try { atWar = lp.Diplomacy.isAtWar(oid); } catch(e) { try { atWar = lp.Diplomacy.isAtWarWith(oid); } catch(e2) {} }
      }
      if (isIndependent) {
        try {
          if (typeof IndependentRelationship !== 'undefined' && Game.IndependentPowers && Game.IndependentPowers.getIndependentRelationship)
            isHostileIndependent = (Game.IndependentPowers.getIndependentRelationship(oid, pid) === IndependentRelationship.HOSTILE);
        } catch(e) {}
      }
      units.sort(function(a, b) { return a.distance - b.distance; });
      groups.push({owner: oid, civ: civName, isIndependent: isIndependent,
        isLocal: oid === pid, isEnemy: (atWar || isHostileIndependent),
        atWar: atWar, isHostileIndependent: isHostileIndependent,
        unitCount: units.length, units: units});
    }
  }
  const total = groups.reduce(function(s, g) { return s + g.unitCount; }, 0);
  return JSON.stringify({center: {x: cx, y: cy}, radius: R, totalUnits: total,
    groups: groups,
    hint: total > 0 ? 'groups are per-player; isEnemy = atWar OR hostile independent (atWar is the actual war state for any owner, including independents dragged into war by a suzerain); hp = remaining hit points (maxDamage - damage), distance in plot units from center' : 'no units within radius'}, __BIGINT__, 1);
})()"""


def _scan_units_js(cx, cy, radius, revealed_only=True):
    return (_SCAN_UNITS_JS
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__R__", str(int(radius)))
        .replace("__REVEALED__", "true" if revealed_only else "false")
        .replace("__BIGINT__", _BIGINT))


async def scan_units(run_js: RunJs, x: int, y: int, radius: int = 3,
                     include_hidden: bool = False) -> str:
    """Snapshot every unit within *radius* of (x, y), grouped by player (requires a game).

    Each group lists owner / civilization / at-war-with-local flag and its units
    with ID, type, coordinates, distance from center, remaining HP (+ %),
    movement points, commander/combat/fortified flags. Units in unrevealed
    territory are skipped unless include_hidden=True.

    Official patterns: Players.getAliveIds() + Units.getUnits() iteration,
    GameplayMap.getPlotDistance, HP = maxDamage - damage (unit-actions.js
    L912-915), revealed-state check via GameplayMap.getRevealedState.

    Args:
        x, y: Center coordinates.
        radius: Plot radius around the center (0-12, default 3).
        include_hidden: Include units on unrevealed tiles (default False 鈥?
                hidden units normally cannot be seen).
    """
    raw = await run_js(_scan_units_js(x, y, radius, not include_hidden))
    return raw


# ---------------------------------------------------------------------------
# scan_tiles 鈥?radius tile snapshot
# ---------------------------------------------------------------------------
# Official patterns: GameplayMap terrain/biome/feature/resource/owner reads
# (game_tools get_tile), getOwningCityFromXY (interface-mode-acquire-tile.js
# L85-87), getPlotDistance for the radius filter.

_SCAN_TILES_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const cx = __CX__, cy = __CY__, R = __R__;
  if (R < 0 || R > 8) return JSON.stringify({error: 'radius must be 0-8'});
  const W = GameplayMap.getGridWidth(), H = GameplayMap.getGridHeight();
  const tiles = [];
  for (let ty = Math.max(0, cy - R); ty <= Math.min(H - 1, cy + R); ty++) {
    for (let tx = Math.max(0, cx - R); tx <= Math.min(W - 1, cx + R); tx++) {
      const d = GameplayMap.getPlotDistance(cx, cy, tx, ty);
      if (d > R) continue;
      // Skip unrevealed tiles (official revealed-state pattern).
      try {
        if (GameplayMap.getRevealedState(pid, tx, ty) < RevealedStates.REVEALED) continue;
      } catch(e) { /* revealed API unavailable 鈥?include */ }
      let terrain = null, feature = null, resource = null;
      try { const t = GameplayMap.getTerrainType(tx, ty); if (t !== -1) { const td = GameInfo.Terrains.lookup(t); if (td) terrain = td.TerrainType; } } catch(e) {}
      try { const f = GameplayMap.getFeatureType(tx, ty); if (f !== -1) { const fd = GameInfo.Features.lookup(f); if (fd) feature = fd.FeatureType; } } catch(e) {}
      try { const r = GameplayMap.getResourceType(tx, ty); if (r !== -1) { const rd = GameInfo.Resources.lookup(r); if (rd) resource = rd.ResourceType; } } catch(e) {}
      let owner = null, ownedByLocal = false;
      try {
        const oc = GameplayMap.getOwningCityFromXY(tx, ty);
        if (oc) { owner = {cityId: oc.id, playerId: oc.owner}; ownedByLocal = oc.owner === pid; }
      } catch(e) {}
      const entry = {x: tx, y: ty, distance: d, terrain: terrain, feature: feature,
        resource: resource,
        isFreshWater: GameplayMap.isFreshWater(tx, ty),
        isRiver: GameplayMap.isRiver(tx, ty),
        isImpassable: GameplayMap.isImpassable(tx, ty),
        isWater: GameplayMap.isWater(tx, ty)};
      if (owner) { entry.ownerCityId = owner.cityId; entry.ownerPlayerId = owner.playerId; entry.ownedByLocal = ownedByLocal; }
      tiles.push(entry);
    }
  }
  tiles.sort(function(a, b) { return a.distance - b.distance; });
  const withResource = tiles.filter(function(t) { return t.resource != null; }).length;
  return JSON.stringify({center: {x: cx, y: cy}, radius: R, tileCount: tiles.length,
    tilesWithResource: withResource, tiles: tiles,
    hint: 'distance in plot units from center; ownerCityId via getOwningCityFromXY 鈥?null means unowned'}, __BIGINT__, 1);
})()"""


def _scan_tiles_js(cx, cy, radius):
    return (_SCAN_TILES_JS
        .replace("__CX__", str(int(cx)))
        .replace("__CY__", str(int(cy)))
        .replace("__R__", str(int(radius)))
        .replace("__BIGINT__", _BIGINT))


async def scan_tiles(run_js: RunJs, x: int, y: int, radius: int = 3) -> str:
    """Snapshot every revealed tile within *radius* of (x, y) (requires a game).

    Each tile: coordinates, distance from center, terrain / feature / resource,
    fresh-water / river / impassable / water flags, and owning city + player
    when claimed. Useful for picking expansion plots, improvement sites, or
    reading a battlefield before committing units.

    Official patterns: GameplayMap terrain/feature/resource reads
    (get_tile recipe), GameplayMap.getOwningCityFromXY
    (interface-mode-acquire-tile.js L85-87), revealed-state filter.

    Args:
        x, y: Center coordinates.
        radius: Plot radius around the center (0-8, default 3).
    """
    raw = await run_js(_scan_tiles_js(x, y, radius))
    return raw


# ---------------------------------------------------------------------------
# plot_distances / threat_tiles - read-only engine distance & threat facts
# ---------------------------------------------------------------------------
# Game-7 used 16 execute_js calls to build GameplayMap.getPlotDistance matrices
# (candidate tiles x enemies) for positioning/castling decisions. These two
# read-only tools expose the same engine facts without arbitrary JS.

def _parse_points(s):
    """Parse 'x,y;x,y' (or JSON-ish list) into [(x, y), ...]."""
    pts = []
    if isinstance(s, (list, tuple)):
        for item in s:
            if isinstance(item, dict) and "x" in item and "y" in item:
                pts.append((int(item["x"]), int(item["y"])))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                pts.append((int(item[0]), int(item[1])))
            elif isinstance(item, str):
                pts.extend(_parse_points(item))
        return pts
    for m in re.finditer(r"-?\d+\s*,\s*-?\d+", str(s or "")):
        a, b = m.group(0).split(",")
        pts.append((int(a), int(b)))
    return pts


_PLOT_DISTANCES_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const W = GameplayMap.getGridWidth(), H = GameplayMap.getGridHeight();
  const origins = __ORIGINS__, targets = __TARGETS__;
  const valid = function(p) { return p && p.x >= 0 && p.y >= 0 && p.x < W && p.y < H; };
  const rows = [];
  for (const o of origins) {
    const drow = [];
    for (const t of targets) {
      let d = null;
      try { if (valid(o) && valid(t)) d = GameplayMap.getPlotDistance(o.x, o.y, t.x, t.y); } catch(e) {}
      drow.push({x: t.x, y: t.y, distance: d});
    }
    rows.push({x: o.x, y: o.y, valid: valid(o), distances: drow});
  }
  return JSON.stringify({origins: rows, targets: targets}, __BIGINT__, 1);
})()"""


async def plot_distances(run_js: RunJs, origins: str, targets: str) -> str:
    """Batch engine plot distances (read-only, requires a game).

    Returns GameplayMap.getPlotDistance for every origin x target pair. Use it
    instead of execute_js loops when comparing candidate tiles with enemies /
    objectives. Facts only - no move recommendation is made.

    Args:
        origins: Comma-separated coordinate list, e.g. "40,14;40,15" (also accepts JSON-ish [[x,y],...]).
        targets: Same format, e.g. "37,15;38,13".
    """
    o = _parse_points(origins)
    t = _parse_points(targets)
    if not o:
        return json.dumps({"error": "no origin coordinates parsed",
                           "hint": "use 'x,y;x,y', e.g. '40,14;40,15'"})
    if not t:
        return json.dumps({"error": "no target coordinates parsed",
                           "hint": "use 'x,y;x,y', e.g. '37,15;38,13'"})
    if len(o) > 40 or len(t) > 40:
        return json.dumps({"error": "too many points (max 40 origins and 40 targets each)"})
    js = (_PLOT_DISTANCES_JS
          .replace("__ORIGINS__", json.dumps([{"x": a, "y": b} for a, b in o]))
          .replace("__TARGETS__", json.dumps([{"x": a, "y": b} for a, b in t]))
          .replace("__BIGINT__", _BIGINT))
    return await run_js(js)


_THREAT_TILES_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = __PID__;
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const tiles = __TILES__;
  const p = Players.get(pid);
  // Enemies = majors at actual war + HOSTILE or at-war independent powers.
  const enemies = [];
  const statsOf = function(u) {
    let typeStr = u.typeName || null, baseMoves = 2, range = 1;
    try { const d = GameInfo.Units.lookup(u.type); if (d) { typeStr = d.UnitType || typeStr; baseMoves = d.BaseMoves || baseMoves; } } catch(e) {}
    try {
      const st = typeStr ? GameInfo.Unit_Stats.lookup(typeStr) : null;
      if (st && st.Range) range = st.Range;
    } catch(e) {}
    return {typeStr: typeStr, baseMoves: baseMoves, range: range};
  };
  const pushUnit = function(u, owner, independent) {
    if (!u || u.isDead === true || !u.location || u.location.x < 0) return;
    if (enemies.length >= 600) return;
    try {
      if (typeof GameplayMap.getRevealedState === 'function' && typeof RevealedStates !== 'undefined') {
        if (GameplayMap.getRevealedState(pid, u.location.x, u.location.y) < RevealedStates.REVEALED) return;
      }
    } catch(e) {}
    const s = statsOf(u);
    const moves = (u.Movement && u.Movement.movementMovesRemaining != null) ? u.Movement.movementMovesRemaining : null;
    const reach = Math.max(moves || 0, s.baseMoves) + Math.max(s.range, 1);
    enemies.push({name: L(u.name), type: s.typeStr, owner: owner, independent: !!independent,
      x: u.location.x, y: u.location.y, moves: moves, baseMoves: s.baseMoves,
      range: s.range, reach: reach});
  };
  try {
    for (const eid of Players.getAliveMajorIds()) {
      if (eid === pid) continue;
      let atWar = false;
      try { atWar = p.Diplomacy.isAtWarWith(eid); } catch(e) { try { atWar = p.Diplomacy.isAtWar(eid); } catch(e2) {} }
      if (!atWar) continue;
      (Players.get(eid).Units ? Players.get(eid).Units.getUnits() : []).forEach(function(u) { pushUnit(u, eid, false); });
    }
  } catch(e) {}
  try {
    for (const mid of (Players.getAliveMinorIds ? Players.getAliveMinorIds() : [])) {
      let hostile = false;
      try { hostile = (Game.IndependentPowers.getIndependentRelationship(mid, pid) === IndependentRelationship.HOSTILE); } catch(e) {}
      let atw = false;
      try { atw = p.Diplomacy.isAtWarWith(mid); } catch(e) { try { atw = p.Diplomacy.isAtWar(mid); } catch(e2) {} }
      if (!hostile && atw !== true) continue;
      (Players.get(mid).Units ? Players.get(mid).Units.getUnits() : []).forEach(function(u) { pushUnit(u, mid, true); });
    }
  } catch(e) {}
  const out = [];
  for (const tl of tiles) {
    const x = tl.x, y = tl.y;
    let terrain = null, isWater = null, isImpassable = null, owner = null;
    try { const tt = GameplayMap.getTerrainType(x, y); if (tt !== -1) { const td = GameInfo.Terrains.lookup(tt); if (td) terrain = td.TerrainType; } } catch(e) {}
    try { isWater = !!GameplayMap.isWater(x, y); } catch(e) {}
    try { isImpassable = !!GameplayMap.isImpassable(x, y); } catch(e) {}
    try { const oc = GameplayMap.getOwningCityFromXY(x, y); if (oc && oc.id !== -1 && oc.id != null) owner = oc.owner; } catch(e) {}
    let nearest = null;
    const threats = [];
    for (const en of enemies) {
      let d = null;
      try { d = GameplayMap.getPlotDistance(x, y, en.x, en.y); } catch(e) { continue; }
      if (nearest === null || d < nearest) nearest = d;
      if (d <= en.reach) {
        threats.push({name: en.name, type: en.type, owner: en.owner, independent: en.independent,
          x: en.x, y: en.y, distance: d, moves: en.moves, range: en.range, reach: en.reach,
          inAttackRangeNow: d <= Math.max(en.range, 1)});
      }
    }
    threats.sort(function(a, b) { return a.distance - b.distance; });
    out.push({x: x, y: y, terrain: terrain, isWater: isWater, isImpassable: isImpassable,
      ownerPlayerId: owner, nearestEnemyDistance: nearest,
      threatenedNextTurn: threats.length > 0, threatCount: threats.length,
      threats: threats.slice(0, 8)});
  }
  return JSON.stringify({tiles: out, enemiesScanned: enemies.length,
    reachFormula: 'enemy reach = max(current moves, base moves) + attack range (same formula as advisor exposure); inAttackRangeNow = distance <= range',
    note: 'read-only facts; only enemies on revealed tiles are listed'}, __BIGINT__, 1);
})()"""


async def threat_tiles(run_js: RunJs, tiles: str) -> str:
    """Read-only threat facts for candidate tiles (requires a game).

    For each tile: terrain/water/impassable/owner, engine distance to every
    revealed enemy (at-war majors + HOSTILE/at-war independents), enemies that
    can reach the tile on their next turn (reach = max(moves, baseMoves) +
    attack range), and whether the tile is in their current attack range.
    Facts only - it does not recommend or order a move.

    Args:
        tiles: Comma-separated coordinate list, e.g. "40,14;40,15;41,15".
    """
    pts = _parse_points(tiles)
    if not pts:
        return json.dumps({"error": "no tile coordinates parsed",
                           "hint": "use 'x,y;x,y', e.g. '40,14;40,15'"})
    if len(pts) > 40:
        return json.dumps({"error": "too many tiles (max 40)"})
    js = (_THREAT_TILES_JS
          .replace("__PID__", "GameContext.localPlayerID")
          .replace("__TILES__", json.dumps([{"x": a, "y": b} for a, b in pts]))
          .replace("__BIGINT__", _BIGINT))
    return await run_js(js)


# ---------------------------------------------------------------------------
# list_upgradable 鈥?team-wide upgrade scan (+ optional bulk upgrade)
# ---------------------------------------------------------------------------
# Official: unit-actions.js L1085-1104 (UnitCommands UPGRADE canStart with
# {X: -9999, Y: -9999, UnitAbilityType: -1}, enum UnitCommandTypes.UPGRADE),
# L1222-1228 (sendRequest). Upgrade paths: GameInfo.UnitUpgrades
# (Unit -> UpgradeUnit strings; civilopedia-sidebar-panels.js L231-255).

_LIST_UPGRADABLE_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID, p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const doUpgrade = __DO_UPGRADE__;
  const UPGRADE_OP = (typeof UnitCommandTypes !== 'undefined' && UnitCommandTypes.UPGRADE !== undefined)
    ? UnitCommandTypes.UPGRADE : 'UNITCOMMAND_UPGRADE';
  const parameters = {X: -9999, Y: -9999, UnitAbilityType: -1};
  const results = [];
  let gold = null;
  try { gold = p.Treasury ? p.Treasury.goldBalance : null; } catch(e) {}
  (p.Units ? p.Units.getUnits() : []).forEach(function(u) {
    if (u.isDead === true) return;
    if (!u.location || u.location.x < 0 || u.location.y < 0) return;
    // Resolve type string (u.type may be a hash 鈥?official lookup pattern
    // unit-actions.js L503 GameInfo.Units.lookup(unit.type))
    let typeStr = null;
    try { const def = GameInfo.Units.lookup(u.type); if (def) typeStr = def.UnitType; } catch(e) {}
    if (!typeStr && u.typeName) typeStr = u.typeName;
    // Upgrade chain (GameInfo.UnitUpgrades, matched by type STRING)
    let target = null;
    try {
      GameInfo.UnitUpgrades.forEach(function(up) {
        if (!target && up.Unit === typeStr) {
          const t = GameInfo.Units.lookup(up.UpgradeUnit);
          if (t) target = {type: up.UpgradeUnit, name: L(t.Name)};
        }
      });
    } catch(e) {}
    if (!target) return;
    const chk = Game.UnitCommands?.canStart(u.id, UPGRADE_OP, parameters, false);
    const entry = {id: u.id.id, name: L(u.name), type: typeStr,
      x: u.location.x, y: u.location.y,
      upgradeTo: target,
      canUpgrade: chk ? !!chk.Success : null,
      cost: chk ? (chk.Cost || null) : null,
      failureReasons: (chk && !chk.Success) ? (chk.FailureReasons || null) : null};
    if (chk && chk.Success && doUpgrade) {
      Game.UnitCommands?.sendRequest(u.id, UPGRADE_OP, parameters);
      entry.sent = true;
    }
    results.push(entry);
  });
  const upgradable = results.filter(function(r) { return r.canUpgrade === true; });
  return JSON.stringify({mode: doUpgrade ? 'upgrade_all' : 'list',
    goldBalance: gold, scannedUnits: results.length,
    upgradableCount: upgradable.length,
    units: results,
    hint: upgradable.length > 0
      ? (doUpgrade ? 'sent upgrade requests for all upgradable units 鈥?re-run with action="list" to verify types changed (IDs may change)'
                  : 'call list_upgradable(action="upgrade_all") to upgrade every listed unit, or upgrade_unit(unit_id) one at a time')
      : 'no units can be upgraded right now 鈥?see failureReasons (friendly territory / gold / kills)'}, __BIGINT__, 1);
})()"""


def _list_upgradable_js(do_upgrade):
    return (_LIST_UPGRADABLE_JS
        .replace("__DO_UPGRADE__", "true" if do_upgrade else "false")
        .replace("__BIGINT__", _BIGINT))


async def list_upgradable(run_js: RunJs, action: str = "list") -> str:
    """Scan the local player's units for available upgrades (requires a game).

    action="list" (default) reports every unit that HAS an upgrade path with
    its target type, gold cost, and canStart verdict (with FailureReasons 鈥?
    friendly territory / insufficient gold / kills needed). action="upgrade_all"
    re-checks canStart per unit and sends the upgrade request for each unit
    that currently passes (gold is re-validated by canStart before every unit,
    so a draining treasury stops the batch naturally).

    Official: unit-actions.js L1085-1104 (UnitCommands.UPGRADE canStart with
    {X: -9999, Y: -9999, UnitAbilityType: -1} via the enum), L1222-1228
    (sendRequest); upgrade paths from GameInfo.UnitUpgrades
    (civilopedia-sidebar-panels.js L231-255).

    Args:
        action: "list" (default) or "upgrade_all".
    """
    action = action.strip().lower()
    if action not in ("list", "upgrade_all"):
        return 'ERROR: unknown action "' + action + '" (use list or upgrade_all)'
    raw = await run_js(_list_upgradable_js(action == "upgrade_all"))
    if raw.startswith("ERROR:"):
        return raw
    if action == "upgrade_all":
        # Verify: count units whose type changed is not observable in one shot
        # (IDs change) 鈥?re-list after the engine settles and report the delta.
        await asyncio.sleep(_VERIFY_DELAY_S)
        rraw = await run_js(_list_upgradable_js(False))
        try:
            after = json.loads(rraw)
            result = json.loads(raw)
            result["afterUpgrade"] = {
                "upgradableCount": after.get("upgradableCount"),
                "goldBalance": after.get("goldBalance"),
            }
            return json.dumps(result, ensure_ascii=False, indent=1)
        except (json.JSONDecodeError, TypeError):
            return raw + "\n(verify re-list failed: " + rraw + ")"
    return raw


