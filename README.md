# Agentic Video

**让动画角色演一段已有的对白。** 给 Agent 一条参考视频、原声和动画素材库，它会读懂谁在和谁说话，从素材库挑出能接住这段问答的画面，再沿着原声剪辑、复看，导出 MP4。每条片由一个制作模型完成，可选 GLM 或 GPT-6 Luna。

例如，复刻《粉色娇嫩》时，Agent 从动画里挑了坐在木桩上的铠甲角色和举册子的小兽，让它们分别扮演皇帝和齐妃。原声保留了从嫌衣服到嫌年龄的转折，剪辑要解决的是每次换人说话时，观众能否认出轮到了谁。

[快速开始](#快速开始) · [剪辑循环](#剪辑循环) · [模型与素材配置](app/README.md) · [完整评测](eval/README.md)

## 与 ChatCut 的实跑对照

双方使用同一 GLM、同一份参考理解和原声，从同一素材库独立选材。对照组使用 ChatCut 官方 **Recreate a Video** 工作流。下表取十条参考中双方最终都交付了成片的七条，以 ChatCut 为比较基准。

| 指标 | Agentic Video 的表现 |
| --- | --- |
| 制作 token | **少 42.8%**，从收到参考理解计到成片冻结 |
| 制作耗时 | **短 40.2%**，按同一批作品逐片计时再求和 |
| 素材适配 | **平均盲评分高 13.6%**，Qwen 看静音原片，判断所选人物和场景能否演这段戏 |

**这七条里，100% 的作品都同时少用 token、耗时更短。** 全部启动任务的出片率、画面组织评分，以及每条片的核对数据，见[评测口径与完整结果](eval/README.md#glm-全库出片配对)。

## 快速开始

在仓库根目录安装。环境需要 Python 3.10+、FFmpeg 和 FFprobe。

```bash
python -m pip install .
omni-video-agent produce --help
```

配置制作模型后，准备参考视频、与原声绑定的逐句时钟，以及全库素材目录，运行一次完整制作。[模型配置与输入格式](app/README.md)

```bash
omni-video-agent produce --provider glm \
  --reference-video reference.mp4 --clock clock.json \
  --catalog catalog.json --audio original.m4a --run runs/demo
```

打开 `runs/demo/freeze.json`，其中的 `film` 指向可播放的 MP4；全库选材没有交付可用片段时，`status` 为 `source_gap`。重跑同一条命令可恢复会话。要先在本机试通流程，可以运行下面的测试，它会生成小段视频和原声，用固定模型响应驱动真实 FFmpeg 出片。

```bash
python -m pip install '.[test]'
python -m pytest -q tests/test_production.py
```

## 剪辑循环

| 模型要决定什么 | 工具执行后会得到什么 |
| --- | --- |
| 哪一段素材值得用 | 全库选材返回连续源片区间、人物对应和待核实之处。`inspect_source` 可取回指定源帧区间的画面。 |
| 一句对白该切给谁 | `edit_dialogue` 按角色或句号调整剪表。程序校验源帧边界和原声时钟，把已执行的修改或具体错误写回对应的调用 ID。 |
| 这版能不能交付 | `watch_cues` 返回指定台词附近的成片及对应帧号。模型可以局部改剪，也可以用 `finish` 交付并注明仍有疑问的句子。 |

每一轮都保存剪辑版本、已看到的证据和工具回执。要追查一句话为什么切错了人，可以沿着该句的成片区间回到源帧，再看当轮模型实际收到了什么。Qwen 仅在成片冻结后独立评测。[运行记录说明](app/README.md#查一条运行)

读源码可从 [启动入口](app/__main__.py) 进入 [制作编排](app/pipeline.py)，再看 [参考理解与选材](app/selection.py)、[剪辑决策](app/editor.py) 和 [时间轴编译](app/domain/timeline.py)。早期实验和旧版命令保存在[历史版本](https://github.com/Seven-creater/agentic-video/tree/archive/layered-main-119557a)。
