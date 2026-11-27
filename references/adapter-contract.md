# 生图适配层统一协议与扩展指南

上层 `SKILL.md` 与编排流程不直接依赖任何具体生图模型，统一通过 `scripts/gen_image.py` 调用已注册的适配器。

---

## 1. 统一调度 CLI

```text
python scripts/gen_image.py capabilities --adapter <name>
python scripts/gen_image.py quote        --adapter <name> --request <req.json>
python scripts/gen_image.py run          --adapter <name> --request <req.json> [--dry-run]
```

### 统一请求结构（`req.json`）

```json
{
  "task_id": "20261127-demo",
  "shot_id": "shot-01",
  "operation": "text2img | img2img | multi_ref | sequential",
  "prompt": "...",
  "references": [
    {"path": "绝对路径或URL", "role": "reference | product | style_anchor"}
  ],
  "size": "1536x2048",
  "count": 1,
  "quality_tier": "default | high",
  "out_dir": "runs/demo/gen/shot-01"
}
```

- 单张动作约束：`text2img` / `img2img` / `multi_ref` 为单张动作，报价与执行前均强制 `count = 1`；多镜头套系请拆分为逐张请求，单图扩多角度请使用 `operation = "sequential"`。
- 可选字段：`fallback_prompts`（当 `sequential` 自动退回逐张时按序提供各镜分镜提示词）、`batch_prompts`（当超限 `sequential` 自动分批时按序提供各批提示词）、`adapter_options`（适配器私有选项，如 `mock` 的 `simulate_no_sequential: true`、`ark_seedream` 的 `timeout_seconds`）。

### 统一返回结构（`adapter_result.json`）

```json
{
  "ok": true,
  "adapter": "ark_seedream",
  "route_or_model": "your-model-id",
  "operation": "multi_ref",
  "fallback_used": false,
  "fallback_reason": null,
  "images": ["绝对路径/image_000.png"],
  "requested_count": 1,
  "generated_count": 1,
  "cost_estimate": {
    "currency": "CNY",
    "unit_price": 0.12,
    "total": 0.12,
    "source": "configured_estimate | live | zero | unknown"
  },
  "error_category": null,
  "recovery_note": null,
  "raw_dir": "绝对路径/raw"
}
```

- 标准 `error_category` 取值：`input` / `config` / `auth` / `local` / `network` / `timeout` / `rate_limit` / `moderation` / `permission_not_open` / `server` / `incomplete_delivery` / `unknown`。

---

## 2. 报价核验与付费安全红线

1. **零费用前置核验与凭证闸门（`quote` + `run`）**：
   - 生图前必须调用 `gen_image.py quote`，检查凭证就绪态与费用口径；未通过凭证检查时 `quote` 返回 `ok: false`、`auth_ok: false`、`error_category: "auth"`，`run`（非 `--dry-run`）同样会在 `check_ready_for_run()` 直接拦截，绝不发出付费请求。
   - 若无实时单价来源，适配器必须将 `cost_estimate.source` 标为 `configured_estimate` 或 `unknown`，并提示以平台真实账单为准。
2. **整批一次确认与统一分批计划**：
   - `gen_image.py` 在 `quote` 与 `run` 阶段复用同一份合规 `execution_plan`（`direct` / `batched_sequential` / `fallback_single`）。
   - 当 `operation="sequential"` 且参考图数 + 目标张数超出单次原生上限（如 `references + count > 15`）时，自动按上限拆分多批，第 2 批起携带第 1 批首图作为 `style_anchor`，并计入 1 张参考图额度；任意前批失败时立即停止后续批次并保留已成功产物。
3. **跨入口统一防重复提交锁与 `--dry-run` 目录隔离**：
   - 同一 `out_dir` 的单次与分批/退回正式入口共用独占锁 `raw/adapter.submission.lock` 与目录协调锁 `raw/.dir.coord.lock`，并统一扫描正式留证（`adapter.submission.lock`、`submission.started.json`、`batch_submission.started.json`、`adapter_timeout.json`、`last_error.json` 及正式 `adapter_result.json`）。
   - `--dry-run` 一律隔离写入 `out_dir/dry_run/<call_id>/`，绝不污染或覆盖正式目录。
4. **缺图收敛与超时保护**：
   - 执行后强制比对 `generated_count` 与 `requested_count`：下载不完整或返回张数不足一律标 `ok: false`、`error_category: "incomplete_delivery"` 并保留已成功产物，严禁自动重发。
   - 超时后保留 `raw/adapter.submission.lock` 并写入 `raw/adapter_timeout.json`，防止同目录再次提交造成重复扣费。
5. **原生组图自动退回**：
   - 当适配器声明 `supports_sequential=false` 时，`gen_image.py` 在 `quote` 阶段提前标注 `fallback_will_be_used=true`，在 `run` 阶段自动拆分为 `count` 次单张生成，汇总结果并标明 `fallback_used=true`。

---

## 3. 内置适配器说明

### 3.1 `mock`（零费用离线演示与测试）

- 无需任何 API Key 或网络请求，用 Pillow 生成带任务信息水印的占位 PNG。
- 支持通过 `adapter_options: {"simulate_no_sequential": true}` 或环境变量 `MOCK_SUPPORTS_SEQUENTIAL=0` 演练原生组图自动退回逐张生成的全流程。

### 3.2 `ark_seedream`（别名 `seedream`，火山方舟独立 HTTP 适配器）

- 仅依赖 Python 标准库（`urllib.request`），零第三方依赖；配置见根目录 `.env.example`：
  - `ARK_API_KEY`（必填，仅走 HTTP Header，绝不写入任何落盘文件）
  - `ARK_BASE_URL`（默认 `https://ark.cn-beijing.volces.com/api/v3`）
  - `ARK_MODEL_DEFAULT`（`quality_tier="default"` 单图/多参考模型或 Endpoint ID）
  - `ARK_MODEL_HIGH`（可选，`quality_tier="high"` 高阶档位模型）
  - `ARK_MODEL_SEQUENTIAL`（可选，原生组图模型如 Seedream 4.0；未配置时自动向 `gen_image.py` 声明 `supports_sequential=false`，无缝退回逐张生成）
  - `ARK_UNIT_PRICE_DEFAULT` / `ARK_UNIT_PRICE_HIGH` / `ARK_UNIT_PRICE_SEQUENTIAL`（可选本地估算单价，未配置则诚实标为 `unknown`）

---

## 4. 新增生图模型接入指南（仅需 2 步）

想接入 OpenAI Images、Flux、Gemini Image、ComfyUI 等任意模型，只需：

1. 在 `scripts/adapters/` 下新增 `<model>.py`，继承 `BaseAdapter` 并实现 `capabilities()`、`quote(request)`、`run(request, dry_run=False)`（若需付费前强检凭证，覆写 `check_ready_for_run(request)`），返回本协议规定的标准 JSON 结构。
2. 在 `scripts/adapters/__init__.py` 的 `ADAPTER_REGISTRY` 中注册名称（如 `"openai": OpenAIImageAdapter`）。

上层 `SKILL.md`、`gen_image.py`、`run_store.py` 与工作流无需任何改动。
