#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""render_local.py — 本地 HTML/CSS/SVG → Headless Firefox 截 PNG 渲染工具。

特性：
1. tempfile.TemporaryDirectory() 自动清理临时 Firefox Profile；
2. --base-image 自动读取底图分辨率对齐画布宽高；
3. 支持 FIREFOX_BIN 环境变量与 Windows / macOS / Linux 常见安装路径自动发现；
4. 并发锁 + 原子发布拒绝覆盖已有 PNG，渲染后用 Pillow 校验真实像素尺寸。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1440

COMMON_FIREFOX_PATHS = (
    Path(r"C:\Program Files\Mozilla Firefox\firefox.exe"),
    Path(r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe"),
    Path("/usr/bin/firefox"),
    Path("/Applications/Firefox.app/Contents/MacOS/firefox"),
)


def resolve_firefox_bin(explicit: Optional[str] = None) -> Path:
    """按 显式参数 > FIREFOX_BIN > 常见安装路径 > PATH 顺序定位 Firefox。"""
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    env_bin = os.environ.get("FIREFOX_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.extend(COMMON_FIREFOX_PATHS)
    which_ff = shutil.which("firefox")
    if which_ff:
        candidates.append(Path(which_ff))

    for cand in candidates:
        if cand.is_file():
            return cand.resolve()

    checked = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(
        f"未找到 Firefox 可执行文件。请安装 Firefox 或设置环境变量 FIREFOX_BIN。已检查: {checked}"
    )


def resolve_dimensions(
    width: Optional[int],
    height: Optional[int],
    base_image: Optional[Path],
) -> Tuple[int, int]:
    """决定渲染宽高：显式宽高优先；否则按 --base-image 实测尺寸；否则默认 1080x1440。"""
    if (width is None) != (height is None):
        raise ValueError("width 与 height 必须同时指定或同时省略")
    if width is not None and height is not None:
        if width <= 0 or height <= 0:
            raise ValueError(f"非法画布尺寸: {width}x{height}")
        return int(width), int(height)
    if base_image is not None:
        bp = Path(base_image).resolve()
        if not bp.is_file():
            raise FileNotFoundError(f"--base-image 文件不存在: {bp}")
        with Image.open(bp) as im:
            return int(im.width), int(im.height)
    return DEFAULT_WIDTH, DEFAULT_HEIGHT


def _publish_no_overwrite(src: Path, dst: Path) -> None:
    """将已校验的临时 PNG 原子发布至最终路径，内核级拒绝覆盖已有文件。"""
    try:
        os.link(src, dst)
        return
    except FileExistsError as exc:
        raise FileExistsError(f"拒绝覆盖已有输出文件: {dst}") from exc
    except OSError:
        try:
            with dst.open("xb") as f_dst, src.open("rb") as f_src:
                shutil.copyfileobj(f_src, f_dst)
        except FileExistsError as exc:
            raise FileExistsError(f"拒绝覆盖已有输出文件: {dst}") from exc


def render_html_to_png(
    html_path: Path,
    out_path: Path,
    width: Optional[int] = None,
    height: Optional[int] = None,
    base_image: Optional[Path] = None,
    firefox_bin: Optional[str] = None,
    timeout: int = 90,
) -> dict:
    """使用 Headless Firefox 将 HTML 渲染为 PNG，并发安全防覆盖并严格校验输出尺寸。"""
    html = Path(html_path).resolve()
    out = Path(out_path).resolve()
    if not html.is_file():
        raise FileNotFoundError(f"HTML 文件不存在: {html}")
    if out.exists():
        raise FileExistsError(f"拒绝覆盖已有输出文件: {out}")

    w, h = resolve_dimensions(width, height, base_image)
    ff = resolve_firefox_bin(firefox_bin)
    out.parent.mkdir(parents=True, exist_ok=True)

    lock_path = out.parent / f".{out.name}.render.lock"
    tmp_png = out.parent / f".{out.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp.png"
    lock_acquired = False

    try:
        try:
            with lock_path.open("x", encoding="utf-8") as fh:
                json.dump(
                    {
                        "pid": os.getpid(),
                        "target": str(out),
                        "html": str(html),
                        "started_at_unix": time.time(),
                    },
                    fh,
                    ensure_ascii=False,
                    indent=2,
                )
            lock_acquired = True
        except FileExistsError as exc:
            raise FileExistsError(
                f"目标输出文件正在被其他渲染进程占用，拒绝并发覆盖: {out}（锁文件: {lock_path}）"
            ) from exc

        if out.exists():
            raise FileExistsError(f"拒绝覆盖已有输出文件: {out}")

        with tempfile.TemporaryDirectory(prefix="xhs-remake-ff-") as tmp_profile:
            args = [
                str(ff),
                "--headless",
                "--profile",
                tmp_profile,
                "--screenshot",
                str(tmp_png),
                "--window-size",
                f"{w},{h}",
                html.as_uri(),
            ]
            proc = subprocess.run(args, capture_output=True, timeout=timeout)
            deadline = time.monotonic() + 45
            while not tmp_png.is_file() and time.monotonic() < deadline and proc.returncode == 0:
                time.sleep(0.25)
            if tmp_png.is_file():
                last_size = -1
                stable = 0
                while time.monotonic() < deadline and stable < 4:
                    now_size = tmp_png.stat().st_size
                    stable = stable + 1 if now_size == last_size and now_size > 0 else 0
                    last_size = now_size
                    time.sleep(0.25)
            if not tmp_png.is_file():
                stdout_tail = proc.stdout.decode("utf-8", "replace")[-1200:]
                stderr_tail = proc.stderr.decode("utf-8", "replace")[-1200:]
                raise RuntimeError(
                    f"截屏文件未生成 (exit={proc.returncode})\nSTDOUT: {stdout_tail}\nSTDERR: {stderr_tail}"
                )

        with Image.open(tmp_png) as im:
            actual_size = im.size
            mode = im.mode
        if actual_size != (w, h):
            raise RuntimeError(f"截屏实际尺寸 {actual_size} 与目标尺寸 {(w, h)} 不一致: {out}")

        _publish_no_overwrite(tmp_png, out)
    finally:
        try:
            tmp_png.unlink(missing_ok=True)
        except OSError:
            pass
        if lock_acquired:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    return {
        "ok": True,
        "output": str(out),
        "width": actual_size[0],
        "height": actual_size[1],
        "mode": mode,
        "firefox": str(ff),
        "exit_code": proc.returncode,
    }


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="本地 HTML/CSS/SVG → Headless Firefox 截 PNG（支持 --base-image 自动对齐）"
    )
    p.add_argument("html", help="输入 HTML 文件路径")
    p.add_argument("output", help="输出 PNG 文件路径（已存在则拒绝覆盖）")
    p.add_argument("pos_width", nargs="?", type=int, default=None, help="可选位置参数：宽度")
    p.add_argument("pos_height", nargs="?", type=int, default=None, help="可选位置参数：高度")
    p.add_argument("--width", type=int, default=None, help="显式指定画布宽度")
    p.add_argument("--height", type=int, default=None, help="显式指定画布高度")
    p.add_argument("--base-image", default=None, help="参考底图路径（未显式传宽高时自动对齐其分辨率）")
    p.add_argument("--firefox", default=None, help="显式指定 Firefox 可执行文件路径")
    p.add_argument("--timeout", type=int, default=90, help="渲染超时秒数（默认 90）")
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    w = args.width if args.width is not None else args.pos_width
    h = args.height if args.height is not None else args.pos_height
    try:
        res = render_html_to_png(
            html_path=Path(args.html),
            out_path=Path(args.output),
            width=w,
            height=h,
            base_image=Path(args.base_image) if args.base_image else None,
            firefox_bin=args.firefox,
            timeout=args.timeout,
        )
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print(f"[OK] {res['output']} ({res['width']}, {res['height']}) mode={res['mode']} exit={res['exit_code']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
