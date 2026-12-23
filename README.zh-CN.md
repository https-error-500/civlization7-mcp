# Civ7 MCP

[English](README.md) | 简体中文

> **Fork 说明：** 本 fork 基于上游 [ghost-ng/FiretunerTerminal](https://github.com/ghost-ng/FiretunerTerminal)，在其上增加了一整套单人游戏动作、顾问与护栏 MCP 工具。MCP 服务器从原来的 39 个工具扩展到 **91 个工具**（保留上游 39 个 + 新增 52 个游戏操作工具）。完整改动见 [CHANGELOG.md](CHANGELOG.md)。本mcp仍处于内测阶段，尽管本人已经让ai玩了一段时间，但仍可能存在各种bug，请谨慎使用！

这是一个为《文明 7》调试端口打造的好用终端，因为游戏自带的 FireTuner 终端实在太简陋了。

## 为什么做这个

《文明 7》自带 FireTuner 调试控制台，可以通过 JavaScript 直接操作游戏引擎——但原版界面没有命令历史、不支持多行、复制文本也有问题。所以这里做了一个真正顺手的终端，后来又在 MCP 服务器上扩展出了让 AI Agent 通过确定性工具玩文明 7 的完整工具层。

![终端界面](assets/terminal.png)

## 协议简介

FireTuner 使用 TCP 4318，消息是二进制长度前缀 + 类型 + 以 `\0` 结尾的文本：

**发送命令：**
```
[4 字节：长度，小端]
[4 字节：type=3，小端]
[CMD:65535:{你的 JavaScript}\0]
```

**接收响应：**
```
[4 字节：长度，小端]
[4 字节：type=3，小端]
[{result}\0]
```

## 特性

- **命令历史**：上下方向键
- **多行编辑**：自动检测未闭合的括号/引号并续行
- **可用的复制/粘贴**：选中后 Ctrl+C
- **多标签页**：不同实验使用不同会话
- **会话日志**：自动保存到磁盘
- **自动重连**：游戏重启后自动连回
- **JSON 美化**：响应格式化展示
- **MCP 服务器**：让 Claude / Cursor / Codex 等 AI Agent 直接操作和查询游戏（本 fork 扩展到 91 个工具，包含完整的建城、生产、单位、研究、政策、外交、通知、顾问与护栏能力）

## 安装

### Windows

```powershell
git clone https://github.com/https-error-500/civlization7-mcp.git
cd civlization7-mcp

python -m venv venv
.\venv\Scripts\Activate.ps1

pip install -r requirements.txt
pip install --no-deps -e .
```

### Linux / macOS

```bash
git clone https://github.com/https-error-500/civlization7-mcp.git
cd civlization7-mcp

python3 -m venv venv
source venv/bin/activate

pip install -r requirements.txt
pip install --no-deps -e .
```

## 开启 FireTuner

编辑 `AppOptions.txt`，把 `EnableTuner` 设为 `1`：

**Windows：** `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VII\AppOptions.txt`

```
EnableTuner 1
```

修改后重启游戏。

## 终端用法

```bash
# Windows（激活 venv 后）
python -m civ7_terminal

# Linux/Mac
python3 -m civ7_terminal
```

直接输入 JavaScript 回车执行，未闭合括号/引号会自动进入多行模式；`Ctrl+Enter` 强制换行。最后一行表达式会作为返回值输出。

## 快捷键

| 按键 | 功能 |
|---|---|
| Enter | 执行命令（语法未闭合时自动续行） |
| Ctrl+Enter | 强制换行 |
| Up/Down | 命令历史 |
| Ctrl+C | 复制 / 取消 |
| Ctrl+L | 清屏 |
| Ctrl+T | 新建标签页 |
| Ctrl+W | 关闭标签页 |
| Ctrl+D | 退出 |
| Tab | 补全 API 方法/属性 |

## 自动补全

Tab 补全数据来自游戏 source map 提取的类型信息（18 个全局对象、40 个子对象、507 个方法、232 个属性），详见 [TYPE_REFERENCE.md](TYPE_REFERENCE.md)。

```bash
# 自动探测 Steam 游戏目录并提取类型
python -m civ7_terminal.extract_types

# 手动指定游戏目录
python -m civ7_terminal.extract_types --game-dir "/path/to/Sid Meier's Civilization VII"
```

会生成 `completions.json`，游戏更新后重新执行即可。

## JavaScript API 参考

[`API_LIBRARY.md`](API_LIBRARY.md) 是社区整理的文明 7 调试控制台 JavaScript API 速查，覆盖 `GameplayMap`、`Players`、`Game`、城市、单位、外交等。MCP 资源 `civ7://api-library` 也会直接返回这份文档。

## MCP 服务器（AI Agent 接入）

### 运行

```bash
# stdio（默认，用于 Claude Desktop / Cursor / Claude Code / Codex）
python -m civ7_terminal.mcp_server

# Streamable HTTP（远程访问或多客户端）
python -m civ7_terminal.mcp_server --transport streamable-http --http-port 8080
```

MCP 服务器与终端 UI 是独立进程，可以同时运行。

### Claude Code / Cursor 配置

复制 [`examples/mcp-venv.json`](examples/mcp-venv.json)（使用 venv）或 [`examples/mcp-global.json`](examples/mcp-global.json)（全局 Python）到项目根目录的 `.mcp.json`，修改其中的路径即可。Linux/Mac 下把 `venv/Scripts/python.exe` 改成 `venv/bin/python`。

也可以全局添加：

```bash
claude mcp add --transport stdio --scope user civ7 -- /path/to/civlization7-mcp/venv/Scripts/python.exe -m civ7_terminal.mcp_server
```

### Codex 配置

```powershell
# Windows venv
codex mcp add civ7 -- "C:\path\to\civlization7-mcp\venv\Scripts\python.exe" -m civ7_terminal.mcp_server
```

```bash
# Linux/macOS venv
codex mcp add civ7 -- /path/to/civlization7-mcp/venv/bin/python -m civ7_terminal.mcp_server

# 全局安装 Python
codex mcp add civ7 -- python -m civ7_terminal.mcp_server
```

用 `codex mcp get civ7` 验证，然后开新会话。

### Claude Desktop 配置

```json
{
  "mcpServers": {
    "civ7": {
      "command": "/path/to/civlization7-mcp/venv/Scripts/python.exe",
      "args": ["-m", "civ7_terminal.mcp_server"],
      "env": {
        "PYTHONPATH": "/path/to/civlization7-mcp"
      }
    }
  }
}
```

### AI Agent 可用的工具

原版查询/自动化工具全部保留，例如：

- `execute_js(code)`、`get_game_state(sections?)`、`describe_screen()`、`get_screen()`、`press_button(caption)`、`render_map(...)`、`reveal_map(scope?)`、`look_at(x, y)`、`screenshot(...)`
- `get_players()`、`list_civs_and_units()`、`get_citystates()`、`get_continents()`、`get_continent_size()`、`get_age()`、`get_map_resources(...)`、`get_player_resources(...)`
- `get_tile(x, y)`、`get_units_at(x, y)`、`get_city(x, y)`（本 fork 增加城市/区域防御 HP 与围城状态）
- `get_tech_civics(player_id)`（本 fork 增加 `completed` / `availableNow` / `researchedOrAvailable` 以及分层可研究节点详情）
- `get_diplomacy()`、`get_victory_progress()`、`get_milestones(...)`、`get_yields(...)`、`get_city_production(...)`、`get_wonders()`、`get_religion()`、`get_trade_routes(...)`、`get_notifications(...)`
- `search_api(...)`、`autoplay(...)`、`end_turn()`、`execute_js_file(...)`、`preflight_mod(...)`、`reload_ui()`、`list_saves()`、`read_game_logs(...)`、`help()`
- 资源：`civ7://status`、`civ7://api-library`

### Fork 新增：游戏动作、顾问与护栏工具（52 个）

所有动作 JS 载荷都对照官方 UI 实现（代码注释带文件与行号），执行动作采用“发送 → 等待 → 读回验证”模式。

**回合循环与扫描**
- `scan_todos`：回合待办一次性审计：阻塞通知、闲置单位、提示、`gameNotes`、自动附加 `unitAdvice` 顾问报告。
- `finish_turn`：检查阻塞/闲置单位，回合结束前拦截高价值攻击机会；等待新回合并返回审计结果。`force=True` 可跳过攻击检查，并在不更换政策的情况下越过 `TRADITIONS_AVAILABLE` 阻塞。
- `unit_orders_suggest`：只读顾问报告（攻击机会、威胁、侦察、晋升、战略记分卡、生产问题、16 格内敌对独立势力村庄等）。
- `scan_units`、`scan_tiles`、`scan_discoveries`、`combat_preview`、`army_overview`、`get_civ_overview`、`city_growth_options`、`settle_site_options`、`find_village_center`、`plot_distances`、`threat_tiles`、`game_notes`

**单位与战斗**
- `unit_action`：合并 move / attack / swap / found_city / disperse / fortify / alert / sleep / rest_heal / skip_turn
- `upgrade_unit`、`promote_commander`、`pillage`、`resettle_migrant`、`place_great_work`、`list_upgradable`

**城市、生产与资源**
- `set_city_production`、`list_city_production`、`manage_queue`、`building_placement_options`（选址收益/减益/越建/评分/最优位置）、`expand_city_tiles`、`assign_specialist`、`assign_resource`

**科技、市政、政策、宗教、属性与时代**
- `set_research`、`choose_story`、`lookup_node`、`check_attributes`（节点内联描述与修正器效果）、`buy_attribute_node`、`change_government`、`change_tradition`、`manage_crisis_policy`、`choose_city_state_bonus`、`choose_pantheon`、`choose_golden_age`、`choose_religion`、`choose_syncretism`、`age_transition`

**外交、通知与其他动作**
- `befriend_independent`、`respond_diplomacy`、`declare_war`、`denounce`、`manage_war_support`（`support`/`oppose` 相对我方；另有显式 `support_initiator`/`support_defender`）、`manage_peace_deal`、`make_trade_route`、`city_capture_choice`、`manage_notification`（`list`/`view`/`dismiss`/`activate`/`dismiss_all` 可按 `type_filter` 过滤）

**L1 护栏（`civ7_terminal/guardrails.py`）**
- `run_unit_action` 执行前检查：拦截非战斗单位攻击、攻击己方格、攻击友好独立势力（实际交战时放行）、直接移动到敌方单位格、重伤单位（HP<50）攻击/推进、同回合目标格占用冲突；对指挥官落单发出警告；护栏失败时 fail-open 并带 `guardWarning`。所有拦截可用 `force=True` 覆盖。
- 行动后检查指挥官护卫情况，报告落单/倒下。

**顾问行为**
- `scan_todos.unitAdvice` 每回合自动计算，不依赖模型记得调用；`topSuggestions` 按优先级排序、去重、最多 5 条。
- 只给中性事实：16 格内敌对独立势力村庄位置（上帝视角；未探明会提示先派侦察兵探明），16 格内敌方单位只给总数与分兵种数量；侦察目标必须路径可达；过滤平民/商人攻击目标；攻城单位按 `UNIT_CLASS_SIEGE` 标签判定；空生产队列城市提示（城镇跳过）。
- 房规：`found_city` 禁止在相邻海洋或可航行河流的地块建城；`settle_site_options` 会过滤掉这类站点。

**验证、修复与诊断**
- 写操作会等待并读回状态，返回 `verified` / `executed`；攻击同时校验防御者、攻击者与城市/区域防御 HP。
- `set_research(target=true)` 若引擎切换当前研究会自动还原；`assign_resource` 使用官方数字城市 ID / Location 索引参数，修复资源类型/名称解析并读回验证；`change_tradition` 支持满槽换政策说明与 `canSwap`；`promote_commander` 检查前置晋升；`rest_heal` 失败附带诊断字段。
- `get_tech_civics` 拆分 `completed` / `availableNow` / `researchedOrAvailable`。

**日志与持久笔记**
- 每次 MCP 调用记录为 JSONL：`logs/mcp_YYYY-MM-DD.jsonl`（字段 `ts`、`tool`、`args`、`elapsedMs`、`ok`、`turn`、`result`、`error`）。设置 `CIV7_MCP_LOG=0` 关闭；`CIV7_MCP_LOG_DIR` 修改目录。
- `game_notes` 将跨回合笔记保存在 `game_notes.json`（可用 `CIV7_NOTES_PATH` 覆盖路径），每次 `scan_todos` 自动回显 `gameNotes`。

更详细的改动列表见 [CHANGELOG.md](CHANGELOG.md)。

### 演示

<video src="assets/civ7mcp.mp4" controls width="100%"></video>

### 实时 UI 迭代（无需重启游戏）

MCP 桥接暴露了 `UI.reloadUI()`，Agent 可以修改 mod 的 JS/CSS/图标后直接在运行中的游戏里热重载验证，无需重启游戏；数据库和模块缓存类改动仍需重启。

### 示例：Agent 查询实时游戏

Agent 可以直接调用 `execute_js` 或使用封装好的工具，例如获取地图尺寸：

```
> execute_js('GameplayMap.getGridWidth() + "x" + GameplayMap.getGridHeight()')
84x54
```

或使用 `get_game_state()` / `get_players()` / `scan_todos()` / `unit_orders_suggest()` 等结构化工具。

## CLI 选项

```
--host, -H     FireTuner 主机（默认 127.0.0.1）
--port, -p     FireTuner 端口（默认 4318）
--session-dir  会话日志目录（默认 ./sessions）
```

## 环境要求

- Python 3.10+
- 《文明 7》已开启调试端口
- 就这些

## 许可证

随便用。
