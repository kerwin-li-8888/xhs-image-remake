# 小红书参考图复刻 xhs-image-remake

**专为小红书（RedNote）图文笔记打造的参考图复刻 Agent Skill：给一张或一组参考图与你的真实产品素材，自动逐元素决定「调用生图模型」还是「本地代码绘制」，按同款复刻或换元素模式批量产出可二次修改的新图。**

[English](./README.en.md) ｜ [SKILL.md](./SKILL.md) ｜ [模式与组图编排](./references/modes-and-series.md) ｜ [逐元素路由](./references/element-routing.md) ｜ [适配层协议](./references/adapter-contract.md)

---

## 为什么做这个 Skill

直接把参考图丢给生图模型做产品图，常见三个痛点：

- **文字乱码且不可改**：生图模型顺手画出的中文贴字、标题条、成分卡片常有错字畸变，想改一个字只能整图重抽；
- **换场景就漂移**：一组多镜图想把室内桌面换成户外露营，逐张生图容易每张木桌、光线、道具各长各的；
- **流程与模型强绑定**：规则散落在临时对话里，换一个生图模型就要重写整套提示词和脚本，且踩过的坑下次还会再踩。

`xhs-image-remake` 把这件事固化成一套**轻量、自包含、可自我改进的 Agent Skill**：

1. **逐元素「生图 vs 本地画」混合路由**：不是整张图二选一，而是拆到元素级判定——真实摄影场景、手部动作与产品光影交由生图模型输出**干净无字底图**；标题、贴字、信息卡与简单图标一律由本地 **HTML/CSS + SVG** 绘制并合成，字体 100% 准确、改字零费用不重绘。
2. **双模式明确分流**：
   - **模式 A（同款复刻）**：保留参考图的场景、构图、机位、动作与光影，替换真实产品与中文贴字；
   - **模式 B（换元素）**：保留机位、动作与构图节奏，整体替换场景、道具、光线与配色，并支持用首镜 `style_anchor` 锚定整组连贯性。
3. **组图双路径编排**：
   - **多图参考套系**：先建组级统一设定（Series Bible）再逐张生成，严格锁住每镜不同机位与动作；
   - **单张扩多角度摆拍**：优先调用原生组图能力（超限自动分批并首图锚定），当前模型不支持原生组图时自动退回逐张生成并明示说明。
4. **全自动 + 唯一报价停点**：拆解、模式判定、路由与规划全自动完成并落盘 `run.json`；**纯本地路径零费用直接出图**；涉及生图费用前统一算清整批总账等你确认，内置防重复提交锁、`--dry-run` 隔离与缺图保护。
5. **可替换生图适配层**：内置零费用 `mock` 模拟器与零第三方依赖的独立 HTTP 适配器 `ark_seedream`（火山方舟 Seedream 系列）；接入 OpenAI Images / Flux / Gemini / ComfyUI 只需新增 1 个适配文件并注册名称。
6. **轻量自我改进**：通过单一文件 [references/lessons.md](./references/lessons.md)（3 段式规则 + 查重 + 上限修剪晋升）在多轮修正或踩坑后沉淀经验，越用越稳、不建数据库。

---

## 两种模式一览

| 维度 | 模式 A：同款复刻 | 模式 B：换元素 |
|---|---|---|
| **锁定不变** | 场景、构图、机位、景别、手部/人物动作、光影与风格 | 机位、手部/人物动作、构图节奏与整体风格气质 |
| **替换内容** | 真实产品、图上贴字/文案（如英文换中文）、少量指定小元素 | 场景环境、配角道具、光线色温、配色与产品款色 |
| **强制联动** | 握持手势、瓶身比例、遮挡与阴影；贴字安全区 | 主光方向、环境反光色、道具情境合理性；首镜 `style_anchor` 跨镜锚定 |

> 当前边界：本期聚焦「保留机位节奏的同款复刻与换元素」，不包含「连构图机位也完全重设计」的纯风格重构、可视化拆解报告或视频。

---

## 安装与依赖

### 前置依赖

- **Python 3.9+** 与 **Pillow**（`pip install pillow`）
- **Firefox**（用于 `scripts/render_local.py` 将本地 HTML/CSS/SVG 无头渲染为精确尺寸 PNG；可通过环境变量 `FIREFOX_BIN` 指定路径）
- **生图模型 API（可选）**：纯本地排版路径与 `mock` 适配器完全零依赖、零费用；真实生图可配置 `.env` 使用内置 `ark_seedream` 适配器，或按 [适配层协议](./references/adapter-contract.md) 接入你自己的模型。

### 作为 Agent Skill 安装

适用于支持 `SKILL.md` 约定的编码代理（Claude Code、Codex、Antigravity、ZCode 等）：

```bash
git clone https://github.com/kerwin-li-8888/xhs-image-remake.git

# 按你的代理将整目录放入对应 skills 目录，例如：
cp -r xhs-image-remake ~/.claude/skills/          # Claude Code
cp -r xhs-image-remake ~/.codex/skills/           # Codex
cp -r xhs-image-remake .agents/skills/            # 项目级 .agents/skills
```

---

## 快速开始

### 1. 在对话中直接调用 Skill

- **纯排版 / 图文混排参考（零费用直出）**：
  > 使用 `$xhs-image-remake`，照着这张四宫格参考图，按我的产品资料全本地重做一张 Q&A 卡片。
- **模式 A（同款复刻组图）**：
  > 使用 `$xhs-image-remake`，按这组实拍参考图和我的产品原片做同款复刻，英文贴字换成中文。
- **模式 B（换元素组图）**：
  > 使用 `$xhs-image-remake`，保留这组参考图的机位和手部动作，换成我的产品，场景换成清晨户外露营木桌与保温杯。
- **单张扩多角度摆拍**：
  > 使用 `$xhs-image-remake`，按这张参考图和我的产品素材扩成 3 张不同机位的多角度摆拍组图。

### 2. 零费用命令行自检（无需 API Key）

```bash
# 查看已注册适配器能力
python scripts/gen_image.py capabilities --adapter mock

# 初始化运行目录（默认落盘 ./runs/<task>/run-...，可用 XHS_IMAGE_REMAKE_OUT_ROOT 覆盖）
python scripts/run_store.py init --task demo --mode A

# 本地 HTML/CSS/SVG 渲染为 PNG（支持 --base-image 自动对齐底图尺寸）
python scripts/render_local.py path/to/page.html path/to/output.png --width 1080 --height 1440
```

### 3. 启用火山方舟 Seedream 独立适配器（`ark_seedream`）

复制 `.env.example` 为 `.env` 并填写环境变量：

```bash
cp .env.example .env
# 填入 ARK_API_KEY、ARK_MODEL_DEFAULT（以及可选的 ARK_MODEL_HIGH / ARK_MODEL_SEQUENTIAL）
```

随后即可通过 `--adapter ark_seedream`（或别名 `--adapter seedream`）执行 `capabilities` / `quote` / `run --dry-run` / `run`。若未配置 `ARK_MODEL_SEQUENTIAL`，请求多角度 `sequential` 组图时 `gen_image.py` 会自动退回逐张生成并明示。

---

## 目录结构

```text
xhs-image-remake/
├── SKILL.md                      # Skill 主入口（端到端流程、唯一报价停点、看图交付红线）
├── references/
│   ├── modes-and-series.md       # 模式 A/B 判定与联动规则、组图双路径编排
│   ├── element-routing.md        # 逐元素「生图 vs 本地画」判定矩阵 + 五类图核心工艺
│   ├── adapter-contract.md       # 生图适配层统一协议与新增模型指南
│   └── lessons.md                # 轻量自我改进经验库（单文件 3 段式规则）
├── scripts/
│   ├── gen_image.py              # 统一生图调度 CLI（分批、退回、防重复提交锁、dry-run 隔离）
│   ├── render_local.py           # 本地 HTML/CSS/SVG → Headless Firefox 截 PNG
│   ├── run_store.py              # 运行目录与 run.json / summary.md 留档管理
│   └── adapters/
│       ├── __init__.py           # 适配器注册表
│       ├── base.py               # 抽象基类、防重交锁与目录协调锁
│       ├── mock.py               # 零费用离线模拟适配器
│       └── ark_seedream.py       # 零第三方依赖的独立 HTTP 适配器（火山方舟 Seedream）
├── .env.example                  # 环境变量配置样例
├── CHANGELOG.md
├── VERSION
└── LICENSE                       # MIT
```

---

## 开源与安全说明

- 本仓库仅包含 Skill 规范、脚本与通用经验模板，不含任何私有密钥、真实业务素材或第三方版权截图。
- 生产防呆：`gen_image.py` 与 `adapters/base.py` 强制同目录单次提交锁、演练隔离与缺图检测，避免超时重试造成重复扣费。

## License

[MIT](./LICENSE)
