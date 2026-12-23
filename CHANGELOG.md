# Fork Changelog

Changes in this fork relative to upstream [ghost-ng/FiretunerTerminal](https://github.com/ghost-ng/FiretunerTerminal).

The MCP server grows from **39 tools to 91 tools** (39 upstream tools kept + 52 new gameplay tools). All gameplay payloads mirror official UI recipes (with source file/line references in code comments) and use a send -> wait -> read-back verification pattern.

## New Modules

- `civ7_terminal/action_tools.py` - action, advisor, guardrail glue and verification
- `civ7_terminal/guardrails.py` - L1 pre-action guardrails and post-action commander escort check
- `civ7_terminal/game_notes.py` - cross-turn persistent notes (`game_notes.json`, `CIV7_NOTES_PATH`)

## New MCP Tools (52)

**Turn loop / scanning / global**
`scan_todos`, `finish_turn`, `unit_orders_suggest`, `scan_units`, `scan_tiles`, `scan_discoveries`, `settle_site_options`, `city_growth_options`, `combat_preview`, `army_overview`, `get_civ_overview`, `find_village_center`, `plot_distances`, `threat_tiles`, `game_notes`

**Units / combat / civilians**
`unit_action` (move / attack / swap / found_city / disperse / fortify / alert / sleep / rest_heal / skip_turn), `upgrade_unit`, `promote_commander`, `pillage`, `resettle_migrant`, `place_great_work`, `list_upgradable`

**Cities / production / resources**
`set_city_production`, `list_city_production`, `manage_queue`, `building_placement_options`, `expand_city_tiles`, `assign_specialist`, `assign_resource`

**Tech / civics / policies / religion / attributes / ages**
`set_research`, `choose_story`, `lookup_node`, `check_attributes`, `buy_attribute_node`, `change_government`, `change_tradition`, `manage_crisis_policy`, `choose_city_state_bonus`, `choose_pantheon`, `choose_golden_age`, `choose_religion`, `choose_syncretism`, `age_transition`

**Diplomacy / notifications / other actions**
`befriend_independent`, `respond_diplomacy`, `declare_war`, `denounce`, `manage_war_support`, `manage_peace_deal`, `make_trade_route`, `city_capture_choice`, `manage_notification`

## Core Behavior, Fixes & Diagnostics

- **Write-verify pattern**: mutations wait and read back state, returning `verified` / `executed`; attacks poll defender/attacker damage and city/district defense HP (empty city-center attacks are verified through defense health and report `districtDefense`).
- **`unit_action`**: official attack waterfall (RANGE_ATTACK -> ARMY_OVERRUN -> MOVE_TO+ATTACK) with ranged units prevented from melee-charging beyond range; movement retry with ZOC/unexplored modifiers; `found_city` rejects settling adjacent to ocean water (`isWater && !isLake`) or a navigable river (`isNavigableRiver`), returning `adjacentHazards`; sentinel-op failures carry diagnostics (`hpPct`, `moves`, `hasMoved`, `activityType`, `enemyAdjacentCount`, `reasonsEmpty`).
- **`set_research`**: `target=true` preserves current research (restores it if the engine switches), reports `restoredCurrentResearch` / `targetStillSet`.
- **`assign_resource`**: fixes resource `type`/`name` parsing (`uniqueResource.resource`); uses official numeric city id + location-index arguments and `Deactivate` for unassign; verifies with read-back; failures include `resourceInfo` and `cityState` (assigned count / cap / lock).
- **`manage_war_support`**: `support` backs YOUR side and `oppose` backs the other side (SubType selected from `isInitiator`); explicit `support_initiator` / `support_defender` also supported; verifies war-support direction.
- **`manage_notification`**: `list` / `view` / `dismiss` / `activate` / `dismiss_all` (with optional `type_filter`; advisor warnings marked VIEWED first; multi-round regeneration handling).
- **`change_tradition`**: query exposes `canSwap` and slot capacity; full-slot swap flow (deactivate -> activate) explained; activation failure returns `slotInfo`.
- **`combat_preview`**: adds engine `distance`, `attackRange`, `inRange`, `pathReachable`, `rangedCanStart`, `meleeCanStart`, failure reasons, `blockedReason`, and `targetDefense`.
- **`set_city_production` / `building_placement_options`**: building placement yield changes, penalties, overbuild, score and best-placement hints; `ExpandUrbanPlots` buildings always pass target x/y; failures attach `placementOptions`.
- **`resettle_migrant`**: resolves `MapCities.getCity` city IDs through `Cities.get`, sends official `"UNITCOMMAND_RESETTLE"` string op, verifies consumption.
- **`place_great_work`**: lists archived works and city slots, sends official `MOVE_GREAT_WORK` args, verifies slot occupancy.
- **`promote_commander`**: filters `available` by `canPromote` and prerequisite promotion (`PrereqUnitPromotion`); locked picks carry a reason.
- **`check_attributes` / `lookup_node`**: attribute nodes include localized `description` and `effects` (modifier text), avoiding extra `execute_js` lookups.
- **`get_tech_civics`**: summary splits `completed`, `availableNow`, `researchedOrAvailable`; layered researchable nodes include descriptions, costs, turns, mastery depths and resolved unlocks.
- **`get_city`**: adds city/district defense (current/max HP, besieged state).
- **`settle_site_options`**: filters out ocean / navigable-river-adjacent sites (returns `disallowedSites` and `filteredOutByHouseRule`).

## Advisor (`unit_orders_suggest` + `scan_todos.unitAdvice`)

- `scan_todos` auto-attaches a compact `unitAdvice`; `topSuggestions` is priority-sorted, deduplicated and capped at 5.
- Reports ranged fire windows, attack opportunities (high-value markers, critical attacks), isolated enemies, low-HP targets, wounded/exposed units, intruders, siege units (by `UNIT_CLASS_SIEGE` tag), enemies on city centers / defenses / rivers, hostile independent scouts, undefended cities, endangered settlers/civilians, commander promotions, scouting targets.
- Filters civilian/merchant attack targets; melee fallback only for adjacent tiles; wounded/resting units excluded from scouting; towns excluded from idle-production suggestions; unreachable scout/explore targets filtered via `Units.getPathTo`; duplicate exploration targets reduced.
- **Hostile powers within 16 tiles of any own settlement** (god view, including unrevealed tiles):
  - `strategy.nearbyHostileVillages`: hostile/at-war independent power village positions with distance to nearest own settlement, revealed flag and scout-first reminder when unrevealed.
  - `strategy.nearbyHostileUnits`: aggregate only - total, unrevealed count and count by unit type.
  - Neutral wording: "handle them as you see fit (combat, diplomacy, or befriending); no particular response is required."

## L1 Guardrails (`guardrails.py`)

- Precheck rules: `noncombat-attack`, `own-tile-attack`, `friendly-independent` (allows actual war state), `move-onto-enemy`, `wounded-attack` (HP < 50), `wounded-advance`, `tile-reserved` (with stale reservation release), plus `commanderWarning`.
- Commander escort detection allows escort stacking; post-action `commander_escort_check` reports unescorted/downed commanders.
- Guardrails fail open with `guardWarning`; any block can be overridden with `force=True`.

## Logging, Notes & Docs

- MCP JSONL logging to `logs/mcp_YYYY-MM-DD.jsonl` with `ts`, `tool`, `args`, `elapsedMs`, `ok`, `turn`, `result`, `error`; `CIV7_MCP_LOG=0` disables, `CIV7_MCP_LOG_DIR` changes directory. Result capture handles FastMCP's `(content_blocks, structured)` result tuple.
- `game_notes` persistent notes echoed in every `scan_todos` response; `CIV7_NOTES_PATH` overrides the default `game_notes.json`.
- `help()` updated with all new tools; README updated (English + `README.zh-CN.md` Chinese version).
- Kept upstream MCP 2 compatibility import fallback and X11/XWayland screenshot support.
