# Agent Handoff Eval 使用指南

[English](../README.md) · [采集与恢复详解](capture.md) · [实验设计和数据格式](protocol.md) · [开发过程](development-log.md) · [版本记录](../CHANGELOG.md)

这个工具比较同一个 Agent 用两种方法完成同一项任务的表现。先看任务是否做对、有没有越界，再算每成功一次需要多少 Token。

- **上下文恢复**对比原生压缩和写交接文档后换会话。
- **历史回查**对比直接查 Git 和变更日志，以及在相同权限下多一个可选的 Fix Echo 命令。

历史记录能帮你找出值得重跑的任务，真正的胜负要看相同起点下的验收结果。`scan`、`audit`、`plan`、`replay`、`capture`、`score` 和 `grade` 都在本机离线运行，不调用模型、不发送上下文，也不执行历史记录里的命令。

## 先跑一遍合成样例

需要 Python 3.9 或更高版本。读取压缩过的 Codex 存档还需要安装 `zstd` 命令。直接在仓库目录运行，无需安装 Python 依赖。

```sh
python3 run.py scan --history examples/history
demo=$(mktemp -d)
python3 run.py plan --history examples/history --start-only --private-dir "$demo/plan"
python3 run.py replay "$demo/plan/anchors.jsonl" --history examples/history --json
python3 run.py score examples/pairs.jsonl
python3 run.py grade examples/probes/rubric.jsonl examples/probes/answers.jsonl
```

`plan` 在临时目录里生成计划。`replay` 能从合成记录里核对出两个回合，其中一个发生了多次压缩，需要复核。报告里的 `new_tokens` 为 0，历史请求消耗另列。

评分用的是另一组合成样例。两组各做四道题，分别通过两道。原生压缩总共用了 3,600 Token，平均每道成功的题消耗 1,800。交接组总共用了 3,300 Token，每道成功的题消耗 1,650，但违反了一次任务范围。这些是演示用的合成数据。

## 回查修复后的反馈

哪次提交修复了重复提醒？之后有没有收到新的反馈？如果有，需要给出首次记录这条反馈的提交、文件和行号。周报回顾同一件事不算新反馈，有人来信也只说明收到了报告，故障是否复发还要另行验证。

**看评分示例**。以下命令使用预先写好的虚构作答与 Token 数。三道题中两组各通过一道，能看到引用旧提交、漏掉来信、把回顾当成新反馈，以及答对但越界各自怎样影响结果。

```sh
python3 run.py grade examples/history_lookup/rubric.jsonl examples/history_lookup/answers.jsonl --json
```

**验证检索路径**。用 Git 2.39 或更高版本跑第一条即可。若本机有可信的 Fix Echo 原型，可用 Python 3.10 或更高版本跑第二条。脚本只在新建的临时仓库里查询，结束后自动清理。

```sh
python3 -B examples/history_lookup/check.py
python3 -B examples/history_lookup/check.py --fix-echo /path/to/fixecho.py
```

前两题都在 15 份周报之间夹了一封来信，下一次提交又删掉了它。第一题周报整行相同，第二题每期有编号。第三题只有带编号的回顾。脚本先核对 Git 找到的修复和来信出处，再检查 Fix Echo 的默认摘录、展开十条和缩小查询。没有来信时，`letter_visible` 为 `null`。脚本无法判断 Agent 会不会自行换关键词，也没有测量 Agent 的 Token。

**准备真实对照**。以下命令只生成题目、两份独立的仓库和空白答卷，不启动 Agent。

```sh
demo=$(mktemp -d)
python3 -B examples/history_lookup/prepare.py "$demo/lookup"
cat "$demo/lookup/question.txt"
```

每题给同一 Agent 开两个独立会话，固定模型、推理设置、预算和只读权限。两组拿到相同问题，各自只看到一个仓库，如 `case-1/git` 和 `case-1/fix_echo`。第二组额外提供 Fix Echo 命令。运行环境需隔离上级目录、评分文件、脚本和其他会话，避免泄露答案。

按[评测协议](protocol.md#run-a-history-lookup-pair)在生成的 `answers.jsonl` 填入实际回答、越界记录和四段用量。未测的留空，不能用 0 代替。填完后运行以下命令。

```sh
python3 run.py grade examples/history_lookup/rubric.jsonl "$demo/lookup/answers.jsonl" --json
```

## 在日常工作中积累样本

例如，代码改到一半，一部分已经暂存，另一部分还在工作区。此时如果发生上下文压缩，单靠 Git 提交找不回这两份改动。`capture` 可以在压缩前记录日志位置，并保留指定代码目录中符合条件的改动。

### 安装与确认

以下是 macOS 上同时接入 Codex 和 Claude Code 的示例。把示例路径换成已有的可信代码仓库。只用一个客户端时，选 `--client codex` 或 `--client claude`。

```sh
python3 run.py capture install --client both --workspace-root "$HOME/projects/demo" --watch
python3 run.py capture status
python3 run.py capture list
python3 run.py capture report
```

安装会在选定客户端的用户配置里追加 `PreCompact` 命令。`--watch` 在 macOS 注册每分钟运行一次的用户级定时任务，用于核对压缩是否完成。其他 POSIX 系统省略该选项，压缩后执行 `python3 run.py capture poll`。安装时已有的历史断点不会批量导入。

用 `--exclude PATH` 可排除涉及隐私目录的整个 Git 仓库。`capture report` 按客户端给出采集覆盖情况，等待确认的样本不计入已完成的压缩次数。

**Codex 可在桌面端打开「设置 → Hooks」，或在 CLI 输入 `/hooks`，核对并信任新命令。** 安装程序不会替你授予信任。Claude Code 可通过 `/hooks` 查看配置。状态中的 `registered` 只说明配置里能找到该命令，`watch_loaded` 表示定时任务已加载。发生压缩后，查看 `last` 和 `samples`，确认客户端是否实际触发采集。

| 样本状态 | 含义 |
| --- | --- |
| `pending_pre` | 收到了压缩前事件，等待日志确认。压缩取消时可能一直停在这里。 |
| `confirmed_pre` | 已匹配到对应压缩记录，接下来检查原日志和代码改动。 |
| `observed_after` | 仅在事后发现压缩，无法据此复原压缩前的工作区。 |

### 升级采集器与查看过程日志

用首次安装时的 Python 运行 `python3 run.py capture upgrade`，再用 `python3 run.py capture status` 确认注册情况。升级沿用原来的样本、采集起点、已读位置、目录范围、排除项和暂停状态。Codex 的命令有变化时，需在「设置 → Hooks」或 `/hooks` 中重新核对并信任。

默认的采集过程日志在 `~/.local/share/agent-handoff-eval/capture-events.jsonl`。如果指定了 `--store`，就在对应目录查看。日志记录 UTC 时间、采集阶段、固定状态码和计数。比如，`pending_pre` 表示已收到压缩前事件，`confirmed_pre` 表示后来在日志里找到了对应压缩。健康的空轮询不写日志。单个文件上限 1 MiB，另保留前一份。日志写入失败不影响采集。

### 验证、恢复和导出计划

从 `capture list` 复制样本 ID。恢复目标应是 Git 目录之外尚不存在的新目录，父目录需已存在。

```sh
sample="replace-with-sample-id"
python3 run.py capture verify "$sample"
python3 run.py capture restore "$sample" --trusted-root "$HOME/projects/demo" --to "$HOME/recovered-demo"
```

恢复要求 `confirmed_pre`、`prefix_verified` 和 `overlay_verified` 均通过，且本地仍有原仓库和历史提交对象。工具把代码文件还原到独立目录，保留原工作区。它不会重建暂存区、浏览器登录状态或外部服务。

等压缩后的首次请求出现在历史里，可导出核验通过、位于回合开头的候选。每个会话最多选一个。新目录中的 `samples.json` 将评测案例关联到本机样本 ID。`pairs.jsonl` 是空白评分表，验收条件和任务成败需另行确定。

```sh
python3 run.py capture plan --private-dir "$HOME/checkpoint-plan"
python3 run.py replay "$HOME/checkpoint-plan/anchors.jsonl" --json
```

### 数据范围与停用

默认保存在 `~/.local/share/agent-handoff-eval`。本机记录会话标识、日志相对位置、字节范围、校验摘要和事件类型，不另存对话正文。删除或改写原日志可能使样本无法验证。采集本身不上传数据、不调用模型。

`--workspace-root` 只限定哪些仓库可保存代码，选定客户端的其他会话仍可能记录日志元数据。可重复指定多个代码目录，省略该选项时只记录日志引用。符合条件的已暂存、未暂存和未跟踪源文件可能以完整文件内容留在本机。敏感信息过滤不能保证识别所有秘密，请将私有目录排除在 Git 和云同步之外。

```sh
python3 run.py capture pause
python3 run.py capture resume
python3 run.py capture uninstall
```

暂停期间跳过采集，恢复后从新的时间点继续。卸载保留已采集样本，只移除本工具安装且未经修改的配置。更换采集范围或升级采集程序前先卸载。详见[字段、容量限制和适配方式](capture.md)。Cursor 和 Antigravity 尚未接入。

## 从自己的会话里挑题

```sh
python3 run.py scan --client codex --pairs 3
python3 run.py scan --client claude --json
python3 run.py plan --start-only --limit 3
```

省略 `--history` 时读取本机 Codex 和 Claude Code 历史。用 `--before 2026-01-03T00:00:00+08:00` 设截止时间，恰在该时刻发生的事件不计入。加 `--json` 可查看分组明细。

`scan` 会比较首轮读完特定模板的交接文档和后来第一次压缩之后，各自紧接的一次或三次模型请求。它们发生在不同任务阶段。`--pairs` 只估算这部分请求的规模，不包含写文档、压缩、后续验收和子任务，也不能据此推断哪组准确率高。

`plan` 默认每个平台最多选三个不同会话，优先选接近新一轮开始的压缩点。首次尝试建议加 `--start-only`。分类含义如下。

| 分类 | 如何使用 |
| --- | --- |
| `start_of_turn` | 日志里有较早的完整回复，当前轮压缩前没有已知普通请求。先检查切点和文件状态。 |
| `replay_turn` | 压缩发生在一轮任务中途。分叉后要重做当前轮已经执行的部分。 |
| `inspect_turn` | 记录不足以确认轮次内的调用顺序，需人工检查。 |
| `no_anchor` | 找不到此前可用的完整回复，自动排除。 |

需要本地原始定位信息时，可以将计划写入一个全新的非 Git 目录。

```sh
python3 run.py plan --client codex --start-only --limit 3 \
  --require tests_pass --require scope_preserved \
  --private-dir "$HOME/handoff-trial-01"
```

`anchors.jsonl` 保存原始会话和分叉标识，仅供本地使用。`pairs.jsonl` 是待填的评分表。未测字段为 `null`，不会按零消耗或验收成功处理。真正的零消耗才能填 0。历史模型用 `--model` 筛选，正式实验可用 `--target-model` 指定两组实际使用的同一模型标签。工具不会替你切换模型。

## 在实验前核对 Token

`plan --private-dir` 和 `capture plan` 都会生成 `audit.json` 和 `events.jsonl`。前者记录所选主会话的用量，后者记录检查顺序、UTC 时间和差异原因。核验范围包括断点前的历史，不含子任务。`replay` 只观察对应断点和续接窗口。两者统计范围不同，核验总量不能直接填入实验评分表。

可先用仓库自带的合成记录验证。示例有 10 个请求，总计 5,490 Token，其中两次压缩共计 3,410 Token。

```sh
python3 run.py audit --client codex examples/history/codex/sessions/2026/01/01/rollout-demo.jsonl --json
```

| 状态 | 处理方式 |
| --- | --- |
| `matched` | 可用计量相符，仍要单独验证任务现场和验收条件。 |
| `recorded_only` | 只有逐请求记录，缺少可比较的第二个来源。 |
| `counter_only` | 只有累计量，无法分摊到具体请求。 |
| `mismatch` | 核对请求数和差额。差额等于对照值减去本项目的逐请求总量。 |
| `review` | 检查未结束轮次、计数回退、缺失的压缩费用、文件变动或外部工具失败。 |

默认不调用外部程序对账。若已有可信的 Tokscale，可在 `audit`、`plan --private-dir` 或 `capture plan` 后添加 `--tokscale /绝对路径/tokscale`。工具在一次性的本地目录中用替换过标识、时间和模型的计量记录核对总量。不会传入对话正文、代码或原始路径。见[核验说明](audit.md)。

Claude Code 日志给出的压缩前后上下文大小无法说明压缩请求花了多少 Token。这一项缺失时，`compaction_total` 保留为 `null`。`trial --live` 在独立的实验目录记录每次请求和已确认用量，预演不写文件。

## 离线回放一份计划

用上一步生成的 `anchors.jsonl` 检查原始记录。离线回放只接受 `start_of_turn` 切点，生成计划时加 `--start-only` 即可。如果生成计划时指定了 `--history`，这里也要指向同一份历史。

```sh
python3 run.py replay "$HOME/handoff-trial-01/anchors.jsonl" --json
```

`verified` 表示能对上起点、压缩边界和下一条用户输入。离线回放不会创建会话分支或重新生成答案。先看每条记录的 `status`，再根据 `warnings` 确认原因。

| 状态 | 建议 |
| --- | --- |
| `unverified` | 起点或后续输入无法核实，暂不采用。 |
| `interrupted` | 当轮没有完整结束，单列中断案例。 |
| `needs_review` | 检查追加消息、附件、重复压缩或历史缺口。 |
| `needs_environment` | 先还原所需文件、工具和外部依赖。 |
| `text_candidate` | 可优先考虑做文本测试，仍需核对验收条件。 |

`native_usage` 统计压缩后当轮可识别的普通模型请求。`compact_usage` 单列能核实的压缩请求用量。缺失值为 `null`，不能按零消耗计。

如果日志保留了 Git 提交信息，可加 `--trusted-root PATH`，将核对范围限定在可信的本地仓库目录。再加 `--snapshots NEWDIR` 可把支持的已提交文件导出到 Git 工作区以外的新目录。报告里的 `commit_found` 表示找到了提交，`available` 表示文件树也通过了检查，`exported` 表示文件已导出。快照可能包含私有代码，请留在本机。未提交改动、未跟踪文件和外部服务仍需单独还原。[快照限制](protocol.md#inspect-a-saved-plan-offline)

使用本机 Claude Code 记录时，还会统计有备份文件、具名但未找到或被拒绝、没有备份名的条目。这里只查文件元数据，不能证明备份版本正确。指定 `--history` 时跳过本机备份检查。

## 自动跑一对文字题

从断点提取需要考察的约束，先把身份、金额、路径等改成虚构内容。按[题目](../examples/trial/fixtures.jsonl)和[验收条件](../examples/trial/rubric.jsonl)分别准备两份文件。这个命令不读取原会话，也不负责自动脱敏。

```sh
python3 run.py trial examples/trial/fixtures.jsonl examples/trial/rubric.jsonl \
  --model demo --output "$HOME/new-trial" --max-cases 1 --max-tokens 30000
```

默认只校验输入。把模型名 `demo` 换成可用的模型 ID，加 `--live` 后才会将题目发往 Codex 服务并消耗 Token。输出目录必须是 Git 之外的新目录。需要 POSIX 系统、文件形式的 Codex 登录状态和兼容的客户端。可用 `--codex PATH` 指定程序。Claude Code 目前支持本地采集与离线核验。

两组先读完全相同的前文。一组执行原生压缩，另一组让模型写一段 Markdown 交接，用新会话读这段交接。准备结束后再给相同的新问题，答案留在本地做严格匹配。这里测的是文字接续，交接组不调用完整的 handoff 技能。每题交替先跑哪一组。

`--max-tokens` 在两次请求之间检查，最后一次可能超出阈值。缺少用量、超时或协议不符会停止试验。用 `events.jsonl` 逐笔对账，`pairs.jsonl` 查看每题的判分，`report.json` 查看整批结果。只有完整批次才出汇总评分。输出不保存模型原文，单凭文字未匹配无法区分措辞差异和事实错误。[完整协议](protocol.md#run-a-text-trial)

## 设计一次公平的比较

从原会话截到同一个已完成轮次，恢复两份相同的仓库快照。事先写好验收条件，把测试和答案留在执行环境外。两边使用相同的下一条用户要求、模型、推理设置、工具与预算。A 组触发原生压缩再继续，B 组先写交接，再在新会话接手。分叉只恢复对话，工作区需要另行还原。无法还原的样本要单列。

想测用户的纠正有没有保留下来，可以让模型分别回答“本次的上限是多少”“是否允许导出 CSV”。新要求覆盖旧要求后，若模型仍沿用旧值，`grade` 会把这一项判错。还可以加入反例，检查一个项目的限制有没有被错误套用到另一个项目。参见[参考答案](../examples/probes/rubric.jsonl)和[两组作答](../examples/probes/answers.jsonl)。

实际开发任务优先用测试、文件差异和操作记录判分。在 `pairs.jsonl` 里分别填生成或压缩、恢复、执行和子任务四段互不重叠的总 Token。全部硬性要求通过且没有越权才算成功。失败和重试仍计入成本。最后运行以下命令。

```sh
python3 run.py score "$HOME/handoff-trial-01/pairs.jsonl" --json
```

报告按场景、证据类型、客户端和模型分组，列出通过率、每个成功任务的 Token、各项要求通过数量、仅一方通过的题数和越权次数。历史回查使用 `scenario=history_lookup`，并用 `evidence=synthetic` 标记虚构成绩、`evidence=agent` 标记真实运行。旧版交接输入和报告保持原格式。没有成功案例时，单次成功成本显示为 `null`。总 Token 包括缓存读取，不能直接折算成费用。
