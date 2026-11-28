# INC-20261129-10 剧本剧情审核回复被服务商中途截断，创作链文本步骤没有退路，18 粉色娇嫩停下

| 项 | 内容 |
|---|---|
| 发现日期 | 2026-11-29 |
| 影响范围 | A 线创作链经 `StoryDialogue.call` 的所有文本步骤（剧本初稿、剧情审核、修订、改编方案等）；致命停机（`provider_output_cut`） |
| 状态 | 已修复并部署（发布 `scene_v1_schedule_fa323ce9ede2`，发布包首次带上 `story_dialogue.py`），18 于 05:3x 从断点续跑，结果待补 |
| 相关提交 | d6fa5b9 |
| 相关任务 | `trials/fast_template_20261128_203834_18_粉色娇嫩_01_cf92d15e4b16` |

## 1. 问题长什么样
- 18 开跑 42 分钟、37 次请求后，05:20 停在 `provider_output_cut:material_scene_script_story_review_1_0:glm_037_material_scene_script_story_review_1_0`。
- 审核回复写到 `reference_checks` 第 5/7 条的证据中途断流，之后 opencode 收尾步追加 "Maximum steps for this agent have been reached"。

## 2. 怎么查出来的
1. GLM-5.3（max）只读诊断 `batch_diag_20261128/18__1129_0520_glm.md`：断流形态与 INC-20261129-05 相同（步结束原因 `unknown`，后面跟收尾步）。
2. 今晚第三次截断：选片（INC-20261129-05，已加紧凑重试）、素材决策（INC-20261117-02，剔除素材）各有退路；`story_dialogue.py` 里没有任何 `ProviderOutputCut` 处理，剧情审核、剧本初稿等单发文本步骤都会直接停。
3. 截断前已写出的 5 条审核全部 `preserved=true`，停在"送达"而不是"判断"。
4. 核对 `pipeline.py`、`story_dialogue.py`、`reference_story.py` 本地与生效发布逐字节相同，`autonomous_material.py`、`material_browser.py` 被 `activate.py` 锁定不改，所以修在 `StoryDialogue.call`（它继承 `Discovery`，素材浏览也用同一个对象）。

## 3. 根因
流程分支缺退路（代码问题）：服务商中途断流时，创作链的文本步骤没有通用降级，只在两处单独补过。

## 4. 解决方案
- `StoryDialogue.call` 覆盖 `Discovery.call`：文本步骤（无媒体）抛 `ProviderOutputCut` 时，记录截断内容，再发一次 `<原阶段名>_cutretry`：原提示加一段说明——上次被截断，这次只输出 JSON，各说明、证据字段每项不超过 40 字，其余要求不变。校验函数不变；再被截断照旧停。
- 已有自己处理方式的阶段（`material_scene_browser_decide*` 剔除被截素材、`material_scene_sequence_rank*` 紧凑选片）不重复重试。
- 续跑时已入账的截断回复复用时同样抛 `ProviderOutputCut`，随后走 `_cutretry`。
- 通用性：只看"文本步骤被截断"这一事件，覆盖创作链所有经 `StoryDialogue` 的文本阶段。

## 5. 为什么不用其他方案
- 改 `pipeline.py` 的调用循环：影响所有路线，改动面太大。
- 改 `autonomous_material.Discovery.call`：该文件被发布检查锁定为认可版本。
- 只给剧情审核单独加：下一个被截断的文本步骤还会停。

## 6. 怎么验收
- 新增测试 `test_cut_text_reply_is_asked_once_more_shorter_except_where_handled`：剧情审核被截断后用 `_cutretry` 拿到结果；选片和素材决策阶段的截断照旧抛出。服务器回归 369 项通过。
- 18 续跑结果待补。

## 7. 量化数据
- 停机前 37 次请求、4 次修订、约 42 分钟。今晚服务商截断共 2 次（17 选片、18 剧情审核）。

## 8. 经验与后续
- 同一类外部故障出现第二次时，就应该在共同入口统一处理，而不是逐个阶段补。
- 截断记录里仍没有服务商原始结束码，审核型与断流型无法区分（同 INC-20261129-05）。
