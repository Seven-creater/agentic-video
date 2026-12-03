# Agentic Video

用参考视频的原声和对白时钟，从已有动画库挑选画面，剪成一条新的对白短片。一次制作由同一个模型完成参考理解、选材、组镜、复看和停止判断，可选 GLM 或 GPT-6 Luna。

## 从哪里启动

安装 Python 3.10+、FFmpeg 和 FFprobe。在项目根目录运行：

```bash
python -m pip install .
python -m app produce --help
python -m app produce --provider glm \
  --reference-video reference.mp4 --clock clock.json \
  --catalog catalog.json --audio original.m4a --run runs/demo
```

安装后的 `omni-video-agent produce` 是同一入口。运行结束看 `runs/demo/freeze.json`，其中有成片路径、指纹或选材报缺状态。重复使用相同输入和运行目录可续跑。[模型配置、输入格式与故障恢复](app/README.md)

## 顺着一条视频读代码

| 步骤 | 打开哪个文件 | 它做什么 |
| --- | --- | --- |
| 1. 启动 | [app/__main__.py](app/__main__.py) → [app/pipeline.py](app/pipeline.py) | 解析参数，绑定参考、原声、素材及模型，接起各步 |
| 2. 理解参考，挑素材 | [app/selection.py](app/selection.py) | `read_reference` 提取分场、人物、对白与转折；`pick` 让模型读取全库文字候选，再选连续的原片区间 |
| 3. 决定怎么剪 | [app/editor.py](app/editor.py) → [app/tools/](app/tools/) | 模型选择看原片、调整对白画面、复看指定台词或交付，每笔工具调用收到独立回执 |
| 4. 渲染并冻结 | [app/domain/timeline.py](app/domain/timeline.py) → [app/infrastructure/media.py](app/infrastructure/media.py) | 将模型选的窗口编成逐句剪表，按源帧渲染，核对原声音轨和总帧数 |
| 5. 冻结后评测 | [eval/](eval/) | 独立评估选材、画面组织和剧情表达，也可离线回放已交付的剪表 |

`--reference-state` 可直接复用已冻结的参考理解；用一个或多个 `--source-clip` 代替 `--catalog`，可单测固定素材上的剪辑能力。两种入口都走同一个剪辑循环。

## 验证与历史

```bash
python -m pip install '.[test]'
python -m pytest -q
```

[端到端测试](tests/test_production.py) 会在本机生成视频和原声，用固定模型回执跑通制作、冻结与独立评测。十条实际视频的历史成绩单独记录在 [评测结果](eval/README.md)。

旧实验、知识卡、批处理脚本及旧版命令保存在完整标签 [archive/layered-main-119557a](https://github.com/Seven-creater/agentic-video/tree/archive/layered-main-119557a)。需要运行旧版时，可用独立工作区检出：

```bash
git fetch origin --tags
git worktree add --detach ../agentic-video-119557a archive/layered-main-119557a
```
