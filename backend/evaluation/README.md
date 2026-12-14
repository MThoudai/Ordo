# 评测接口

日常回归继续提交 `intent_cases`、`dialog_cases`，可以任选一项。整批意图算一个条目，每轮对话各算一个条目。多轮对话在末轮检查指定的角色、意图、工具和实体。对话执行成功、指定检查通过、Judge 四维均分达到 0.75 才通过。评分失败单独计数。

网页的评测中心和 API 使用同一套任务与报告。开启令牌鉴权后，评测接口需要管理员权限。前端通过 `/api` 代理访问后端，下文列出直接访问后端时的路径。

## 在网页上完成一次评测

1. **对话回归** 保留原来的单轮按钮。导入 JSON 时可提供 `intent_cases` 和 `dialog_cases`。一条对话用 `question` 表示单轮，用 `turns` 数组表示多轮，最后一轮核对标注。
2. **专项评测** 点击“下载题集”可查看示例格式。内置模拟记录中的 `access` 同时询问 403 和邀请同事。重放后展开该题，可以看到邀请步骤从第 2 名移到了第 6 名。模拟结果只用于熟悉页面。
3. 选择“当前版本”可以重新运行选中的环节。页面先校验标注并估算用量，调用上限默认是 0。勾选“同时运行对话回归”才会另外提交回归页的题集。复测按钮只选择题目，确认范围与上限后再运行。
4. 在报告中按题号或问题搜索，筛选未通过或待复核的题目。选定判定并填写理由，或批量导入下文的复核 JSON。导出重放题集时只带已完成的专项记录和对应的最新复核。报告下载保存完整结果，包含当时的片段和答复，请妥善保管。

本页保留最近 10 份报告，刷新页面或切换接口身份后清空。历史记录仅用于重放，重新运行时不发送旧答案、判定及旧版本信息。复测单独生成报告，执行时间与原报告分开显示。

## 先跑一道不调用模型的题

将下面的 JSON 发给 `POST /eval/plan` 查看题数和预算。再将原样的 JSON 发给 `POST /eval/run`，得到 HTTP 202 和 `job_id`。通过 `GET /eval/jobs/{job_id}` 查看进度和结果。

```json
{
  "special": {
    "dataset_version": "project-support-v1",
    "mode": "replay",
    "scopes": ["intent", "route_linked"],
    "cases": [{
      "case_id": "project-403",
      "message": "API 返回 403，另外怎么在网页上邀请同事？",
      "expected_intent": "api_error",
      "expected_primary": "technical",
      "expected_helpers": ["collaboration"],
      "expected_clarification": false,
      "replay": {
        "intent": {"predicted": "api_error"},
        "route_linked": {"primary": "technical", "helpers": [], "clarification": false}
      }
    }]
  }
}
```

任务状态为 `completed` 后查看 `result.special`。例子里的主角色正确，遗漏了协作辅助角色，因此辅助召回率为 0，组合完全匹配率为 0。没有实际选出的辅助角色，精确率的分母为零，返回 `null`。逐题记录在 `results`，分项统计在 `metrics`，混淆类别和澄清错题在 `diagnostics`。

把 `mode` 改为 `live`，移除题中的 `replay`，并在 `special` 下设置 `"max_model_calls": 1`，即可对原问题重新分类再路由。两项共用一次分类。重新执行不会沿用历史答案或复核结论。

## 选择评测内容

每次提交一个版本的题集，题号在题集内唯一。单题可设置 `scopes` 选择本题适用的项目，省略时使用整批范围。一次最多 500 题，专项输入上限为 8 MiB。题集直接随请求提交，不需要导入产品知识库。

| 评测项 | 题目需要提供 | 历史重放的额外输入 |
| --- | --- | --- |
| `intent` | `expected_intent` | `replay.intent.predicted`，有三路候选时可附 `candidates` |
| `route_fixed` | 当前执行需要 `fixed_intent`，含 `intent`、`entities`、`urgency`（1 到 4），可选 `confidence`、`intent_group`。另填路由预期 | `replay.route_fixed` 中的 `primary`、`helpers`、`clarification` |
| `route_linked` | 路由预期，从问题开始识别 | `replay.route_linked`，字段同上 |
| `retrieval` | `evidence_groups`，每组是必须全部找到的原文，如 `[["项目负责人","审批"],["申请入口"]]` | `replay.chunks` 按原顺序列出片段，每条含 `content` |
| `answer` | 固定答题角色 `agent` 和复核标准 `rubric` | `replay.chunks` 和原文 `replay.answer`，可附本题 `review` |

路由预期至少标一项。主角色用 `expected_primary`，辅助用 `expected_helpers`，程序是否应追问用 `expected_clarification`。省略辅助标注会跳过该项，空数组明确要求无需辅助。只有无序角色集合的历史记录可用 `expected_roles`，不会推断主辅。路由专项不生成回答，无法判断角色在答复中是否追问。

检索和回答共用同一次增强检索的前五条片段。原文匹配会忽略大小写、空白、星号和反引号。每条原文要在某个片段内完整出现，同组不同原文可以分散在多个片段中。先算每道题覆盖的证据组比例，再对有证据标注的题求平均。边界题填 `evidence_groups: []`，不参与检索分母，仍可评测回答。参考证据和复核标准只用于评分。

## 控制调用次数

- `replay` 只复算上传的记录，可用 `source_versions` 记录原模型和资料版本。为保持零调用，请单独提交重放任务。
- `live` 按每题估算。固定路由 0 次，意图与联动路由合计最多 1 次，增强检索最多 2 次，生成回答再用 1 次。专项分类使用本地向量，模型请求禁用 SDK 重试。会调用模型时须明确设置正数 `max_model_calls`。
- 剩余额度不足以完成下一题时停止，保留已完成结果。查看 `status`、`model_calls`、`stop_reason` 和 `stopped_case_id`。任务进程已结束时，专项仍可能是 `partial` 或 `pending_review`。
- 可把 `live` 与原综合用例放在同一请求里。相同 `case_id` 需对应相同问题，多轮取最后一问。**调用预算只约束专项**。综合评测独立执行，仍会调用模型，工具轮次与评分重试会影响用量。两者分别出分，综合报告仍在 `result` 原有字段内。

## 从一次漏答追到原始记录

在对话题里给出预期辅助角色和参考原文，便于发现复合问题里漏掉的部分。例如可以向预检接口提交下面这道题。真正运行综合评测会产生模型调用。

```json
{
  "dialog_cases": [{
    "case_id": "project-403",
    "question": "API 返回 403，另外怎么在网页上邀请同事？",
    "expected_agent": "technical",
    "expected_helpers": ["collaboration"],
    "evidence_groups": [["project:read"], ["空间管理 > 成员与邀请"]]
  }]
}
```

查看每轮的 `result.results[].metadata.trace`。先看主辅角色，再按角色展开工具参数、候选资料、实际交给角色的片段与角色回答，最后核对合成答案。如果邀请入口出现在候选中、却从前五条里消失，优先检查重排与截取。如果协作角色已经写出入口，最终回复遗漏了入口，优先检查合成。缺少记录时提示待核实。

新增的 `expected_helpers`、`evidence_groups` 仅提供排查提示。原文匹配识别不了全部同义表达，提示需要结合上下文复核，不改变原有 Judge 分数与通过率。

## 看懂检索结果

| 指标 | 一题怎么算 |
| --- | --- |
| Recall@5 | 前五条中找齐的证据组数除以该题总组数 |
| Hit@5 | 至少找齐一组计 1，否则计 0 |
| 全覆盖 | 所有组都找齐计 1，否则计 0 |
| MRR@5 | 首次完整出现任一标注原文的片段若在第 k 位，计 1/k。前五条均未出现计 0 |

各项取适用题目的平均值。历史重放只有最终片段时仍可算最终指标。要对照重排，请在 `replay` 中保存 `candidates` 和 `rerank_order`。后者是从 0 开始的候选下标全排列，按此顺序取前五条须与 `chunks` 一致。真实运行还记录改写词与重排状态。只有候选可核对的题进入前后对比，报告另列缺失、回退及丢失或补回证据的题号。

## 运行五组检索对照

在检索对照页导入带原文标注的题集。也可单独向预检、运行接口提交下列内容。每题最多调用模型 2 次，分别用于改写和重排。

```json
{
  "special": {
    "dataset_version": "retrieval-v1",
    "mode": "live",
    "scopes": ["experiment"],
    "max_model_calls": 2,
    "cases": [{
      "case_id": "invite",
      "message": "如何邀请同事加入工作空间？",
      "evidence_groups": [["空间管理 > 成员与邀请"]]
    }]
  }
}
```

同一原问题先比较向量、BM25 和混合检索。再用混合检索加上改写问题，最后对同一批候选重排。查看 `result.special.diagnostics.experiment` 中的 `groups` 和 `comparisons`。各行耗时、调用数和 Token 是该步骤的新增开销。供应商未返回用量时单列未知调用。失败题保留明细与成本，各组效果只比较五组均成功的题。

## 单独验证记忆

Docker Compose 提供无持久化的 `eval-redis`。单独部署后端时，请将服务端 `EVAL_REDIS_URL` 指向专用 Redis 实例。预检会检查地址配置，同一主机端口只切换数据库编号会被拒绝。预检通过后，实际连通性在任务运行时检查。

```json
{"memory": {"max_model_calls": 4}}
```

固定对话用于写入上下文，两次意图识别分别检查追问和切换话题时的路由。长会话触发一次摘要和一次画像更新。等待后台任务完成后，验证同一用户跨会话能否读回摘要与画像，再写入专属标记，核对其他用户看不到这些数据。测试只清理本轮 Redis 键和临时 Chroma 集合。

`result.memory` 分别报告上下文承接、关键实体保留和用户隔离。实体检查针对追问状态和长会话摘要，画像中是否保留项目号另列。发现跨用户读取时查看 `critical_case_ids`，清理结果见 `cleanup`。记忆验证不生成逐轮回答，也不参与综合通过率。

## 复核与历史比较

新回答先进入 `pending_review`。读取 `results` 内的答案和 `answer_sha256`，对照 `rubric` 复核，向 `POST /eval/jobs/{job_id}/reviews` 提交下列格式的内容，将占位值替换为实际指纹。

```json
{
  "reviews": [{
    "case_id": "project-403",
    "answer_sha256": "<该题答案的 64 位 SHA-256>",
    "verdict": "partial",
    "reason": "解释了 403，遗漏邀请步骤。"
  }]
}
```

判定可选 `correct`、`partial`、`wrong`。题号和答案原文指纹必须匹配，重复、错配会拒绝整批复核。所有答案复核完成后才计算完整正确率，仅 `correct` 计入分子。重放时也可以把单条判定对象放在对应题目的 `review` 字段中。

综合评测只对同条件下相对下降超过 5% 的指标提示回归。专项按执行方式、题集版本、题目、相关标注和评分规则分别建立基线。`comparisons` 提供各项差值和变化题号，`versions` 记录执行环境，其中知识指纹对应随代码发布的资料。任务中断、执行或评分失败、待复核以及综合评测发生退化时，保留对应的有效基线。

基线存放在 `EVAL_BASELINE_PATH` 及其同级的 `.d` 目录中。任务队列默认仅在内存中保留最近 50 个任务，重启后不再提供原任务。需要长期复核时，请保存请求与逐题报告，以便日后重放。
