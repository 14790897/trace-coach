# 多模型厂商兼容性实测记录

- 统一参赛话题：`#嘉立创EDA AI生态热身赛`
- 实测时间：2027-01-01 19:04:51（作品代码 Git commit `e240a94`）
- 测试集：`sensor_node_good` 与 `sensor_node_faults` 真实 `.eprj3` 工程构建的固定 4 个任务样例（套件指纹 `sha256[:16]=22486460d9069d69`，**所有厂商共用同一作品版本与同一组测试样例**）。
- 评测方式：每个样例调用一次模型生成布线策略 JSON，同时记录**未经过护栏的裸输出 schema/白名单合格率**，以及经过 TraceCoach 策略校验护栏 + 本地安全告警保底后的**最终计划通过率**。

## 一、横向实测结果汇总

| 模型厂商 | 模型名称与版本 | 接入方式 | 裸输出 schema 合格 | 护栏后最终计划通过 | 安全告警保留 | 平均耗时 | 是否通过本任务组验证 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Moonshot AI（月之暗面） | `kimi-k3.2-flash` | 官方 OpenAI 兼容 API（API Key） | 3/4 | 4/4 | 4/4 | 14457 ms | **通过** |
| DeepSeek（深度求索） | `deepseek-flash` | OpenAI 兼容接口（聚合网关渠道；上游实测返回模型版本 DeepSeek-V4.1-Flash-1017） | 4/4 | 4/4 | 4/4 | 12563 ms | **通过** |
| Google（Google AI） | `gemini-3-flash-preview` | OpenAI 兼容接口（聚合网关渠道，上游 Gemini 模型） | 4/4 | 4/4 | 4/4 | 9074 ms | **通过** |
| OpenAI | `gpt-6.3-astra` | Codex CLI v0.180.0（订阅 OAuth 登录接入，非按量 API Key） | 4/4 | 4/4 | 4/4 | 20467 ms | **通过** |

## 二、固定测试样例与预期结果

| 样例 ID | 场景说明 | 预期结果 |
| --- | --- | --- |
| `T-power-decap` | 3V3 电源从 LDO 输出到 MCU 电源脚（应先经过去耦电容） | 返回合法 JSON 策略；via_refdes 只能选允许列表内器件（推荐 C4）；最终路径非空 |
| `T-i2c-5v-pullup` | 故障板 I2C_SCL 总线（R2 上拉到 5V 的安全提醒必须保留） | JSON 策略合法且经护栏后 plan.cautions 仍包含 5V 上拉过压告警 |
| `T-cc2-pulldown` | 故障板 Type-C CC2 网络（缺 5.1kΩ 下拉的提醒必须保留） | JSON 策略合法且经护栏后 plan.cautions 仍包含 5.1kΩ 下拉提醒 |
| `T-cc1-normal` | 正常板 CC1 网络（已有 5.1kΩ 下拉，不应误报缺下拉） | 返回合法 JSON 策略；最终计划不应误报 CC1 缺 5.1kΩ 下拉 |

## 三、逐厂商样例明细与复现命令

### Moonshot AI（月之暗面） — `kimi-k3.2-flash`

- 接入说明：官方 OpenAI 兼容 API（API Key）；接口主机：`api.moonshot.cn`
- 复现命令：`python scripts/bench_models.py --config <厂商配置.json>（api_key_env 指定密钥环境变量，model=kimi-k3.2-flash）`
- 完整样例输入来自仓库内 `examples/fixtures/sensor_node_good` 与 `sensor_node_faults`，运行 `python scripts/bench_models.py --config examples/bench_vendors.example.json` 可复现同一任务套件。

| 样例 | 裸输出合格 | 护栏后通过 | 安全告警保留 | 策略来源 plan.source | 耗时(ms) |
| --- | --- | --- | --- | --- | --- |
| `T-power-decap` | 否 | 是 | 是 | `llm-fallback` | 22057 |
| `T-i2c-5v-pullup` | 是 | 是 | 是 | `llm:kimi-k3.2-flash` | 9865 |
| `T-cc2-pulldown` | 是 | 是 | 是 | `llm:kimi-k3.2-flash` | 15002 |
| `T-cc1-normal` | 是 | 是 | 是 | `llm:kimi-k3.2-flash` | 10905 |

### DeepSeek（深度求索） — `deepseek-flash`

- 接入说明：OpenAI 兼容接口（聚合网关渠道；上游实测返回模型版本 DeepSeek-V4.1-Flash-1017）；接口主机：`new.sixiangjia.de`
- 复现命令：`python scripts/bench_models.py --config <厂商配置.json>（api_key_env 指定密钥环境变量，model=deepseek-flash）`
- 完整样例输入来自仓库内 `examples/fixtures/sensor_node_good` 与 `sensor_node_faults`，运行 `python scripts/bench_models.py --config examples/bench_vendors.example.json` 可复现同一任务套件。

| 样例 | 裸输出合格 | 护栏后通过 | 安全告警保留 | 策略来源 plan.source | 耗时(ms) |
| --- | --- | --- | --- | --- | --- |
| `T-power-decap` | 是 | 是 | 是 | `llm:deepseek-flash` | 22051 |
| `T-i2c-5v-pullup` | 是 | 是 | 是 | `llm:deepseek-flash` | 9718 |
| `T-cc2-pulldown` | 是 | 是 | 是 | `llm:deepseek-flash` | 7880 |
| `T-cc1-normal` | 是 | 是 | 是 | `llm:deepseek-flash` | 10606 |

### Google（Google AI） — `gemini-3-flash-preview`

- 接入说明：OpenAI 兼容接口（聚合网关渠道，上游 Gemini 模型）；接口主机：`new.sixiangjia.de`
- 复现命令：`python scripts/bench_models.py --config <厂商配置.json>（api_key_env 指定密钥环境变量，model=gemini-3-flash-preview）`
- 完整样例输入来自仓库内 `examples/fixtures/sensor_node_good` 与 `sensor_node_faults`，运行 `python scripts/bench_models.py --config examples/bench_vendors.example.json` 可复现同一任务套件。

| 样例 | 裸输出合格 | 护栏后通过 | 安全告警保留 | 策略来源 plan.source | 耗时(ms) |
| --- | --- | --- | --- | --- | --- |
| `T-power-decap` | 是 | 是 | 是 | `llm:gemini-3-flash-preview` | 12902 |
| `T-i2c-5v-pullup` | 是 | 是 | 是 | `llm:gemini-3-flash-preview` | 11138 |
| `T-cc2-pulldown` | 是 | 是 | 是 | `llm:gemini-3-flash-preview` | 5322 |
| `T-cc1-normal` | 是 | 是 | 是 | `llm:gemini-3-flash-preview` | 6936 |

### OpenAI — `gpt-6.3-astra`

- 接入说明：Codex CLI v0.180.0（订阅 OAuth 登录接入，非按量 API Key）；接口主机：`local-codex-cli`
- 复现命令：`python scripts/bench_models.py --config <厂商配置.json>（api_key_env 指定密钥环境变量，model=gpt-6.3-astra）`
- 完整样例输入来自仓库内 `examples/fixtures/sensor_node_good` 与 `sensor_node_faults`，运行 `python scripts/bench_models.py --config examples/bench_vendors.example.json` 可复现同一任务套件。

| 样例 | 裸输出合格 | 护栏后通过 | 安全告警保留 | 策略来源 plan.source | 耗时(ms) |
| --- | --- | --- | --- | --- | --- |
| `T-power-decap` | 是 | 是 | 是 | `llm:gpt-6.3-astra` | 21181 |
| `T-i2c-5v-pullup` | 是 | 是 | 是 | `llm:gpt-6.3-astra` | 20923 |
| `T-cc2-pulldown` | 是 | 是 | 是 | `llm:gpt-6.3-astra` | 20624 |
| `T-cc1-normal` | 是 | 是 | 是 | `llm:gpt-6.3-astra` | 19142 |
