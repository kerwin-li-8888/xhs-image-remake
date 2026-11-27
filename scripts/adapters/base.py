# -*- coding: utf-8 -*-
"""adapters/base.py — 生图适配器抽象基类、统一异常与防重复提交保护。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import contextmanager
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set

VALID_OPERATIONS = ("text2img", "img2img", "multi_ref", "sequential")
VALID_QUALITY_TIERS = ("default", "high")

# 正式提交状态/留证文件清单（单次、分批、超时未明状态均统一受此保护）
FORMAL_RAW_EVIDENCE_FILES = (
    "adapter.submission.lock",
    "submission.started.json",
    "batch_submission.started.json",
    "adapter_timeout.json",
    "last_error.json",
)
FORMAL_ROOT_RESULT_FILES = (
    "adapter_result.json",
    "result.json",
)


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    """原子写 JSON，避免半截文件或并发写破坏已有留证。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _is_explicit_dry_run_json(path: Path) -> bool:
    """仅当文件为合法 JSON 对象且明确标有 dry_run=true 时返回 True；异常/损坏一律按正式留证保守处理。"""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(obj, dict) and obj.get("dry_run") is True
    except Exception:
        return False


def find_formal_submission_evidence(
    out_dir: Path,
    ignore_paths: Optional[Set[Path]] = None,
) -> List[Path]:
    """扫描输出目录中已存在的正式提交锁、提交标记、超时留证或正式结果文件。"""
    root = Path(out_dir).resolve()
    raw_dir = root / "raw"
    ignored = {Path(p).resolve() for p in (ignore_paths or set())}
    found: List[Path] = []

    for name in FORMAL_RAW_EVIDENCE_FILES:
        p = raw_dir / name
        if p.exists() and p.resolve() not in ignored:
            found.append(p)

    for name in FORMAL_ROOT_RESULT_FILES:
        p = root / name
        if p.exists() and p.resolve() not in ignored:
            if not _is_explicit_dry_run_json(p):
                found.append(p)

    return found


def ensure_out_dir_available(
    out_dir: Path,
    *,
    ignore_paths: Optional[Set[Path]] = None,
    purpose: str = "提交",
) -> None:
    """若输出目录已有正式提交锁/标记/超时留证/正式结果，一律拒绝同目录再次提交或演练覆盖。"""
    found = find_formal_submission_evidence(out_dir, ignore_paths=ignore_paths)
    if found:
        joined = ", ".join(str(p) for p in found)
        raise AdapterError(
            f"本目录已存在正式提交锁、提交标记或留证（{joined}）："
            f"同目录只允许一次正式提交，提交状态未明或已提交时禁止再次{purpose}或演练覆盖。"
            "请更换新的输出目录；若上次结果不明，请先核查 raw/ 与 adapter_result.json / result.json。",
            "local",
        )


@contextmanager
def directory_coordination_lock(
    out_dir: Path,
    *,
    purpose: str = "操作",
    wait_seconds: float = 0.0,
) -> Iterator[Path]:
    """输出目录级互斥协调锁（raw/.dir.coord.lock），消除正式提交锁建立与演练执行之间的竞态。"""
    root = Path(out_dir).resolve()
    raw_dir = root / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    coord_lock = raw_dir / ".dir.coord.lock"
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    acquired = False

    while True:
        try:
            with coord_lock.open("x", encoding="utf-8") as fh:
                json.dump(
                    {
                        "pid": os.getpid(),
                        "purpose": purpose,
                        "acquired_at_unix": time.time(),
                    },
                    fh,
                    ensure_ascii=False,
                )
            acquired = True
            break
        except FileExistsError as exc:
            if time.monotonic() >= deadline:
                raise AdapterError(
                    f"同目录存在正在进行的{purpose}或提交协调锁（{coord_lock}）："
                    "已拒绝并发操作以防止演练与正式提交交错竞态，请稍后重试或更换输出目录。",
                    "local",
                ) from exc
            time.sleep(0.02)

    try:
        yield coord_lock
    finally:
        if acquired:
            try:
                coord_lock.unlink(missing_ok=True)
            except OSError:
                pass


def acquire_submission_lock(out_dir: Path, payload: Dict[str, Any]) -> Path:
    """跨单次与分批入口的统一独占提交锁（raw/adapter.submission.lock）。"""
    root = Path(out_dir).resolve()
    raw_dir = root / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    lock_path = raw_dir / "adapter.submission.lock"

    with directory_coordination_lock(root, purpose="正式提交"):
        try:
            with lock_path.open("x", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
        except FileExistsError as exc:
            raise AdapterError(
                f"检测到同目录并发、已提交或提交状态未明的锁文件（{lock_path}）："
                "已拒绝本次调用并保留原始留证，请勿重复提交。",
                "local",
            ) from exc

        try:
            ensure_out_dir_available(root, ignore_paths={lock_path}, purpose="提交")
        except Exception:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    return lock_path


class AdapterError(Exception):
    """适配器统一异常。category: input / config / auth / local / network / timeout / rate_limit / moderation / permission_not_open / server / incomplete_delivery / unknown。"""

    def __init__(self, message: str, category: str = "local"):
        super().__init__(message)
        self.category = category


class BaseAdapter(ABC):
    """生图模型适配器基类。新增模型仅需继承此类并在 adapters/__init__.py 注册。"""

    name: str = "base"

    @abstractmethod
    def capabilities(self) -> Dict[str, Any]:
        """声明当前适配器支持的能力边界。"""

    @abstractmethod
    def quote(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """零费用报价与可用性核验。"""

    def check_ready_for_run(self, request: Optional[Dict[str, Any]] = None) -> None:
        """真实执行前的就绪闸门（如凭证核验）；未通过时须抛出 AdapterError。"""
        return None

    @abstractmethod
    def run(self, request: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
        """执行生图或 dry-run 演练，返回统一 adapter_result 结构。"""


def build_result(
    *,
    ok: bool,
    adapter: str,
    route_or_model: str,
    operation: str,
    images: List[str],
    requested_count: int,
    generated_count: int,
    cost_estimate: Dict[str, Any],
    raw_dir: str,
    fallback_used: bool = False,
    fallback_reason: Optional[str] = None,
    error_category: Optional[str] = None,
    recovery_note: Optional[str] = None,
    dry_run: bool = False,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构造符合 adapter-contract 的标准 adapter_result.json 结构。"""
    result: Dict[str, Any] = {
        "ok": ok,
        "adapter": adapter,
        "route_or_model": route_or_model,
        "operation": operation,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "images": images,
        "requested_count": requested_count,
        "generated_count": generated_count,
        "cost_estimate": cost_estimate,
        "error_category": error_category,
        "recovery_note": recovery_note,
        "raw_dir": raw_dir,
    }
    if dry_run:
        result["dry_run"] = True
    if extra:
        result.update(extra)
    return result
