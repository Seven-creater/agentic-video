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

## 锁定画面素材和配音后重剪对白

已有冻结剪辑时，把 `EDIT_RUN_DIR` 指向新的空目录，保留原来的 `EDIT_AUDIO` 和 `DIALOGUE_CLOCK`。使用与时钟指纹一致的原参考视频和父版组目录。父版包含 `state.json`、`frozen.json`、全长源窗以及上一级的 `common.json`。

```sh
python ops/agent/relation_edit/edit.py B --dialogue-pass "$PARENT_GROUP" --reference-video "$REFERENCE_VIDEO"
python ops/agent/relation_edit/dialogue_blind.py "$EDIT_RUN_DIR"
```

制作 GLM 先结合原参考、固定声轨核对对白，再从池内逐帧提取卡通嘴部轮廓，检查开闭动作、演员身份、遮挡和大动作。全画面另做一次不告知目标说者的辨认。剪辑工具接受句号和一或多个口型片段；同一句可以组合多个短段，原地讲话可循环，最后一段可以用到该句结束。渲染后在成片重查同一演员的开闭，分别保留逐帧结果和全画面说者判断。字幕出现、一次张嘴、逐帧有变化各有不同含义。使用原片对齐配音和 30 fps 卡通源窗；其他画风未验证。

`dialogue-state.json`、`dialogue-frozen.json` 和 `ledger/` 可核对实际决定、停止原因和费用。若旧版尚有未验台词，可显式加 `--recheck-dialogue` 从原时间线和账本继续。制作请求和 token 上限由 `SPEECH_REQUEST_LIMIT`、`SPEECH_TOKEN_LIMIT` 控制。独立盲评读取冻结指纹；短句按原速播放，再附上同一目标区间的顺序实帧，保留读不出的结果。

## 批测前检查与单片生产

清单以模板编号为键。每项含 `reference`、`reference_sha256`、`asr`、`audio`、`range`，以及可选的 `clock` 路径。默认时钟文件在清单同目录的 `片号-clock.json`。原声时钟可用 `audio_clock.py` 从指纹匹配的参考转写建立。以下示例在配置好素材目录和媒体服务器的环境中执行。

```sh
python ops/agent/relation_edit/preflight.py "$MANIFEST" "$CHECK_REPORT"
python ops/agent/relation_edit/run_case.py "$MANIFEST" "$FILM" "$BATCH_DIR" \
    --max-calls "$PRODUCTION_CALLS" --max-tokens "$PRODUCTION_TOKENS" \
    --judge-calls "$JUDGE_CALLS" --judge-tokens "$JUDGE_TOKENS" --evaluate
```

预检逐条核对参考、转写、音轨、配音时钟与范围，不调用模型。第二条命令只跑指定片号。同批次目录保存总预算，每条片有自己的本地账本，远端请求名绑定持久化的运行身份。同一命令重启按阶段产物指纹继续。供应商状态未知时保留预占与原请求身份。输出包括 `episode.json`、`outcome.json`、`metrics.json` 及各阶段账本。批次总额与每片阶段额度同时生效，评测单列。

制作 GLM 自选参考中值得重看的位置，交接时保留实际读过的片段指纹和仍存疑的内容。根据参考的画内对白、画外音和视觉段落决定是否进入对白重剪。生产入口允许 GLM 在对白重剪中回库、核实源窗、修改、局部复看或停止。固定素材专项可继续用前述 `--dialogue-pass`，默认锁池。检出口型轮廓之外还会比对实际渲染出的三个嘴部姿势，并保留说者归属与动作重复证据。作品状态分别记录主动交付、主动报缺和预算冻结。

冻结后评审单独读取原参考、静音成片和带声成片。各次自由复述互相隔离。比对时使用实际音轨指纹校准听觉判断，存在矛盾的项目留待复核，无画内对白时说者项可以不适用。

## 跨片记忆和 Skill

`experience_release.py freeze` 从已有经验注册表选择基线、稳定或候选轨道，固定素材索引、开发片来源及记录版本。指定 `--memory` 启用素材事实，`--candidate-id` 可只替换一条候选 Skill。把输出用 `run_case.py --experience 包路径` 传入。工作状态、搜索记录与断点始终属于本片。跨片事实按原素材指纹和时间区间匹配，制作回执能区分模型主动引用、试剪覆盖和正式时间线覆盖。

现有 `ops/agent/propose_skill.py` 从开发片的复核反馈生成候选。生成和对照都在独立实验里运行。用 `experience_release.py qualify STORE BASE_PACKET CANDIDATE_PACKET REPORT --pair 基线运行目录 候选运行目录 ...` 检查同输入、同策略的冻结结果。默认发布条件为至少两条不同且独立于训练片的成对结果、已评分维度无退步、质量有提高或总制作 token 降低。未能独立判定、有人重新打开、预算中断或候选版本已变时保留原稳定版。门槛只用于决定是否自动发布候选，生产和模块消融可分别运行。

### 固定批次与断点

整批入口为 `python ops/agent/relation_edit/run_batch.py "$MANIFEST" "$BATCH_DIR" --limits "$GLM_CALLS" "$GLM_TOKENS" "$JUDGE_CALLS" "$JUDGE_TOKENS" --evaluate`。可重复传 `--film` 指定专项范围。首次启动保存各片原声范围、指纹、片序、素材库、代码、经验和配额。重启使用同一命令和目录，单片失败的日志及已完成片的冻结结果都保留。按计划选用片号，调参用过的片单列。

冻结后的带声参考和带声成片各自独立回答原声时钟的首、中、末转写区间。评审只收到时间，先自由辨认，再比对说话人在故事中的作用。ASR 粗分段可以跨句，三段抽查仅覆盖列出的区间。声画判断矛盾、观测缺失或归属不明时保留未知。短句嘴部复核可另用逐句专项。

### 中断、交付与经验回查

主剪预算恢复沿用原生调用编号和实际拒绝草稿。遇到 `provider_unknown` 时保留原运行目录和账本，同键取回。生产网桥的同一目录默认每个模型最多同时执行 3 个请求。远端可用 `MONTAGE_PROVIDER_CONCURRENCY` 设置额度，同机多个网桥可将 `MONTAGE_PROVIDER_SLOT_DIR` 指向同一锁目录。部署网桥时需一起更新远端的 `model_request.py`。

批次调度和 `run_batch.py --reconcile BATCH` 都会更新 `dispatch/alerts.json`。冻结视频缺失或哈希、音轨、帧数、时间线不符时，先按 `resume_at` 恢复该阶段。模型花费分别从制作和独立测评账本读取，未结算请求在告警中保留。

主剪可用 `EDIT_CONTEXT_FOLD=1` 启用工作上下文折叠。GLM 可以通过 `read_context` 分页读回证据，通过 `recall_action` 查完整历史回执。默认值为 0，便于与已验收首剪做同输入对照。人工反馈可用 `experience_release.py feedback ROOT --film-sha SHA --text 原话` 绑定成片。定位到具体区间时可加 `--frames 起帧 止帧`。候选流程的晋级继续走单独的留出片实验。
