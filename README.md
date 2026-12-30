<div align="center">
  <img src="assets/logo.svg" alt="用量统计 Logo" width="88" height="88" />
  <h1>用量统计（<code>agy-usage</code>）</h1>
  <p>面向 Antigravity 桌面端的纯本地离线、只读 Token 用量、上下文窗口与多智能体（Fleet）统计观测插件。</p>
  <p>
    <a href="https://github.com/xisuomutu/agy-usage/actions/workflows/ci.yml"><img src="https://github.com/xisuomutu/agy-usage/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <a href="https://github.com/xisuomutu/agy-usage/releases"><img src="https://img.shields.io/github/v/release/xisuomutu/agy-usage?label=Release" alt="Latest Release" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/github/license/xisuomutu/agy-usage?label=License" alt="MIT License" /></a>
  </p>
</div>

- **零模型上下文污染**：全部 MCP 工具与入口均声明 `visibility: ["app"]`，不会进入模型上下文。
- **双视图分工**：右侧辅助面板按会话严格隔离展示当前会话统计，左侧全页视图以单页形式汇总跨项目历史与当日消耗。
- **纯本地只读 & 零后台轮询**：仅在本地解析对话轨迹与轻量 Hook 计时日志，按需事件触发刷新，不发起任何外部网络请求。

---

## 目录

- [界面预览](#界面预览)
  - [左侧全局总览（跨会话单页）](#左侧全局总览跨会话单页)
  - [右侧辅助面板（当前会话与智能体团队）](#右侧辅助面板当前会话与智能体团队)
- [核心功能](#核心功能)
  - [1. 右侧辅助面板（当前会话）](#1-右侧辅助面板当前会话)
  - [2. 左侧全局总览（跨会话单页）](#2-左侧全局总览跨会话单页)
- [架构与目录结构](#架构与目录结构)
- [环境要求](#环境要求)
- [安装与启用](#安装与启用)
  - [推荐：让 Antigravity AI 一键帮你安装](#推荐让-antigravity-ai-一键帮你安装)
  - [手动安装步骤](#手动安装步骤)
- [开发与验证](#开发与验证)
  - [前端构建（修改 `ui/` 后）](#前端构建修改-ui-后)
  - [测试与插件自检](#测试与插件自检)
- [数据与隐私](#数据与隐私)

---

## 界面预览

### 左侧全局总览（跨会话单页）

支持时间范围切换（`近 7 天` / `近 30 天` / `近一年`）、非对称 Bento 核心指标、近一年滚动日历 Token 消耗热力图、近 7 天趋势、Token 占比（按类型 / 按项目）、独占一行的今日 Token 消耗专栏（三环形图 + 项目与会话消耗）、按项目分组的会话总览以及本地索引缓存管理。

<p align="center">
  <img src="assets/preview-global.png" alt="用量统计左侧全局总览界面" width="100%" />
</p>

### 右侧辅助面板（当前会话与智能体团队）

按当前打开会话自动隔离展示核心指标、7 类 Token 组成、当前上下文窗口进度与智能体团队统计（自动汇总子智能体、Swarm 成员及分支问题，零重复计费）。

<p align="center">
  <img src="assets/preview-sidecar.png" alt="用量统计右侧辅助面板界面" width="440" />
</p>

---

## 核心功能

### 1. 右侧辅助面板（当前会话）
打开任意运行中或历史会话时自动锁定并展示该会话数据（存在多智能体协作或分支问题时自动合并家族总账且不重复计费）：
- **核心指标**：团队成员数 / 分支问题数徽章、总消耗 Token、今日消耗 Token、工具调用次数、缓存命中率、累计模型耗时（总计与均值）。
- **Token 组成**：实付新增输入、缓存读取、模型输出，以及按 7 类内容拆分的占比条（悬停单向高亮对应图例）。
- **当前上下文窗口**：按模型实际有效上限展示已用 Token 与百分比、首轮静态基座估算、上下文占比(估算)，支持 `/compact` 后即时回落。
- **智能体团队统计**：自动展示多智能体成员及分支问题（`分支问题` 独立徽章）的消耗占比条与主/子拓扑树（含模型、步数、计费占比、缓存命中率与上下文进度）。

### 2. 左侧全局总览（跨会话单页）
- **时间范围筛选**：支持 `近 7 天`、`近 30 天`、`近一年` 一键滑动切换，联动更新下方汇总指标与占比图。
- **非对称 Bento 核心指标**：总计费 Token(含删除会话，附输入 / 缓存读 / 输出构成条)、今日消耗 Token(含删除会话)、平均缓存命中率、活跃与连续使用天数。
- **Token 消耗热力图**：近一年滚动日历形态热力图（由浅至深分级配色、跨年自动标注 `YYYY年1月`、含未来日期占位与已删除会话历史用量，悬停查看当日明细）。
- **趋势与占比图**：
  - **近 7 天 Token 趋势**：按日展示缓存读取与新增输入/输出，点击柱条查看当日明细。
  - **Token 占比(估算)**：支持在 **`按类型`** 与 **`按项目`** 两种环形图视角间滑动切换。
- **今日 Token 消耗专栏**：独占一行展示今日总览，包含三组独立环形图（`输入 / 缓存 / 输出占比`、`按类型占比(估算)`、`按项目占比`）以及按项目折叠的 **`项目与会话消耗`** 卡片列表（按 `Token用量 ↓` 排序，附缓存命中率与上下文进度条）。
- **会话总览**：按项目分组展示全部会话（自动同步 Antigravity 会话命名，分支问题自动并入所属父会话），支持按 `最近使用` / `Token 总量` 排序。
- **本地索引缓存管理**：集成在主界面底部，支持查看数据目录、分片/已索引会话数与缓存占用，以及一键清空本地索引缓存（不会删除原始对话轨迹，且保留已删除会话的历史用量归档）。

---

## 架构与目录结构

- **右侧辅助面板（Aux Pane）**：由本地只读 Sidecar（`agy_usage.sidecar_server`，仅绑定 `127.0.0.1`，`allows_user_interactions: false`）驱动，加载自包含单文件 `dist/sidecar.html`。
- **左侧全局总览（Global）**：由本地 Stdio MCP Server（`agy_usage.server`）驱动，加载自包含单文件 `dist/app.html`。
- **轻量旁路探针**：`hooks/probe.cjs` 在会话生命周期仅以 `O(1)` 追加单行 JSONL 计时日志，严格 fail-open。
- **本地索引存储**：64 分片原子 JSON 缓存（FNV-1a 分片 + 防抖合批 + 临时文件原子替换），落盘于 `~/.gemini/antigravity/plugin-data/agy-usage/`。

```text
.
├── .github/workflows/          # GitHub Actions CI 自动体检与 Tag 自动发版
├── plugin.json                 # 插件清单
├── mcp_config.json             # 左侧全局视图 Stdio MCP Server 配置
├── hooks.json                  # 生命周期轻量计时探针配置
├── assets/                     # 插件图标（logo.svg）与界面预览图
├── dist/                       # 预构建单文件前端产物（app.html / sidecar.html）
├── docs/contracts.md           # 架构与数据契约说明
├── hooks/probe.cjs             # 零依赖 Node.js Hook 探针
├── sidecars/usage_pane/        # 右侧辅助面板 Sidecar 清单
├── src/agy_usage/              # Python 后端（核心解析引擎、分支问题归属、64 分片存储、MCP/Sidecar 服务）
├── ui/                         # TypeScript 前端源码与单文件打包脚本
├── scripts/validate_plugin.py  # 插件清单与构建产物合规自检脚本
├── tests/                      # 单元测试与端到端集成测试
├── LICENSE                     # MIT 开源协议
├── pyproject.toml
└── uv.lock
```

---

## 环境要求

- **Antigravity 桌面端**
- **[uv](https://docs.astral.sh/uv/)**：用于创建 Python 3.12+ 虚拟环境并运行后端服务（唯一运行时依赖：`mcp`）
- **Node.js**（推荐）：用于运行 `hooks/probe.cjs` 记录精确计时与工作区事件（预构建 `dist/*.html` 已随仓库提供，普通使用无需前端编译；即使未安装 `node`，探针也会 fail-open 不影响对话）

---

## 安装与启用

### 推荐：让 Antigravity AI 一键帮你安装

直接复制下面这段话发送给 Antigravity 对话中的 AI，即可自动完成环境检查、安装方式确认、下载、虚拟环境初始化、合规校验与启用引导：

```text
请帮我下载并安装 Antigravity 插件「用量统计（agy-usage）」，并引导我启用生效。我明确同意拉取该仓库并安装其 Python 运行依赖。请按以下步骤执行：

1. 检查前置环境：确认本机已安装 `git` 与 `uv`（以及可选的 `node`，用于轻量 Hook 计时）。如果缺少 `uv`，请先告诉我安装方法并等待我确认后再继续；如果仅缺少 `node`，提醒我即可，可继续安装。
2. 询问我选择哪种安装方式（先简洁说明以下两种方式的区别，等我选择后再执行下载）：
   - 方式 A（推荐，免配置，适合直接使用）：直接克隆到 Antigravity 全局插件目录，无需修改任何配置文件。
     - Windows：`%USERPROFILE%\.gemini\config\plugins\agy-usage`
     - macOS / Linux：`~/.gemini/config/plugins/agy-usage`
   - 方式 B（适合本地开发、魔改代码或不想放在默认系统盘目录）：克隆到我指定的任意本地目录（例如 `.../agy-usage`），并通过编辑 `~/.gemini/config/plugins.json`（Windows 为 `%USERPROFILE%\.gemini\config\plugins.json`，需保存为 UTF-8 无 BOM）中的 `entries` 引用该目录；若 `plugins.json` 已存在，必须保留原有配置并在 `entries` 中合并追加，不要覆盖已有内容。
   - 确认方式与目标目录后，若目录尚不存在则执行 `git clone https://github.com/xisuomutu/agy-usage.git` 到最终目录；若目标目录已存在，先向我确认是否执行 `git pull` 更新。
3. 初始化后端虚拟环境：进入上述最终插件根目录，执行 `uv sync` 创建 `.venv/` 并安装运行依赖。
4. 运行自检验证：在插件根目录执行 `uv run --offline --no-sync python scripts/validate_plugin.py`，确认输出 `PASSED: 0 errors`。
5. 引导我启用生效（注意：不要手动修改 `~/.gemini/config/config.json`）：
   - 按实际安装目录名 `<dir>`（默认即 `agy-usage`）给我提供插件管理页直达链接 `[用量统计](customization://<dir>)`；
   - 提醒我若界面暂未识别到新插件目录，先完全退出并重启 Antigravity 桌面端，然后在「Plugins（插件）」页确认开启「用量统计」；
   - 告诉我开启后可从左侧导航栏打开「用量统计」全局总览，以及在任意会话右侧栏点击 `+` 打开当前会话统计面板。
```

---

### 手动安装步骤

#### 1. 克隆插件并挂载到 Antigravity（二选一）

- **方式 A：直接克隆到全局插件目录（推荐，免配置）**

  **Windows（PowerShell）**：
  ```powershell
  mkdir "$env:USERPROFILE\.gemini\config\plugins" -Force
  cd "$env:USERPROFILE\.gemini\config\plugins"
  git clone https://github.com/xisuomutu/agy-usage.git agy-usage
  ```

  **macOS / Linux**：
  ```bash
  mkdir -p ~/.gemini/config/plugins
  cd ~/.gemini/config/plugins
  git clone https://github.com/xisuomutu/agy-usage.git agy-usage
  ```

- **方式 B：克隆到任意目录，并通过 `plugins.json` 引用（适合本地开发）**
  1. 将仓库克隆到你选择的本地目录（例如 `git clone https://github.com/xisuomutu/agy-usage.git agy-usage`）。
  2. 编辑 `~/.gemini/config/plugins.json`（Windows 为 `%USERPROFILE%\.gemini\config\plugins.json`，需保存为 **UTF-8 无 BOM**）：
     ```json
     {
       "entries": [
         {
           "path": "/path/to/parent-dir",
           "include_only": ["agy-usage"]
         }
       ]
     }
     ```

#### 2. 在插件最终目录初始化后端虚拟环境

由于 `mcp_config.json` 与 `sidecar.json` 默认以 `--offline --no-sync` 启动以确保极速离线响应、避免启动超时，**请务必进入插件最终存放的根目录后执行一次 `uv sync`** 创建 `.venv/`：

```bash
cd agy-usage
uv sync
```

> - 请在确定好最终目录后再执行 `uv sync`（若后续移动了插件文件夹，请在移动后的目录重新执行一次 `uv sync` 刷新虚拟环境路径）。
> - 若在无网络环境使用本地已缓存的依赖，可执行 `uv sync --offline`。

#### 3. 启用与打开

1. 重启 Antigravity 桌面端，在左侧 **`Plugins`（插件）** 中确认 **`用量统计`** 已处于启用状态。
2. **左侧全局总览**：直接点击左侧导航栏中的 **`用量统计`**。
3. **右侧当前会话统计**：在任意会话右侧栏点击 **`+`**，选择 **`用量统计`**。

---

## 开发与验证

### 前端构建（修改 `ui/` 后）

```bash
cd ui
npm install          # 首次开发时安装构建依赖
npm run typecheck    # TypeScript 类型检查
npm run build        # 打包 dist/app.html 与 dist/sidecar.html
```

> 仅修改前端代码时，在对应面板内按 `Ctrl + R` 即可刷新生效；修改 Python 后端代码后，需在 **`Plugins`（插件）** 中重新开关插件（**Disable → Enable**）或重启 Antigravity。

### 测试与插件自检

```bash
# 运行全部单元与集成测试
uv run pytest

# 校验插件清单、MCP/Sidecar 配置与单文件构建产物
uv run python scripts/validate_plugin.py
```

---

## 数据与隐私

- 本插件为 **100% 本地只读观测工具**，不上传任何会话内容，不访问外部网络。
- 仅读取 `~/.gemini/antigravity/brain/` 下的本地会话轨迹与宿主本机只读 `ConversationService` 元数据。
- 插件自身索引、设置与已删除会话精简用量归档（`deleted-sessions.v1.json`）均存储在 `~/.gemini/antigravity/plugin-data/agy-usage/`；删除对话后已消耗的 Token 仍会保留在总计费、今日消耗与热力图统计中（仅在会话列表隐藏），清空索引缓存不会影响任何 Antigravity 原始对话记录或已删会话历史用量归档。
