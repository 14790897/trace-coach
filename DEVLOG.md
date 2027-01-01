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
