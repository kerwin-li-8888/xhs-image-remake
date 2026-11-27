# -*- coding: utf-8 -*-
"""adapters/mock.py — 零费用离线模拟适配器（用于快速演练、流程自测与新模型接入对照）。"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple

from PIL import Image, ImageDraw

from .base import (
    AdapterError,
    BaseAdapter,
    VALID_OPERATIONS,
    acquire_submission_lock,
    atomic_write_json,
    build_result,
    ensure_out_dir_available,
)


def _parse_size(size_str: Any) -> Tuple[int, int]:
    if not size_str:
        return (1080, 1440)
    s = str(size_str).strip()
    m = re.fullmatch(r"(\d+)[xX](\d+)", s)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if w <= 0 or h <= 0:
            raise AdapterError(f"非法尺寸: {size_str}", "input")
        return (w, h)
    presets = {
        "1K": (1024, 1024),
        "1.5K": (1248, 1664),
        "2K": (1536, 2048),
        "4K": (2048, 2048),
    }
    if s.upper() in presets:
        return presets[s.upper()]
    raise AdapterError(f"mock 适配器不支持的尺寸格式: {size_str}", "input")


class MockAdapter(BaseAdapter):
    """零费用本地占位图适配器，支持通过环境变量或 adapter_options 模拟不支持原生组图。"""

    name = "mock"

    def __init__(self, supports_sequential: bool = True) -> None:
        env_val = os.environ.get("MOCK_SUPPORTS_SEQUENTIAL", "").strip().lower()
        if env_val in ("0", "false", "no"):
            supports_sequential = False
        self._supports_sequential = supports_sequential

    def _effective_sequential(self, request: Dict[str, Any] | None = None) -> bool:
        if request:
            opts = request.get("adapter_options") or {}
            if opts.get("simulate_no_sequential") is True:
                return False
            if opts.get("supports_sequential") is False:
                return False
        return self._supports_sequential

    def capabilities(self) -> Dict[str, Any]:
        ops = list(VALID_OPERATIONS) if self._supports_sequential else ["text2img", "img2img", "multi_ref"]
        max_seq = 15 if self._supports_sequential else 0
        return {
            "adapter": self.name,
            "operations": ops,
            "supports_sequential": self._supports_sequential,
            "max_sequential_images": max_seq,
            "max_sequential_total": max_seq,
            "max_sequential_references": 14 if self._supports_sequential else 0,
            "max_references": 14,
            "max_images_per_call": {
                "text2img": 1,
                "img2img": 1,
                "multi_ref": 1,
                "sequential": max_seq,
            },
            "quality_tiers": ["default", "high"],
            "notes": "零费用离线模拟适配器（Pillow 占位 PNG，不产生任何网络请求与费用）",
        }

    def _validate_count_limits(self, request: Dict[str, Any]) -> None:
        op = request.get("operation", "text2img")
        count = int(request.get("count", 1))
        refs = request.get("references") or []
        if count < 1:
            raise AdapterError(f"count 须 >= 1（收到 {count}）", "input")
        if op in ("text2img", "img2img", "multi_ref") and count != 1:
            raise AdapterError(
                f"动作 {op} 为单张动作，单次仅支持 count=1（收到 count={count}）；多张请逐张提交或改用 sequential",
                "input",
            )
        if op == "sequential" and self._effective_sequential(request):
            if len(refs) > 14:
                raise AdapterError(f"原生组图参考图 {len(refs)} 张超出上限 14", "input")
            if count > 15 or len(refs) + count > 15:
                raise AdapterError(
                    f"单次原生组图超限：参考图 {len(refs)} + 生成 {count} > 15，请经 gen_image.py 自动分批",
                    "input",
                )

    def quote(self, request: Dict[str, Any]) -> Dict[str, Any]:
        self._validate_count_limits(request)
        op = request.get("operation", "text2img")
        count = int(request.get("count", 1))
        tier = request.get("quality_tier", "default")
        route = "mock-sequential" if op == "sequential" else f"mock-{tier}"
        supports_seq = self._effective_sequential(request)
        fallback = op == "sequential" and not supports_seq
        return {
            "ok": True,
            "adapter": self.name,
            "route_or_model": route,
            "operation": op,
            "requested_count": count,
            "fallback_will_be_used": fallback,
            "fallback_reason": "模拟适配器已关闭原生组图能力，将退回逐张生成" if fallback else None,
            "auth_ok": True,
            "cost_estimate": {
                "currency": "CNY",
                "unit_price": 0.0,
                "total": 0.0,
                "source": "zero",
            },
            "warnings": [],
        }

    def run(self, request: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
        op = request.get("operation", "text2img")
        if op == "sequential" and not self._effective_sequential(request):
            raise AdapterError("mock 适配器当前配置为不支持原生组图", "input")

        self._validate_count_limits(request)
        count = int(request.get("count", 1))

        out_dir = Path(request["out_dir"]).resolve()
        ensure_out_dir_available(out_dir, purpose="演练" if dry_run else "提交")

        tier = request.get("quality_tier", "default")
        route = "mock-sequential" if op == "sequential" else f"mock-{tier}"
        w, h = _parse_size(request.get("size"))
        refs = request.get("references") or []

        cost = {"currency": "CNY", "unit_price": 0.0, "total": 0.0, "source": "zero"}

        if dry_run:
            call_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
            dry_run_dir = out_dir / "dry_run" / call_id
            dry_run_raw = dry_run_dir / "raw"
            dry_run_raw.mkdir(parents=True, exist_ok=True)
            atomic_write_json(dry_run_raw / "dry_run_request.json", request)
            res = build_result(
                ok=True,
                adapter=self.name,
                route_or_model=route,
                operation=op,
                images=[],
                requested_count=count,
                generated_count=0,
                cost_estimate=cost,
                raw_dir=str(dry_run_raw),
                dry_run=True,
                extra={
                    "call_id": call_id,
                    "dry_run_dir": str(dry_run_dir),
                    "requested_out_dir": str(out_dir),
                },
            )
            atomic_write_json(dry_run_dir / "adapter_result.json", res)
            return res

        raw_dir = out_dir / "raw"
        marker = raw_dir / "submission.started.json"
        acquire_submission_lock(
            out_dir,
            {
                "pid": os.getpid(),
                "adapter": self.name,
                "route_or_model": route,
                "operation": op,
                "started_at_unix": time.time(),
            },
        )
        try:
            with marker.open("x", encoding="utf-8") as fh:
                json.dump(
                    {
                        "adapter": self.name,
                        "route_or_model": route,
                        "operation": op,
                        "submitted_at_unix": time.time(),
                    },
                    fh,
                    ensure_ascii=False,
                    indent=2,
                )
        except FileExistsError as exc:
            raise AdapterError(f"检测到并发或重复提交: {marker}", "local") from exc

        atomic_write_json(raw_dir / "request.json", request)

        images: List[str] = []
        task_id = str(request.get("task_id", "mock-task"))
        shot_id = str(request.get("shot_id", "shot-01"))
        palette = [(236, 244, 241), (242, 238, 248), (249, 242, 232), (235, 242, 250)]

        for idx in range(count):
            bg = palette[idx % len(palette)]
            img = Image.new("RGB", (w, h), color=bg)
            draw = ImageDraw.Draw(img)
            draw.rectangle([24, 24, w - 25, h - 25], outline=(90, 110, 120), width=4)
            lines = [
                f"MOCK ADAPTER ({route})",
                f"task_id: {task_id}",
                f"shot_id: {shot_id}",
                f"operation: {op} [{idx + 1}/{count}]",
                f"refs: {len(refs)} | size: {w}x{h}",
            ]
            y = 72
            for line in lines:
                draw.text((56, y), line, fill=(35, 45, 55))
                y += 32

            img_path = out_dir / f"image_{idx:03d}.png"
            img.save(img_path, format="PNG")
            images.append(str(img_path))

        res = build_result(
            ok=True,
            adapter=self.name,
            route_or_model=route,
            operation=op,
            images=images,
            requested_count=count,
            generated_count=len(images),
            cost_estimate=cost,
            raw_dir=str(raw_dir),
        )
        atomic_write_json(out_dir / "adapter_result.json", res)
        return res
