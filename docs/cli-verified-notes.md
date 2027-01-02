# 嘉立创EDA专业版 CLI（4.1.148）实测笔记与坑位规避

本文记录在嘉立创EDA专业版 **4.1.148.7025a4ca** 桌面客户端上通过 `lceda-pro` CLI 实际编写与运行 TraceCoach 时**逐条实测验证**的行为与规避方法。其中不少细节与直觉或旧版教程不同，供社区参考。

> 统一参赛话题：`#嘉立创EDA AI生态热身赛`

## 1. CLI 调用与 `invoke` 传参

1. **`--code-file` 不要用 `.js` 后缀文件传 async 代码体**：
   - 实测 `--code-file xxx.js` 会走 Electron 模块加载分支，导致报 `SyntaxError: Cannot use import statement outside a module`（即使源码里没有 import），且耗时高达 ~1.3s。
   - **推荐做法**：`invoke --session <id> --code-file -` 通过 **stdin 管道**传入源码（async 函数体，支持顶层 `await` 与 `return`），实测最快 ~38ms 返回。代码较长时不受 Windows 32KB 命令行长度限制。
2. **PowerShell 捕获 stdout**：文档提示 PowerShell 直接 `& lceda-pro` 可能拿不到 stdout；在 Python 中用 `subprocess.run(..., capture_output=True, text=True, encoding="utf-8")` 稳定获取。stdout 可能带前导换行，解析 JSON 时从第一个 `{` 截取（建议用 `json.JSONDecoder().raw_decode` 防止尾部附带文本时报 `Extra data`）。
3. **`invoke` 沙箱与全局状态**：
   - 沙箱中**没有 `window` / `document`**，但**有 `fetch`**（可以直接向本地 `127.0.0.1` 服务 POST 事件）和 **`FileReader`**（可把截图 `Blob` 转成 base64 字符串返回）。
   - **`globalThis` 在同一 session 多次 `invoke` 之间持久存在**：可用来缓存 `tabId` 和记录临时叠加图元 ID，方便下一次调用精确清理自己的图元。
4. **`--args` 传参**：传 JSON 对象，脚本内通过 `__CLI__.args` 读取。顶层 `ok: true` 只代表代码跑完，业务失败建议在脚本内返回 `{ __tracecoach_error: "..." }` 并在宿主侧转成异常处理。

## 2. 工程与文档就绪时序（最容易踩的坑）

1. **`dmt_Project.getReadyState() === 'ready'` 时，`dmt_Pcb.getAllPcbsInfo()` 仍可能返回空数组 `[]`**：
   - 实测同一轮询里先得到 `{'g': 'ready', 'n': 0}`，下一次轮询才变成 `{'g': 'ready', 'n': 1}`（尤其是 294 器件的复杂板）。
   - **规避**：必须同时轮询到工程 `ready` 且目标文档列表非空；推荐由宿主 Python 拆成小步 `invoke` 轮询（每次超时 15s，外层给足预算），不要把 60 次×3s 超时的循环塞进一条 `invoke` 里（会导致外层 `REQUEST_TIMEOUT`）。
2. **PCB 文档未 `openDocument` 并激活前调 `pcb_Document.getRatlines()` 会抛错**：
   - 报错原文：`Error: 指定的主题消息在对应的画布内没有相关订阅`。必须先 `openDocument(pcb.uuid)` 后轮询 `getDocumentReadyState(tabId) === 'ready'`（返回字符串），再 `activateDocument(tabId)`。
3. **写后读一致性延迟（read-after-write lag）**：
   - `sch_SourcePrimitive*` 系列 Source 写入接口官方备注明确要求先 `sch_Document.waitForAllDocsConsistent()`（读画布计算类结果前）和 `sch_SourceDocument.waitForPersistReady()`（读磁盘前）。
   - 实测 PCB 图元的删除/撤销也有异步刷新延迟（固定 `sleep(300)` 经常读到旧列表）。**规避：轮询等待预期集合/数量变化出现，带超时上限，不要固定只睡一次就断言。**

## 3. 画布显示、图层与缩放（截图与叠加必读）

1. **`setLayerVisible(layer, setOtherLayerInvisible)` 的第二参数是「是否把其它层设为不可见」**：
   - 如果调用 `setLayerVisible(3, true)` 想「让 3 层可见」，结果会**把铜皮 1/2 层全部隐藏**！
   - **正确做法**：`await eda.pcb_Layer.setLayerVisible([1, 2, 3, ...])` 或第二参显式传 `false`，需要显示多层时传数组一次设置。
2. **`getAllLayers()` 返回的 `layerStatus` 枚举：`1` = 显示（SHOW），`2` = 隐藏**。不要把它误解成「当前激活层」。
3. **非铜层叠加绘制在铜皮上方显示的条件**：
   - 实测在激活层为顶层铜（layer 1）且各层 `layerStatus=1`（显示）时，在 **丝印层 layer 3（`TOP_SILKSCREEN`）** 用 `pcb_PrimitivePolyline.create` 与 `pcb_PrimitiveString.create` 画折线和文字，文字清晰正向可读（`mirror=false`），压在所有铜皮上方；
   - 在文档层（layer 13）绘制会被顶层大面积实心铺铜盖住（层绘制顺序在铺铜下面）；把非铜层设成激活层时画布渲染背景会切到非铜视图导致铜皮变黑。因此推荐**画在层 3，画完把激活层切回 `selectLayer(1)`**。
4. **`pcb_Document.navigateToRegion(l, r, t, b)` 不缩放，会画交叉探针指示框**：
   - 官方备注原文：「本接口不进行缩放操作，但会生成指示定位中心及表示区域范围的矩形框」。调用后画布留下十字线和矩形框，且不会按你的区域放大。
   - **`dmt_EditorControl.zoomToRegion` 在本机 headless 下实测返回 `true` 但截图前后尺寸未变**。
   - **真正可靠的缩放 API 是 `eda.dmt_EditorControl.zoomTo(x, y, scaleRatio, tabId)`**：
     - `x, y` 参数单位为 **mil**；
     - 返回值 `IDMT_ViewportBounds` 的 `left/right/top/bottom` 单位是 **10 mil**（0.01 inch）；
     - `scaleRatio` 为百分比（越大越放大，100 基准）。
     - **闭环缩放公式**（实测可精确框住任意宽度区域）：
       1. `b0 = await zoomTo(cx, cy, 100, tabId)`；
       2. `w0Mil = Math.abs(b0.right - b0.left) * 10`；
       3. `scale = 100 * (w0Mil / targetWidthMil)`；
       4. `await zoomTo(cx, cy, scale, tabId)`。
5. **`getCurrentRenderedAreaImage(tabId)` 截图要点**：
   - 必须传真实激活且已渲染的 PCB `tabId`；在窗口最小化/画布布局尺寸为 0 时，或只传 `undefined` 而焦点不在 PCB 页时，会返回 **1×1 像素 PNG**（~89 字节）。
   - **有图元被选中时会进入选中隔离渲染（背景变黑只画选中项）**：截图前应暂存选中 ID → `clearSelected()` → 等 ~600ms → 截图 → 再恢复选中。
6. **丝印层 3 叠加文字颜色与画布可读性（2027-01-02 差分标注实测补充）**：
   - 层 3（`TOP_SILKSCREEN`）上的 `pcb_PrimitivePolyline` / `pcb_PrimitiveString` 均按当前丝印颜色渲染（本机默认主题为**黄色/金色**），不会因为业务含义是 error 就自动变红；需要醒目标记时用几何形状（X 交叉、圆环）+ 简短 ASCII 标签组合表达。
   - 不要用较粗的层 3 折线直接叠在铜走线上：层绘制顺序在铜皮之上，会**把下面的红色铜走线完全盖住**，评审截图里就看不到真实铜线形状了。
   - 文字标签放在走线外侧干净空白区（例如走线 `min_y` 下方约 110mil 起、行距 ≥105mil），既避开 `_finalize` 折线避让重推，也避开周围器件丝印；逐段 `width_ok` 小圆环和 `OK` 文字在密集段上会堆成一团，给出汇总结论后应省略重复逐项 OK 标注。

## 4. 图元 ID、走线合并与撤销（落铜安全必读）

1. **离线 `.epcb2` 中 `PAD_NET` 第 4 个元素不是板级唯一焊盘 ID**：
   - `PAD_NET` 的 outer id 形如 `["PAD_NET","<compId>","<padNum>","e8"]`，其中第 4 项是**封装模板内部的 PAD 节点 ID**（不同器件的同封装焊盘会共享 `'e8'`）。
   - 离线解析若把它当唯一 `primitive_id`，会导致不同器件焊盘撞 ID（例如把去耦电容误判成起点电容而跳过）。离线场景应使用 `compId + padNum` 组合生成唯一 ID。
2. **`pcb_PrimitiveLine.create()` 返回的 `primitiveId` 可能是临时的**：
   - 创建互相共线/相接的走线时，EasyEDA 会自动合并线段并赋予**新的图元 ID**（实测 `create` 返回 3 个 ID，板上只留下 2 个合并后的新 ID，其中一个是全新的 `primitiveId`）。
3. **批量 `pcb_PrimitiveLine.delete(ids)` 如果混入不存在的 ID，会静默整批不删**：
   - 实测 `delete([真实存在的新ID, 已被合并消失的幽灵ID])` 返回 `true`，但**真实走线也没被删掉**！
   - **只传当前在画布上确认存在的 ID 列表**（可先读当前 ID 集合求差集再传）。
4. **`undoLastCommandGroup()` 不能可靠撤销 API 直接创建的走线**：
   - 官方文档也要求命令组按 `beginCommandGroup()` 返回的 `groupId` 调 `commitCommandGroup(groupId)` 关闭；漏传 `groupId` 会留下未关闭的命令组并卡住后续撤销调用。
   - 实测对命令组内通过 API `create` 的共线走线（合并后 ID 变化）调用 `undoLastCommandGroup()` 有时返回 `undone:true` 但走线并未减少。
   - **可靠幂等撤销方案**：在 `apply_plan` 落铜前记录画布已有走线 ID 集合 `S0`，撤销时计算**当前走线 ID 集合与 `S0` 的差集**，只把这些差集 ID 传给 `delete`，并轮询直到当前集合 ⊆ `S0`（永不触碰 `S0` 中原有的用户走线，重复按撤销幂等）。
5. **落铜最小线段长度过滤**：自动路径里两点相距 <1mil 的碎线段在 `create` 时容易被吞并或合并，落铜前应过滤长度 <1mil 的微段。
6. **叠加清除结果不要硬编码 `remainingTracked: 0`（2027-01-02 对抗审查后整改）**：
   - 只删除 `__tcOverlay` 数组并把 `remainingTracked` 写死为 `0`，并不代表画布上的图元真的删掉了（若删除接口抛异常被吞掉、或混入幽灵 ID 导致批量 `delete` 静默失败，叠加就会残留在画布上却谎报已清净）。
   - 本仓库 `clearTrackedOverlayIds` 已改为：重查 `pcb_PrimitivePolyline.getAll()` / `pcb_PrimitiveString.getAll()` 真实 ID 集合 → **只对当前确认存在的跟踪 ID** 做批量删除 → 轮询等待重查结果 → 对仍残留的 ID 逐个单删 → 最终以真实重查计算 `remainingTracked`，删不掉的 ID 继续保留在 `__tcOverlay` 供下次重试。

## 5. 资源与多会话安全纪律

- **严禁并行大量创建 Electron 会话**：每个会话/窗口都会占用数百 MB 到 1GB+ 内存。在 32GB 内存机器上同时跑 4 路自动化测试各开多个会话，内存占用会飙升到 85% 以上，导致编辑器渲染进程异常退出、桥接响应变慢。
- **建议**：涉及真实客户端的集成测试**串行执行（一次一个会话）**；只打开自己的会话并在 `finally` 中关闭；只有 `origin='cli'` 且自己创建的会话才允许关闭，`origin='user'` 的用户窗口永远不动。
- 会话全量列表 `session list` 会汇总客户端启动以来的全部历史 closed 记录（上百条时可达 16KB 以上），频繁调用较慢；关闭自己刚创建的会话时直接按已知的 `sessionId` 执行 `session close --session <id> --destroy true` 即可（在不包含非本实例 ID 的前提下）。

## 6. 扩展沙箱事件推送：fetch 被禁用、SYS_ClientUrl 丢 body（2027-01-01 晚间真机实测）

- **`fetch()` 在扩展沙箱中被嘉立创禁用**：在回调中调用原生 `fetch` 会抛错 `Error: [ERROR][pro-api] 扩展内 fetch() 方法已被禁用！请使用 API SYS_ClientUrl 类内的方法替代。`。若 Promise 链里写 `.catch(() => {})` 静默吞掉异常，会出现「监听器注册成功（`isEventListenerAlreadyExist=true`），但本地 HTTP 服务一条事件都收不到」的假在线现象。
- **`eda.sys_ClientUrl.request(url, method, data, options)` 在 4.1.148 实测会丢弃请求体**：无论 `data` 传 JSON 字符串、普通 `a=1&b=2` 还是 `FormData`，回显服务端收到的都是 `Content-Length: 0`（`Content-Type` 头能正常带上）；在 `options` 里塞 `body` 同样无效。
- **可用通道**：改用官方允许的 `await eda.sys_ClientUrl.request('http://127.0.0.1:<port>/api/eda-event?payload=' + encodeURIComponent(JSON.stringify(obj)), 'GET')`——URL 查询参数完整送达；本仓库服务端 `/api/eda-event` 同时支持 `POST` body 与 `GET ?payload=<urlencoded json>` 两种解析方式。
- **事件推送与轮询配合**：推送回调里用闭包内的 `spec.type`（`'selected'` / `'clearSelected'`）作为 `event_type`（不依赖回调首参枚举值），并附带实时读取的 `getAllSelectedPrimitives_PrimitiveId()`。`CoachApp` 在 `event_push_enabled=True` 时只在收到选中类事件后才调用 `es.selection()` 读取画布，避免每 4 秒空跑 CLI `invoke` 抢占 `app._lock` 导致 UI 按钮卡顿；`start_event_push` 检查返回 `count > 0`，注册失败如实把 `event_push_enabled` 置为 False 回退轮询。
- 画布鼠标点选对象规律：细飞线中点常被器件本体遮挡或点空（鼠标命中容易选中 `Component`），**焊盘、铜走线**更容易稳定点中；对单焊盘/器件选中，`Coach` 会自动解析同网络待连飞线对端给出完整指导。
