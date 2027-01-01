# 开发日志（DEVLOG）

本文件按真实日期记录 TraceCoach 的开发过程、实测结果与下一步计划。所有记录对应真实 Git commit / PR，不伪造时间、不突击一次性上传。

> 赛事统一话题：`#嘉立创EDA AI生态热身赛`

## 2027-01-01（Day 1：立项调研、核心可行性验证与工程骨架）

### 完成事项
- 核对官方比赛规则（官网 `https://oshwhub.com/activities/ai-hardware-tool-ecosystem` 与官方公众号原文）：
  - 报名与提交窗口精确截止为北京时间 **2027-02-12 00:00**（接口字段 `2027-02-11T16:00:00Z`）；
  - 作品须赛事期间新立项，GitHub 公开仓库，中文 README、目标验收表、≥3 个可运行测试案例、演示视频；
  - README 与演示视频简介均须完整保留话题 `#嘉立创EDA AI生态热身赛`；
  - AI 评审逐项对照立项目标与运行证据，核心目标达成且加权完成度 ≥80%；
  - 报名立项需人工审核，审核通过后才开放作品提交（`work_submittable`）。
- 竞品与官方工具调研：
  - 官方已有只读审查 skill（明确禁止修改工程）；许愿式从零画板与通用 ECO 赛道拥挤；
  - 第三方公开汇总 652 个项目中，「画 PCB 时人选中连线 → 在原生画布上实时指导怎么连 → 边画边纠偏」定位与现有教学/审查项目有清晰差异。
- 在本机嘉立创EDA专业版 **4.1.148** 沙箱会话（headless，使用临时目录副本，不碰用户原工程）实测验证：
  - `open --path ... --headless true`、`invoke --code-file -`（stdin 传 JS，~38ms 往返）、`getRatlines` 返回飞线起止焊盘 ID 与坐标；
  - `EPCB_MouseEventType.SELECTED` / `CLEAR_SELECTED` 原生选中事件、`pcb_Event` 图元事件、`fetch` 回调本地服务、`globalThis` 跨调用持久化可用；
  - 非铜丝印层（layer 3）在激活层为顶层铜（layer 1）时可清晰叠加粗折线、圆环和中文标签在红色铺铜上方，叠加前后与清理后 `pcb_Net.getNetlist()` **完全一致**，删除后残留为 **0**。
- 初始化 Python 项目骨架、共享数据模型 `src/tracecoach/model.py`、MIT License、GitHub Actions CI 配置。

### 进行中
- 并行开发四大核心模块：`.eprj3` 离线解析与拓扑分析、几何路径与载流指导/手画检查器、嘉立创 CLI 画布桥接、原创 `.eprj3` 测试工程生成与多模型 LLM 适配器。
