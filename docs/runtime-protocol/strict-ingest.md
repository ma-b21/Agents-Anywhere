# OpenCode 可选严格 ingest 回执

此通道只补充 Connector 的 ACK 边界；不修改 Server wire 格式、不改旧 Codex/Claude/Dsh 队列、不表示 OpenCode 已完成同步。

## 请求和回执

`RuntimeHostClient.publish_runtime_notifications_strict` 经实例绑定 Host 调用独立 HTTP 客户端，发送到现有 `POST /api/v2/connector/ingest`。只允许 OpenCode 的 meta、source、state、turnEnded、inventory begin/complete 和 timeline sync/itemUpsert，不允许 notice 或任意 RPC。

请求在第一次 await 前冻结，不合并相同条目、不重排、不使用 fallback 队列。上限100条、整个JSON请求512KiB、嵌套深度128；超大历史必须由同步器分块或明确降级，不能放宽传输上限。

Server 现有回执由 `accepted` 数量与 `rejected` 数组组成。只有下列条件全部成立才返回逐单位 `IngestUnitReceipt`：

- accepted 为非布尔整数且在0到请求总数内。
- rejected 数量恰为请求总数减accepted。
- 每个拒绝 index 为有效且不重复的非布尔整数。
- 每个拒绝 method 与该请求 index 的实际 method 完全一致，code 为有界机器码。
- HTTP响应或自定义Host回调的JSON满足512KiB/深度128/有限数值/有效UTF-8约束；HTTP重复键和非法JSON被拒绝。

先验证整份回执，再按原始请求顺序返回结果；合法部分拒绝不是整批异常，调用方仅可推进accepted单位。响应缺失、格式错误或绑定歧义时不返回任何可推进单位。服务端错误message/errorType不进入逐单位回执，也不写日志。

## 恢复和隔离

网络错误、超时、5xx、限流、取消、坏200均不自动重放。401调用既有共享认证器刷新一次、最多重试原始冻结请求一次；永久鉴权失败仍抛认证错误，鉴权/传输/响应关闭异常不带原始敏感异常链。禁止重定向，错误响应体不读取；200在读取前拒绝非identity压缩，避免先解压大块再检查预算。

共享HTTP池不由此通道关闭；响应读取和关闭由至多一个强引用shield任务托管。取消调用者立即失去ACK，已发出的这一次请求仍在既有HTTP超时与字节预算内完成/清理，不因取消再发第二次请求或刷新；下一调用先join旧任务，不能积累取消后的无限后台请求。独占临时池另由托管任务在响应结束后关闭。Backend退出先停止strict准入并join响应/清理任务，再关闭共享池。关闭异常被观察且不记录原文。

实例Host强制runtimeId，底层Host再次验证自定义回调回执，不能把普通await None当成功。该通道的锁与旧fallback队列独立；不改变旧队列FIFO、coalescing或失败重试。

同步器仍必须把每个receipt绑定到本次source generation/calibration、意图ID和对应checkpoint，再检查来源fence。这里的ACK只说明Server已按现有通知路径处理/受理对应通知，不证明所有通知都已数据库提交（timeline.itemUpsert可能先进入有界写缓冲）、原生分页完整、库存扫描完成、UI已收到或notice lease已建立。重连/显式恢复须重新校准，不依赖旧ACK保证Server临时状态永久存在。严格回执本身不发送或完成库存，也不推进任何本地checkpoint。

notice仍使用独立可靠lease交付通道。权威notice snapshot和OpenCode只读投影由后续P2c单元完成。
