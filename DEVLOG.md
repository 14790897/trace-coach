# 开发日志（DEVLOG）

本文件按真实日期记录 TraceCoach 的开发过程、实测结果与下一步计划。所有记录对应真实 Git commit / PR，不伪造时间、不突击一次性上传。

> 赛事统一话题：`#嘉立创EDA AI生态热身赛`

## 2027-01-01（Day 1：立项调研、可行性验证、核心引擎与测试套件落地）

### 1. 比赛规则与竞品调研（均有真实网页/接口依据）
- 核对官方赛事页与公众号原文：
  - 报名与提交精确截止为北京时间 **2027-02-12 00:00**（接口字段 `2027-02-11T16:00:00.000Z`）；
  - 作品须赛事期间新立项，GitHub 公开仓库，中文 README、目标验收表、≥3 个可运行测试案例（写清安装步骤、运行命令、预期结果）、公开演示视频；
  - README 与视频简介须完整保留 `#嘉立创EDA AI生态热身赛`；
  - 立项人工审核通过后才开放作品提交；AI 评审核验核心目标达成与加权完成度 ≥80%。
- 竞品扫描（第三方公开汇总站 652 个项目 + 相邻项目 README 原文）：许愿式从零画板与通用 ECO 拥挤；官方 `easyeda-schematic-review-skill` 明确只读不改图；`pcb-beginner-coach` 在浏览器 HTML 教学且布完线才查走线；Pado 为手输 mil 阈值检查浮窗。**「画线前/画线中选中即教、原生画布叠加指导与纠偏」定位清晰且与现有项目有实质差异**。
- 方向由用户拍板：做「画 PCB 时选中某根连线/引脚，Agent 在窗口里讲怎么连，并在屏幕上给出指导」的交互式指导 Agent；报名模型厂商与目标简述在官网报名表预填（实名信息由本人填写后提交）。

### 2. 仓库与工程底座
- 今天 16:52（北京时间）创建 GitHub 公开仓库 https://github.com/14790897/trace-coach ，当天持续推送多次提交。
- 纯 Python 标准库（核心零第三方依赖）模块化代码结构，共享数据契约 `model.py`。
- 通过官方 `lceda-pro` 客户端 API 生成两个原创 `.eprj3` 工程 `sensor_node_good` 与 `sensor_node_faults`（12 个器件、87 个 PCB 焊盘、30+ 真实飞线），附 ground-truth `manifest.json`。

### 3. 各模块完成与测试结果（真实命令实跑）
- 离线 `.eprj3` 解析与拓扑（`eprj3/`）：V3 日志 ticket 重放、墓碑剔除、空间哈希连通并查、电源 `Global Net Name`、导线 `ATTR(NET)`、`.epcb2` 封装焊盘几何与离线 MST 飞线、电路角色拓扑。
  - 修复实测 bug：离线 `PAD_NET` 第 4 项为封装模板内部 ID（跨器件复用 `'e8'`），已改为 `compId:pin:templateId` 保证板级唯一，并加唯一性回归测试。
- 几何与策略引擎（`pcb/`、`guidance/`）：IPC-2221 载流线宽、网格 A* 避障路由（加入器件本体障碍盒与长段自适应网格，避免路线横穿 U1 芯片本体）、途经电容航点、策略 schema 白名单护栏、本地安全告警保底（LLM 输出不得删除）、手画走线检查器（`thin_track`/`short_risk`/`bypasses_decoupling`/`enters_keepout`/`acute_angle`）。
- 嘉立创 CLI 桥（`eda/`）：`LcedaCli`、`EdaSession`、`scripts.py` 与 `overlay.py`（闭环 `zoomTo` 缩放、标签防重叠与避线排版、非铜层叠加前后网表一致性校验、按差集幂等撤销）。
- LLM 多厂商适配器（`llm/`）：OpenAI 兼容（`response_format` 400 自动去参重试）、Anthropic Messages、Codex CLI（隔离 `cc-switch` 环境变量），密钥脱敏、超时/非 JSON 分类异常。
- 测试：
  - 离线 T1–T4 共 **119 个用例全部 PASS**；
  - 在线真实客户端 L1 **5 个用例全部 PASS**（含快照/选中/事件/叠加网表不变/截图/Coach/落铜撤销回退/用户会话保护与原工程哈希不变）；
  - `scripts/demo_capture.py` 成功在真实客户端生成 `demo_01_guidance_500ma.png`、`demo_02_guidance_2000ma.png`、`demo_03_inspect_feedback.png` 及证据 JSON。
- 踩坑笔记已整理：[docs/cli-verified-notes.md](docs/cli-verified-notes.md)（如 `setLayerVisible` 第二参、`navigateToRegion` 不缩放、合并后新 ID 导致幽灵 ID 批量删除静默失败等）。

### 4. 过程中的意外与教训（如实记录）
- 下午同时并行跑 4 个模块 agent 时，多个 agent 各自开了大量嘉立创 headless/可见探针会话，机器内存占用一度升至 88%（仅剩约 3.8GB 可用），随后 EasyEDA 主进程的所有渲染窗口（含用户开着的两个 GUI 窗口）退出，仅剩无窗口主进程外壳。
  - 已核实磁盘上用户的 EDA 工程源文件修改时间均未变化（今天 11:40 与昨晚 23:15，均早于本次开发）；我们未对用户 `origin=user` 会话执行任何 close/abort 命令，所有写操作均只在临时副本。
  - 复盘整改：**后续所有嘉立创客户端测试严格串行单会话执行，finally 只关闭自己创建的会话，不在本机内存紧张时并行开多个 Electron 窗口**；相关资源纪律已写入 `docs/cli-verified-notes.md` 第 5 节。

### 5. 晚间追加实测成果（2027-01-01 19 时前后，真实运行）
- 完成交互窗口 `src/tracecoach/ui/server.py` 与零构建 ES Module 前端（离线演示模式 + 在线画布联动模式）及统一入口 `src/tracecoach/cli.py`（`doctor`/`inspect`/`guide`/`ui`）。新增 `tests/test_ui_server.py` **25 项离线测试全过**，全仓离线测试达到 **144 项**（GitHub Actions 3.10/3.12 CI 全绿）。在线 `CoachApp`（`headless=False` 可见窗口）冒烟实测通过：选 `3V3` 自动推荐途经 `C4`、截图 313KB、模拟画错返回 `fail`、会话正常关闭。
- 完成多模型厂商真实横测 `scripts/bench_models.py`（同一作品 commit、同一组 4 个任务样例指纹、每样例仅调用模型一次同时统计裸输出与护栏后结果）：
  - 4 家全部通过：**Moonshot `kimi-k3.2-flash`**（裸输出 **3/4** → 护栏后 **4/4**，1 次裸输出不合规被护栏拦截并自动降级兜底，为真实运行的护栏价值证据）、**DeepSeek `deepseek-flash`**（上游 `DeepSeek-V4.1-Flash-1017`，4/4 → 4/4）、**Google `gemini-3-flash-preview`**（4/4 → 4/4）、**OpenAI `gpt-6.3-astra`**（Codex CLI 订阅 OAuth，4/4 → 4/4）。
  - 记录已落盘 `docs/model-compatibility.md` 与 `docs/benchmark-results.json`（含样例、预期结果、运行命令、模型名与版本，密钥零落盘）。
  - 备注：Moonshot 模型要求 `temperature=1` 且思考链需足够 `max_tokens`（已在横测 `extra_body` 中处理）；本机 MiniMax 官方直连余额 402、DeepSeek 官方直连余额 402，Anthropic 在聚合网关上游配额 404/429，均未计入通过厂商（不凑数不虚报）。
- 目标验收表更新：核心目标 G1–G7 全部完成（含 G7 四厂商实测），G9 CI 完成，G8 主体完成（待视频内补充画布鼠标选中自动跟随现场证据），保守核算加权完成度已达 **90%**。

### 6. 下一步（M2–M3）
- 落地正式交互指导窗口 `src/tracecoach/ui/server.py`（浏览器窗口展示选中信息、拓扑原因讲解、电流滑块、落铜/撤销/检查按钮、SVG 局部图）与 `selected` / 图元事件自动跟随选中。
- 离线原理图网表与客户端 `sch_Netlist.getNetlist` 逐脚交叉核验；正常板/故障板的 I²C 与 CC 场景加入画布选中指导演示。
- 合并后合并原工程哈希校验、更多正常/异常测试场景入 CI。

### 7. 真机演示录制准备中的交互改进（2027-01-01 19:25）
- 在录制画布真机鼠标点击链路时实测发现：用户在嘉立创画布上**单击单个焊盘/器件**时，`SelectedTarget.start == end`，原逻辑直接按起终点重合处理，只在画布上画出约 10mil 的原地短线，指导价值不高；另外画布中飞线太细时鼠标点击容易落到器件本体（如 Type-C 连接器 `J1`）而选中 `component`。
- 改进 `Coach.make_plan`：新增 `_normalize_point_target`，当单点目标（焊盘/器件/引脚且起点≈终点）被选中时，优先在 `board.ratslines` 中找与该脚相连的同网络飞线并取**对端焊盘作为待连目标**（无飞线时退到最近同网其它焊盘）；`CoachApp._build_plan` 同步 `self.target = plan.target`，保证右侧 UI 目标卡、步骤文案与画布走廊一致。
- 真机鼠标点击焊盘能稳定选中对应 `primitiveId` 并触发目标切换（本机实测约 11.6s 一轮；事后复盘确认当时触发读取的是 4 秒兜底轮询而非事件推送，推送通道在下一节第 8 节才定位并修好）。
- 录制前联调还发现：`poll_events` 在 `auto_follow=True` 时即使已注册事件推送也仍每 4 秒兜底调用一次 `es.selection()`（拉起 CLI `invoke` 并全程持有 `app._lock` 数秒），导致与右侧 UI 按钮点击抢锁、交互发涩。改为**推送已启用时仅由真实推送的选中事件触发画布读取**（推送未启用时仍保留 4 秒兜底轮询），并在 `tests/test_ui_server.py` 新增 `test_26` 覆盖「无事件零读取 / 真实事件立即读取 / 关推送恢复兜底」三种情况；`run_cases.py` 已将新测试组纳入 T3/T5。

### 8. 修复画布事件推送「假在线」并实测打通 selected 自动跟随（2027-01-01 晚）

- 录制前用真实鼠标在画布点击焊盘联调时发现：虽然 `event_push_enabled=True`、3 个监听器均 `isEventListenerAlreadyExist=true`，但本地 HTTP 服务从未收到 `/api/eda-event`，之前观察到的「自动跟随」实际完全依赖 4 秒兜底轮询。
- 根因定位（客户端内回显测试）：① 嘉立创扩展沙箱禁用了原生 `fetch()`，抛 `[pro-api] 扩展内 fetch() 方法已被禁用！请使用 API SYS_ClientUrl 类内的方法替代`，而原 `postEvent` 的 `.catch(() => {})` 把异常静默吞掉；② 改用 `SYS_ClientUrl.request` 后实测其 `data` 参数在 4.1.148 会被丢弃（POST body 恒为 0 字节），但 **URL 查询参数 GET 可完整送达**。
- 修复：`REGISTER_EVENTS_JS` 的 `postEvent` 改用 `eda.sys_ClientUrl.request('.../api/eda-event?payload=' + encodeURIComponent(...), 'GET')` 推送（带实时选中图元 ID 列表），事件类型用闭包内确定的 `spec.type`；`server.py` 的 `/api/eda-event` 支持 GET `payload` 解析；`session.py` 的 `start_event_push` 校验注册 `count > 0`（失败抛出以便如实回退轮询）。
- 离线测试：`test_eda_offline.py` 锁定 JS 使用 `sys_ClientUrl.request` 与 `encodeURIComponent`；`test_ui_server.py` 的 `test_04` 补充 `GET /api/eda-event?payload=...` 全链路断言，全量 **149 项离线测试通过**。踩坑细节同步沉淀至 `docs/cli-verified-notes.md` 第 6 节。

### 9. 完成真机演示视频录制、合成与公开发布（2027-01-01 晚）

- 按官方三项内容要求完成 **8 分 34 秒、1920×1080、30fps** 真机演示视频录制：嘉立创 EDA 4.1.148 可见窗口 + 真实 Chrome 交互窗口 + Windows Terminal + GitHub 网页；用 Windows Graphics Capture 按窗口句柄采集真实表面，鼠标点击/滑块拖拽/键盘回车均为真实系统输入；配音与逐句字幕按当场实测数值生成。
- 内容覆盖：使用场景（30 根待布飞线）→ 画布点选引脚自动跟随（`R2.1 → U1.42`，约 14.5s，`netlistUnchanged=true`）→ 电流 500→2000mA 线宽 20→110mil → 模拟画错 5 错 1 警告与走线数 2→6→2 撤销、落真铜与 2→6→2 差集撤销 → 故障板 I²C 5V 上拉与 CC2 缺下拉告警 → 本地 HTTP 故障注入 4 类护栏实测 4/4 PASS → 4 家模型横测与 `run_cases.py` 现场真跑 149 项全 PASS → GitHub 连续提交与 `目标验收表`。
- 质检：全片 12 段音频 mean 响度 -27.6~-28.7dB 一致、无削波，音画流时长差 0.02s；逐场景抽帧人工目检无乱码、无隐私窗口入镜；SRT 无密钥泄漏。
- 发布：上传至仓库 GitHub Release [`demo-v1.0`](https://github.com/14790897/trace-coach/releases/tag/demo-v1.0)（MP4 + SRT + 封面），Release 简介、封面/片尾画面与 README 第十节均含精确话题 `#嘉立创EDA AI生态热身赛`；回填 README 与目标验收表（G10 完成，保守加权完成度 96%）。外部视频平台（如 B 站）同步前会先征得用户确认，站内提交作品待官方立项审核通过开放后办理。

## 2027-01-02（Day 2：USB / 差分长度失配识别与画布纠偏提示 Phase 1 落地并真机实测）

> 本日工作通过独立 `git worktree`（分支 `feat/dev-20270102`）与 Pull Request 合入 `main`；基线检查确认 `main` 原有 149 项离线测试全过、工作区干净，剩余可用内存约 7.9~8.7GB（高于 4GB 在线门槛）。

### 1. 里程碑选择与起因
- 查看 GitHub open issues（#1/#4/#5/#6/#7/#8/#9/#10），挑选 Issue **#10**（源于真实用户提问「USB 等长布线能识别吗？」）作为今日一个内聚、完整做扎实的里程碑单元，只交付其约定的 **Phase 1**（配对补全 + 长度失配识别与画布/窗口提示），明确不做也不虚报 Phase 2（自动蛇形绕线生成、阻抗叠层反推）。
- Issue 看板清理准备：#1（交互窗口 server 与离线/在线双模式）与 #9（演示视频三段式分镜/脚本与话题）经核对代码与 `docs/演示视频说明.md`、已发布 Release 视频后确认早已完成，在 PR 合并后附证据评论关闭；#10 Phase 1 完成后关闭并在 Issue 中说明 Phase 2 边界。

### 2. 实现内容（核心纯标准库、模块化小函数）
- **配对与角色区分**：
  - `src/tracecoach/pcb/roles.py` 新增 `usb_pin_pos_neg_group` 与 `is_usb_diff_net`：`ROLE_LABELS` 保持原 9 项不变、`classify_net` 契约不变；支持 `DP/DN`、`DP1/DN1`、`DP2/DN2`（含 `Dp1/Dn1` 大小写混合）、`USB_DP/USB_DM`、`USB1DP/USB1DM` 与 `PA12/USB1DP` 复用引脚名按组配对，同接口正反插两组不交叉。
  - `src/tracecoach/eprj3/topology.py` 补充 `DP1/DN1`/`DP2/DN2` 网络名配对、Type-C 引脚分组配对并输出 `topology.usb_diff_nets`；单脚悬空的 `N$` 自动网不参与配对（避免把未连接的 J1 USB 脚误判成已连差分对），已连到其它器件引脚（≥2 引脚）的 `N$` 网络可正常配对。
  - 非 USB 通用 `_P/_N`（如 `RS485_P/N`）在 `rules.py`/`coach.py` 不再硬套 USB 固定 `10mil/8mil` 文案，改为提示按目标差分阻抗（如 RS-485/CAN 120Ω、LVDS 100Ω）与板厂叠层计算间距。
- **铜线长度图与失配核对**：新建 `src/tracecoach/pcb/diff_length.py`（约 600 行纯标准库）：
  - `analyze_net_length`：端点容差（默认 3mil）建图，**层感知连接**（不同层之间只有同网过孔 barrel 或 PTH 金属化孔焊盘才能桥接，避免把跨层交叉走线误判连通），T 型分支与起终点锚点投影自动切分，多源 Dijkstra 求 start→goal **最短连通主干长度**；支线 `branch_length_mil` 与未连到起点的孤岛铜皮 `disconnected_length_mil`/`island_count` 分开统计，恒等式 `total = main + branch + disconnected`，绝不把断开的支线算进主干造成「假等长」；同时统计分层长度与网络/主干过孔数。
  - 增量手画兼容：`board.tracks` 同网已有铜线与 `drawn_tracks` 按几何去重合并；本侧未连通、伴生未布线或伴生未布通时统一归入 `in_progress`（`severity='info'`）并写明原因与已画进度，绝不按 0mil 误报失配；两侧主干都连通后，等长达标出 `diff_length_ok`（`ok`），超容差出 `diff_length_mismatch`（`error` → `status='fail'`），`details` 给出 `len_p_mil`/`len_n_mil`/`skew_mil`/`diff_skew_tol_mil`/`via_count_p`/`via_count_n`/`connected_p`/`connected_n` 及几何估算边界 `boundary_note`。
  - `inspect_tracks` 新增 `diff_skew_tol_mil`（默认 `5.0`）、`params`、`peer_net` 参数；`InspectFinding` 新增可选 `details` 字段（向后兼容）。
- **画布叠加、Coach 与交互窗口**：
  - `overlay.inspect_to_overlay_shapes` 对 `diff_length_mismatch` 输出层 3 `Skew 18.5mil > 5mil`、`P ... / N ...mil` 标签与小 X 标记，对 `diff_length_ok` 输出 `Diff OK` 标签（防重叠、无 NaN）；有差分结论时不画逐段重复的 `width_ok` 圆环。
  - `Coach.make_plan` 讲解增加 `【差分长度核对】` 与边界说明，`cautions` **仅在超差时**追加长度失配提醒（正常/等长板 0 误报，LLM 空 warnings 也抹不掉）。
  - `ui/server.py` + 零构建前端新增「长度对比伴生网络 `peer_net` + 长度差容差」输入框与 `POST /api/inspect` 参数支持；报告卡展示 P/N 主干、容差、过孔数、连通标志与边界说明（两侧未全连通时 Skew 显示「暂不判定」）；离线 SVG 全板图与局部 SVG 也渲染对应长度核对标注。
- **可复现真机采集脚本**：新增 `scripts/demo_diff_skew_capture.py`（临时副本、`save=False`、先离线预检路径干净度、ID 差集清理铜线并轮询确认恢复基线、`finally` 只关闭自己创建的会话、全树 SHA256 校验原工程）。

### 3. 实际运行的测试与真机验证结果（全部真实跑过）
- **离线测试**：
  - `python scripts/run_cases.py --mode offline`：T1(24) + T2(11) + T3(109) + T4(23) + T5(26) = **193 项全部 PASS**（`tests/test_diff_length.py` **44 项**全部通过，已并入 `run_cases.py` T3，同时被 CI 的 `unittest discover` 自动发现）。
  - `PYTHONPATH=src python -m unittest discover -s tests -t .`：`Ran 193 tests` → **OK**（1 项 L1 在线类在未设环境变量时按预期 skip）。
  - 前端 JS：`node --check` 对 `components.js`/`main.js`/`api.js`/`state.js` 全部通过；用 Node 模拟 DOM 直接调用 `renderReport` 渲染差分卡片冒烟通过，并用 Node `vm` 对 `CLEAR_OVERLAY_JS` 做「批量删除首次静默失败重试成功」与「永远删不掉如实返回残留且保留跟踪 ID」执行级单测。
- **在线真实嘉立创 4.1.148 验证（严格串行、每次只 1 个自有会话）**：
  - `TRACECOACH_LIVE_EDA=1 python tests/test_live_eda_cli.py`：L1 **5 项全部 OK**（多轮重跑均通过，最新一轮 49.5s，含新版 `CLEAR_OVERLAY_JS` 重查真实图元核验 `remainingTracked=0`、用户会话保护与原工程哈希不变）。
  - `python scripts/demo_diff_skew_capture.py`：在临时副本上对 J1 真实 `Dp1`/`Dn1` 网络名 `N$J1.A6`/`N$J1.A7`（脚本显式指定为差分核对对象）在板内开阔区画入测试铜线并在线快照检查——
    - 失配态：画布实测 P 主干 **460.0mil**、N 主干 **500.0mil**，`skew=40.0mil > 5.0mil`，`status='fail'`，检出 `diff_length_mismatch`；层 3 叠加 `netlistUnchanged=true`、截图 `demo_04_diff_skew.png`；
    - 补偿后：清理重画补偿 P 侧后，P **500.0mil** / N **500.0mil**、`skew=0.0mil`，`status='pass'`，检出 `diff_length_ok`，`netlistUnchanged=true`，截图 `demo_05_diff_skew_pass.png`；
    - 收尾断言全过：`overlay_remaining_tracked=0`（真实重查计算）、`layer3_counts_before == layer3_counts_after_clear`（实测均为 `{poly:0,str:0}`）、`layer3_restored_to_baseline=true`、`test_tracks_restored_to_baseline=true`、`origin_fixture_sha256_unchanged=true`、`session_closed=true`（检查 `es.close()` 返回 `True`，失败还会按自有 sid 兜底重试关闭；证据 JSON 只在全部成功后才写出，失败绝不覆盖上次好证据）。
- **真实浏览器交互验收**：启动 `--offline-only --no-browser` 本地服务，用内置浏览器打开 `http://127.0.0.1:<port>`，筛选 `I2C_SCL` 飞线、在「长度对比伴生网络」输入 `I2C_SDA`、点击「帮我落这一段铜」与「检查当前走线」：界面报告正确显示伴生未布线 `in_progress`（不误报失配），DOM 中渲染出 `P主干 431.1mil / N主干 0.0mil / 容差 / 过孔 P/N / 主干连通` 与完整边界说明；控制台 0 报错。验证后已关闭浏览器标签页（关闭整个预览面板）并停止本地服务进程。

### 4. 踩坑与修复（真实过程记录）
- `overlay.py` 原逻辑把 `code` 先截断到 18 字符再比较，`diff_length_mismatch`（20 字符）被截断导致分支未命中 → 改为比较未截断的 `raw_code`（单测当场抓住）。
- 长度图初版锚点只找容差内**端点**，走线中途穿过焊盘/锚点而锚点处无端点时漏连 → 在建图前把锚点投影切分进线段列表，使锚点成为真实图节点；中间尝试给虚拟节点挂部分边权的写法会污染 UF 等价类距离造成「捷径」，已废弃并改回真实节点切分。
- 伴生目标端点若直接取「伴生当前铜线最近的线头」会让画了一半的伴生网络永远「自连通」，误报巨大 skew → 伴生有 ≥2 焊盘时锚定伴生真实焊盘（未连到焊盘即 `peer_incomplete`），无焊盘才用铜线端点。
- 显式传入 `topology`（`diff_pairs=[]`）时不能再退回按焊盘 `pin_name` 兜底配对，否则把 `I2C_SCL`/`I2C_SDA` 这类非差分信号误配成对 → 仅在 `topology is None` 时启用焊盘兜底。
- 截图目检两轮迭代：第一轮层 3 标签被防重叠推到 `C3`/`U1` 丝印上、且逐段 `width_ok` 圆环堆叠；第二轮发现层 3 覆盖折线把真实红铜走线盖住。最终去掉盖铜折线、省略重复 `width_ok` 圆环、标签固定在走线下方干净区，并目检确认清晰美观后才纳入 README。实测笔记已同步写入 `docs/cli-verified-notes.md` §3.6。

### 4b. 合并前两轮独立对抗性审查与几何引擎重构（真实过程，不掩饰早期缺陷）
- **第一轮多 agent 对抗审查（3 路只读审查 + 独立怀疑者复核）**：初版 UF 合并端点表示节点实现虽过 26 项自写测试，但审查者构造了 21 个候选边界反例并独立复现确认 **18 项真实缺陷**：
  1. `<3mil` 短铜线段被 UF 合并成自环跳过，主干丢长度（十条 2mil 线段报 `main=0` 配一条不存在的直线 `main_path`）；
  2. SMD L1 焊盘锚点把容差内 L2 悬空线 UF 根拉进来，无过孔也跨层连通误报 `diff_length_ok`；
  3. 无 `net` 字段的 `extra_tracks` dict 同时被算进 self 和 peer，把伴生未布线伪造成等长通过；
  4. 选中单根 `track` 时只量本侧一小段子长度，却与伴生全焊盘跨度比（等长对误报失配）；
  5. 同层 X/+ 十字交叉的 LINE 图元中心线相交处未切分，物理连通的铜皮被判不连通、用 `in_progress` 掩盖失配；
  6. 单击焊盘 `start==end` 或默认占位 `end=(0,0)` 时 `_resolve_span` 丢弃点击位置/把板原点 `(0,0)` 当终点；
  7. 近共线堆叠走线因 0.5mil 间距允许 128 个切分点爆炸成上万子段（n=200 耗时 9.7~17s，持锁卡 UI）；
  8. `island_count` 错用端点 UF 根计数，一个多段 L 形孤岛被算成 N 个岛；
  9. 手动 `peer_net`/`diff_peer_net` 触发 `generic_diff_only`，把 `I2C_SCL`（含 5V 上拉告警）或 `3V3`（含 C4 去耦）策略改写成通用差分并抹掉安全告警/途经点；
  10. `inspect_current` 从 `_guide_params` 偷读上次 `diff_peer_net` 跨目标残留，切到同名伴生网络时报 HTTP 400；
  11. `CLEAR_OVERLAY_JS` 硬编码 `remainingTracked: 0`（审查用 Node 模拟 delete 抛错证实画布图元还在却返回已清净）；
  12. 演示脚本忽略 `es.close()` 返回值（`close_created_session_fast` 返回 False 仍写 `session_closed: true`），且中途断言失败时 `finally` 用残缺 dict 覆盖上次好的 `demo_diff_evidence.json`。
- **几何引擎重构（`diff_length.py` 重写为纯顶点图）**：
  - UF 只合并同层 `≤0.05mil`（纯浮点舍入重合）的端点；每段铜线都是带精确长度的独立图边；
  - 过孔/焊盘（SMD 严格同层+矩形内、PTH/过孔跨层+真实圆盘/矩形内）用 **0 权星型集线节点**连接盘内端点；
  - 所有容差内端点缝合边与锚点连接边权重一律取**欧氏距离 `hypot`**（由三角不等式保证任何捷径都不可能短于真实直线几何），切分点保留精确投影坐标（不做均值移位）；
  - 跨度规则统一：飞线/显式双点用给定跨度，单段 `track`、单焊盘 `start==end`、占位 `end=(0,0)` 两侧统一用各网规范跨度；无 `net` 增量段只归 self 侧；焊盘桥接强制同层检查；
  - `coach.py` 限定只有自动配对且 `role='signal'` 的通用差分对才用通用差分策略，手动 `peer_net` 只输出长度对比结论；`server.py` 移除跨调用残留 peer；`CLEAR_OVERLAY_JS` 改为真实重查画布 ID 差集轮询删除并返回实测 `remainingTracked`；`scripts.py` 坑位笔记同步更新（`docs/cli-verified-notes.md` §4.6）。
- **第二轮闭环复验 Workflow（3 个独立复核 agent 重跑原 18 组反例 + 新图引擎新边界扫描）**：
  - 确认 **17/18 原问题完全修复**，同时指出 #2 的一个变体（SMD 锚点直接找最近端点时未限层）与 5 个新边界：偏轴穿过孔盘环但未切分、小于 3mil 容差的铜重叠（共线重叠 2mil / T 支线差 1.5mil 到中心线）未连、相距 0.4mil 或距端 0.9mil 的紧密 T 型点被切分过滤、手动 `peer_net` 模式把伴生走线误报 `short_risk`。
  - 逐一修复（锚点 SMD 矩形层约束与最近端点层约束、线段中心线进入孔盘半径即投影切分、欧氏距离权重的缝合边处理 `<tol` 小重叠同时靠三角不等式杜绝丢长度、保留精确 tap 参数不抽稀移位、`inspector` 显式 `peer_net` 模式下将伴生线从目标短路/线宽判定中分离但仍传入长度核对）。
  - 全部场景固化为 `TestAdversarialRegression` **18 个回归测试方法**（`test_diff_length.py` 达 **44 项全过**），并用审查报告原始坐标直跑探针确认（跨层变体 `connected=False`、偏轴过孔 `main=100.0`、0.4mil 密集 tap `branch=60.0/disc=0/islands=0`）；随后离线 193 项与真机 L1、差分采集脚本全部复跑通过后才提交 PR。

### 5. 文档同步与仍未完成项
- `README.md`：T3 命令与 109 项预期、离线 193 / 合计 198 用例说明、差分等长核对用法与边界、第 4/5 张真机实拍图；演示视频章节保留录制当日（149 项）的历史时间轴不篡改，并在测试章节注明时点差异。
- `docs/目标验收表.md`：G4 增补差分等长核对真机实测证据与命令，G8/G9 更新实测数字与证据索引；保守加权完成度仍如实记为 **96%**（G8 细飞线直接点选限制不变，不虚加分数）。
- **未完成（如实保留给后续里程碑）**：
  - Issue #10 Phase 2：自动蛇形绕线（accordion）几何生成、落铜与撤销验证；差分阻抗按叠层介质/Er 反推；嘉立创原生差分 DRC 联动。
  - Issue #4（事件驱动边画自动纠偏开关）、#5（离线网表与 `sch_Netlist.getNetlist` 逐脚互证）、#6 扩充到 ≥8 样例与更多厂商、#7 社区复现任务卡与发布草稿、#8 `scripts/verify_acceptance.py` 立项目标自动核验脚本，按 ROADMAP 继续逐日推进。

## 2027-01-02 晚间（用户指定新需求驱动开发，真实时间记录）

### 1. Issue #10 状态核对
- Issue #10（USB 差分等长 Phase 1）已由今日上午定时任务通过 PR #11（merge commit `4a82622`）合并关闭，`main` CI 绿；晚间本地复跑全量离线 193 项测试全过。用户随后追加要求：实现更多相关检查——点名「扇出布线」，并要求多想相关类似 Issue 一起处理与提出。

### 2. 新建 Issue #13（扇出检查）与 #14（差分间距/换层对称）并实现 Issue #13
- 公开新建 [Issue #13](https://github.com/14790897/trace-coach/issues/13)（细间距器件扇出识别与扇出质量检查）与 [Issue #14](https://github.com/14790897/trace-coach/issues/14)（差分对内耦合间距偏差与换层/伴地回流对称检查），均挂 M3 里程碑；串行逐个实现，避免分支冲突。
- 新增 `src/tracecoach/pcb/fanout.py`（纯标准库）：封装名或 pitch（≥8 脚且 ≤32mil）识别细间距器件；SMD 焊盘仅与同层 tracks 直接接触（PTH 可跨层），BGA 盘中孔与盘边过孔识别为过孔扇出；扇出局部铜图在「焊盘中心投影点」切分接触线段后做 Dijkstra（避免起点两端直连短接铜线长度），过孔桥接在所有铜线节点入齐后建立；区分 `unfanned` / `stub_long` / `neck_thin` / `ok` / `power_plane_only`；差分 P/N 对称扇出对比（一侧未扇、`stub` 差超容差、过孔数不对称 → `diff_fanout_asymmetry`）。
- 接入：`inspect_tracks(..., include_fanout=False)` 可选参数（默认 False 保证既有输出 100% 不变）；CLI 新增 `python src/tracecoach/cli.py fanout --project ... [--refdes U1]`；`CoachApp.fanout_report` 与 `/api/fanout`（GET/POST 与 `/api/action` `fanout`）；非铜层叠加沿用通用 warning 标注。
- 新增 `tests/test_fanout.py` **16 项测试**全过，并入 `run_cases.py` T3（T3 109 → **125 项**），全量离线测试 193 → **209 项全过**（已通过 PR #15 合并为 `03e6aba`，Issue #13 自动关闭；GitHub CI 3.10/3.12 全绿）。

### 3. 实现 Issue #14（差分间距与换层/伴地回流对称检查）
- 新增 `src/tracecoach/pcb/diff_symmetry.py`（纯标准库）：复用 `diff_length.find_diff_pair` 与 `inspector` 的网名归属纪律（增量段无 `net` 只算本侧、伴生只接收显式伴生网名段）：
  - `diff_spacing_mismatch`：同层、方向夹角 ≤12°、投影重叠 ≥40mil 且长度 ≥20mil 的平行段计算铜皮边到边间距，焊盘/起终点 35mil 豁免扇出段，累计平行重叠 ≥60mil 才评判，给出间距加权均值、目标值、偏差；
  - `diff_via_asymmetry`：两侧均已布线时 P/N 过孔数不等或信号层集合不同报警；单侧未布给 `in_progress` info；
  - `diff_missing_return_via`：信号换层过孔距最近 GND 过孔 >80mil（可配）报缺伴地提示；无 GND 过孔时在文案注明「全板无 GND 过孔可对照/铺铜未建模」。
- 接入：`inspect_tracks(..., include_diff_geometry=False)` 默认关闭保底层兼容；`CoachApp.inspect_current` 开启 `include_diff_geometry=True`（非差分目标自动跳过，对现有 3V3/GND 测试零影响）；CLI 新增 `diff-check`；`CoachApp.diff_geometry_report` 与 `/api/diff-geometry`（GET/POST 及 `/api/action` `diff_geometry` / `diff-geometry`）。
- 新增 `tests/test_diff_symmetry.py` **16 项测试**全过；T3 由 125 → **141 项**，全量离线 209 → **225 项全过**（含 L1 共 **230 个测试用例**）。

