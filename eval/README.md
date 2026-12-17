# 深度研究助手评测

`questions.json` 是固定评测题库。每题包含稳定 ID、类别、难度、题目和人工评分检查点。修改题目时请更新版本记录，避免不同版本的分数直接混比。

## 运行

先启动项目的 FastAPI 服务，并在 `backend/.env` 配好应用要求的认证和模型配置。默认 API 地址为 `http://127.0.0.1:8000`。

PowerShell 示例：

```powershell
$env:AUTH_PASSWORD = "你的本地登录密码"
python eval/run_eval.py
```

常用参数：

```powershell
python eval/run_eval.py --limit 2
python eval/run_eval.py --question-id climate-001 --question-id health-001
python eval/run_eval.py --base-url http://127.0.0.1:8000 --output eval-results
python eval/run_eval.py --no-plan-confirm
python eval/run_eval.py --resume-interrupted
python eval/run_eval.py --questions eval/questions.json --timeout 1200
```

可用 `AUTH_USERNAME`、`AUTH_PASSWORD`、`RESEARCH_API_URL` 环境变量设置登录信息和服务地址；也可用 `--token` 传入已有访问令牌。不要把密码、令牌或含敏感数据的结果提交到版本库。

每次运行会先以微秒时间戳和随机 ID 原子创建一个全新目录；如果目录名意外冲突，会重新生成名称，绝不复用或覆盖已有运行目录。每个目录生成：

- 每题一个 `<question-id>.json`：题目、参考检查点、任务 ID、完整报告、来源、SSE 事件、任务快照、耗时、失败原因、恢复记录和人工评分空栏。
- `summary.json`、`summary.csv`：方便汇总运行状态及用表格软件筛选失败任务。

## 为已有运行导出独立评分

`score_run.py` 从已有 `summary.json` 读取运行结果，根据评分 JSON 生成新的评分目录；它不会改写输入运行目录。评分 JSON 要为每题提供 `planning`、`search`、`evidence`、`recovery` 四个 0–4 分，未执行的维度填 `null`。可复制 `score_previous_run.json` 作为模板。

```powershell
python eval/score_run.py `
  --run-dir eval-results/20261216-130102-272508 `
  --scores eval/score_previous_run.json
```

新目录默认写入 `eval-score-results/<运行ID>-scores-<时间>-<随机后缀>/`，包括 `scores.json`、`scores.csv` 和 `scorecard.md`。严格加权总分将未测维度按 0 计，同时列出各维度有效评分样本数；至少有两个维度实际评分时，才计算仅按已测维度重新归一化的分数，降低覆盖不足时总分失真的风险。带 `source_run_id` 的评分文件只能用于对应运行，避免误把分数套用到其他批次。

## 自动评测 agent 与综合评分

`auto_judge.py` 是独立的评测 agent。它读取已完成的运行记录，调用配置的模型审查题目、研究计划、来源、证据审查结果、最终报告和恢复事件；它绝不调用搜索，也不会修改输入的运行目录。它保留原有四项 0–4 分指标，并新增端到端任务完成和确定性计算的运行时间指标：

- **问题拆解**：计划对题目与检查点的覆盖、具体性和非重复性。
- **搜索相关性**：来源相关性、质量、关键遗漏及时间边界。
- **结论证据支持**：报告结论与来源的支持关系，及事实、推断和证据不足的区分。
- **中断后恢复**：只在运行记录存在中断/恢复证据时计分；没有证据时标为 `not_tested`，不臆测得分。
- **任务完成**：确定性判断。只有任务状态完成、报告与来源已保存，且计划、搜索、证据审查、写报告四个阶段都记录为完成，才得 4 分；任务失败得 0 分。
- **运行时间**：默认单题不超过 360 秒得 4 分；1.5、2、3 倍基准分别为 3、2、1 分，超过 3 倍为 0 分。可用 `--benchmark-seconds` 调整。

默认权重为拆解 18%、搜索 22%、证据 27%、恢复 13%、任务完成 10%、时间 10%。严格综合分会将未测项按 0 计；同时给出“已测指标归一化分”。轨迹评测当前显式不纳入总分，因为系统只有一个研究 agent 和一个搜索工具。

评测 agent 使用 `backend/.env` 中的 `OPENAI_API_KEY`、`OPENAI_BASE_URL` 和 `OPENAI_MODEL`；可另设 `EVAL_JUDGE_MODEL` 使用不同的裁判模型。请使用后端虚拟环境执行：

```powershell
backend/.venv/Scripts/python.exe eval/auto_judge.py `
  --run-dir eval-results/20261216-195710-803115-c2deea43
```

可调整时间基准与权重：

```powershell
backend/.venv/Scripts/python.exe eval/auto_judge.py `
  --run-dir eval-results/<运行目录> `
  --benchmark-seconds 300 `
  --weights '{"planning":18,"search":22,"evidence":27,"recovery":13,"completion":10,"time":10}'
```

结果会另存到 `eval-auto-score-results/<运行ID>-auto-<时间>-<随机后缀>/`，包含 `auto_scores.json`（逐题裁判理由与证据摘录）、`auto_scores.csv` 和 `auto_scorecard.md`。

## 扩展检索数的性能对照

后端使用 `MAX_EXPANDED_QUESTIONS_PER_RESEARCH_QUESTION` 控制每个研究问题可扩展出的搜索问题数，合法范围为 1–4；4 是当前基线且代码强制封顶，不能通过环境变量调大。性能实验可在启动后端前设置较小值，例如：

```powershell
$env:MAX_EXPANDED_QUESTIONS_PER_RESEARCH_QUESTION = "2"
```

请对同一题库、相同模型与搜索配置运行基线和缩减版；对比自动评分的任务完成、拆解、搜索、证据、恢复、时间和综合分。不要直接复用不同运行批次的分数作为参数效果结论。

## 为已有运行导出独立评分

`score_run.py` 从已有 `summary.json` 读取运行结果，根据评分 JSON 生成新的评分目录；它不会改写输入运行目录。评分 JSON 要为每题提供 `planning`、`search`、`evidence`、`recovery` 四个 0–4 分，未执行的维度填 `null`。可复制 `score_previous_run.json` 作为模板。

```powershell
python eval/score_run.py `
  --run-dir eval-results/20261216-130102-272508 `
  --scores eval/score_previous_run.json
```

新目录默认写入 `eval-score-results/<运行ID>-scores-<时间>-<随机后缀>/`，包括 `scores.json`、`scores.csv` 和 `scorecard.md`。严格加权总分将未测维度按 0 计，同时给出仅按已测维度重新归一化的分数。带 `source_run_id` 的评分文件只能用于对应运行，避免误把分数套用到其他批次。

SSE 事件保留后端下发的阶段状态及搜索详情；最终任务快照包含 `questions`、`sources`、`stage_status`、`graph_state`、`events` 等 API 返回字段。`--no-plan-confirm` 会有意把任务停留在 `awaiting_plan`，用于检查计划阶段。`--resume-interrupted` 仅在快照状态已是 `interrupted` 时调用应用恢复接口；它不主动杀停正在运行的服务进程。

人工评分建议直接填写 JSON 中的 `human_review`：四项分别对应问题拆解、搜索相关性、结论证据支持和中断恢复，按 0–4 分填写，并在 `notes` 写明关键证据或问题。运行时证据审查 Agent 对证据质量、问题匹配和证据覆盖分别按 1–5 分评估；该内部评分用于补搜闭环，不改变历史人工评分的 0–4 口径。题库的 `checkpoints` 是评分提示，不作为必须逐字命中的答案。

脚本仅使用 Python 标准库，无需安装额外评测依赖。HTTP 错误和单题异常会记录在对应结果中；若 API 健康检查确认服务已离线，脚本会停止发送后续题目，并将它们标记为 `not_started`，避免生成一串重复的连接失败任务。密码仅用于登录请求，不写入结果。
