#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""run_store.py — reference-remake 轻量运行目录初始化与 run.json / summary.md 读写工具。"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

SUBDIRS = ("gen", "local", "outputs")


def resolve_default_archive_root() -> Path:
    """默认留档根：优先环境变量 REFERENCE_REMAKE_OUT_ROOT，其次当前工作目录下的 ./runs。"""
    env_root = os.environ.get("REFERENCE_REMAKE_OUT_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return (Path.cwd() / "runs").resolve()


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sanitize_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name.strip())
    cleaned = re.sub(r"\s+", "-", cleaned).strip(".-_")
    return cleaned or "unnamed-task"


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def init_run(
    task_name: str,
    out_root: Optional[Path] = None,
    run_id: Optional[str] = None,
    initial_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """初始化运行目录，创建 gen/ local/ outputs/ 及初始 run.json 与 summary.md。"""
    root = Path(out_root).expanduser().resolve() if out_root else resolve_default_archive_root()
    safe_task = _sanitize_name(task_name)
    rid = run_id.strip() if run_id else f"run-{time.strftime('%Y%m%d-%H%M%S')}"
    run_dir = root / safe_task / rid
    if run_dir.exists():
        raise FileExistsError(f"运行目录已存在，拒绝覆盖: {run_dir}")

    run_dir.mkdir(parents=True, exist_ok=False)
    dirs: Dict[str, str] = {}
    for sub in SUBDIRS:
        p = run_dir / sub
        p.mkdir(parents=True, exist_ok=True)
        dirs[sub] = str(p)

    now = _now_iso()
    record: Dict[str, Any] = {
        "schema_version": "0.1",
        "task_name": task_name,
        "task_slug": safe_task,
        "run_id": rid,
        "run_dir": str(run_dir),
        "created_at": now,
        "updated_at": now,
        "status": "planned",
        "mode": None,
        "series_type": "single",
        "analysis": {},
        "keep_replace": {"keep": [], "replace": [], "linkages": []},
        "element_routing": [],
        "shots": [],
        "quote": None,
        "generations": [],
        "local_renders": [],
        "outputs": [],
        "fallback_used": False,
        "fallback_reason": None,
        "cost_summary": {
            "currency": "CNY",
            "estimated_total": 0.0,
            "actual_total": 0.0,
            "notes": [],
        },
        "visual_check": {"completed": False, "notes": []},
    }
    if initial_data:
        record = _deep_merge(record, initial_data)
        record["run_dir"] = str(run_dir)
        record["updated_at"] = now

    run_json = run_dir / "run.json"
    summary_md = run_dir / "summary.md"
    _write_json(run_json, record)
    summary_md.write_text(render_summary_from_run(record), encoding="utf-8")

    return {
        "ok": True,
        "run_dir": str(run_dir),
        "run_json": str(run_json),
        "summary_md": str(summary_md),
        "dirs": dirs,
    }


def read_run(run_dir: Path) -> Dict[str, Any]:
    run_json = Path(run_dir).resolve() / "run.json"
    if not run_json.is_file():
        raise FileNotFoundError(f"未找到 run.json: {run_json}")
    return json.loads(run_json.read_text(encoding="utf-8"))


def update_run(run_dir: Path, patch: Dict[str, Any]) -> Dict[str, Any]:
    rdir = Path(run_dir).resolve()
    current = read_run(rdir)
    updated = _deep_merge(current, patch)
    updated["updated_at"] = _now_iso()
    _write_json(rdir / "run.json", updated)
    return updated


def render_summary_from_run(record: Dict[str, Any]) -> str:
    mode_label = {
        "A": "模式 A（同款复刻）",
        "B": "模式 B（换元素）",
    }.get(str(record.get("mode") or ""), "待判定")
    routing = record.get("element_routing") or []
    gen_items = [r.get("element", "") for r in routing if r.get("route") == "generate"]
    local_items = [r.get("element", "") for r in routing if r.get("route") == "local"]
    outputs = record.get("outputs") or []
    cost = record.get("cost_summary") or {}
    fallback = "是" if record.get("fallback_used") else "否"
    fallback_reason = record.get("fallback_reason") or ""

    lines = [
        f"# 交付摘要：{record.get('task_name', '')}",
        "",
        f"- **运行目录**：`{record.get('run_dir', '')}`",
        f"- **状态**：{record.get('status', 'planned')}",
        f"- **模式**：{mode_label}",
        f"- **生图部分**：{('、'.join(x for x in gen_items if x)) or '无'}",
        f"- **本地画部分**：{('、'.join(x for x in local_items if x)) or '无'}",
        f"- **是否退回逐张生成**：{fallback}{f'（{fallback_reason}）' if fallback_reason else ''}",
        f"- **费用口径**：预计 {cost.get('estimated_total', 0.0)} {cost.get('currency', 'CNY')} / 实际 {cost.get('actual_total', 0.0)} {cost.get('currency', 'CNY')}",
        f"- **最终成图**：{len(outputs)} 张",
    ]
    for out_path in outputs:
        lines.append(f"  - `{out_path}`")
    vc = record.get("visual_check") or {}
    lines.append(f"- **视觉自检**：{'已完成' if vc.get('completed') else '未完成'}")
    lines.append("")
    return "\n".join(lines)


def write_summary(run_dir: Path, text: Optional[str] = None, from_run: bool = False) -> Path:
    rdir = Path(run_dir).resolve()
    if from_run or text is None:
        content = render_summary_from_run(read_run(rdir))
    else:
        content = text
    summary_md = rdir / "summary.md"
    summary_md.write_text(content, encoding="utf-8")
    return summary_md


def _load_json_arg(raw: str) -> Dict[str, Any]:
    p = Path(raw)
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return json.loads(raw)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="reference-remake 运行目录与状态读写工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="初始化运行目录与 run.json / summary.md")
    p_init.add_argument("--task", required=True, help="任务名称")
    p_init.add_argument("--out-root", default=None, help="覆盖默认留档根目录（默认 ./runs 或 REFERENCE_REMAKE_OUT_ROOT）")
    p_init.add_argument("--run-id", default=None, help="自定义运行目录名")
    p_init.add_argument("--mode", choices=["A", "B"], default=None, help="模式 A 或 B")
    p_init.add_argument("--input-json", default=None, help="初始规划 JSON 文件路径或 JSON 字符串")

    p_read = sub.add_parser("read", help="读取 run.json")
    p_read.add_argument("--run-dir", required=True, help="运行目录路径")

    p_upd = sub.add_parser("update", help="合并更新 run.json")
    p_upd.add_argument("--run-dir", required=True, help="运行目录路径")
    p_upd.add_argument("--patch-json", required=True, help="补丁 JSON 文件路径或 JSON 字符串")

    p_sum = sub.add_parser("write-summary", help="写入 summary.md")
    p_sum.add_argument("--run-dir", required=True, help="运行目录路径")
    p_sum.add_argument("--text", default=None, help="直接写入摘要文本")
    p_sum.add_argument("--file", default=None, help="从 UTF-8 文件读取摘要文本")
    p_sum.add_argument("--from-run", action="store_true", help="根据 run.json 自动生成摘要")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "init":
            initial = _load_json_arg(args.input_json) if args.input_json else {}
            if args.mode:
                initial["mode"] = args.mode
            res = init_run(
                task_name=args.task,
                out_root=Path(args.out_root) if args.out_root else None,
                run_id=args.run_id,
                initial_data=initial,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "read":
            print(json.dumps(read_run(Path(args.run_dir)), ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "update":
            patch = _load_json_arg(args.patch_json)
            updated = update_run(Path(args.run_dir), patch)
            print(json.dumps(updated, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "write-summary":
            text = None
            if args.file:
                text = Path(args.file).read_text(encoding="utf-8")
            elif args.text is not None:
                text = args.text
            path = write_summary(Path(args.run_dir), text=text, from_run=args.from_run or text is None)
            print(json.dumps({"ok": True, "summary_md": str(path)}, ensure_ascii=False))
            return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
