# 验证、确认和发布

从任意目录运行，变量沿用 SKILL.md。任何一步失败立即停止后续发布。

## OBS 配置与读取

先用已有配置运行 `python3 -B "$S/scripts/obs_storage.py" --obs-root "$OBS_ROOT" check`。通过就继续，不执行配置命令。检查会列目标桶并查询指定目录下的 metadata.json 和 qa_main.py，不读取对象正文或试写。

- 找不到工具：按[华为云下载说明](https://support.huaweicloud.com/intl/zh-cn/utiltg-obs/obs_11_0003.html)安装并加入 PATH，运行 `obsutil version`。
- 超时或连接错误：检查网络、代理、证书和端点。404 核对目标根目录及基线；403 先确认列桶和读取对象权限。错误不明确时先排查，不展示含凭据的日志。
- 仅在缺少配置或认证失效时提示：“请参考[内部 OBS 配置文档](https://clouddocs.huawei.com/wapp/share/703eef53-5ba9-4898-a806-baa2ca04655c)完成本机配置，完成后告诉我，我会重新检测。请勿在聊天中粘贴密钥。” 无权限时请用户联系管理员。

以下仅供需要配置的操作者在安全终端使用，示例为默认桶，其他桶使用相应端点。未经授权不得覆盖原配置。配置后必须重跑 check。

```sh
obsutil config -i="$OBS_AK" -k="$OBS_SK" -e=https://obs.cn-east-4.myhuaweicloud.com
obsutil ls obs://s3-asset-b-hd-cce-aifm-nlp-exp/ -d
python3 -B "$S/scripts/obs_storage.py" --obs-root "$OBS_ROOT" read qa_item/metadata.json
```

`check` 不证明有写权限。`read 相对路径` 输出对象原文，`download 相对路径 本地新文件` 下载单个文件且不覆盖。省略 `--obs-root` 使用默认目录。初始化和上传必须指定同一个目标。

`init "$D"` 在全新目录创建只读基线 base 和副本 work。按需执行 `prepare "$D" --item assistant_length --pipeline 回复长度检查`（替换示例名称），只补充所需文件。只要修改了流水线引用就重新 prepare。不要编辑 base、target.txt 或 prepared.json。

## 检查候选文件

```sh
python3 -B "$S/scripts/obs_storage.py" --obs-root "$OBS_ROOT" prepare "$D"
python3 -B "$S/scripts/validate_changes.py" --base "$BASE" --root "$Q" > "$T/changes.json"
```

prepare 从新 YAML 自动识别引用，核对目标流水线最新版本。临时测试 YAML 引用了尚未下载的已登记项时，通过 --item ID@版本 补齐。检查脚本按相对路径和 SHA-256 对比基线与副本，检查变更范围、登记信息、版本递增和流水线引用。人工核对文件清单、敏感信息、依赖、模型地址和绝对路径。全部依赖就绪后再开始各轮验证。

## 验证业务行为

每条待上传的流水线都要使用其实际 YAML 执行。可合并多轮样本，但所有引用的 ID 和固定版本都必须在该流水线的运行记录中至少有一次明确预期断言。跳过只证明跳过逻辑，不能替代新增质检项的正常判定。验证失败、缺少依赖或缺少覆盖时停止，不直接调用 obsutil 上传。

先审阅待运行代码。在隔离环境执行，不接触生产数据、凭据、共享存储或真实模型。脚本过滤常见环境变量并使用临时输出目录，**不提供安全沙箱**。对外部代码使用隔离容器或等效环境，禁止外网。需要模型时提供本机模拟服务，按源协议准备可控响应。

在 `T` 写脱敏或合成的 PanguML JSONL，每行一条轨迹。独立编写逐行预期 JSONL，每行以要核对的英文 ID 为键，至少断言原始标签、布尔或 null 结论、状态，掩码还应断言索引。不要从待测输出反推预期。

```json
{"assistant_length":{"label":3000,"passed":true,"status":"success"}}
{"assistant_length":{"label":3001,"passed":false,"status":"success"}}
{"assistant_length":{"label":null,"passed":null,"status":"not_applicable"}}
```

```sh
python3 -B "$S/scripts/validate_qa.py" --root "$Q" --pipeline "$YAML" \
  --input "$T/input.jsonl" --expected "$T/expected.jsonl" > "$T/run1.json"
```

- 对每个新增版本覆盖通过、不通过、边界、缺失输入、异常处理等适用情形。掩码覆盖命中与未命中。只新增项时在 `T` 写一份仅引用该项的临时 YAML。对新增流水线使用副本内的真实 YAML 并验证有效参数。多选时重复传入 `--pipeline`。
- 交付物可加 `--workspace`、`--task-map`。默认清空模型设置；模拟模型用 `--mock-url http://127.0.0.1:端口/v1`。新增模型项必须实际得到模拟判定，同时验证未配置及前置拒绝时的跳过逻辑。仅有跳过不能证明模型项正常。异常导致非零退出时单独核实异常路径，不将失败记录作为成功凭据。
- 每次验证写不同的记录文件。脚本检查真实入口输出、UUID、消息和权重、预期、模型跳过及汇总。主动核对业务场景完整性，尤其是没有触发的分支和多窗口顺序。脚本不能证明自然语言条件与实现完全一致。

## 模拟请求计数

新增或升级模型项时，在临时 YAML 中把同一原始阶段拆出的项放在一起，用同一组样本、模拟响应和重试配置分别运行原脚本和改造后的入口。选择能让所有目标项执行的通过样本，逐项断言标签和结论。不要用前置失败导致的跳过证明节省了调用。只有流水线变更时，也应检查版本组合是否破坏原有复用。

1. 让本机模拟服务按实际收到的请求内容识别组名，校验 Prompt、模型选项和输入证据。每收到一次推理请求就在专用日志追加一行组名（如 `deck`）并在响应前刷新，重试也计数。意外请求记录为未知组并报错。不要记录密钥、正文或图片。每轮使用独立空文件，避免并发混入。
2. 在运行改造版前写好 `$T/calls.json`。组名仅用英文字母、数字、点、下划线和短横线。每组填写涉及的模型项 ID、整轮预期请求数 `expected` 和原脚本同场景实测总次数 `baseline`。所有模型项都要覆盖。没有可运行的原脚本时省略 `baseline`，说明原因和预期依据，不能声称已实测节省费用。
3. 下例是一条样本的两项评分共享一次请求。另一次测试可加入独立 Prompt，单独设置一组。用重复的 `--pipeline` 验证多流水线合跑。

```json
{"deck": {"items": ["layout_score", "color_score"], "expected": 1, "baseline": 1}}
```

```sh
# 先让专用模拟服务将本轮请求组名写到这个新文件
touch "$T/calls-1.log"
python3 -B "$S/scripts/validate_qa.py" --root "$Q" --pipeline "$YAML" \
  --input "$T/input.jsonl" --expected "$T/expected.jsonl" \
  --mock-url "$MOCK_URL" --call-plan "$T/calls.json" --call-log "$T/calls-1.log" \
  > "$T/model-run.json"
```

分别验证单选、同源多选、只改变阈值、改变实际请求、两条不同轨迹及前置拒绝。对不适用的场景说明原因。无模型时去掉三个模拟参数，验证跳过。各组请求多于或少于预期、预期高于基线、未知组或日志非空都会阻止该轮验证通过。检查零调用是否因为错误跳过。新增模型项必须有带计数的正常模拟判定，生成报告时追加 `--evidence "$T/model-run.json"`。计数只反映测试场景的请求次数，无法直接推算生产费用。

## 补齐说明并生成报告

```sh
python3 -B "$S/scripts/generate_report.py" --base "$BASE" --root "$Q" \
  --obs-root "$OBS_ROOT" --evidence "$T/run1.json" \
  > "$T/report.md"
```

多次验证时重复传入 `--evidence`。先检查退出码再阅读报告。若提示缺项，读对应版本源代码并询问不确定的业务信息。旧版缺少的说明放在临时 `$T/facts.json`，使用 `ID@版本` 做键。对于有非空 `params` 的引用，另用 `流水线名/版本.yaml#ID@版本` 记录覆盖后实际生效的通过、不通过和特殊条件，连同默认条件一起展示。不要改写旧元信息。加上 `--facts "$T/facts.json"` 重新生成。

```json
{
  "回复长度检查/202612261501.yaml#assistant_length@202612261500": {
    "pass_description": "有助手文本且最长不超过 3000 字符",
    "fail_description": "最长超过 3000 字符",
    "special_description": {"not_applicable": "无助手文本"}
  }
}
```

检查缺项、标签范围与 AND/OR 边界。提交人需要看到默认条件与各参数组合下的生效条件、相对上一版本的业务差异、各项新增或升级性质、验证覆盖和限制。说明入口级特殊状态，如模型缺失、前置拒绝、运行异常。报告展示后必须停下等待明确同意。摘要仅用于校验内容一致性，不能证明身份或授权。

## 经用户确认后发布

保留生成报告时的所有参数，仅追加 `--confirmed "$APPROVED_SHA256" --publish`，不要覆盖原报告。摘要必须来自提交人实际看过并明确同意的报告。

脚本核对摘要并复查本次相关的远端文件、流水线最新版本和新版本目录。按质检项文件、metadata.json、流水线 YAML 的顺序从已确认快照上传并逐个回读。其他路径只读。多对象写入不是原子操作，发布期间避免多人同时写入。失败时立即停止，核对已写入对象，禁止自动回滚或盲目重试；基线变化后需重新下载、整理增量、验证和确认。
