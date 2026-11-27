#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""gen_image.py — reference-remake 统一生图调度 CLI。

子命令：
  python gen_image.py capabilities --adapter <name>
  python gen_image.py quote        --adapter <name> --request <req.json>
  python gen_image.py run          --adapter <name> --request <req.json> [--dry-run]

职责：
1. 请求契约预检（必填字段、operation、参考图存在性、单张动作张数约束）；
2. 统一执行计划（direct / batched_sequential / fallback_single），quote 与 run 复用同一份合规分批计划；
3. 付费认证闸门（严格要求布尔值 logged_in=true）与跨单次/分批统一防重复提交保护
   （raw/adapter.submission.lock、raw/submission.started.json、raw/batch_submission.started.json、
   raw/adapter_timeout.json 及正式 adapter_result.json），且 --dry-run 隔离在 out_dir/dry_run/<id>/；
4. 超限原生组图自动分批并将首批基准图作为 style_anchor 带入后续批次（计入参考图额度）；
5. 返回张数不足检测与规范化 adapter_result.json 输出。
"""
from __future__ import annotations

import argparse
import base64
from contextlib import nullcontext
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from adapters import get_adapter, list_adapters  # noqa: E402
from adapters.base import (  # noqa: E402
    AdapterError,
    VALID_OPERATIONS,
    VALID_QUALITY_TIERS,
    acquire_submission_lock,
    atomic_write_json,
    build_result,
    directory_coordination_lock,
    ensure_out_dir_available,
)

# 1x1 合法 PNG 字节（仅用于无本地参考图且 --dry-run 分批预检时的锚点占位文件，不依赖 Pillow）
_MINIMAL_1X1_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


def validate_request(req: Dict[str, Any]) -> Dict[str, Any]:
    """预检统一请求结构（req.json）。"""
    if not isinstance(req, dict):
        raise AdapterError("请求体必须为 JSON 对象", "input")

    for field in ("task_id", "shot_id", "operation", "prompt", "out_dir"):
        val = req.get(field)
        if not isinstance(val, str) or not val.strip():
            raise AdapterError(f"缺少必填字符串字段: {field}", "input")

    op = req["operation"]
    if op not in VALID_OPERATIONS:
        raise AdapterError(f"非法 operation: {op!r}（允许: {VALID_OPERATIONS}）", "input")

    tier = req.get("quality_tier", "default")
    if tier not in VALID_QUALITY_TIERS:
        raise AdapterError(f"非法 quality_tier: {tier!r}（允许: {VALID_QUALITY_TIERS}）", "input")

    count = int(req.get("count", 1))
    if count < 1:
        raise AdapterError(f"count 必须 >= 1（收到 {count}）", "input")

    refs = req.get("references") or []
    if not isinstance(refs, list):
        raise AdapterError("references 必须为列表", "input")
    if op in ("img2img", "multi_ref") and len(refs) == 0:
        raise AdapterError(f"操作 {op} 至少需要 1 张参考图", "input")

    for idx, ref in enumerate(refs, 1):
        path_str = ref.get("path") if isinstance(ref, dict) else str(ref)
        if not path_str or not isinstance(path_str, str):
            raise AdapterError(f"第 {idx} 张参考图缺少 path", "input")
        if not (path_str.startswith("http://") or path_str.startswith("https://")):
            if not Path(path_str).is_file():
                raise AdapterError(f"第 {idx} 张参考图文件不存在: {path_str}", "input")

    normalized = dict(req)
    normalized["count"] = count
    normalized["quality_tier"] = tier
    normalized["references"] = refs
    return normalized


def _should_fallback_sequential(adapter, req: Dict[str, Any], caps: Optional[Dict[str, Any]] = None) -> bool:
    if req.get("operation") != "sequential":
        return False
    caps = caps if caps is not None else adapter.capabilities()
    if not caps.get("supports_sequential", False):
        return True
    opts = req.get("adapter_options") or {}
    if opts.get("simulate_no_sequential") is True or opts.get("supports_sequential") is False:
        return True
    return False


def _fallback_single_op(req: Dict[str, Any]) -> str:
    refs = req.get("references") or []
    if len(refs) >= 2:
        return "multi_ref"
    if len(refs) == 1:
        return "img2img"
    return "text2img"


def build_execution_plan(adapter, req: Dict[str, Any]) -> Dict[str, Any]:
    """构建统一的合规执行计划（quote 与 run 必须复用同一份计划）。

    返回结构：
    - strategy: "direct" | "batched_sequential" | "fallback_single"
    - batches: 每批包含 batch_index / operation / count / ref_count / uses_style_anchor / anchor_from_batch
    """
    caps = adapter.capabilities()
    op = str(req["operation"])
    count = int(req["count"])
    refs = req.get("references") or []
    n_refs = len(refs)

    default_max_per_call = {
        "text2img": 1,
        "img2img": 1,
        "multi_ref": 1,
        "sequential": int(caps.get("max_sequential_images", 15)),
    }
    max_per_call = dict(default_max_per_call)
    if isinstance(caps.get("max_images_per_call"), dict):
        for k, v in caps["max_images_per_call"].items():
            max_per_call[k] = int(v)

    max_refs_default = int(caps.get("max_references", 10))

    # 1. 非组图单张动作（text2img / img2img / multi_ref）
    if op != "sequential":
        if n_refs > max_refs_default:
            raise AdapterError(
                f"参考图 {n_refs} 张超出适配器 {adapter.name} 的单次上限 {max_refs_default}",
                "input",
            )
        op_limit = int(max_per_call.get(op, 1))
        if count > op_limit:
            raise AdapterError(
                f"动作 {op} 为单张动作，单次仅支持 count <= {op_limit}（收到 count={count}）。"
                "多张请拆分为逐张请求，或单图扩多角度请改用 operation='sequential'。",
                "input",
            )
        return {
            "strategy": "direct",
            "operation": op,
            "requested_count": count,
            "initial_ref_count": n_refs,
            "fallback_used": False,
            "fallback_reason": None,
            "batches": [
                {
                    "batch_index": 1,
                    "operation": op,
                    "count": count,
                    "ref_count": n_refs,
                    "uses_style_anchor": False,
                    "anchor_from_batch": None,
                }
            ],
        }

    # 2. sequential 但适配器不支持原生组图 → 自动退回逐张生成
    if _should_fallback_sequential(adapter, req, caps=caps):
        if n_refs > max_refs_default:
            raise AdapterError(
                f"参考图 {n_refs} 张超出适配器 {adapter.name} 的逐张退回参考图上限 {max_refs_default}",
                "input",
            )
        single_op = _fallback_single_op(req)
        reason = f"适配器 {adapter.name} 不支持原生组图，已自动退回逐张生成（{single_op} × {count}）"
        return {
            "strategy": "fallback_single",
            "operation": "sequential",
            "single_op": single_op,
            "requested_count": count,
            "initial_ref_count": n_refs,
            "fallback_used": True,
            "fallback_reason": reason,
            "batches": [
                {
                    "batch_index": i,
                    "operation": single_op,
                    "count": 1,
                    "ref_count": n_refs,
                    "uses_style_anchor": False,
                    "anchor_from_batch": None,
                }
                for i in range(1, count + 1)
            ],
        }

    # 3. sequential 且支持原生组图 → 按单次参考图 + 成图总上限自动规划单批或多批
    max_seq_images = int(caps.get("max_sequential_images", 15))
    max_seq_total = int(caps.get("max_sequential_total", max_seq_images or 15))
    max_seq_refs = int(caps.get("max_sequential_references", max(max_refs_default, max_seq_total - 1)))

    if max_seq_images < 1 or max_seq_total < 1:
        raise AdapterError(f"适配器 {adapter.name} 的原生组图上限配置无效", "config")
    if n_refs > max_seq_refs:
        raise AdapterError(
            f"原生组图参考图 {n_refs} 张超出上限 {max_seq_refs}",
            "input",
        )

    cap_first = min(max_seq_images, max_seq_total - n_refs)
    if cap_first < 1:
        raise AdapterError(
            f"原生组图参考图 {n_refs} 张已占满单次参考+成图总额度 {max_seq_total}，无法生成图像",
            "input",
        )

    if count <= cap_first:
        return {
            "strategy": "direct",
            "operation": "sequential",
            "requested_count": count,
            "initial_ref_count": n_refs,
            "max_sequential_total": max_seq_total,
            "fallback_used": False,
            "fallback_reason": None,
            "batches": [
                {
                    "batch_index": 1,
                    "operation": "sequential",
                    "count": count,
                    "ref_count": n_refs,
                    "uses_style_anchor": False,
                    "anchor_from_batch": None,
                }
            ],
        }

    # 需要自动分批：第 2 批起携带第 1 批首图作为 style_anchor，占用 1 个参考图额度
    next_refs = n_refs + 1
    cap_next = min(max_seq_images, max_seq_total - next_refs)
    if next_refs > max_seq_refs or cap_next < 1:
        raise AdapterError(
            f"原生组图需分批执行，但初始参考图 {n_refs} 张叠加第 1 批锚点图后将达 {next_refs} 张，"
            f"超出参考图上限 {max_seq_refs} 或总额度 {max_seq_total}（剩余可生成张数={cap_next}）。"
            "请减少初始参考图数量后重试。",
            "input",
        )

    batches: List[Dict[str, Any]] = [
        {
            "batch_index": 1,
            "operation": "sequential",
            "count": cap_first,
            "ref_count": n_refs,
            "uses_style_anchor": False,
            "anchor_from_batch": None,
        }
    ]
    remaining = count - cap_first
    idx = 2
    while remaining > 0:
        c = min(cap_next, remaining)
        batches.append(
            {
                "batch_index": idx,
                "operation": "sequential",
                "count": c,
                "ref_count": next_refs,
                "uses_style_anchor": True,
                "anchor_from_batch": 1,
            }
        )
        remaining -= c
        idx += 1

    return {
        "strategy": "batched_sequential",
        "operation": "sequential",
        "requested_count": count,
        "initial_ref_count": n_refs,
        "max_sequential_total": max_seq_total,
        "fallback_used": False,
        "fallback_reason": None,
        "batches": batches,
    }


def _dry_run_anchor_path(req: Dict[str, Any], raw_dir: Path) -> str:
    """为 --dry-run 分批预检提供合法的锚点图路径，确保后续批次能真实通过适配器底层构造校验。"""
    for ref in req.get("references") or []:
        p = ref.get("path") if isinstance(ref, dict) else str(ref)
        if p and not (p.startswith("http://") or p.startswith("https://")) and Path(p).is_file():
            return str(Path(p).resolve())
    placeholder = raw_dir / "dry_run_anchor_placeholder.png"
    if not placeholder.is_file():
        placeholder.parent.mkdir(parents=True, exist_ok=True)
        placeholder.write_bytes(_MINIMAL_1X1_PNG)
    return str(placeholder.resolve())


def quote_with_orchestration(adapter, req: Dict[str, Any]) -> Dict[str, Any]:
    plan = build_execution_plan(adapter, req)
    strategy = plan["strategy"]
    count = int(req["count"])

    if strategy == "direct":
        q = adapter.quote(req)
        q["batched"] = False
        q["batch_count"] = 1
        q["execution_plan"] = plan
        return q

    if strategy == "fallback_single":
        single_op = plan["single_op"]
        sub_req = dict(req)
        sub_req["operation"] = single_op
        sub_req["count"] = 1
        q = adapter.quote(sub_req)
        cost = dict(q.get("cost_estimate") or {})
        unit_price = cost.get("unit_price")
        if unit_price is not None:
            cost["total"] = round(float(unit_price) * count, 4)
        q["cost_estimate"] = cost
        q["operation"] = "sequential"
        q["requested_count"] = count
        q["fallback_will_be_used"] = True
        q["fallback_reason"] = plan["fallback_reason"]
        q["batched"] = True
        q["batch_count"] = len(plan["batches"])
        q["execution_plan"] = plan
        return q

    # strategy == "batched_sequential"
    first_batch = plan["batches"][0]
    sub_req = dict(req)
    sub_req["operation"] = "sequential"
    sub_req["count"] = int(first_batch["count"])
    q = adapter.quote(sub_req)

    cost = dict(q.get("cost_estimate") or {})
    unit_price = cost.get("unit_price")
    if unit_price is not None:
        cost["total"] = round(float(unit_price) * count, 4)
    q["cost_estimate"] = cost
    q["operation"] = "sequential"
    q["requested_count"] = count
    q["batched"] = True
    q["batch_count"] = len(plan["batches"])
    q["execution_plan"] = plan

    batch_sizes = [b["count"] for b in plan["batches"]]
    warnings = list(q.get("warnings") or [])
    warnings.append(
        f"请求 {count} 张（含 {plan['initial_ref_count']} 张参考图）超出单次原生组图上限 "
        f"{plan.get('max_sequential_total', 15)}，已自动规划为 {len(plan['batches'])} 批执行"
        f"（各批张数：{batch_sizes}；第 2 批起自动带入第 1 批首图作为 style_anchor，计入 1 张参考图额度）。"
    )
    q["warnings"] = warnings
    return q


def run_with_orchestration(adapter, req: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
    plan = build_execution_plan(adapter, req)
    out_dir = Path(req["out_dir"]).resolve()

    # 统一提交状态与留证保护：单次入口、分批入口、退回逐张入口与 --dry-run 均检查同一套正式锁/标记/留证
    # （含 raw/adapter.submission.lock、raw/submission.started.json、raw/batch_submission.started.json、
    # raw/adapter_timeout.json、raw/last_error.json 及正式 adapter_result.json / result.json）
    ensure_out_dir_available(out_dir, purpose="演练" if dry_run else "提交")

    strategy = plan["strategy"]
    if strategy == "direct":
        res = adapter.run(req, dry_run=dry_run)
        return res

    # 多批 / 逐张编排：
    # - --dry-run 全程持有父目录协调锁（raw/.dir.coord.lock）并严格隔离到 out_dir/dry_run/<dry_run_id>/，
    #   消除与正式提交锁建立之间的竞态，且绝不进入共享正式目录或覆盖正式 adapter_result.json；
    # - 正式提交先过适配器认证闸门，再独占获取统一提交锁 raw/adapter.submission.lock 及分批提交标记。
    orchestration_guard = directory_coordination_lock(out_dir, purpose="演练") if dry_run else nullcontext()
    with orchestration_guard:
        if dry_run:
            ensure_out_dir_available(out_dir, purpose="演练")
            dry_run_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
            work_out_dir = out_dir / "dry_run" / dry_run_id
            work_raw_dir = work_out_dir / "raw"
            work_raw_dir.mkdir(parents=True, exist_ok=True)
        else:
            adapter.check_ready_for_run(req)
            work_out_dir = out_dir
            work_raw_dir = out_dir / "raw"
            batch_meta = {
                "pid": os.getpid(),
                "adapter": adapter.name,
                "strategy": strategy,
                "operation": req["operation"],
                "requested_count": int(req["count"]),
                "execution_plan": plan,
                "submitted_at_unix": time.time(),
            }
            # 1) 先与单次入口共用同一把独占锁 raw/adapter.submission.lock，彻底杜绝单次超时/并发与分批入口互相绕过
            acquire_submission_lock(out_dir, batch_meta)
            # 2) 再独占落盘分批提交标记与通用提交标记
            batch_marker = work_raw_dir / "batch_submission.started.json"
            top_marker = work_raw_dir / "submission.started.json"
            for marker_path in (batch_marker, top_marker):
                try:
                    with marker_path.open("x", encoding="utf-8") as fh:
                        json.dump(batch_meta, fh, ensure_ascii=False, indent=2)
                except FileExistsError as exc:
                    raise AdapterError(
                        f"检测到同目录并发或重复提交（{marker_path} 已存在）：已拒绝本次调用并保留原始留证。",
                        "local",
                    ) from exc

        return _execute_orchestration_batches(
            adapter=adapter,
            req=req,
            plan=plan,
            out_dir=out_dir,
            work_out_dir=work_out_dir,
            work_raw_dir=work_raw_dir,
            dry_run=dry_run,
        )


def _execute_orchestration_batches(
    *,
    adapter,
    req: Dict[str, Any],
    plan: Dict[str, Any],
    out_dir: Path,
    work_out_dir: Path,
    work_raw_dir: Path,
    dry_run: bool,
) -> Dict[str, Any]:
    strategy = plan["strategy"]

    count = int(req["count"])
    all_images: List[str] = []
    sub_results: List[Dict[str, Any]] = []
    skipped_batches: List[int] = []
    total_cost: float = 0.0
    any_cost_known = False
    unit_price: Optional[float] = None
    cost_source = "zero"
    all_ok = True
    first_error_cat: Optional[str] = None
    recovery_notes: List[str] = []

    if strategy == "fallback_single":
        single_op = plan["single_op"]
        fallback_prompts = req.get("fallback_prompts") or []
        fallback_reason = plan["fallback_reason"]

        for b in plan["batches"]:
            if dry_run:
                ensure_out_dir_available(out_dir, purpose="演练")
            i = int(b["batch_index"])
            sub_out = work_out_dir / f"fallback-{i:02d}"
            if i <= len(fallback_prompts) and str(fallback_prompts[i - 1]).strip():
                shot_prompt = str(fallback_prompts[i - 1]).strip()
            else:
                shot_prompt = (
                    f"（多角度组图第 {i}/{count} 张，保持产品外观、场景与光线一致，切换不同机位与景别）{req['prompt']}"
                )

            sub_req = dict(req)
            sub_req["shot_id"] = f"{req['shot_id']}-p{i:02d}"
            sub_req["operation"] = single_op
            sub_req["count"] = 1
            sub_req["prompt"] = shot_prompt
            sub_req["out_dir"] = str(sub_out)

            sub_res = adapter.run(sub_req, dry_run=dry_run)
            sub_results.append(sub_res)
            all_images.extend(sub_res.get("images") or [])
            c = sub_res.get("cost_estimate") or {}
            if c.get("unit_price") is not None:
                unit_price = float(c["unit_price"])
            if c.get("total") is not None:
                total_cost += float(c["total"])
                any_cost_known = True
            if c.get("source"):
                cost_source = c["source"]
            if not sub_res.get("ok"):
                all_ok = False
                if first_error_cat is None:
                    first_error_cat = sub_res.get("error_category")
                if sub_res.get("recovery_note"):
                    recovery_notes.append(f"#{i}: {sub_res['recovery_note']}")
                if not dry_run and sub_res.get("error_category") in ("auth", "timeout", "rate_limit", "permission_not_open"):
                    skipped_batches = [int(rem["batch_index"]) for rem in plan["batches"] if int(rem["batch_index"]) > i]
                    if skipped_batches:
                        recovery_notes.append(
                            f"因第 {i} 镜出现 {sub_res.get('error_category')}，已停止提交后续镜头 {skipped_batches}，请先核查留证。"
                        )
                    break

        missing_count = 0 if dry_run else max(0, count - len(all_images))
        if not dry_run and missing_count > 0:
            all_ok = False
            if first_error_cat is None:
                first_error_cat = "incomplete_delivery"
            recovery_notes.append(
                f"逐张退回交付不足：请求 {count} 张，实际交付 {len(all_images)} 张（缺 {missing_count} 张），"
                "已保留全部成功产物；请检查各 fallback-* 子目录留证，勿对已提交目录重发。"
            )

        route_label = sub_results[0].get("route_or_model", adapter.name) if sub_results else adapter.name
        extra_fallback: Dict[str, Any] = {
            "batched": True,
            "execution_plan": plan,
            "count_shortfall": (not dry_run) and (len(all_images) < count),
            "missing_count": missing_count,
            "skipped_batches": skipped_batches,
            "sub_results": [str(Path(r["raw_dir"]).parent / "adapter_result.json") for r in sub_results],
        }
        if dry_run:
            extra_fallback["dry_run_dir"] = str(work_out_dir)
            extra_fallback["requested_out_dir"] = str(out_dir)

        aggregated = build_result(
            ok=all_ok,
            adapter=adapter.name,
            route_or_model=route_label,
            operation="sequential",
            fallback_used=True,
            fallback_reason=fallback_reason,
            images=all_images,
            requested_count=count,
            generated_count=len(all_images),
            cost_estimate={
                "currency": "CNY",
                "unit_price": unit_price,
                "total": round(total_cost, 4) if any_cost_known else (0.0 if dry_run else None),
                "source": cost_source,
            },
            error_category=first_error_cat if not all_ok else None,
            recovery_note="; ".join(recovery_notes) if recovery_notes else None,
            raw_dir=str(work_raw_dir),
            dry_run=dry_run,
            extra=extra_fallback,
        )
        # dry-run 仅写入隔离目录 work_out_dir/adapter_result.json，绝不覆盖正式 out_dir/adapter_result.json
        atomic_write_json(work_out_dir / "adapter_result.json", aggregated)
        return aggregated

    # strategy == "batched_sequential"
    total_batches = len(plan["batches"])
    base_refs = list(req.get("references") or [])
    anchor_image: Optional[str] = None
    batch_prompts = req.get("batch_prompts") or []

    for b in plan["batches"]:
        if dry_run:
            ensure_out_dir_available(out_dir, purpose="演练")
        b_idx = int(b["batch_index"])
        b_count = int(b["count"])
        sub_out = work_out_dir / f"batch-{b_idx:02d}"

        batch_refs = list(base_refs)
        if b.get("uses_style_anchor"):
            if dry_run:
                anchor_ref_path = _dry_run_anchor_path(req, work_raw_dir)
            else:
                if not anchor_image:
                    all_ok = False
                    first_error_cat = first_error_cat or "incomplete_delivery"
                    skipped_batches = [int(rem["batch_index"]) for rem in plan["batches"] if int(rem["batch_index"]) >= b_idx]
                    recovery_notes.append(
                        f"第 1 批未产出可用基准锚点图，已停止提交后续批次 {skipped_batches}。"
                    )
                    break
                anchor_ref_path = anchor_image
            batch_refs.append({"path": anchor_ref_path, "role": "style_anchor"})

        if b_idx <= len(batch_prompts) and str(batch_prompts[b_idx - 1]).strip():
            prompt_text = str(batch_prompts[b_idx - 1]).strip()
        elif b_idx == 1:
            prompt_text = f"生成一组{b_count}张连贯组图（第 1/{total_batches} 批，共 {count} 张）。{req['prompt']}"
        else:
            prompt_text = (
                f"生成一组{b_count}张连贯组图（第 {b_idx}/{total_batches} 批，共 {count} 张，"
                f"严格沿用 style_anchor 基准图的场景、光线与色调，呈现与前批不同的新机位与景别）。{req['prompt']}"
            )

        sub_req = dict(req)
        sub_req["shot_id"] = f"{req['shot_id']}-b{b_idx:02d}"
        sub_req["operation"] = "sequential"
        sub_req["count"] = b_count
        sub_req["references"] = batch_refs
        sub_req["prompt"] = prompt_text
        sub_req["out_dir"] = str(sub_out)

        sub_res = adapter.run(sub_req, dry_run=dry_run)
        sub_results.append(sub_res)
        batch_images = list(sub_res.get("images") or [])
        all_images.extend(batch_images)

        c = sub_res.get("cost_estimate") or {}
        if c.get("unit_price") is not None:
            unit_price = float(c["unit_price"])
        if c.get("total") is not None:
            total_cost += float(c["total"])
            any_cost_known = True
        if c.get("source"):
            cost_source = c["source"]

        if b_idx == 1 and batch_images:
            anchor_image = batch_images[0]

        if not sub_res.get("ok"):
            all_ok = False
            if first_error_cat is None:
                first_error_cat = sub_res.get("error_category") or "incomplete_delivery"
            if sub_res.get("recovery_note"):
                recovery_notes.append(f"batch-{b_idx:02d}: {sub_res['recovery_note']}")
            if not dry_run:
                skipped_batches = [int(rem["batch_index"]) for rem in plan["batches"] if int(rem["batch_index"]) > b_idx]
                if skipped_batches:
                    recovery_notes.append(
                        f"因第 {b_idx} 批未完整成功，已停止提交后续批次 {skipped_batches}，已保留成功产物，请核查留证后再决定补齐方案。"
                    )
                break

    missing_count = 0 if dry_run else max(0, count - len(all_images))
    if not dry_run and missing_count > 0:
        all_ok = False
        if first_error_cat is None:
            first_error_cat = "incomplete_delivery"
        recovery_notes.append(
            f"分批原生组图交付不足：请求 {count} 张，实际交付 {len(all_images)} 张（缺 {missing_count} 张），"
            "已保留全部成功产物；严禁对已提交批次目录重发，如需补齐请新建目录重新报价。"
        )

    route_label = sub_results[0].get("route_or_model", adapter.name) if sub_results else adapter.name
    extra_batched: Dict[str, Any] = {
        "batched": True,
        "execution_plan": plan,
        "anchor_image": anchor_image,
        "count_shortfall": (not dry_run) and (len(all_images) < count),
        "missing_count": missing_count,
        "skipped_batches": skipped_batches,
        "sub_results": [str(Path(r["raw_dir"]).parent / "adapter_result.json") for r in sub_results],
    }
    if dry_run:
        extra_batched["dry_run_dir"] = str(work_out_dir)
        extra_batched["requested_out_dir"] = str(out_dir)

    aggregated = build_result(
        ok=all_ok,
        adapter=adapter.name,
        route_or_model=route_label,
        operation="sequential",
        fallback_used=False,
        fallback_reason=None,
        images=all_images,
        requested_count=count,
        generated_count=len(all_images),
        cost_estimate={
            "currency": "CNY",
            "unit_price": unit_price,
            "total": round(total_cost, 4) if any_cost_known else (0.0 if dry_run else None),
            "source": cost_source,
        },
        error_category=first_error_cat if not all_ok else None,
        recovery_note="; ".join(recovery_notes) if recovery_notes else None,
        raw_dir=str(work_raw_dir),
        dry_run=dry_run,
        extra=extra_batched,
    )
    # dry-run 仅写入隔离目录 work_out_dir/adapter_result.json，绝不覆盖正式 out_dir/adapter_result.json
    atomic_write_json(work_out_dir / "adapter_result.json", aggregated)
    return aggregated


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="reference-remake 统一生图调度 CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_cap = sub.add_parser("capabilities", help="查看适配器能力声明")
    p_cap.add_argument("--adapter", required=True, help=f"适配器名称（{', '.join(list_adapters())}）")

    p_quote = sub.add_parser("quote", help="零费用报价与可用性核验")
    p_quote.add_argument("--adapter", required=True, help="适配器名称")
    p_quote.add_argument("--request", required=True, help="请求 JSON 文件路径")

    p_run = sub.add_parser("run", help="执行生图或 dry-run 演练")
    p_run.add_argument("--adapter", required=True, help="适配器名称")
    p_run.add_argument("--request", required=True, help="请求 JSON 文件路径")
    p_run.add_argument("--dry-run", action="store_true", help="零费用演练（仅校验与落盘，不发真实请求）")

    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        adapter = get_adapter(args.adapter)
        if args.cmd == "capabilities":
            print(json.dumps(adapter.capabilities(), ensure_ascii=False, indent=2))
            return 0

        req_path = Path(args.request)
        if not req_path.is_file():
            raise AdapterError(f"请求文件不存在: {req_path}", "input")
        raw_req = json.loads(req_path.read_text(encoding="utf-8"))
        req = validate_request(raw_req)

        if args.cmd == "quote":
            res = quote_with_orchestration(adapter, req)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1

        if args.cmd == "run":
            res = run_with_orchestration(adapter, req, dry_run=bool(args.dry_run))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1

    except AdapterError as exc:
        print(
            json.dumps({"ok": False, "error": str(exc), "error_category": exc.category}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        print(
            json.dumps({"ok": False, "error": str(exc), "error_category": "unknown"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
