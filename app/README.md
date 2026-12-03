# 运行与恢复

制作入口是 [__main__.py](__main__.py)，制作顺序见 [pipeline.py](pipeline.py)。[composition.py](composition.py) 为每次会话装配一个制作模型，共享选材与剪辑预算。默认每条 17 次请求、122,000 token，各阶段另有上限。

## 准备输入

- `--reference-video` 是待理解的参考视频。与它一起提供 `--clock`，其中的 `fps` 为 30，`total_frames` 为总帧数，`audio_sha256` 为 FFmpeg 对原始音频流的哈希。每条 `lines` 记录说话人 `role`、台词 `text` 和左闭右开的成片帧区间 `out`。
- 已有 `reference-state.json` 时，可用 `--reference-state` 替代参考视频和时钟。这个文件含 `clock`、`scenes`、`role_key` 和 `gag`。两种模式都通过 `--audio` 提供同一原声。
- `--catalog` 指定全库文字目录。其 `scenes` 表将场号映射到描述数组，第二项用 `|内容` 分隔元信息和画面描述。`windows` 表以 `s1:1` 形式的窗口号为键，记录 `source`、`source_sha`、`start`、`end`（秒）、`action`、`speech`、`people`。
- 也可以用 `--source-clip 第一段.mp4 --source-clip 第二段.mp4` 提供固定素材。模型从素材概览和逐句时钟决定怎么分配镜头。[完整的小型输入示例](../tests/test_production.py)

## 模型配置

**GLM**。在模型服务器安装本项目，并配置 `Z_AI_API_KEY`。制作客户端使用 `MONTAGE_SSH`（接受远端命令的包装器）、`MONTAGE_SYNC`（接受本地文件和远端目的地的同步程序）、`MONTAGE_HOST` 和 `MONTAGE_REMOTE_DIR`（其下有可写的 `media/` 与 `receipts/`）。`MONTAGE_REMOTE_PYTHON` 指向装有本项目的远端 Python。网关通过标准输入输出调 [app.worker](worker.py)。已部署的旧 `model_request.py` 也能使用同一请求协议。

**GPT-6 Luna**。用 `--provider luna` 并在环境中配置 `OPENAI_API_KEY`。网关把视频转成带时间戳的实帧，每段最多 24 张。原配音保留在导出中。目录中的源片可以在本机；配置 `MONTAGE_SSH` 时按远端素材位置截取。

**Qwen**。评测命令单独调用模型服务器，需要 `DASHSCOPE_API_KEY` 和服务端的 curl。GLM、Qwen 均可从原有服务器配置相邻的 `credentials.json` 读相应凭据；`MONTAGE_SERVER_CONFIG` 可指定配置路径。[冻结后评测](../eval/README.md)

## 查一条运行

| 想核对什么 | 运行目录里的文件 |
| --- | --- |
| 参考理解怎样传给选材 | `reference-state.json`、`目录召回.json`、`粗选.json` |
| 模型最终选了哪段 | `文字选材冻结.json`、`交付原片.json` |
| 哪次调用被拒或花了多少 token | `ledger/`、`budget.sqlite`、`case.sqlite` |
| 第几版改了哪句、看过什么证据 | `runs/G11-after/session.json`、`trace.json`、各版 `edit.json` |
| 是否真正出片 | `freeze.json` 中的 `film`、`film_sha` 和 `status` |

`G11-after` 是沿用的会话目录名，已有冻结剪表可以继续回放。同输入重进，已冻结的文件先验指纹。请求已派发但回执缺失时，先核对服务端账本中的同一个请求 ID，再决定如何继续。
