# TraceCoach · 画布布线私教

> 画 PCB 时，选中一根连线或一个引脚，Agent 就在你的嘉立创EDA 画布上告诉你这根线该怎么连，并看着你画、画错当场指出来。

#嘉立创EDA AI生态热身赛

- 参赛赛道：**AI Agent 赛道**（作品形式：独立 Agent —— 本地交互窗口 + 嘉立创EDA 原生画布实时指导）
- 参赛仓库：赛事期间新立项创建的公开 GitHub 仓库，按里程碑持续提交真实代码与开发日志（见 [DEVLOG.md](DEVLOG.md)）
- 开源许可：MIT License

> 当前状态：项目立项与核心引擎开发进行中，持续提交记录见 Git 历史与 [DEVLOG.md](DEVLOG.md)。完整安装步骤、运行命令、测试案例预期结果与目标验收表将随里程碑同步更新并附实测证据。

## 它解决什么问题

很多工程师和新手用嘉立创EDA 画完原理图后，面对满屏 PCB 飞线不知道「这根线该怎么连」：

- 电源线看着连通了，但绕开了去耦电容、线宽太细，或者从开关电源 SW 高频节点旁穿过；
- 不知道电流应该「先经过去耦电容，再进芯片电源脚」这样的先后次序；
- 只有 ERC/DRC 通过 ≠ 电气与 Layout 合理：Type-C CC 少一颗下拉、I²C 上拉挂错电压轨，DRC 都不会拦你。

现有方案要么是「AI 自己画、人旁边看」，要么是「布完线后出一张离线报告」。**TraceCoach 反过来：人动手画，AI 在嘉立创原生 PCB 画布上实时教你怎么连、画错当场纠偏。**

## 核心体验

1. **选中即触发**：在嘉立创EDA 的 PCB 画布上点选一根飞线（ratsnest）、一个引脚焊盘或一段已画走线。
2. **屏幕上直接给指导**：
   - 原生画布叠加推荐路径走廊与箭头、起点/途经/终点定位圈、①②③ 先后顺序（如先去 C4 去耦电容、再到 U1 电源脚）、建议线宽（按负载电流实时计算）和禁走区域框；
   - 叠加图形画在非铜层（丝印/文档层临时图元），实测 **不修改 PCB 网表、不进生产 Gerber**，一键或取消选中即清除干净；
   - 旁边交互窗口同步用大白话解释**为什么这样连**（来自 `.eprj3` 原理图拓扑：去耦归属、电源轨电压、上拉电阻位置、CC 下拉等），并提供调参滑块（负载电流）与操作按钮。
3. **边画边纠偏**：你每画下一段走线，Agent 检查这段线的线宽/载流、是否绕过去耦电容直连、是否闯入禁走区、有无短路风险，并在画布上给出「OK」或问题标记与修正路径。支持「帮我落这一段铜」与「撤销」。
4. **LLM 不碰坐标**：大模型只负责电路策略建议与自然语言讲解（严格 JSON + 白名单校验 + 安全告警保底），精确路径坐标、避障、线宽由确定性几何引擎计算。无网络或未配 Key 时自动使用本地规则引擎，功能完整可用。
5. **多模型厂商实测**：同一版本、同一组任务卡横向实测多家模型厂商，记录模型名称与版本、样例、预期结果和运行命令。

## 实质接入嘉立创EDA

| 接入面 | 具体方式 |
| --- | --- |
| 嘉立创EDA CLI（`lceda-pro`） | `doctor` 环境探测、`open` 打开工程会话（支持 headless 与可见窗口）、`session list/close` 安全管理自有会话、`invoke` 调用官方扩展 API、`format validate` 格式校验 |
| 编辑器扩展 API（经 CLI invoke） | `PCB_Document.getRatlines` 读真实飞线、`pcb_SelectControl` 选中与高亮、`PCB_Event` 选中/图元事件、`PCB_PrimitivePolyline`/`PCB_PrimitiveString` 非铜层叠加、`beginCommandGroup`/`undoLastCommandGroup` 落铜与撤销、`pcb_Drc.checkDetailed` DRC 复核、`getCurrentRenderedAreaImage` 画布截图 |
| `.eprj3` 工程文件 | 直接读取 `.eprj3` JSON 索引 + `.esch2` / `.epcb2` V3 日志记录流（含 ticket 最终一致性重放与 `""` 墓碑剔除），离线提取原理图网表、器件参数/立创编号、去耦拓扑与 PCB 几何，离线也能跑测试 |

## 目录结构（模块化设计）

- `src/tracecoach/model.py` — 共享数据契约（纯标准库 dataclass）
- `src/tracecoach/eprj3/` — `.eprj3` / `.esch2` / `.epcb2` 解析与电路拓扑分析
- `src/tracecoach/pcb/` — 载流线宽估算、几何避障路径规划、手画走线检查器
- `src/tracecoach/guidance/` — 策略校验护栏、本地规则库、LLM+确定性几何主编排器
- `src/tracecoach/eda/` — `lceda-pro` CLI 客户端、画布叠加/选中/落铜/撤销桥接
- `src/tracecoach/llm/` — 多厂商模型适配器（OpenAI 兼容 / Anthropic / Codex CLI）
- `src/tracecoach/ui/` — 本地交互窗口（零构建依赖）
- `examples/fixtures/` — 原创设计并由嘉立创EDA 客户端生成的 `.eprj3` 测试工程
- `tests/` — 可运行测试案例
- `docs/` — 目标验收表、架构说明、模型兼容性实测记录
