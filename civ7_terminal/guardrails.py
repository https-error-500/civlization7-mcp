"""L1 guardrails for unit actions — play-tested rules as hard/soft checks.

These guards sit in front of the engine prechecks in action_tools.run_unit_action.
They translate the session-verified "field discipline" rules (user-taught, see
project MEMORY) into deterministic rejections, so the LLM keeps full decision
power but cannot repeat known mechanical mistakes:

- noncombat-attack ... civilians/recon (FormationClass CIVILIAN/COMMAND, or
  zero combat stats) must never be ordered to attack (t28: nearly lost a settler).
- own-tile-attack ...... attacking a tile holding our own unit is friendly fire
  (game 5: nearly attacked one of ours after a coordinate miscount).
- friendly-independent ... attacking a unit of a FRIENDLY independent power is
  rejected even with declare_war=true (t20: attacked friendly Susa pathfinder),
  UNLESS we are actually at war with that owner (isAtWarWith) - a friendly
  independent dragged into war by its suzerain is a legal target.
- move-onto-enemy ...... a move/swap onto a tile holding a foreign unit is an
  attack, not a move; rejected early with a pointer to action='attack'.
- wounded-attack ..... attacker HP < 50% must not assault (t41/t46: rest first).
- tile-reserved ...... one move/swap target tile per turn (stacking rule: two
  combat units can never share a tile; batch MOVE_TO silently failed).
- wounded-advance .... a heavily wounded unit may not move CLOSER to the
  nearest hostile unit (t45/t46: retreat away + REST_UNTIL_HEALED).
- commander escort ... warning only: any commander not sharing its tile with a
  combat unit is surfaced after every action WITH nearest-hostile distance;
  downed/respawning commanders are reported separately.

All soft guards accept force=true (explicit LLM override). Engine canStart
checks remain the final authority; every guard failure here is fail-OPEN if
the precheck call itself errors, so guards can never break a working flow.
"""

from __future__ import annotations

import json
from typing import Awaitable, Callable, Optional

RunJs = Callable[[str], Awaitable[str]]

_BIGINT = "(k, v) => typeof v === 'bigint' ? v.toString() : v"

WOUNDED_HP_PCT = 50  # user rule: HP below ~50-60 counts as heavily wounded

# Type-string markers for units that must never receive attack orders.
_NONCOMBAT_MARKERS = ("SETTLER", "PATHFINDER", "SCOUT")

# Per-turn move/swap target reservations: {turn: {(x, y): unit_id}}.
_reservations: dict[int, dict[tuple[int, int], int]] = {}


# ---------------------------------------------------------------------------
# JS payloads
# ---------------------------------------------------------------------------

_GUARD_PRECHECK_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const wantId = __UNIT_ID__, TX = __TX__, TY = __TY__;
  const u = (p.Units ? p.Units.getUnits() : []).find(function(x) { return x.id && x.id.id === wantId; });
  if (!u) return JSON.stringify({error: 'no unit with id ' + wantId});
  let typeStr = null, def = null;
  try { def = GameInfo.Units.lookup(u.type); if (def) typeStr = def.UnitType; } catch(e) {}
  if (!typeStr && u.typeName) typeStr = u.typeName;
  // Combat stats live in the separate Unit_Stats table keyed by UnitType
  // (official: production-chooser-helpers.js L67 GetUnitStatsFromDefinition ->
  // GameInfo.Unit_Stats.lookup(definition.UnitType)). Reading them off the
  // GameInfo.Units row returns 0 and made warriors look like civilians.
  let ustats = null;
  try { if (typeStr) ustats = GameInfo.Unit_Stats.lookup(typeStr); } catch(e) {}
  const dmg = (u.Health && u.Health.damage != null) ? u.Health.damage : 0;
  const maxDmg = (u.Health && u.Health.maxDamage) ? u.Health.maxDamage : 100;
  const typeIsCmd = typeof typeStr === 'string' && typeStr.indexOf('COMMAND') !== -1;
  const out = {turn: Game.turn, unit: {
    id: wantId, name: L(u.name), type: typeStr,
    x: u.location.x, y: u.location.y,
    damage: dmg, maxDamage: maxDmg, hpPct: Math.round((maxDmg - dmg) / maxDmg * 100),
    isCommander: !!u.isCommanderUnit
      || (def && def.FormationClass === 'FORMATION_CLASS_COMMAND') || typeIsCmd,
    // Official civilian test: plot-tooltip/helpers.js L303 (FormationClass).
    formationClass: def ? (def.FormationClass || null) : null,
    meleeStr: ustats ? (ustats.Combat || 0) : null,
    rangedStr: ustats ? (ustats.RangedCombat || 0) : null,
    hasStats: !!ustats}};
  // IndependentRelationship is a NUMERIC enum (IndependentRelationship.FRIENDLY/
  // HOSTILE/NEUTRAL/NOT_APPLICABLE, unit-flags-independent-powers.js L608-614),
  // so compare against the live enum here and pass booleans to Python.
  const _relFlags = function(rel) {
    let friendly = null, hostile = null;
    try { friendly = (rel === IndependentRelationship.FRIENDLY); } catch(e) {}
    try { hostile = (rel === IndependentRelationship.HOSTILE); } catch(e) {}
    return {friendly: friendly, hostile: hostile};
  };
  if (TX !== -9999) {
    const tgt = {x: TX, y: TY};
    try {
      const us = MapUnits.getUnits(TX, TY) || [];
      tgt.units = us.filter(function(x) { return !x.isDead; }).map(function(x) {
        let fc = null, tname = x.typeName || null;
        try { const d = GameInfo.Units.lookup(x.type); if (d) { fc = d.FormationClass || null; if (!tname) tname = d.UnitType; } } catch(e) {}
        const isCmd = !!x.isCommanderUnit || fc === 'FORMATION_CLASS_COMMAND'
          || (typeof tname === 'string' && tname.indexOf('COMMAND') !== -1);
        return {name: L(x.name), owner: x.owner, ownUnit: x.owner === pid,
          isCommander: isCmd, formationClass: fc, typeName: tname}; });
    } catch(e) { tgt.units = null; }
    const rels = {};
    const owners = [];
    if (tgt.units) tgt.units.forEach(function(tu) {
      if (!tu.ownUnit && owners.indexOf(tu.owner) === -1) owners.push(tu.owner); });
    owners.forEach(function(oid) {
      try {
        const op = Players.get(oid);
        // War beats relationship: a FRIENDLY independent power can be dragged
        // into war by its suzerain (game report: Kerma relationship=FRIENDLY
        // but isAtWarWith(9) === true). Always surface the actual war state.
        let atWar = null;
        try { atWar = p.Diplomacy.isAtWarWith(oid); } catch(e) { try { atWar = p.Diplomacy.isAtWar(oid); } catch(e2) {} }
        if (op.isIndependent || op.isMinor) {
          let rel = null;
          try { rel = Game.IndependentPowers.getIndependentRelationship(oid, pid); } catch(e) {}
          const flags = _relFlags(rel);
          rels['' + oid] = {kind: 'independent', relationship: (rel != null ? '' + rel : null),
            friendly: flags.friendly, hostile: flags.hostile || atWar === true,
            relationshipHostile: flags.hostile, atWar: atWar,
            name: (function() { try { return L(Game.IndependentPowers.independentName(oid)); } catch(e) { return null; } })()};
        } else {
          rels['' + oid] = {kind: 'major', atWar: atWar,
            name: (function() { try { return L(op.civilizationFullName); } catch(e) { return null; } })()};
        }
      } catch(e) {}
    });
    tgt.relations = rels;
    out.target = tgt;
  }
  // Nearest hostile-unit distance from the unit's current tile and from the
  // target tile. Hostiles = at-war majors + HOSTILE independents (unknown
  // relationship counts as hostile: conservative).
  const enemies = [];
  try {
    for (const eid of Players.getAliveMajorIds()) {
      if (eid === pid) continue;
      let atWar = false;
      try { atWar = p.Diplomacy.isAtWarWith(eid); } catch(e) { try { atWar = p.Diplomacy.isAtWar(eid); } catch(e2) {} }
      if (!atWar) continue;
      (Players.get(eid).Units ? Players.get(eid).Units.getUnits() : []).forEach(function(eu) {
        if (eu.isDead === true) return;
        if (eu.location && eu.location.x >= 0 && enemies.length < 400) enemies.push({x: eu.location.x, y: eu.location.y});
      });
    }
  } catch(e) {}
  try {
    for (const mid of (Players.getAliveMinorIds ? Players.getAliveMinorIds() : [])) {
      // Positive hostility only: relationship HOSTILE, OR an actual war state
      // (a friendly independent dragged into war by its suzerain is a real
      // enemy). An unreadable enum must not count as hostile.
      let hostile = false;
      try {
        const rel = Game.IndependentPowers.getIndependentRelationship(mid, pid);
        const flags = _relFlags(rel);
        hostile = (flags.hostile === true);
      } catch(e) {}
      let atw = false;
      try { atw = p.Diplomacy.isAtWarWith(mid); } catch(e) { try { atw = p.Diplomacy.isAtWar(mid); } catch(e2) {} }
      if (!hostile && atw !== true) continue;
      (Players.get(mid).Units ? Players.get(mid).Units.getUnits() : []).forEach(function(eu) {
        if (eu.isDead === true) return;
        if (eu.location && eu.location.x >= 0 && enemies.length < 400) enemies.push({x: eu.location.x, y: eu.location.y});
      });
    }
  } catch(e) {}
  const nearest = function(x, y) {
    let best = null;
    for (const en of enemies) {
      const d = GameplayMap.getPlotDistance(x, y, en.x, en.y);
      if (best === null || d < best) best = d;
    }
    return best;
  };
  // All own commanders (robust detection). Used when a tile reservation was
  // made by a commander that moved in first: escorts may always join it, even
  // if MapUnits.getUnits does not surface the commander on the target tile.
  const commanderIds = [];
  try {
    (p.Units ? p.Units.getUnits() : []).forEach(function(x) {
      if (x.isDead === true || !x.id) return;
      let isC = !!x.isCommanderUnit;
      if (!isC) {
        let dd = null, tn = x.typeName || null;
        try { dd = GameInfo.Units.lookup(x.type); if (dd && !tn) tn = dd.UnitType; } catch(e) {}
        if (dd && dd.FormationClass === 'FORMATION_CLASS_COMMAND') isC = true;
        if (!isC && typeof tn === 'string' && tn.indexOf('COMMAND') !== -1) isC = true;
      }
      if (isC) commanderIds.push(x.id.id);
    });
  } catch(e) {}
  out.commanderIds = commanderIds;
  out.enemyDistFromCurrent = nearest(u.location.x, u.location.y);
  if (TX !== -9999) out.enemyDistFromTarget = nearest(TX, TY);
  return JSON.stringify(out, __BIGINT__, 1);
})()"""


_COMMANDER_ESCORT_JS = """(() => {
  if (!UI.isInGame()) return JSON.stringify({error: 'not in a game'});
  const pid = GameContext.localPlayerID;
  const p = Players.get(pid);
  const L = (s) => (typeof Locale !== 'undefined' && s) ? Locale.compose(s) : s;
  const mine = p.Units ? p.Units.getUnits() : [];
  // Escort = any own unit that is NOT a civilian/commander (FormationClass is
  // the official test; Combat/RangedCombat>0 is the fallback). Keep the names
  // per tile so a false positive can be diagnosed from the warning itself.
  const escortTiles = {};
  mine.forEach(function(u) {
    if (u.isDead === true || u.isCommanderUnit) return;
    if (!u.location || u.location.x < 0) return;
    let def = null;
    try { def = GameInfo.Units.lookup(u.type); } catch(e) {}
    const fc = def ? (def.FormationClass || null) : null;
    if (fc === 'FORMATION_CLASS_CIVILIAN' || fc === 'FORMATION_CLASS_COMMAND') return;
    // Combat stats come from Unit_Stats (keyed by the UnitType STRING).
    let str = 0, hasStats = false;
    try {
      const typeStr = def ? def.UnitType : u.typeName;
      const st = typeStr ? GameInfo.Unit_Stats.lookup(typeStr) : null;
      if (st) { str = (st.Combat || 0) + (st.RangedCombat || 0); hasStats = true; }
    } catch(e) {}
    if (hasStats && str <= 0) return;
    if (!hasStats && fc === null) return;
    const k = u.location.x + ',' + u.location.y;
    (escortTiles[k] = escortTiles[k] || []).push(L(u.name));
  });
  // Hostile units for threat distance (at-war majors + HOSTILE independents;
  // numeric IndependentRelationship enum compared JS-side).
  const enemies = [];
  try {
    for (const eid of Players.getAliveMajorIds()) {
      if (eid === pid) continue;
      let atWar = false;
      try { atWar = p.Diplomacy.isAtWarWith(eid); } catch(e) { try { atWar = p.Diplomacy.isAtWar(eid); } catch(e2) {} }
      if (!atWar) continue;
      (Players.get(eid).Units ? Players.get(eid).Units.getUnits() : []).forEach(function(eu) {
        if (eu.isDead === true) return;
        if (eu.location && eu.location.x >= 0 && enemies.length < 400) enemies.push({x: eu.location.x, y: eu.location.y});
      });
    }
  } catch(e) {}
  try {
    for (const mid of (Players.getAliveMinorIds ? Players.getAliveMinorIds() : [])) {
      // Positive hostility only: an unreadable enum must not turn a friendly
      // city-state next door into an "enemy" (game-6 false alarm). Actual war
      // state (friendly independent dragged in by its suzerain) counts.
      let hostile = false;
      try {
        hostile = (Game.IndependentPowers.getIndependentRelationship(mid, pid) === IndependentRelationship.HOSTILE);
      } catch(e) { hostile = false; }
      let atw = false;
      try { atw = p.Diplomacy.isAtWarWith(mid); } catch(e) { try { atw = p.Diplomacy.isAtWar(mid); } catch(e2) {} }
      if (!hostile && atw !== true) continue;
      (Players.get(mid).Units ? Players.get(mid).Units.getUnits() : []).forEach(function(eu) {
        if (eu.isDead === true) return;
        if (eu.location && eu.location.x >= 0 && enemies.length < 400) enemies.push({x: eu.location.x, y: eu.location.y});
      });
    }
  } catch(e) {}
  const nearest = function(x, y) {
    let best = null;
    for (const en of enemies) {
      const d = GameplayMap.getPlotDistance(x, y, en.x, en.y);
      if (best === null || d < best) best = d;
    }
    return best;
  };
  const bad = [], downed = [];
  mine.forEach(function(u) {
    if (!u.isCommanderUnit) return;
    if (u.isDead === true || !u.location || u.location.x < 0) {
      downed.push({id: u.id ? u.id.id : null, name: L(u.name)});
      return;
    }
    const k = u.location.x + ',' + u.location.y;
    const here = escortTiles[k] || [];
    if (here.length > 0) return;
    // Is the commander standing in one of OUR city centers? A city center has
    // its own defense - do not raise the field alarm there.
    let inOwnCity = false;
    try {
      const oc = GameplayMap.getOwningCityFromXY(u.location.x, u.location.y);
      inOwnCity = !!(oc && oc.id !== -1 && oc.id != null && oc.owner === pid);
    } catch(e) {}
    bad.push({id: u.id.id, name: L(u.name), x: u.location.x, y: u.location.y,
      damage: u.Health ? u.Health.damage : null,
      nearestEnemyDist: nearest(u.location.x, u.location.y),
      inOwnCity: inOwnCity,
      ownUnitsOnTile: (function() {
        try {
          return (MapUnits.getUnits(u.location.x, u.location.y) || [])
            .filter(function(x) { return x.owner === pid && !x.isDead; })
            .map(function(x) { return L(x.name); });
        } catch(e) { return []; }
      })()});
  });
  return JSON.stringify({unescorted: bad, downed: downed}, __BIGINT__, 1);
})()"""


def _guard_precheck_js(unit_id: int, x: int, y: int) -> str:
    return (_GUARD_PRECHECK_JS
        .replace("__UNIT_ID__", str(int(unit_id)))
        .replace("__TX__", str(int(x)))
        .replace("__TY__", str(int(y)))
        .replace("__BIGINT__", _BIGINT))


# ---------------------------------------------------------------------------
# Python-side rule evaluation
# ---------------------------------------------------------------------------

def _reject(check: str, error: str, hint: str, details: Optional[dict] = None) -> str:
    payload = {"ok": False, "guard": "L1", "check": check, "error": error, "hint": hint}
    if details:
        payload["details"] = details
    return json.dumps(payload, ensure_ascii=False, indent=1)


def _prune(turn: int) -> None:
    for t in list(_reservations):
        if t != turn:
            del _reservations[t]


def register_reservation(turn: Optional[int], x: int, y: int, unit_id: int) -> None:
    """Record a successful move/swap target so a second unit this turn is rejected."""
    if not isinstance(turn, int) or x == -9999:
        return
    _prune(turn)
    _reservations.setdefault(turn, {})[(int(x), int(y))] = int(unit_id)


def _is_noncombat(unit: dict) -> bool:
    fc = unit.get("formationClass")
    # Official civilian test (plot-tooltip/helpers.js L303): FormationClass.
    # FORMATION_CLASS_COMMAND = commanders (no attack of their own either).
    if fc in ("FORMATION_CLASS_CIVILIAN", "FORMATION_CLASS_COMMAND"):
        return True
    # Any explicit combat formation is never a civilian, regardless of stats.
    if isinstance(fc, str) and "COMBAT" in fc:
        return False
    utype = (unit.get("type") or "").upper()
    if any(m in utype for m in _NONCOMBAT_MARKERS):
        return True
    ms, rs = unit.get("meleeStr"), unit.get("rangedStr")
    if ms is not None and rs is not None:
        return (ms + rs) <= 0
    return False


async def precheck(
    run_js: RunJs, unit_id: int, action: str, x: int, y: int, force: bool
) -> tuple[Optional[str], Optional[int], Optional[str]]:
    """Evaluate L1 guards. Returns (rejection_text, turn, guard_warning).

    rejection None = proceed. Fail-open: any precheck/parse error returns
    (None, None, warning) — the engine's own checks decide, but the warning
    is surfaced in the tool response so guard failures are never silent.
    """
    raw = await run_js(_guard_precheck_js(unit_id, x, y))
    if raw.startswith("ERROR:"):
        return None, None, ("L1 guard precheck unavailable (guards inactive this call, "
                            "engine checks still apply): " + raw)
    try:
        info = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None, None, ("L1 guard precheck unparsable reply (guards inactive this call): "
                            + raw[:200])
    if not isinstance(info, dict):
        return None, None, "L1 guard precheck returned non-dict reply (guards inactive this call)"
    if info.get("error"):
        return None, None, ("L1 guard precheck failed (guards inactive this call): "
                            + str(info.get("error")))

    turn = info.get("turn")
    unit = info.get("unit") or {}
    hp = unit.get("hpPct")
    uname = unit.get("name") or str(unit_id)

    if action == "attack":
        if _is_noncombat(unit) and not force:
            return _reject(
                "noncombat-attack",
                f"{uname} is a civilian/recon unit ({unit.get('type')}) and must NEVER attack",
                "non-combat units only retreat or fortify; order a combat unit instead "
                "(field rule: attacking with settlers/pathfinders/scouts throws the unit away). "
                "Pass force=true only if you deliberately override this.",
                {"meleeStr": unit.get("meleeStr"), "rangedStr": unit.get("rangedStr"),
                 "formationClass": unit.get("formationClass")}), turn, None
        tgt = info.get("target") or {}
        for tu in (tgt.get("units") or []):
            if tu.get("ownUnit") and not force:
                return _reject(
                    "own-tile-attack",
                    f"target tile ({x},{y}) holds YOUR OWN unit {tu.get('name')} - this is friendly fire",
                    "attacking your own unit/city center is never intended; re-check the "
                    "target coordinates (odd-q hex adjacency is easy to miscount). "
                    "Pass force=true only if you truly mean it.",
                    {"target": tgt.get("units")}), turn, None
        for oid, rel in (tgt.get("relations") or {}).items():
            if rel.get("kind") != "independent":
                continue
            # A FRIENDLY relationship does NOT mean peace: an independent power
            # can be at war with us through its suzerain (game report: Kerma
            # FRIENDLY but isAtWarWith true). Actual war state always wins.
            if rel.get("atWar") is True:
                continue
            # friendly/hostile booleans are computed JS-side against the live
            # IndependentRelationship enum (it is numeric, not a name string).
            is_friend = rel.get("friendly")
            if is_friend is None:
                is_friend = "FRIEND" in (rel.get("relationship") or "").upper()
            if is_friend and not force:
                return _reject(
                    "friendly-independent",
                    f"target tile ({x},{y}) holds a unit of FRIENDLY independent power "
                    f"{rel.get('name') or oid} (relationship={rel.get('relationship')}, atWar=false)",
                    "attacking a friendly independent wastes the alliance and units "
                    "(recorded loss: friendly Susa pathfinder). Verify with get_citystates; "
                    "pass force=true only if you deliberately turn on them.",
                    {"target": tgt.get("units"), "atWar": rel.get("atWar"),
                     "relationship": rel.get("relationship")}), turn, None
        if isinstance(hp, (int, float)) and hp < WOUNDED_HP_PCT and not force:
            return _reject(
                "wounded-attack",
                f"{uname} attacks at {hp}% HP (below the {WOUNDED_HP_PCT}% heavy-wound threshold)",
                "field rule: rest wounded units BEFORE assaulting (low-HP attacks get the "
                "unit killed and deal poor damage). Retreat to safety + rest_heal first, "
                "or pass force=true for a deliberate finishing blow."), turn, None

    if action in ("move", "swap") and x != -9999:
        tgt = info.get("target") or {}
        for tu in (tgt.get("units") or []):
            if not tu.get("ownUnit") and not force:
                return _reject(
                    "move-onto-enemy",
                    f"target tile ({x},{y}) holds a FOREIGN unit ({tu.get('name')}) - that is an attack, not a move",
                    "use unit_action with action='attack' against that tile instead; "
                    "a plain move onto an enemy tile is rejected by the engine anyway "
                    "(or worse, starts an unintended war). Pass force=true to override.",
                    {"target": tgt.get("units"), "relations": tgt.get("relations")}), turn, None
        # Commanders CAN share a tile with a combat unit (field rule: the
        # commander must be escorted). A per-turn move reservation must never
        # block an escort joining its commander - game-6 false positive:
        # "tile (56,43) is already the move target of unit 327683".
        tile_units = tgt.get("units") or []
        holder = None
        if isinstance(turn, int):
            _prune(turn)
            holder = _reservations.setdefault(turn, {}).get((int(x), int(y)))
        # A reservation made by a COMMANDER is always joinable: commanders move
        # first and escorts follow onto the same tile (game-6: MapUnits did not
        # always surface the commander, so the tile check alone missed it).
        commander_ids = info.get("commanderIds") or []
        holder_is_commander = isinstance(holder, int) and holder in commander_ids
        stacking_ok = (bool(unit.get("isCommander")) or holder_is_commander or any(
            u.get("ownUnit") and (u.get("isCommander")
                                  or u.get("formationClass") == "FORMATION_CLASS_COMMAND")
            for u in tile_units))
        if isinstance(turn, int) and not stacking_ok:
            # A reservation can go stale: the reserving unit was REROUTED or
            # blocked and never actually reached this tile (game-6: a request
            # for (23,44) landed at (23,46) and still locked (23,44)).
            # If the occupancy API says the tile is empty, the lock is void.
            tile_occupied = (tgt.get("units") is None) or len(tgt.get("units") or []) > 0
            if holder is not None and holder != int(unit_id) and not force and tile_occupied:
                return _reject(
                    "tile-reserved",
                    f"tile ({x},{y}) is already the move target of unit {holder} this turn",
                    "two COMBAT units can NEVER share a tile (a commander may share). "
                    "Pick a different adjacent tile, or pass force=true to override."), turn, None
        dc = info.get("enemyDistFromCurrent")
        dt = info.get("enemyDistFromTarget")
        if (isinstance(hp, (int, float)) and hp < WOUNDED_HP_PCT
                and isinstance(dt, (int, float))
                and (dc is None or dt < dc) and not force):
            return _reject(
                "wounded-advance",
                f"{uname} at {hp}% HP would move CLOSER to the nearest hostile "
                f"(distance {dc} -> {dt})",
                "field rule: heavily wounded units retreat AWAY from enemies (increase "
                "distance, beyond enemy attack range + 1) then rest_heal. Moving toward "
                "danger with a wounded unit loses it. Pass force=true to override."), turn, None

    return None, turn, None


async def commander_escort_check(run_js: RunJs) -> tuple[dict, Optional[str]]:
    """Post-action assertion: every commander must share its tile with a combat unit.

    Returns ({"unescorted": [...with nearestEnemyDist], "downed": [...]}, warning).
    Fail-open with a warning string so check failures are never silent.
    """
    raw = await run_js(_COMMANDER_ESCORT_JS.replace("__BIGINT__", _BIGINT))
    if raw.startswith("ERROR:"):
        return {}, "L1 commander-escort check unavailable: " + raw
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}, "L1 commander-escort check unparsable reply: " + raw[:200]
    if not isinstance(data, dict):
        return {}, "L1 commander-escort check returned non-dict reply"
    data["unescorted"] = data.get("unescorted") if isinstance(data.get("unescorted"), list) else []
    data["downed"] = data.get("downed") if isinstance(data.get("downed"), list) else []
    return data, None
