---
name: xhs-image-remake
description: "小红书参考图复刻（支持同款复刻与换元素两种模式、逐元素判定生图模型或本地画、多图组图复刻与单图扩多角度摆拍）。触发词：参考图复刻 / 小红书复刻 / 照着参考图做 / 同款复刻 / 换产品 / 英文贴字换中文 / 换场景换道具 / 扩成多角度组图。全自动规划与执行，仅在产生生图费用前设置唯一整批报价停点；纯本地零费用路径直接执行。"
metadata:
  version: 0.1.0
---

# 小红书参考图复刻（`xhs-image-remake`）

按参考图（单张或一组）与用户真实产品素材，自动完成拆解、模式判定、逐元素「生图 vs 本地画」路由、组图编排、混合渲染合成、看图验收与留档。

> 本 Skill 完全自包含运行，不依赖外部闭源工作流或后台服务；生图模型通过轻量适配层可自由替换。

## 按需参考文档

- **模式 A/B 判定与组图编排**：[`references/modes-and-series.md`](references/modes-and-series.md)
- **逐元素路由矩阵与五类图核心工艺**：[`references/element-routing.md`](references/element-routing.md)
- **生图适配层协议与新增模型指南**：[`references/adapter-contract.md`](references/adapter-contract.md)
- **轻量自我改进经验库**：[`references/lessons.md`](references/lessons.md)（每次规划前仅扫读相关的 1–2 个小节）

## 端到端流程（全自动 + 唯一报价停点）

1. **接收输入**：参考图（单张/一组）+ 用户真实产品素材 + 文案或修改意图 + 目标张数（如有）。产品事实缺失时明确标为缺口或待核，绝不编造。
2. **全自动规划（零费用）**：
   - 先扫读 [`references/lessons.md`](references/lessons.md) 中与本次任务相关的 1–2 个小节，将命中规则转为本次约束。
   - **实际看图拆解**：逐张识别场景、构图、机位、动作、光影、产品关系、贴字/文字与图标/卡片。
   - **模式判定**：用户未明说时自动判 **模式 A（同款复刻）** 或 **模式 B（换元素）**（规则见 `modes-and-series.md`）。
   - **逐元素路由**：拆到元素级判定「本地画（HTML/CSS/SVG）」或「生图模型」，确定整图走纯本地 / 混合 / 纯生图（规则见 `element-routing.md`）。
   - **组图编排**：多图参考走组级设定（Series Bible）+ 逐张生成（模式 B 可带首镜 `style_anchor`）；单图扩多角度优先走原生 `sequential`，不支持时自动退回逐张生成。
   - **规划落盘**：调用 `scripts/run_store.py init` 初始化运行目录，将拆解要点、保留/替换清单、逐元素路由与待执行镜头写入 `run.json`。
3. **唯一停点：整批报价（仅涉及生图费用时触发）**：
   - 若全部元素均为本地画（零费用），**跳过本步直接进入第 4 步**。
   - 若需生图，先调用 `scripts/gen_image.py quote --adapter <name> --request <req.json>` 零费用核验凭证就绪态、分批计划与单价估算（未配置凭证或单张动作超限会直接拦截）。
   - 向用户一次性报清：**总张数、使用模型/适配器、单价与预计总价（或单价未知风险提示）、是否分批或退回逐张生成**。
   - **硬红线**：未获用户明确确认绝不提交任何付费请求；确认后一次性执行授权范围内的全部张数。
4. **自动执行**：
   - **生图层**：调用 `scripts/gen_image.py run --adapter <name> --request <req.json>`（`--dry-run` 预检隔离落盘于 `dry_run/<call_id>/`，不覆盖正式留证）。提示词须要求输出**无字干净底图**（包装固有文字除外）。同一输出目录单次与分批共用提交锁；遇超时（`timeout`）或返回张数不足（`incomplete_delivery`）均标 `ok=false`、保留锁与成功留证阻止同目录重入，须先查 `raw/` 与 `adapter_result.json`，绝不自动重发付费请求。
   - **本地层**：先实看生成底图确认主体与道具安全区，再编写可修改的 HTML/CSS/SVG 源码存入 `local/`，调用 `scripts/render_local.py <html_path> <out_png> --base-image <base_png>` 渲染合成至 `outputs/`。
   - 将实际提示词、产物路径与费用口径写回 `run.json`。
5. **视觉自检与交付**：
   - **必须实际看每一张最终成图**（绝不以退出码或文件尺寸代替看图结论；无法看图时如实说明视觉检查未完成）。
   - 核对：模式一致性、产品身份（品牌/瓶型/配色/规格）、光线与手势联动、底图无乱码字与水印残留、本地贴字准确且手机端可读。
   - **分层修正**：问题在哪一层改哪一层（改字/改标注仅改本地层，不动底图）；若需追加付费重绘且超出已授权预算，重新报价。
   - 交付最终成图 + 一段简短说明（所用模式、哪些生成/哪些本地画、是否退回逐张），并调用 `scripts/run_store.py write-summary` 写入 `summary.md`。不产出并排对比图或长篇报告。
6. **轻量经验沉淀（低打扰按需触发）**：
   - 仅当满足其一时触发：① 首稿后实质修改 ≥ 2 轮；② 排查并解决了新工具/模型坑；③ 用户显式要求记录。
   - 常规一遍过不触发。达到自动触发条件时，在交付说明末尾附一句简短确认（如「本次有 1 条可复用经验，是否写入 `lessons.md`？」），确认后按 `lessons.md` 规则查重落盘。

## 留档目录与脚本速查

默认留档根：`./runs/<任务>/run-YYYYMMDD-HHmmss/`（可通过环境变量 `XHS_IMAGE_REMAKE_OUT_ROOT` 或 `--out-root` 覆盖），内含 `run.json`、`summary.md`、`gen/`、`local/`、`outputs/`。

```text
python scripts/run_store.py init --task <任务名> [--out-root <目录>] [--mode A|B]
python scripts/gen_image.py capabilities --adapter <mock|ark_seedream>
python scripts/gen_image.py quote        --adapter <mock|ark_seedream> --request <req.json>
python scripts/gen_image.py run          --adapter <mock|ark_seedream> --request <req.json> [--dry-run]
python scripts/render_local.py <local/page.html> <outputs/final.png> [--base-image <base.png>]
```

## 边界与红线

- 本期不做：纯风格重构（连构图机位一起重设计）、并排对比图、可视化拆解报告、视频、逐图坐标/字号参数表。
- 不硬编码任何 API 密钥、Endpoint ID 或单价；所有生图调用必须经由 `scripts/gen_image.py` 与适配层。
