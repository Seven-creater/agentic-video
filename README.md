# Agentic Video

给一段参考视频、一份带人物和起止帧的原声台词表，以及动画素材目录，Agent 从全库选出能用的场景，按原声剪出新片。制作时由一个模型决定选什么、怎么切、要不要复看和何时交付。默认走 GLM，也可选 GPT-6 Luna。Qwen 在成片冻结后独立评分。

## 从哪里读代码

```text
app/                       → src/omni_story/app（可安装的 Python 包）
├── domain/                素材目录、人物绑定、源帧边界、对白时间轴
├── application/
│   ├── usecases/          从参考理解、全库选材到剪辑和冻结
│   ├── agents/            单模型剪辑循环、版本和停止判断
│   ├── tools/             工具菜单、参数、局部看片与逐调用回执
│   └── prompts/           参考理解、选材与对白剪辑约定
├── infrastructure/        模型网关、SQLite 预算、FFmpeg 和音频时钟
├── presentation/cli.py    命令行入口
├── composition.py         为一次制作装配模型与请求预算
└── worker.py              远端模型请求执行入口

knowledge/                 素材筛选和剪辑知识卡
eval/                      历史剪表回放、评测口径与十条基线成绩
tests/agent/               工具、续跑、时间轴和端到端离线回归
docs/                      设计演化、故障记录与部署方法
```

阅读一条真实调用链，可以从 [produce](src/omni_story/app/application/usecases/produce.py) 进入 [选材](src/omni_story/app/application/usecases/selection.py)，再看 [剪辑 loop](src/omni_story/app/application/agents/dialogue_editor.py) 如何依靠带调用 ID 的回执决定下一步。素材知识卡在 [craft_knowledge](src/omni_story/library/craft_knowledge)，已安装包也能读取。

## 运行一条参考

安装 Python 3.10+、FFmpeg 和 FFprobe。在仓库根目录安装对白制作依赖。

```bash
python -m pip install -e '.[dialogue,test]'
omni-video-agent produce --help
omni-video-agent produce --provider glm \
  --reference-video reference.mp4 --clock clock.json \
  --catalog catalog.json --audio original.m4a --run runs/demo
```

`clock.json` 使用 30 fps，包含 `fps`、`total_frames`、原声音频流的 `audio_sha256` 和 `lines`。每句包含 `role`、`text`、左闭右开的帧区间 `out`。已有参考理解时，用 `--reference-state reference-state.json` 替换 `--reference-video` 和 `--clock`，这也是十条对照沿用的输入口径。需要单测剪辑时，用一个或多个 `--source-clip clip.mp4` 替换 `--catalog`。模型接入、素材字段和会话文件见 [架构与运行](docs/ARCHITECTURE.md)。

`freeze.json` 记录成片位置、指纹或报缺状态。`ledger/` 保留模型请求回执，`runs/G11-after/` 保留剪辑版本。原命令重进同一目录可续跑。看片结果与制作稳定性分开统计。[冻结后评测与历史结果](eval/README.md)

旧主分支归档在 [archive/main-before-layered-agent-20261203](https://github.com/Seven-creater/agentic-video/tree/archive/main-before-layered-agent-20261203)。[回滚操作](docs/ARCHITECTURE.md#版本与回滚)

<details>
<summary>已有工作流、旧入口与安装说明</summary>


从热点或自选参考视频出发，在已有素材库中创作新的短视频：理解参考的表达方式，检索可用画面，规划人物、镜头和对白，生成配音，完成粗剪、精剪与字幕。

素材不必讲述与参考相同的原故事。系统复用真实人物、动作和场景，通过新的组合与 TTS 表达参考的主旨。动作、反应、细节和环境镜头也参与叙事。

## 功能

- **自动选参考**：获取近期抖音挑战，比较多位作者的实际声画，识别共同玩法，挑选适合当前素材库的参考。
- **可复用视觉库**：按来源与时间记录人物外形、动作、物件、空间关系和条件用途。新参考先查库，只补看影响选材的局部。
- **参考驱动创作**：保留参考的主题、反差和表达形式，支持角色对白、旁白、混合及纯音乐视频。
- **声画联合规划**：先建立文稿和镜头覆盖，再按 TTS 实际时长排时；已收到的观察与音频可复用。
- **视觉叙事精剪**：选择关键变化，执行裁切、变速、停留，最终添加字幕并审核实际成片。
- **可选并发**：不同参考使用独立编辑进程，共享采集缓存；按内存和磁盘预算控制实际并发，渲染单独限流。

```mermaid
flowchart LR
    H[热点捕获或自选参考] --> R[理解主旨与表达方式]
    L[可复用视觉库] --> S[多候选检索与必要复看]
    R --> S
    S --> P[人物、镜头、对白联合规划]
    P --> D[按需TTS与实长粗剪]
    D --> F[视觉叙事精剪]
    F --> O[最终字幕、实际声画审核与输出]
```

## 先选画面，再写对白

需要让素材决定对白和结尾时，可用以下入口。Agent 分页比较全库场景，实看入围镜头，然后剪一条无声片。静音复看发现人物关系、互动或转折不清楚时，会补看新的源镜头。配音只覆盖最后选用的剪点。三轮后仍有误读时，会用已看过的素材再做一次段落取舍，按同一标准复看并保留未通过项。

```bash
python -m omni_story.agent.visual_story \
  --reference "$REFERENCE" --library "$LIBRARY" --server "$SERVER_CONFIG" \
  --run "$RUN_DIR" --intent "写下要保留的主要关系，以及哪些段落可以省"
```

同一委托、参考和素材库可用原命令续跑。运行目录的 `selected-picture.json` 保存每轮补选与盲看记录，`visual-story-result.json` 给出视频路径和逐句配音时间。

## 已选场景的对白剪辑循环

从已完成的 `visual_story` 会话开始。第一阶段锁定音轨，第二阶段允许按实际配音长度改台词、声画剪点和停顿。两个阶段均限于原场景已看过的源画面，每个候选都实渲染，并分别静音、带声审看。重进同一运行目录可读取已完成的模型、语音及渲染回执。

```bash
python -m omni_story.agent.edit_loop --parent "$VISUAL_STORY_RUN" --run "$EDIT_RUN" --rounds 2
python -m omni_story.agent.edit_loop_eval --run "$EDIT_RUN" --server "$SERVER_CONFIG" --per-round
python -m omni_story.agent.edit_loop_export --result "$EDIT_RUN/result.json" --out "$DELIVERY" --font "$CJK_FONT"
```

`result.json` 保存原版、循环内选中的两版、每轮修改和用量。`audit/result.json` 和 `audit/per-round.json` 保存独立换序结果。双顺序不一致时保留分歧，由创作者看片。需要区分反馈与多次尝试的作用时，运行 `python -m omni_story.agent.edit_loop_controls --parent "$VISUAL_STORY_RUN" --run "$EDIT_RUN"`。这会另外计费，固定音轨组独立试剪相同次数，放开对白组只试一次。

要保留参考剧本时，选择 `--follow-reference`。编辑先从父会话读取原参考和带时间的逐句转写，按原顺序保留连续段落，再按实际发声时长排画面。提供 `--dialogue-sheet` 时，文件须绑定参考 SHA-256，逐行列出原句编号、说者、核对后的原话和配词。两个音轨共用剪点，剪辑和复看都无权改动锁定文本。

```bash
python -m omni_story.agent.edit_loop --parent "$VISUAL_STORY_RUN" --run "$PASSAGE_RUN" \
    --follow-reference --intent "$DIRECTOR_NOTE" --through "$LAST_ORIGINAL_LINE" \
    --dialogue-sheet "$CHECKED_SCRIPT"
```

## 安装

服务器后台作业需要 Linux。建议 Python 3.13、Node.js 22、FFmpeg/FFprobe 和中文字体。模型连接使用 OpenCode 与官方 GLM 视觉 MCP；TTS 和实际声画审核使用配置的 Qwen 接口，视频处理可用 CPU。

```bash
git clone https://github.com/Seven-creater/agentic-video.git
cd agentic-video
python3.13 -m venv .venv
. .venv/bin/activate
pip install -e ".[library]"
```

私有运行目录通过 `OMNI_SERVER_HOME` 指定，保存配置、媒体、模型和任务记录。详见[服务器运行](docs/OPERATIONS.md)，这些文件不进 Git。

## 使用

### 自动捕获一个热点并创作

```bash
omni-hot-video start
```

### 批量创作，自己选择并发数

```bash
# 示例：总共制作10条，最多同时编辑2条。
# dry-run只查看资源容量，不捕获、不请求模型。
omni-hot-video batch --count 10 --concurrency 2 --dry-run
omni-hot-video batch --count 10 --concurrency 2
```

`--count` 是总任务数，`--concurrency` 是期望并发数，默认 2、可选 1–32。实际并发还会按内存、磁盘预算下调。默认保留 2GiB 磁盘，每条任务预留 512MiB 输出与 1GiB 内存，同时只运行一个 FFmpeg。32 是代码允许的配置上限，不表示任何服务器都能承载 32 路。

并发版本已完成离线调度与资源边界验证，尚未进行扩容后的真实多路模型端到端验证。参数和停止行为见[并发与空间管理](docs/OPERATIONS.md#并发与空间管理)。

### 自己指定参考

```bash
omni-server start \
  --reference /srv/media/reference.mp4 \
  --library /srv/media/movies \
  --visual-library /srv/agentic-video/shared/visual_library \
  --creative-audio \
  --asr-model-dir /srv/models/faster-whisper-small \
  --output /srv/agentic-video/shared/runs/my-video
```

### 建库和检索

```bash
omni-visual-library build --home "$OMNI_SERVER_HOME" \
  --library /srv/media/movies --store /srv/agentic-video/shared/visual_library \
  --output /srv/agentic-video/shared/runs/library-build

omni-visual-library search --store /srv/agentic-video/shared/visual_library \
  --query "拒绝 递交物件 惊讶反应" --limit 30
```

本地检索不发模型请求。首次建库会调用视觉模型；新素材需要建立对应记录。

## 输出与控制

启动命令返回 `job_id` 和 `output`，任务脱离 SSH 后继续运行。

```bash
omni-hot-video status --output "$OUTPUT"
omni-hot-video logs --output "$OUTPUT"
omni-hot-video stop --output "$OUTPUT"
```

单条任务的 `hot_result.json` 指向视频、参考来源、内容状态和用量记录；批量任务的 `batch_result.json` 列出各条独立输出。粗剪和精剪保留原文件，结果未知的请求不自动重发，已收到的结果不靠删除状态重新计费。

## 实现与边界

这是已完成真实服务器剪辑的研究原型。自动热点捕获也已接到精剪和声画审核，但素材适配、角色一致性和视觉叙事质量仍可能有缺口；正常退出不保证创作质量。模型采样不等于逐帧看懂，也不承诺逐音素口型同步。三个近期独立作者示例用于识别同款，不代表统计了全平台所有参与者。

不同参考采用不同声音策略：对白参考优先保留角色视角，音乐参考可以没有 TTS；字幕在最终语音时间确定后添加。无法表达关键动作时保留失败或候选状态。

配音客户端通过 HTTPS SSE 接收合成结果，完整结果到达后结束读取，不再等待长连接关闭；超时仍保留未决记录。创意音频流程先执行静音画面盲审，再审核真实声画，并在最终字幕烧录后检查完整画布的构图、字幕、变形与片尾内容。模型检查仍可能误判，原片对照及人工复核应保留原始审核记录。

仓库发布当前入口、运行所需模块、模板、文档和必要测试。旧实验运行、独立启动器、旧方案文档、电影、成片、模型和私密配置不随仓库上传。少量兼容模块仍是当前运行依赖，不是额外后台任务。

- [架构与数据流](docs/ARCHITECTURE.md)
- [服务器配置、并发、磁盘和结果](docs/OPERATIONS.md)
- [服务器公开网页采集与运行限制](docs/PUBLIC_CAPTURE.md)

## 开发

```bash
pip install -e ".[library,test]"
python -m pytest -q
python -m pip wheel . --no-deps --wheel-dir dist
```

四个公开入口：`omni-hot-video`、`omni-server`、`omni-visual-library`、`omni-audio`。源码位于 `src/omni_story`，模型决策与本地执行分开，媒体和请求记录保存在仓库外的运行目录。

</details>
