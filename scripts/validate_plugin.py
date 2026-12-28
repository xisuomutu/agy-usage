"""严格插件清单、构建产物与纯本地离线合规自检脚本。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ALLOWED_PLUGIN_JSON_KEYS = {
    "name",
    "displayName",
    "description",
    "version",
    "logo",
    "suggestedPrompts",
    "author",
    "homepage",
    "repository",
    "disabled",
}

FORBIDDEN_DIRS = ("skills", "agents", "rules")
MAX_HTML_BYTES = 10 * 1024 * 1024
EXTERNAL_URL_TAG_RE = re.compile(
    r"""<(?:script|link|img|iframe|source)\b[^>]*?\b(?:src|href)\s*=\s*["']https?://""",
    re.IGNORECASE,
)


def validate_plugin(plugin_dir: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    # 1. 禁止裁剪目录
    for d in FORBIDDEN_DIRS:
        if (plugin_dir / d).exists():
            errors.append(f"存在禁止目录（按裁剪边界严禁创建）: {d}/")

    # 2. plugin.json 严格校验
    pj_path = plugin_dir / "plugin.json"
    if not pj_path.is_file():
        errors.append("缺少 plugin.json")
    else:
        try:
            pj = json.loads(pj_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"plugin.json JSON 解析失败: {exc}")
            pj = {}
        unknown_keys = set(pj.keys()) - ALLOWED_PLUGIN_JSON_KEYS
        if unknown_keys:
            errors.append(f"plugin.json 存在未允许的顶级字段: {sorted(unknown_keys)}")
        if pj.get("name") != "agy-usage":
            errors.append(f"plugin.json name 必须为 agy-usage，实际: {pj.get('name')!r}")
        if pj.get("displayName") != "用量统计":
            errors.append(f"plugin.json displayName 必须为 用量统计，实际: {pj.get('displayName')!r}")
        logo = pj.get("logo")
        if logo:
            logo_path = plugin_dir / logo
            if not logo_path.is_file():
                errors.append(f"plugin.json logo 指向的文件不存在: {logo}")

    # 3. mcp_config.json 校验
    mcp_path = plugin_dir / "mcp_config.json"
    if not mcp_path.is_file():
        errors.append("缺少 mcp_config.json")
    else:
        try:
            mc = json.loads(mcp_path.read_text(encoding="utf-8"))
            servers = mc.get("mcpServers")
            if not isinstance(servers, dict) or "agy-usage" not in servers:
                errors.append("mcp_config.json 缺少 mcpServers.agy-usage")
        except Exception as exc:
            errors.append(f"mcp_config.json JSON 解析失败: {exc}")

    # 4. hooks.json 校验
    hooks_path = plugin_dir / "hooks.json"
    if not hooks_path.is_file():
        errors.append("缺少 hooks.json")
    else:
        try:
            hk = json.loads(hooks_path.read_text(encoding="utf-8"))
            obs = hk.get("agy-usage-observer")
            if not isinstance(obs, dict):
                errors.append("hooks.json 缺少 agy-usage-observer")
            else:
                for ev in ("SessionStart", "PreInvocation", "PostInvocation", "Stop"):
                    if not isinstance(obs.get(ev), list) or not obs[ev]:
                        errors.append(f"hooks.json 缺少 {ev}")
                for ev in ("PreToolUse", "PostToolUse"):
                    grp = obs.get(ev)
                    if not isinstance(grp, list) or not grp or "matcher" not in grp[0]:
                        errors.append(f"hooks.json {ev} 格式不符合分组 matcher 规范")
                raw_hooks = hooks_path.read_text(encoding="utf-8")
                if "uv run" in raw_hooks:
                    errors.append("hooks.json 严禁使用 uv run 冷启动")
        except Exception as exc:
            errors.append(f"hooks.json JSON 解析失败: {exc}")

    if not (plugin_dir / "hooks" / "probe.cjs").is_file():
        errors.append("缺少 hooks/probe.cjs")

    # 5. dist/app.html 与 dist/sidecar.html 单文件校验
    html_path = plugin_dir / "dist" / "app.html"
    if not html_path.is_file():
        errors.append("缺少构建产物 dist/app.html")
    else:
        raw_bytes = html_path.read_bytes()
        if len(raw_bytes) == 0:
            errors.append("dist/app.html 为空文件")
        elif len(raw_bytes) > MAX_HTML_BYTES:
            errors.append(f"dist/app.html 超出 10 MiB 上限: {len(raw_bytes)} bytes")
        html_text = raw_bytes.decode("utf-8", errors="replace")
        if EXTERNAL_URL_TAG_RE.search(html_text):
            errors.append("dist/app.html 检测到外部 http(s) 资源引用")
        for forbidden_store in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
            if forbidden_store in html_text:
                errors.append(f"dist/app.html 检测到禁止的浏览器存储 API: {forbidden_store}")
        if "用量统计" not in html_text:
            errors.append("dist/app.html 缺少主标题「用量统计」")

    # 5b. 原生 Sidecar 配置与前端产物校验（负责 Aux Pane 右侧辅助面板会话隔离）
    sidecar_json_path = plugin_dir / "sidecars" / "usage_pane" / "sidecar.json"
    if not sidecar_json_path.is_file():
        errors.append("缺少 sidecars/usage_pane/sidecar.json")
    else:
        try:
            sc = json.loads(sidecar_json_path.read_text(encoding="utf-8"))
            if sc.get("has_web_ui") is not True:
                errors.append("sidecar.json has_web_ui 必须为 true")
            if sc.get("display_name") != "用量统计":
                errors.append(f"sidecar.json display_name 必须为 用量统计，实际: {sc.get('display_name')!r}")
            perms = sc.get("agent_permissions") or {}
            if perms.get("allows_user_interactions") is not False:
                errors.append("sidecar.json agent_permissions.allows_user_interactions 必须为 false（纯只读）")
            views = (sc.get("ui_config") or {}).get("views")
            if not isinstance(views, list) or not views:
                errors.append("sidecar.json 缺少 ui_config.views")
            else:
                aux_views = [v for v in views if isinstance(v, dict) and v.get("entrypoint") == "SIDECAR_UI_ENTRYPOINT_AUX_PANE"]
                if not aux_views:
                    errors.append("sidecar.json 缺少 SIDECAR_UI_ENTRYPOINT_AUX_PANE 入口")
                elif aux_views[0].get("title") != "用量统计":
                    errors.append(f"sidecar.json aux_pane 入口 title 必须为 用量统计，实际: {aux_views[0].get('title')!r}")
        except Exception as exc:
            errors.append(f"sidecar.json JSON 解析失败: {exc}")

    sidecar_html_path = plugin_dir / "dist" / "sidecar.html"
    if not sidecar_html_path.is_file():
        errors.append("缺少构建产物 dist/sidecar.html")
    else:
        raw_sc = sidecar_html_path.read_bytes()
        if len(raw_sc) == 0:
            errors.append("dist/sidecar.html 为空文件")
        elif len(raw_sc) > MAX_HTML_BYTES:
            errors.append(f"dist/sidecar.html 超出 10 MiB 上限: {len(raw_sc)} bytes")
        sc_text = raw_sc.decode("utf-8", errors="replace")
        if '<script src="/preload.js"></script>' not in sc_text:
            errors.append('dist/sidecar.html 缺少 <script src="/preload.js"></script>')
        if EXTERNAL_URL_TAG_RE.search(sc_text):
            errors.append("dist/sidecar.html 检测到外部 http(s) 资源引用")
        for forbidden_store in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
            if forbidden_store in sc_text:
                errors.append(f"dist/sidecar.html 检测到禁止的浏览器存储 API: {forbidden_store}")
        if "用量统计" not in sc_text:
            errors.append("dist/sidecar.html 缺少主标题「用量统计」")

    # 6. 合规源码扫描：AST 检查所有非 docstring 运行时字符串，禁止读写 ~/.gemini/config/config.json
    import ast

    for py_file in (plugin_dir / "src").rglob("*.py"):
        src_text = py_file.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src_text, filename=str(py_file))
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant) and isinstance(node.body[0].value.value, str):
                    docstring_nodes.add(id(node.body[0].value))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
                if "config.json" in node.value.lower():
                    errors.append(f"源码运行时字符串提及敏感文件 config.json: {py_file.relative_to(plugin_dir)}")
    for js_file in [plugin_dir / "hooks" / "probe.cjs", *(plugin_dir / "ui" / "src").rglob("*.ts")]:
        if js_file.is_file():
            txt = js_file.read_text(encoding="utf-8", errors="replace")
            if "config.json" in txt.lower():
                errors.append(f"前端/Hook 源码提及敏感文件 config.json: {js_file.relative_to(plugin_dir)}")

    # 7. 确认已彻底移除模型额度与 agy CLI 依赖（100% 纯本地离线）
    if (plugin_dir / "src" / "agy_usage" / "quota").exists():
        errors.append("存在已裁剪的 src/agy_usage/quota/ 目录")
    for fname in ("quotaCompact.ts", "quotaPanel.ts"):
        if (plugin_dir / "ui" / "src" / "components" / fname).exists():
            errors.append(f"存在已裁剪的前端额度组件: {fname}")

    return errors, warnings


def main() -> int:
    plugin_dir = Path(__file__).resolve().parents[1]
    errors, warnings = validate_plugin(plugin_dir)
    for w in warnings:
        print(f"[WARN] {w}")
    for e in errors:
        print(f"[ERROR] {e}")
    if errors:
        print(f"FAILED: {len(errors)} error(s), {len(warnings)} warning(s)")
        return 1
    print(f"PASSED: 0 errors, {len(warnings)} warning(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
