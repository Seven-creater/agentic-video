# 单 GLM 的工具调用与剪辑入口

制作调用由 GLM 决定。每次运行使用独立输出目录。选材脚本、剪辑脚本及 MCP 服务共用 `omni_story.agent.tool_contract` 的入参校验或回执逻辑。历史 A 路锁定素材池，B 路在剪辑过程中可继续检索。冻结后使用独立目录运行盲评。

## 输入与运行

在本分支安装项目与测试依赖。媒体端使用 OpenCV、Pillow、NumPy、SciPy、FFmpeg 和 FFprobe。对新的源窗执行本机字幕处理时需要 macOS Vision 和 swiftc。原始视频在配置好的素材服务器上。设置本次使用的 `MONTAGE_SSH`、`MONTAGE_SYNC`、`MONTAGE_HOST` 和独立的 `MONTAGE_REMOTE_DIR`，按部署环境指定 `MONTAGE_REMOTE_PACKAGE` 与 `MONTAGE_REMOTE_PYTHON`。将本分支的 `model_request.py` 放入该目录，建立 `media/`。远端使用已有供应商配置。

```sh
export PYTHONPATH="$PWD/src:$PWD/ops/agent/montage_intent"
# 在可读取素材库的主机导出目录，传回本地作为 VIDEO_CATALOG。
python ops/agent/montage_intent/export_catalog.py "$LIBRARY_ROOT" > "$VIDEO_CATALOG"

# 从原始参考视频生成参考记录。ASR 的指纹需与输入文件匹配。
python ops/agent/selection_handoff/read_reference.py "$REFERENCE_RECORDS" "$FILM" "$REFERENCE_VIDEO" "$REFERENCE_ASR"
# REFERENCE_RECORDS/<片号>/scoped-local.json 是 GLM 的带来源参考记录。
# SELECTION_RUN_DIR 是本次选材目录。生产选材采用保留提名依据的 B 组。
HANDOFF_GROUPS=B python ops/agent/selection_handoff/run.py "$FILM"
python ops/agent/selection_handoff/native.py "$FILM" B

# EDIT_RUN_DIR 是本次剪辑目录，EDIT_RUN_KEY 是其唯一模型请求前缀。
# EDIT_AUDIO 指定固定配音，DIALOGUE_CLOCK 中的哈希必须与同一配音的音频流匹配。
# EDIT_INPUT_DIR 是另行从参考视频起跑时使用的输入目录，可放 reference.mp4。
python ops/agent/relation_edit/from_handoff.py "$SELECTION_RUN_DIR" "$FILM" B
python ops/agent/relation_edit/edit.py B
```

如果沿用参考原声并调过配乐，可用 `audio_clock.py REFERENCE ASR_JSON EDIT_AUDIO OUT_JSON` 校验参考指纹、时长和逐秒波形偏移，建立与新音轨绑定的时间表。独立重配的声音用实际配音生成的时间表。ASR 漏词及判错仍需实看片核对。`EDIT_ASSET_CACHES` 可填已标明源文件指纹、入点和帧数的缓存目录，以系统路径分隔符分开。

## 跨场人物核对

对于前后主场共享角色的参考，GLM 可以按演员组合查询全库，在源帧图上确认每场的外观和交谈依据。剪辑复看按当前版实际成片组帧，按选角表核对可见的互动双方，再把缺口与源窗容量传回动作循环。相邻反打也可以提供证据。补搜、重组、继续核对或带缺口交付均由 GLM 选择。历史成片可用 `edit.py B --recheck-cast` 升级原来只比较外观重合的回执，费用累计在同一账本中。`EDIT_CALL_LIMIT` 与 `EDIT_TOKEN_LIMIT` 可设置本片的累计发送上限。

## 检查、恢复与评测

运行目录中的 `B/state.json` 保存已执行的动作、已看的区间、当前时间线和状态。每次执行工具前在 `ledger/` 写请求，收到实物或服务回包后再记录结果。请求额度和已知费用在 `budget.sqlite`。同目录续跑复用已确认的请求。旧版本因草稿不合法而退出的运行可显式用 `edit.py B --resume-rejected` 从原草稿恢复。结果未知的付费请求需核对供应商或远端持久化回执。同一工作目录只允许一个剪辑执行者。

选材提名和已有素材说明会随参考记录进入剪辑。参考含结构化对白角色时，剪辑表逐一绑定实际角色 ID，可以留下未知。复看返回片段内的依据帧，工具换算为成片帧，并保留源帧映射。局部改刀后，只能继承画面、声轨和两侧边界仍然相同的逐句观察。旧版关于全片的判断不能随单句继承。

`B/frozen.json` 写明实际交付状态、版本和媒体指纹。预算停止时也可留下可播放的最后一版。用 `blind_readout.py JUDGE_DIR OLD_FILM NEW_FILM` 在独立目录冻结并评两版，脚本会校验音轨相等。测试可先运行 `python -m pytest tests/agent`。历史素材的重放入口见同目录的 `verify_contracts.py` 与 `verify_recovery.py`，前者不请求模型，后者在真实失败草稿之后使用当前 GLM 做修复。
