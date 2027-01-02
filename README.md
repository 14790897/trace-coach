# TraceCoach · 画布布线私教

> 画 PCB 时，选中一根连线或一个引脚，Agent 就在你的嘉立创EDA 画布上告诉你这根线该怎么连，并看着你画、画错当场指出来。

#嘉立创EDA AI生态热身赛

- **参赛赛道**：AI Agent 赛道（作品形式：独立 Agent —— 本地交互指导窗口 + 嘉立创EDA 原生画布实时叠加指导）
- **GitHub 仓库**：https://github.com/14790897/trace-coach （2027-01-01 赛事期间新建公开仓库）
- **开源许可**：MIT License
- **开发记录**：从启动第一天起的真实连续提交见 Git 历史、PR 记录与 [DEVLOG.md](DEVLOG.md)；里程碑计划见 [ROADMAP.md](ROADMAP.md)
- **目标验收表**：[docs/目标验收表.md](docs/目标验收表.md)

---

## 一、项目要解决的真实问题

很多工程师和硬件新手用嘉立创EDA 画完原理图后，面对 PCB 上的飞线不知道「这根线到底该怎么连」：

- 电源线看似连通了，但**绕开了去耦电容**（未先经过电容再进芯片电源脚）、线宽载流不够、绕远增大回路面积；
- Type-C 的 CC 脚漏接 `5.1kΩ` 下拉、I²C 上拉电阻接到了 `5V` 而主控 IO 是 3.3V——这些**原理图电气意图层面的问题，DRC/ERC 不会报**；
- 不知道当前选中这根线应该先连谁、走多宽、避开哪片区域。

**现有工具的缺口**（截至 2027-01-01 对官方扩展/Skill 与赛事公开项目的调研）：

| 方案类型 | 代表 | 主要方式 | 与 TraceCoach 的差异 |
| --- | --- | --- | --- |
| 官方原理图审查 Skill | `easyeda-schematic-review-skill` | 只读解析 `.enet`/CLI 出 HTML 报告，明确禁止修改工程 | TraceCoach 主战场是**画线前/画线中**的原生画布实时引导，不是事后报告 |
| 新手教学 Coach Skill | `pcb-beginner-coach` 等 | 外部离线 HTML 教学页；布完线（`tracks>0`）后才查走线 | TraceCoach **直接在嘉立创原生画布上**画图并跟着你的手画线纠偏 |
| 阈值检查浮窗扩展 | Pado 等 | 手输 mil 阈值查线宽/边距违规、卡片定位 | TraceCoach **选中一根线即触发**，结合 `.eprj3` 电路拓扑（去耦归属、上拉电压轨、CC 下拉）讲清怎么连与为什么 |
| 自动画板 Agent | Magpie、许愿式画板 Skill 等 | AI 自己画，人旁观 | TraceCoach 是**人主笔、AI 教练**：你画，它教；它只在你确认时帮你落铜，且可精确撤销 |

## 二、核心工作方式与架构

```text
用户鼠标选中飞线 / 引脚焊盘 / 走线段（或调用方指定目标）
        │
        ▼
┌──────────────────────────────────────────────────────────────┐
│ .eprj3 离线解析器（纯 Python 标准库）                          │
│  • V3 日志流重放（ticket 最大者胜 / client 决胜 / 墓碑剔除）     │
│  • 内嵌 SYMBOL 引脚坐标旋转/镜像变换、导线 ATTR(NET) 网络名       │
│  • 电源符号 Global Net Name、器件 Value/立创 C 编号             │
│  • 电路拓扑：去耦电容归属与距离排序、上拉电阻与电压轨、CC 下拉、SW │ │
└──────────────┬───────────────────────────────────────────────┘
               │ TopologyInfo / 电路上下文
               ▼
┌───────────────────────────┐    ┌──────────────────────────────┐
│ 可选 LLM 策略顾问（多厂商）│ →  │ 确定性策略校验与护栏 schema    │
│ 只输出结构化布线策略 JSON  │    │ 白名单器件校验 + 本地安全告警保底│
└───────────────────────────┘    └──────────────┬───────────────┘
                                                │ StrategySpec
                                                ▼
                     ┌────────────────────────────────────────────┐
                     │ 确定性几何引擎（纯标准库，零第三方依赖）      │
                     │  • IPC-2221 载流线宽与过孔估算              │
                     │  • 网格 A* 避障路径（异网焊盘/走线/器件本体/禁走区）│
                     │  • 手画走线检查器（细线/绕电容/短路/禁走区） │
                     └─────────────────────┬──────────────────────┘
                                           │ GuidancePlan / InspectReport
                                           ▼
┌──────────────────────────────────────────────────────────────┐
│ 嘉立创EDA CLI 桥（lceda-pro open / invoke / session）          │
│  • 在画布非铜丝印层绘制走廊、箭头、圆环、步骤文字（文字防重叠）  │
│  • 叠加前后 pcb_Net.getNetlist() 逐字比对 → 保证电气零影响      │
│  • apply_plan 命令组落铜、按 ID 差集精确撤销、清除 0 残留       │
│  • getRatlines 真实飞线、selection 选中解析、PCB_Event 事件推送 │
└──────────────────────────────────────────────────────────────┘
```

**设计原则**：大模型只负责电路策略与自然语言讲解（严格 JSON + 器件白名单校验 + 本地安全告警保底），**从不让模型直接生成导线坐标或自由执行代码**；模型超时、返回非 JSON 或提出跨网短接建议时，自动拦截并降级到本地确定性规则引擎。

## 三、安装与环境要求

| 使用方式 | 依赖要求 | 说明 |
| --- | --- | --- |
| **离线解析 / 几何 / 检查 / 护栏全部测试（T1–T4）** | 仅 **Python 3.10+**（标准库，**零第三方 pip 依赖**） | 评委机器不装嘉立创EDA、不联网也能一键跑通 |
| **在线画布集成测试与演示（L1、demo_capture）** | **嘉立创EDA 专业版桌面客户端 ≥ 4.1.70**（内置 `lceda-pro` CLI），本机实测版本 **4.1.148.7025a4ca** | 工具会自动查找 PATH 或 `C:\Program Files\lceda-pro\lceda-pro.exe`，也可用环境变量 `TRACECOACH_LCEDA_CLI` 指定路径 |
| **多厂商模型实测（M4 进行中）** | 对应厂商 API Key（环境变量读取） | Key 只从环境变量或显式参数读取，代码与日志自动脱敏，绝不写入仓库 |

克隆仓库（无需 `pip install` 即可直接运行脚本）：

```powershell
git clone https://github.com/14790897/trace-coach.git
cd trace-coach
```

如需以命令行包形式安装（可选）：

```powershell
python -m pip install -e .
```

## 四、可运行测试案例（≥3 个，本仓库提供 5 组离线 + 1 组在线、共 230 个测试用例）

所有测试脚本内部均会自动把 `src/` 加入 `sys.path`，因此**在仓库根目录直接执行下面命令即可**。

### 一键运行全部测试并生成报告

```powershell
# 只跑离线测试（无嘉立创环境即可）
python scripts/run_cases.py --mode offline

# 离线 + 在线（本机装有嘉立创EDA专业版时）
python scripts/run_cases.py --mode all
```

运行后会在 `reports/` 下生成 `test-report-<mode>.json` 和 `test-report-<mode>.md`（含每组 PASS/FAIL、耗时、测试统计数和预期结果）。当前离线 T1–T5 合计 **225 项全部 PASS**（T1=24、T2=11、T3=141、T4=23、T5=26），在线 L1 另有 **5 项**（合计 230 个用例；2027-01-01 录制的演示视频内现场数字为录制时点 149 项，此后新增了单引脚对端、差分等长、扇出与差分对称检查用例）。

### 启动交互指导窗口（`ui` 子命令，运行方式）

```powershell
# 方式 1：纯离线模式（无需嘉立创EDA、零第三方 pip 依赖，本地规则引擎 + SVG 画布演示）
python src/tracecoach/cli.py ui --project examples/fixtures/sensor_node_good --offline-only

# 方式 2：在线联动嘉立创画布（本机安装嘉立创EDA专业版，打开可见客户端并实时在画布叠加指导）
python src/tracecoach/cli.py ui --project examples/fixtures/sensor_node_good --no-headless

# 查看电路缺陷告警演示（仅 3 处差异的故障板：R2/R3 上拉到 5V、CC2 缺 5.1kΩ 下拉）
python src/tracecoach/cli.py ui --project examples/fixtures/sensor_node_faults --offline-only
```

- 启动后自动在浏览器打开 `http://127.0.0.1:<port>`；勾选「自动跟随」后，在嘉立创画布上用鼠标点击焊盘/走线，即可自动识别网络、给出推荐线宽与去耦/安全讲解，并把推荐走廊画到嘉立创画布上。
- **安全沙箱**：live 模式默认把工程复制到临时目录副本再打开（除非显式传 `--in-place`），绝不改动原工程文件；「帮我落这一段铜」仅在临时副本落铜，可点「撤销上一步」按 ID 差集精确回退；画布叠加画在非铜层（顶层丝印层 3），叠加前后 `pcb_Net.getNetlist()` 逐字相等，不进入 Gerber。
- 命令行单次生成指导（无需 GUI）：`python src/tracecoach/cli.py guide --project examples/fixtures/sensor_node_good --net 3V3 --current-ma 500`。
- 细间距器件扇出检查（无需 GUI，离线纯标准库）：`python src/tracecoach/cli.py fanout --project examples/fixtures/sensor_node_good --refdes U1`（不加 `--refdes` 则扫描全板细间距封装；加 `--json-out fanout.json` 导出 JSON）。
  - 报告按器件给出 pitch、信号焊盘已扇出/未扇出数与扇出完成率，列出 `fanout_unrouted`（未扇出信号脚）、`fanout_stub_long`（扇出过孔 stub 偏长，默认 >80mil，可用 `--max-stub-mil` 调整）、`fanout_neck_thin`（扇出细颈）与 `diff_fanout_asymmetry`（差分 P/N 扇出不对称）等检查项；GND/电源焊盘因铺铜未建模采用豁免提示，不误报未扇出，BGA 盘中孔视为已扇出。
  - 交互窗口本地 HTTP 接口同步支持：`GET /api/fanout?refdes=U1` 或 `POST /api/fanout`（body `{"refdes": "U1", "params": {"max_stub_mil": 80}}`），在线模式直接读取嘉立创实时 `tracks/vias` 分析；`inspect_tracks(..., include_fanout=True)` 也可对当前目标焊盘做增量扇出检查（默认 `include_fanout=False` 保持原行为不变）。
- 命令行扇出分析示例（离线）：
  `python src/tracecoach/cli.py fanout --project examples/fixtures/sensor_node_good`（预期打印细间距器件 `U1`（LQFP-48，pitch ≈19.68mil）扇出完成率统计；未布线的信号引脚如实标为未扇出，不写回工程文件）。
- 差分间距与换层/伴地对称检查（离线纯标准库）：
  `python src/tracecoach/cli.py diff-check --project <工程目录或.eprj3> --net USB_DP`（自动按 `topology.diff_pairs` 配对找伴生 N 网络，也可 `--peer-net USB_DM` 显式指定；`--target-gap-mil` 目标间距默认 8mil、`--gap-tol-mil` 偏差容差默认 3mil、`--return-via-dist-mil` 伴地最大距离默认 80mil）。
  - 检查项：`diff_spacing_mismatch`（平行重叠段边到边间距偏离目标，含焊盘/起终点 35mil 扇出豁免与重叠 ≥40mil 门槛，短分叉不误报）、`diff_via_asymmetry`（两侧已布线时过孔数不同或信号层集合不同）、`diff_missing_return_via`（信号换层过孔 80mil 内无 GND 过孔），达标给出 `diff_spacing_ok`。
  - 交互后端同时开启与独立调用：窗口「检查当前走线」调用的 `CoachApp.inspect_current` 已在差分目标上自动并入这三项检查（非差分目标自动跳过，不影响原结果）；也可直接调 `GET/POST /api/diff-geometry`（`{"net": "USB_DP", "peer_net": "USB_DM"}`）或 `CoachApp.diff_geometry_report`。底层 `inspect_tracks(..., include_diff_geometry=False)` 默认关闭保证向后兼容。

### 分组运行命令与预期结果

| 编号 | 测试案例 | 运行命令 | 是否需要嘉立创 | 预期结果（本机实测） |
| --- | --- | --- | --- | --- |
| **T1** | `.eprj3` V3 日志重放与解析单测 | `python tests/test_eprj3_parser.py` | 否 | `Ran 24 tests` → **OK**（24 项通过；覆盖 ticket 覆盖、墓碑剔除、旋转变换、跨线同名合并、离线飞线等） |
| **T2** | 真实客户端生成工程的正常/故障对照测试 | `python tests/test_real_fixtures.py` | 否 | `Ran 11 tests` → **OK**（11 项通过：正常板 0 误报；故障板准确报出 `R2` 接到 `5V` 上拉与 `CC2` 缺 `5.1kΩ` 下拉；离线电源指导命中近端电容 `C4`；87 个焊盘 ID 唯一） |
| **T3** | 几何路由、载流线宽、LLM 护栏、手画检查、USB/差分等长与扇出/对称核对单测 | `python -m unittest tests.test_guidance tests.test_inspector tests.test_llm_offline tests.test_id_undo tests.test_pad_peer_guidance tests.test_diff_length tests.test_fanout tests.test_diff_symmetry` | 否 | **141 项全部 OK**（线宽单调、避障、单引脚对端、Type-C 差分配对、P/N 长度与 skew、细间距未扇出/stub/细颈/差分对称扇出、平行段耦合间距偏差、换层/过孔对称与伴地回流过孔检查、安全告警保底、超时降级） |
| **T4** | CLI 封装、安全护栏与叠加防重叠单测 | `python tests/test_eda_offline.py` | 否 | 23 项全部 **OK**（非本实例会话拒绝关闭、origin=user 保护、叠加无 NaN、标签互不重叠） |
| **T5** | 交互窗口与 CLI 离线集成测试 | `python tests/test_ui_server.py` | 否 | **26 项全部 OK**（离线窗口模式完整交互、电流滑块、模拟画错 FAIL 并纠偏、落铜/虚拟撤销、事件推送开启时仅由真实事件触发画布读取、路由防目录穿越、CLI 子命令与 JSON 导出、原工程 SHA256 不变） |
| **L1** | **在线嘉立创 CLI 端到端集成测试** | PowerShell：`$env:TRACECOACH_LIVE_EDA="1"; python tests/test_live_eda_cli.py`<br>bash：`TRACECOACH_LIVE_EDA=1 python tests/test_live_eda_cli.py` | **是** | 5 项全部 **OK**（约 50–70s：在 `sensor_node_good` 的**临时副本**上完成：①快照与选中 3V3 飞线 ②画布叠加网表零变化且截图 >10KB ③Coach 方案集成 ④落铜→回读增加→撤销回退 ⑤会话关闭、不碰用户会话、原工程哈希不变） |

> 未设置 `TRACECOACH_LIVE_EDA=1` 直接运行 `test_live_eda_cli.py` 时，会自动跳过在线项而不会报错（方便 CI 与无客户端机器直接跑全量 `unittest discover`）。

### 在线画布指导与纠偏证据采集脚本

想直接在自己的嘉立创EDA里生成一组可见画布截图证据，运行（只在临时目录副本上操作，关闭自己开的会话）：

```powershell
python scripts/demo_capture.py

# 差分 P/N 长度失配识别 → 画布标注 → 等长补偿复检（真实客户端临时副本，串行单会话）
python scripts/demo_diff_skew_capture.py
```

`demo_capture.py` 生成 `demo_01`～`demo_03` 与 `demo_evidence.json`；`demo_diff_skew_capture.py` 生成 `demo_04_diff_skew.png`、`demo_05_diff_skew_pass.png` 与 `demo_diff_evidence.json`（均在 `docs/images/`）。

### USB / 差分等长（长度失配 skew）核对用法与边界（2027-01-02 新增）

回答「USB 等长布线能识别吗？」：**Phase 1 已支持识别与纠偏提示**（自动识别差分对 + 已布铜线主干长度核对 + 交互窗口与原生画布标注），自动蛇形绕线生成属于 Phase 2（尚未交付，不夸大）。

- **配对能力**：`analyze_topology` 输出 `topology.diff_pairs` 与 `usb_diff_nets`，支持 `USB_DP/DM`、`D+/D-`、`_P/_N`、Type-C 连接器 `DP1/DN1` 与 `DP2/DN2`（如 `Dp1/Dn1` 对应 A6/A7、`Dp2/Dn2` 对应 B6/B7，同组配对不交叉），以及 MCU 复用引脚名 `PA12/USB1DP`；已连线的 `N$` 自动网名可按引脚对配对，单脚悬空 `N$` 网络不误配。
- **长度算法**：按端点容差建图，**严格层纪律**（同层线段在真实交点/T 投影/锚点投影精确切分；跨层只经同网过孔 barrel 或 PTH 金属孔盘桥接，SMD 焊盘严格限自身层；容差内端点缝合边按欧氏距离赋权），Dijkstra 求起点→终点**最短连通主干长度**。单段 `track` 或单焊盘点选自动取两侧各自的网络规范跨度（最远焊盘对/铜线直径），不拿本侧小段比伴生整网；支线与未接入起点的孤岛铜皮（按图连通分量计 `island_count`）分开统计；伴生未布或未布通时归入 `in_progress` 提示，绝不按 0mil 误报巨大失配。
- **触发方式**：
  - 自动：选中网络属于差分对时，`inspect_tracks` 自动附带 `diff_length_ok`（`ok`）或 `diff_length_mismatch`（`error` → `status='fail'`）或 `in_progress`（`info`）；参数 `diff_skew_tol_mil` 默认 `5.0mil`，可经参数覆盖（`inspect_tracks(..., diff_skew_tol_mil=10)` 或 `params={"diff_skew_tol_mil": 10}`）。
  - 交互窗口手动指定伴生网络：左侧「长度对比伴生网络」输入框填伴生网络名（如 `I2C_SDA`）+「长度差容差 mil」，点「检查当前走线」即可对任意两根网络做长度对比（HTTP 对应 `POST /api/inspect {"peer_net": "...", "diff_skew_tol_mil": 5}`）。
  - `Coach` 讲解 `explanation` 带 `【差分长度核对】`（自动差分对）或 `【长度对比核对】`（手动伴生网对比）结论，`cautions` **仅在超差时**追加长度失配提醒（正常/等长板 0 误报），LLM 返回空 warnings 也抹不掉超差提醒；手动 `peer_net` 只增加长度对比，**绝不改变** I²C/电源等原角色的线宽、去耦途经与安全告警。
- **画布与 UI 展示**：非铜层（层 3）输出 `Skew 40.0mil > 5mil`、`P 460.0 / N 500.0mil` 标签与标记（不画遮挡铜皮的粗线），叠加前后 `pcb_Net.getNetlist()` 逐字一致；UI 报告卡展示 P/N 主干、容差、两侧过孔数与连通标志。
- **诚实边界（非目标）**：长度按已布铜线几何总长估算，不含过孔 stub 等效长度、换层回流路径差异与介质传播速度差，不能替代嘉立创自带差分 DRC 与板厂阻抗核算；Phase 1 不自动生成蛇形补偿铜线，也不承诺对内耦合间距全程恒定。非 USB 的 `_P/_N`（如 RS-485）不硬套 USB 固定 `10mil/8mil` 文案，提示按目标差分阻抗（120Ω/100Ω 等）与叠层计算。

## 五、真实运行效果（嘉立创EDA 4.1.148 实拍画布）

以下第 1–3 张图由 `scripts/demo_capture.py`（2027-01-01）、第 4–5 张图由 `scripts/demo_diff_skew_capture.py`（2027-01-02）通过 `lceda-pro` CLI 在真实客户端 **4.1.148** 中渲染采集，测试工程均为仓库内自带原创 `.eprj3` 工程 `examples/fixtures/sensor_node_good` 的临时副本：

### 1. 选中电源连接 → 先去耦电容 C4 再进 U1.24（500mA 负载）
画布叠加层画出从 `U2` 电源端绕开 U1 本体、途经近端去耦电容 `C4` 再到 `U1.24` 的路径、圆环、箭头、①②③ 步骤与 `W>=20mil` 线宽标签：

![500mA 画布实时指导](docs/images/demo_01_guidance_500ma.png)

### 2. 条件变化：负载电流调至 2000mA → 线宽建议自动加粗为 ≥110mil 并重画
拖动电流参数后，按 IPC-2221 载流估算的推荐线宽从 `20mil` 增大到 `110mil`，画布上的 `W>=110mil` 标注同步更新（电流单调增大→线宽单调增大）：

![2000mA 画布实时指导](docs/images/demo_02_guidance_2000ma.png)

### 3. 异常/画错处理：手画 8mil 细线且绕开去耦电容 C4 → 画布标叉与文字指出原因
用户手画走线被检查器判为 `fail`：检出 `thin_track`（线宽仅 8mil 不满足载流要求）与 `bypasses_decoupling`（`未经过 C4 焊盘`），画布直接在出错位置打叉并标注：

![手画错误走线检查反馈](docs/images/demo_03_inspect_feedback.png)

### 4. USB/差分等长核对：P=460.0mil / N=500.0mil，Skew 40.0mil > 5mil → 画布告警
2027-01-02 由 `scripts/demo_diff_skew_capture.py` 在嘉立创 4.1.148 **临时副本**（串行单 headless 会话，`save=False`）上采集：以 Type-C 座 J1 真实 USB2.0 D+/D- 网络 `J1.A6 (Dp1)`/`J1.A7 (Dn1)`（PCB 网名 `N$J1.A6`/`N$J1.A7`，脚本显式指定该网络对为差分核对对象），在板内开阔区（约 x 700~1000、y −750~−950mil，非直接从 J1 引脚拉线）画入一短一长两组 10mil 测试铜线；在线快照识别出 `diff_length_mismatch`，层 3 输出 `Skew 40.0mil > 5mil` 与 `P 460.0 / N 500.0mil`（叠加前后 `netlistUnchanged=true`）：

![差分长度失配画布标注](docs/images/demo_04_diff_skew.png)

### 5. 等长补偿后复检：P=500.0mil / N=500.0mil，Skew 0.0mil ≤ 5mil → PASS
对较短侧补等长绕线后，在同一临时副本重新快照复检得到 `diff_length_ok` 且 `status='pass'`（层 3 标注 `Diff OK Skew 0.0mil <= 5mil`，`netlistUnchanged=true`）；脚本收尾经 **ID 差集与画布层 3 实测图元数双核验**确认叠加与测试铜线 0 残留、原工程文件 SHA256 全树不变（证据 JSON：[demo_diff_evidence.json](docs/images/demo_diff_evidence.json)）：

![差分等长补偿后复检通过](docs/images/demo_05_diff_skew_pass.png)

## 六、原创测试工程说明（许可干净、来源可追溯）

`examples/fixtures/` 下的两个工程由脚本 `scripts/build_fixtures.py` **调用嘉立创客户端官方 API** 放置真实立创器件（按 C 编号检索）、连线、同步 PCB 并落盘生成，电路为我们自行设计的测试电路（MIT 许可）：

- `sensor_node_good`：正确参考板（USB-C CC1/CC2 各 5.1kΩ 下拉、I²C 4.7kΩ 上拉到 `3V3`、LDO `ME6211C33M5G` 供 `3V3`、去耦电容 `C4` 贴近 MCU 电源脚、`C5` 放在远角）；
- `sensor_node_faults`：故障注入变体板，与正常板仅 3 处差异——`R2/R3` 的 I²C 上拉改接到 `5V`、CC2 下拉电阻 `R5` 脱离 `CC2` 网络（CC2 缺下拉）；
- 预期真值记录在 `examples/fixtures/manifest.json`。

## 七、已核实的嘉立创 4.1.148 CLI / API 使用要点（踩坑记录）

我们在真实客户端上逐条实测验证了一批 CLI 与扩展 API 行为，整理在 [docs/cli-verified-notes.md](docs/cli-verified-notes.md)，供社区开发者参考（例如 `--code-file` 用 `.js` 后缀会走模块加载报错而 stdin `-` 最稳、`setLayerVisible` 第二参是「隐藏其它层」、`navigateToRegion` 只画探针框不缩放、焊盘 `create` 返回临时 ID 合并后需按差集撤销等）。

## 八、多模型厂商实测结果（真实调用，非模拟）

我们在同一作品版本、同一组 4 个任务样例（套件指纹 `sha256` 记录在案）下实测了 **4 家模型厂商**（共 16 次真实模型调用），全部通过本任务组验证：

| 模型厂商 | 模型名称与版本 | 接入方式 | 裸模型输出 schema 合格 | TraceCoach 护栏后最终通过 | 平均耗时 |
| --- | --- | --- | --- | --- | --- |
| Moonshot AI（月之暗面） | `kimi-k3.2-flash` | 官方 OpenAI 兼容 API | **3/4** | **4/4**（1 次护栏拦截自动兜底） | 14.5 s |
| DeepSeek（深度求索） | `deepseek-flash`（上游 `DeepSeek-V4.1-Flash-1017`） | OpenAI 兼容接口（聚合网关渠道） | 4/4 | **4/4** | 12.6 s |
| Google（Google AI） | `gemini-3-flash-preview` | OpenAI 兼容接口（聚合网关渠道） | 4/4 | **4/4** | 9.1 s |
| OpenAI | `gpt-6.3-astra` | Codex CLI v0.180.0（订阅 OAuth） | 4/4 | **4/4** | 20.5 s |

其中 Moonshot 样例真实出现了「裸输出 3/4 合格、加护栏后 4/4 通过」，直接证明了策略校验护栏 + 本地规则兜底的价值。完整测试样例、预期结果、逐样例明细与复现命令见 [docs/model-compatibility.md](docs/model-compatibility.md) 和 [docs/benchmark-results.json](docs/benchmark-results.json)。本机 DeepSeek 官方直连 Key 余额不足（402），DeepSeek/Google 本次通过用户自建的 OpenAI 兼容网关渠道实测，已如实标注接入渠道。

## 九、当前进度与后续里程碑

当前已完成：离线 `.eprj3` 解析与拓扑（含 Type-C USB2.0 差分对分组配对）、几何指导与手画检查、**USB/差分长度失配（skew）识别与画布/窗口纠偏提示**、LLM 护栏与多协议适配器、嘉立创 CLI 画布桥接、**正式交互窗口 `ui/` 与 `cli.py`**、**4 家模型厂商实测**，以及离线 **225 项**（2027-01-02 实测全 PASS，CI 矩阵覆盖）+ 在线 **5 项**测试（2027-01-02 真机重跑全 PASS），并已完成真机演示视频。按目标验收表保守核算**加权完成度为 96%（核心目标全部完成，仅 G8 细飞线鼠标直接点选限制保守扣除 4%）**。后续将通过持续 PR 推进：差分长度失配的自动蛇形绕线补偿（Phase 2）、差分阻抗按叠层参数计算、更多模型厂商与 8+ 样例扩充、事件驱动的边画自动纠偏开关，以及社区复现与反馈收集。

## 十、演示视频

真机录制演示视频（真实嘉立创EDA 4.1.148 窗口 + 真实交互窗口操作，含使用场景、真实输入与可核验结果、条件变化与异常处理、对照立项目标完成情况与现有限制）已发布至 GitHub Release，评审期内公开免登录可访问：

- **观看页面（GitHub Release）**：https://github.com/14790897/trace-coach/releases/tag/demo-v1.0
- **MP4 直链（1920×1080，8 分 34 秒）**：https://github.com/14790897/trace-coach/releases/download/demo-v1.0/TraceCoach-demo-1080p.mp4
- **外挂字幕（SRT）**：https://github.com/14790897/trace-coach/releases/download/demo-v1.0/TraceCoach-demo-1080p.zh.srt
- **分段说明与复现指南**：见 [docs/演示视频说明.md](docs/演示视频说明.md)

[![TraceCoach 真机演示视频封面](docs/images/demo_cover_1080p.jpg)](https://github.com/14790897/trace-coach/releases/tag/demo-v1.0)

| 时间点 | 内容 |
| --- | --- |
| 00:00 | 片头：项目与赛事话题 |
| 00:11 | ① 使用场景与痛点（30 根待布飞线、去耦/CC/I²C 讲究） |
| 00:42 | ② 操作演示：画布鼠标点选引脚自动跟随出指导 |
| 01:30 | ② 条件变化：电流 500→2000mA，线宽 20→110mil |
| 02:07 | ② 异常与闭环：模拟画错 FAIL→撤销→落真铜→精确撤销 |
| 03:19 | ② 故障板告警：I²C 上拉电阻接到 5V 耐压告警 |
| 03:48 | ② 故障板告警：CC2 缺少 5.1kΩ Rd 下拉告警 |
| 04:13 | ② 大模型护栏：超时/非 JSON/跨网短路/抹告警 4 类故障注入 |
| 05:34 | ② 护栏实测汇总：4/4 PASS 断言通过 |
| 05:48 | ② 多模型实测（4 家）+ 真跑 149 项测试 + Git 连续提交 |
| 07:16 | ③ 完成情况：公开仓库、连续提交记录与目标验收表 |
| 07:58 | 现有限制、复现方法、二维码与参赛话题 |

视频在 GitHub Release 的发布简介与本 README 均完整保留统一参赛话题：

#嘉立创EDA AI生态热身赛

