"""Civ7 MCP Debug Server.

Exposes Civilization VII game-state queries and automation actions as MCP
tools, backed by the FireTuner debug protocol (with a Cohtml CDP fallback
for multiplayer/hotseat suspension).  Each tool wraps a single JS payload
that the engine evaluates and returns as a JSON-stringified result.

Run with ``python -m civ7_terminal.mcp_server`` (stdio) or
``--transport streamable-http`` for the HTTP variant.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    from mcp.server.fastmcp import Context, FastMCP, Image
except ModuleNotFoundError as error:  # MCP 2 renamed FastMCP to MCPServer
    if error.name != "mcp.server.fastmcp":
        raise
    from mcp.server.mcpserver import MCPServer as FastMCP, Context, Image
from mcp.server.session import ServerSession

from . import action_tools, game_notes as game_notes_store, game_tools
from .connection import ConnectionConfig, ConnectionManager, ConnectionState
from .screenshot import ScreenshotError, capture_game_window

# ---------------------------------------------------------------------------
# Globals — set by main() before mcp.run(); _connection is populated by the
# lifespan so the resource endpoints can read live state without a Context.
# ---------------------------------------------------------------------------
_host: str = "127.0.0.1"
_port: int = 4318
_connection: Optional[ConnectionManager] = None

# Rolling log of protocol switches (tuner ↔ cdp) for get_status diagnostics.
_protocol_changes: deque[tuple[str, str]] = deque(maxlen=20)


@dataclass
class Civ7Context:
    """Lifespan context — carries the live ConnectionManager to tools."""
    connection: ConnectionManager


def _on_protocol_change(new: Optional[str], old: Optional[str]) -> None:
    """ConnectionManager callback: record transport switches for diagnostics."""
    _protocol_changes.append((new or "none", old or "none"))
    print(f"[civ7] protocol: {old} -> {new}", file=sys.stderr)


@asynccontextmanager
async def civ7_lifespan(server: FastMCP):
    """Create the ConnectionManager, start it, and tear down on exit."""
    global _connection
    config = ConnectionConfig(host=_host, port=_port)
    conn = ConnectionManager(
        config,
        on_protocol_change=_on_protocol_change,
    )
    _connection = conn
    await conn.start()
    try:
        yield Civ7Context(connection=conn)
    finally:
        await conn.stop()
        _connection = None


mcp = FastMCP("civ7", lifespan=civ7_lifespan)


# ---------------------------------------------------------------------------
# Tool-call log (JSONL) — replay data for evaluating advisors / decision models
# ---------------------------------------------------------------------------
# Every MCP tool call is appended as one JSON line to
#   <CIV7_MCP_LOG_DIR or ./logs>/mcp_YYYY-MM-DD.jsonl
# Fields: ts, tool, args, elapsedMs, ok, turn (when parseable), result, error.
# Disable with CIV7_MCP_LOG=0. Logging failures never affect tool execution.
_LOG_ENABLED = os.environ.get("CIV7_MCP_LOG", "1").strip().lower() not in ("0", "false", "off", "no")
_LOG_DIR = Path(os.environ.get("CIV7_MCP_LOG_DIR", "logs"))
_LOG_MAX_CHARS = 200_000
_log_lock = threading.Lock()


def _content_blocks_text(blocks) -> str:
    """Extract joined text from a list of MCP content blocks (or strings/dicts)."""
    if blocks is None:
        return ""
    if isinstance(blocks, str):
        return blocks
    parts = []
    try:
        items = list(blocks)
    except TypeError:
        items = [blocks]
    for item in items:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            parts.append(text)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
        elif isinstance(item, str):
            parts.append(item)
        else:
            parts.append(f"<{type(item).__name__}>")
    return "\n".join(parts)


def _result_to_text(result) -> str:
    """Flatten an MCP tool result to text.

    FastMCP's tool manager called with convert_result=True returns a tuple
    ``(content_blocks, structured_content)`` where content_blocks is a list of
    TextContent objects; convert_result=False returns the raw tool string.
    Older logging only inspected the tuple items by type name, so every log
    entry recorded "<list>\\n<dict>" instead of the real payload.
    """
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    # FastMCP ToolResult-like objects: .content / .structuredContent
    content = getattr(result, "content", None)
    structured = getattr(result, "structuredContent", None)
    if content is not None or structured is not None:
        text = _content_blocks_text(content)
        if text:
            return text
        if structured is not None:
            try:
                return json.dumps(structured, ensure_ascii=False)
            except (TypeError, ValueError):
                return str(structured)
    if isinstance(result, tuple) and len(result) == 2:
        first, second = result
        text = _content_blocks_text(first)
        if text:
            return text
        if isinstance(second, dict):
            sc = second.get("structuredContent", second)
            try:
                return json.dumps(sc, ensure_ascii=False)
            except (TypeError, ValueError):
                return str(sc)
        if second is not None:
            return str(second)
        return ""
    if isinstance(result, dict):
        if "content" in result or "structuredContent" in result:
            text = _content_blocks_text(result.get("content"))
            if text:
                return text
            sc = result.get("structuredContent")
            if sc is not None:
                try:
                    return json.dumps(sc, ensure_ascii=False)
                except (TypeError, ValueError):
                    return str(sc)
        try:
            return json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(result)
    if isinstance(result, (list, tuple)):
        return _content_blocks_text(result)
    return str(result)


def _write_tool_log(name: str, arguments, result, t0: float, error: Optional[str]) -> None:
    if not _LOG_ENABLED:
        return
    try:
        text = _result_to_text(result)
        if len(text) > _LOG_MAX_CHARS:
            text = text[:_LOG_MAX_CHARS] + f"\n...[truncated, total {len(text)} chars]"
        turn = None
        try:
            parsed = json.loads(text) if text else None
            if isinstance(parsed, dict):
                turn = parsed.get("turn")
        except (json.JSONDecodeError, TypeError):
            pass
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "tool": name,
            "args": arguments,
            "elapsedMs": int((time.time() - t0) * 1000),
            "ok": error is None,
            "turn": turn,
            "result": text,
        }
        if error is not None:
            entry["error"] = error
        line = json.dumps(entry, ensure_ascii=False, default=str)
        with _log_lock:
            _LOG_DIR.mkdir(parents=True, exist_ok=True)
            path = _LOG_DIR / f"mcp_{datetime.now().strftime('%Y-%m-%d')}.jsonl"
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        # Logging must never break gameplay.
        pass


_orig_tool_manager_call = mcp._tool_manager.call_tool


async def _logged_tool_call(name, arguments, context=None, convert_result=False):
    t0 = time.time()
    try:
        result = await _orig_tool_manager_call(name, arguments, context=context, convert_result=convert_result)
    except Exception as e:
        _write_tool_log(name, arguments, None, t0, repr(e))
        raise
    _write_tool_log(name, arguments, result, t0, None)
    return result


mcp._tool_manager.call_tool = _logged_tool_call


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _run_js(ctx: Context[ServerSession, Civ7Context], code: str) -> str:
    """Send JS to the game via the lifespan ConnectionManager."""
    conn = ctx.request_context.lifespan_context.connection
    if not conn.is_connected:
        return "ERROR: not connected to Civ7 (use get_status to diagnose)"
    try:
        result = await conn.send_command(code)
        return result
    except Exception as e:
        return f"ERROR: {e}"


# ---------------------------------------------------------------------------
# Low-level tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def execute_js(ctx: Context[ServerSession, Civ7Context], code: str) -> str:
    """Execute arbitrary JavaScript in the game's debug context and return the result.

    Use for ad-hoc inspection or prototyping; prefer the higher-level tools
    for standard operations.
    """
    return await _run_js(ctx, code)


@mcp.tool()
async def screenshot(
    ctx: Context[ServerSession, Civ7Context],
    save_path: str = "",
    max_width: int = 1568,
) -> str:
    """Capture a screenshot of the Civ 7 game window (OS-level, not via debug port).

    If *save_path* is empty the PNG is returned inline as an image; otherwise
    it is written to that path and a confirmation string is returned.
    """
    try:
        png = capture_game_window(max_width)
    except ScreenshotError as e:
        return f"ERROR: {e}"
    if save_path:
        Path(save_path).write_bytes(png)
        return f"Screenshot saved to {save_path} ({len(png)} bytes)"
    return Image(data=png, format="png")  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------

@mcp.resource("civ7://status")
def get_status() -> str:
    """Report the Civ7 tuner connection status and active transport."""
    if _connection is None:
        return "MCP server starting up — no connection manager yet."
    state = _connection.state.name
    proto = _connection.active_protocol or "none"
    host = _connection.config.host
    port = _connection.config.port
    lines = [
        f"Connection: {state}",
        f"Protocol: {proto}",
        f"Target: {host}:{port}",
    ]
    if _protocol_changes:
        recent = ", ".join(f"{o}->{n}" for n, o in list(_protocol_changes)[-5:])
        lines.append(f"Recent protocol switches: {recent}")
    if not _connection.is_connected:
        lines.append(game_tools.diagnose_disconnect(port))
    return "\n".join(lines)


@mcp.resource("civ7://api-library")
def get_api_library() -> str:
    """Return a concise reference for the Civ7 in-game JavaScript API."""
    return _API_LIBRARY


# ---------------------------------------------------------------------------
# Game-state query tools (game_tools JS payloads)
# ---------------------------------------------------------------------------

@mcp.tool()
async def get_game_state(
    ctx: Context[ServerSession, Civ7Context],
    sections: list[str] = ["overview", "players", "cities", "units", "map"],
) -> str:
    """Get overall game state for the requested sections.

    Available sections: overview, players, cities, units, map.
    Returns screen info if not currently in a game.
    """
    return await _run_js(ctx, game_tools.get_game_state_js(sections))


@mcp.tool()
async def get_screen(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Get the current screen composition: mounted panels, hero buttons, activatable elements, and dialogs."""
    return await _run_js(ctx, game_tools.GET_SCREEN_JS)


@mcp.tool()
async def describe_screen(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Describe the current screen in human-readable form: visible labels, pressable buttons, and context (turn/age)."""
    return await _run_js(ctx, game_tools.DESCRIBE_SCREEN_JS)


@mcp.tool()
async def press_button(
    ctx: Context[ServerSession, Civ7Context],
    caption: str,
) -> str:
    """Press a UI button identified by its caption text (case-insensitive, partial match).

    Returns the available button captions if no match is found.
    """
    return await _run_js(ctx, game_tools.press_button_js(caption))


@mcp.tool()
async def reveal_map(
    ctx: Context[ServerSession, Civ7Context],
    scope: str = "human",
) -> str:
    """Reveal all map tiles for the given scope: 'human', 'all', or a numeric player ID."""
    return await _run_js(ctx, game_tools.reveal_map_js(scope))


@mcp.tool()
async def list_civs_and_units(ctx: Context[ServerSession, Civ7Context]) -> str:
    """List all alive civilizations with their cities, units (grouped by type), gold, and leader names."""
    return await _run_js(ctx, game_tools.LIST_CIVS_UNITS_JS)


@mcp.tool()
async def get_continents(ctx: Context[ServerSession, Civ7Context]) -> str:
    """List continents with tile counts, cities, and players present on each."""
    return await _run_js(ctx, game_tools.GET_CONTINENTS_JS)


@mcp.tool()
async def get_continent_size(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Get size statistics for each continent: tile count, percentage of land/map, and bounding box."""
    return await _run_js(ctx, game_tools.GET_CONTINENT_SIZE_JS)


@mcp.tool()
async def get_players(ctx: Context[ServerSession, Civ7Context]) -> str:
    """List all major players with civ, leader, gold, government, cities, units, and diplomatic status."""
    return await _run_js(ctx, game_tools.GET_PLAYERS_JS)


@mcp.tool()
async def get_citystates(ctx: Context[ServerSession, Civ7Context]) -> str:
    """List independent powers (city-states / encampments) with location, units, and suzerain bonus info."""
    return await _run_js(ctx, game_tools.GET_CITYSTATES_JS)


@mcp.tool()
async def get_age(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Get the current age, chronology index, turn date, and age progression points."""
    return await _run_js(ctx, game_tools.GET_AGE_JS)


@mcp.tool()
async def get_map_resources(
    ctx: Context[ServerSession, Civ7Context],
    include_locations: bool = False,
) -> str:
    """Count resources on the map by type. Set include_locations=True to also list tile coordinates."""
    return await _run_js(ctx, game_tools.get_map_resources_js(include_locations))


@mcp.tool()
async def get_player_resources(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int = -1,
) -> str:
    """List resources owned by a player (use -1 for all major players). Includes assignment status."""
    return await _run_js(ctx, game_tools.get_player_resources_js(player_id))


@mcp.tool()
async def get_tile(
    ctx: Context[ServerSession, Civ7Context],
    x: int,
    y: int,
) -> str:
    """Get full detail about a single map tile: terrain, biome, feature, resource, owner, city, units, river, etc."""
    return await _run_js(ctx, game_tools.get_tile_js(x, y))


@mcp.tool()
async def get_city(
    ctx: Context[ServerSession, Civ7Context],
    x: int,
    y: int,
) -> str:
    """Get deep detail for the city at the given tile: population, yields, growth, happiness, buildings, production."""
    return await _run_js(ctx, game_tools.get_city_js(x, y))


@mcp.tool()
async def get_units_at(
    ctx: Context[ServerSession, Civ7Context],
    x: int,
    y: int,
) -> str:
    """List all units on a tile with full detail: damage, moves, level, promotions, army assignment."""
    return await _run_js(ctx, game_tools.get_units_at_js(x, y))


@mcp.tool()
async def get_victory_progress(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Get victory progress for each team and legacy path scores for each player."""
    return await _run_js(ctx, game_tools.GET_VICTORY_PROGRESS_JS)


@mcp.tool()
async def get_diplomacy(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Get diplomatic relationships between all major players: meetings, wars, relationship levels."""
    return await _run_js(ctx, game_tools.GET_DIPLOMACY_JS)


@mcp.tool()
async def get_tech_civics(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int = -1,
    layers_depth: int = 3,
) -> str:
    """Get tech and civic tree state: researching, completed nodes, AND layered
    researchable nodes with full detail.

    Per tree the summary carries completed (truly finished nodes from engine
    tree states), availableNow (researchable right now, matches set_research),
    and researchedOrAvailable (legacy engine union, kept for diagnostics only).
    Returns layers_depth layers (default 3) of nodes per tree: layer 1 = nodes
    researchable right now (engine-authoritative, matches set_research), layer 2
    = nodes that open once layer 1 completes, layer 3 = one more hop. Each node
    includes name, description, cost, turns, state, mastery depths, progress,
    prerequisite/leadsTo nodes, and unlock contents (units/buildings/traditions/
    projects with resolved names) — no per-node follow-up queries needed.

    Args:
        player_id: Player ID (-1 = local player).
        layers_depth: How many layers to return, 1-5 (default 3).
    """
    layers_depth = max(1, min(5, int(layers_depth)))
    return await _run_js(ctx, game_tools.get_tech_civics_js(player_id, layers_depth))


@mcp.tool()
async def get_yields(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int = -1,
) -> str:
    """Get per-turn net yields (food, production, gold, science, culture, etc.) for a player."""
    return await _run_js(ctx, game_tools.get_yields_js(player_id))


@mcp.tool()
async def get_city_production(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int = -1,
) -> str:
    """Get production queue for every city of a player: current item, turns left, and queued items."""
    return await _run_js(ctx, game_tools.get_city_production_js(player_id))


@mcp.tool()
async def list_city_production(
    ctx: Context[ServerSession, Civ7Context],
    city_x: int,
    city_y: int,
    purchase: bool = False,
    available_only: bool = False,
) -> str:
    """List everything a city can produce: buildings, wonders, units, and projects.

    Mirrors the official production chooser (production-chooser-helpers.js
    GetProductionItems): uses canStartQuery for constructibles/units and
    per-project canStart for projects. Each item shows type, name, cost, turns,
    available, and a reason when unavailable (requires X tech/civic, already
    exists, in queue, insufficient funds, no suitable placement, ...).

    Args:
        city_x, city_y: City center coordinates.
        purchase: True = list gold-purchasable items, False = producible items.
        available_only: True = only items currently available (official panel
            default); False = include unavailable items with their reason.
    """
    return await _run_js(ctx, game_tools.list_city_production_options_js(
        city_x, city_y, purchase, available_only))


@mcp.tool()
async def get_wonders(ctx: Context[ServerSession, Civ7Context]) -> str:
    """List all built wonders (with city and owner) and natural wonders (with tile locations)."""
    return await _run_js(ctx, game_tools.GET_WONDERS_JS)


@mcp.tool()
async def get_religion(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Get religion status for all players: pantheon, beliefs, holy city, and majority religion."""
    return await _run_js(ctx, game_tools.GET_RELIGION_JS)


@mcp.tool()
async def get_trade_routes(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int = -1,
) -> str:
    """List active trade routes for a player: origin, destination, imports, and export yields."""
    return await _run_js(ctx, game_tools.get_trade_routes_js(player_id))


@mcp.tool()
async def get_notifications(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int = -1,
) -> str:
    """List pending notifications and turn blockers for a player: type, message, severity, blocksTurn."""
    return await _run_js(ctx, game_tools.get_notifications_js(player_id))


@mcp.tool()
async def get_milestones(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int = -1,
) -> str:
    """Get age progression milestones and per-player legacy path scores."""
    return await _run_js(ctx, game_tools.get_milestones_js(player_id))


@mcp.tool()
async def search_api(
    ctx: Context[ServerSession, Civ7Context],
    object_expr: str,
    pattern: str,
) -> str:
    """Search a game API object's prototype chain for members matching a regex pattern.

    Example: search_api("Game", "turn") — finds turn-related properties/methods.
    """
    return await _run_js(ctx, game_tools.search_api_js(object_expr, pattern))


@mcp.tool()
async def autoplay(
    ctx: Context[ServerSession, Civ7Context],
    action: str,
    turns: int = 10,
    observe_as: int = -1,
) -> str:
    """Start or stop FireTuner-style autoplay.

    action='start' begins autoplay for *turns* turns observing as *observe_as* player ID.
    action='stop' halts autoplay.
    """
    return await _run_js(ctx, game_tools.autoplay_js(action, turns, observe_as))


@mcp.tool()
async def end_turn(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Send the turn-complete command to the game. Turn advances asynchronously."""
    return await _run_js(ctx, game_tools.END_TURN_JS)


# ---------------------------------------------------------------------------
# Action tools (action_tools — write/verify patterns)
# ---------------------------------------------------------------------------

@mcp.tool()
async def scan_todos(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Audit every pending todo for the local player in one call.

    Returns turn status, end-turn blocking type, all notifications with hints,
    idle units, and warnings (research idle / pending stories). Run at turn
    start AND before finish_turn.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.scan_todos(run_js)


@mcp.tool()
async def game_notes(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "list",
    text: str = "",
    note_id: int = 0,
    turn: int = 0,
) -> str:
    """Persistent cross-turn notes (plans, targets, countdowns, assignments).

    Long games outlive the context window: write down anything you must not
    forget and it survives compaction. Notes are stored in a local JSON file
    and echoed back in every scan_todos response under "gameNotes".

    action:
      list (default) - list all notes
      add            - add a note (text required; optional turn = current turn)
      update         - replace a note's text (note_id + text required)
      remove         - delete one note (note_id required)
      clear          - delete all notes
    """
    act = (action or "list").strip().lower()
    try:
        if act == "add":
            note = game_notes_store.add_note(text, turn or None)
            return json.dumps({"ok": True, "note": note, "total": len(game_notes_store.list_notes())}, ensure_ascii=False)
        if act == "update":
            note = game_notes_store.update_note(note_id, text, turn or None)
            if note is None:
                return json.dumps({"ok": False, "error": f"no note with id {note_id}"}, ensure_ascii=False)
            return json.dumps({"ok": True, "note": note}, ensure_ascii=False)
        if act == "remove":
            if not game_notes_store.remove_note(note_id):
                return json.dumps({"ok": False, "error": f"no note with id {note_id}"}, ensure_ascii=False)
            return json.dumps({"ok": True, "removed": note_id, "total": len(game_notes_store.list_notes())}, ensure_ascii=False)
        if act == "clear":
            count = game_notes_store.clear_notes()
            return json.dumps({"ok": True, "cleared": count}, ensure_ascii=False)
        if act == "list":
            notes = game_notes_store.list_notes()
            return json.dumps({"ok": True, "notes": notes, "total": len(notes),
                               "path": str(game_notes_store.notes_path())}, ensure_ascii=False)
        return json.dumps({"ok": False, "error": "unknown action: " + act
                           + " (use list/add/update/remove/clear)"}, ensure_ascii=False)
    except ValueError as e:
        return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"ok": False, "error": f"game_notes failed: {e}"}, ensure_ascii=False)


@mcp.tool()
async def unit_action(
    ctx: Context[ServerSession, Civ7Context],
    unit_id: int,
    action: str,
    x: int = -9999,
    y: int = -9999,
    declare_war: bool = False,
    force: bool = False,
) -> str:
    """Perform a unit action: move, attack, swap, found_city, disperse, fortify, alert, sleep, rest_heal, skip_turn.

    For move/attack/swap/found_city/disperse, provide target x,y.
    For non-targeted ops (fortify/alert/sleep/rest_heal/skip_turn), x/y are ignored.
    Set declare_war=True to allow moves that would start a war.
    L1 guardrails reject known fatal patterns (attacking with civilians or your
    own tile, attacking friendly independents, moving onto an enemy tile,
    assaulting/advancing while heavily wounded, stacking two units on one tile)
    and warn when a commander is unescorted or down.
    Set force=True to override the guards deliberately.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.run_unit_action(run_js, unit_id, action, x, y, declare_war, force)


@mcp.tool()
async def finish_turn(
    ctx: Context[ServerSession, Civ7Context],
    wait_seconds: float = 120.0,
    force: bool = False,
) -> str:
    """End the turn with blocking-aware retry.

    Checks for blocking notifications and idle units before sending turn-complete.
    Also refuses to end the turn while high-value attacks are still available
    (engine-validated low-HP / siege / commander targets) and returns them with
    combat previews; pass force=True to end anyway.
    When TRADITIONS_AVAILABLE blocks and a legal policy change exists, the turn
    is NOT ended and policyProbe is returned - the caller decides whether to
    change policy or call force=True to end the turn past it untouched.
    Waits up to *wait_seconds* for the turn to actually advance.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.finish_turn(run_js, wait_seconds, force)


@mcp.tool()
async def set_city_production(
    ctx: Context[ServerSession, Civ7Context],
    city_x: int,
    city_y: int,
    item: str,
    purchase: bool = False,
    x: int = -9999,
    y: int = -9999,
) -> str:
    """Set a city's production item (BUILD or PURCHASE) with official placement and town guard.

    *item* is the type string (e.g. 'BUILDING_GRANARY', 'UNIT_SETTLER').
    Set purchase=True to buy with gold instead of producing.
    For placement-based items (e.g. districts, walls, Library) provide x,y.
    If a building needs placement and you did not pass x,y, the response
    includes placementOptions with every legal plot's bonuses AND penalties
    (or call building_placement_options beforehand to compare plots).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.set_city_production(run_js, city_x, city_y, item, purchase, x, y)


@mcp.tool()
async def building_placement_options(
    ctx: Context[ServerSession, Civ7Context],
    city_x: int,
    city_y: int,
    item: str,
) -> str:
    """List legal placement plots for a building/district with bonuses and penalties.

    Read-only. For each legal plot returns: coordinates, category
    (urbanDistrict = existing urban plot, developedExpand = expansion onto a
    plot that already has a district, newUrbanPlot = converts an undeveloped
    tile), terrain/feature/resource, netYieldChanges (sum per yield),
    bySource breakdown (BASE / ADJACENCY / NATURAL / WAREHOUSE / CONSTRUCTIBLES /
    WORKERS / CITY_MODIFIERS), adjacency details with plot coords, penalties
    (negative changes), overbuild (building that would be replaced),
    currentTileYields (what the tile produces now), and score (sum of net yield
    changes, sorted best first). Also returns maintenance and the item's
    description. Choose x,y then call set_city_production(city_x, city_y, item,
    x=..., y=...).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.building_placement_options(run_js, city_x, city_y, item)


@mcp.tool()
async def set_research(
    ctx: Context[ServerSession, Civ7Context],
    tree: str,
    node: str = "",
    target: bool = False,
) -> str:
    """Set research target in the tech or civic tree.

    tree is 'tech' or 'civic'. node is the tree node type string (e.g.
    'NODE_TECH_AQ_POTTERY'); leave empty to list current research + available
    nodes. target=True queues a long-term target and keeps your current
    research (the engine ties the target op to switching research, so the tool
    restores the original node if it was switched; see targetStillSet/note in
    the result).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.set_research(run_js, tree, node, target)


@mcp.tool()
async def choose_story(
    ctx: Context[ServerSession, Civ7Context],
    choice_key: str = "",
) -> str:
    """Choose a story event option. Call with no args to list available choices."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.choose_story(run_js, choice_key)


@mcp.tool()
async def check_attributes(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Check available attribute points and purchasable attribute tree nodes for the local player."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.check_attributes(run_js)


@mcp.tool()
async def buy_attribute_node(
    ctx: Context[ServerSession, Civ7Context],
    node: str,
) -> str:
    """Purchase an attribute tree node by its type string (e.g. 'ATTRIBUTE_SCIENCE_1')."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.buy_attribute_node(run_js, node)


@mcp.tool()
async def befriend_independent(
    ctx: Context[ServerSession, Civ7Context],
    independent_id: int = 0,
    action: str = "query",
) -> str:
    """Befriend or interact with an independent power (city-state / encampment).

    action='query' lists available actions; other actions depend on game state.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.befriend_independent(run_js, independent_id, action)


@mcp.tool()
async def respond_diplomacy(
    ctx: Context[ServerSession, Civ7Context],
    action_id: int = 0,
    response: str = "query",
    target_player_id: int = -1,
) -> str:
    """Respond to a pending diplomatic action, proposal, or first-meet greeting.

    action='query' lists pending diplomacy (incl. pendingFirstMeets); provide
    action_id + response='accept'/'reject'/'support' to act on an event, or
    response='first_meet_friendly'/'first_meet_neutral'/'first_meet_unfriendly'
    with target_player_id (the metPlayer from query) to greet a newly met civ.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.respond_diplomacy(run_js, action_id, response, target_player_id)


@mcp.tool()
async def promote_commander(
    ctx: Context[ServerSession, Civ7Context],
    unit_id: int,
    promotion: str = "",
    discipline: str = "",
) -> str:
    """Promote a commander unit with a selected promotion and discipline.

    Call with just unit_id to list available promotions and disciplines.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.promote_commander(run_js, unit_id, promotion, discipline)


@mcp.tool()
async def change_government(
    ctx: Context[ServerSession, Civ7Context],
    government: str = "",
) -> str:
    """Change the government type. Call with no args to list available governments."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.change_government(run_js, government)


@mcp.tool()
async def change_tradition(
    ctx: Context[ServerSession, Civ7Context],
    tradition: str = "",
    action: str = "query",
) -> str:
    """Adopt or change a tradition. action='query' lists available traditions and slots."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.change_tradition(run_js, tradition, action)


@mcp.tool()
async def manage_crisis_policy(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    policy: str = "",
) -> str:
    """Query crisis policies (with full detail) or activate/deactivate one.

    action='query' lists available + active crisis policies (name, description,
    modifiers) with slot counts; 'activate'/'deactivate' slot a policy via the
    official CHANGE_TRADITION operation.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.manage_crisis_policy(run_js, action, policy)


@mcp.tool()
async def manage_peace_deal(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    other_player_id: int = -1,
    item_id: int = -1,
    give_from: str = "local",
    item_type: str = "",
    item_index: int = -1,
) -> str:
    """Respond to another player's peace deal and modify the negotiation chips.

    action='query' lists pending deals, their current items, and the possible
    chips (cities/gold/influence) each side can offer. Then 'remove_item' (with
    item_id from items) / 'add_item' (give_from=local|other,
    item_type=cities|gold|influence, item_index from possibleItems) to revise
    the chips, and 'propose' to send the counter-offer — or 'accept'/'reject'
    to answer the deal as-is.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.manage_peace_deal(
        run_js, action, other_player_id, item_id, give_from, item_type, item_index)


@mcp.tool()
async def combat_preview(

    ctx: Context[ServerSession, Civ7Context],
    unit_id: int,
    x: int,
    y: int,
) -> str:
    """Preview the combat outcome for attacking with *unit_id* at tile (x, y) before committing."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.combat_preview(run_js, unit_id, x, y)


@mcp.tool()
async def expand_city_tiles(
    ctx: Context[ServerSession, Civ7Context],
    city_x: int,
    city_y: int,
    x: int = -9999,
    y: int = -9999,
    expand: bool = False,
) -> str:
    """Expand or contract a city's borders to/from tile (x, y).

    expand=True to add the tile; expand=False to remove it.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.expand_city_tiles(run_js, city_x, city_y, x, y, expand)


@mcp.tool()
async def city_growth_options(
    ctx: Context[ServerSession, Civ7Context],
    city_x: int,
    city_y: int,
) -> str:
    """One-call resolver for the NEW_POPULATION todo.

    Reports whether this city has growth pending (and which of your cities do),
    the LEGAL rural expansion candidates (engine-offered fixed list: only these
    plots are expandable this growth), and the specialist slots (capacity,
    blocked state, yield + maintenance deltas). Rural -> expand_city_tiles;
    specialist -> assign_specialist.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.city_growth_options(run_js, city_x, city_y)


@mcp.tool()
async def assign_specialist(
    ctx: Context[ServerSession, Civ7Context],
    city_x: int,
    city_y: int,
    x: int,
    y: int,
) -> str:
    """Assign one specialist to an urban-tile slot (NEW_POPULATION choice b).

    The slot MUST come from city_growth_options(specialistSlots) - arbitrary
    tiles are rejected by the engine. Assigns via the official
    PlayerOperations.ASSIGN_WORKER operation, with post-send verification.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.assign_specialist(run_js, city_x, city_y, x, y)


@mcp.tool()
async def army_overview(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Full army snapshot in one call.

    Every unit (commanders first, most wounded first) with HP%, moves,
    attacks remaining, activity state; plus summary counts, needs-orders unit
    IDs, unescorted commanders, and downed/respawning units.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.army_overview(run_js)


@mcp.tool()
async def get_civ_overview(ctx: Context[ServerSession, Civ7Context]) -> str:
    """One-screen comparison of every alive major player.

    Per player: cities, population, military/civilian/commander counts,
    science / culture / production / gold / influence / happiness per turn,
    gold balance, known capital coordinates (only when revealed), war status
    with you, and whether you have met them. Sorted by science.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await _run_js(ctx, game_tools.get_civ_overview_js())


@mcp.tool()
async def settle_site_options(
    ctx: Context[ServerSession, Civ7Context],
    unit_id: int = -1,
    x: int = -9999,
    y: int = -9999,
    count: int = 3,
) -> str:
    """List the game's OWN recommended settlement sites (same as the map overlay).

    Backed by player.AI.getBestSettleLocationsForSettler - the exact API the
    game uses when a settler is selected. Each site includes the AI's factors,
    fresh water / resource / water flags, distance to nearest own city,
    distance to nearest KNOWN enemy city, and path length from the settler.
    Sites adjacent to ocean water or a navigable river are disallowed by the
    house rule: they are filtered out of sites (see disallowedSites) and
    found_city rejects them.

    Pass unit_id (a settler) or an x,y origin.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.settle_site_options(run_js, unit_id, x, y, count)


@mcp.tool()
async def unit_orders_suggest(
    ctx: Context[ServerSession, Civ7Context],
    unit_id: int = 0,
) -> str:
    """ADVISORY ONLY: suggest orders for idle units; never executes anything.

    Scouting: discoveries within 6 of scout units (with path length), and
    unrevealed tiles within 8 of your settlements (send the nearest unit).
    Combat: engine-validated ranged fire windows, isolated enemies, low-HP
    (<=40%) targets in reach, your wounded (<40%) inside enemy range (retreat
    OR kill the threat), intruders inside your borders, enemy SIEGE units
    within 3 of a city center, commander promotions (prefer attack discipline
    / +5 combat commendation), enemies on river tiles, enemies holding city
    centers or walled/fortified tiles, hostile-independent recon units
    (pathfinders/scouts), undefended cities, endangered settlers, and
    nearbyHostileVillages: hostile independent-power village/settlement
    positions within 16 engine tiles of any own settlement (god view, including
    unrevealed tiles flagged revealed:false - handle them as the model sees fit:
    combat, diplomacy or befriending, and scout unrevealed positions first);
    nearbyHostileUnits: enemy units within 16 tiles summarized only as total +
    unrevealedCount + count by unit type.

    unit_id=0 covers the whole army; pass a unit id to scope the report.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.unit_orders_suggest(run_js, unit_id)


@mcp.tool()
async def scan_discoveries(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Scan for discoverable items on the map: goody huts, natural wonders, and other interactables."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.scan_discoveries(run_js)


@mcp.tool()
async def assign_resource(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    resource_x: int = -9999,
    resource_y: int = -9999,
    city_x: int = -9999,
    city_y: int = -9999,
) -> str:
    """List, assign, unassign, or swap resources between cities.

    action='query' lists unassigned resources; 'assign'/'unassign' need resource
    and city coordinates; 'swap' needs two resource coordinates.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.assign_resource(run_js, action, resource_x, resource_y, city_x, city_y)


@mcp.tool()
async def manage_queue(
    ctx: Context[ServerSession, Civ7Context],
    city_x: int,
    city_y: int,
    action: str = "list",
    index: int = 0,
    to_index: int = 0,
) -> str:
    """List, cancel, or reorder items in a city's production queue.

    action='list' shows the queue; 'cancel' removes item at *index*;
    'move' swaps items at *index* and *to_index*; 'move_to' moves item
    from *index* to *to_index* shifting other items.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.manage_queue(run_js, city_x, city_y, action, index, to_index)


@mcp.tool()
async def upgrade_unit(
    ctx: Context[ServerSession, Civ7Context],
    unit_id: int,
) -> str:
    """Upgrade a unit to its next tier (requires friendly territory, gold, and movement points).

    Checks pre-conditions via canStart, sends the upgrade request, and returns
    the new unit ID (which may change after upgrade). Common failure causes:
    not in friendly territory, insufficient gold, or no upgrade path available.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.upgrade_unit(run_js, unit_id)


@mcp.tool()
async def age_transition(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    arg1: str = "",
    arg2: str = "",
    arg3: str = "",
) -> str:
    """Manage age transition choices: select civ, memento, dedication cards, capital, and finish.

    action='query' lists available choices; 'select_civ'/'select_memento'/'add_card'/
    'remove_card'/'use_effect'/'mark_completed'/'select_capital' modify selections;
    'finish' completes all choices and advances the age.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.age_transition(run_js, action, arg1, arg2, arg3)


@mcp.tool()
async def choose_city_state_bonus(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    bonus_type: str = "",
) -> str:
    """Query or select a city-state suzerain bonus.

    action='query' lists available bonuses; 'select' chooses one (bonus_type from query).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.choose_city_state_bonus(run_js, action, bonus_type)


@mcp.tool()
async def choose_pantheon(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    belief_type: str = "",
) -> str:
    """Query or found a pantheon.

    action='query' lists available beliefs; 'found' founds a pantheon (belief_type from query).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.choose_pantheon(run_js, action, belief_type)


@mcp.tool()
async def choose_golden_age(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    golden_age_type: str = "",
) -> str:
    """Query or choose a golden age.

    action='query' lists available golden ages; 'choose' selects one (golden_age_type from query).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.choose_golden_age(run_js, action, golden_age_type)


@mcp.tool()
async def city_capture_choice(
    ctx: Context[ServerSession, Civ7Context],
    city_x: int,
    city_y: int,
    action: str = "query",
    directive: int = 0,
) -> str:
    """Query or choose city capture outcome (liberate/keep/raze).

    action='query' lists available options for the city at (city_x, city_y);
    'choose' executes directive (0=liberate_founder, 1=liberate_previous, 2=keep, 3=raze).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.city_capture_choice(run_js, city_x, city_y, action, directive)


@mcp.tool()
async def choose_religion(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query_religions",
    type_arg: str = "",
    custom_name: str = "",
) -> str:
    """Found a religion or add a belief.

    action='query_religions' lists available religions; 'query_beliefs' lists addable beliefs;
    'found' founds a religion (type_arg=religion_type); 'add_belief' adds a belief (type_arg=belief_type).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.choose_religion(run_js, action, type_arg, custom_name)


@mcp.tool()
async def make_trade_route(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    unit_id: int = 0,
    target_x: int = 0,
    target_y: int = 0,
) -> str:
    """Query or establish a trade route with a trader unit.

    action='query' lists valid destinations for the trader (unit_id);
    'start' establishes a route to (target_x, target_y).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.make_trade_route(run_js, action, unit_id, target_x, target_y)


@mcp.tool()
async def declare_war(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int,
    formal: bool = False,
) -> str:
    """Declare war on another player. Set formal=True for a formal declaration (if available)."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.declare_war(run_js, player_id, formal)


@mcp.tool()
async def denounce(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int,
    military: bool = False,
) -> str:
    """Denounce another player. Set military=True for a military denunciation."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.denounce(run_js, player_id, military)


@mcp.tool()
async def manage_war_support(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    target_player_id: int = -1,
    war_id: int = -1,
) -> str:
    """Query or manage war support for the local player.

    action='query' lists ongoing wars (warId, isInitiator, mySide,
    supportingPlayers, opposingPlayers, warSupport). action='support' backs
    YOUR side and action='oppose' backs the other side (the engine SubType is
    picked automatically from isInitiator); explicit action='support_initiator'
    / 'support_defender' choose the side directly. action='preview' previews
    war support for declaring war on target_player_id.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.manage_war_support(
        run_js, action,
        target_player_id if target_player_id is not None and target_player_id >= 0 else None,
        war_id if war_id is not None and war_id >= 0 else None,
    )


@mcp.tool()
async def lookup_node(
    ctx: Context[ServerSession, Civ7Context],
    node: str,
) -> str:
    """Look up a tech, civic, or progression tree node by name and return its hash and details."""
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.lookup_node(run_js, node)


@mcp.tool()
async def manage_notification(
    ctx: Context[ServerSession, Civ7Context],
    notification_id: int = -9999,
    action: str = "list",
    type_filter: str = "",
) -> str:
    """List, view, dismiss, or activate a single notification; dismiss_all / silence advisors (requires a game).

    Uses the official Game.Notifications API: find(id) is the only per-id
    lookup; getMessage/getSummary/getSeverity read detail; dismiss(id) closes;
    activate(id) opens the handler panel. getIdsForPlayer returns ComponentID
    objects; the numeric id is .id (official: Notifications.ltp L140-177,
    panel-notification-train.js L549/L596/L604).

    Args:
        notification_id: Numeric notification id (.id from list mode).
        action: "list" (default, all notifications + summaries),
                "view" (full detail of one notification),
                "dismiss" (close one — marks ADVISOR_WARNING notifications
                VIEWED first so repeatable warnings respect their cooldown),
                "activate" (open its panel),
                "dismiss_all" (close every matching notification, re-scanning
                up to 12 rounds to catch ones that regenerate; use type_filter
                to limit e.g. "TRADITIONS_AVAILABLE"),
                "silence_advisors" (permanently disable advisor warnings via
                tutorialLevel=0 — use when an advisor warning regenerates every
                turn and the underlying issue cannot be fixed), or
                "unsilence_advisors" (restore advisor warnings).
        type_filter: Optional substring of the notification type name used by
                action="dismiss_all" (e.g. "TRADITIONS_AVAILABLE" or "ADVISOR_WARNING").
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.manage_notification(run_js, notification_id, action, type_filter)


@mcp.tool()
async def resettle_migrant(
    ctx: Context[ServerSession, Civ7Context],
    unit_id: int,
    city_x: int = -9999,
    city_y: int = -9999,
    x: int = -9999,
    y: int = -9999,
) -> str:
    """Resettle a migrant unit into the settlement whose territory it stands in (requires a game).

    Without x,y: lists the legal resettle plots offered by
    Game.UnitCommands.canStart(unitId, UnitCommandTypes.RESETTLE, {}, false)
    (Plots + ConstructibleTypes, official model-place-population.js L115-139).
    With x,y: sends UnitCommandTypes.RESETTLE {X, Y} (official
    interface-mode-acquire-tile.js commitPlot L303-314) and reads the unit back:
    a resettled migrant is consumed (gone). The migrant must be inside a
    city/town territory; passing city_x/city_y verifies that the city under
    the unit matches.

    Args:
        unit_id: The migrant unit id.
        city_x, city_y: Optional settlement center coordinates to verify the unit stands in its territory.
        x, y: Legal plot to resettle into (omit to list legal plots first).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.resettle_migrant(run_js, unit_id, city_x, city_y, x, y)


@mcp.tool()
async def place_great_work(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "list",
    great_work_index: int = -1,
    source_city_x: int = -9999,
    source_city_y: int = -9999,
    dest_city_x: int = -9999,
    dest_city_y: int = -9999,
    dest_building: str = "",
) -> str:
    """List archived great works and great-work building slots, or move/place one (requires a game).

    action='list' returns archived works (greatWorkIndex) and every city's
    great-work buildings with their slots (occupied/empty) — official
    model-great-works.js L120-215. action='place' sends PlayerOperationTypes.
    MOVE_GREAT_WORK with {Player1, GreatWorkIndex, DestinationCity (numeric
    city id), DestinationBuilding (constructible type), plus SourceCity when
    moving a work already placed in another city} — official L272-327 — then
    re-lists to verify the destination slot.

    Args:
        action: "list" (default) or "place".
        great_work_index: GreatWorkIndex from action='list' (for place).
        source_city_x, source_city_y: Source city when moving a work already placed in a city (omit for archived works).
        dest_city_x, dest_city_y: Destination city center coordinates (for place).
        dest_building: Optional destination building type or name; omit to pick the first building with an empty slot.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.place_great_work(
        run_js, action, great_work_index, source_city_x, source_city_y,
        dest_city_x, dest_city_y, dest_building,
    )


@mcp.tool()
async def pillage(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    unit_id: int = 0,
    x: int = -9999,
    y: int = -9999,
) -> str:
    """Pillage an improvement with a unit (requires a game).

    action='query' lists the pillageable plots for the unit; action='pillage'
    pillages the plot at (x, y) from that list (official:
    interface-mode-pillage-base.js — canStart({}) returns result.Plots,
    sendRequest takes {X, Y}).

    Args:
        action: "query" (default) or "pillage".
        unit_id: Unit that performs the pillage.
        x, y: Plot coordinates (for action="pillage", from query results).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.pillage(run_js, action, unit_id, x, y)


@mcp.tool()
async def choose_syncretism(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "query",
    choice_type: str = "",
    civ_id: str = "",
) -> str:
    """Query or make a syncretism choice during age transition (requires a game).

    action='query' lists the available civ choices per category
    (INFRASTRUCTURE / UNITS / SELF) plus the current choice; action='choose'
    submits one using the id value from the query list (official:
    syncretism-screen-model.js — Game.Unlocks.getSyncreticCivUnlocksForChoice
    for options, {CivilizationType} argument for the request).

    Args:
        action: "query" (default) or "choose".
        choice_type: INFRASTRUCTURE, UNITS, or SELF (for action="choose").
        civ_id: The id value from the query list (for action="choose").
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.choose_syncretism(run_js, action, choice_type, civ_id)


@mcp.tool()
async def find_village_center(
    ctx: Context[ServerSession, Civ7Context],
    player_id: int,
) -> str:
    """Find a city-state / independent power's real settlement tiles (requires a game).

    Returns the capital (Districts[0] location) and every IMPROVEMENT_VILLAGE /
    IMPROVEMENT_ENCAMPMENT tile from the player's constructibles, plus
    relationship and level with the local player (official:
    city-banner-manager.js L156-176, Independents.ltp L46-60,
    panel-player-diplomacy.js L559-576).

    Args:
        player_id: The independent power / city-state player ID (from
                   get_game_state or befriend_independent).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.find_village_center(run_js, player_id)


@mcp.tool()
async def scan_units(
    ctx: Context[ServerSession, Civ7Context],
    x: int,
    y: int,
    radius: int = 3,
    include_hidden: bool = False,
) -> str:
    """Snapshot every unit within a radius of (x, y), grouped by player (requires a game).

    Battle-turn staple: one call returns all nearby friend/foe units with ID,
    type, coordinates, distance, remaining HP (+ %), moves, and
    commander/combat flags; each group is marked local / at-war / independent.

    Args:
        x, y: Center coordinates.
        radius: Plot radius (0-12, default 3).
        include_hidden: Include units on unrevealed tiles (default False).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.scan_units(run_js, x, y, radius, include_hidden)


@mcp.tool()
async def scan_tiles(
    ctx: Context[ServerSession, Civ7Context],
    x: int,
    y: int,
    radius: int = 3,
) -> str:
    """Snapshot every revealed tile within a radius of (x, y) (requires a game).

    Each tile: distance, terrain / feature / resource, fresh-water / river /
    impassable / water flags, and owning city + player when claimed. Use for
    picking expansion plots, improvement sites, or reading a battlefield.

    Args:
        x, y: Center coordinates.
        radius: Plot radius (0-8, default 3).
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.scan_tiles(run_js, x, y, radius)


@mcp.tool()
async def plot_distances(
    ctx: Context[ServerSession, Civ7Context],
    origins: str,
    targets: str,
) -> str:
    """Batch engine plot distances between origin and target coordinates (requires a game).

    Returns GameplayMap.getPlotDistance for every origin x target pair - a
    read-only fact helper (no move recommendation) for comparing candidate
    tiles with enemies/objectives without execute_js loops.

    Args:
        origins: Comma-separated "x,y" list, e.g. "40,14;40,15".
        targets: Comma-separated "x,y" list, e.g. "37,15;38,13".
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.plot_distances(run_js, origins, targets)


@mcp.tool()
async def threat_tiles(
    ctx: Context[ServerSession, Civ7Context],
    tiles: str,
) -> str:
    """Read-only threat facts for candidate tiles from revealed enemies (requires a game).

    For each tile: terrain/water/impassable/owner, nearest enemy engine
    distance, enemies that can reach it next turn (max(moves, baseMoves) +
    attack range), and whether it is in their current attack range. Lists
    at-war majors and HOSTILE/at-war independent powers. Facts only - it does
    not pick or order a move.

    Args:
        tiles: Comma-separated "x,y" list, e.g. "40,14;40,15;41,15".
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.threat_tiles(run_js, tiles)


@mcp.tool()
async def list_upgradable(
    ctx: Context[ServerSession, Civ7Context],
    action: str = "list",
) -> str:
    """Scan the local player's whole army for available upgrades (requires a game).

    action='list' (default) reports every unit with an upgrade path: target
    type, gold cost, and canStart verdict with FailureReasons (friendly
    territory / gold / kills). action='upgrade_all' upgrades every unit that
    currently passes the check — canStart re-validates gold before each unit,
    so the batch stops naturally when the treasury runs dry.
    """
    async def run_js(code: str) -> str:
        return await _run_js(ctx, code)
    return await action_tools.list_upgradable(run_js, action)


# ---------------------------------------------------------------------------
# Camera / UI / file tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def look_at(
    ctx: Context[ServerSession, Civ7Context],
    x: int,
    y: int,
) -> str:
    """Point the game camera at tile (x, y). Pairs well with screenshot."""
    return await _run_js(ctx, game_tools.look_at_js(x, y))


@mcp.tool()
async def execute_js_file(
    ctx: Context[ServerSession, Civ7Context],
    path: str,
) -> str:
    """Read a JavaScript file from *path* and execute it in the game's debug context."""
    try:
        code = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        return f"ERROR: cannot read {path}: {e}"
    return await _run_js(ctx, code)


@mcp.tool()
async def reload_ui(ctx: Context[ServerSession, Civ7Context]) -> str:
    """Reload the game UI (re-fetches JS/CSS). Database/module-cache changes still need a game restart."""
    return await _run_js(ctx, game_tools.RELOAD_UI_JS)


@mcp.tool()
async def preflight_mod(
    ctx: Context[ServerSession, Civ7Context],
    module_path: str,
) -> str:
    """Preflight-test a JS module import against the running game.

    Starts a cache-busted dynamic import, waits, then polls the result.
    Returns the module's exports on success or the error message on failure.
    """
    raw = await _run_js(ctx, game_tools.preflight_mod_js_start(module_path))
    if raw.startswith("ERROR:"):
        return raw
    await asyncio.sleep(2)
    return await _run_js(ctx, game_tools.PREFLIGHT_MOD_POLL_JS)


@mcp.tool()
def list_saves() -> str:
    """List local Civ 7 save files (newest first). Checks both Firaxis and Documents save directories."""
    return game_tools.list_saves()


@mcp.tool()
def read_game_logs(
    name: str = "",
    tail_lines: int = 100,
    grep: str = "",
) -> str:
    """Read Civ 7 game logs.

    Call with no args to list available logs. Provide *name* to read a log's
    tail; *grep* filters lines case-insensitively; *tail_lines* sets the count.
    """
    return game_tools.read_log(name, tail_lines, grep)


@mcp.tool()
async def render_map(
    ctx: Context[ServerSession, Civ7Context],
    save_path: str = "",
    tile_px: int = 12,
) -> str:
    """Render the game map as a PNG image (hex-staggered tiles with legend).

    Dumps the map via JS, renders to PNG with terrain/biome colors, owner
    outlines, city circles, and unit triangles. If *save_path* is empty the
    PNG is returned inline; otherwise it is written to that path.
    """
    raw = await _run_js(ctx, game_tools.MAP_DUMP_JS)
    if raw.startswith("ERROR:"):
        return raw
    try:
        dump = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        return f"ERROR: invalid map dump: {e}"
    if "error" in dump:
        return json.dumps(dump)
    png = game_tools.render_map_png(dump, tile_px)
    if save_path:
        Path(save_path).write_bytes(png)
        return f"Map rendered to {save_path} ({len(png)} bytes)"
    return Image(data=png, format="png")  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------

@mcp.tool()
def help() -> str:
    """Show all available tools with brief descriptions."""
    return _HELP_TEXT


# ---------------------------------------------------------------------------
# Static text
# ---------------------------------------------------------------------------

_HELP_TEXT = """\
Civ7 MCP Debug Server — Tool Reference
======================================

LOW-LEVEL
  execute_js(code)                     Execute arbitrary JavaScript in the game
  screenshot(save_path, max_width)     Capture a screenshot of the game window
  execute_js_file(path)                Execute a JS file in the game context
  reload_ui()                          Reload the game UI (JS/CSS re-fetch)

GAME STATE QUERIES
  get_game_state(sections)             Overall state: overview/players/cities/units/map
  get_screen()                         Current screen composition and buttons
  describe_screen()                    Human-readable screen description
  press_button(caption)                Press a UI button by caption text
  list_civs_and_units()                All civilizations with cities and units
  get_players()                        Major players with diplomatic status
  get_citystates()                     Independent powers / city-states
  get_age()                            Current age and progression
  get_continents()                     Continents with cities and players
  get_continent_size()                 Size stats per continent
  get_map_resources(include_locations) Resource counts by type on the map
  get_player_resources(player_id)      Resources owned by a player
  get_tile(x, y)                       Full detail for one map tile
  get_city(x, y)                       Deep detail for a city
  get_units_at(x, y)                   All units on a tile
  scan_units(x, y, radius, include_hidden)  Units within radius, grouped by player
  scan_tiles(x, y, radius)             Tiles within radius: terrain/resource/owner
  plot_distances(origins, targets)     Batch engine plot distances (read-only)
  threat_tiles(tiles)                  Enemy reach / attack-range facts per tile (read-only)
  get_victory_progress()               Victory progress and legacy paths
  get_diplomacy()                      Diplomatic relationships
  get_tech_civics(player_id)           Tech and civic tree state
  get_yields(player_id)                Per-turn net yields
  get_city_production(player_id)       City production queues
  list_city_production(city_x, city_y, purchase, available_only)
                                       Everything a city CAN produce (buildings/wonders/units/projects)
  get_wonders()                        Built and natural wonders
  get_religion()                       Religion status for all players
  get_trade_routes(player_id)          Active trade routes
  get_notifications(player_id)         Pending notifications and blockers
  manage_notification(id, action, type_filter)  List/view/dismiss/activate, dismiss_all, silence advisors
  resettle_migrant(unit_id, city_x, city_y, x, y)  List legal plots or resettle a migrant (RESETTLE)
  place_great_work(action, great_work_index, ..., dest_building)  List/move great works (MOVE_GREAT_WORK)
  get_milestones(player_id)            Age progression milestones
  search_api(object_expr, pattern)     Search game API for members by regex

MAP / CAMERA
  reveal_map(scope)                    Reveal map tiles (human/all/player_id)
  look_at(x, y)                        Point camera at a tile
  render_map(save_path, tile_px)       Render the map as a PNG image

TURN / AUTOMATION
  scan_todos()                         Audit all pending todos in one call
  unit_action(unit_id, action, x, y)   Move/fortify/attack/skip a unit
  finish_turn(wait_seconds)            End turn with blocking-aware retry
  end_turn()                           Send turn-complete command
  autoplay(action, turns, observe_as)  Start/stop autoplay

PRODUCTION / RESEARCH
  set_city_production(city_x, city_y, item, purchase, x, y)  Set city production
  manage_queue(city_x, city_y, action, index, to_index)      Manage production queue
  set_research(tree, node, target)     Set tech/civic research target
  lookup_node(node)                    Look up a tree node by name

ATTRIBUTES / GOVERNMENT
  check_attributes()                   Check attribute points and nodes
  buy_attribute_node(node)             Purchase an attribute node
  change_government(government)        Change government type
  change_tradition(tradition, action)  Adopt or change a tradition
  manage_crisis_policy(action, policy) Query/activate/deactivate crisis policies

DIPLOMACY / WAR
  befriend_independent(independent_id, action)  Befriend independent powers
  respond_diplomacy(action_id, response, target_player_id)  Respond to diplomacy (incl. first-meet)
  declare_war(player_id, formal)                Declare war
  denounce(player_id, military)                 Denounce a player
  manage_war_support(action, target_player_id, war_id)  Manage war support
  manage_peace_deal(action, player_id, item, from_side, amount, target, item_id)  Respond to peace deals with chip modification

COMBAT
  combat_preview(unit_id, x, y)        Preview combat outcome
  promote_commander(unit_id, promotion, discipline)  Promote a commander
  upgrade_unit(unit_id)                Upgrade a unit to its next tier
  list_upgradable(action)              List upgradable units / upgrade all
  city_capture_choice(city_x, city_y, action, directive)  Choose city capture outcome

AGE TRANSITION
  age_transition(action, arg1, arg2, arg3)  Manage age transition choices

RELIGION
  choose_pantheon(action, belief_type)   Query or found a pantheon
  choose_religion(action, type_arg, custom_name)  Found religion or add belief

CITY MANAGEMENT
  expand_city_tiles(city_x, city_y, x, y, expand)  Expand/contract city borders
  assign_resource(action, resource_x, resource_y, city_x, city_y)  Assign resources
  choose_city_state_bonus(action, bonus_type)  Choose suzerain bonus
  make_trade_route(action, unit_id, target_x, target_y)  Establish trade route

CELEBRATIONS
  choose_golden_age(action, golden_age_type)  Query or choose a golden age

EXPLORATION
  scan_discoveries()                   Scan for goody huts and interactables

STORIES
  choose_story(choice_key)             Choose a story event option

UTILITIES
  list_saves()                         List local save files
  read_game_logs(name, tail_lines, grep)  Read game logs
  preflight_mod(module_path)           Test a JS module import
  help()                               Show this help text

RESOURCES
  civ7://status                        Connection status and diagnostics
  civ7://api-library                   In-game JavaScript API reference

TIP: Call scan_todos() at turn start and before finish_turn() to audit
all pending work. Use get_status (resource) to diagnose connection issues.
"""


_API_LIBRARY = """\
Civ7 In-Game JavaScript API Reference
=====================================

GLOBAL OBJECTS
  Game                Turn, age, maxTurns, getTurnDate()
                      Diplomacy: hasMet(a,b), getWarData(a,b)
                      Notifications: getIdsForPlayer, getSummary, getTypeName
                      VictoryManager: getVictoryProgress()
                      AgeProgressManager: getCurrentAgeProgressionPoints(),
                        getMaxAgeProgressionPoints(), isMilestoneComplete(hash)
                      IndependentPowers: getIndependentPlayerIDAt(x,y),
                        independentName(id), isIndependentEncampment(id),
                        getIndependentHostility(id, majorId)
                      CityStates: hasBeenChosen(type), getBonusType(type)
                      UnitOperations: canStartAny(playerId)
  GameContext          localPlayerID, sendTurnComplete(), hasSentTurnComplete()
  GameInfo             Database lookups: .Units, .Techs, .Civics, .Buildings,
                        .Constructibles, .Resources, .Yields, .Terrains,
                        .Biomes, .Features, .Continents, .Governments,
                        .Ages, .Victories, .AgeProgressionMilestones, .Beliefs
                        Each has .lookup(hash) and is iterable.
  GameplayMap          getGridWidth(), getGridHeight(),
                        getTerrainType(x,y), getBiomeType(x,y),
                        getFeatureType(x,y), getResourceType(x,y),
                        getContinentType(x,y), getOwner(x,y),
                        isWater(x,y), isImpassable(x,y), isLake(x,y),
                        isFreshWater(x,y), isNaturalWonder(x,y),
                        isRiver(x,y), isNavigableRiver(x,y),
                        getRiverName(x,y), getElevation(x,y)
  Players              getAliveMajorIds(), getAliveIndependentIds(),
                        getAliveIds(), get(id), isAlive(id)
  Player               civilizationFullName, leaderName, leaderType,
                        isHuman, team, isTurnActive,
                        Treasury: goldBalance
                        Cities: getCities(), getCapital()
                        Units: getUnits()
                        Techs: getResearching(), getResearched(), getTurnsLeft()
                        Culture: getResearching(), getResearched(),
                          getGovernmentType()
                        Diplomacy: isAtWarWith(other), getRelationshipLevelName(other),
                          getRelationshipLevel(other), willMoveStartWar(...)
                        Resources: getResources(), getCountResourcesToAssign(),
                          getCountImportedResources(), getCityIDAssigned(plotId)
                        Stats: getNetYield(yieldHash)
                        Religion: hasPantheon(), getPantheons(), hasCreatedReligion(),
                          getReligionName(), getBeliefs(), hasHolyCity(),
                          getHolyCityName(), getReligionInMajorityOfCities()
                        LegacyPaths: getScore(pathType), getEnabledLegacyPaths(),
                          getCompletedLegacyPaths()
                        Stories: getNumPendingMet()
  City                 name, location {x,y}, population, isCapital, isTown,
                        isOriginalCapital, isBeingRazed, isDistantLands,
                        urbanPopulation, ruralPopulation
                        Yields: getNetYield(yieldHash)
                        Growth: turnsUntilGrowth, currentFood, growthRate
                        Happiness: netHappinessPerTurn, hasUnrest, turnsOfUnrest
                        BuildQueue: isEmpty, currentProductionTypeHash,
                          currentTurnsLeft, getPercentComplete(hash), getQueue()
                        Constructibles: getIds()
                        getConnectedCities()
  Unit                 id {id}, type, typeName, name, location {x,y},
                        isCombat, isCommanderUnit, isEmbarked, isFortified,
                        isAutomated, canMove, hasMoved, activityType,
                        armyId {id}
                        Health: damage
                        Movement: movementMovesRemaining, maxMoves
                        Experience: getLevel, getPromotions()
  Constructibles       get(id) -> {type, typeName, complete, damaged, location}
  Cities               get(cityId) -> City
  Units                get(unitId) -> Unit
  UI                   isInGame(), reloadUI(), Player.getFirstReadyUnit()
  Camera               lookAtPlot(x, y)
  Autoplay             setTurns(n), setReturnAsPlayer(id),
                        setObserveAsPlayer(id), setActive(bool)
  Locale               compose(string) — localize a game string
  Visibility           revealAllPlots(playerId)
  WorldBuilder         MapPlots.setAllRevealed(playerId, bool)
  Notifications        activate(notificationId)
  Game.Diplomacy       getWarData(a, b) -> {warName, ...}

INPUT ACTION STATUSES
  InputActionStatuses.START, .FINISH — used for engine-input button presses

UNIT ACTIVITY TYPES
  UnitActivityTypes.NONE (0), .AWAKE (1), .HOLD, .SLEEP, .HEAL, etc.

END-TURN BLOCKING TYPES
  EndTurnBlockingTypes.NONE (0) — clear to end turn
"""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    global _host, _port
    parser = argparse.ArgumentParser(description="Civ7 MCP Debug Server")
    parser.add_argument("--host", "-H", default="127.0.0.1")
    parser.add_argument("--port", "-p", type=int, default=4318)
    parser.add_argument("--transport", "-t", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--http-port", type=int, default=8080)
    args = parser.parse_args()
    _host = args.host
    _port = args.port
    if args.transport == "streamable-http":
        mcp.run(transport="streamable-http", host="0.0.0.0", port=args.http_port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
