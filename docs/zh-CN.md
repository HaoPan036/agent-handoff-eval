# Agent Handoff Eval 使用指南

[English](../README.md) · [实验设计和数据格式](protocol.md)

这个工具用来回答一个问题。长任务中途换会话，写交接文档和原生压缩，哪一种能以更少的 Token 正确完成任务？

历史记录能帮你找出值得重跑的任务，真正的胜负要看相同起点下的验收结果。工具只做离线分析和评分，不会启动模型、上传记录或执行旧会话中的命令。

## 先跑一遍合成样例

需要 Python 3.9 或更高版本。读取压缩过的 Codex 存档还需要安装 `zstd` 命令。直接在仓库目录运行，无需安装 Python 依赖。

```sh
python3 run.py scan --history examples/history
python3 run.py plan --history examples/history --start-only
python3 run.py score examples/pairs.jsonl
python3 run.py grade examples/probes/rubric.jsonl examples/probes/answers.jsonl
```

示例里两组各做四道题，分别通过两道。原生压缩总共用了 3,600 Token，平均每道成功的题消耗 1,800。交接组总共用了 3,300 Token，每道成功的题消耗 1,650，但违反了一次任务范围。这些是演示用的合成数据。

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

## 设计一次公平的比较

从原会话截到同一个已完成轮次，恢复两份相同的仓库快照。事先写好验收条件，把测试和答案留在执行环境外。两边使用相同的下一条用户要求、模型、推理设置、工具与预算。A 组触发原生压缩再继续，B 组先写交接，再在新会话接手。分叉只恢复对话，工作区需要另行还原。无法还原的样本要单列。

想测用户的纠正有没有保留下来，可以让模型分别回答“本次的上限是多少”“是否允许导出 CSV”。新要求覆盖旧要求后，若模型仍沿用旧值，`grade` 会把这一项判错。还可以加入反例，检查一个项目的限制有没有被错误套用到另一个项目。参见[参考答案](../examples/probes/rubric.jsonl)和[两组作答](../examples/probes/answers.jsonl)。

实际开发任务优先用测试、文件差异和操作记录判分。在 `pairs.jsonl` 里分别填生成或压缩、恢复、执行和子任务四段互不重叠的总 Token。全部硬性要求通过且没有越权才算成功。失败和重试仍计入成本。最后运行以下命令。

```sh
python3 run.py score "$HOME/handoff-trial-01/pairs.jsonl" --json
```

报告会按客户端和模型分组，列出通过率、每个成功任务的 Token、各项要求通过数量、仅一方通过的题数和越权次数。没有成功案例时，单次成功成本显示为 `null`。总 Token 包括缓存读取，不能直接折算成费用。
