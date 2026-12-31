# 改造和元信息要求

## 草稿

对每个候选能力整理一行“源规则 → 标签值及类型 → 判定依据 → 证据 → 额外输入 → 是否调用模型 → 是否掩码”。一个报告中的多个可独立运行、统计的标签拆成多项。同一标签的原因、评分说明、命中位置和证据放在该结果内。

- 输入是 `normalize.py` 已转换的一行 PanguML，`messages` 为对象数组。移除原脚本的批量读写、上传、部署和全局副作用。入口固定为 `check.py` 中的 `def check(record, ctx)`，返回结果字典。允许补充元数据，保留已有结果、任务标识和 UUID，禁止直接修改消息。版本内依赖可以使用包内相对导入，不从其他项、旧版本或提交人本机路径加载。
- 使用 `ctx.params` 读取并校验参数，`ctx.workspace`、`ctx.task` 获取交付物，`ctx.scratch` 保存临时文件。模型项只用运行环境提供的 `QC_JUDGE_MODEL`、`QC_JUDGE_BASE_URL` 和 `QC_JUDGE_API_KEY`。无模型时入口跳过模型项。模型请求失败不得伪装成通过。
- 保留原始 JSON 标签。正常判定返回 `{"label": score, "passed": score >= minimum}`，可附 JSON 证据。`passed` 必须是布尔值，阈值、AND、OR 及例外由该版本代码决定。不要使用标签真值推断通过。入口补齐 `name`、`version` 和默认 `status=success`。
- 无二元结论返回例如 `{"label": None, "passed": None, "status": "review"}`。区分待复核 `review`、不适用 `not_applicable`、跳过 `skipped`、异常 `error`。当前行已有 `passed=false` 或未配置模型时跳过后续模型项。单项异常不触发跳过，最终按执行错误处理。其他行独立。
- 仅掩码项可设 `modify_messages=true`，同时设 `scope=assistant_turn`。返回从 0 起的 `masked_message_indices`，仅指向 assistant 消息，由主入口统一写入权重。正常命中掩码也返回 `passed=True`。
- 不清楚单位、枚举值、边界是否包含、多条件组合、缺失输入、特殊状态、模型选择或权限时，给出具体样例询问提交人。例如“分数恰好为 75 时通过吗？缺少图表时是不适用还是不通过？”不得硬填默认值绕过询问。

## 模型请求复用

先画出“原脚本执行阶段 → 实际模型请求 → 返回字段 → 质检项 ID”的对应关系。保留原始 System/User Prompt、图片及其他证据、输出结构、路由、模型参数、重试和短路条件。禁止为了拆分标签把一次多标签请求改写成多份单标签 Prompt。

| 原始行为 | 改造方式 |
| --- | --- |
| 一次请求返回多个标签 | 用 `ctx.once` 取得完整结果，每项只提取自己的字段并判断通过条件 |
| 一个阶段按页、窗口或维度请求多次 | 缓存整阶段的结果，保留内部的多次请求，按实际 API 请求计数 |
| 不同规则使用不同提示词、证据或需要独立采样 | 使用不同的用途键，保留独立调用。相同模板不代表最终请求相同 |
| 只有阈值、标签映射不同 | 在共享请求完成后分别应用，避免阈值导致重复请求 |

当前 `qa_main.py` 的 `ctx.once` 按单条轨迹、版本目录内容指纹、用途键和参数序列化结果复用。每个版本仍自包含。让同组版本目录的相对路径和文件内容一致，用元信息的 `source_rule`（即 `ctx.rule`）选择标签。不要为不同标签生成内容略有差异的脚本。目录、依赖或参数差异都可能导致缓存未命中，尤其要验证新旧版本混用的流水线。

以下示例假定同一行内整组输入固定，只有 `min_score` 影响本地判定，其他参数均传给请求构造函数。

```python
from dataclasses import replace

def check(record, ctx):
    options = {k: v for k, v in sorted(ctx.params.items()) if k != "min_score"}
    shared = replace(ctx, params=options)
    verdict = shared.once("deck-score", lambda: score_deck(record, options))
    score = verdict["scores"][ctx.rule]
    return {"label": score, "passed": score >= ctx.params.get("min_score", 7)}
```

共享函数只读取组内共同输入，避免把陆续写入的 `qa` 结果带进 Prompt。若实际输入会变化，把差异纳入用途键或分开执行。共享结果只读，单项提取失败不污染其他标签。普通请求异常也由 `ctx.once` 缓存，重试应放在共享函数内。进程超时或崩溃后缓存会重置。默认不跨轨迹共享，避免串用不同任务的数据。

## 登记

先对照登记表和已有版本。ID 全局唯一，匹配 `[a-z][a-z0-9_]*`；`name` 与目录严格一致，短横线前为 `domain`（汉字、英文字母、数字），后缀至少一个汉字。新 ID 在 `metadata.json` 的 `items` 下登记 `name/domain/category/description/latest_version/versions`。已有 ID 只能追加 `versions` 并更新 `latest_version`。

版本取北京时间 `datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d%H%M")`。必须为有效的 12 位年月日时分，严格大于该 ID 或流水线已有的最大版本，包括所有历史版本。分钟冲突时等待下一分钟；历史时间在未来时核实系统时钟和基线。不得伪造未来版本。流水线和质检项版本独立。

下例是单个新版本的说明，替换名称、版本、来源和判定条件。`entry` 相对 `qa_item/`。旧版本保持原样。描述字段用于确认，实际判定由代码完成。

```json
{
  "entry": "通用-助手回复长度/202612261500/check.py",
  "source_rule": "assistant_length",
  "source_file": "check.py",
  "requires_llm": false,
  "scope": "trajectory",
  "modify_messages": false,
  "required_inputs": ["panguml"],
  "label_type": "integer | null",
  "label_description": "最长助手文本的字符数，无文本时为 null",
  "pass_description": "存在文本且长度小于等于 max_chars，默认 5000",
  "fail_description": "长度大于 max_chars，默认 5000",
  "special_description": {"not_applicable": "无助手文本"}
}
```

`scope` 可为 `trajectory`、`artifact`、`assistant_turn`。说明类型、单位、取值范围、枚举含义和所有分支。没有业务特殊状态时 `special_description` 为 `{}`。没有业务失败分支时明确说明原因，如“无，掩码仅标注轮次”。不要给新增版本填写旧版 `pass_value/fail_value/label_mode`。

## 流水线

目录名匹配 Python 正则 `[\w-][\w.-]*`，使用能表明用途的名称。顶层 `name` 等于目录名，`version` 等于 12 位文件名去掉 `.yaml` 后的值。`items` 非空，ID 唯一，版本须已登记，`params` 可省略，提供时为映射。

```yaml
name: 回复长度检查
version: '202612261501'
items:
  - id: assistant_length
    version: '202612261500'
    params:
      max_chars: 3000
```

多选时同一 ID 的版本、参数都一致才去重。参数省略等同于空映射。不同配置可以分别执行，但不得将冲突的版本或参数作为可同时运行的组合交付。验证实际顺序为先非模型、后模型，两组内保留首次出现顺序。
