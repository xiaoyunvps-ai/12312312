# -*- coding: utf-8 -*-
"""
OpenMontage 工具桥接器 —— 让前端 UI 直接调用官方 tools/ 里的 Python 工具。

用法（在项目根目录，用 .venv 的 python 执行）：
  python tool_runner.py list                 列出所有工具（name/capability/provider/status）
  python tool_runner.py schema <tool_name>   输出某工具的 input_schema（JSON）
  python tool_runner.py run <tool_name> <inputs.json>   执行工具，输出 ToolResult（JSON）
  python tool_runner.py dryrun <tool_name> <inputs.json> 试运行估价，不产生副作用

说明：所有输出为 JSON，写到 stdout（日志写 stderr），供 app.py 解析。
"""
import sys
import os
import json
import io
import contextlib

# 项目根目录 = 本文件所在目录（app.py 与 tools/ 同目录）
ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _out(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _registry():
    """容错发现所有工具：逐个模块导入，某个模块缺依赖不影响其他工具。"""
    import importlib
    import pkgutil
    from tools.tool_registry import ToolRegistry
    reg = ToolRegistry()
    reg._load_dotenv()
    try:
        pkg = importlib.import_module("tools")
        for mi in pkgutil.walk_packages(pkg.__path__, "tools."):
            if mi.name.endswith(".base_tool") or mi.name.endswith(".tool_registry"):
                continue
            try:
                mod = importlib.import_module(mi.name)
                reg.register_module(mod)
            except Exception:
                # 单个工具模块缺依赖（torch/模型等）时跳过，不影响其它工具
                pass
    except Exception:
        pass
    return reg


def cmd_list():
    reg = _registry()
    tools = []
    for name in sorted(reg.list_all()):
        t = reg.get(name)
        if t is None:
            continue
        try:
            status = t.get_status().value
        except Exception:
            status = "unknown"
        tools.append({
            "name": t.name,
            "capability": getattr(t, "capability", ""),
            "provider": getattr(t, "provider", ""),
            "tier": getattr(t, "tier", "").value if hasattr(getattr(t, "tier", None), "value") else str(getattr(t, "tier", "")),
            "status": status,
            "desc": (getattr(t, "description", "") or (getattr(t, "agent_skills", None) or [""])[0] or "")[:200],
        })
    _out({"ok": True, "count": len(tools), "tools": tools})


def cmd_schema(name):
    reg = _registry()
    t = reg.get(name)
    if t is None:
        _out({"ok": False, "error": f"未知工具: {name}"})
        return
    schema = getattr(t, "input_schema", {}) or {}
    try:
        status = t.get_status().value
    except Exception:
        status = "unknown"
    _out({
        "ok": True,
        "name": name,
        "capability": getattr(t, "capability", ""),
        "provider": getattr(t, "provider", ""),
        "status": status,
        "schema": schema,
        "install": getattr(t, "install_instructions", ""),
        "required": schema.get("required", []),
    })


def _load_inputs(raw):
    try:
        return json.loads(raw)
    except Exception:
        # 支持 @文件路径
        if raw.startswith("@"):
            with open(raw[1:], encoding="utf-8") as f:
                return json.load(f)
        raise ValueError("inputs 不是合法 JSON")


def cmd_run(name, raw):
    reg = _registry()
    t = reg.get(name)
    if t is None:
        _out({"ok": False, "error": f"未知工具: {name}"})
        return
    try:
        inputs = _load_inputs(raw)
    except Exception as e:
        _out({"ok": False, "error": f"参数解析失败: {e}"})
        return
    # 屏蔽 stderr 日志污染 stdout（部分工具 print 调试信息）
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result = t.execute(inputs)
        _out({
            "ok": bool(getattr(result, "success", False)),
            "success": bool(getattr(result, "success", False)),
            "data": getattr(result, "data", {}) or {},
            "artifacts": getattr(result, "artifacts", []) or [],
            "error": getattr(result, "error", None),
            "cost_usd": getattr(result, "cost_usd", 0.0),
            "duration_seconds": getattr(result, "duration_seconds", 0.0),
            "model": getattr(result, "model", None),
        })
    except Exception as e:
        import traceback
        _out({"ok": False, "error": f"执行异常: {e}", "trace": traceback.format_exc()[-800:]})


def cmd_dryrun(name, raw):
    reg = _registry()
    t = reg.get(name)
    if t is None:
        _out({"ok": False, "error": f"未知工具: {name}"})
        return
    try:
        inputs = _load_inputs(raw)
        with contextlib.redirect_stdout(io.StringIO()):
            info = t.dry_run(inputs)
        _out({"ok": True, **info})
    except Exception as e:
        _out({"ok": False, "error": f"试运行失败: {e}"})


def main():
    if len(sys.argv) < 2:
        _out({"ok": False, "error": "用法: tool_runner.py list|schema|run|dryrun [...]"} )
        return
    cmd = sys.argv[1]
    try:
        if cmd == "list":
            cmd_list()
        elif cmd == "schema" and len(sys.argv) >= 3:
            cmd_schema(sys.argv[2])
        elif cmd == "run" and len(sys.argv) >= 4:
            cmd_run(sys.argv[2], sys.argv[3])
        elif cmd == "dryrun" and len(sys.argv) >= 4:
            cmd_dryrun(sys.argv[2], sys.argv[3])
        else:
            _out({"ok": False, "error": f"未知命令或参数不足: {' '.join(sys.argv[1:])}"})
    except Exception as e:
        import traceback
        _out({"ok": False, "error": str(e), "trace": traceback.format_exc()[-800:]})


if __name__ == "__main__":
    main()
