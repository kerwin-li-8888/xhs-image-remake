# xhs-image-remake

**An Agent Skill built for Xiaohongshu (RedNote) product & lifestyle image remaking: automatically decomposes reference images, routes each element between AI image generation and local HTML/CSS/SVG rendering, supports Fidelity Swap & Element Remix modes, multi-angle series expansion, pluggable image adapters, and lightweight self-improvement.**

[中文 README](./README.md) ｜ [SKILL.md](./SKILL.md) ｜ [Adapter Contract](./references/adapter-contract.md)

---

## Why `xhs-image-remake`

Sending a reference image directly to an image generation model for product visuals usually runs into three recurring issues:

- **Garbled, uneditable text**: AI-generated callouts, badges, and Chinese/English overlays frequently suffer from spelling errors and cannot be edited without regenerating the whole image.
- **Cross-shot drift in multi-image sets**: Swapping an indoor scene to an outdoor setting across multiple shots often causes mismatched tables, lighting, and props.
- **Tight coupling to one vendor**: Prompt tricks stay buried in chat history, switching models breaks scripts, and hard-won lessons get lost between sessions.

`xhs-image-remake` turns this into a **self-contained, model-agnostic Agent Skill**:

1. **Element-level Routing (`AI Generation` vs. `Local Code`)**:
   - **Local HTML/CSS + SVG**: Titles, callouts, translated stickers, info cards, arrows, and simple vector icons — crisp typography, 100% editable at zero cost.
   - **AI Image Generation**: Photorealistic scenes, hands/poses, product lighting & reflections, and complex illustrations — explicitly prompted to produce clean, text-free base photos.
   - **Hybrid Compositing**: Generate a clean base photo, inspect actual safe zones, then overlay editable HTML/CSS/SVG auto-aligned to the base image resolution via `--base-image`.
2. **Two Explicit Modes**:
   - **Mode A (Fidelity Swap)**: Keep scene, framing, camera angle, pose, and lighting; swap in the real product and replace/translate overlays.
   - **Mode B (Element Remix)**: Keep camera angle, hand/body pose, and composition rhythm; swap scene, props, lighting, and color palette, optionally chaining Shot 1 as a `style_anchor` for cross-shot consistency.
3. **Dual Multi-Image Pipelines**:
   - **Multi-reference set**: Builds a shared `Series Bible` and generates per shot to preserve each shot's exact framing and pose.
   - **Single-reference multi-angle expansion**: Prefers native `sequential` group generation (with automatic batching & first-batch anchoring when exceeding per-call limits), and automatically falls back to per-shot generation if the configured adapter does not support native groups.
4. **Fully Automated + Single Cost Gate**:
   - Pure-local layouts run directly at **zero cost**.
   - Paid image generation stops **exactly once** before submission to present a unified batch quote. Includes exclusive submission locks, isolated `--dry-run` previews, timeout evidence capture, and missing-image detection to prevent accidental double billing.
5. **Pluggable Image Adapters**:
   - Ships with a zero-cost offline `mock` adapter and a zero-dependency stdlib HTTP adapter `ark_seedream` (Volcengine Ark Seedream).
   - Adding any other provider (OpenAI Images, Flux, Gemini, ComfyUI, etc.) takes 2 steps: subclass `BaseAdapter` and register it in `scripts/adapters/__init__.py`.
6. **Lightweight Self-Improvement**:
   - Single-file [references/lessons.md](./references/lessons.md) captures high-signal, deduplicated 3-part rules after multi-round edits or newly solved pitfalls — no database or background service.

---

## Requirements & Installation

- **Python 3.9+** and **Pillow** (`pip install pillow`)
- **Firefox** (for headless HTML/CSS/SVG → PNG rendering via `scripts/render_local.py`; override binary path with `FIREFOX_BIN`)
- **Image API key (optional)**: Not required for pure-local cards or `mock` runs. For `ark_seedream`, copy `.env.example` to `.env` and fill in `ARK_API_KEY` and model IDs.

Install into any `SKILL.md`-compatible coding agent (Claude Code, Codex, Antigravity, ZCode, etc.):

```bash
git clone https://github.com/kerwin-li-8888/xhs-image-remake.git

cp -r xhs-image-remake ~/.claude/skills/          # Claude Code
cp -r xhs-image-remake ~/.codex/skills/           # Codex
cp -r xhs-image-remake .agents/skills/            # Workspace-level .agents/skills
```

---

## Quick Verification (Zero Cost, No API Key)

```bash
# Inspect adapter capabilities
python scripts/gen_image.py capabilities --adapter mock

# Initialize a run archive (defaults to ./runs/<task>/run-...; override via XHS_IMAGE_REMAKE_OUT_ROOT)
python scripts/run_store.py init --task demo --mode A

# Render local HTML/CSS/SVG to PNG (supports --base-image for auto dimension alignment)
python scripts/render_local.py path/to/page.html path/to/output.png --width 1080 --height 1440
```

## License

[MIT](./LICENSE)
