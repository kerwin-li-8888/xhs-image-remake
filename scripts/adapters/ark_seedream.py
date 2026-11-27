# -*- coding: utf-8 -*-
"""adapters/ark_seedream.py — 零第三方依赖的独立火山方舟 Seedream HTTP 适配器。

设计特点：
- 仅使用 Python 标准库（urllib.request / base64 / json），无需外部 CLI 或第三方 HTTP 库；
- 零密钥、零端点 ID、零单价硬编码；所有凭据与模型名通过进程环境变量或工作区 `.env` 读取；
- 支持 text2img / img2img / multi_ref / sequential（配置了 ARK_MODEL_SEQUENTIAL 时启用原生组图，
  未配置时自动向 gen_image.py 声明 supports_sequential=False，触发自动退回逐张生成）；
- 完整实现统一防重复提交锁（raw/adapter.submission.lock + raw/submission.started.json）、
  目录协调锁（raw/.dir.coord.lock）、--dry-run 目录隔离、超时留证与返回张数不足检测；
- 所有落盘文件自动脱敏，绝不写入 API Key，base64 参考图在预览 JSON 中自动折叠。
"""
from __future__ import annotations

import base64
from contextlib import nullcontext
import json
import mimetypes
import os
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base import (
    AdapterError,
    BaseAdapter,
    acquire_submission_lock,
    atomic_write_json,
    build_result,
    directory_coordination_lock,
    ensure_out_dir_available,
)

SKILL_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
SEQUENTIAL_TRIGGER_RE = re.compile(r"(组图|一组|系列图|套图|连贯多张|series|set of)", re.IGNORECASE)
DEFAULT_HTTP_TIMEOUT = 240.0


def _load_dotenv_candidates() -> Dict[str, str]:
    """按 进程环境 > 当前工作目录 .env > Skill 根目录 .env 优先级加载配置（进程环境始终最高优先）。"""
    merged: Dict[str, str] = {}
    for env_path in (SKILL_ROOT / ".env", Path.cwd() / ".env"):
        if not env_path.is_file():
            continue
        for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("\"'")
            if k:
                merged[k] = v
    for k, v in os.environ.items():
        merged[k] = v
    return merged


def _parse_optional_float(raw: Optional[str]) -> Optional[float]:
    if raw is None or not str(raw).strip():
        return None
    try:
        val = float(str(raw).strip())
        return val if val >= 0 else None
    except ValueError:
        return None


def _ensure_sequential_trigger(prompt: str, count: int) -> str:
    text = (prompt or "").strip()
    if SEQUENTIAL_TRIGGER_RE.search(text):
        return text
    return f"生成一组{count}张连贯组图。{text}"


def _encode_image_ref(path_str: str) -> str:
    """将本地图片编码为 data URL，HTTP(S) URL 原样透传。"""
    if path_str.startswith("http://") or path_str.startswith("https://") or path_str.startswith("data:"):
        return path_str
    p = Path(path_str).resolve()
    if not p.is_file():
        raise AdapterError(f"参考图文件不存在: {p}", "input")
    mime, _ = mimetypes.guess_type(str(p))
    if not mime or not mime.startswith("image/"):
        mime = "image/png"
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _redact_payload_for_disk(payload: Dict[str, Any]) -> Dict[str, Any]:
    """落盘请求体时折叠超长 data URL，保持 raw 留证清晰可读且绝不含密钥。"""
    redacted = dict(payload)
    imgs = redacted.get("image")
    if isinstance(imgs, str) and imgs.startswith("data:"):
        redacted["image"] = f"<data_url len={len(imgs)}>"
    elif isinstance(imgs, list):
        redacted["image"] = [
            f"<data_url len={len(x)}>" if isinstance(x, str) and x.startswith("data:") else x
            for x in imgs
        ]
    return redacted


def _classify_http_error(status: int, body_text: str) -> str:
    low = (body_text or "").lower()
    if status in (401, 403):
        if "permission" in low or "not open" in low or "access" in low:
            return "permission_not_open"
        return "auth"
    if status == 429:
        return "rate_limit"
    if status == 400:
        if any(tok in low for tok in ("sensitive", "moderat", "safety", "policy", "inappropriate")):
            return "moderation"
        return "input"
    if status >= 500:
        return "server"
    return "unknown"


def _download_or_decode_image(item: Dict[str, Any], out_dir: Path, index: int, default_ext: str, timeout: float) -> Tuple[Optional[str], Optional[str]]:
    """保存返回项中的 url 或 b64_json 为本地文件；失败返回 (None, error_msg)。"""
    b64_val = item.get("b64_json")
    if isinstance(b64_val, str) and b64_val.strip():
        raw_b64 = b64_val.split(",", 1)[1] if b64_val.startswith("data:") and "," in b64_val else b64_val
        try:
            data = base64.b64decode(raw_b64)
            ext = default_ext
            if data[:8] == b"\x89PNG\r\n\x1a\n":
                ext = ".png"
            elif data[:3] == b"\xff\xd8\xff":
                ext = ".jpeg"
            target = out_dir / f"image_{index:03d}{ext}"
            target.write_bytes(data)
            return str(target), None
        except Exception as exc:
            return None, f"b64_json 解码落盘失败: {exc}"

    url = item.get("url")
    if isinstance(url, str) and url.strip():
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=min(timeout, 90.0)) as resp:
                data = resp.read()
                ctype = (resp.headers.get("Content-Type") or "").lower()
            ext = default_ext
            if "png" in ctype or data[:8] == b"\x89PNG\r\n\x1a\n":
                ext = ".png"
            elif "jpeg" in ctype or "jpg" in ctype or data[:3] == b"\xff\xd8\xff":
                ext = ".jpeg"
            elif "webp" in ctype:
                ext = ".webp"
            target = out_dir / f"image_{index:03d}{ext}"
            target.write_bytes(data)
            return str(target), None
        except Exception as exc:
            return None, f"下载图片失败 ({exc})；请从 raw/response.json 恢复下载，勿重复提交付费请求"

    return None, "响应项既无 url 也无 b64_json"


class ArkSeedreamAdapter(BaseAdapter):
    """独立直连火山方舟 Images Generations API 的 Seedream 适配器（零第三方依赖）。"""

    name = "ark_seedream"

    def _config(self) -> Dict[str, Any]:
        env = _load_dotenv_candidates()
        base_url = (env.get("ARK_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
        api_key = (env.get("ARK_API_KEY") or "").strip()
        model_default = (env.get("ARK_MODEL_DEFAULT") or "").strip()
        model_high = (env.get("ARK_MODEL_HIGH") or model_default).strip()
        model_seq = (env.get("ARK_MODEL_SEQUENTIAL") or "").strip()
        omit_seq_fmt = (env.get("ARK_SEQUENTIAL_OMIT_FORMAT") or "1").strip().lower() not in ("0", "false", "no")
        return {
            "base_url": base_url,
            "api_key": api_key,
            "model_default": model_default,
            "model_high": model_high,
            "model_sequential": model_seq,
            "omit_seq_format": omit_seq_fmt,
            "price_default": _parse_optional_float(env.get("ARK_UNIT_PRICE_DEFAULT")),
            "price_high": _parse_optional_float(env.get("ARK_UNIT_PRICE_HIGH")),
            "price_sequential": _parse_optional_float(env.get("ARK_UNIT_PRICE_SEQUENTIAL")),
        }

    def _select_model(self, request: Dict[str, Any], cfg: Dict[str, Any]) -> Tuple[str, Optional[float]]:
        op = str(request.get("operation") or "text2img")
        tier = str(request.get("quality_tier") or "default")
        if op == "sequential":
            if not cfg["model_sequential"]:
                raise AdapterError(
                    "未配置 ARK_MODEL_SEQUENTIAL；请配置原生组图模型，或经 gen_image.py 自动退回逐张生成。",
                    "config",
                )
            return cfg["model_sequential"], cfg["price_sequential"]
        if tier == "high":
            if not cfg["model_high"]:
                raise AdapterError("未配置 ARK_MODEL_HIGH / ARK_MODEL_DEFAULT，请在环境变量或 .env 中设置。", "config")
            return cfg["model_high"], cfg["price_high"] if cfg["price_high"] is not None else cfg["price_default"]
        if not cfg["model_default"]:
            raise AdapterError("未配置 ARK_MODEL_DEFAULT，请在环境变量或 .env 中设置。", "config")
        return cfg["model_default"], cfg["price_default"]

    def _validate_single_call(self, request: Dict[str, Any], cfg: Dict[str, Any]) -> None:
        op = str(request.get("operation") or "text2img")
        count = int(request.get("count", 1))
        refs = request.get("references") or []
        if count < 1:
            raise AdapterError(f"count 须 >= 1（收到 {count}）", "input")
        if op in ("text2img", "img2img", "multi_ref"):
            if len(refs) > 10:
                raise AdapterError(f"参考图 {len(refs)} 张超出上限 10", "input")
            if count != 1:
                raise AdapterError(f"操作 {op} 为单张动作，单次仅支持 count=1（收到 {count}）", "input")
        elif op == "sequential":
            if not cfg["model_sequential"]:
                raise AdapterError("当前未配置原生组图模型 ARK_MODEL_SEQUENTIAL", "config")
            if len(refs) > 14:
                raise AdapterError(f"原生组图参考图 {len(refs)} 张超出上限 14", "input")
            if count > 15 or len(refs) + count > 15:
                raise AdapterError(
                    f"单次原生组图违反上限：参考图 {len(refs)} + 生成 {count} > 15，请经 gen_image.py 自动分批。",
                    "input",
                )

    def capabilities(self) -> Dict[str, Any]:
        cfg = self._config()
        supports_seq = bool(cfg["model_sequential"])
        ops = ["text2img", "img2img", "multi_ref"] + (["sequential"] if supports_seq else [])
        max_seq = 15 if supports_seq else 0
        return {
            "adapter": self.name,
            "base_url": cfg["base_url"],
            "api_key_configured": bool(cfg["api_key"]),
            "operations": ops,
            "supports_sequential": supports_seq,
            "max_sequential_images": max_seq,
            "max_sequential_total": max_seq,
            "max_sequential_references": 14 if supports_seq else 0,
            "max_references": 10,
            "max_images_per_call": {
                "text2img": 1,
                "img2img": 1,
                "multi_ref": 1,
                "sequential": max_seq,
            },
            "quality_tiers": ["default", "high"],
            "models": {
                "default": cfg["model_default"] or None,
                "high": cfg["model_high"] or None,
                "sequential": cfg["model_sequential"] or None,
            },
            "notes": "零第三方依赖直连火山方舟 /images/generations；密钥与模型完全由环境变量或 .env 提供。",
        }

    def check_ready_for_run(self, request: Optional[Dict[str, Any]] = None) -> None:
        cfg = self._config()
        if not cfg["api_key"]:
            raise AdapterError(
                "未配置环境变量 ARK_API_KEY（可在项目根目录 .env 中配置），已拦截付费提交。",
                "auth",
            )
        if request is not None:
            self._select_model(request, cfg)

    def quote(self, request: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._config()
        op = str(request.get("operation") or "text2img")
        count = int(request.get("count", 1))
        self._validate_single_call(request, cfg)
        model_id, unit_price = self._select_model(request, cfg)

        auth_ok = bool(cfg["api_key"])
        warnings: List[str] = []
        if not auth_ok:
            warnings.append("未检测到 ARK_API_KEY：请配置环境变量或 .env 后再执行正式提交。")

        if unit_price is not None:
            cost = {
                "currency": "CNY",
                "unit_price": unit_price,
                "total": round(unit_price * count, 4),
                "source": "configured_estimate",
            }
            warnings.append(f"单价来自本地环境变量估算（{unit_price} CNY/张），真实扣费以平台账单为准。")
        else:
            cost = {
                "currency": "CNY",
                "unit_price": None,
                "total": None,
                "source": "unknown",
            }
            warnings.append("未配置 ARK_UNIT_PRICE_* 本地单价提示，单价标为 unknown；请在平台确认当前单价后授权。")

        return {
            "ok": auth_ok,
            "adapter": self.name,
            "route_or_model": model_id,
            "operation": op,
            "requested_count": count,
            "fallback_will_be_used": False,
            "fallback_reason": None,
            "auth_ok": auth_ok,
            "auth_note": "ARK_API_KEY 已配置" if auth_ok else "缺少 ARK_API_KEY",
            "error_category": None if auth_ok else "auth",
            "cost_estimate": cost,
            "warnings": warnings,
        }

    def _build_wire_payload(self, request: Dict[str, Any], cfg: Dict[str, Any]) -> Tuple[str, Dict[str, Any], Optional[float]]:
        op = str(request.get("operation") or "text2img")
        count = int(request.get("count", 1))
        model_id, unit_price = self._select_model(request, cfg)
        prompt = str(request.get("prompt") or "").strip()
        if not prompt:
            raise AdapterError("prompt 不能为空", "input")
        if op == "sequential":
            prompt = _ensure_sequential_trigger(prompt, count)

        payload: Dict[str, Any] = {
            "model": model_id,
            "prompt": prompt,
            "response_format": "url",
            "watermark": False,
        }
        size = request.get("size")
        if size:
            payload["size"] = str(size)

        refs = request.get("references") or []
        if refs:
            encoded = []
            for ref in refs:
                p_str = ref.get("path") if isinstance(ref, dict) else str(ref)
                encoded.append(_encode_image_ref(str(p_str)))
            payload["image"] = encoded[0] if len(encoded) == 1 else encoded

        if op == "sequential":
            payload["sequential_image_generation"] = "auto"
            payload["sequential_image_generation_options"] = {"max_images": count}
            if not cfg["omit_seq_format"]:
                payload["output_format"] = "png"
        else:
            payload["output_format"] = "png"

        return model_id, payload, unit_price

    def run(self, request: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
        cfg = self._config()
        self._validate_single_call(request, cfg)
        op = str(request.get("operation") or "text2img")
        count = int(request.get("count", 1))
        opts = request.get("adapter_options") or {}
        timeout_sec = float(opts.get("timeout_seconds") or DEFAULT_HTTP_TIMEOUT)

        out_dir = Path(request["out_dir"]).resolve()
        call_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        effective_out_dir = (out_dir / "dry_run" / call_id) if dry_run else out_dir
        effective_raw_dir = effective_out_dir / "raw"

        ensure_out_dir_available(out_dir, purpose="演练" if dry_run else "提交")
        if not dry_run:
            self.check_ready_for_run(request)

        model_id, wire_payload, unit_price = self._build_wire_payload(request, cfg)
        endpoint_url = f"{cfg['base_url']}/images/generations"

        if dry_run:
            with directory_coordination_lock(out_dir, purpose="演练"):
                ensure_out_dir_available(out_dir, purpose="演练")
                effective_raw_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_json(
                    effective_raw_dir / "request.body.json",
                    {
                        "endpoint": endpoint_url,
                        "payload": _redact_payload_for_disk(wire_payload),
                    },
                )
                res = build_result(
                    ok=True,
                    adapter=self.name,
                    route_or_model=model_id,
                    operation=op,
                    images=[],
                    requested_count=count,
                    generated_count=0,
                    cost_estimate={"currency": "CNY", "unit_price": 0.0, "total": 0.0, "source": "zero"},
                    raw_dir=str(effective_raw_dir),
                    dry_run=True,
                    extra={
                        "call_id": call_id,
                        "dry_run_dir": str(effective_out_dir),
                        "requested_out_dir": str(out_dir),
                    },
                )
                atomic_write_json(effective_out_dir / "adapter_result.json", res)
                return res

        # 正式付费提交：先取独占锁，再写 submission.started.json，再发 HTTP 请求
        acquire_submission_lock(
            out_dir,
            {
                "call_id": call_id,
                "pid": os.getpid(),
                "adapter": self.name,
                "model": model_id,
                "operation": op,
                "started_at_unix": time.time(),
            },
        )
        marker = effective_raw_dir / "submission.started.json"
        try:
            with marker.open("x", encoding="utf-8") as fh:
                json.dump(
                    {
                        "call_id": call_id,
                        "endpoint": endpoint_url,
                        "model": model_id,
                        "operation": op,
                        "submitted_at_unix": time.time(),
                    },
                    fh,
                    ensure_ascii=False,
                    indent=2,
                )
        except FileExistsError as exc:
            raise AdapterError(f"检测到并发或重复提交: {marker}", "local") from exc

        atomic_write_json(
            effective_raw_dir / "request.body.json",
            {"endpoint": endpoint_url, "payload": _redact_payload_for_disk(wire_payload)},
        )

        body_bytes = json.dumps(wire_payload, ensure_ascii=False).encode("utf-8")
        http_req = urllib.request.Request(
            endpoint_url,
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {cfg['api_key']}",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(http_req, timeout=timeout_sec) as resp:
                resp_text = resp.read().decode("utf-8", errors="replace")
        except (TimeoutError, socket.timeout) as exc:
            atomic_write_json(
                effective_raw_dir / "adapter_timeout.json",
                {"call_id": call_id, "timeout_seconds": timeout_sec, "error": str(exc), "recorded_at_unix": time.time()},
            )
            res = build_result(
                ok=False,
                adapter=self.name,
                route_or_model=model_id,
                operation=op,
                images=[],
                requested_count=count,
                generated_count=0,
                cost_estimate={"currency": "CNY", "unit_price": unit_price, "total": None, "source": "unknown"},
                raw_dir=str(effective_raw_dir),
                error_category="timeout",
                recovery_note="HTTP 请求超时且提交标记已落盘，服务端可能仍在执行。严禁同目录重发，请先核查平台用量与 raw/ 留证。",
                extra={"call_id": call_id, "timed_out": True, "submission_started": True},
            )
            atomic_write_json(out_dir / "adapter_result.json", res)
            return res
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            err_cat = _classify_http_error(exc.code, err_body)
            atomic_write_json(
                effective_raw_dir / "last_error.json",
                {"call_id": call_id, "http_status": exc.code, "category": err_cat, "body": err_body[:2000]},
            )
            res = build_result(
                ok=False,
                adapter=self.name,
                route_or_model=model_id,
                operation=op,
                images=[],
                requested_count=count,
                generated_count=0,
                cost_estimate={"currency": "CNY", "unit_price": 0.0, "total": 0.0, "source": "zero"},
                raw_dir=str(effective_raw_dir),
                error_category=err_cat,
                recovery_note=f"HTTP {exc.code} ({err_cat}): {err_body[:400]}",
                extra={"call_id": call_id, "http_status": exc.code, "submission_started": True},
            )
            atomic_write_json(out_dir / "adapter_result.json", res)
            return res
        except urllib.error.URLError as exc:
            is_to = isinstance(exc.reason, (TimeoutError, socket.timeout))
            err_cat = "timeout" if is_to else "network"
            atomic_write_json(
                effective_raw_dir / ("adapter_timeout.json" if is_to else "last_error.json"),
                {"call_id": call_id, "category": err_cat, "error": str(exc.reason), "recorded_at_unix": time.time()},
            )
            res = build_result(
                ok=False,
                adapter=self.name,
                route_or_model=model_id,
                operation=op,
                images=[],
                requested_count=count,
                generated_count=0,
                cost_estimate={"currency": "CNY", "unit_price": unit_price, "total": None, "source": "unknown"},
                raw_dir=str(effective_raw_dir),
                error_category=err_cat,
                recovery_note=f"网络/超时异常 ({exc.reason})：严禁同目录盲目重发，请先核查 raw/ 留证与平台记录。",
                extra={"call_id": call_id, "timed_out": is_to, "submission_started": True},
            )
            atomic_write_json(out_dir / "adapter_result.json", res)
            return res

        try:
            resp_obj = json.loads(resp_text)
        except json.JSONDecodeError:
            resp_obj = {"raw_text": resp_text[:4000]}
        atomic_write_json(effective_raw_dir / "response.json", resp_obj if isinstance(resp_obj, dict) else {"data": resp_obj})

        items = resp_obj.get("data") if isinstance(resp_obj, dict) else None
        if not isinstance(items, list):
            items = []

        default_ext = ".jpeg" if (op == "sequential" and cfg["omit_seq_format"]) else ".png"
        images: List[str] = []
        dl_errors: List[str] = []
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            saved, err = _download_or_decode_image(item, out_dir, idx, default_ext, timeout_sec)
            if saved:
                images.append(saved)
            elif err:
                dl_errors.append(f"#{idx}: {err}")

        generated_count = len(images)
        missing_count = max(0, count - generated_count)
        count_shortfall = generated_count < count
        ok = (not dl_errors) and (not count_shortfall) and generated_count > 0
        error_category = None if ok else "incomplete_delivery"
        recovery_note = None
        if not ok:
            parts = list(dl_errors)
            if count_shortfall:
                parts.append(
                    f"返回张数不足：请求 {count} 张，实际交付 {generated_count} 张（缺 {missing_count} 张）。"
                    "已保留成功产物，严禁同目录重发；请先核查 raw/response.json。"
                )
            recovery_note = "；".join(parts)

        usage_generated = (resp_obj.get("usage") or {}).get("generated_images") if isinstance(resp_obj, dict) else None
        bill_count = int(usage_generated) if isinstance(usage_generated, int) and usage_generated > 0 else generated_count
        cost_estimate = {
            "currency": "CNY",
            "unit_price": unit_price,
            "total": round(unit_price * bill_count, 4) if unit_price is not None else None,
            "source": "configured_estimate" if unit_price is not None else "unknown",
        }
        res = build_result(
            ok=ok,
            adapter=self.name,
            route_or_model=model_id,
            operation=op,
            images=images,
            requested_count=count,
            generated_count=generated_count,
            cost_estimate=cost_estimate,
            raw_dir=str(effective_raw_dir),
            error_category=error_category,
            recovery_note=recovery_note,
            extra={
                "call_id": call_id,
                "delivery_status": "complete" if ok else ("partial" if generated_count > 0 else "none"),
                "count_shortfall": count_shortfall,
                "missing_count": missing_count,
                "submission_started": True,
            },
        )
        atomic_write_json(out_dir / "adapter_result.json", res)
        return res
