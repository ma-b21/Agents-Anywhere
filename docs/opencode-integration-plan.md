# OpenCode 2.x 接入 Agents Anywhere：开发与验收计划（2.2.5协议基线）

当前状态（2026-12-24）　P0–P4 和三端核心功能已完成。P8 的隔离联调和 Windows x64 测试包见第 13.89 节。来源确认后，Connector 默认允许兼容客户端读写，原生导入的会话仍须手动接管。需要让整个实例只读时设置 `AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES=0`。下文各阶段记录中的写入开关要求仅适用于当时版本。Android APK 已签名，真机安装升级仍待验收。自托管试用步骤见[升级与回滚](upgrading.md#给现有部署启用-opencode)。

历史基线（2026-11-11，P2提交时）：P0a、P1及P2只读同步的代码与离线验收已完成，最终收口记录见13.63。P2已接通REST/SSE、库存/历史/后台状态、漏事件补偿、严格Server回执、临时流式预览与三端生命周期；当时Provider不自动创建/启动/附着实例、写能力为空。当前P3已加入按需启动和受门禁控制的写实现，不应再以这段历史状态判断当前代码。该阶段未做原生联调。后续结果见第 13.67 节起。

保留 Python Connector、Server RPC、同机 REST/SSE 及现有原生配置共享策略。本轮按用户同意的修订顺序推进，测试环境只用独立目录、本机端口和本地模拟模型。主力服务、真实账号/模型费用、推送和部署不在本轮范围。

调研日期：2026-11-10。目标读者：实施者、代码审阅者和使用自托管服务的维护者。

本地基线：94a86b2efd004159b7e3d9bf5e333a04db223b8a。后续实施开始时重新记录 HEAD 与工作区差异。

本轮P2收口基线：3f24cd4c。保留工作区中无关的Markdown本地路径、文件面板与.gitignore改动，不纳入P2提交。

## 1. 结论与实施原则

核心开发在 Connector，但不是增加一个模型下拉选项就能完成。需要新增 OpenCode Provider、REST/SSE 客户端、原生会话同步和操作适配；Server 保留统一中转/持久化职责；Android、Windows、Web 补齐 Agent 选择与有类型问答表单。

首版已确认采用“优先复用同机兼容OpenCode后台服务，没有可用服务时受控启动本地CLI，最后以AA随包CLI兜底”，每个Connector一个OpenCode来源，不引入第二套远控服务器。无需安装或打开TUI窗口；桌面版内置CLI可作为候选。共享原生配置与会话存储，实时执行则必须连接同一个后台进程；不能靠共用数据库承诺跨进程实时控制。2.2.5为协议验证基线而非唯一允许版本，兼容范围见5.2。Codex仍保留现有默认推荐、SDK/二进制、登录、工作目录、会话身份与交互语义。

本文区分三种信息：

- **现状已核对**：来自当前工作树和固定版本官方源码。
- **工程设计**：围绕已确认D1–D3制定的技术方案，仍须按阶段验证；用户确认产品边界不等于证明接口、兼容性或运行行为已成立。
- **P0 待探针验证**：源码不足以证明运行行为，必须用隔离测试确认；不把假设写成支持承诺。

每阶段完成实现、测试、独立审阅与修正后，更新计划并本地提交。本轮仅授权在隔离环境使用本机 CLI、回环服务和本地模型替身。没有操作主力服务、调用付费模型、安装或发布软件。

## 2. 首版范围与不做的事

### 2.1 已确认的首版日用闭环

1. 在现有 Connector 上发现、配置并连接本机 OpenCode 服务；与 Codex 并存。
2. 列出并查看原生会话、历史和工作目录；同步连接到所选服务的原生 TUI 会话及操作。其他独立进程的边界见第5.3节。
3. 从 AA 创建会话、发送、原生 steer、停止；断线和执行失败后能恢复继续使用。
4. 动态模型/variant 选择、原生 Agent 选择（包括实际提供的 build/plan）；新会话第一条消息就使用所选 Agent。
5. 实时文本、思考、工具调用和执行终态；后台会话的侧栏状态同步，不依赖点开或切换会话。
6. 权限审批、问答选择菜单和通用有类型表单；与现有 Codex inputRequest v1 共存。
7. 经验证可用的文件/图片附件及少量原生命令；明确“不支持”和错误，不把命令伪装成普通 prompt。
8. Android、Windows、Web 共用同一服务端语义，并各自通过交互验收。

第2.1节是已确认的**首个稳定版整体验收范围**。P2只读等属于内部开发里程碑，不等于已交付完整OpenCode支持；稳定版需P8通过。P0冻结附件MIME、原生命令及表单支持清单，至少覆盖图片/普通文本文件、compact与一个原生自定义命令（测试项目配置提供）；external/global等明确回原生处理。若2.2.5无法满足其中一项，先向用户说明并修订范围，不能把“经验证可用”解释成整项可以缺席。

### 2.2 不纳入本期

- 不合并、不移植上游 OpenCode PR #379；参考其他开源实现的设计，不搬它们的服务器/relay。
- 不实现 Codex 原生 Plan/Goal 等既有能力清单；本计划新增的是 OpenCode 运行时，不能借此宣称补齐 Codex。
- 不承诺 OpenCode 原生 Goal：2.2.5 核心 REST 未发现通用 goal 端点；插件 RPC、定时自动续跑与原生 Goal 不等价。
- 不承诺“所有 / 命令”；先做动态可执行命令目录与明确支持的 compact，fork/revert、share 等有副作用能力另立范围。
- 不做完整 @文件/@skill 自动补全、原生终端接管、完整子代理控制台；保留数据结构扩展点，不把文字路径等同于结构化附件/skill。
- 不在线静默下载/升级OpenCode，不替换或停止外部服务；允许后续实现受控CLI启动及随安装包分发兜底CLI，不修改用户全局配置、模型密钥或默认权限策略。
- 不顺便重构全部历史状态、内存问题或 token 续期；只修新接入确实需要的通用缺口，并提供 Codex 回归证据。

## 3. 参考资料与版本依据

### 3.1 官方依据（固定到 2.2.5）

官方仓库 anomalyco/opencode，v2.2.5 对应提交 9bbb8ce18c80f099e0e448775f59d965ead40a21。

| 资料 | 用途与限制 |
| --- | --- |
| [新版 Client 文档](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/services/www/src/docs/content/build/client/index.mdx)、[Client README](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/client/README.md) | 网络客户端、后台服务、发现与 SSE 约定；本项目不需要进程内嵌 SDK |
| [OpenAPI](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/protocol/openapi.json)、[Session 路由](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/protocol/src/groups/session.ts) | /api 路由、分页、prompt/inbox、agent/model、interrupt 和命令的协议依据 |
| [Event 路由](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/protocol/src/groups/event.ts)、[事件清单](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/schema/src/event-manifest.ts)、[会话事件](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/schema/src/session-event.ts) | 执行/step、工具、inbox、表单、审批等事件的事实来源 |
| [Form 定义](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/schema/src/form.ts) | 字段类型、条件、required、原值/标签及有类型提交 |
| [Service 实现](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/client/src/promise/service.ts)、[Service 类型](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/client/src/service.ts)、[serve 实现](https://github.com/anomalyco/opencode/blob/9bbb8ce18c80f099e0e448775f59d965ead40a21/packages/cli/src/commands/handlers/serve.ts) | 只读发现、注册记录、认证、生命周期；不能照抄可能替换现有服务的 ensure() |

注意：该 tag 下 packages/web/src/content/docs/server.mdx 等旧文档仍描述 V1 /session、/global/health 等接口。实施以新版协议源码与真实 2.2.5 探针为准，不能按旧教程固定端口 4096 或混用 V1/V2 类型。

### 3.2 开源实现参考

| 项目及固定提交 | 借鉴内容 | 不能直接沿用的部分 |
| --- | --- | --- |
| [opencode-telegram-bot](https://github.com/grinev/opencode-telegram-bot/tree/ec6eb5c3c9fbe9c6e6a1d5ec967b8dda45d70d01)，自身版本 0.27.0 | src/opencode/v2/client.ts、events.ts、mappers.ts 及对应测试：发现、REST、事件投影、queue/steer、分页、失败清理 | Telegram 会话模型、插件 Goal、全套权限/连接策略；其 @opencode/client 为 ^2.0.16，不能仅凭依赖范围证明 2.2.5 兼容 |
| [OpenChamber](https://github.com/openchamber/openchamber/tree/9cd77a61dcdc0bea6276cdf3cea950c8f9c1be77)，自身版本 2.7.0 | OpenCode 服务连接、跨端状态和交互展示思路；packages/docs/content/docs/opencode-server.mdx 等文档 | 其 Client/Schema 已固定 2.2.6；不引入 private relay、自动续跑或独立产品架构，也不把 Android Canary 当稳定性证明 |

两者均为 MIT 项目。原则上自行实现薄适配层；若确实复制代码，先核对对应文件许可证并保留 attribution，不只是贴项目链接。

## 4. 当前项目现状与缺口

| 分层 | 已有能力 | 本次缺口 |
| --- | --- | --- |
| Connector Provider | providers.py 当前注册 Codex、Claude、Dsh；统一发现、配置、资源声明、runtimeId | 没有 OpenCode Provider/客户端/投影实现；已知 runtime 名称含 opencode 不代表已支持 |
| Runtime 协议 | AgentRuntime 的创建、发送、steer、停止、selections、commands、interaction；RuntimeHost 的 ACK 发布、KV、命名空间 | 现有 SelectionScope 仅 model/permission；没有独立 Agent catalog；需要新增可选能力 |
| 同步 | polling 扫描、events runtime 的 reconnect/resynchronize；完整 inventory 有扫描边界；部分同步消息支持ingest ACK | runtime_sync.py 对 events runtime 跳过常规扫描；notice.upsert目前走普通通知，不在RuntimeHost同步ACK白名单内；新运行时不能指望scanner或普通await兜底可靠投递 |
| 交互 | SessionNotice、审批动作、inputRequest v1 | v1 主要支持必填单/多选与自定义字符串，不涵盖可选/number/bool/条件字段/external |
| Server | runtimeId 路由、selections 字符串映射、capabilities、状态/通知投影、统一事件下发 | 新 Agent 目录与有类型表单需贯通；验证新字段不会被序列化白名单/缓存截断；管理统计部分仅枚举三种运行时 |
| 三端 | 有 OpenCode 名称/身份与通用 Runtime 设置、Composer、notice | 有身份不等于能工作；缺 Agent 控件、typed form、能力/版本提示与完整交互回归 |

当前已有未提交的 .gitignore、Windows Markdown 文件链接/文件面板与相关测试改动。本计划不覆盖这些文件；实施若遇同文件冲突，先比较差异，不回退、不整文件覆盖、不混入本次提交。

## 5. 推荐架构与配置边界

### 5.1 数据路径

~~~text
Android / Windows / Web
         │ 现有 AA HTTP/WebSocket、登录和附件通道
         ▼
自托管 AA Server（路由、持久化、权限、客户端状态投影）
         │ 现有 Connector RPC / ingest + ACK
         ▼
Connector / OpenCodeRuntime（Python，独立 Provider）
         │ 同机 HTTP REST + SSE，读取本地服务发现记录
         ▼
复用或按需启动的同机 OpenCode 2.x 服务及原生会话存储
         │ 用户自己配置的模型提供商 / 工具 / MCP
~~~

不新增 Node 桥接进程。Connector 已依赖 httpx，使用 Python 薄客户端适配 /api 接口与 SSE；不把官方进程内 @opencode/sdk 当网络 SDK。

AA 新代码只连接用户的 AA Server 和明确选择的本机 OpenCode 服务；模型、插件、MCP 自身的外发由 OpenCode 配置决定。本计划不能据此保证第三方工具绝不联网，也不引入新遥测或第三方 relay。

### 5.2 首版配置约束（产品边界已确认）

- 连接策略：优先复用已有服务，缺失时受控启动。2.2.6 原生隔离实测见 13.69、13.86 和 13.89。每个Connector首版最多一个OpenCode实例，独立runtimeId，不影响已有Codex实例。发现/静态配置校验不启动进程；只在用户启用/启动该runtime时进入按需启动。discovery默认auto，可显式attach；显式endpoint只attach。
- 自动发现：按 2.2.5 官方 Service.discover 的注册记录契约读取；确切路径、XDG/Windows 默认值在 P0 核对，不猜端口。
- 可选显式 endpoint：只接受同机回环 HTTP/HTTPS；跨机器通过部署另一个 AA Connector 实现。本期不允许任意远端 URL。
- 认证：发现记录可能含 password，Endpoint 支持可选 Basic auth；不能假定所有 V2 必须有密码或 username 固定。首选本机记录；手动配置用 passwordEnv 等本地环境变量引用，Server 不保存/回传明文密码。
- 公开配置仅存连接模式、非敏感 endpoint/用户名、环境变量名称和来源标识；日志/UI 不显示密码、Authorization、完整注册记录。
- 回环 HTTP 客户端禁用环境代理（trust_env=False），不跟随重定向到其他主机；限制 URL、响应体与错误体大小；发现文件按用户权限读取，不扫描其他用户密钥目录。
- 停止runtime仍只关闭其订阅/HTTP客户端/任务，不关闭用户服务/TUI。拟启动的原生服务是可供桌面版复用的共享后台，不将“由AA启动”当成可随runtime stop或Connector退出而杀掉它的许可；本期不新增关闭共享服务的UI。保留启动归属与连接世代证据，避免取消/重启时遗留无限重复子进程。服务更换pid/端口/密码后须重发现/attach并校准来源，不得静默重绑。
- 不盲调官方Service.ensure：它可能按版本差异替换已有服务。先发现并校验现有服务；活服务不兼容、认证失败或来源歧义时明确报错，不另起一个服务掩盖错误。仅确认服务不存在或注册记录确已失效时进入启动候选流程。
- CLI选择次序：若显式配置，则只启动该路径，错误时不自动回退。留空时依次检查 PATH、桌面安装附带 CLI、AA 随包 CLI，在已知版本下限内优先选择本地可用候选。仅执行本地候选，不临时联网安装。版本依据实际CLI自报和服务/api/info，桌面version文件只作候选线索，不使用可能属于Bun的PE版本代替OpenCode版本。不因版本字符串不同替换活服务，不用更旧兜底CLI打开已由更新版本使用的共享存储；不能确认安全时提示升级或选择本地CLI。
- 默认使用同一用户原生数据/配置位置（含已有XDG等设置），不为“打通会话”复制数据库或新建隔离产品目录；优先让桌面/TUI附着同一服务。AA测试单独隔离，不读取真实密钥。2.2.6 CLI 的注册和附着已隔离验证。未验证用户日用桌面应用是否自动附着。
- 版本策略：2.2.5为协议/fixture基线，运行时接受`>=2.2.5 <3.0.0`稳定版，允许可选v前缀及SemVer构建后缀，拒绝缺失/空白/预发布。不为2.2.6等逐patch设白名单；保留原始版本和认证、响应结构、注册匹配及来源连续性校验。major变化默认给明确不支持提示，确认协议后适配；同major实际破坏接口同样返回明确错误，不能声称已验证所有未来2.x。
- 随包CLI为可复现构建固定2.2.6官方发行归档、来源/SHA256/许可证，不改变运行时稳定2.x兼容策略。Windows x64 包已解包校验并使用其中的 CLI 与 Connector 实测。未签名或安装。
- 业务写入双重门禁：保留Server按请求的客户端特性检查；Connector还必须本地设置`AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES=1`，默认关闭，未开启时send/steer/interrupt不报告可用、全部runtime写入口拒绝。Server特性头不能绕过本地门禁。该开关仅供受控验收，不表示三端已完成适配或已获准日用。

### 5.3 身份与所有权

- source key不包含端口、pid、服务版本。P0a已查明注册id是每次启动的randomUUID，/api/info也没有持久数据库UUID；不得伪造dataRootFingerprint接口。采用规范化注册路径/显式逻辑source标识与Connector持久namespace，再用已绑定session锚点校准连续性。连接世代变化先隔离，只允许诊断和有界只读探测；连续性未确认前暂停所有来源ingest（meta/source/state/timeline/notice/完整库存ACK）、业务写与missing清理，不先把待确认后端导入旧namespace。锚点404不同于鉴权/超时失败；确认延续才恢复旧namespace，确认新来源先持久化新namespace再首次发布。细节见contracts/opencode/2.2.5/README.md；正常重启/换库实际行为仍由P0b验证。
- AA session ID 与原生 sessionID 一一绑定在 runtimeId/session namespace 下；同一 endpoint 的别名不能注册成两份互相写入的来源。利用 Provider resource_claims 拦截可识别的重复来源。
- 复用原生会话而不是复制历史或另开隔离数据目录；原生 session 创建/删除/归档/移动变化都走 source observation。
- 首次导入原生会话默认只读，具备现有会话/Connector授权的用户显式接管后才能从AA写入。Server沿用现有会话所有权校验，持久化接管事实并同步Connector；同账号三端共享，不另造每客户端一把锁。AA新建会话默认归创建用户接管，创建失败不得留下虚假接管状态。
- 取消接管只禁止后续AA写入，不自动停止执行、不取消已受理inbox、不影响TUI。停止须独立显式操作；若后续提供取消队列，也须独立确认，本期不因此新增队列管理UI。权限撤销后Connector也拒绝新写入，断线时不能只依赖前端缓存。
- 接管是平台侧约束，不是OpenCode对TUI的协议级排他锁。原生interrupt没有expectedExecutionID/CAS，检查后仍有竞态；AA本地锁只能串行化AA操作。检测到外部活动先冻结AA的steer/interrupt/选择变更并重新校准，要求用户重新确认控制；不因外部活动自动停止/覆盖。用户确认后主动停止会影响该共享原生会话当前执行，必须提示，不能承诺绝不停止TUI执行。
- /api/session/active仅说明所选OpenCode进程拥有的foreground drains。同一数据目录不等于同一执行事件源：首版实时控制只保证连接到所选服务的TUI；独立TUI进程共用存储的可见性在P0核验，未证实则只读导入/定期元数据校准，不承诺其active、实时流或停止。来源未知不得自动接管成可写。
- 新建会话成功而首条 prompt 失败时，保留原生绑定与失败状态供重试，不重新创建另一份会话。

## 6. API、事件与操作映射

以下AA方法名为当前接口；Agent目录是明确拟新增项。表内/api路由与结构来自固定源码，但真实2.2.5的超时、幂等、并发、字段及版本行为仍须P0探针；路由存在不代表已验证实现可用。

| AA 入口/事实 | OpenCode 2.2.5 对应 | 必须保留的语义 |
| --- | --- | --- |
| discovery / validate / start | 官方发现记录、GET /api/info、serve --service | discovery/validate只读；start优先连接，确认无服务后按5.2选择CLI受控启动；代码与离线测试见13.66，原生启动待验收 |
| list_sessions / inventory | GET /api/session，游标分页 | 全部页成功才报告完整库存；循环 cursor/截断/超时不能标全量 |
| snapshot / timeline | GET /api/session/{sessionID}/message，游标分页 | 稳定原生消息/part ID；分页历史不伪称完整快照 |
| create_and_start_session | POST /api/session，再 POST .../prompt | 创建时选 cwd、agent、model；先绑定，再投递；区分创建/投递失败 |
| start_turn | POST .../prompt，显式 delivery=queue | 返回 inbox admit 仅表示已接收，不等于已执行/已完成；运行中是否可普通排队按 UI 能力控制 |
| steer_turn | POST .../prompt，显式 delivery=steer | 真正 steer；不支持/失败时不静默改成停止重发或普通队列 |
| interrupt_session | POST .../interrupt | 默认 resume=false；响应 interrupted=false 需查真实状态，不能直接当成功停止 |
| get_session_state | GET /api/session/active + Session.Info的outcome/time.updated/busy/idle + inbox/pending | active限本进程；空不等于执行完成，旧idle不能压过新busy，断线不等于failed |
| update_session_selections | POST .../model、POST .../agent | 模型 providerID/id/variant 不丢失；Agent 不等于权限 |
| commands | 动态命令目录、POST .../command、独立 .../compact | 区分本地 UI 命令/原生自定义命令/有副作用命令；不任意转 prompt |
| respond_interaction | permission / form 的原生 reply/cancel | 按原生 ID 和 typed answer；已被其他端处理时返回“已处理”并刷新 |
| resynchronize | 新订阅 + inventory/active/history/inbox/pending reconcile | SSE 无 replay，不把 reconnect 当自动补全历史 |

### 6.1 执行与界面状态

| 原生信号 | AA 投影及注意点 |
| --- | --- |
| inbox.enqueued | 本地消息从“发送中”转为“已接收/待处理”，保留 inbox ID；通常 pending，不立即 idle |
| inbox.delivered | 合并原生用户消息与本地 pending，不在底部保留第二份；执行尚未开始时不凭空生成完成状态 |
| session.execution.started | running；其data只有sessionID，没有executionID；用durable顺序、native busy stamp和已持久化关联校准AA turn，无法证明归属时不虚构原生ID；当前/后台会话均推送 |
| step.started/streamed/ended/failed | 更新单步/工具条目，不能仅凭 step.ended 结束整个会话执行 |
| text/reasoning 与 tool 生命周期 | 增量更新稳定条目；工具输入、进度、成功、失败分别投影，未知工具降级展示脱敏通用卡片 |
| permission/form pending | waiting_approval 或现有可表达的等待输入状态，带 blocking notice；不把普通非阻塞通知变成禁发 |
| execution.succeeded | 结束该执行；重新核对 inbox/pending/active，决定 idle/pending/waiting，不能抹掉已排队下一条 |
| execution.failed | 明确 turn failed；清理 busy、streaming 和临时 pending，允许符合权限的下一条输入；不保留永久禁发 |
| execution.interrupted | 区分 user/shutdown/superseded/inactivity；停止终态与错误不同；superseded 后可能已有新执行，不能覆盖成 idle |
| SSE / AA 连接中断 | disconnected/reconnecting，保留最后已确认内容；标记状态未知、重新校准，不伪造 completed 或 failed |
| archive/delete/move/model/agent 变化 | 更新来源/目录/选择事实，并使对应 catalog 缓存失效；删除与暂时 missing 分开 |

投影器采用原生执行身份和事件顺序做防旧状态覆盖；事件并非可持久重放日志。确切事件 payload/终态字段由 P0 fixture 固定，不能套用 Codex 事件名。

### 6.2 初次同步、实时流与恢复算法

1. 打开 SSE 并进入“校准中”；用有界缓冲记录这段窗口的变更，不直接发布未经校准的完成判断。
2. 获取完整会话元信息库存以及active、inbox、pending permissions/forms。对每会话比较上次已ACK的短stamp：原生ID、time.updated/busy/idle、outcome。后台历史按分页按需获取，stamp变化、运行中、发生事件的会话优先；即便断线期间失败且没输出assistant文本，也能从outcome+本次idle恢复终态。旧idle还在但busy更新时不能判已完成。
3. 以原生 ID 合并窗口事件和快照；对窗口内变化的会话再次拉取必要事实，避免“先快照后订阅”漏事件。无法证明顺序时保持 dirty 并重校准，不靠本机时间戳猜。
4. 通过RuntimeHost发布meta/source/state/timeline；为OpenCode的notice.upsert显式补充受验证的同步ingest/ACK支持，不把现有notice_upsert普通notifier的await当落库确认。分开保存来源扫描、会话stamp/状态、timeline revision与pending notice集合的已ACK记录；部分成功仅提交被确认的单位，HTTP200内rejected也算失败。ACK后才更新对应checkpoint；未确认的继续dirty。
5. 稳态以事件驱动，合并高频 delta；增加低频元数据/active/pending 校准（建议 30 秒，可配置），不每几秒重读所有完整历史。
6. SSE 断开时退避重连（建议 1–30 秒加抖动）；新连接重复 1–4；AA Server 断开时合并为 dirty 集合，恢复后调用 events runtime 的 resynchronize，不能无限积压离线事件。
7. 清理会话只依据显式来源事件或成功完成的全量 inventory；一页结果、API 故障、认证失效都不得导致全会话 missing/删除。

选用的/api/event SSE是live-only、无replay、无自动重连，慢消费者可能导致流失败。因此不使用“最后seq”当可恢复游标。2.2.5另有实验性durable session log，本期不依赖它，P0只记录其适用边界；不能把live流结论扩大成所有原生API都无持久事件。

可靠发布要点：稳定batch/item/notice ID重送必须幂等；checkpoint分为待发送意图与已ACK事实，ACK后、KV提交前退出也可安全重送。重连先从原生pending/详情校准notice再重送，不能重开已settled表单；关闭/tombstone必须能胜过迟到open。P1冻结notice有序版本或tombstone规则及相应wire字段，P2以故障注入证明；不能把普通通知fallback队列当持久outbox。Server ACK与原生SSE两条链路分别处理。

### 6.3 消息身份、投递未知与并发

- 建立AA clientMessageId、原生请求id、inboxID、用户/assistant messageID与AA turn的映射。P0a已确认文本/思考part使用assistantMessageID+ordinal，工具使用assistantMessageID+id，不假定每个part都有partID；原生execution事件没有executionID。无法重建执行关联时turnId可为空，仍按稳定消息/部分ID同步，确切stamp/顺序映射由P0b/P3验证；不复制无限历史。
- 流式/历史采用同一 ID 生成规则；同文重发、只有附件、steer、多端消息都不能按文本去重。
- /prompt 的自定义 id 是否具备重复提交幂等性是 P0 必测项。没有证据前不得承诺 exactly-once。
- 请求超时但可能已受理：标为投递结果未知，先查 inbox/messages；找不到也不能自动重发。提示用户明确重试，必要时保留关联 token 并说明重复风险。
- 新建请求同样需要平台 request/clientMessageId 的恢复记录，避免 RPC 超时后重复创建原生 session；确认后再开放自动重试。
- 每个会话串行化 AA 的“选择更新 + 投递”及中断/交互动作；每 runtime 的目录/发现有独立锁，不用全局锁卡住 Codex。
- 两端同时选择不同模型/Agent：AA操作在Server授权后按会话串行、执行前重读，观察到冲突则返回可重试错误和实际选择；执行后回读实际生效值。原生没有条件写时仍存在检查后的TUI竞态，不能承诺CAS或绝不覆盖；检测到外部活动按第5.3节暂停控制并提示。
- Agent/model 运行中切换先禁止并说明“停止或等待当前执行结束”；首版不假定能作用于当前 steer，也不把 UI 选择当作已生效。外部切换以原生事实回显。

## 7. 通用契约与三端适配方案

### 7.1 Agent 是独立选择，不复用权限

拟新增可选 catalog.agent 能力、RuntimeAgentItem / RuntimeAgentCatalog、AgentRuntime.list_agent_catalog，以及 runtime.agentCatalog RPC；参数包含 runtimeId、可选 sessionId 或 cwd、query、limit。会话上下文优先，未创建会话时按所选 cwd 查询；不得为了拿目录提前创建会话或调用模型。

Server新增与现有modelCatalog同层的受鉴权API转发及响应模型，不能在前端硬编码build/plan。已核对GET /api/agent支持location的deepObject directory查询，无需创建会话；P0验证编码、项目作用域、隐藏/可选择Agent规则。新建时选择的Agent必须在第一次POST /api/session中传入，再投递prompt，不能先build执行后切plan。

目录首版按请求查询，使用Connector有界上下文缓存，不写入当前仅以connector/runtimeId/catalogType为键的全局catalog表。缓存键包含runtimeId、规范化cwd或会话context、配置generation；响应包含context和该context的内容revision。建议TTL30秒、显式刷新可绕过缓存；cwd/原生配置事件变化立即失效，配置文件无事件也由TTL兜底。UI为每次runtime/cwd/query/刷新请求递增本地requestGeneration，只接收最新generation且context相符的响应，再更新内容revision；内容revision不是请求顺序，不能因为最新响应带新revision而丢弃它。P0验证模型目录是否也受location影响；若是，同步给modelCatalog增加可选上下文参数，新旧无上下文请求保持原语义，不能把项目A目录覆盖项目B。若后续要持久化catalog，需独立扩展scope/schema，不隐式复用旧主键。

selections 增加 agent 键（原生稳定 agent ID），状态回显实际 agent；创建时直接写 POST /api/session 的 agent，既有会话走 .../agent。权限继续是 permission，绝不拿“build=全权限、plan=只读”做硬编码安全承诺；具体工具权限由原生 Agent 配置决定。

model 选择的 selection ID 必须无歧义包含 providerID、model id 和 variant（如提供）；variant 不自动等同于 Codex reasoning effort，只有语义可证实时才复用既有展示。

### 7.2 独立 typedForm v1 与原审批

保留现有 inputRequest v1 解析与 Codex 行为；新建独立 typedForm v1 UI 组件标识和受限 schema，不“升级覆盖”旧格式。不要把任意远端 JSON Schema 当可执行规则解释器。

| 原生字段 | 首版处理 |
| --- | --- |
| string + options | 展示 label/description，提交 value；custom 仅在原定义允许时开放 |
| string（普通/格式约束） | 文本输入；长度/pattern/格式进行受限验证，不执行远端代码；前后端再以原生校验为准 |
| number / integer | 有类型数值提交，保留 0；min/max 约束与错误提示 |
| boolean | 明确真/假，false 不当成缺失；required 与是否有值分开 |
| multiselect | 提交 string[]；按 minItems/maxItems/custom/default，不能拼接为字符串 |
| required / optional / when | 按官方条件求active：when引用前序字段、多个条件为AND，依赖未回答时eq/neq均不满足；inactive不必填且不提交，条件变化清理失效值 |
| hidden / default | hidden是跳过交互认证提示并使用原生default，不等于inactive。隐藏默认值按敏感数据处理，不进入notice/schema投影、Server或客户端，只留在Connector本地；优先按原生规则省略，P0验证省略语义，必要时由Connector按原定义注入，不能由前端覆盖。若when依赖隐藏值而无法安全投影条件，整表回原生处理，不为完整UI泄密 |
| external / 未知未来类型 | 不自动访问/抓取/打开 URL；卡片说明需在原生客户端处理，提供刷新/允许时取消；不提供伪可用的提交按钮 |

interactionResponse继续携带原生表单ID、action ID与有类型answer；Connector做schema/大小/字段白名单验证后转发。参数键用key，不用展示标题；不强制所有题都必答。Form.Info.sessionID="global"是原生MCP elicitation的特殊哨兵：首版回原生处理，不绑定任意AA会话、不向全部会话广播其字段；runtime级安全交互另立方案。

原生 form.created/replied/cancelled 以及 permission 事件应实时开关 notice，定期 GET pending 补偿漏事件。提交超时/原生 404/已被另一端处理时刷新事实，不能永远 loading 或重复提交。审批保留原生作用范围和 allow/deny 语义，禁止自动批准或改全局权限。

### 7.3 兼容与发布门禁

- 不把“Server 知道新能力”等同于“旧客户端会渲染”。首版 OpenCode 写功能要求三端升级到支持本适配的版本；不承诺旧客户端完整可用。
- 新协议采取可选能力/独立目录/独立组件，不改变既有 model、permission、Codex v1 notice 的语义；两份现有 contracts 的扩展字段、枚举和 unknown-field 行为必须用旧 fixture/旧解析器验证。
- 采用明确的按请求门禁，不依赖不存在的UI握手：拟新增非秘密HTTP头X-AA-Client-Features，已完整适配客户端声明opencode-ui-v1。Server先正常鉴权、解析真实会话/Connector/runtimeId绑定，再判断OpenCode写请求；缺标识返回409及稳定错误码client_upgrade_required，包含升级/原生处理提示。不能相信请求自报runtime字符串绕过检查，该声明也不是权限或认证凭据。
- 门禁覆盖创建/创建即发送/分离创建后启动、send、steer、interrupt、takeover、selection、command、interaction respond全部入口。三端统一API客户端加头，Web CORS允许该头；不改token刷新或Codex旧入口逻辑。读取不要求声明，不以某个账号曾用过新版就放开该账号所有旧客户端。
- 未识别typedForm时旧客户端可能仍显示通用action并发空input，因此不仅隐藏按钮：Server写门禁必须拦截。notice须保留通用阻塞标题/正文“需升级或在原生处理”，原生pending事实不丢；不能把普通文本提示宣称为交互支持。P1验证旧解析器不误认、真实Server阻断旧端空input，并冻结头格式/大小限制及错误契约；完整三端旧卡片显示/交互留P5–P7验收，不用parser测试代替UI实测。
- 生成 TS 类型通过现有 generate/check 流程，不直接编辑 generated；Android DTO 同步。若必须数据库迁移，先补 migration/回滚和旧版本读取测试，不能默认为“肯定不需要”。

### 7.4 三端用户操作与行为

1. 设备页：可发现 OpenCode、显示未运行/认证/不支持版本原因；配置页面只接受非秘密参数或本地 secret 引用。原有普通 string 配置控件不能承担明文密码保密。
2. 新建会话：先选择工作目录，再拉Agent/模型目录；按runtimeId/cwd的context与本地requestGeneration丢弃迟到响应，接受后更新内容revision。目录为空/失败给错误与重试，不能静默回到build。
3. 会话页：Agent 与权限分开展示；模型/Agent 更新成功才确认。未接管、忙碌、断线、表单阻塞等禁用原因要可见。
4. Composer：idle 普通发送；running 且能力允许时显示 steer；已受理 pending 显示准确状态；发送失败保留草稿和重试入口；失败终态恢复发送。停止按钮不靠切换会话刷新。
5. 时间线/侧栏：当前会话与后台会话共用状态来源；steer 成功后本地 pending 被原生条目合并清除；重进/分页/重启无重复；富工具卡片未知类型可降级但不阻塞输入。
6. 表单/审批：number、bool、optional、条件、多选值都可操作；多端同时作答能看到已处理；应用退后台再回来主动校准 pending。
7. 附件：复用 AA 上传与授权下载；Connector 用官方 file 类型上传/编码，不把 Server URL交给 OpenCode 任意抓取。中文/空格路径、类型/大小上限、只有附件、临时文件清理都要测试。具体 2.2.5 file payload 和支持 MIME 由 P0 验证，不支持的类型先拒绝。

## 8. 逐层文件修改清单

下表列出预计修改点；“核验/必要时”不是预先授权全面重构。新增文件名是设计布局，可在实施时按仓库规范微调并记录原因。

| 层 | 主要文件/目录 | 具体工作 |
| --- | --- | --- |
| 新 Provider | connector/connector/runtimes/opencode/（拟新增 provider.py、provider_config.py、discovery.py、identity.py、runtime.py） | 发现/验证/配置、runtime 生命周期、稳定来源标识、单实例资源声明、能力广告 |
| REST/SSE | 新目录下 client.py、service.py、events.py、errors.py | 认证、回环限制、超时/响应上限、分页、断线重连、结构化错误；不引入 Node 依赖 |
| 投影与同步 | 新目录下 sessions.py、timeline.py、state.py、sync.py、pending_messages.py | 原生/AA 身份映射、快照与事件统一投影、初始/补偿同步、ACK 提交、状态优先级、有界资源 |
| 操作/交互 | 新目录下 actions.py、catalogs.py、commands.py、interactions.py、attachments.py | create/send/steer/interrupt、model/agent、审批/typed form、附件与受支持命令 |
| Provider 注册 | connector/connector/runtimes/providers.py；server/capabilities.py（Connector 下） | 注册 OpenCode、能力发现；不调整 Codex 默认推荐/配置 |
| Runtime 通用接口 | connector/connector/runtime_protocol/models.py、protocol.py、host.py、interactions.py | 可选Agent catalog、独立typed form模型/辅助校验、notice可靠发布；保留旧方法默认unsupported，旧Provider无需实现新功能 |
| Connector RPC/同步 | connector/connector/server/runtime_rpc.py、runtime_rpc_params.py、runtime_rpc_payloads.py、runtime_host.py、runtime_sync.py、runtime_storage.py | Agent RPC/上下文、ID透传、notice ACK白名单与验证、events恢复、KV checkpoint；必要时核验共享ingest client调度，禁止绕过RuntimeHost直写Server |
| 契约 | contracts/runtime-control/2.0/、contracts/protocol/1.0/ 及 manifest/fixture/validate；docs/runtime-protocol/ | 增加 Agent 和表单/兼容约定，明确旧消费者行为；若不是兼容扩展，先独立版本设计，不原地破坏旧契约 |
| Server 接入 | server/agent_server/api/connector_runtimes.py、api/sessions.py；services/device_runtimes.py；core/models.py、core/protocol.py、core/interactions.py；infra/repositories/protocol_catalogs.py | Agent目录API/DTO/上下文、接管授权、typed form校验与转发、全部写入口请求特性门禁及CORS；目录按请求查询，不随意改旧catalog主键；不让Server连接本机OpenCode URL |
| Server 状态核验 | services/session_run.py、effective_capabilities.py、connector_ingest.py、connector_notifications.py、session_runtime_state_cache.py、runtime_ingress.py（以上均在 server/agent_server 下） | 确认 accepted/pending/error/terminal、后台广播、runtimeId隔离和 source 完整性，按证据做最小修补 |
| 管理统计 | server/agent_server/services/admin_dashboard.py | 补 OpenCode 枚举统计或改成通用运行时聚合，并测未知运行时；不影响用户端同步 |
| Windows | desktop-workbench/renderer/src/features/dashboard/ 下 runtime-discovery、runtime-instances、new-session-runtime-inventory；components/runtime-add-dialog、runtime-config-dialog；components/session-detail、session-runtime-panels、session/session-composer、session/input-request；components/panels/runtime-icons | 发现/新建、独立 Agent 控件、typed form、新能力禁用说明、发送/steer/停止和后台状态；新增测试；不触碰无关 Markdown 路径改动 |
| Web | web-next/src/ 对应 Windows 同层模块、generated/protocol | 同语义的 UI/类型/测试；动代码前遵守 web-next/AGENTS.md，读取本地 Next.js 对应版本文档 |
| Android | android/app/src/main/java/com/agentsanywhere/app/ 下 api/ApiClient.kt、RuntimeCatalogDtos.kt、RuntimeIdentity.kt；model/RuntimeIdentity.kt；feature/devices、feature/sessions、feature/sessiondetail；ui/screens/devices/DeviceRuntimeConfigureSheet.kt、home/NewSession*、sessiondetail/SessionRuntime*、SessionDetailScreen.kt | DTO/Agent目录、Reducer/Controller状态、Compose typed form 与按钮、后台恢复；单测和安装测试，不手工把所有字段转字符串 |
| 测试/发布文档 | 各层 test/tests；docs/upgrading.md 与本文件进度区 | fixture、断线/内存/回归、升级回滚说明和实际命令/产物；不发布未经测试的支持声明 |

## 9. 资源、隐私与错误处理约束

### 9.1 有界资源设计

- 每 runtime 一个 SSE 连接；连接、读取、重连任务结构化管理，stop 可等待取消；不每会话开一个全量订阅。
- 事件队列、待同步会话集合、partial tool/text缓冲、pending ID映射、HTTP响应、日志都有显式上限；P0/P2给出常量和负载依据。dirty集合建议最多1024个session，超限折叠为runtime级dirty并清空集合，恢复做元信息扫描，不无限保存session ID。
- 建议起始参数：事件队列 2048 条且总字节不超过 16 MiB；活跃投影 LRU 32 个会话；单项聚合缓冲 2 MiB；超过阈值立即转 dirty+按页快照，而不是保留无限完整消息。上限不是原生内容删除，不截断持久历史。
- delta 建议每 50–100ms 合并，终态/审批/表单立即刷新。队列满不得静默丢终态；无法保留时取消当前校准并重新读取 active/inbox/pending/history。
- 单个工具结果/历史消息也可能大于上限，分页条数不能解决：HTTP流式计数达到响应上限则中止该历史页，记录oversized/partial缺口并显示“内容过大，请在原生查看”；已有事件可生成有标记的受限预览，不伪造完整内容。保留原生历史与已有AA条目，不把partial快照用于删除；该页停止自动重试直到显式刷新/冷却，不进入无限dirty→快照循环，active/pending状态仍独立校准。P0验证原生是否支持更细分块，只有证实后才采用分块替代明确降级。
- 共享传输也需公平：OpenCode恢复批次建议最多100条且序列化不超过512KiB，单runtime恢复最多1批在途、分批让出调度；受限单项走上述预览/缺口路径。Connector共享ingest锁/fallback队列不能被它长期占满。先限流再测，只有联合负载不达标才做最小通用调度修改，不预设重写传输。
- 冷会话清掉全文缓存，只留短 ID/revision；pending 映射终态 ACK 后清理，超时未决保留有界恢复记录/TTL并明确过期行为；退后台/重连不重复注册 handler。
- 历史只按页读取；全量库存只指会话元数据，不在启动时加载所有全文。持久 KV 不存无限事件日志，schema 带版本与迁移/清理路径。

### 9.2 错误分类与恢复

区分：服务未运行、版本不支持、认证失效、目录失效、只读未接管、忙碌冲突、投递结果未知、模型/工具失败、表单已处理、Server 离线、SSE 断开。对应可恢复动作和按钮理由分别返回，不能统一一个 busy/error 导致永久禁发。

认证失败先重新读取合法本机记录（支持轮换），有限次重试后停止写入并提示；不无限刷接口。错误只记录脱敏 endpoint、方法、状态码、耗时和请求关联 ID，不记录 prompt/附件正文、凭据或表单敏感值。诊断抓包/fixture 必须脱敏后入库。

## 10. 测试策略与验收矩阵

### 10.1 三层证据

1. 离线单元/契约：自建脱敏 2.2.5 fixture + HTTP/SSE fake server，可重复故障注入，不用真实模型密钥。
2. 隔离集成：由实施者准备专用OpenCode 2.2.5数据目录/工作目录、测试AA Server/数据库，验证与主力隔离；用户确认可使用的资源，而非先替实施者搭好环境。先做不调用模型的发现/目录探针。涉及启动/创建/写入须在相应授权后执行。
3. 真实端到端：经用户授权的模型与预算、Android 真机/Windows 安装包/Web；结果附版本、操作、耗时、日志证据。不能用 fake 测试宣称原生 steer/模型可用。

### 10.2 必测用例

| 主题 | 用例与通过标准 |
| --- | --- |
| 发现/版本/凭据 | 服务不存在、陈旧pid、端口/密码轮换、缺文件、非法/远端endpoint、代理环境、重定向、未支持版本；不泄露凭据，不杀用户服务，Codex不受影响 |
| 来源与库存 | 分页超过一页、重复/循环cursor、第二页超时、归档/删除/移动；不完整库存不标missing；同服务重启不生成第二份会话 |
| 原生会话共用 | 连接所选服务的TUI新建/发送/结束/审批；独立进程不伪报全局active；AA后台侧栏自动更新；接管权属/取消只禁新写；TUI并发不被自动停止，主动停止需提示共享影响 |
| 消息身份 | 连发同文、附件-only、连续steer、多端发、HTTP超时但已受理、重进/重启/历史分页；一条用户消息只投影一份，无底部幽灵pending |
| 执行终态 | step结束仍running、失败/中断/被新执行替代、重试/compact、终态后已有新队列；状态准确，turn failed之后可继续发送 |
| 断线/ACK | SSE丢终态、断线期间开始失败且无assistant输出、旧idle+新busy、服务重启；普通通知已发送未落库、HTTP200含rejected、ACK丢失、ACK后checkpoint前退出；可补偿且不重开settled表单、不伪completed |
| Agent/模型 | provider同名模型、variant、A/B cwd并发/迟到响应、配置文件变更TTL/显式刷新、plan第一条输入、空目录/非法Agent、运行中/外部切换、跨端冲突；无目录串用/静默build降级/权限混用 |
| 审批/表单 | allow/deny及原生scope、多题、optional、false、0、空数组、min/max、value≠label、when未回答/AND、hidden默认值、external/global、多端先处理/取消过期；typed answer正确，不开外链、不泄global字段 |
| 附件 | 中文/空格路径、图片/普通文件、过大/不支持、只附件、下载失败、重复重试、临时文件；按现有鉴权，临时资源有上限 |
| 兼容 | Codex v1与typedForm并存、旧客户端/新Server、旧Connector/新Server、生成类型；特性头有/无/非法、绑定runtime与请求不一致、全部写入口/分离创建、旧卡片空input；不能绕过鉴权或门禁 |
| 资源 | 超单项/HTTP上限、dirty集合超限、200会话元数据+长历史、10活跃会话回放、慢Server/反复断线启停；OpenCode大量补偿时Codex同时流式/停止延迟仍达标，任务/连接可回收、不无限重试 |

### 10.3 Codex 不回归清单（每个通用层提交必须跑）

- 默认发现/推荐和已配置 runtimeId 不变，未安装 OpenCode 不影响 Connector 启动或 Codex。
- Codex 新建、普通发送、原生 steer、停止、turn failed 后继续、pending 去重、审批与 inputRequest v1 正常。
- 当前页/后台侧栏实时状态正常；断线恢复、token 自动续期路径未被绕过。
- Agent 新字段不会把 Codex permission/effort 选择误解析或清空；无新目录时不出现空Agent控件。
- 关闭 OpenCode runtime 不关闭 Codex，不清理其他 runtime KV/缓存，不改变工作目录或模型密钥。
- Claude/Dsh 的 discovery/配置/既有测试继续通过；不要求没有 OpenCode 的旧 Provider 实现新方法。

### 10.4 执行入口

- Connector：使用项目受控 Python 环境运行 pytest/ruff；新增 tests/test_opencode_*，并跑 test_connector_runtime、runtime_host、runtime_control_v2、runtime_protocol_supervisor、runtime_storage 与既有 codex/claude 测试。执行时核对真实测试文件名；不使用 WindowsApps Python launcher。运行前显式指定并验证工作区内的独立解释器、AGENT_CONNECTOR_DATA_DIR、AGENT_CONNECTOR_ATTACHMENTS_ROOT及pytest basetemp，不让旧测试使用用户默认数据/附件目录。任何uv操作也必须显式核对UV_PROJECT_ENVIRONMENT，禁止继承宿主应用目标或使用--active。
- Server：隔离 Postgres/Redis，跑 runtime_instance_routing、runtime_state_sharing、effective_capabilities、runtime_discovery_recovery、runtime_config、session_inventory、session_source_postgres、protocol_contracts/models、session_states 及新增表单/Agent用例；不得指向生产数据库。
- 契约：运行 contracts/runtime-control/2.0/validate.py 对应校验，以及协议 fixture、生成类型检查；实现前查 README 的准确调用方式，不猜 CLI。
- Windows renderer/Web：各自执行 package.json 的 test、typecheck、protocol:generate/check、build；重点覆盖 runtime-add-dialog、new-session-runtime-inventory、input-request、notice-blocking、session-event-state。Windows 另跑主进程 test:main/typecheck 和 renderer:typecheck。
- Android：JDK17/SDK36 按仓库环境执行 gradlew.bat testDebugUnitTest assembleDebug；真机测输入/steer/表单/后台恢复。release签名沿用用户keystore，无密钥只交debug，不承诺可覆盖已有release。
- Windows 安装包：所有门禁通过后再运行已验证的 dist:win 流程；检查是否捆绑了对应 Connector，记录 exe 绝对路径、版本、SHA256与安装后smoke结果，不仅报告构建成功。

### 10.5 性能验收目标（不是已测结果）

在同机服务、局域网AA Server、正常网络下，事件到当前页/后台侧栏可见的 P95 目标 ≤1秒；SSE恢复后新鲜状态目标 ≤10秒（不含服务不可用/网络重连退避和大量历史分页）。分别记录 Connector收到事件、Server ACK、客户端渲染时间，定位哪段超时。

资源验收：先记录仅Codex基线，再用上述固定负载连续回放2小时、100次断线/10次runtime启停；观察 Python私有字节/RSS、任务/连接/队列/KV大小。静置10分钟后增量不应随循环次数线性上升；以预热后稳定基线为参照，建议增长不超过 max(20%, 64MiB)。RSS不下降本身不等于泄漏，必须结合对象/任务/队列持有证据。门槛根据P0基线修订并留记录，不靠“没崩”通过。

## 11. 实施顺序、交付与提交门禁

依赖顺序：已完成P0a源码/离线事实 → P1契约/Server → P2只读Connector；新增一个有限P3前置交付（复用/本地CLI选择/受控启动/随包兜底），随后P0b获授权原生探针与P3写操作 → P4交互/目录/附件 → P5 Android → P6 Windows → P7 Web → P8稳定版联合验收。P0b仍是P3/P4开放能力的前置；无模型授权不阻挡离线代码与测试，未验证写能力不对正式客户端广告。

每步固定流程：更新本文件任务状态 → 最小实现 → 离线/相关回归 → 必要集成 → 审阅 → 单独提交。未测/阻塞要记录，不能为了凑一个端一个commit把无关变更混入；以下为建议拆分，不是已提交记录。

### 11.1 边界确认后的执行安排

不重做已完成的P1/P2；将已确认的生命周期扩展纳入一个有限前置交付，不反复拆纯抽象小阶段。下面每个交付单元均需附测试结果与文档进度，不先堆完全部改动再统一验收。

| 顺序 | 对应阶段 | 本步交付 | 测试与进入下一步的门禁 | 提交边界 |
| --- | --- | --- | --- | --- |
| 1 | P0a | 固定2.2.5路由/事件/身份契约，脱敏fixture、fake服务和隔离方案 | 无模型离线校验；把待原生运行证明的项目列给P0b，不操作主力服务 | 协议事实、测试基础和文档 |
| 2 | P1 | 可选Agent/typedForm契约、Server目录转发/请求门禁、notice可靠ACK规则 | 契约与旧消费者、全部OpenCode写入口、Codex回归通过 | 通用契约与Server；必要时先提交可独立验证的契约 |
| 3 | P2 | Connector Provider、只读发现、分页历史、实时投影、后台状态和断线补偿 | 分页/ACK/崩溃/重连/超限故障注入通过，不依赖切换会话刷新；无模型阶段可先推进 | Connector只读同步与测试 |
| 3后 | P3前置 | 现有服务复用、本地/桌面/随包CLI候选、按需启动、注册/数据位置共享、启动归属与并发单启动、打包资产 | 离线假进程/HTTP与资源完整性测试通过；隔离启动与成品校验见 13.89，未做签名与安装测试 | 与本轮共享runtime接线的P3控制代码同一里程碑提交，各模块分别独立审阅；见13.66 |
| 4 | P0b → P3 | 获授权的原生探针，随后实现创建、发送、steer、停止与投递恢复 | 原生幂等/身份/queue与steer/中断边界有证据；失败后能继续、消息不重复、投递未知不自动重发 | 探针证据与Connector写操作分别提交 |
| 5a | P4a | 动态模型/variant/Agent目录，项目上下文、TTL、显式刷新 | 首条plan、目录迟到响应和跨项目隔离通过 | 目录与选择 |
| 5b | P4b | 审批、typedForm、pending补偿与settled防重开 | optional/0/false/条件/hidden、多端处理、Codex v1表单回归通过 | 审批与问答 |
| 5c | P4c | 经验证的图片/文本附件、附件-only和临时清理 | MIME/大小/中文路径/失败清理通过 | 附件适配 |
| 5d | P4d | 动态命令目录、compact和验证过的原生命令 | 不支持命令明确拒绝，不转普通prompt，不引入Goal或全量slash | 命令适配 |
| 6 | P5 → P6 → P7 | Android → Windows → Web，逐端完成发现/选择/Composer/卡片 | 每端测试/构建与Codex回归；真机或安装测试未做须明确记录，不能写成已验收 | 三端各自独立提交，不混为一个大commit |
| 7 | P8 | 三端/TUI同源联调、Codex联合负载、资源与隐私检查、升级回滚说明 | 首版范围全部有证据；Windows安装包在对应阶段构建并记录路径/哈希，稳定版仍需联合验收 | 验收文档；推送/发布另获授权 |

最新边界纳入按需启动与随包兜底，仍排除静默在线升级/替换或关闭外部服务、跨机器OpenCode API、Goal、全量slash、@补全。现有接口的必要通用扩展保留，Codex回归门禁不削减。第 13.67 节记录实际开发顺序。当前进度见 13.2，历史阶段说明按当时状态保留。

### P0a：源码/离线事实与隔离准备（P1/P2前置，无模型实验）

- [x] 用户确认第12节D1–D3产品边界，包含三端升级与TUI协作限制。
- [x] 记录HEAD/工作树：仍为94a86b2e；已有Markdown路径改动保留。本机PATH未发现opencode，未读取用户注册/密钥；已写工作区内隔离方案，原生环境资源D4待授权。
- [x] 官方发现路径、凭据/健康契约已核对；持久数据库UUID不存在，改为namespace+来源连续性锚点的保护方案，须阶段审阅及P0b验证。
- [x] 固定21路由/122个递归引用schema切片，建立info、分页、active/inbox、prompt、interrupt、目录、form/permission、命令/compact、file清单并保留MIT许可和blob来源。
- [x] 记录execution无原生executionID、消息ordinal/tool身份、Agent创建参数、MIME输入/历史不同shape、typed form/hidden/global与恢复stamp；待运行行为单列P0b。
- [x] 核对active限所选进程、interrupt无CAS、实验log不纳入首版；不把相同存储等同于同执行源。
- [x] 保存人工合成fixture、无监听/子进程的httpx fake transport；最低MIME/命令范围保持，第2.1节实际受理需P0b证实；当前仅离线基线，不伪报原生性能结果。
- [x] 阶段子代理review_opencode_p0a独立核对13个blob、tag、切片及许可，复跑33测试/Ruff；来源隔离与版本规则修订复核通过，P0a可提交。
- 完成条件：架构相关路由/字段有证据；尚未运行的行为明确挂到P0b，不假称已验证；不能建立来源/首条Agent/投递关联方案时先修订设计。
- 建议提交：测试fixture/兼容说明；不含凭据、真实会话全文和模型输出。

### P0b：授权的原生写入/模型探针（P3/P4能力开放前置）

- [x] 在用户允许的资源/模型/费用上限内，隔离验证prompt自定义id重复/超时、创建恢复、queue/steer/stop、首条plan、事件/历史ID和附件payload；记录实际验收版本及与2.2.5契约基线的差异，不将2.2.6结果冒称2.2.5实测。
- [x] 已验证同一服务及独立进程的 TUI 可见性、外部操作保护、模型目录和隐藏字段（13.69–13.71、13.79、13.89）。同进程中断没有原子条件检查，仍可能影响原生任务。
- [x] 支持范围已记录在升级说明和 13.69–13.76。未承诺的原生操作继续由原生端处理。
- 完成条件：写语义与身份链能指导实现；可在P2薄传输就绪后用专用探针进行，不要求P3产品代码先写完。没有模型授权时此阶段等待，不影响无模型开发。

### P1：可选协议扩展与 Server 接线

- [x] P1a独立交付：可选catalog.agent、Agent上下文RPC/实例绑定、Server鉴权目录转发、model上下文兼容扩展、schema及Windows/Web生成类型；已通过阶段测试和子代理审阅，见13.7。本项不代表下列P1整体任务完成。
- [x] P1b交付：独立typedForm、全OpenCode写入口的请求特性门禁、可靠notice ACK/settled规则及相应回归；P1b-1至P1b-3均通过，不代表其余P1收尾项完成。
  - [x] P1b-1：冻结并实现Server的X-AA-Client-Features请求门禁，覆盖创建/发送/steer/停止/接管/选择/命令/交互全部入口；测试真实绑定、防伪造、旧Codex路径与CORS，独立复核通过，见13.8。三端尚未完整适配前不提前声明支持。
  - [x] P1b-2：定义独立typedForm v1受限契约和有类型值/条件验证，补共享fixture与旧inputRequest兼容；同源Connector模块/schema/TS生成、测试和独立复核通过，见13.9。具体OpenCode原生投影仍在P4b。
  - [x] P1b-3：实现独立可靠notice delivery及有序settled防重开规则，测试部分ACK/rejected/ACK丢失/重试；不改变旧Codex普通通知通道，见13.10。
- [x] 定义Agent上下文目录/selection、typedForm、X-AA-Client-Features门禁/错误格式；补旧解析器兼容、全部写入口和CORS测试。真实卡片验收边界见13.11。
- [x] 定义notice可靠ingest及迟到open/settled tombstone有序规则；冻结新增wire字段，证明部分ACK/rejected行为，不改变旧Codex普通通知路径。live lease与跨lease原生校准边界见13.10和notice-delivery文档。
- [x] 加Server Agent目录API/鉴权/按请求scope；核验接管权属/取消及既有interaction RPC转发契约、ID白名单、旧catalog不串用、管理统计。原生OpenCode接管执行/交互映射仍分别P3/P4，不伪称已有Provider enforcement。
- [x] P1c收尾：Agent selection能力准入、新context/OpenCode model响应绑定验证、管理统计实际runtime维度及快照重算；冻结OpenCode接管RPC/旧端降级安全边界，真实Provider接管与三端UI验收仍分别在P3/P5–P7。
- [x] 跑协议/Server测试及Codex相关回归；不需DB迁移，不捎带变更旧数据语义。Windows旧附件路径断言失败与P1a已复现基线一致，见13.11。
- 完成条件：旧Codex数据/客户端行为不变；未知新能力明确禁用；生成类型检查通过。
- 建议提交：协议与Server（必要时拆协议测试与Server实现两次，保持可构建）。

### P2：Connector Provider + 只读同步

- [x] P2a：实现可独立验证的loopback endpoint、注册文件读取、认证/版本探针与有界GET/SSE传输；不注册Provider、不导入会话、不开放写能力，见13.12。
- [x] P2b：内部Provider/非秘密配置、资源声明、持久来源generation与连续性隔离、可取消生命周期；不把连接世代当数据身份。默认Provider注册延至P2c只读闭环完成。
- [x] P2c代码与离线验收：库存/历史/状态投影、事件窗口与恢复、严格分单位ingest ACK、notice权威pending baseline与故障注入，收口见13.63。
- [x] 实现attach发现、版本/认证、Provider注册、资源声明、可取消生命周期。
- [x] 实现REST/SSE fake覆盖、库存/历史/active/pending、稳定ID、分单位ACK checkpoint及notice同步白名单/校验、短stamp终态恢复和重连补偿。
- [x] P2 当时仅开放只读同步。P3 增加受控启动和写操作，默认保留只读门禁。
- [x] 离线测分页不完整、服务重启/来源变化、事件漏失、Server离线、背景会话、ACK/崩溃窗口、超大单项降级、批次公平与任务回收。
- [x] 原生服务、Web 和 Windows 静态页面的当前会话和侧栏自动刷新见 13.84。Android 全量源码编译及 JVM 网络层见 13.73、13.81。设备验收见下方 P5、P6。
- 实现完成条件：上述离线门禁通过、没有新增旧Provider测试失败、没有无界全文缓存。实际运行验收保留上项，不宣称完整接入可日用。
- 建议提交：opencode只读运行时（测试随提交）。

### P3：创建/发送/steer/停止与投递恢复

- [x] 生命周期代码/离线门禁：复用优先、本地/桌面/随包CLI候选、受控单启动、共享数据位置与打包接线；发现/校验不启动、外部服务不替换/关闭，故障、竞争和资源完整性测试通过，独立审阅APPROVE。
- [x] 原生控制代码/离线门禁：接管/撤销、创建绑定、首条agent/model、显式queue/steer、resume=false中断、写前持久化及AA内串行；默认写门禁关闭，P0b通过前不对正式客户端开放。
- [x] 身份与恢复代码/离线门禁：clientMessageId/inbox/message稳定关联，创建成功但首prompt失败保留绑定，超时/取消只GET核实、不重投POST；受理不当完成，状态和终态继续由P2原生读同步确定。
- [x] 故障注入：重复/并发clientId、不同正文/选择冲突、连续steer、受理后超时、重启恢复、首prompt失败、撤销与创建竞态、外部活动冻结、选择更新超时/回读/外部改写、旧AA消息回退、来源fence/取消、容量及损坏；附件在P3明确拒绝、不伪装成支持附件-only。
- [x] P0b/P3真实闭环：隔离真实CLI与本机零费用模型替身验证启动、创建/queue/steer/interrupt、失败后继续、身份/事件与超时恢复。2.2.5是契约基线，本机已安装2.2.6；必须记录实际验收版本，不能将2.2.6结果冒称2.2.5实测。
- [x] 与 2.2.6 原生 CLI 和 TUI 的隔离联动、跨进程边界及随包启动通过。三端界面与实际安装验收按 P5–P8 跟踪。
- 完成条件：上述真实隔离闭环通过，失败不锁死、无重复消息、未知结果不自动重投；未达到时仅标“代码与离线验证完成”，P3整体不标完成。
- 交付：opencode生命周期、操作、Server状态恢复及相应测试；真实探针证据另记提交。

### P4：目录、审批/问答、附件和受支持命令

- [x] P4a目录：动态model/variant/agent、上下文/TTL/显式刷新、与permission独立；A/B项目并发/配置变更/首条plan用例通过。
- [x] P4b交互：permission与typedForm、事件+pending补偿、多端已处理、条件/hidden/global；全部typed value/超时/迟到notice用例通过。
- [x] P4c附件：通过P0b验证的图片/普通文本文件、附件-only、大小/MIME与临时清理；无任意URL抓取。
- [x] P4d命令：动态目录、至少compact及一个测试项目原生命令；未知/有副作用命令明确禁用，不伪prompt。
- [x] 跑交互/隐私/文件清理与Codex v1表单回归，冻结三端共享fixture。
- 完成条件：API级别准确表达所有首版交互；不可处理类型给可行动提示而非伪成功。
- 建议提交：目录与命令；表单/附件可按独立可测边界拆分。

### P5：Android

- [x] DTO/发现配置/新建Agent/模型、会话选择回显、typedForm、Composer状态和失败恢复。
- [x] 已编译主源码和资源并通过 199 项 JVM 测试。覆盖输入、表单、运行中追加、目录与快照断线恢复，详见 13.73、13.79、13.81。
- [ ] assembleDebug与真机smoke（需要用户或可用设备）；验证锁屏/后台/断网返回与多端作答。
- 完成条件：从发现到创建/plan/发送/steer/停止/审批问答/失败继续均在手机完成；Codex不回归。
- 建议提交：android OpenCode适配；文档记录真机结果和未测项。

### P6：Windows

- [x] 实现与Android同语义的runtime配置、Agent选择、typedForm、按钮状态和通知。
- [x] 主进程及 renderer 测试、类型检查、生产构建和输入性能复测通过，见 13.82、13.89。
- [x] 安装包已构建和校验。保留工作树中独立的 Markdown 路径改动，未随包分发。
- [ ] 新安装、覆盖升级和已安装 Electron 应用的前后台实测。
- 完成条件：桌面完整闭环、后台状态实时、无幽灵pending；给出实际产物与校验值。
- 建议提交：windows OpenCode适配（安装包不默认提交Git）。

### P7：Web

- [x] 先读本地Next.js对应指南，再同步API/目录/typedForm/Composer；不照搬不兼容的Windows环境访问。
- [x] 测浏览器刷新/多tab/模拟断网恢复及旧能力降级、类型检查与生产构建。
- 完成条件：Web完整闭环，与Windows/Android显示同一原生状态。
- 建议提交：web OpenCode适配。

### P8：联合验收、升级与回滚

- [x] 由 Web、Windows 静态页面和 Android JVM 客户端共用会话，交叉发送、追加、审批，回到原生工具后再接管。另测原生 TUI 和双进程边界。见 13.79、13.81、13.89。
- [x] 已运行 Codex 回归、联合回放、外发检查及凭据日志核对。范围和未通过的基线项见 13.79、13.88–13.90。
- [x] 已记录升级顺序。先更新 Server 和 Web，再更新 Connector 与客户端，确认来源后按需在 Connector 启用写入。没有执行生产发布。
- [x] 已记录停用和回滚步骤，并在隔离环境演练关闭及重新开启写入。实测会话和去重记录保留。没有降级生产组件或恢复真实数据库。
- [x] 已更新自托管升级说明、支持版本、限制、原生处理方式和 Windows 产物信息。
- [ ] 安装版 Windows、Android 真机、真实局域网和用户试用仍待验收。未通过这些项目之前仅提供测试包。
- 完成条件：功能/兼容/性能验收均有证据；用户确认试用结果后再考虑扩大版本/部署范围。
- 建议提交：验收与升级文档；推送/发布另按用户授权，不在计划阶段执行。

## 12. 已确认边界与待授权测试

2026-11-10用户已明确同意上一轮提出的三个边界，D1–D3锁定为首版范围，不再重复询问。D4只在真实实验前确认，不阻挡无模型的P0a/P1/P2；技术上能从代码/探针确定的路由和字段仍由实施者查清。

| 编号 | 状态 | 已确认约束或待办 |
| --- | --- | --- |
| D1 服务生命周期与版本（2026-11-11修订） | 已确认 | 兼容2.x复用优先；无服务再选本地/桌面/随包CLI启动，共享原生配置/会话，实时执行须同进程；2.2.5为基线不精确锁patch。不替换/停止外部服务或静默在线升级；启动器代码已实现 |
| D2 网络与来源 | 已确认 | OpenCode与Connector同机，每Connector一个OpenCode来源；三端需升级；TUI共享执行非排他，不保证控制独立进程 |
| D3 首版功能 | 已确认 | 完成第2.1节日用闭环；Goal、全量slash、@skill/文件补全、完整子任务终端后续单独规划 |
| D4 真实测试 | 本地隔离 CLI 与模拟模型已纳入计划 | 确认可用资源、模型/费用上限及Android真机安排；隔离由实施者准备验证。未授权时不做模型调用，不把未测功能标成端到端通过 |

已确认约束的具体含义：本期不能阻止原生TUI同时写入，也不保证控制独立进程执行；共享执行可能被用户显式停止。旧客户端OpenCode写入口会明确拒绝，需要升级或回原生处理。ACK通道、目录scope、特性头、source指纹等属于实施者技术责任，不新增成用户问答。日后若要改变D1–D3，先变更计划与验收，不在实现中悄悄扩大范围。

## 13. 计划审阅与进度记录

### 13.1 审阅问题

独立审阅应只读，不实施、不运行用户服务。至少回答：

1. 首版具体支持哪些能力、不支持什么？Codex受到什么影响？
2. 是否有一步把“已有opencode身份”误当作实现，或套用了旧V1/2.2.6接口？
3. 新建plan如何保证第一条输入就用对Agent？项目目录变化如何更新？
4. SSE没有replay/自动重连时，库存、历史、终态、审批如何补齐？哪次ACK后才算提交？
5. pending、steer、step与execution终态是否混淆？超时能否导致重复投递？
6. number/false/optional/条件/external如何处理？旧三端能否安全降级？
7. 数据来源、凭据、TUI并发、接管及停止服务的边界是否明确？
8. 每步是否有具体改动、测试、完成条件和提交边界？是否把未授权模型调用当作已批准？
9. 内存/队列/任务是否有界？是否会为全部会话常驻全文？
10. 哪些需要用户确认，哪些应由实现者查清？是否存在尚未裁决就会卡住实施的技术决策？

### 13.2 当前进度

| 项目 | 状态 | 证据/备注 |
| --- | --- | --- |
| 本地现状调研 | 已完成（只读） | 当前HEAD、Provider/RuntimeHost/RPC/同步/表单/三端入口与测试入口已核对 |
| 官方与参考实现核对 | 已完成 | 2.2.5 固定协议基线，2.2.6 桌面与随包 CLI 隔离实测 |
| 计划初稿及确认后修订 | 已完成 | D1–D3已确认；第11.1节细化交付/测试/提交顺序，D4仍单独授权 |
| 独立子代理审阅与复核 | 已完成（计划层面） | 架构/实施与无上下文10题读者审阅；两者复核均同意交用户确认，未发现新增P0a阻断；最后措辞建议已补齐 |
| P0a产品决策前置 | 已完成 | 用户已同意三个边界；技术任务见下一行 |
| P0a离线基础 | 已通过测试与阶段审阅 | 官方21路由/122 schema切片、合成fixture与fake transport；33 tests passed，Ruff通过；独立来源核对通过，未连接原生服务 |
| P1 | 协议与Server阶段完成，P1c已提交7367a938 | Agent/context目录、写入口门禁、typedForm、可靠notice及收尾见13.7–13.11；未实现OpenCode Provider或UI，不等于整项接入可用。P1a已记录Windows基线失败 |
| P2 | 已完成 | 读同步与投影见 13.63，原生链路和可见状态见 13.79、13.84 |
| P0b、P3 | 隔离验证通过 | 发现、启动、创建、控制、身份恢复、原生服务共存及门禁见 13.68–13.69、13.89 |
| P4 | 已完成 | 目录、审批、问答、附件和受支持的项目命令见 13.70–13.76 |
| P5、P6、P7 | 核心实现与隔离验证通过 | Android 全源码编译、JVM 网络层、Windows 静态 renderer、Web 生产构建。未做 APK 和设备安装实测 |
| P8 | 试用包已构建，稳定版待设备验收 | 联调、兼容性、资源和回退情况见 13.77 起。未启用日用写入或发布 |

### 13.3 审阅修订记录

审阅者：review_opencode_architecture（核对本地和固定官方源码）、review_opencode_reader（无对话上下文的10题读者测试）。两者均只读。首轮结论均为“架构可继续，但先修订关键边界；不能把计划当已验证实现”。

| 问题 | 级别 | 修订位置与处理 | 状态 |
| --- | --- | --- | --- |
| 首版整包/分阶段发布口径矛盾 | 高 | 2.1、11：稳定版整体验收，P2只读仅内部里程碑，最低附件/命令范围不可空置 | 已修订，复核认可 |
| P0全前置却包含需授权模型实验 | 高 | 10.1、11：拆P0a与P0b，无模型阶段不等待预算，真实写能力开放前需原生证据 | 已修订，复核认可 |
| notice普通通知被误当ingest ACK | 高 | 4、6.2、8、P1/P2：显式补同步支持、分单位checkpoint、部分ACK/rejected/崩溃和settled防重开测试 | 已修订，复核认可 |
| 无CAS却承诺不影响TUI；active被当跨进程事实 | 高 | 5.3、6.3、P0：同服务执行源范围、协作非排他、外部活动暂停控制、显式停止提示 | 已修订，复核认可 |
| 旧端未知卡片仍可能发空input | 高 | 7.3、P1：特性头按请求全写入口门禁，真实绑定/正常授权独立，旧端可读阻塞说明 | 已修订，复核认可 |
| 接管权属、持久化和取消语义不完整 | 高 | 5.3、P1/P3：Server授权与事实、同账号多端共享、AA创建默认、取消不自动停止/清队列 | 已修订，复核认可 |
| Agent上下文目录会与全局catalog键冲突 | 中 | 7.1、8、P1/P4：按请求查询、有界context缓存、TTL/显式刷新；不隐式改旧主键 | 已修订，复核认可 |
| 首条Agent应在P3已有保证而非等P4补救 | 中 | P3/P4：创建时agent/model传递前移，P4做动态目录/完整UI | 已修订，复核认可 |
| 无replay恢复事实不够具体 | 中 | 6.1/6.2：Session.Info outcome与busy/idle/updated短stamp；live事件与实验log区分 | 已修订，复核认可 |
| hidden≠inactive；global表单未定 | 中 | 7.2、P0：官方default处理验证、条件语义、global回原生，不传播敏感字段 | 已修订，复核认可 |
| 单项超限可无限快照循环；共享传输拖慢Codex | 中 | 9.1、10：超大项明确partial降级/停重试、dirty折叠、分批预算与联合负载 | 已修订，复核认可 |
| 未知版本只禁写但仍可能错误导入；用户被要求搭测试环境 | 中 | 5.2、10.1、D4：未知版本诊断限定；隔离由实施者准备，用户仅授权资源/预算 | 已修订，复核认可 |
| “表单v2”与typedForm v1名称冲突 | 低 | 7.2：统一为独立typedForm v1，不暗示升级Codex v1 | 已修订 |
| 复核补充：内容revision不等于请求先后；取消队列措辞 | 中/低 | 7.1/7.4采用本地requestGeneration，内容revision仅表示内容；5.3明确本期不新增队列管理UI | 已按复核建议补齐 |
| 复核补充：隐藏值仅UI不显示仍可能泄密 | 中 | 7.2明确敏感默认值不进notice/Server/客户端；无法安全表达条件的表单回原生处理 | 已按复核建议补齐 |

复核结论：两位审阅者均认为修订后可交用户确认，用户同意后可进入P0a；没有新增阻断P0a的架构问题。上述最后两条是复核提出的小幅补充，主代理已按建议写入。

以上是计划质量审阅，不是功能测试；P1仍须冻结可靠notice及特性头契约，P2须通过故障注入，P0b须获授权并验证真实行为后才能开放写能力。文档检查仅核对格式和路径，不删除任何尚未验证的限制。

### 13.4 用户确认后的计划变更（2026-11-10）

- 已接受：D1 attach-only、D2同机单来源及协作/升级限制、D3首版范围。
- 计划变化：删除反复确认D1–D3的前置等待；补第11.1节按交付单元执行的安排；P4拆四个独立可测/可提交单元，三端按Android→Windows→Web依次推进。
- 保持不变：2.2.5基线、Codex不回归、来源/ACK/幂等/内存约束、P0b授权门禁和P8稳定版验收；不增加托管进程、跨机直连或延后功能。
- 授权范围：本次修改仅为计划更新，未执行开发/安装/服务操作、模型调用、提交或推送。真实测试的资源/预算/真机安排到相应阶段再确认。

### 13.5 P0a 开发记录（2026-11-10）

- 用户后续明确授权按计划开发，每阶段完成后由子代理审阅确认；本阶段不安装/启动OpenCode，不读取主力服务注册/密钥，不调用模型。
- 产物：contracts/opencode/2.2.5/（固定源码切片、来源/MIT许可、事实与隔离/身份说明）；connector/tests/fixtures/opencode/2.2.5/；tests/opencode_fakes.py与test_opencode_protocol_fixtures.py。
- 关键修正：执行事件无executionID，文本part靠ordinal；模型目录为/api/model；interrupt resume为query；注册id是进程世代而非持久数据库身份。已据此修订第5/6节，不沿用猜测。
- 测试：仓库server/.venv Python3.13 conda-forge派生；33个离线测试通过、Ruff通过。首次运行遭遇旧系统pytest临时目录权限错误，改用工作区.cache内新GUID目录后通过，未更改用户目录ACL。
- 隔离：无真实服务/模型测试；未知版本、幂等、真实steer、来源连续性、MIME等均未宣称实测。既有三个Provider注册保持不变，未修改业务入口。
- 阶段审阅：review_opencode_p0a通过；独立核对tag、13个blob、切片和MIT，复跑测试/Ruff。阻断修订：来源世代变化时先隔离全部ingest而非只禁写；固定精确版本接受规则。另将hidden隔离要求从源码事实移到适配策略。
- 后续非阻断门禁：P2补事件payload/created/durable/version负例（含工具v2、reasoning、permission和终态竞态）；P2/P3按实际客户端序列化验证method/path/query值，非fixture自证；相应能力补model/agent更新与command fixture。当前来源内容由独立人工比对证明，后续建议可重现提取/内容摘要校验。
- 本阶段提交范围仅协议基线/离线测试/本计划；不含用户既有Markdown与.gitignore改动。

### 13.6 P1a工作记录及环境事件（2026-11-10）

- 未提交实现：可选catalog.agent、Agent目录模型/RPC/实例绑定、model上下文扩展（保留旧方法签名）、Server Connector/Session级目录转发、schema与Windows/Web生成类型；未注册OpenCode Provider，未连接OpenCode或调用模型。
- 已运行：Server新增目录/协议/配置回归64通过；Connector新目录/协议/控制/参数测试63通过；Windows/Web既有protocol生成与check通过。完整实例绑定回归在收集时缺asyncer，未宣称通过；Ruff提示6处导入排序，尚未修正。P1a尚未完成或审阅，全部代码保留为工作区改动。
- 环境事件：为补齐Connector回归依赖，主代理执行uv sync --locked --group dev --python E:/miniconda/python.exe，未预先检查UV_PROJECT_ENVIRONMENT。该继承变量实际指向C:/Users/admin/AppData/Roaming/Agents Anywhere/connector/.venv，导致uv尝试重建已安装应用环境，而非工作区环境。命令报Scripts目录被进程占用；立即只读检查发现Lib/site-packages已缺失，pyvenv.cfg与Scripts/python.exe仍在（原环境Python3.14），两个Python进程仍运行。
- 影响与当前动作：现有进程后续依赖加载可能失败；没有执行停止进程、删除会话数据库、修改密钥或服务注册记录的命令。已停止环境变更，不擅自修复主力环境。依赖目录可通过按应用原项目/锁文件重新安装恢复，但恢复目标、原版本和是否需重启须先核对并取得用户方向。
- 后续必须显式设置工作区内的新UV_PROJECT_ENVIRONMENT并验证绝对路径；不能再继承宿主应用的uv目标。先恢复环境事件，再继续P1a静态检查、补齐回归、子代理审阅和独立提交。
- 恢复授权与结果：用户已明确允许恢复。使用应用原resources/connector项目与uv.lock、原Python3.14.6和本地uv-cache离线恢复54包；没有换用仓库WIP或Python3.13。自身包安装因正在运行的anywhere-cli.exe占用而未完成，改在工作区新GUID staging安装同版本自身包，独立核对完整清单、入口和解释器后，只补6个缺失文件并替换自身RECORD（旧文件保存在staging/before-metadata/RECORD）。两个启动器均与原运行exe的SHA256相同，不覆盖运行exe。
- 恢复验证：54包pip check通过；2660个RECORD项逐一检查范围/存在/size/hash全部通过；原项目locked+offline sync dry-run报告Would make no changes；关键模块及Connector Provider导入通过。项目/锁文件/pyvenv.cfg/Python/运行启动器的恢复前后哈希不变，原3个进程PID仍在。未停止/重启应用或Connector；未做完整应用启动或业务端到端测试，不扩大健康结论。
- 恢复独立复核：review_connector_environment_recovery只读核验staging清单、解释器/入口/哈希、恢复文件与完整性脚本，结论通过、无阻断。保留事故记录，不用恢复结果掩盖原操作越界；从此开发uv命令必须显式指定并验证工作区环境。

### 13.7 P1a完成记录（2026-11-10）

- 交付：新增可选catalog.agent、Agent目录数据模型/RPC/实例绑定；model目录以独立context方法扩展，旧list_model_catalog签名与无上下文响应不变。Server新增Connector/Session目录API，沿用鉴权与真实runtime/session绑定，不采信caller伪造cwd/native ID，不写原全局catalog表。Agent能力只在该实例广告时继承，不给旧Codex凭空新增一行。
- 契约：Server模型生成JSON Schema和manifest，现有生成器生成Windows/Web类型；增加有效/无效Agent fixture和context说明。id/selectionId唯一性属于额外业务验证，不能把结构schema当成完整语义验证。三端尚未增加Agent UI；P4a再实现OpenCode目录/TTL/刷新与上下文校准。
- 隔离测试环境：工作区新建conda3.13派生的独立venv，包含asyncer等53个依赖；没有再次同步已部署环境。Connector仓库无uv.lock，未将依赖种子安装误称为仓库locked sync。后续测试的数据/附件/basetemp全部显式限定工作区。扩大回归的首轮旧附件用例曾写入默认测试路径C:/Users/admin/.agents-anywhere/attachments/sess_1/file_1-note.txt（合成hello内容）；发现后后续回归均改用工作区路径，不能宣称首轮全部数据隔离。
- 核心回归：Connector agent_catalog/runtime_protocol/runtime_instance_binding/runtime_control_v2/runtime_rpc_params共77通过（含新增旧Connector模型解析器忽略context扩展的用例）；Server agent_catalog/protocol_contracts/protocol_models/runtime_config/effective_capabilities/runtime_instances_lifecycle/runtime_instance_routing共103通过。均为离线/fake证据，不是原生OpenCode或完整Codex业务端到端验证。
- 扩大既有回归：Codex runtime/provider/notices、旧协议兼容、runtime supervisor、Connector runtime/storage共283通过、1跳过、7失败。7项全部用同一解释器在git archive HEAD副本独立复现：Windows斜杠断言、POSIX脚本/可执行权限、symlink权限、路径大小写、chmod 0600和文本CRLF长度/摘要假设。未修改这些无关测试/业务代码，不把它们报告为本次回归通过；后续Linux或跨平台测试整治仍需补证据。
- 契约/前端：protocol schema新鲜度和有效/无效fixture检查在Server回归内通过；Windows/Web protocol:check、TypeScript --noEmit及各自目录/实例/状态/inputRequest所选5文件回归通过。Runtime Control 2.0原始validator因旧schema文件CRLF导致manifest摘要不符，HEAD归档同样复现；首个失败文件转LF后的摘要与manifest一致，本阶段未改旧契约或伪称validator通过。
- 静态检查：Connector全部改动文件Ruff通过；Server相关文件除既有FastAPI B008风格及HEAD已存在的TRY004、两处BLE001和一处UP041外通过。新导入排序已修复，不对无关旧代码做批量自动修正。限定增量git diff --check通过。
- 子代理审阅：review_opencode_p1a通过；发现catalog.agent会话能力继承白名单遗漏，已修复并独立复跑。审阅者独立Server66测试、Connector35测试及新增兼容15测试通过；收尾复核不扩大为完整P1/P1b已完成。P4a必须再测错误context、跨项目缓存、迟到响应及本地generation，不能只以fake回显证明完整隔离。
- 未做：没有OpenCode Provider注册/服务连接、真实会话/模型/费用、客户端UI或Android构建、生产数据库测试、打包、部署、推送。保留用户原Markdown/文件面板/.gitignore改动，本阶段只暂存明确P1a路径。

### 13.8 P1b-1完成记录（2026-11-10）

- 交付：新增按请求的X-AA-Client-Features解析与OpenCode写门禁，冻结opencode-ui-v1及409/client_upgrade_required契约。合并重复HTTP头、限制1024 ASCII字节/32 token；未知合法token可忽略，非法/缺失声明对OpenCode拒绝，其他运行时不要求此声明。细节见runtime-protocol/client-features.md。
- 覆盖：创建绑定、创建即发送、send、steer、interrupt、启用/取消接管、selection、command、notice respond共10个写路由。正常鉴权/归属和真实实例绑定在先，检查绑定不启动runtime；caller自报runtime/cwd不能覆盖已绑定事实。读取、同步和AA元数据不要求声明。三端未完整适配，故没有提前给客户端加头。
- 测试：新增85项通过，含10路由真实拒绝、依赖准入、真实DeviceRuntimeService无激活/类型冲突、真实SessionRunService只读拒绝、原创建Body/OpenAPI和真实CORS middleware。准入测试替换业务handler，不当作原生E2E。收尾合跑门禁、Agent目录、协议、配置、能力及实例生命周期/路由共188通过；旧backend_mvp的session/takeover/interaction/command/steer选择集111通过、12跳过、120未选择。
- 检查与审阅：三个新增Python文件Ruff通过；限定增量diff --check通过。review_opencode_p1b_gate两轮只读审阅通过，独立85项通过；补充真实服务测试后复核无阻断。测试显式清除外部DB/Redis配置并使用工作区新GUID临时目录，没有运行uv或更改已部署环境。
- 边界：没有typedForm、可靠notice、Provider或UI交付，没有真实OpenCode/模型/生产数据库测试，没有部署/推送。完整P1尚未完成，下步P1b-2受限typedForm契约，再P1b-3可靠notice；继续保留用户原有改动。

### 13.9 P1b-2完成记录（2026-11-10）

- 交付：独立typedForm v1定义、答案模型与submit action helper；string/options按value、number/integer、boolean、多选、optional/required、前序when AND和defaults验证。false/0/[]不当缺失，未回答的eq/neq均false，inactive残留答案直接拒绝。Codex inputRequest v1及现有Notice容错模型未修改。
- 安全/边界：限制64字段/128选项、定义128KiB/答案64KiB UTF-8、有限安全数值；拒绝未知字段和隐藏/external原生定义，pattern仅解析锚定字符集合/长度语法，不运行任意远端正则。日期偏移和email边界经审阅发现并修正，补负例；Unicode按code point计数。投影器仍须先过滤hidden，helper不是redactor；global/hidden默认注入仍待P0b/P4b验证。
- 同源与契约：Server独立Pydantic模块仅依赖标准库/已有Pydantic；小生成器确定性复制到Connector并标记LF来源摘要，禁止跨导入Server。现有exporter和两端生成器产出独立schema/TS，未手改生成类型。共享76组语义案例（17有效、33答案负例、26定义负例）与形状fixture分开，明确schema/TS不执行全部条件语义。说明见runtime-protocol/typed-form.md。
- 测试：Server表单双模块/协议211通过（含独立模块导入和新鲜度）；加门禁/目录/配置/实例/能力回归共375通过。独立Connector解释器的新表单、旧协议、实例控制/目录/Codex通知共202通过；Codex新建/发送/steer/interrupt/failed定向回归29通过、143未选择。均为离线/fake，不宣称原生执行验证。
- 前端/维护：Windows/Web分别16/17项旧inputRequest解析器、notice阻塞和状态回归通过；协议generate/check及TypeScript --noEmit均通过。旧解析器对共享typedForm fixture返回null，只证明不误认旧问答，非完整旧UI验收。新增匹配相关路径的typed-form-contract CI，检查生成Python/双模块/协议新鲜度，固定实际Pydantic生成基线2.14.1；已核对最小依赖（含conftest所需httpx），未推送故无hosted CI结果，不把本地通过当CI通过。
- 审阅/检查：review_opencode_p1b_gate预审及实现/收尾审阅通过，无剩余阻断；独立Server211、Connector77通过。新增Python及生成模块Ruff、限定diff检查通过。不含主力环境变更、原生/模型调用、Android构建、完整wheel/安装包或部署/推送；用户原Markdown/文件面板/.gitignore改动保留。
- 下一步：P1b-3先冻结可靠notice的真实ACK边界。现有Server notice是RuntimeLive非持久事实，broker也是临时通道；不能把新的ingest ACK写成“已落库”。须设计apply/publish确认、Connector有序checkpoint/settled恢复、部分rejected与迟到open防重开，再测试/审阅/独立提交，完成完整P1后才能进入P2。

### 13.10 P1b-3完成记录（2026-11-10）

- 用户要求持续按计划推进，不再每个交付单元停下等待“继续”；仍按实现→测试→子代理审阅/修正→文档→独立提交，D4真实测试及部署/推送权限不扩大。
- 设计冻结：独立Connector可靠notice v1 HTTP/Host通道，严格逐项匹配ACK；Server是受序发布确认而非通知落库/客户端送达。随机live lease、同lease revision/digest/settled guard；缺失/过期/Redis run_id变化先拒绝旧data，新lease必须原生完整校准。Redis document+lock双WATCH、guard+PUBLISH同EXEC；本地单进程保留失败发布的watermark供同revision重播。详见runtime-protocol/notice-delivery.md。
- 有界恢复：Server lease TTL/每会话身份上限与本地scope上限；Connector一个原子KV文档保存最新意图，ACK精确CAS确认，持久settled身份与revision跨lease保留。原生pending校准失败不得drain，空baseline也必须携带scope/lease并由后续客户端整体替换。身份满时显式降级，不自动换namespace或无界重试；不承诺任意KV丢失后永久防重开。
- 最终测试：Server新增45项通过；与门禁/目录/typedForm/协议/配置/实例/能力/ingress/Redis基础及共享状态共13模块455项通过。含真实HTTP鉴权/真实timeline fence、模拟双worker、Redis恢复旧doc新epoch、预检/WATCH/EXEC间失效、同WATCH连接读取run_id、锁丢失、Redis失败、partial ACK与旧OpenCode旁路拒绝。Connector新78项；主代理合跑notice/旧ingest/Host/实例/协议/Codex通知/控制/参数/目录9模块173通过，Codex runtime创建/start_turn/steer/interrupt/failed选择集33通过、139未选择。实现者另跑含storage/server_rpc的9模块146通过（组合不同，不相加冒充独立总数）。均为离线/fake，不是原生OpenCode E2E。
- 审阅修正：review_opencode_p1b_gate发现并复核修正Redis AOF恢复epoch与WATCH前竞态、真实session绑定校验前进入有副作用fence、旧OpenCode旁路、跨lease压缩丢revision/settled、磁盘失败未fail-closed和superseded误确认；Host新方法keyword-only与既有接口测试冲突已修。最终文件级复核通过，无剩余阻断；独立Connector173、CI对应Server四模块80通过，新Server模块Ruff通过。已知旧Host显式return None的Ruff RET501不捎改。
- 维护与范围：Server新模块在server工作目录下Ruff通过，Connector新模块和限定diff检查通过；生成独立Connector wire schemas/共享Unicode packet并检查新鲜度。新增notice-delivery CI分别装配明确workspace环境，固定Server Pydantic2.14.1以检查精确schema；未推送、未运行hosted CI，不将其配置当已通过。未改Codex普通通知/宽松ingest队列，不含主力环境、真实服务/模型、Android/Windows/Web UI、打包、部署或推送；用户原文件修改保留。
- P1收尾只读审计：Agent selection缺catalog.agent准入；新context model响应未校验实际runtime/instance；管理统计仍固定三运行时；OpenCode接管通知与旧卡片降级验收需明确P1/P3边界。可靠notice过审提交后逐项收尾，不把Provider/原生交互未实现算已交付。

### 13.11 P1c完成记录（2026-11-10）

- 先补SessionRunService对agent→catalog.agent的supported/available/allowed准入，拒绝时不启动Runtime/不发selection RPC；旧Codex未选agent路径不新增要求。
- 对OpenCode和新context model目录响应验证实际runtime/runtimeId及已请求的cwd/session context；旧无context Codex响应缺runtimeId继续兼容。以错类型/错实例/错context/缺字段负例验证，不靠fake简单回显。
- 管理统计按实际runtime维度聚合，OpenCode/未知值可见，保持旧三运行时零值与每设备/type去重，不引入per-user列/DB迁移；快照版本提升并测试重算。
- 接管边界：P1冻结复用session.takeover.set、真实归属/feature头准入与取消不自动stop/清inbox；目前旧helper仅同步Codex。P3须实现OpenCode Provider持久授权、Server→Connector ACK/撤销拒写及重连恢复，写能力开放前测试；本阶段不虚构已有Connector enforcement。
- 降级边界：旧端不能声明opencode-ui-v1，故即使把typedForm当普通卡片误发空input，也在真实Server入口409拒绝且不触及Provider。P1b覆盖全部写入口/CORS及旧解析器不误认；完整Android/Windows/Web旧卡片标题/正文/阻塞交互与空baseline竞态仍在P5–P7验收，不把parser返回null当完整UI验收。
- 已完成上述三项实现。runtime-protocol/context-catalogs.md同步严格返回绑定：显式cwd、OpenCode模型和全部Agent新入口验证runtime/runtimeId/context；public context精确回显请求字符串，路径仅缓存内部规范化。旧无context非OpenCode模型路径继续兼容缺runtimeId响应。
- 主代理扩大Server回归：14模块487项通过（目录/门禁/notice/typedForm/协议/配置/能力/实例/共享状态/Redis/新旧管理统计）；旧backend_mvp会话/接管/交互/命令/steer定向111通过、12跳过、120未选择。Connector目录/协议/实例/控制/参数/Codex通知及完整Codex runtime合跑251通过、1失败；失败是旧Windows附件路径反斜杠与POSIX断言不符，同P1a已在HEAD归档复现的基线，不改无关代码。
- 独立审阅review_opencode_p1b_gate通过，无剩余阻断；独立目录+门禁135、管理统计9、旧目录/selection API11通过。审阅发现的上下文协议文档漂移已修正并复核；无cwd session/Connector额外边界建议留P4上下文实现测试。
- 静态检查：新测试Ruff和限定diff检查通过；API/旧服务文件仍有HEAD已有的FastAPI B008、sessions I001/BLE001/UP041及dashboard FURB162告警，不宣称全文件零告警、不捎带清理。使用工作区解释器与独立临时测试数据，清空外部DB/Redis；主代理扩大合跑显式设置工作区TEMP/TMP，独立审阅部分模板数据库仍用系统私有临时目录，均非生产数据库。没有uv、主力环境修改、真实服务/模型、UI构建、部署或推送。
- P1协议与Server收尾完成后继续P2只读Provider；OpenCode原生接管执行/三端UI和D4限制保持上述边界。

### 13.12 P2a完成记录（2026-11-10）

- 拆分原因：P2涉及发现/传输、身份/Provider、同步三组独立风险，先交付未注册的只读薄客户端，再逐步接入；每个子单元仍实现→测试→独立审阅→文档→提交，不以P2a通过冒充整个P2。
- P2a：按固定官方Service契约有界读取指定注册文件（默认XDG_STATE_HOME/opencode/service.json或用户.local/state），只允许本机回环HTTP(S)，不猜端口；注册password仅本地短期使用，公开配置仅passwordEnv引用。用/api/info匹配pid/声明版本，精确2.2.5才允许后续导入，其他仅诊断；不执行ensure/stop或进程信号。
- REST/SSE：只读GET、禁环境代理/重定向、origin固定、响应/错误/帧上限、结构化脱敏错误；验证真实序列化的路由/游标、逐字节Unicode/CRLF、断开/取消/超限与关闭资源。测试用注入transport，不访问用户服务或模型。
- 后续P2b必须将持久source generation参与AA session/条目身份，Host绑定sourceNamespace只用于可靠notice实际scope，不拿注册id/pid/port当持久数据库指纹；P2c先补OpenCode opt-in严格ingest回执，旧宽松2xx不能直接推进meta/state/timeline/inventory checkpoint。以上是实施约束，尚未实现或验收。
- 交付：新增opencode/endpoint、discovery、client、events、errors模块，包含指定注册文件读取、环境secret引用、健康匹配、分页GET和live SSE；公开行为/实际预算见runtime-protocol/opencode-transport.md。默认JSON8MiB、SSE帧2MiB、JSON深度128、URL64KiB/128查询项、1000页/100000项；历史按页yield不累计全文。
- 验证：主代理及独立审阅P0+P2a四模块269项通过（本阶段新增236）；6模块/3测试Ruff通过。实际客户端序列化对照固定OpenAPI及14条GET fixture；包含分页失败/循环/预算、逐字节Unicode/CRLF、EOF/取消、响应关闭OSError/HTTP异常、代理/重定向、错误体零读取及异常链检查。UNC/device预拒绝与stat→opened-handle替换不read/关闭已补正式测试。
- 审阅修正：review_opencode_p1b_gate发现并复核修正非法authority后缀、异常上下文保留密码、凭据lone surrogate、UNC/device文件路径、查询编码预算、下一cursor非法/超限、分页中途失败及close错误回收。最终实现与增量测试均通过，无剩余阻断。旧核心四模块35通过；另一个含旧CodexProvider组合52通过/1跳过/4失败，为P1a已记录的Windows shell执行/权限/symlink/大小写基线，相关旧Provider/默认注册相对HEAD零差异。
- 边界：未注册Provider、未发布库存/状态、未读取用户真实注册/密钥、未运行真实OpenCode/模型/uv，未构建UI/部署/推送。session分页结束仅证明传输完整，原生archived/parentID默认过滤和完整库存ACK仍由P2c核验；未把fake通过写成原生兼容性结论。保留用户既有改动及未归属临时目录，不混入提交。

### 13.13 P2b完成记录

- 交付内部Provider、静态非秘密配置、资源声明、attach生命周期和持久source身份；默认Provider注册推迟到P2c只读同步闭环完成，当前不对外广告半成品。配置验证只检查形状/安全参数，不消费来源确认、不探测/启动原生进程。
- source身份在传入的实例KV中单文档保存固定owner、随机generation、最多8个已ACK的原生id+created锚点、pending challenge及最近消费回执。Supervisor传create_runtime前绑定已有RuntimeConfig.runtime_id，避免读取迁移自legacy KV的其他实例身份；不强转具体Host或拿可变session_namespace当owner。
- 启动及连接世代变化先隔离，完整KV经所有锚点校准后至少一匹配且无明确冲突才延续；401/超时/非法响应不是404。首次、空/坏source字段或owner不匹配只允许显式new；整个共享KV不可读/写失败则阻断且不覆盖其他数据。逻辑来源变化只允许new；全部锚点消失/空锚点需continue或new。
- 确认入口复用静态配置sourceDecision(none/continue/new)+sourceConfirmation，challenge在现有runtime错误说明中显示，绑定owner/旧generation/当前目标/nonce；同token同action重试不再次换代，旧token不能授权未来变更。首次消费后首次完整库存ACK前可幂等续接，已ACK空库在下次冷启动仍需重新确认。成功落盘后才允许来源发布；密码轮换不自动换generation。
- Windows/Web现有通用schema配置可操作确认字段；Android当前仅渲染少量专用字段，P5须补通用字段/错误详情，P2内部可先从桌面配置。首次绑定多一次明确确认，是现有身份保护的实现步骤，不改变D1–D3范围。
- 测试：只用fake transport/锚点和独立KV；覆盖首次/重启/删锚点/冲突/401/密码轮换/目标变更、消费与落盘崩溃、旧token/跨实例/坏KV、generation fence、只关自身资源和旧Supervisor/Provider回归。P2c再实现所有发布/ACK及notice权威baseline；本步不以健康探针通过代替同步验收。
- 实现：内部Provider/schema/attach、单文档来源身份及实例绑定。停止请求在等待连接I/O前立即fence，迟到探针不能恢复已停止身份；关闭异常不吞掉原始来源确认提示。首版single/max=1在配置实例准入即阻断discovery/manual别名，静态claims另覆盖同逻辑来源/可规范化endpoint，不为声明资源擅自探测服务。
- 主代理组合回归：P0/P2a、identity、Provider和Supervisor七模块397 passed；相关旧九模块233 passed /2 skipped /5 deselected。五项为既有Windows限制：两个POSIX shell可执行检查、两个无符号链接权限检查、一个Codex路径大小写精确断言，均在未修改Provider直接路径失败；未更改/掩盖其实现。身份模块63项，含原子写已落盘但本地回执丢失的恢复测试；新模块Ruff通过。
- 独立审阅发现停止/启动失败的清理await若被取消会丢客户端所有权，已修正为runtime保有的shield关闭任务：调用方取消仍继续关闭，重试stop或新start先join同一清理，任务完成才释放引用，不记录可能敏感的关闭异常。两种取消路径均有新增测试；独立复核397项通过，最终审阅通过，本提交交付。
- 边界：未默认注册OpenCode、未发布库存/会话/notice、未操作真实原生服务或模型；P2c正在另一个工作单元补严格ACK，不能以本提交验证替代完整同步或日用验收。

### 13.14 P2c分解与进度（实施中）

- P2c-1：独立可选strict ingest HTTP入口与Host回调，沿用Server已有accepted计数+rejected(index/method/code)响应，不改旧Codex/Claude/Dsh宽松队列语义。仅OpenCode使用、批次不合并不重排；完整校验分区后返回逐单位receipt。坏JSON/假200/计数不符/重复或错位index/method不得推进任何checkpoint；合法部分拒绝只允许推进被明确接受的单位。
- 严格入口限制100项/512KiB/JSON深度128；请求在await前冻结，HTTP响应有界，401最多共用刷新一次后重试，网络/5xx/取消不自行重放。Host强制实例绑定，并对自定义callback再次验证回执；notice仍走已有独立lease通道，不能混入旧notice.upsert。
- P2c-2：可选权威notice snapshot方法/RPC，保留scope+lease+完整pending列表（含空），不依赖首条upsert建立generation，也不在admit/reset时清旧卡；客户端原子消费留P5–P7。
- P2c-3：库存/历史/状态投影与有界事件窗口/恢复调度，所有meta/state/timeline/inventory按strict receipt分单位ACK后更新generation隔离的checkpoint；pending notice先原生校准再通过可靠通道发布。完成断线/部分失败/超大项退化/资源预算测试并审阅后才默认注册Provider。
- P2c-1/2已完成；P2c-3尚非完成或原生实测结论，不启动真实OpenCode、不调用模型、不部署/推送。
- P2c-1已本地提交`cf45b7e9`。P2c-2只读快照等待当前意图ACK，不因读取触发换lease/flush；Server在同session锁下验证当前lease/epoch与原始pending digest，保留兼容notices字段及独立authority envelope，完成记录见13.15。
- P2c-1最终验证：新增严格receipt/HTTP模块和Host/Backend接线，逐项假200/索引/部分拒绝/控制字段/预算/无自动重放/刷新/取消清理/回调复核用例73项通过；扩大到OpenCode全部离线、RuntimeControl、Codex notice、Dsh events、实例Host与旧队列共16模块638 passed。新增模块及Host/实例层Ruff通过；client.py有6条HEAD原有异常处理lint，已用git show HEAD管道对照，本单元不扩大改动修无关代码。
- P2c-1独立审阅修正：拒绝非identity响应编码后再读取，防先解压大chunk；托管一次HTTP请求/响应的shield任务覆盖共享响应close，取消caller无ACK且不触发401刷新/重发，后续请求/Backend退出先join，不累积无限在途任务；原始stream/close/auth异常统一脱敏。明确HTTP60秒为现有分操作timeout，不冒充总时长上限。独立12模块515 passed及额外重复取消探针通过，最终审阅通过、本提交交付。Server wire与旧宽松队列未修改；ACK不等于每类数据已数据库提交。
- P2c-2审阅前置：权威baseline除scope/lease/完整pending列表还需有界notice revision/settled水位，防同lease迟到open重开；须从同一持久校准视图原子生成，pending与非settled水位一一对应。settled sticky、超限拒绝而非截断，三端合并不得用迟到snapshot覆盖更高revision；旧方法默认None，失败不伪造complete空列表。

### 13.15 P2c-2完成记录

- 交付：可选`get_session_notice_snapshot`、outbox原子权威视图、实例/RPC严格绑定，以及Server两条读取API的`noticeSnapshot` envelope。保留旧notices列表；新方法默认None，旧Runtime无需实现。scope+lease+complete pending（含空）+revision/settled水位不依赖首条事件才能建立baseline。详见runtime-protocol/notice-snapshot.md。
- 读取条件：必须原生校准且全部当前意图ACK；dirty/在途/断线/冷启动只返回not-ready，读取不fence、不换lease、不flush。压缩与重启保留settled事实；pending和水位在同一持久视图锁下复制，512 pending/4608水位/每项128KiB/总8MiB/depth128，超限显式失败而非截断成complete。
- Server核验：先按真实session归属绑定，读同session锁；每个当前guard的revision/settled必须完全相同，pending原始JSON digest必须同已ACK内容，跨lease已压缩settled事实可无当前guard。Redis document+lock WATCH、同连接run_id和只读PING EXEC，不创建/续期lease或触发写缓冲flush。旧租约/缺失/过期/竞态/后端故障不伪造complete空baseline；快照主API可返回null，独立notices API明确失败。
- 审阅修正：JSON错误在handler外抛出，不保留含原始远端payload的异常context/cause；Server对NoticeIn补默认字段后的公开envelope再次跑完整合同及预算，防原始恰128KiB而公开body超限。单元覆盖raw/public边界、取消不吞掉、旧RPC兼容、未ACK/迟到ACK、同lease迟到open/水位遗漏、lease重置/Redis epoch与锁丢失、空baseline和容量。
- 主代理验证：Connector新增snapshot36项，扩大到全部OpenCode离线及notice/strict/实例/旧协议/Codex控制/目录/队列共16模块641 passed；Server新增snapshot24项，与notice/协议/客户端门禁/配置/共享状态/ingress/Redis共9模块245 passed。均隔离fake/私有KV/SQLite，不是原生或UI验收。
- 独立review_opencode_p1b_gate最终审阅通过，无剩余阻断；独立Connector11模块281 passed、Server7模块140 passed，相关Ruff及生成副本--check通过。两组合不合并冒充唯一总数。主代理新增模块/模型/协议Ruff通过；旧sessions.py的107 B008/2 BLE001/I001/UP041与HEAD逐code对照数量一致，不捎改既有lint。
- 维护：独立标准库validator确定性生成到Connector；更新notice-delivery CI检查副本及两边新测试，未推送/未跑hosted CI。现有协议export及Windows/Web generate/check通过，双端TypeScript --noEmit通过；仅生成类型，不改UI行为，没有打包/部署/真实服务/模型调用。文档协作的边界/读者核验用于完成记录，Python均用明确隔离解释器；用户原改动保留。
- 下一步继续P2c-3；先冻结原生REST envelope解包/完整库存过滤及投影，再接有界事件/ACK恢复和默认注册。核对固定OpenAPI时发现内部来源锚点探针fake返回裸Session.Info而真实HTTP是data envelope，P2c-3首单元补此边界，不能直接把fake通过当真实可接续。

### 13.16 P2c-3 REST边界修正完成记录

- 实际缺陷：来源连续性探针收到真实HTTP的`{data: Session.Info}`，旧fake却返回裸Info，掩盖冷启动无法接续的问题。现在只解包合法data对象，裸对象/缺失/多余顶层字段明确失败；仍只把原生404当锚点不存在，401/5xx不转成新来源。
- 分页：固定SessionsResponse/SessionMessagesResponse允许cursor.next省略或null，两者均为合法终页。所有提供的next/previous仍验证形状和预算，未知字段/错误拼写不误判结束；URL预算、循环游标和跨页上限保留。
- 证据：补固定groups/session.ts、handlers/session.ts、core/session.ts facade、core/session/store.ts的path/blob；reviewer独立核实handler→facade→store不在archived/parentID省略时加默认过滤。当前client不加location/project过滤，包含归档与子会话。但业务完整库存仍须从无外部cursor开始、校准SSE窗口并全部发布ACK，不能由单独分页结束代替。
- 验证：主代理16模块657 passed；独立review_opencode_p1b_gate 14模块644 passed，5个修改Python文件Ruff通过，最终审阅无阻断。冷启动改用真实shape的固定HTTP fixture；新增非法envelope和两种分页的三类终页编码/无过滤检查。不合并两组重叠测试为唯一总数；均为离线证据。
- P2c-3后续按可独立测试边界分步：先实现有界白名单会话/状态及历史投影，再实现事件窗口/恢复调度和strict ACK checkpoint，接原生pending可靠校准，最后过全门禁才注册Provider。每单元照常实现→测试→子代理审阅→更新记录→独立提交，不把小修或纯投影标成完整同步。
- 边界：没有启动真实OpenCode/模型/uv、没有部署/推送，也没有改旧Provider行为；保留用户Markdown路径等既有改动。下一单元正在实现纯会话/状态投影，不在本次REST提交中混入。

### 13.17 P2c-3会话/状态纯投影完成记录

- 新增sessions.py/state.py及独立测试：只从内层Session.Info抽取会话/父子/归档/cwd/Agent/模型tuple和短stamp白名单，不透传metadata、permissions或凭据。来源身份每次经current generation校验；UTC排序取原生updated，内容digest不是可排序revision或发布ACK。详见runtime-protocol/opencode-projection.md。
- 状态必须有完整active/inbox/blocking-pending且稳定窗口证据才可判断；阻塞→运行→队列优先，历史失败不能压掉新busy或待处理消息。active仅所选进程，空active不证明完成。无法证明时disconnected/uncertain，不伪造turn/executionID；失败用固定脱敏摘要，后续接线不得靠error永久禁发。
- 独立审阅修正：busy==idle的同毫秒歧义在无更强运行/队列/阻塞事实时保持unknown；合法多行title独立允许LF/CR/TAB，不放宽ID规则。activityCalibrated与stateCalibrated分离，不因读完REST就宣称终态已证实。
- 主代理新增62项；连同全部OpenCode离线、notice/strict/实例/旧协议/Codex控制/目录/队列共17模块719 passed，3文件Ruff通过。独立review_opencode_p1b_gate 15模块706 passed及3文件Ruff通过，最终审阅无剩余阻断，文档调用方责任/限制已核验；两组不合计为唯一总数。本提交交付纯投影，不以单测代替同步或原生验收。
- 后续接线约束：原生模型目录/actions必须复用无歧义tuple encoder，不把Agent当permission；parser按schema允许fractional时间，而来源anchor store目前只接受int created，接线前明确解决，不可int截断。投影前校验不代替发布前/ACK后fence。
- 本单元未接运行时/网络/发布/checkpoint，未默认注册Provider、未调用模型；尚未完成时间线/事件恢复/原生pending可靠校准与只读闭环。继续按单元审阅提交，不宣称OpenCode已可用。

### 13.18 P2c-3锚点number时间戳完成记录

- 解决13.17明确的接线差异：来源anchor按官方number形状保留fractional created，有限非负且不超过JSsafe；不int截断、不epsilon比较，不把1000.125与1000/1000.126认作同锚点。PID仍用原整数校验，非finite/bool/巨大数明确拒绝，失败探针不当404或自动接续。
- KV version2明确扩展数值类型；合法v1整型anchor读取不写，下一次正常生命周期持久化时迁移，保留generation/库存ACK/原锚点/来源确认事实。v1夹带fractional仍非法；迁移写失败fence并保持旧落盘数据，不授权后续发布。旧版本回滚读不懂v2时保持原有fail-closed来源确认流程，不自动导入旧namespace。
- 主代理新增20项：真实JsonKV fractional冷启往返、细小差异/整数截断不匹配、整数与等值float、v1无构造写迁移/失败/非法值、PID整数约束；18模块739 passed，3文件Ruff通过。opencode_source_identity独立3模块145 passed、3文件Ruff check/format通过；额外核验float边界、v1待确认challenge/未ACK回执迁移兼容，最终审阅无阻断。本提交交付；两组不合计为唯一总数。
- 仅来源连续性基础修正，未接timeline/发布/默认Provider，不是原生服务兼容性证明。时间线前置源码核验还发现text/reasoning ordinal是按类型独立计数，不能直接用history全局数组index；将在下一单元记录固定证据并测试混合顺序，避免历史与实时消息重复。

### 13.19 P2c-3时间线纯投影完成记录

- 新增timeline.py和测试，不接Runtime/事件消费/网络/ACK/checkpoint/cache；按AA session（含来源generation）+native messageID+kind+按类型ordinal/toolID生成条目，不按文本去重、不伪造turn/execution。显式隐藏assistant根卡，支持新revision重试后清旧错误卡。
- 固定源码复核：publish-llm-event的text/reasoning各自fragments计数；message-updater共同push，projector/history使用全局数据库part顺序。两种ordinal不是一回事。主代理与reviewer只读核验6份固定blob并录sources/facts；重复toolID虽被正常publisher拒绝，但REST/旧改写历史无唯一约束，投影明确报错而非折叠覆盖。
- 交付文本/思考/通用工具四态、system/synthetic/skill正文、idle/选择/compact标记；步骤/历史idle不推导当前会话终态。只保留业务正文/工具输入与文本输出，不传native metadata/原始错误body；文件仅有限描述，不输出base64/source路径/工具URI，不自动抓取。shell目前明确partial降级，未谎称完整command结果。
- 预算：1024parts+1根；content96KiB、完整item128KiB、完整message2MiB（含source/metadata开销）、depth128/65536 JSON节点、128附件描述。超大单项同ID占位；aggregate/count/未知类型显式partial根，不截断成complete、不生成同批重复root。complete只代表表示完整，不代表分页/原生执行/校准/ACK或删除许可。
- 审阅修正：time.streamed只代表response text结束，早于工具settlement；验证该时间并将text/reasoning投影done，工具仍按自身state独立运行，绝不结束会话。补固定runner/step.ts blob及streamed+running-tool/非法时间用例。更早的单独text.ended比未streamed历史状态更强，后续live adapter须保留该事实，不盲目以弱快照回退。
- review_opencode_p1b_gate最终审阅通过，独立最终17模块782 passed、2文件Ruff通过，另核验streamed=0和128/129附件边界。按提醒补正式附件计数边界测试；超量附件且正文为空时给可见固定占位，避免仅机器gap被空正文过滤丢失。所有partial仍须后续发布/UI保留展示，不等于文件传输已完成。
- 主代理最终新增56项（混合part身份、错误恢复、预算、身份键/损坏JSON/depth/节点/streamed/附件边界），19模块795 passed、2文件Ruff通过；独立与主代理测试重叠，不合计为唯一总数。本提交交付纯投影，不标完整P2c-3或原生验收。
- 后续接线必须持久稳定order槽位/单调revision，不能把变长旧message的数组index当跨message游标；发布前/ACK后fence、旧root/part回收、超限冷却及显式刷新仍由调度器实现。本单元不以partial函数通过代替完整只读同步或原生验收。

### 13.20 P2c-3有界事件校准窗口完成记录

- 目标：同步引擎接线前先交付可独立故障注入的live-only窗口；单runtime最多2048事件/16MiB，每事件2MiB，dirty会话1024、在途会话校准ticket最多32。只保留有界事件与dirty提示，不造replay游标或无限会话版本表。
- 生命周期：建立订阅后才允许取校准ticket；断线/重连/来源重置使旧ticket全部失效。每会话ticket在该会话新事件、同scope新读取或ticket LRU驱逐后无效；库存ticket在任意事件后无效，不能用旧快照或迟到ACK清掉新dirty。消费队列不代表同步完成。
- 超限/未知全局事件：清受影响窗口并提升为runtime级重新校准，不能静默丢终态再标complete。不同会话事件不无故废弃另一会话ticket；不为已清会话留下无限版本/tombstone。完成方法只清窗口dirty，仍须调用方先完成原生读取、receipt ACK与持久fence。
- 测试门禁：事件数/字节/单项上限、dirty折叠/最多32ticket、会话局部与库存全局失效、旧ticket ABA/重连/消费不清dirty、坏JSON脱敏、队列可回收；完成后独立审阅及提交。本单元不接真实SSE/Provider、不宣称ACK/checkpoint闭环。
- 实现：window.py同步类按对象identity匹配ticket；同scope读取替换及LRU驱逐使旧ACK无效，不保留clean会话无限版本表。队列和dirty溢出明确提升full rebase，pop只释放window拥有的字节，不清dirty；坏JSON/scope清窗口并固定异常脱敏。详见runtime-protocol/opencode-projection.md的调用契约。
- 主代理窗口新增75项，扩大20模块870 passed，2文件Ruff通过。独立review_opencode_p1b_gate首轮18模块857 passed、2文件Ruff通过，未发现迟到ACK/预算/资源回收阻断；两组不合计唯一总数。审阅补清调用责任：runtime_dirty只表示full rebase，False不证明会话clean；32ticket不限制已驱逐ticket对应外部I/O，调度器另设并发；pop出的对象由consumer拥有，异步处理须同时捕获并复核window epoch和source，不能仅查持久generation。
- 窗口不是receipt、replay或完整库存证明；发布前/ACK后及KV提交前仍须校验source和窗口。无后台任务/网络/Provider注册，不影响旧Runtime。下一步接单会话原生读取→strict publication→分单位checkpoint，之后再补全量库存/实时恢复调度及pending notice；未部署/推送/启动真实服务或模型。
- 独立最终确认无剩余阻断；新增local dirty断言后的75项与Ruff再次通过。额外固定种子20,000步交错状态机探针通过，仅为补充证据，不当作新增20,000项正式用例。本提交交付窗口单元。

### 13.21 P2c-3单会话读取与严格ACK接线完成记录

- 目标：内部SessionReconciler把既有client/window/source/meta/state接起来；在已建立的订阅窗口内读取detail→active→inbox→permission→form，任一await后的旧ticket/source不得继续发布或清dirty。只有完整且scope正确的读取才设置activityCalibrated；不假造HTTP多请求原子性，不把active空集当执行完成。
- 发布：meta/source/state使用固定统一wire字段，经Host严格通道、冻结请求、完整逐项receipt验证；每runtime串行校准/发布，不借旧scanner的宽松队列。meta ACK可记source anchor，state拒绝不能被meta成功掩盖。不发turnEnded、不做写操作、不默认注册Provider。
- 持久化：generation隔离的单文档journal先存当前待发送digest意图，完整receipt验证后只提交accepted单位的digest。最多1024会话、文档1MiB，仅保留方法/digest/随机attempt和AA会话哈希，不存正文/事件/凭据。只可LRU回收无pending的旧事实，pending满则明确拒绝；坏KV或落盘失败fence。重启/重连必须重新读原生并发布当前投影，不用旧ACK跳过校准或自动重放旧payload。
- 完成边界：返回的ack只覆盖meta/source/state，不调用window.mark_session_reconciled；timeline和notice尚未接线，不能提前清整个会话dirty或宣称P2c-3完成。后续调度器再统一完成pending/timeline/库存、退化冷却和Provider注册门禁。
- 测试：固定HTTP fixture与fake Host/KV，覆盖部分拒绝/坏receipt/网络取消/ACK与KV间崩溃、每个await处事件或source reset、跨scope/坏envelope/空集语义、pending预算/clean LRU与重启不重放；每单元独立审阅后提交。
- 接线交叉核验发现下一门禁：Server目前按connector+runtimeId+external_session_id优先解析别名，来源generation派生的新AA ID仍可能因native ID复用而折叠进旧会话。当前Provider未启用，先完成本单元审阅；随后独立修正OpenCode的严格AA身份解析并保留旧Runtime的platform/takeover/别名规则，补跨generation回归后才允许启用。不能仅凭Connector身份哈希声称Server已隔离。
- 交付SessionReconciler与ProjectionCheckpointStore，接固定HTTP只读事实→window/source fence→冻结3项strict Host发布→完整receipt校验→accepted digest落盘。meta ACK后记锚点；新assert_anchor在发布前检查已有anchor，不存未ACK事实，发现同ID创建时间变化先隔离。原生schema明确msg_/frm_/per前缀；未使用表单正文不冒充完整schema校验。
- 主代理新增125项，22模块995 passed，5文件Ruff check/format通过；独立review_opencode_p1b_gate 19模块1068 passed、5文件Ruff通过，额外5个锁等待/取消/真实null KV字节不变探针通过。组合不同且有重叠，不相加为唯一总数。独立最终无代码阻断；按读者审阅收窄文档开头纯函数范围，明确coordinator有发布/落盘但尚未接Runtime启动。详见runtime-protocol/opencode-projection.md。
- 审阅修正：真实JsonKV的owned null与缺失用sentinel区分，不覆盖坏entry；msg_/frm_按固定schema收紧。ACK后等anchor锁期间若窗口改变，只可保留已ACK的连续性锚点，不能提交投影checkpoint或清dirty。journal不存正文、Server失败不自动重发，完全拒绝不伪成功。本单元本地提交，未部署/推送或启动真实服务/模型；默认注册仍关闭。

### 13.22 P2c-3 Server OpenCode来源身份隔离完成记录

- 原因：已核实upsert_connector_session、resolve_connector_session_id、resolve_connector_session_binding三入口及complete_session_inventory库存fallback均有external ID回找路径，会绕过Connector按source generation派生的AA ID；新来源复用native ID可污染旧会话。须先补Server实际绑定，不能把哈希/fixture验证当全链隔离。
- 规则：仅OpenCode禁用按native external ID跨AA ID别名合并；显式AA ID继续验证connector/runtime/runtimeId不可变，未知ID在resolve不回绑旧会话，upsert可按新ID建独立行。不改Codex/Claude/Dsh的既有platform/takeover/别名规则。未指定runtime的旧解析也不应仅凭external ID隐式选中OpenCode会话。
- AA创建边界：未来P3创建须由Provider持久化source generation+nativeID→实际平台AA ID的明确映射，并在同步时发送实际AA ID；不能依赖Server裸native别名把新generation误绑旧平台会话。不对已有数据库做批量迁移、删除或重写，不实现尚未授权的原生写操作。
- 验证：隔离SQLite证明四入口同native ID/不同AA ID不折叠；覆盖同ID幂等、缺失/不提供runtime/sourceRuntime推断、旧平台或takeover不能吸走新来源、跨Connector/Runtime绑定拒绝；真实库存handler的partial/full、未知新ID不能改旧行、仅新ID被观察、旧Runtime库存别名兼容；真实HTTP ingest meta/source/state/timeline路由，审阅后独立提交。
- 主代理新增31项，11模块230 passed；独立review_opencode_p1b_gate最终14模块499 passed、14 skipped、exit 0，新测试Ruff check/format通过。两组重叠不合计唯一总数。repository的RUF100:1、TRY004:141与HEAD基线相同，未顺带更改旧lint。
- 独立审阅复现并修正第4库存路径，最终确认四入口无剩余阻断；只改OpenCode，不迁移数据库，不改变旧Runtime别名规则。不部署、推送或启动真实服务/模型，本地提交后继续P2c-3。
- 下一接线门禁：Server旧增量timeline路径忽略低于max的新orderSeq、保留existing顺序，unchanged仅看contentHash，且incoming revision不是防旧屏障。仅Connector预留message槽位不能保证全链排序/防回退；须先交付OpenCode专用严格时间线策略并保留旧Runtime行为，再接持久槽位/修订与历史发布。

### 13.23 P2c-3 Server OpenCode严格增量时间线完成记录

- 保留现有timeline.sync/itemUpsert wire方法；通知handler按解析后的实际session绑定进入OpenCode专用持久增量方法，repository再次验证connector/runtimeId/native scope，不仅信item.source.runtime。旧Runtime仍走原缓冲/append路径，不改其排序或revision含义。
- OpenCode专用路径尊重传入orderSeq；lower revision明确拒绝、equal且完整canonical状态相同可幂等、equal不同状态拒绝，更高revision的order/type/status/content/source/原生时间变化不能被contentHash-only去重。单通知先完整验证再原子落库；同内容更高revision只持久高水位，不制造新public session seq。
- 为避免四处重写旧buffer热路径，OpenCode专用增量暂走有界批次的直接持久事务，在现有session fence内flush旧pending并invalidate lane；不进入accept/Redis pending，故ACK不依赖额外flush。Connector后续仍须100项/512KiB公平批与合并，不能每字节独立事务。
- complete=True尚无会话级projection watermark保护“缺失项删除”，本单元显式拒绝OpenCode完整替换（包括空快照），不伪称逐item revision足以保护旧快照删除。后续须设计有界manifest/tombstone或受保护完整rebase；partial增量不删除任何缺失ID。
- 测试门禁：低序号新part在旧message槽位、higher/equal/lower及同hash变化、混合批次原子拒绝、真实handler/HTTP和buffer旁路、重启恢复、scope伪装、完整/空快照拒绝；旧Runtime回归和独立审阅后提交。不启用Provider。
- 实现为core/opencode_timeline.py决策/预算及独立repository mixin，由实际绑定后的两个通知入口接入。新路径500KiB/100items是每notification canonical投影预算，不是Server通用HTTP总量限制；Connector完整strict请求仍512KiB/100notifications。
- 新增81项通过；主代理最终12模块311 passed，独立review_opencode_p1b_gate最终16模块581 passed、14 skipped、exit 0，另4个事务回滚/并发修订/批内交换槽/JSON类型探针通过；重叠不合计唯一总数。Server cwd六文件Ruff check与三新文件format通过，旧timeline.py的SIM117与HEAD静态基线相同，不顺带修复。仅隔离SQLite及静态PG范围/连接核验，未运行真实PostgreSQL。
- 审阅修正lane锁内invalidate死锁、raw sessionId被legacy rewrite掩盖及额外items字段绕过、PG int32 order边界、事务内读避免第三checkout、typed JSON bool/number比较；均补正式负例。独立最终无剩余阻断，本地提交，不推送/部署/启动真实服务。
- 完成边界：未解决内部hidden/inProgress状态与metadata到Server canonical模型的wire转换，也未交付稳定槽/修订持久ledger、历史rebase或完整同步；后续逐项接线，不把本Server门禁当OpenCode可用。

### 13.24 P2c-3 Connector持久message块/全局revision索引完成记录

- 目的：本单元固定message块、持久全局revision高水位；后续再补part槽/digest/tombstone，不能依赖LRU缓存或每次增长的part数组下标。采用runtime独享SQLite sidecar，不把全历史manifest写进每次都全量重写的JsonKV；当前只存来源generation/incarnation、AA会话/native message哈希、message槽、分页票据和revision，不存正文、路径、凭据或事件。
- 身份/崩溃：JsonKV保存小型索引绑定（版本、generation、incarnation、revision floor），SQLite header必须匹配；初始化独占创建、落索引后才写KV绑定，任一半初始化/缺失/损坏/错incarnation fail closed，不空建同namespace复用槽与版本。先事务预留槽/版本，再更新KV floor，再允许发布；ACK事实另存，重启只读原生，不从索引重放payload。新source只允许在验证旧绑定后显式轮换自己的索引，不迁移/删除原生历史。
- 布局：asc完整分页只将短ID逐页staging，不保留全文；完整终页并复核window/source后才接纳新message槽。已知顺序只能是旧布局subsequence，未知ID仅能在观察到的末尾追加；删除不复用槽，重排/中间插入明确partial+冷却，待受保护rebase，不静默重新编号。每message预留1026槽（1024parts+root+余量），跨message增长互不影响，并受Server PG int32上限约束。
- 预算：当前最多1024会话、100000 message映射、100000 staging ID，每页最多100 ID；SQLite main上限63MiB（给rollback journal framing留余量），DELETE rollback journal最多再64MiB，不使用WAL，总预算小于128MiB。达到身份容量后拒绝新身份，但已有mapping读取/布局复核/revision预留仍可用，不LRU淘汰持久槽；磁盘真正无写入空间时不能保证任何写入，须退避/修复。活跃正文LRU32、part映射预算另由后续单元落实。busy/容量与损坏/I/O分开报固定脱敏错误，不无限重试。
- 本单元先冻结并测试source-bound索引生命周期、逐页布局和单调revision预留；part tombstone/ACK journal、canonical wire adapter和调用调度按实际实现状态单列，不提前称完整同步或Provider可用。测试需覆盖半初始化、KV/SQLite任一点失败、删除索引但绑定仍在、错来源、超限、旧scan、跨页重复/重排、重启revision不退与既有身份容量恢复，独立审阅后提交。
- 已交付timeline_index.py：严格schema/逐行哈希与归属校验、单owner短事务、每操作复核小KV绑定、expected floor防覆盖、来源切换仅initialize显式轮换；普通API不能把新generation写入旧header。无活动scan/伪造空字段票据拒绝，重启须从新订阅窗口重新begin，不把staging当replay游标。
- 正式新增68项，主代理22模块1189 passed，2文件Ruff check/format通过。独立review_opencode_p1b_gate最终20模块952 passed、2 skipped、5 deselected、exit0，2文件Ruff通过；另固定种子300步布局/分页/重启/不回收槽探针通过，不按300项测试计数。组合重叠，不相加为唯一总数。
- 独立首轮5个旧Provider用例因Windows平台限制失败（Codex两项Unix executable语义、Codex/Dsh两项symlink权限、一项Codex HOME大小写期望），最终明确排除这5项，不报告全套跨平台通过。未修改这些旧实现/测试；全部OpenCode正式用例均通过。
- 审阅发现的跨generation漏校验、运行中owned-null被缓存覆盖及空scan票据均已修复并补负例；schema筛除改精确sqlite_前缀匹配，额外sqlitex表不能被通配符隐藏。真实临时SQLite BUSY/FULL、DB提交/KV失败、初始化/轮换中断均验证。两份契约经独立核对无阻断；本地提交，不推送/部署/启动真实服务。
- 下一单元先处理canonical wire适配：内部hidden/inProgress与partial元数据目前不能直接送Server；必须保留同ID恢复/显式partial语义，再继续part槽/digest/tombstone和有界读取发布调度。索引本身不发布或确认历史，不清dirty、不默认注册Provider。

### 13.25 P2c-3 canonical时间线wire适配完成记录

- 增加纯适配层，发布前核对source generation/runtime/native/AA/item身份；inProgress映射running，hidden映射done但保留同ID的显式隐藏恢复标记，不丢掉条目导致旧错误卡无法覆盖。保留order/revision，按映射后的content/status重算hash，不伪造turn或完成时间。
- Server现有content可保留结构化JSON，选择固定content.opencodeProjection v1承载generation/hidden/partial和固定gap码；不把任意metadata转发，不新增所有Runtime的通用status。source仅使用既有白名单字段定位message/kind/key，raw runtimeId供handler核验；持久模型会去掉该额外字段，身份仍由immutable session binding验证。
- 本单元只做脱敏、预算、Host序列化和真实临时Server ingest持久往返；三端目前尚不消费隐藏/partial标记，UI适配及其测试为Provider启用前必需门禁，不以Server保留flag代替UI已隐藏。part槽/digest/tombstone/ACK调度仍单列。
- 测试覆盖hidden→failed→恢复同ID、高revision、text/reasoning/tool streaming、partial/gap保留、错source/坏JSON/边界/原始metadata不外传；Server临时SQLite确认严格接收与重启持久、equal幂等和更低revision拒绝，子代理独立审阅后提交。
- 实现timeline_wire.py：控制块独占、bool/gap严格关系、稳定kind/key与type/role配对校验；有限JSON深拷贝后重算canonical hash并重检128KiB完整item，保留同ID/order/revision、过滤metadata/source额外字段，空partial给固定可见fallback。尚未发布/接Runtime启动。
- 跨项目测试不把Connector依赖装进Server：显式OPENCODE_CONNECTOR_TEST_PYTHON运行现有隔离Connector解释器，只产生fake source/fixture的实际Host JSON，再由Server解释器验证真实handler/SQLite；未配置该选项时5项桥接明确skip。已配置并实际执行通过；原生HTTP/模型不参与。
- 三端后续门禁细化：Android不能只把新hidden转空列表再merge，必须显式移除已投影的同sourceItemId旧卡，保留revision/排序事实；Windows/Web也要覆盖live failed→hidden及冷启，partial不能仅保存在机器字段而无展示。本单元不宣称已解决客户端残留框。
- 主代理新增Connector 57项及Server桥接5项，Connector 23模块1246 passed；Server首组3模块117 passed（含全部桥接），扩大回归另记。独立review_opencode_p1b_gate最终Connector 18模块973 passed、Server 6模块162 passed，均exit0、5桥接未skip；三新文件Ruff check/format通过。独立额外UTF-8近96KiB/hash/嵌套null/双向深拷贝探针通过，不合计为新增正式项，重叠组合不相加为唯一总数。
- 主代理扩大Server 8模块253 passed、exit0，覆盖旧timeline buffer/reconciliation、实例路由、dashboard与client feature门禁；未运行真实PG/Redis。索引已提交88c6fb35；本单元只新增纯wire模块与测试/契约，未改Server模型或旧Runtime路径。
- 独立最终无代码阻断，已修旧contract仍称adapter未实现的矛盾；完成仅为canonical转换/实际Server ingest合同，不是原生或三端UI验收，不启用Provider。本地提交后继续part槽/digest/tombstone和有界发布接线，不推送或操作真实服务。

### 13.26 P2c-3 持久part槽与墓碑完成记录

- 前置索引已提交88c6fb35，canonical wire已提交caf600e0。下一单元扩展SQLite v2，保留既有message块与全局revision；parts用(session AA hash,native message hash)复合外键引用messages，不把隐式rowid当持久身份（不能合法FK且VACUUM可改变）。每part只存稳定item哈希、槽、digest、revision和hidden事实，不存工具ID/正文/原始事件。
- v1完整校验后在单SQLite事务增加parts并升级header/user_version；KV绑定格式仍为v1，不把格式版本误当数据库schema版本，generation/incarnation/message槽/revision floor不退。迁移事务失败保持完整v1，成功保持完整v2；旧代码不能理解v2时fail closed，不降级、不空建。最多250000part且仍受63MiB主文件先到先停约束；不保证能同时装满所有行配额，不LRU回收持久槽。
- 每message root固定块首，已知part保持旧顺序subsequence，未知只能观察到的suffix追加；累计删除/再现不复用槽。单message累计槽耗尽明确partial/冷却，不能为腾位改旧ID的顺序。partial表示不具备缺失项隐藏权，只有完整原生message表示且window/source稳定才为缺失旧part准备同ID/同槽高revision墓碑。
- 墓碑由已校验ledger记录生成，不要求恢复已删除工具的原始ID；使用canonical system/done、空正文、opencodeProjection.hidden=true和既有消息scope。正常part再现用同槽高revision恢复；三端缓存移除/恢复验收仍为Provider启用门禁。
- prepare先落槽/digest/revision再KV floor，成功返回才可发布；落盘digest不是Server ACK。同digest也不凭历史ACK跳过重启/重连校准。ACK journal及100项/512KiB公平发布由后续调度单元落实，不能把本地prepare当同步完成。
- 已实现TimelineIndex schema v2原子迁移与PartLedger，普通wire adapter仍只允许隐藏root，删除part另由canonical_hidden_item验证shape；隐藏权限来自当前source/AA/native message范围查到的ledger记录，不接受任意caller ID。每次prepare也复核row/root/槽范围，避免运行中损坏生成负数或巨量order。
- Prepared含历史墓碑总计最多1026项/2MiB、每项128KiB；增量计字节且失败整个回滚。partial不隐藏；complete必须严格bool且不得含partial条目。重复校准仍返回已隐藏墓碑并分配新revision，digest不是跳过重连补发的依据。
- 主代理首组part29+index68+wire57共154 passed、5文件Ruff通过；另补来源轮换带parts、错误runtime、运行中message槽损坏正式回归，及真实Connector→Server删除/再现同ID原槽桥接。最终扩大回归和独立结论待补，不把正在运行的测试写成通过。
- 主代理最终全部OpenCode及旧strict/instance/catalog/notice/runtime protocol/control共24模块1281 passed；Server 8模块254 passed（6桥接未skip），均exit0；5个Connector文件Ruff check/format通过。独立审阅结论另列，重叠组合不相加为唯一总数。未运行真实PG/Redis、原生服务或模型。
- 独立review_opencode_p1b_gate最终审阅通过：Connector三模块160 passed，此前15模块878 passed；Server六模块158 passed/6桥接未skip，exit0，Connector五文件及Server一文件Ruff check/format通过。补充1026历史槽/1024墓碑极限、下一槽原子拒绝、迁移commit后KV失败恢复、跨message哈希冲突及热槽损坏探针通过；探针不另计正式测试数。两份文档与实现一致，无剩余阻断。
- 完成仅为持久布局/删除part准备，不是发布/ACK或实时同步。默认Provider仍关闭；原生E2E与三端hidden/partial缓存替换未完成。本地提交后继续有界批次规划及receipt journal/接线，不推送、部署、启动真实服务或调用模型。

### 13.27 P2c-3 时间线有界批次规划完成记录

- 前置part单元已提交2ec8c2ba。本单元只将一个有界PreparedMessage转成冻结的strict请求及逐notification的item/revision/digest映射，不发送网络、不记录ACK、不清dirty；调用方仍须在发布前、ACK后复核source/window。不同会话的合并、公平调度及至多一批在途由后续coordinator落实，不能把纯规划器称为已完成公平发布。
- 每notification最多100items，按实际UTF-8 wire加每item 256字节保守余量控制在500KiB，覆盖Server nullable默认字段展开（实际Server模型桥接验证）；整个strict请求最多100notifications/512KiB，计入完整scope/envelope和转义，不只计算正文。输出始终complete=false，不把message表示完整误当会话全量替换。
- 先校验完整输入、身份/排序/唯一性及有限JSON，再返回全部计划；保留同ID、槽、revision、隐藏/partial内容。冻结字节和只读item映射脱离调用方可变字典；总输入沿用1026项/2MiB，整计划最多4MiB。计划是有界内存对象，不存磁盘、不允许按旧payload自动重放。
- 测试覆盖100item边界、UTF-8/转义/大正文的双层预算、默认字段余量、多个请求/partial/墓碑保留、输入变更隔离与坏尾项原子拒绝；实际Connector计划→Server模型/handler桥接和旧回归通过，独立审阅后才提交。后续另补持久receipt journal和分页读取/发布接线。
- 实现timeline_batches.py与逐notification不可变item/revision/ledger digest映射，完整输入校验后才返回冻结bytes；source/根ID/固定message块对齐和范围/排序/类型/隐藏形状/actual墓碑计数/内容hash均复核。每次notifications()解出新对象，调用方改字典不能改计划。尚未接实际Host发布或ACK。
- 主代理首组34项通过后新增hash检查曾错误拒绝现有sha256:前缀，实际桥接捕获后已修；子代理提出hidden形状、partial墓碑、固定块逃逸等门禁，已补10正式负例，共44项。此前扩大25模块1323 passed含42项；最终44项主回归另列。Server扩大8模块255 passed/7桥接未skip，包含真实Server默认字段展开预算与全部212条目持久往返。
- 独立审阅另发现Host递归去turn清理会修改合法工具参数内的turnId/turn_id，而不重算contentHash；目前纯planner和直接Server handler桥接不经过该路径，不能据此声称Host保真/ACK闭环。下一独立单元先修OpenCode strict通道、保留旧Runtime行为并补真实Host回归，再继续receipt journal/发布。
- 主代理最终5模块277 passed（含44项planner），两文件Ruff check/format通过。独立review_opencode_p1b_gate最终Connector19模块1028 passed、Server3模块119 passed/7桥接未skip，全部exit0；planner两文件及Server桥接一文件Ruff check/format和限定diff通过。两份文档与纯规划边界一致，审阅无剩余阻断；重叠组合不相加为唯一总数。
- 追查发现Server ConnectorNotificationService分发层也调用递归去turn函数，直接handler桥接绕过了它；下一单元须连同真实Server分发/HTTP一起修复测试，不止修改Connector Host。该缺口不影响当前纯计划独立提交，但阻断实际发布/Provider启用。未推送/部署或操作真实服务。

### 13.28 OpenCode严格时间线opaque content保真完成记录

- 前置纯planner已提交2ab02a71。根因是Connector strict Host与Server通知分发都把所有嵌套turnId/turn_id当运行时控制字段删除，合法工具input中的同名参数也丢失，contentHash/ledger digest随之不再对应传输事实。不能通过重算hash掩盖正文丢失。
- 修复仅在OpenCode strict Host的timeline.sync/items[*].content与timeline.itemUpsert/item.content，以及Server显式runtime=opencode的这两条通知路径保留opaque JSON原值；通知/条目/source等外层控制字段仍按原规则清理。来源权限仍由实际immutable session binding核验，不凭raw runtime或content字段授权。其他Runtime、普通通知、notice与session.turnEnded规则不变。
- 先strict有限JSON/预算冻结再做路径明确的保真；不全局豁免所有名为content的字段，也不因缺content填造新值。测试需包含多层dict/list同名键、正文字符串/标量、坏形状/循环/预算、调用前后变更隔离、外层turn字段仍移除、旧Runtime递归行为、spoofed binding拒绝及实际Host→Server分发/HTTP→SQLite的hash/参数保真。
- 仍不接Runtime启动、真实服务、模型或Provider注册；测试与独立审阅通过后单独本地提交，随后继续receipt journal及发布接线。
- 已实现两个精确路径清理器：先有限JSON/预算冻结，仅直接item.content深拷贝原值，外层/source/metadata和其他名为content的字段仍清理；缺字段/坏容器不填造有效数据。Connector首组5模块118 passed；Server首组2模块23 passed，包含实际Host→真实分发、HTTP及immutable绑定spoof拒绝；新增真实Host输出原样→带鉴权HTTP的桥接，扩大回归/独立审阅进行中。
- 主代理扩大Connector30模块1362 passed；Server9模块271 passed（含新增鉴权HTTP两项前的9桥接），均exit0。再补的实际Host输出→鉴权HTTP两项2 passed/9 deselected；首跑新fixture误把rti_open当provider类型，保留前缀校验正确拒绝，已改用opencode descriptor+正式create_device_runtime，仅固定随机实例ID，未修改请求或绕过准入。最终桥接共11项，独立全组结果待补。
- 独立review_opencode_p1b_gate最终审阅通过：Connector22模块1161 passed、Server6模块204 passed（当时9桥接），最新版11桥接另行全量复跑11 passed、未skip；新增2项HTTP单跑也通过，不将重叠组合相加。原失败Host探针、Unicode/non-BMP/null/bool hash保真及content/source/metadata共享alias隔离探针通过；Connector三文件、Server三文件Ruff check、新测试三文件format及限定diff通过。
- 无剩余代码/文档阻断。本单元仅关闭实际Host/Server路径的content清理门禁，不是receipt持久化、发布调度、原生E2E或三端UI验收；默认Provider仍关闭。独立本地提交后继续receipt journal，不推送、部署或操作真实服务。

### 13.29 P2c-3 时间线持久receipt journal完成记录

- 前置内容保真已提交b27b2e2e。本单元先完成可独立验证的journal，不提前接Runtime启动/网络调度。通用strict accepted承诺是既有处理/准入结果，不能普遍推断永久落库、前端已收到或原生读取完整；当前OpenCode专用timeline handler确实await直接持久写入而不走旧buffer，这是本路径实现事实，不升级通用协议保证。持久记录不能用来跳过重启/重连后的原生重读与重发。
- 复用TimelineIndex的来源generation、数据库incarnation、事务和KV revision floor，SQLite schema升至v3；完整校验v1/v2后原子迁移，KV绑定格式仍v1。新receipts表每part最多一行，以parts.item外键限制来源/会话/消息scope，沿用250000part与63MiB主文件上限，不增无限日志或持久正文。
- 每行只保存待发attempt token、batch digest、item revision/digest和最近accepted revision/digest；待发四字段、accepted两字段分别全空或全有效，revision不得超过对应part当前revision，同revision的digest必须相符。校验涵盖启动及热路径，坏尾项/超限/存储失败整个事务回滚，不自动丢弃损坏状态。
- journal.prepare_message内部调用有界planner，逐项与当前ledger的scope/revision/digest核验，再以一次事务写全部请求意图；返回只在本次journal对象内有效的不可变attempt和内存批次。新prepare使旧attempt失效，重启不能拿磁盘意图重放payload；不接受调用方伪造的batch映射。
- acknowledge按attempt对象身份、generation/incarnation、batch序号及全部indexed receipt验证完整响应，然后在同一事务复核待发token/batch与当前ledger。只推进accepted notification内的items；rejected保留pending，拒绝或过期ACK不清除新意图。一个batch回执只消费一次，晚到、复制、跨实例/来源或原生重新prepare后的ACK不得进度回退。
- 意图/ACK变更均推进index全局revision并在DB commit后写KV floor；不改变条目本身revision。DB领先KV可恢复、DB低于floor拒绝。generation明确更换后按外键顺序清掉本索引旧receipt/part布局，不能继承旧accepted事实。
- 验证覆盖完整/部分/rejected/坏尾receipt、发送前退出、accepted后本地提交前退出、KV失败恢复、旧attempt/重启/来源切换、同digest新revision、hidden/partial、迁移/磁盘满/热损坏及无正文落盘。独立审阅设计后实施，测试与最终独立审阅通过后单独本地提交；后续再接发布coordinator、分页读取与公平调度。
- 设计独立审阅通过，无新增用户边界待确认。已实现TimelineReceiptJournal与SQLite v3原子迁移；accepted字段明确命名为Server receipt事实。每journal最多一个active attempt/4MiB计划；新prepare全部失效旧attempt，abandon只释放内存。ack结果为accepted通知索引frozenset，空表示全拒绝，None表示过期；部分回执也消费该batch一次，不宣称message完整。
- 首组journal66项、原parts/index104项共170 passed、exit0；新增回执测试包含坏尾原子性、部分/全拒绝、复制/跨对象/重启、同digest新revision、热/冷损坏、v2迁移及存储/KV失败恢复。五个Connector文件Ruff check通过，三改文件format通过。扩大回归和最终独立审阅待完成，暂不记为阶段完成。
- 后增真实SQLite页上限与accepted DB回滚低于KV floor测试，journal共68项通过；容量失败全事务回滚且不清来源，修复测试预算后可重试。KV/DB失败释放active内存计划，attempt repr不包含payload。新表与旧表共同消耗63MiB，可能远早于250000行就满额，不自动淘汰或提高生产预算。
- 主代理扩大Connector31模块1431 passed；Server9模块273 passed，11桥接均执行，exit0。尚待独立最终结论，不将首组/扩大重叠组合相加。
- 独立最终审阅通过，无剩余代码/文档阻断：最新版Connector21模块1105 passed（确认包含journal68项）、Server6模块226 passed/桥接未skip，均exit0；五文件Ruff check、三文件format及限定diff通过。额外多batch部分/复制ACK继续其他批、被拒项pending和坏尾token零推进探针通过。此前“采集时未包含新增两项”的推测已由实际重跑纠正，不重复计数。
- 本单元仅完成有界持久意图/Server receipt事实，不发送网络、不清dirty、不提供原生E2E；本地独立提交后推进13.30，不推送、部署、启用Provider或操作真实服务。

### 13.30 P2c-3 单message严格发布coordinator完成记录

- 在已读原生事实与已提交完整message布局的前提下，接起MessageProjection→PartLedger→TimelineReceiptJournal→实际RuntimeHost strict发布→逐notification回执；本单元不做原生读取、SSE订阅或Runtime启动，不能据此称历史/实时同步完成。
- 调用方传入包围原生读取的既有WindowTicket，必须与native session匹配；发布前、每次await返回和ACK提交后同时复核source/current ticket。publisher不自行创建一个新ticket来冒充此前读取稳定；事件、断线、同generation重新校准、来源更换或原生重新prepare使旧ACK失效，不能清dirty。
- 调用方明确提供runtime级publication lock，单message内串行发一个有界strict请求、每批后让出事件循环并重新检查；不创建后台任务或无限队列。后续Runtime须让meta/source/state、inventory及timeline共用该锁；本单元只证明本publisher的单批在途，不提前宣称跨会话公平或旧coordinator已接同一把锁。
- 每次publish重新prepare本地part和全部待发意图，不按历史accepted digest跳过；部分回执只提交该批accepted单位，立即返回未完成结果，未发批也留pending。网络/坏回执/存储错误不自动重放payload，finally释放本次active内存；取消传播，不改写成failed或吞掉取消。
- 返回本message的revision、计划/已发请求数、计划/accepted项数与representation_complete。全部accepted只说明这次请求的回执已记录；partial表示可以被accepted，不据此授权隐藏缺失part或清会话ticket。metadata/source/state/notices、原生分页与多会话公平仍是后续门禁。
- 测试真实scoped Host输出/回执/参数保真，部分回执/多batch未发意图、网络失败/坏尾、发送中事件/断线/换source、取消/锁等待、重发同ID高revision及hidden/partial。通过测试、独立审阅和文档同步后单独本地提交，默认Provider保持关闭。
- 设计独立审阅通过：获锁后先校验原source/ticket再prepare；ACK返回及让出后重验；要求runtime一致的scoped Host，拒绝Host重绑后把另一实例回执记到当前journal；不清ticket，区分representation partial与receipt partial；取消在锁等待、网络或让出点均传播并只释放本次attempt。
- 前置journal已提交1ddaea53。已实现TimelinePublisher和MessagePublishResult，注入matching RuntimeInstanceHost与调用方publication lock；严格保留原source/ticket，串行批次、回执后及yield后复核。网络错误只给脱敏projection unavailable，取消透传；partial立即返回accepted项数，finally只abandon原attempt。没有创建订阅、原生请求或后台任务。
- 首跑两项fixture假设错误已修正：同target的no-op校准不换凭据，改为fence后同generation真实重新校准；scoped Host是frozen dataclass，改为replace后替换publisher引用，不直接给instance赋值。修正后publisher26+journal68共94 passed；又补锁等待来源更换、混合partial且后批未发、ACK落盘后窗口失效3正式用例，四模块201 passed，exit0。
- 新双向跨解释器桥接2项通过：实际Publisher→scoped Host原始请求→带鉴权Server HTTP→Server原样响应→Host验证→journal。正常绑定及已存在冲突native绑定分别确认accepted清pending/rejected不清；首次负例错误把“未知会话”当必拒绝，实际已有解析器可正常导入，改用immutable绑定冲突，未改生产行为。子进程只处理合成数据，finally回收；不连接原生OpenCode或模型。
- 扩大回归与最终独立审阅进行中；仍不启用Provider，不声称原生历史/实时或三端UI完成。
- 主代理最终扩大Connector32模块1460 passed、Server10模块275 passed（含新双向2项及既有11项桥接，均执行），exit0。按独立建议新增首次HTTP后立即读DB核对工具参数/hash/revision，再返回Server原响应，避免只检查后来被tombstone覆盖的末态。
- 独立最终审阅通过，无剩余阻断：最新版Connector22模块1134 passed（含publisher29/journal68），新双向鉴权HTTP桥接2 passed/未skip，exit0；Connector两文件、Server桥接一文件Ruff check/format及限定diff通过。额外ACK后窗口失效保留receipt但拒绝稳定返回、取消finally不abandon他人新attempt探针通过；不与主代理或此前组合相加。
- 仅完成合成数据上的单message发布边界，不是原生读取/SSE恢复、跨会话公平、默认Provider或三端验收；本地独立提交后继续历史分页接线，不推送或操作真实服务。

### 13.31 P2c-3 有界原生历史读取与发布完成记录

- 前置单message发布已提交a8b3bc2b。新增内部HistoryReconciler，调用方传原native读取ticket与共享publication lock；使用已有限流/体积/游标验证的OpenCodeClient.iter_message_pages，两遍顺序读取，不持久或累积正文。单owner history lock防止共享staging被并行扫描覆盖；不自行订阅SSE、不启动真实服务、不接默认Provider。
- 第一遍只校验message ID并增量暂存hash布局，完整到终页且source/window仍有效才finish_layout；分页失败/循环/超限/取消不提交完整布局、不发布timeline。每遍明确从cursor=None、limit=100开始，本层硬限单页100条、1000页/100000项；客户端构造及每读边界均拒绝超过8MiB响应/1000页/100000项的放宽配置。逐页读取内存为有界页面与单message计划，切页可短暂重叠，不随历史总长累积。空历史也需合法终页，不能凭空数组猜全量。
- 第二遍从头按页读取，每message纯投影后调用已完成的TimelinePublisher，整个过程中保留原source/ticket；每次原生await、每次发布与事件循环让出后重验。只保留当前有界页面与当前message计划，不缓存全历史或记录事件日志。
- 两遍分别增量计算“有序message hash流”的SHA-256和计数；第二遍还要求message块严格递增，尾页后必须与首遍指纹/计数相同，才能报告这两遍读取一致。指纹不是native快照事务、SSE replay或ACK；若第二遍后段失败，已accepted的前段保留，但整个读取不完整/dirty继续，不能回滚或伪称全量成功。
- 返回读取是否完整、观察/发布message数、accepted项数、消息表示是否都complete；任一message partial receipt立即返回未完成，未读后页不装载；projection partial可以有accepted回执，但representation_complete必须false。全程timeline complete=false，绝不清window ticket，不把“本次读到的message均发布”当旧消息已删除或notice已校准。
- 整message从原生历史消失后的旧卡片隐藏尚需单独设计：现有hash-only布局无法恢复消失message的原生ID，不允许编造native ID、借完整快照删除或声称已处理。本单元仅发布当前观察项/同message缺失part墓碑；整message删除、notice/pending、SSE恢复调度、全库存/公平与三端缓存适配仍是P2/Provider启用门禁。
- 测试假REST分页到实际scoped Host/journal，跨页/空页终止、游标循环/重复ID/中断/大小上限、两遍ID改变、部分回执/partial表示、发送中事件/来源变化、取消与重试同ID高revision、不全量缓存。设计审阅后实现、测试和独立复核，再单独本地提交；不操作真实OpenCode、模型或服务。
- 独立设计审阅通过，补清：history lock由runtime提供，同index全部扫描共享，顺序history→publisher内publication，拒绝两者是同一把锁。取消可留下hash-only staging供下次begin替换，不称为完整布局。两遍指纹使用固定32字节message hash流，只比较有序ID与计数，不保证正文快照一致。新增只读identity.assert_endpoint校验已规范化本地origin，不换source、不读凭据、不新增网络。
- 结果layout_messages为首遍完整布局数，observed_messages为第二遍逐项校验到的消息数，attempted_messages为调用发布器数，published_messages只计完整accepted的message，accepted_items包括部分accepted。read_complete仅在第二遍穷尽合法终页、指纹/计数一致且所有发布回执齐全时为true；representation_complete只汇总已投影部分，单独为true不代表未读部分完整。部分回执正常返回incomplete；原生分页/指纹错误抛类型化incomplete，投影协议/索引/来源失效保留既有类型，Host错误脱敏，CancelledError透传；均不自动重试或清dirty。
- 已实现HistoryReconciler、HistoryReadResult与只读assert_endpoint；四模块首组247 passed。弱引用测试实际发现只关闭外层client分页iterator会把末页留给异步生成器终结，已为两个iter_*添加内层aclosing，正常/早退立即回收。取消时HTTP/生成器/锁释放，traceback可能暂留局部变量至一次事件循环调度后回收，不声称零调度延迟释放。取消不关闭调用方拥有的整个client。
- 新增等计数异ID、变化分页边界、100条页边界、混合partial回执、同message删除part、正文非法、锁等待/最终yield事件门禁；扩大Connector首跑1514 passed/1失败是新测试错把线上的done+content.opencodeProjection.hidden当成status=hidden，现修正断言，未改生产wire合同。最终扩大回归与独立审阅继续中，不把失败首跑记成阶段完成。
- 主代理最新版扩大Connector33模块1515 passed、Server10模块275 passed（13桥接全部执行），均exit0；四文件Ruff check/format、限定diff通过。新增历史55项含弱引用长页回收验证。未使用真实服务/PG/Redis/模型。
- 独立最终审阅通过，无剩余阻断：最新版History55 passed；此前23模块1180 passed当时含History46，后增9项已审阅并全量单模块复跑，不将重叠组合相加。13项跨解释器鉴权HTTP/wire桥接全部执行并通过；四文件Ruff、新两文件format及限定diff通过。额外partial回收、取消一次调度后回收（保留task）与session分页aclose释放末页探针通过。
- 仅完成合成REST→实际scoped Host/journal历史接线，不是原生E2E、整message删除、notice、实时恢复调度或三端UI验收；默认Provider仍关闭。本单元独立本地提交后继续实时订阅设计，不推送/部署或启动真实服务。

### 13.32 P2c-3 SSE订阅生命周期与窗口失效入口完成记录

- 前置历史读取已提交ae1fbc72。本单元新增client.event_subscription异步上下文：成功响应头和媒体类型验证后才把受限parse_events iterator交给调用方；显式关闭parser/response，原events()保留兼容包装。不把创建async generator或发起GET当订阅已建立，不增加Last-Event-ID/replay、过滤query或自动重连。
- 新内部LiveEventSubscriber.run由调用方显式await或拥有任务；不自行建task、积累重试队列或启动Runtime。runtime提供同window全部订阅者共享的subscription lock，持锁覆盖整个连接生命周期；只有订阅者负责window.open/close，其他组件仍可require_runtime_reconcile。锁等待后复核原source与endpoint，通过后先close旧窗口，只有HTTP订阅上下文真正进入且source仍有效才open；退出/异常/取消finally close，使旧ticket立即失效并释放队列。
- 构造及每事件边界拒绝超过2MiB的client事件预算。验证原source+规范化endpoint，HTTP握手返回、事件读取返回、显式让出后均复核。初始事件按固定2.2.5合同须是server.connected/data={}；再次connected保守要求全局重校准，不允许其替旧读取背书；SSE注释由parser处理，不凭空发明heartbeat类型。
- 首批只把冻结fixture已验证的execution/step/text/inbox事件的data.sessionID当局部失效提示，校验可请求的native session形状；其他事件、坏/缺hint及未知未来类型一律全局dirty，不能因有sessionID或durable.aggregateID就假定局部。form/pending及其他事件细粒度路由待后续依据官方合同补齐。事件只进入既有有界window，不直接拼接正文、不发布strict、不清dirty、不重放持久事件；溢出由window提升full rebase，运行可继续但旧读取失效。
- 测试MockTransport/可阻塞SSE流：握手前/后窗口状态、初始帧、局部/全局失效、重复connected、EOF/坏JSON/媒体/网络/来源/取消、共享订阅锁、队列溢出和生成器/HTTP回收。测试与独立审阅后单独提交。本单元不提供公平恢复调度、完整同步、真实兼容性或Provider启用；整message删除及其余门禁不变。
- 独立设计审阅通过，无新用户决策。补清runtime来源切换责任：旧stream空闲时不会因内存source改变主动唤醒，owner须先失效window、取消并await旧订阅、新订阅握手就绪后才允许新source读取，不凭旧connected标志背书。等待锁的取消或获锁后校验失败不取得window所有权、不关闭别人的窗口。
- 已实现event_subscription与LiveEventSubscriber。首跑网络错误链用例发现asynccontextmanager的__aexit__.athrow会把原始httpx错误挂回__context__，已把脱敏移入读取生成器_event_stream；四模块253 passed、三文件Ruff check通过。补直接两API网络/超时链、握手私密错误、失效锁等待者、多frame同chunk让出及SSE注释回归；最终扩大回归与独立审阅中，不提前记为完成。
- 主代理首轮扩大Connector34模块1564 passed、Server10模块275 passed（13桥接执行），exit0。独立审阅发现owning subscriber取消与stream.aclose的httpx.CloseError并发时，cleanup脱敏错误会覆盖CancelledError；已记录yield接到的原始body异常，cleanup普通Exception不得覆盖它，normal退出的cleanup错误统一脱敏。新增httpx/RuntimeError关闭错误×取消/协议/正常退出6项，四模块270 passed，三文件Ruff及最终扩大回归待复核。
- 弱引用独立探针区分资源与对象生命周期：底层stream关闭、_responses立即清空；parser与事件map正常早退即释放，HTTPX内层异步生成器的response引用可暂留数次事件循环finalization，最终归零，不宣称零调度周期全部对象消失。无持续积累证据；取消优先修复仍须独立最终确认。
- 独立复核再发现yield前HTTP/媒体校验失败叠加RuntimeError关闭异常可穿透私密错误；已扩展原始异常捕获到response校验至yield的整个body，并在parser cleanup前单独保留yield收到的原异常。取消、协议与握手拒绝均优先于cleanup普通Exception；无原始错误的关闭失败固定脱敏。新增4个status/media×关闭错误正式回归，subscriber59项；四模块274 passed。
- 主代理最新版扩大Connector34模块1574 passed、三文件Ruff check/format与限定diff通过；Server10模块275 passed/13桥接全部执行，exit0（Server在后增仅SSE关闭组合4项前完成，未改Server/桥接代码）。不与此前1564/1570或小组重复相加。
- 独立最终审阅通过，无剩余阻断：最新版Connector24模块1256 passed（含subscriber59）；三文件Ruff check/format、限定diff通过。额外12组合关闭错误/取消/握手拒绝私密链探针全通过，context/cause均None；map/parser及HTTPX内层response最终回收证据已区分记录。未接真实服务/模型，不声明完整同步或启用Provider；本单元独立提交后继续pending投影。

### 13.33 P2c-3 只读pending notice原生读取与安全投影完成记录

- 前置SSE生命周期已提交ab34f56c。P2仍是只读阶段，本单元只读取本会话permission/form pending并投影为“需在原生客户端处理”的只读notification，不提前开放P4的审批按钮/typedForm提交、不调用reply/cancel，不把只读fallback当完整交互适配。后续P4须复用同kind/native ID稳定notice身份并提高revision更新为有类型交互，不能另造重复卡片。
- 新PendingNoticeReader使用真实OpenCodeClient的两条GET，传入包围原生读取的原WindowTicket，来源/规范化endpoint/会话scope在每次await前后和最终yield后复核；不新建ticket、不写KV、不发布、没有任务/重试或清dirty。构造及读边界硬限原生响应8MiB；按既有outbox限制，两类合计最多512个pending，超限拒绝整个结果，不截断冒充完整集合。
- 严格验证{data:list}、同native session ID、原生permission/form ID前缀与UTF-8/长度、分类型唯一性和必要基本结构；permission的action/resources以及form的title/非空fields列表须有效，但不解释或执行表单字段、条件/regex/URL。未知字段类型仍可作为只读待处理notice，坏身份/跨会话/global/form坏基本形状拒绝完整读取，不静默丢掉后把旧notice误结算。原生没有快照事务，结果只说明两次有界GET与窗口检查通过。
- 稳定notice ID由AA session（含source generation）+kind+native request ID的无歧义tuple哈希产生，不按标题/正文去重；同会话两类相同字符串也不能冲突。输出固定安全标题/说明、readOnly及kind/generation标志，无actions/responseRequired/blocking；不转发任何fields、hidden默认值、metadata、资源路径、外链或任意原生message。所有原生schema/敏感值都不进notice/Server或落盘；这不改变P4本地受限验证的设计。
- 先把permission投影为小型安全值，释放其原生响应后才读form；只保留当前有界原生响应与最多512个固定大小notice，不累积正文。结果冻结JSON bytes且repr不含payload，notices()每次返回新list，可作为后续可靠outbox的authoritative callback输入；调用者仍须在admit/reset/drain等网络边界复核source/window，当前结果不是Server receipt或noticeSnapshot就绪。
- 测试固定pending fixtures到实际Client、同ID稳定/来源轮换、空集合、坏尾/重复/跨scope/global/超限、隐藏值/URL/资源不外泄、每await失效、取消/错误脱敏、冻结结果/回收；独立审阅后实施和提交。可靠outbox接线、整体同步调度、整message删除、P4交互和三端门禁仍未完成。
- 独立设计审阅通过，无新增用户决策。基本校验明确为action/title和每个resource是合法UTF-8字符串，允许空值、多行，不按显示语义限制；每字符串最多32768 UTF-8字节，两GET合计最多8192个resource/field。field至少dict+字符串key/type，同表key唯一；unknown/external只读fallback，不解释附加schema。这是有预算的基础结构检查，不是完整native schema验证。
- 固定wire明确type=notification/status=open/actions=[]/responseRequired=false/blocking=null/interactionType=null；source仅runtime/runtimeId，原生可控ID/标题/说明不混入公共内容或repr。reader的revision=1只是公共值模板，实际revision与receipt由后续outbox分配。P4共用同一tuple编码器，只升级仍pending/open的同ID；已settled身份再出现必须保留native_identity_conflict，不能换ID重开。
- 已实现PendingNoticeReader、冻结结果与共享ID编码，首轮65项/扩大35模块1639 passed。独立审阅发现REST关闭错误可覆盖取消/协议拒绝，RuntimeError还可能泄露私密文本；现read_json在body内部先脱敏网络错误，再保存已发生的primary异常跨HTTP cleanup，普通关闭失败统一脱敏。HTTPX在EOF会先关闭再decode，未发生的JSON协议错误不冒称保留；正式protocol组合使用关闭前chunk超限。另把两类总数检查提前到form投影前，最多构造512个固定notice。
- 新增14个REST关闭错误组合、真实task取消与超限前零额外投影用例；pending81项，四模块340 passed。最终扩大回归与独立复核中，尚不记为完成；不把此前组合相加。
- 主代理最新版扩大Connector35模块1655 passed，三文件Ruff check/format通过。独立最终审阅通过，无剩余阻断：27模块1450 passed（含pending81及notice delivery/snapshot），额外双GET×7类primary×2种cleanup异常28组合均保留安全context/cause；22节点原生树弱引用全部回收，permission在form GET前释放；真实来源换代及同ID升级/settled冲突探针通过。以上有重叠，不相加。
- 本单元仅完成原生pending的安全只读读取/投影，不发通知或清dirty，默认Provider仍关闭。后续13.34接可靠outbox与实际scoped Host；不推送/部署或操作真实服务/模型。
- Server10模块最新版275 passed，13项跨解释器桥接全部执行。首跑桥接因未传显式Connector隔离路径被安全门禁拒绝（零真实连接），补齐DATA_DIR/KV/ATTACHMENTS后重跑exit0；Server数据库/Redis环境始终清空。限定diff通过。

### 13.34 P2c-3 pending可靠通知校准与回执接线完成记录

- 下一单元新增单native session的NoticeReconciler，使用13.33 reader与既有ReliableNoticeOutbox，通过实际matching RuntimeInstanceHost.publish_notice_delivery接专用可靠通道，不走legacy ingest、fallback队列或普通通知。调用方传原WindowTicket与runtime共用publication lock，另提供该outbox/session唯一owner的reconcile lock，锁不同、顺序session→publication；不创建跨会话cache、任务、重连或无限等待队列，owner数量/等待者由后续runtime限流。
- outbox key对Host namespace、runtime ID、source generation和AA session做tuple哈希，scope字段必须与scoped Host实际绑定一致；构造与每网络边界校验Host身份、source、endpoint、原session ticket，不拿新ticket给旧结果背书。新来源/新AA session不继承旧notice状态。一个storage key只能有一个owner，runtime须复用同一协调器，不能并发创建多个outbox实例。
- 每次校准先admit/reset并取得回执，再调用reader完整读pending，回调仍保留原ticket。包装sender在获取publication lock后、实际HTTP前、返回后均检查门禁，过期回执不交给outbox checkpoint；正常网络异常固定脱敏，CancelledError透传。存储失败/取消/来源或窗口变化均令本owner内存ready失效，旧意图保留待下次原生重校准；为outbox补公开无IO invalidate方法，不在错误清理时写盘或遮盖原异常。
- 校准后最多显式drain八个有界batch，每批后让出并复验；遇reject/superseded/needsResync或无进展立即返回未完成，不自动重试。既有outbox只对严格ACK单位CAS更新，旧open从完整pending消失才结算；坏尾读取不结算、已settled身份重现仍报native_identity_conflict。容量包括terminal/fact，不能为新pending静默驱逐旧open；容量不足显式失败，不宣称原生数据有误。
- 结果仅含本轮读到的permission/form数、upsert checkpoint数、请求数、拒绝/取代数及snapshot_ready，不携带原生正文；snapshot方法每次检查原来源/窗口，再委托outbox.authoritative_snapshot，只有所有当前意图ACK且无重校准需求才能返回。仍不清session/window dirty，不把notice ready等同history/meta/inventory或整个P2完成。窗口稍后失效时本方法拒绝旧snapshot；空闲时不会主动推送失效，runtime仍须先invalidate window并取消/await旧owner。
- 测试实际Client→reader→outbox→scoped Host→严格receipt（合成原生数据）：admit/reset先于两GET，空集合/消失结算/稳定ID升级，512分批、partial/坏尾/超时/拒绝/来源变化/锁等待/取消、KV失败与重启、snapshot门禁、无fallback/无隐私外泄；独立审阅、测试、文档更新后独立提交。默认Provider、真实服务/模型、部署与push仍关闭。
- 独立设计审阅通过，无新用户决策。完整锁顺序session→outbox内部send→publication；调用方不得持publication调用reconcile。锁等待取消/校验失败尚不拥有attempt，不失效他人正在运行的校准。获锁复核后才建立本次attempt；invalidate同时废止attempt和最后snapshot ticket，sender在publication锁前/后、HTTP后检查原attempt身份，防单独invalidate后在途控制请求继续。请求数只计delivery控制/upsert请求，不含两个GET或ACK条数。
- snapshot仅代表最后完整pending校准且全部ACK的当前原ticket，不接受新ticket为旧值背书；窗口清理移除ticket后也拒绝。长期清dirty后的RPC snapshot证书/恢复属于后续整体runtime门禁，本单元不放松检查、不注册RPC。八批是硬上限，不保证未来大typed项都能送完，也不保证新旧notice能在512容量中任意周转。
- 已实现NoticeReconciler及IO-free outbox.invalidate，PendingNoticeReader增加单次调用guard；明确单独owner失效时也能在permission返回后阻止form GET，而非只依赖source/window。首组四模块237 passed、扩大Connector36模块1698 passed；新增来源换代/容量不驱逐/每yield/跨owner发布锁6项后，四模块243 passed。新来源测试最初错误认为同target fence必需确认，已改不同startup连接世代后真实确认new，不修改来源连续性行为。
- 新增Server双向鉴权离线桥接2 passed：实际Client/reader/outbox/Host请求原样进入/connector/notice-delivery，Server回执原样回传；正例两轮open→消失resolved，同IDrevision1→2与lease换代；负例AA session已绑定Codex，admit拒绝且零原生GET。只使用合成原生响应，无真实服务或模型；最终扩大回归/独立审阅中。
- 最新正式用例notice_sync57项，含构造损坏/超额持久状态统一脱敏与6个真实task取消；四模块251 passed。主代理扩大Server14模块525 passed，新增2项及既有13项跨解释器桥接全部执行，无skip，均exit0；Server桥接Ruff check/format通过。
- 独立最终审阅通过，无剩余阻断：最新版四模块251 passed、四文件Ruff check/format与限定diff通过；此前独立扩大34模块1726 passed、桥接2 passed及额外15组真实取消/Host换代探针通过。不与重叠组合相加。构造载入持久outbox统一脱敏，只在reconcile保留已知identity/capacity/protocol类型；两文档已统一。
- 本单元只提供当前校准原ticket上的notice证据，不清dirty、不注册RPC/Provider；长期snapshot、owner/持久key回收、整message消失和整体恢复调度仍是门禁。独立本地提交后继续下一单元，不推送/部署或使用真实OpenCode/模型。
- 主代理最新版扩大Connector36模块1712 passed，四文件Ruff check/format通过，exit0；不与此前1698/1704或独立组合重复相加。

### 13.35 P2c-3 整message缺失的hash-only布局证据完成记录

- 前置可靠通知已提交a356b076。整message消失仍是Provider门禁；本单元先补完整布局中的present/absent证据，不发布删除、不存储原生message ID或正文，也不伪造可请求ID。后续隐藏wire/planner/journal及HistoryReconciler接线独立实现；这里不能声称消失卡片已被隐藏。
- TimelineIndex显式升级SQLite v4，保留既有messages/parts/receipts及binding/incarnation/revisionFloor格式，新加layouts(session,revision,observed)与presence(session,native_hash,layout_revision,present)。两表只存AA session、固定hash、计数/revision/0或1；不额外持久化payload或Server回执。正常初始化在原DB校验后事务内从v1/v2/v3迁移，新表为空，不把历史旧布局猜作完整缺失证据；新来源清理仅限已有受控索引并保持先校验旧binding，后新generation规则。
- 每次finish_layout只在合法终页/现有顺序与容量校验后，同事务提交本session新revision和全部已知message的presence：staging出现为present=1，其余为0；observed等于本轮staging计数。新空会话也记录完整空布局，因此应受1024 session硬限，不能靠空历史无限长layouts。原message/part槽永不重排或删掉，消失后回来仍用原槽；出现新message插在旧已知项前面继续拒绝，不绕过现有append-only约束。
- begin_layout立即废止该session旧布局证书/presence（事务内），防失败/取消的新扫描后还读取旧缺失证据；其他session不受影响。index-wide history lock仍覆盖两遍读取与后续缺失发布。finish后的证据只证明第一遍完整布局：后续必须第二遍ID指纹/计数穷尽、原source/window仍current，才可用于隐藏。磁盘presence本身不是native事务、ACK或长期删除授权，重启须重新原生校准。
- 新只读missing_message_page方法要求matching source/native session和完整LayoutCommit revision，使用固定hash keyset游标，每页最多1000条，返回hash+message槽及next游标；不还原原生ID，不一次加载全部缺失项。新扫描/更高完整布局使旧revision不可用；旧source、跨session、无布局、坏游标/超限、损坏presence或计数不一致一律拒绝。这里只枚举候选，不发墓碑或清dirty。
- v4初始化校验精确schema、外键、两表行数/计数/revision/boolean和完整覆盖；受63MiB主DB/64MiB journal/总消息与session上限约束。迁移/写盘/KV失败沿既有typed脱敏/隔离策略，不删除或重建用户数据；PartLedger/ReceiptJournal仅把原version==3检查扩大为明确3或4，其余合同不放宽。
- 测试：各旧schema真实迁移、原有part/receipt/floor保真、迁移失败与DB/KV crash gap、空会话容量、多session缺失/重现与稳定槽、失败扫描旧证书失效、分页/游标/旧revision/来源轮换、损坏表shape/覆盖/计数/foreign key/预算；全回归、独立审阅、文档后单独提交，不接真实服务或启用Provider。
- LayoutCommit补source generation与DB incarnation，page同时比对它们和session/revision/observed，不只比较裸revision，防同revision不同索引实例混用。after游标必须是该当前布局的absent成员；返回固定hash与first_order_seq，既不恢复native ID，也不以其冒充可请求source。证书失效/无证据不是“空缺失页”，调用方必须重读，不能清dirty。
- 独立设计审阅通过，无新增用户决策。另加本TimelineIndex实例内有界原对象能力registry（每session最多1个、总计最多1024），finish并成功落KV floor后才授予；begin立即撤销，initialize/新实例不恢复。即使持久字段相同，复制/重建的LayoutCommit或重启前对象也不得读取missing证据。完整覆盖只针对有layouts行的session；无layouts的迁移旧session必须零presence。保留V1/V2/V3精确schema，source清理先presence再layouts，其后旧表；旧迁移故障注入与新增v4步骤均须真实命中并验证rollback。
- 实现及四模块首轮重新验证228 passed；上一轮进程最终结果已丢失，不引用中途输出。此前旧三模块首跑179 passed/1 failed：v4新增两表后64KiB测试预算不足以完成bootstrap，已仅将“填满后旧映射可读”测试预算调为128KiB，生产63MiB预算不变；另补真实64KiB bootstrap失败保留半成品、零capability且不自动重建的回归。协议已补v4迁移/能力/分页/后续删除门禁，扩大回归与独立实现审阅进行中。
- 独立审阅复现nullable外键漏洞：NULL session/native的presence行会绕过SQLite外键检查且不属于任何被遍历的layout。已补全局LEFT JOIN确保每条presence匹配layout/message，新增三个真实NULL变体负例并复核；不只依赖foreign_key_check。
- 最终主代理扩大Connector1772 passed，Server14模块525 passed（15跨解释器桥接均执行、无skip），七文件Ruff check/format和限定diff通过；独立最新版35模块1792 passed、七文件检查及协议/计划审阅通过，无剩余阻断。与此前228/1769/284等重叠组合不相加。本单元仅第一遍布局证据，默认Provider关闭，不发布删除、不清dirty；本地独立提交后继续专用hash-only隐藏wire/ledger，不推送或部署。

### 13.36 P2c-3 整message缺失的专用隐藏wire与ledger完成记录

- 前置布局证据已提交6faa190c。本单元新增专用PreparedMissingMessage/MissingMessageLedger，不放宽现有PreparedMessage/native-ID planner。只把已知absent hash下的持久parts变成同AA item ID/同order的隐藏事实，不发布网络请求、写receipt、清dirty或启用Provider。
- prepare要求当前TimelineIndex原LayoutCommit、matching source/session/generation/incarnation/revision/observed及当前absent成员，事务内复核持久布局和目标message/presence。保留page完整覆盖校验，抽取常数时间的原对象/布局头检查供ledger复用，避免每个缺失message都重新遍历十万条presence。原生第二遍计数/指纹及原ticket仍是后续发布授权门禁，本地准备不是删除授权。
- 每次只读取该hash的有界旧parts，校验hash/slot/revision/digest/hidden及root槽0，统一分配新全局revision；固定空system/done、hidden=true/partial=false，沿用原AA item ID/order，更新既有parts事实，不删映射。没有旧parts返回None，不制造root或空卡片、不分配revision。重复缺失仍重新准备墓碑；消息回来由既有PartLedger恢复原身份/槽。
- source仅使用真实native session、runtime/runtimeId、itemType=removedMessage及derivedKey=[removedMessage,native hash,AA item ID]，完全省略原生itemId；hash不冒充msg_*。canonical helper只校验wire形状，隐藏权限必须来自ledger范围解析；后续专用planner/journal也必须复核ledger事实，不接受任意hide列表。
- 测试同ID/槽/新revision、全部part隐藏与重复/恢复、零parts无假卡片、原对象/旧scan/跨session/来源轮换、坏presence/parts/预算与事务回滚/DB-KV gap、固定空wire与不暴露native ID/正文。继续扩大回归与子代理审阅、同步两文档后独立提交；不使用真实服务/模型，不push/部署。
- 独立设计审阅通过，无新增用户决策。PreparedMissingMessage显式携带generation/incarnation/layout revision与原LayoutCommit、native hash、message base及本次revision，独立类型被原planner/journal拒绝。候选helper不是全session完整性审计，后续coordinator必须先经page全覆盖校验并持index-wide history锁；hash-only不能重算root ID，只校验受控持久root槽0，不能宣称重新验证过native root映射。
- 首轮新用例通过，五模块执行到65 passed时发现page重构把损坏布局错误提前分类为layout而非storage；已恢复先完整审计再比对原证据的顺序，重跑五模块259 passed。真实Server模型桥接首跑1 failed/11 passed，揭示通用Host序列化会回填AA item.id到缺省source.itemId；已增加严格限定OpenCode+removedMessage且原source无itemId的省略例外，其余Runtime/正常消息/显式itemId回填行为不变，并补五种形状回归。桥接/扩大回归和独立实现审阅进行中。
- 最终新模块46项（含六种Host形状、合成owned facts的1026项全块隐藏/1027坏尾整事务回滚），主代理扩大Connector1818 passed、Server14模块526 passed（新增真实模型桥接及既有跨解释器用例均执行、无skip）。独立最新版新模块46 passed、此前扩大36模块1835 passed、相邻六模块274 passed和Server模型桥接12 passed，无剩余阻断；重叠组合不相加。五文件Ruff、四文件format及Host改动函数501–530范围format通过；Host整文件存在原有格式差异，未顺便全文件重排；Server桥接Ruff/format与根目录限定diff通过。
- 两文档及代码独立最终审阅通过。本单元不接planner/journal/publisher，不改accepted receipt、不清dirty、不启用Provider；本地独立提交后继续专用有界批次/回执。默认关闭、真实测试/部署/push门禁不变。

### 13.37 P2c-3 整message缺失的专用有界批次与receipt完成记录

- 前置隐藏准备已提交7cc90e60。专用plan_missing_batches只接受PreparedMissingMessage，核对hash/base/revision和内部provenance、精确空hidden wire、无itemId的removedMessage source/derived tuple、同block唯一升序；纯planner不能确认index原对象或删除授权。抽取原records→batch纯编码尾部复用100项/500KiB、strict完整请求512KiB及4MiB冻结计划上限；原native planner的根/native source及形状校验不放宽。
- 新MissingMessageReceiptJournal与原journal独立attempt/active，但共享receipts表。prepare与ACK的同DB事务内复核index原layout capability、target absence及完整saved-part集合（含所有part ID/槽/digest/revision），旧layout/旧attempt/同hash新prepare/native恢复后旧ACK返回None或typed来源错误，不清新pending。原native与missing两方向intent覆盖均需CAS保护，accepted旧事实保留。
- 回执整批严格验证、按notification单位checkpoint并一次消费；部分拒绝/superseded保留pending，不把部分成功称整个message完成。DBcommit→KV floor后才返回，失败清active、不持久payload或native ID、不跳过原生重读；无parts的None不进入planner/journal。只提供本地计划/回执API，不接网络发布/history或清dirty，不启用Provider。
- 独立设计审阅通过，无新增用户决策。测试provenance/形状篡改、完整part集合/跨scope、新scan/initialize/source/incarnation、重复prepare/旧ACK/双方覆盖、坏尾回执/部分拒绝/重复ACK、事务/commit/KV gap、1026项跨批和真实Server展开预算；实现、扩大回归、独立审阅、两文档后单独提交。
- 已实现专用plan/journal与_missing_base事务内目标guard，原native planner仅抽取纯编码尾部。四模块首跑207 passed/1 failed：测试用part revision下降模拟更新会按既有receipt合同触发storage隔离，已将探针改为合法更高revision/新digest，生产校验不放宽；重跑208 passed。另补形状有效但不完整集合、4个真实write/commit故障及全拒绝测试，新模块52项，扩大Connector1870 passed；四文件Ruff/check/format通过。
- 新Server模型桥接13 passed（无skip），含合成受控1026个saved slots的专用计划跨批、真实Server nullable source/模型展开后的500KiB通知与512KiB完整请求预算；只模型/格式验证，不称已送达。Server14模块扩大回归与独立审阅进行中，默认Provider/真实服务/模型/部署/push仍关闭。
- 最终主代理扩大Connector1870 passed、Server14模块527 passed（17跨解释器桥接均执行，无skip）；独立最新版37模块1890 passed、真实Server模型桥接13 passed，四个Connector文件及Server桥接Ruff/check/format、根目录限定diff与两文档审阅通过，无阻断。独立原native planner等价探针：0/1/100/201/1024文本parts及中文/引号/反斜线，5种shape/6请求payload bytes与receipt refs对HEAD旧实现精确一致。与208/266或其他重叠组合不相加。
- 本单元仅专用计划与本地receipt API；没有网络发布/History接线，不清dirty、不默认注册Provider。单独本地提交后继续两遍历史校准后的隐藏发布与原ticket/Host/endpoint护栏，不推送、部署或操作真实服务/会话。

### 13.38 P2c-3 两遍历史校准后的缺失发布接线完成记录

- 前置专用批次/回执已提交b251bc96。新增MissingMessagePublisher，仅走匹配scoped Host strict通道，共享runtime publication锁和原read ticket；强制同步guard，调用后必须返回None（异步/无效guard不当成已执行）。guard同时证明第二遍完整屏障、原client/endpoint/limits、原layout/ticket。零parts记skipped、不发请求/分配revision，仍guard与yield；部分拒绝立即停止，不自动重试。
- TimelinePublisher普通路径保留独立调用的可选guard，但History必须传入；两路径每次publication锁前后、Host await返回后且journal ACK前、显式yield后复核原source/ticket与完整Host fingerprint（connector/type/id/sourceKey/namespace）。History另外固定构造时client/endpoint/limits，避免等到publish_message返回后才发现native来源变化、却已ACK。没有把新ticket换给旧读取背书。
- History只有第二遍合法EOF、count与ID digest完全一致后才进入missing分页，原index-wide history锁保持至结束；完整page审计后逐hash发布，只保留有界页。最多100页、每页1000候选，打满仍有cursor显式incomplete，不误报完成；最后一项/yield之后再复核。扩展尾部candidate/attempted/published/skipped/accepted-items计数，原present计数/representation_complete语义保留，全部本轮单位接受才read_complete=true；这仍非meta/notice/整体session ready，不清dirty。
- 独立设计审阅通过，无新增用户决策。测试第二遍坏尾/漏项/错序零整message墓碑、消息消失/恢复同ID/槽、无parts skip、历史锁/发布锁等待换代、Host期间endpoint/limits/五字段binding变化零ACK、部分接受/取消/页上限边界及真实Server strict往返回执。实现、测试、独立审阅、两文档后单独本地提交；Provider/真实服务/模型/push/部署继续关闭。
- 实现已完成。独立审阅指出MissingMessagePublisher继承后会暴露不适用的publish_message，已抽私有共用strict发送基类，两个public publisher各自唯一业务入口；锁前/后都复核，guard返回后再检查source/Host/ticket，防同步回调自身失效。保留既有错误分类，构造/在途不匹配runtime type/id仍ValueError，其余有效Host fingerprint变化为CalibrationChanged。
- 首次旧三模块135 passed/1 failed来自旧用例假设“整message缺失暂不隐藏”，已更新为分别验证part墓碑与removedMessage墓碑；新增恢复用例首跑109 passed/1 failed将本来隐藏的message根节点误断言为可见，已改为逐ID比较原hidden值，未放松生产逻辑。最新版四模块143 passed；新增Server双向鉴权桥接4 passed（含新增whole missing/restore正反例，原两例保持），均exit0。零parts额外revision、二遍坏尾零hide、原client/endpoint/limits等值换对象和closed状态在ACK前拒绝、缺失计数、部分ACK、压缩上限边界、最后skip/发送yield失效和取消重读均已正式化；继续扩大回归/最终独立审阅。
- 最终主代理扩大Connector1934 passed、Server14模块529 passed（19项跨解释器桥接均执行，无skip）；独立最新版39模块1954 passed、真实Server strict桥接4 passed及8组额外来源/恢复/分页探针通过。专用publisher正式用例38项，包含native/missing两条路径的Host五字段矩阵和双journal释放断言；六Connector文件及Server桥接Ruff check/format、限定diff与两文档最终审阅通过，无剩余阻断。与143/1949等重叠组合不相加。
- 本单元只实现合成REST二遍历史→实际strict Host/Server回执→本地checkpoint闭环，不等于原生E2E、整体session clean或实时恢复调度。仍不清dirty、不注册Provider/RPC、不push/部署/操作真实服务；独立本地提交后继续原ticket整体校准前置护栏。

### 13.39 P2c-3 同一原ticket的状态/通知读取护栏完成记录

- 前置历史隐藏发布已提交b7726ce6。整体校准仍不能简单把现有三个result拼接：SessionReconciler目前自行begin_session，会废掉调用方原ticket，且meta/state发布未共享runtime publication锁；PendingNoticeReader/notice ACK边界也尚未固定原client/endpoint/limits对象。先补这些前置条件，再独立实现整体owner/clean证据与恢复调度，不跳过快照、库存或dirty门禁。
- SessionReconciler新增可选原ticket与同步guard、runtime publication锁；省略ticket保留已有单独校准行为，传入后必须原对象current且native session匹配，锁等待后不换新ticket。完整meta/source/state intent准备及strict发送/ACK处于共享publication锁内，读阶段不占该锁；内部会话读锁→publication，调用方不能反向持锁。guard锁前/后、每个native await后、Host返回且ACK前、anchor await后和返回前执行，拒绝非callable/async/非None，并在回调后重检fence。
- 固定SessionReconciler构造时的client/endpoint/limits和Host，原来源/endpoint、8MiB响应预算、closed状态及matching scoped Host五字段在各边界复核；既有通用Host测试入口保留，但不冒称其具有运行实例绑定，未来整体owner必须用匹配scoped Host。PendingNoticeReader同样固定原三对象与closed检查，从而NoticeReconciler在permission→form读取之间及HTTP回执→outbox checkpoint之前拒绝换对象，不等后续snapshot才发现。
- 测试既有单独调用兼容、传原ticket贯穿/错误session/伪造与锁等待失效、publication互斥与取消、read/Host/anchor期间原对象或Host五字段变化零后续GET/零ACK、同步guard与post-guard复验、pending/notice旧回执不checkpoint；完整扩大Connector/Server回归、独立审阅、两文档更新后单独commit。仍不清dirty、不注册Provider/业务写/RPC、不使用真实服务、不push/部署。
- 独立设计审阅通过，无新增用户决策。同步guard必须显式传原ticket，非法guard在begin_session/首次GET之前拒绝；publication锁省略时仅standalone局部串行，不称runtime-wide。锁序明确为Session读锁→publication→identity anchor；整体owner将要求matching scoped Host+显式共享锁。anchor沿用“此前strict accepted的不可变creation事实”语义：等identity锁期间窗口/对象变旧可能仍落anchor，但后续三项checkpoint一概不得ACK，不承诺整段原子；真实锁等待和取消已补回归。
- Session原ticket/publication护栏与PendingNoticeReader原对象/closed/sync-guard均已实现；既有状态/历史三模块172 passed，本单元四模块首轮306 passed（均exit0），新增guard不返回None/误传协程先关闭后拒绝、两把锁等待/取消、原client三对象/Host五字段/closed、旧accepted保真和notice admit/reset/upsert零checkpoint均已正式化。随后补共享publication互斥/原standalone坏预算与closed不换ticket等回归，继续扩大测试与独立最终审阅。
- 最终四模块310 passed、主代理扩大Connector2015 passed、Server14模块529 passed（19项跨解释器桥接全部执行，无skip）；独立稳定最新版40模块2035 passed、Server notice+timeline实际HTTP/strict回执桥接6 passed及8组Session探针通过。五文件Ruff check/format、限定diff和两文档最终审阅通过，无阻断；与306/188/131等重叠组合不相加。独立审阅发现读锁测试create_task后立即失效未证明确实排队，已改entered guard事件等待后再触发change/cancel并重新验证。
- 本单元仍只提供各组件共享原ticket/来源/发布锁的前置护栏，不实现整体owner、清session dirty、长期snapshot或恢复调度；默认Provider、真实服务/模型、push/部署继续关闭。独立本地提交后继续整体校准及订阅生命周期接线。

### 13.40 P2c-3 有界原对象clean证据与owner失效完成记录

- 前置原ticket护栏已提交5a222498。整体owner不能用epoch+“session不在dirty”给旧缓存背书：同session收到事件后，被另一次ticket校准清理，会产生ABA，使旧快照误判仍有效。新增LiveEventWindow内有界SessionCleanProof原对象registry，不能从裸clean状态、复制proof或重启恢复授权；整体owner后续在原ticket完整ACK后同步seal，冻结notice snapshot后凭该proof提供缓存。
- seal_session只接受当前原session ticket，不进行IO/await；撤销ticket并清该session dirty，同时授予唯一原proof。is_sealed核对原对象/epoch/connected/session作用域及当前registry，不接受值相等的副本。局部事件、begin_session、reset/断线/overflow均撤销对应或全部proof；legacy mark_session_reconciled继续不发proof，不能把旧owner重新合法化。
- proof registry最多window.limits.max_tickets（≤32），与active ticket registry分别有界，总最多64个session token，另1个inventory ticket；超限FIFO撤销最旧proof，不能让被驱逐对象继续认证缓存。驱逐只撤销cache证据，不把已接受的Server事实变脏，避免>32会话无休止互相驱逐/重读；取不到proof的后续snapshot必须重新原生校准。proof不是inventory work，mark_inventory_reconciled可保留它，仍须自己的原inventory ticket与无dirty/active session门禁。
- invalidate_session(token)仅在原current session ticket或原sealed proof仍拥有权限时，撤销并标该session dirty；复制/旧/跨owner被替代token返回False，不修改新owner、其他session或connected状态。无fake事件、无IO、无任务与自动重试，窗口满额失效仍走现有runtime重新校准规则。这里只新增受控清理/证明API，不调用它清业务dirty、接RPC或启Provider。
- 测试同对象授权、seal单次消费、ticket/proof复制与伪造、session局部/全局事件、disconnect/reopen/overflow、begin/legacy clean ABA、新owner保护、FIFO上限及inventory保留；合成事件状态机与既有窗口/历史/notice扩大回归、独立审阅、两文档后单独commit。没有新增用户决策，不使用真实服务或push/部署；下一单元直接组合整体owner。
- 独立设计审阅通过，无新增用户决策。有效invalidate同时撤inventory ticket，防旧库存token在后续再次clean后复活；失败CAS零副作用。若mark_dirty触及既有dirty上限，会按原规则全局reset而撤销其他owner，此为局部失效的明确容量例外。proof仅诊断epoch/serial/session，权限唯一来自registry中的原对象，不能重建；不要求runtime_dirty=false。
- 实现和首轮七模块354 passed，两个文件Ruff check/format通过；新正式测试含三组各300步有界状态机模型、真实ABA、原ticket消费后不能撤新proof、两个FIFO独立容量及inventory门禁。协议已同步，继续扩大回归与独立最终审阅；尚未在生产runtime调用seal清业务dirty。
- 最终新模块27 passed、主代理扩大Connector2042 passed、Server实际HTTP/strict回执桥接6 passed（无skip）；独立稳定最新版41模块2062 passed、Server桥接6 passed、24 seeds×800共19200步公共合同模型与容量/生命周期/旧inventory重clean ABA探针全部通过。新默认32+32+1硬界和valid invalidate→同epoch再seal后旧inventory永不复活已正式化；两文件Ruff check/format、限定diff及两文档最终审阅通过，无代码阻断；与354等重叠组合不相加。
- 本单元仅window受控capability API，没有整体owner调用、业务dirty清理、持久proof/RPC/Provider注册。缓存proof驱逐不等于Server事实失效；整体owner仍须独立固定source/Host/client/布局及冻结notice值。独立本地提交后直接实现三组件整体校准owner，不使用真实服务/模型、push或部署。

### 13.41 P2c-3 单session整体只读校准owner完成记录

- 前置clean能力已提交5e6accf1。新增SessionCalibrationOwner，绑定一个native/AA session、原source/client/endpoint/limits、matching scoped Host原对象/五字段、同TimelineIndex及其源；内部唯一持有Session/History/Notice三个reconciler。调用方必须提供不同的overall/session、index-wide history、runtime publication锁；Notice用私有独立锁，锁序overall→各子读取/内部锁→publication→identity，不能整体持publication再调用子模块。owner不创建任务或重试，未来runtime仍须先admit最多32 owner并限制等待/在途任务和聚合缓存字节。
- 获overall锁后才能创建attempt nonce和唯一begin_session ticket，等待者取消/失效不得invalidate正在运行owner。按meta/source/state→两遍history含缺失→pending/notice顺序，以同一原ticket校准并在每个边界复核owner。owner.invalidate同步CAS撤其原ticket/proof、释放缓存并Notice.invalidate，不IO/造事件/开任务；runtime随后cancel并await自己的任务，旧异常finally仅凭attempt对象身份清理，不碰新owner。History暂不新增external guard：owner失效时CAS撤原ticket，其内部每await的原ticket门禁自然阻断ACK。
- ready必须三个结果AA scope一致、meta三项严格ACK、history.read_complete且representation_complete、notice.snapshot_ready且当前snapshot成功，Session的blockingPending布尔还须与本轮notice完整pending数量是否非零一致；矛盾/partial/未ACK只返回结构化not-ready原因并保留dirty，不制造热重试。完整不等于原生跨REST事务、无SSE延迟、库存/runtime ready或写权限。
- 原ticket仍current时取得并冻结已ACK notice snapshot，单owner缓存最多1MiB（可下调，不能上调，含空pending的scope/lease/watermark）。原对象/布局再复核后同一无await尾段seal并保存proof+冻结值；缓存超限明确not-ready，不静默截断或丢pending。owner.snapshot只凭自身原attempt、CleanProof、原client/Host/source和原layout能力返回新JSON副本，不接受新ticket、不调用清票后已失效的子Notice.snapshot；缓存不持久化/不跨重启，FIFO proof撤销必拒绝，不能因dirty=False恢复。
- 测试实际合成REST→三个真实reconciler→scoped Host/strict/outbox→seal，空/非空pending、部分ACK/不完整history/representation gap/pending矛盾、缓存上限、每个锁与Host/最后yield取消、独立invalidate、来源/原对象/布局/ABA/FIFO与seal后失败精确回退；已有Server鉴权HTTP离线桥接扩整体owner正反例。独立设计与实现审阅、扩大回归、两文档后单独commit，不注册Provider/RPC/运行时订阅、不清runtime dirty/库存、不使用真实服务或push/部署。
- 独立设计审阅通过，无新增用户决策。reconcile入口捕获generation，获overall锁后复核，public invalidate递增generation，防失效旧waiter重新begin；等待者取消本身不伤运行attempt。History返回后立即无await捕获原LayoutCommit，核对session/revision/count，后续notice、seal及snapshot均复核该原capability与持久头，不以尾部“最新layout”给旧读取背书。snapshot精确核对runtime/runtimeId/sessionId/sourceNamespace四字段、pending完整数量与blockingPending，不能只比较两个布尔。
- ready仅表示这一原ticket的完整读取/严格ACK与完整通知缓存，不承诺原生状态确定；state_calibrated独立表达，时间戳tie或未锚定outcome仍保留原投影的disconnected/uncertain。冻结值按完整UTF-8 JSON计≤1MiB，含scope/lease/空notices/settled watermarks；这不是整个owner总内存预算，Notice outbox还有最多4MiB持久state及临时解码副本，未来runtime须综合限制聚合内存。checkpoint维持唯一runtime-owned key生命周期，各session可持同identity/KV的无缓存句柄；完整prepare→send→anchor→ACK共享publication锁，防丢失其他session行。
- 实现已完成，首轮新模块94 passed，含14个真实native/Host await的cancel/invalidate矩阵、Host五字段四阶段与双owner checkpoint并发/交替/写盘失败fence。独立初审已落实seal后尾部任何异常均按completed标志撤销本attempt；更换owner.window时cleanup仍只撤原window的原token。Server整体HTTP桥接首跑3 passed/1 failed为负例预期错误：不可变runtime身份冲突是整批HTTP400，不是200逐条拒绝；现按safe ProjectionUnavailable、dirty保留、proof零校验，继续重跑/扩大回归与最终独立审阅。
- 新模块稳定112 passed，补state_calibrated=false仍ready、三类seal后错误/精确UTF-8阈值、旧task/newproof、scope四字段/数量/最后notice返回失效及整message隐藏闭环。首次扩大2153 passed/1 failed采集了该测试修正前的断言，把仍存在msg_one自己的隐藏root也计入msg_two缺失hide；已限定原msg_two IDs，稳定文件重跑扩大中，未放宽生产校验。Server14模块531 passed（21跨解释器桥接全部执行，无skip），独立owner+timeline真实HTTP桥接8 passed。owner的layout护栏在整体join边界执行；Notice内部已接受的pending事实可保留，但布局变更后整体必拒绝seal，不承诺内部逐await零ACK。
- 稳定文件主最终Connector2154 passed（exit0），六相关模块独立395 passed，同进程缺失hide用例重复10次均通过；未见fixture/patch泄漏。独立真实组件五组额外探针通过：seal后known/unknown/cancel精确撤proof且accepted KV不改，unknown无敏感context/cause；旧cleanup不脏新proof；generation旧waiter拒绝；UTF-8恰限接受/少1字节拒绝、合法>1MiB不截断；原window撤销与foreign window隔离。三Connector文件、Server桥接Ruff check/format和限定diff通过；扩大独立/两文档最终审阅收尾中，默认Provider/真实服务/模型/push/部署门禁不变。
- 最终独立42模块2174 passed（含owner112）、Server真实鉴权HTTP/strict两模块8 passed无skip、五组额外探针、Ruff/format、根目录限定diff和两文档完整差异均通过，无剩余阻断；与主2154/首轮2156等重叠组合不相加。单独本地提交后继续runtime恢复/资源调度；本单元没有Provider/RPC/订阅接线，不等于P2c-3完成或原生E2E，不push/部署/操作真实服务。

### 13.42 P2c-3 runtime有界校准调度与notice持久聚合预算（完成）

- 前置整体owner已提交d7a36563。本单元组合实际owner的runtime-owned调度池：最多4个resident owner/在途worker、32个等待调用者；同session单飞，调用者取消只离开等待，不取消共享worker。全busy或等待者满立即返回安全容量错误，不隐式创建无限等待队列；空闲LRU只释放clean缓存证明再移除，不伪造native变更。失败/not-ready只结束本轮，无自动重试或定时器；未来SSE/恢复层显式决定下一次请求。
- 同runtime所有owner共享原index-wide history/publication锁；每owner缓存预算收紧为256KiB，四份共1MiB。outbox现有每owner4MiB以及临时副本必须计入部署内存预估；这些是encoded边界，不承诺等量RSS。每个worker和完成回调都由pool登记并观察异常；revoke同步IO-free撤原owner与cancel原task，旧finally凭entry身份不能移除替换owner。reset/close先停止admit、撤所有owner并cancel，再由唯一owned cleanup任务await所有worker；调用者取消不disown清理，reset完成后才允许新请求，close永久拒绝。
- 持久notice不能因LRU驱逐或source-new无限累积。已实现runtime-owned BudgetedNoticeStore，只包Notice outbox get/set，同步从真实JsonKeyValueStore reload，校验所有代的opencode.notices.<hash>键≤1024、单份≤4MiB、聚合≤16MiB；write完整保留其他runtime-owned KV事实，不跨await缓存document。standalone旧接口保持不变，pool强制注入统一budget。容量显式拒绝，不自动删open/settled/旧代facts，重启/换代不能绕过；需要回收时另走明确存储恢复流程。本单元不实现破坏性GC，也不把磁盘容量当可安全丢弃settled身份的许可。
- 测试真实owner的同会话合并/不同会话硬界/空闲LRU、取消等待者/最后等待者/worker错误、reset/close途中取消和重复close、旧任务不伤新owner；真实临时KV的单项/总量/键数/重启跨代/损坏/写盘故障/保留无关键。构造/get已发现坏或超预算才承诺零发送；set增长时才触容量可保留此前meta/history ACK，但不得seal/ready，不宣称整轮零网络。实现、扩大测试、独立审阅与两文档后单独提交；本单元不接Provider/RPC/SSE/库存，不清runtime dirty，不使用真实服务/模型或push/部署。
- 独立设计审阅通过，无新增用户决策。4个slot包括已cancel但未done的retiring worker；同key直到旧task实际结束才可重新admit，不能因revoke提前释放容量。32waiter含leader和上一代尚未执行finally的调用，只增减不reset；worker无waiter仍完成一次，done回调取异常并按原entry CAS清引用，不自动重试。reset/close并发复用唯一shielded cleanup，close可将reset升级为永久关闭；全部控制入口先IO-free检查原event loop，异loop不能先撤任务或改状态。借入client/window不关闭、不重绑；换source/client必须close旧pool后新建。
- BudgetedNoticeStore持原JsonKV._lock覆盖完整read→validate→write，同步reload无跨await缓存，set按替换后总量计算，保留所有非notice键。reserved前缀坏suffix/非object/非有限JSON/非法Unicode/depth>64均安全storage错误并fence来源；合法容量触顶不fence来源，不删任何代的facts。预算按canonical UTF-8 value bytes计，key/framing、其他KV数据和RSS不包含。真实默认1024键、4MiB×4恰16MiB、实际source-new后旧键仍计数、原子写失败及零敏感context已正式化；三模块213 passed（新storage30），首跑211 passed/1 failed仅测试误用只接受Mapping的JsonKV.set注入non-object，现用正常write_document构造坏raw值，生产未放宽。
- pool代码已实现，测试补齐中；审阅发现worker完成至caller恢复之间仍可能revoke，已让内部worker携带原attempt，caller返回前重检原pool generation/entry/scope，ready必须同原attempt仍sealed，不能返回新attempt背书的旧ready。重复revoke/reset只cancel一次，防第二次cancel打断worker的已拥有清理。
- 实现审阅又落实两个活性修正：idle LRU若用invalidate会把已ACK会话重新标dirty，库存超过4会话时可能循环；现新增window.release_session_proof原对象CAS仅撤缓存能力、不动dirty/inventory/epoch/serial，owner.release_cache拒绝持锁或未seal的活动校准，只有确认idle的pool LRU使用。native revoke/reset/close仍按原规则invalidate。window6项新用例证明copy/stale/foreign释放零副作用、原inventory仍可完成，三相关模块173 passed。eager_task_factory下空/idle _drain可能create_task内同步结束后被重装为done cleanup，已加首行sleep(0)登记屏障，测试代理补正式回归。原history/pub锁与pool/storage limits也固定原对象，不能给新owner静默换一套锁或预算。
- 最终稳定主回归：Connector全部OpenCode及13个相邻模块2277 passed；Server14模块531 passed，21项跨解释器桥接均执行、无skip。独立44模块2297 passed，并通过retiring slot、旧回调、foreign loop、坏JSON及取消清理探针，以及eager空/idle reset/close、12会话LRU库存活性和原锁/预算等值换对象拒绝探针。上述组合有重叠，不累加。8个相关生产/测试文件Ruff check、format --check、限定diff检查及两文档完整差异审阅均通过；正式独立结论无剩余阻断。
- 本单元完成并单独本地提交；下一单元为完整库存strict ACK编排。仍未接Provider/RPC/SSE/库存，也不代表P2c-3完成；未启动真实OpenCode、调用模型、push或部署。

### 13.43 P2c-3 完整库存strict ACK编排（完成）

- 前置调度/存储预算已提交a50f4beb。本单元新增独立InventoryReconciler，不依赖校准池/index，不为目录行拉detail/history/active/inbox/pending，也不把目录完整等同于所有会话已校准。只使用原bounded client、匹配的scoped Host、identity/source/window，固定原endpoint/client limits、Host五字段、两把原锁及InventoryLimits；所有入口先校验原event loop。caller拥有调用，本对象不开后台task/重试/定时器；忙时立即容量拒绝，不创建无限等待队列。
- 顺序为原inventory ticket及随机scanToken→begin严格ACK→从cursor=None读取所有页→每行parse/路由ID/anchor校验及meta+source两项严格ACK→合法EOF、ID全局唯一且必要ACK全齐→单一complete=True完整请求ACK。包括archived和parent/child，不增加roots/目录/时间筛选。共享inventory_lock串行完整扫描，publication_lock只覆盖每次发送及其anchor/ACK落盘，锁顺序inventory→publication→identity，与现有history→publication→identity无环；runtime后续必须让所有库存发送者共用这两把锁。
- 首版独立硬界为100项/页、1000页、1024会话；均可下调不可上调，原client响应≤8MiB。仅保留当前原生页与最小complete entries/去重集合，不保留全库title/cwd或history；meta/source每行一个≤512KiB strict请求，完整complete信封也≤512KiB，包含method/scope/scanToken/UTF-8，超额显式拒绝不截断、不分割为多个complete=True。累加最小entries编码字节，避免逐行重编码整个库存；终态仍全信封复验。
- 每次await返回、发Host之前及身份写入前复核原attempt、source、scope与原inventory ticket。取消/部分ACK/坏尾/重复ID/容量/事件/断线/换source均停止，不发后续complete；已接受的meta/source/creation anchor保留，不回滚其他事实。完整ACK与runtime/window clean分离：不清session dirty、proof、事件队列或runtime dirty。新增原inventory ticket CAS撤销，失败清理不能碰replacement；撤销仅要求重新库存校准，不伪造会话执行状态。
- record_inventory_acked增加兼容的可选同步guard：取得identity锁后先检查原窗口/原对象并再次assert_current，再同步持久化，中间无await。新编排必须传guard，防complete ACK后等identity锁期间窗口变化却写入True；accepted meta anchor仍是已被Server接受的来源事实。complete已经发送后发生事件无法撤销Server已经处理的请求，故只能拒绝本地就绪、保留dirty并要求新扫描，不承诺远端事务/零事件延迟或回滚missing。
- 测试使用隔离原生HTTP和真实Host：空/多页/归档/子会话、分页EOF/循环/截断/重复/容量、begin/meta/source/complete部分ACK及坏回执、各await事件/断线/source/Host/取消、锁等待期间guard、原ticket ABA/旧cleanup、busy无排队及跨loop零修改。扩展Server真实鉴权HTTP桥接验证只有完整扫描会missing、失败尾不missing、accepted事实保留。设计/实现独立审阅、扩大回归与两文档后单独本地提交；Provider/RPC/SSE/runtime接线、真实服务和D4门禁不变。
- 独立设计审阅通过，无新增用户决策。明确自然耗尽并成功aclose才是EOF；complete accepted不证明Server扫描token CAS成功或全数据库原子提交，唯一全程inventory锁是必要约束。库存只发布meta/source，不使用三项ProjectionCheckpointStore伪造state ACK；只保留实际Server ACK及accepted meta的creation anchor。
- 实现与首轮测试已完成：新库存模块首轮123 passed，身份guard/Window CAS相关155 passed；扩大Connector首轮2417 passed。独立审阅已复现并修复成功返回后invalidate遗漏原ticket的问题，现最多保留最后一个原attempt、成功ticket仍可撤销，新扫描替换旧ticket。独立探针覆盖terminal后iterator/close错误、恶意typed receipt、identity锁等待、pub锁取消及真实1024/1025会话硬界，均通过；正式补充测试、Server HTTP七路径和最终稳定扩大回归仍在收尾。
- 最终冻结库存模块148 passed；主Connector全部OpenCode+13相邻模块2442 passed，Server15模块538 passed，含新增7条真实鉴权HTTP库存桥接及既有跨解释器桥接、无skip。独立45模块2462 passed、三个Server桥接模块15 passed无skip；6个Connector文件和Server桥接Ruff/format、限定diff及两份文档完整差异均通过，正式独立结论无剩余阻断。重叠组合不累加。
- HTTP测试首轮fixture错误（create_connector_and_session解包/游标参数、把整批400误期望为逐条partial）已修正；最终partial/complete拒绝通过真实repository存储故障注入，验证accepted meta保留且不missing，未放宽生产Server。成功/空库存及complete已处理后的晚事件边界也验证通过。本单元单独本地提交后继续runtime接线，不启动真实OpenCode/模型、不启用默认Provider、不push/部署。

### 13.44 P2c-3 只读runtime生命周期与恢复接线（完成）

- 库存编排已提交7994cc3b。下一单元不再另造投影协议，实际组合现有attach、LiveEventSubscriber、InventoryReconciler、CalibrationPool与runtime-owned原锁/index；默认Provider继续关闭、写能力继续unsupported。目标包括start/stop/resynchronize、事件wake、有界恢复/退避、原生ID与AA scope验证、按需完整校准/noticeSnapshot，以及不拉全库history的背景状态同步。只有完整接线/故障测试/独立审阅通过才提交本单元，不以框架启动冒充P2c完成。
- 已定位现有RPC缺口：session.snapshot.sync对events已有pending/resynchronize分支，session.discover已跳legacy发布，但session.state读取仍无条件再发旧Host状态通知。现按sync_mode跳过events的legacy重发，保持polling既有语义，4项针对性回归通过；后续和整体单元共同审阅/提交，不改变现有Codex/Claude/Dsh路径。
- 设计约束（下文已实现）：subscriber的connected/changed/closed通知不能开启无限task；背景state不得借用完整pool去拉所有历史，也不能拿state-only结果清history/notice dirty或撤同session的活动完整校准。state缓存必须由原full proof授权，不缓存Meta；完整库存最小ID列表与runtime调度有界衔接。
- 持续流式事件会反复撤销现有库存/完整session票据，单靠退避只能给出稳定后的最终收敛，不能声称实时增量。固定2.2.5本地OpenAPI事件名不足证明text.delta不会改变Session.Info.updated；未获进一步原生实现证据前不为活性擅自缩窄fence。实时增量发布仍是P2c正式完成门禁，内部接线期间明确不ready，不更改首个稳定版的整体验收范围。
- 已实现ReadOnlySync并接入OpenCodeRuntime：matching scoped Host且来源校准成功后才创建原index/window/pool/inventory/subscriber，两个resident任务分别拥有原生订阅与恢复协调；另外最多一个库存worker、四个pool worker，清理任务单独登记并shield。unscoped Host只保留既有attach诊断，不能回退legacy发布。sync_mode=events使上层周期扫描跳过该runtime，Server重连通过resynchronize合并恢复请求；首个合法server.connected之前不得发库存或状态。默认Provider/能力开关继续关闭，synchronizationReady仍false。
- LiveEventSubscriber新增同步connected/changed/closed通知：append先撤票、再wake；回调不得返回非None或协程，错误脱敏，finally保留原primary取消/流错误。固定原loop、依赖、endpoint和预算；清理只关闭捕获的原window、调用原callback。ReadOnlySync本单元只把事件用作失效提示并消费payload，不做文本/推理/tool增量reducer，不把消费队列等同于完成同步。global/overflow的epoch变化会重新排所有已知state与watched full，不能只恢复带hint的一个会话。
- 背景状态复用同一pool owner及session锁，但任务kind明确区分：五项REST（detail/active/inbox/permission/form）与meta/source/state严格ACK，不读history、不运行notice快照校准、不seal、不清dirty，也不缓存为RPC权威。release_session_ticket仅CAS释放原active票，保留dirty及库存票。full与state互斥；state遇busy/有效full cache跳过，full遇state明确容量重试，不按错结果类型。
- full成功后除原≤256KiB notice cache外，最多增加32KiB完整UTF-8 SessionState缓存，四份最多128KiB；不缓存Meta。状态与通知读取都要求原attempt/proof/layout/source，返回深分离副本；proof过期且原scope仍有效时仅返回pending并合并full请求，source/storage/scope错误不能吞。持续RPC miss使用同一需求版本，不因轮询重启刚完成的full；显式全局resynchronize仍撤旧epoch并重新校准。
- 完整库存成功仅交回最多1024个(native, AA, revision)最小引用。仅这些已ACK目录ID进入state队列，未知event hint只要求重扫；成功扫描替换映射、prune已缺失state项，不保留无限hint/title/cwd列表。watched/full需求LRU最多32，在途worker最多4，旧retiring任务占slot直到实际done。四个full cache仍会被pool LRU驱逐，不保证32个watched同时持有可读快照。AA/native同时给出时先精确校验当前source派生ID；仅AA则查当前成功目录映射，miss明确未就绪，不猜native或执行未验证IO。
- 恢复协调不await长full，而只提交/收割原owned task；full/state交替admit、失败队列轮转，单个坏会话不饿死其他会话/侧栏。404需求移除，等待新事件/显式请求或新目录差异；其他失败按1–30秒有界指数退避（无jitter），由同一协调任务内timer自唤醒，事件不能绕过cooldown。为防full失败的保守cleanup反复撤销慢库存，库存needed/active期间暂缓启动新的full，state仍可执行；每个已在途旧worker至多再撤一轮扫描，最多4个，退出后不因同一失败无限重启来饿死后续扫描。scan完成才重新admit full；库存无法完成时完整历史请求也保持未就绪，不绕过容量或来源门禁。
- 原生断流重连前验证固定endpoint/原PID/2.2.5版本，并读取至多8个accepted creation anchors；已有导入事实时须至少一个匹配且无冲突。鉴权/网络失败退避重试，不能当空源；PID/版本/anchor冲突或历史完整但空锚点的歧义来源进入quarantine、撤原票并drain，不静默重绑。该bundle不自动重发现registration/轮换凭据/换新进程；需要显式stop/重新attach及既有来源确认流程。旧bundle quarantine只能CAS fence自身原source，不伤后来source。
- stop先fence身份再drain自己的订阅/库存/pool，最后关闭借入client；取消调用者不disown清理，重复stop/close复用原cleanup，foreign loop先拒绝零修改。所有失效/清理只操作捕获的original依赖，不能关闭检测到的foreign替代对象。eager task factory下worker和cleanup首个sleep(0)先完成登记，防native/Host同步回调重入产生orphan；旧ready返回/收割还须拒绝已登记继任task。
- 已完成专项：state/pool/owner/window/SSE/inventory六模块650 passed，新增整体runtime/恢复36项通过，attach/RPC回归48项通过；组合有重叠不累加。首轮整体测试误把state投影必需的inbox读当history，已修断言，不改生产五REST合同。独立审阅复现并推动修复了admission后无timer、前4失败项饥饿、state队列越界、RPC轮询重启full、eager重入orphan、foreign cleanup和失败full反复撤库存；对应正式回归已纳入。
- 稳定主扩大回归Connector全部OpenCode+13相邻模块及RPC共2641 passed，Server15模块538 passed，无skip；独立49模块2661 passed、Server三桥接15 passed无skip，原eager攻击序列与旧full影响首轮库存后第二轮必收敛的真实组件探针复验通过。最后类型标注/格式化后attach/接线/RPC四模块84 passed；14个Python文件Ruff check/format、限定diff和两文档完整独立审阅通过，正式APPROVE，无剩余阻断。重叠组合不累加。未启动真实OpenCode、调用模型、push或部署，本阶段不把无jitter的内部退避或静止收敛当作总体实时性能验收。
- 本单元单独本地提交后继续实时增量设计与实现：需要固定2.2.5消息/part事件及更新stamp证据、有界合并、稳定ID/顺序与ACK重试、结束/删除/压缩和未知事件的校准降级，不缩窄现有fence来冒充闭环。默认Provider仍关闭，整体P2c-3未完成，D4原生测试仍待另行授权。

### 13.45 P2c-3 基于原生证据的临时事件失效分流（完成）

- 前置只读runtime恢复接线已提交2c5bf64c。固定2.2.5的event/session-event schema、bus、projector、message-updater、store和publisher源码已核对：ephemeral仅路由通知、不执行数据库投影，text/reasoning delta与tool progress不改变REST历史或session updated；ended/工具终态为完整值。本单元只对严格验证的session.text.delta、session.reasoning.delta、session.tool.input.delta、session.tool.progress缩窄持久快照失效，其他durable、未知、非法形状继续原保守恢复。tool.input.delta仅有schema依据，正常固定publisher不产生该事件，合成测试不冒充真实流量。
- 被保留的是原库存票据、会话票据与sealed full proof，只授权原生REST投影与已校准的活动/待处理视图，不包含尚未投影的临时字节。state-only不产生sealed proof、不授权RPC缓存；状态缓存读取权限仍来自完整full校准。active等部分视图属于进程内存，并非DB持久事实。固定内置generic listener明确跳过四类临时事件，未发现修改五项视图的内置typed consumer；任意插件可通配订阅并调用写API，不宣称覆盖其副作用，其后续durable/unknown事件仍保守失效。不引入实时正文overlay、临时内容发布、跨fiber排序或seq连续性假设；不把本阶段称为实时增量完成。默认Provider/能力/synchronizationReady继续关闭，整体仍P2c-3。
- 实现顺序：先在窗口编码、严格JSON解码和总量预算后、撤任何票据之前验证四类完整envelope/data及scope；分类只基于实际接收数据，不能信任caller传入ephemeral标志。保留原append布尔接口，subscriber取得窗口实际admission结果决定通知；overflow/epoch变化必须走global恢复，不能被ephemeral早返吞掉。临时事件仍受原事件数/单项/聚合字节硬界，原callback/来源/对象/loop校验不变。
- ReadOnlySync对成功保留且同epoch的ephemeral在_version、inventory dirty、reset与pending版本变更前分支，有限消费payload，不安排full/state、不创建task或timer、不主动wake恢复。持久事件仍沿既有路径撤proof/重排。无消费者时仍保留有界窗口，超限保守重置；有消费者时不积累未使用临时正文或无限message/tool ID表。
- 验证：四类合法事件保留原库存票/active session票/sealed proof；durable伪装、字段缺失/额外字段、非法ID/ordinal/JSON/scope、未知事件不降级fence。真实subscriber/controller/owner/Host隔离测试证明连续delta期间慢库存和完整校准能完成，已seal缓存不因合法delta变更、无额外REST/ACK/任务；durable结束、断线、overflow仍撤销并恢复。补固定源码来源清单、扩大相邻回归、独立子代理审阅和两文档后单独本地commit；不启动真实服务/会话、不调用模型、不push或部署。
- 实现已接线：窗口admit返回实际immutable BufferedEvent/None、原append保留布尔兼容；复用单次严格JSON解码分类，避免大帧重复解析。新增完整envelope含workspaceID、optional省略/原生空字符串、finite created/ordinal边界；payload字段和durable key严格allowlist属于AA保守子集，不声称原生Schema.Struct拒绝所有额外字段。来源清单增加bus、Location/ID/schema、三个generic listener与plugin host的9个固定blob，主/子代理独立读取并核Git哈希。
- 主Connector全部OpenCode+14相邻模块2788 passed；独立52模块2750 passed（相邻组合不同、有重叠不累加），六文件Ruff/format与限定diff通过。4096帧真实SSE维持原sealed attempt且零新读/ACK，durable end只撤目标会话权限、慢库存后恢复；持续纯delta中途慢库存/state-only/full均完成。首轮旧fixture的“全部撤票”断言和append故障钩已按新实际lane/admit更新，不放宽来源错误；Server首跑因漏传Connector隔离环境被guard主动拒绝，补变量后重跑，不改生产行为。独立文档读者仅指出state-only/proof名称歧义，现已明确修正；最终Server与整体审阅收尾中。
- 最终Server15模块538 passed，无skip，含真实鉴权与跨解释器桥接；独立整体正式APPROVE，无剩余代码/文档阻断。测试/源码审计均为隔离或只读，不启动真实OpenCode、不调用模型、不push/部署。本单元单独本地提交后继续有界live内容与既有布局/ACK发布的接线；不创建跨fiber顺序假设，不把未知新message按到达顺序加入布局，默认Provider与真实测试门禁不变。

### 13.46 P2c-3 纯有界live候选累积器（完成；无接线/发布）

- 前置四类临时事件分流已提交8bcbf588。后续接线总体目标是真正的有界实时内容发布，本单元只实现纯候选前置组件；不启用默认Provider、不改变首版范围。后续须复用原index、publication lock、strict ACK、session owner与来源检查；只修改完整REST布局已确认的message/part，不按SSE到达顺序或时间戳创建/重排布局，未知message继续完整历史恢复。
- 已核对的固定源码：REST messages按原生SessionMessageTable.seq排序，而非time.created/ID；Step.Started可保留已有assistant.content、修改time.created而不改seq。publisher每次创建时text/reasoning ordinal从0开始，updater却向content追加、ended查找latestText，因此不能一般性地用ordinal直写历史part，更不能当content全局index。正常runner先生成fresh assistant ID，Retry/RecoverFull仅在outputStarted=false时复用ID，每次attempt重建publisher；所有创建part的入口先置outputStarted=true，输出后的Continue换新ID。因此在另行验证的正常fresh/空重试合同内，native ordinal才可对应该assistant第n个同类型part。重复Step.Started、import/legacy/plugin/API改写不在此证明内。新增证据为runner/llm.ts、event-feed.ts、handlers/event.ts的固定blob；bus→SSE源码核对已完成，原生队列溢出/编码失败明确断流，没有跨连接replay或REST/SSE共同水位。
- **已暂停的早期发布方案**：最初拟在共享锁内把累计prefix直接合并进canonical正文；该方案不能证明新旧，故不实施。REST可能已经含Ended完整值而本地尚在读先前delta，Ended可缩短、改变或清空正文。part身份映射、观察started、尾part为空、时间戳相同或“REST是prefix”均不足以授权覆盖。后续显式provisional preview需独立审阅预览协议，且不得污染canonical正文；若要覆盖/追加canonical，仍须共同水位或等价的新旧证明。本单元没有实现任何live发布。
- 未来发布仍须满足的必要条件（非本单元交付）：至多一个runtime-owned drain、50–100ms合并、同一publication lock内临近ledger.prepare重取同代候选并捕获实际key版本。ACK仅清已发送版本，不要求持续流中的最新delta版本等于发出版本。PartLedger只存digest，必须另有原full严格ACK且seal后的有界root/part模板，不能合成hidden root覆盖错误卡。live入口要求原sealed proof、强制source/owner/layout/step guard及ledger事务内existing-only（零新slot），原full WindowTicket入口不放宽；模板预算不通过保持未就绪。后继full使用自己的原票据和layout重新验证候选，不以旧前缀伪造新proof；旧proof失效不能继续授权live直发。未知/改写/重试/断线/overflow/owner驱逐撤代，durable保留策略须显式窄allowlist；持续流、旧REST晚到和部分ACK都需集成测试。这些必要条件本身不能证明canonical合并正确。
- 本单元接口只接收调用者已排序、单次投递的语义事实（step/part start、delta、ended），不直接解释SSE、不访问index/REST/KV、不创建task/timer、不publish、不接受或产生sealed proof。start_step返回仅本累积器原对象可用的step handle，用于防误用旧代，不代表fresh admission或写权限。snapshot始终标记provisional，只有native kind/ordinal和冻结正文/版本，不是MessageProjection/RuntimeTimelineItem，其tuple顺序不是timeline顺序。合法start之后的Ended可整值替换；缺start或已撤代不能凭Ended复活，必须由后续接线重新校准/准入。映射、fresh准入、source/owner/layout撤代与事件解析接线仍待实现。
- 具体硬界：最多4个session，每session一个step、64个text/reasoning key，每key4096个chunk、64KiB UTF-8正文，每session8192个chunk/256KiB、全局32768个chunk/1MiB正文。非空Ended替换后仅保留一个chunk，空值零chunk。1MiB不是RSS上限，另用session/key/chunk数约束对象开销。ID沿用有界client/_text验证，不保存原始event/metadata。会话容量满拒绝新session、不驱逐别的有效handle；任一key/chunk/正文预算溢出、缺start/ordinal跳跃/重复start/ended后delta或坏值撤整个目标session代，释放正文；不能截掉前缀再继续收后缀。空delta不增长版本/chunk；Ended整值替换（含空/较短/非prefix）并关闭key，重复结束保守撤代。
- 显式release撤session；reset清全部并使旧handle失效。旧/重建/其他tracker的handle均不能影响继任；同session重复start_step先撤旧代、拒绝自动重建，调用者重新校准后才显式重试start。没有无限invalid/tombstone/session-ID表。所有snapshot都是调用时复制的不可变值，消费者须有界消费；本单元不在内部保留在途批次/dirty/ACK队列，也不声称撤代能回收调用者已持有的快照。
- 测试计划：交错text/reasoning、逐类型ordinal、空与非prefix结束、中文UTF-8精确边界、全部预算及超限释放、坏值/旧handle/伪造handle/跨tracker/新step隔离、reset/release和长流回收；扩大OpenCode与相邻Codex/runtime回归，独立代码审阅与文档读者检查后提交。候选代失效后只能回durable baseline，临时预览允许降级消失，不承诺跨连接不回退。默认Provider、synchronizationReady及P0b/D4门禁保持不变。
- 实现与主验证：新增live_candidates.py和147项离线测试，含默认1MiB/32768chunk精确边界、10000次seeded混合状态机记账、5000会话释放和快照weakref回收；专项147 passed，全部OpenCode+原14相邻2935 passed/76s，无skip；Server库存/时间线4桥接模块38 passed/51s，无skip；两Python文件Ruff check/format通过。独立文档APPROVE，已去掉过时设计中表述、区分preview与canonical权威及缺start不可凭Ended复活。
- 独立正式代码审APPROVE，无剩余阻断：专项147 passed、稳定53模块2892 passed/74s（相邻组合不同、有重叠不累加），无skip。额外60模块原始3074 passed/19 failed/1 skipped保留；19项在不收集OpenCode/候选测试的单独调用中再次19 failed/1.42s，sys.modules探针确认未导入live_candidates，属于既有Windows chmod/CRLF/路径/假POSIX可执行文件/symlink基线，不改无关代码、不把该轮写成全绿。导入搜索确认新组件仅自身与专项测试引用。阶段本地commit后继续existing-only事务门禁与显式preview协议设计，未push/部署/运行真实OpenCode。

### 13.47 P2c-3 existing-only part ledger事务门禁（完成；无发布接线）

- 前置纯候选累积器已提交90a98885。独立设计审同意先实现纯ledger安全限制；不选择preview协议、不覆盖canonical新旧证明、不增加Runtime/Provider/live publisher入口。
- 新增独立prepare_existing_message入口，复用既有canonical转换、scope/预算、index单owner事务与revision/floor规则；原prepare_message完整/partial历史语义保持不变。输入仍是既有MessageProjection且complete必须严格False（不是表示完整历史），必须含原稳定root第一项；允许省略其他已有part，省略项完全不变、不产生tombstone，不允许新槽。入口仅说明本地slots安全，不提供ACK、sealed proof、fresh/owner/layout或正文authority；未来caller须另外复核这些条件。
- 事务内、分配新revision或写任何part之前，所有incoming ID必须已存在于原source/session/message的part rows，order_seq严格等于base+保存slot、incoming顺序递增。root允许保持原hidden值（正常assistant root本就是hidden），但规范化后去revision的canonical digest须与保存root完全相同，不能生成/改写root、隐藏错误卡或去掉gap。其他part要求保存行和incoming都非hidden，不复活已删除part、不隐藏现有part；未知message/part、缺root/重复/错scope/错序/根变化/complete伪装均原子拒绝。
- 返回仍是PreparedMessage（representation_complete=False，tombstone_count=0），仅对所给既有项提升revision并存新digest，未见项保持原row完全不动，不缓存payload/不创建任务。拒绝不得推进header revision、KV revisionFloor或改变parts/receipts。持久storage故障仍沿原来源fence，不能把错误吞成成功。
- 验证：hidden正常root与可见错误root保持；稀疏既有项更新/原顺序/第二message非零base；未知/已hidden part和根改写逐一拒绝，含混合合法+非法尾项全回滚；header/floor/全表无副作用；max_parts满额仍可更新；复开/旧source与坏index；原full可新增/隐藏/复活的回归不变。先专项后全OpenCode/相邻与Server桥接，子代理独立审阅、计划进度更新后本地commit，默认启用与原生测试门禁不变。
- 实现已完成，专项42 passed/2.36s；包括真实pending/accepted receipt的成功/拒绝4类组合（成功也不修改receipt/layout/presence，不冒充新ACK）、全表快照与_next_revision零调用断言。独立预审发现热index合法整数hidden与root digest不一致可被误修复，已增加root hidden双端一致校验及hidden/visible双向反转测试。最初来源轮换测试误用不存在的便捷API，已按现有challenge→calibrate(new)→initialize→layout契约修正，不改生产身份逻辑。两Python文件Ruff check/format通过，最终扩大回归见下。
- 最终主Connector全部OpenCode+14稳定相邻2977 passed/79s，Server15模块538 passed/155s，均无skip。独立正式代码APPROVE：54模块2934 passed/82s（组合不同、有重叠不累加）、4专项/相邻模块211 passed；独立隔离组合探针证明非零base+真稀疏/root-only、空正文、caller不同revision、合法项+未知尾项原子拒绝及source不误撤。独立文档指出digest只排除revision而另验hidden、允许遗漏其他part两处措辞，修正后最终APPROVE，无剩余阻断。原full行为保持，导入搜索仅新入口定义与专项测试，未接runtime/publisher；未push/部署或运行真实OpenCode。

### 13.48 P2c-3 显式临时预览协议与纯codec（完成；无接线，禁止发布）

- 事务门禁已提交ca8af190。独立设计审有条件批准A受限方案：同一stable text/reasoning part的canonical wire item中，content.opencodeProjection增加可选livePreview；不改变canonical正文、status/role/source/order，不创建timeline条目。纯codec保持调用者传入的revision不变；未来持久发布仍必须另经ledger分配新revision，不能拿旧revision直发。标记只代表provisional全prefix，不证明比REST新；不能用于canonical复制、搜索、导出、标题、状态或synchronizationReady。root/tool/partial/hidden条目不接受标记。ordinal/owner/layout验证、原订阅、同锁join及strict ACK仍另行必需。
- 明确产品限制：此方案不是不落盘ephemeral传输。marker进入contentHash、ledger digest、revision、Server持久写入/updatedSeq与活动计算，可能触发mark-read等现有更新副作用；移除marker也产生持久更新。临时prefix可能保留于DB/备份，不能声称显示过期即擦除。当前仅实现纯codec，不触及这些写入路径；三端live-only激活和TTL门禁全部验收前禁止marker发布，默认Provider继续关闭。Server相同内容高revision不更新时间/seq，broker满时可丢旧事件，因此不以updatedAt+Date.now()或clear必达作为TTL依据。
- 三端未来激活合同（尚未实现）：仅当前WS连接已收到session.subscribed后，严格新事件且event.sequence等于item.updatedSeq、超过subscribe高水位和应用本事件之前的item已见updatedSeq，才在同一reducer动作中更新canonical并考虑预览。REST/磁盘/冷启动/恢复/重连snapshot不激活，旧REST不得倒灌seq或复活marker。独立“临时预览”显示用本地monotonic时钟，从本次首次收到最多30s；这是显示寿命，不是原生内容年龄或fresh证明。同版本重复/提高revision不续期；更高keyVersion可开始新显示寿命。
- seen按(partId,previewId)有界记录maxVersion/retired及必要seq，不记录每版本历史或额外正文。TTL到期不允许相同/更低版本复活；无marker full、换代、source/owner/ended淘汰则将该previewId永久retired（本物理WS连接内），更高版本也不能复活，防A→B→迟到A。disconnect、后台恢复、scope切换立即清显示；新连接在subscribed前禁用并重建高水位。64个seen键溢出立即清显示、整物理连接禁用预览，canonical照常；重置必须是新物理WS对象完成新session.subscribed，同一WS再次subscribed不清seen、不重新启用。后台恢复/scope切换若要重新准入预览也须新建物理连接；旧callback不能影响新连接状态。
- 本单元只实现canonical-only纯codec与契约测试：固定schema version=1、provisional严格True、1–128位ASCII opaque previewId（字母/数字/下划线/短横线）、keyVersion为1至JS safe的精确int（拒bool/float）、text为严格UTF-8全文且最多64KiB。attach/replace/strip只改变livePreview及contentHash，输出深度脱离输入，新增LivePreview的repr不含text，错误不保留正文/异常链；通用RuntimeTimelineItem及wire字典仍含正文，不可当安全日志。strip(attach(base))还原规范化baseline与原hash。不是pure MessageProjection输入，PartLedger现有入口继续拒带opencodeProjection的pure输入，不放宽账本或隐式新增发布入口。
- 最终JSON转义编码后，合并content受96KiB、完整item受128KiB约束；合并超限回无marker的完整baseline，不能截prefix。非法/超64KiB marker作为协议错误拒绝；codec不保持任何候选/seen/任务/计时器。message 2MiB和strict batch预算仍由未来调用者共同验证。未来full/live在共享锁内仅join marker并使用最新ACK模板，禁止旧baseline反盖；结束/改写/断流/来源/owner/layout撤代必须清预览，clear可能丢失时由三端显示寿命兜底。先专项/扩大回归、独立审阅、更新两文档后本地commit，不运行真实服务、不push或部署。
- 纯codec及139项离线测试已完成首轮专项（139 passed/1.29s）；覆盖两类part、空/缩短/非prefix、深度脱离、严格schema与UTF-8、96KiB转义后精确边界/单字节溢出、完整item预算分支（缩小阈值探针，生产仍128KiB）及替换溢出撤旧marker、原pure gate继续拒标记。首次测试因长参数自动ID导致Windows夹具路径过长，已用短显式ID修测试，未改生产限制。主Connector全OpenCode+14稳定相邻3116 passed/81.66s，Server15模块538 passed/151.76s，无skip。独立4模块385 passed/3.57s及500次seeded组合探针通过（399次附加、101次超限退baseline），Ruff check/format与限定diff通过，生产引用仅codec自身。独立文档两处歧义已修并APPROVE：codec原revision与发布新revision区分、退役/溢出严格物理WS作用域。独立55模块3073 passed/81.88s（与主相邻组合不同，有重叠不累加），无skip；最终正式代码/文档APPROVE，无剩余阻断。本单元单独本地commit，后续继续三端实时激活/过期门禁与核心发布接线，未push/部署/启动真实OpenCode。

### 13.49 P2c-3 Windows预览纯生命周期门禁（完成；无UI/WS接线）

- 前置纯codec已提交b3b22552。下一单元先实现Windows renderer的纯状态机及离线契约测试；不导入session-detail或UI，不改变WS/REST/canonical reducer。后续Web/Android按同一合同适配，再分别接实际生命周期和显示；本单元通过不等于三端验收或允许发布。
- 一个gate对象只绑定一个原物理WS对象、固定AA session/runtimeId/sourceGeneration。每个方法验证原对象；无reset/rebind方法，新连接创建新gate，已失效gate不复活。同WS重复subscribed只忽略，不清seen、不推进准入水位。初次subscribed前不激活；disconnect/后台恢复/scope变更关闭gate并释放正文，后续只能新物理连接配新gate。future owner负责每物理WS只建一个gate、旧callback不触及继任，纯对象本身不证明caller真的来自网络。
- observeLive只用于真实WS item_created/updated（未来恢复/replay不得调用）；要求正确scope、event.sequence=item.updatedSeq且严格超过subscribe水位、应用本事件前的canonical item updatedSeq，以及已处理live高水位。canonical merge和此调用以后须同一reducer动作，旧REST不倒灌pre-seq。捕获onmessage时monotonic receivedAt和实际处理时now，两者必须合法且receivedAt<=now；寿命从原接收时起最多30s，不能在缓冲/恢复drain时重新起算。过旧/重复事件不激活，绝不改canonical。
- observeSnapshot永不激活，用于已经过canonical seq合并门禁的REST/磁盘/恢复事实；同scope marker只将seen maxVersion/seq向前推进，防冷读同key后再用高revision激活旧prefix；更高版本/换previewId使旧显示消失，不把snapshot正文移入overlay。无marker/partial/hidden清理退役目标part已见previewId；stale snapshot不清新预览。明确ended由调用者的已验证生命周期清理入口退役，不靠普通status done猜测relative freshness；显式退役附throughSeq，低于目标part已见seq的旧清理不影响继任。
- seen最多64个(partId,previewId)，仅maxVersion/retired/seq，不存每版本历史或正文。每part至多一个active显示，最多64个，总保留正文最多256KiB、每条64KiB UTF-8；任一seen/聚合预算超限清全部并关闭原gate（canonical继续）。切换A→B先退役A，迟到A包括更高version不得复活；TTL到期只删除active正文、不退役id，相同/低版本不复活，更高version可新接收起算。active/seen输出不泄可变内部引用，不内部缓存快照；消费者另行有界保留。
- 时钟只由caller传monotonic值供确定性测试，非法或倒退关闭gate，不用墙钟/updatedAt。纯gate不创建timer/task；读取显示时sweep过期且提供最近expiry，后续UI只能持有一个owned定时器，并在后台/断线即时关闭，不承诺后台timer准时。测试覆盖订阅/旧物理对象、严格pre-event序列、冷读/恢复、缓冲延迟、30s精确边界、重复/高版本、A→B→迟到A、全部退役、64key/256KiB预算、Unicode/坏marker、时钟倒退和大量循环释放。设计审确认后实现，再全renderer测试/类型检查、独立审阅并单独commit。
- 独立设计审条件APPROVE，无新增用户选择。live高水位采用gate-global标量，保守拒跨part迟到事件，不承诺乱序活性、不加无限per-part表。只比较实际处理now的单调性，buffer receivedAt可小于上次now；now/receivedAt均有限非负且可安全加30000。处理时已过期的新事件仍推进seen版本/seq并完成换代退役，只不存正文，避免重投换个接收时间复活。旧物理对象在碰clock/seen/closed之前无副作用早返；聚合字节按replacement净值扣旧加新、先sweep过期。无marker且从未见preview的part不建墓碑/seq表；seen包含snapshot/expired/retired且不可驱逐，同WS不能重新启用。
- 已实现纯gate，首轮专项73 passed/0.145s，全renderer tsc --noEmit --incremental false通过。首次类型检查误指renderer/node_modules而找不到tsc，改用现有工作区提升路径desktop-workbench/node_modules后通过，未安装或改依赖。retire同步推进已有seen的sequence，5000个无marker part零新增记账；前端不重算contentHash或建立网络来源权威。独立代码预审发现constructor RegExp.test可能隐式接受身份对象，已补严格string/UTF-8检查，无效scope只保存空固定三字段且不调用toString；同类retire partId一并加固。身份/previewId另统一防御性全文匹配（exec结果等于输入）并测试5类行终止符后缀；独立探针确认Node22原无m正则本就拒这些后缀，不把新增防御写成已复现漏洞修复。最终主/独立93项专项通过，主0.143s，完整tsc通过；最终其余稳定renderer模块424 passed/3.598s，无skip。未修改聊天组件、WS/REST入口，未触碰无关文件链接改动。Web/Android与实际UI/生命周期接线尚未交付，仍禁发marker。
- 首轮全renderer原始409 passed/1 failed/11.52s、87项版本全量423 passed/1 failed/3.57s，无skip；唯一失败为test/task-composer-preferences.test.mjs:229的既有sourceBetween字符串断言，单独不收集新gate也复现5 passed/1 failed。其自身及task-composer.tsx与HEAD无差异，生产代码没有导入gate；只读探针证明文件使用CRLF，测试查找的return LF标记不存在，而return CRLF与内存标准化后的标记均存在。主/独立复现一致，未改无关测试、不把原轮写成全绿。独立50,000次seeded混合live/snapshot/retire/TTL操作、另5,000轮foreign WS坏时钟/序列探针通过：记账始终有界、字节与Buffer UTF8一致、单part一个overlay、expiry精确、旧对象零副作用、close释放。独立文档读者APPROVE，无剩余歧义。
- 最终独立代码正式APPROVE，无剩余阻断；额外18类坏scope零coercion、1,000轮合法身份/subscribe/live/retire循环通过，无正则状态问题，diff-check通过。APPROVE仅涵盖本单元纯gate，不涵盖网络owner/reducer/UI/timer或三端验收；单独本地commit后继续Web/Android同合同实现和实际接线，不push/部署/启动真实OpenCode。

### 13.50 P2c-3 Web同合同预览纯门禁（已完成测试与独立审阅；无UI/WS接线）

- Windows纯gate已提交a468e420。Web采用同一已审实现/93项合同，不引入第二套生命周期语义；生产文件保留各应用本地副本，不用跨应用相对import打破构建边界。新增离线parity检查比较两个helper和合同测试（仅换行规范化），防止今后静默漂移；跨应用读取仅在测试，不进入production bundle。
- 仍是一物理连接一gate、严格pre-event/订阅/global水位、收到时monotonic寿命、snapshot绝不激活、有界seen/active及不可复活退役。只新增Web纯模块与离线测试，不改Next路由/配置、WS/reducer、UI、依赖或Provider。按现有Node22本地工具运行专项、全Web测试和tsc，再独立代码/读者审、更新两文档后单独本地commit；已知Windows CRLF基线不当Web结论。
- 本阶段不等于Web实际门禁验收；Android纯实现、三端owner/reducer/显示/timer接线以及Connector发布门禁仍待完成，marker发布继续禁止，不push/部署/运行真实OpenCode。
- 主/独立专项均95 passed（93项合同+2项副本parity），完整Web tsc --noEmit --incremental false通过。主全量448项：445 passed/3 failed，无skip；三个失败模块单独运行仍5 passed/3 failed，未导入新gate。onboarding-page与privacy-policy在Node22.21.1加载既有Next navigation时出现cjsCache exports TypeError；task-composer-preferences既有源码切片依赖LF，CRLF工作树找不到return标记。相关测试与既有生产文件无本阶段diff，未改无关故障。排除这三个模块后440 passed/3.526s，无skip，不将其称为全量全绿。
- 独立代码与文档最终APPROVE：确认副本及parity路径正确、生产无引用，文档没有把纯helper当实际交付；仅本阶段5个文件单独本地提交，不push。

### 13.51 P2c-3 Android同合同预览纯门禁（已完成测试与独立审阅；不接真实WS/UI）

- Web纯gate已提交2c40d2e5。Android新增独立Kotlin纯gate，保持同样scope/物理连接身份、订阅及pre-event/global水位、30秒收到时寿命、snapshot只记忆不激活、永久退休与64键/256KiB硬界。JSONObject只用原始取值，不用optString/optInt等宽松转换；严格UTF-16/UTF-8与JS-safe数值检查，输出只含不可变值，日志字符串不泄露正文。输入序列使用Long边界，时钟用Double保持毫秒分数合同。
- 不经过现有Int DTO截断数值；本单元直接验证原始JSON，不修改既有DTO/Controller。未来实际owner/reducer接线必须保留原始安全序列及收到时monotonic timestamp，再与canonical合并原子执行；若DTO不能保真须在接线阶段补齐，不能用本纯模块宣称完成。
- 测试覆盖Windows/Web既有合同的等价场景及Android JSON数字/空值/可变对象差异，使用已有JDK17/Kotlin缓存离线编译运行；尝试Gradle离线单测/构建，环境不足如实记录。独立代码审和文档读者审、修正及复验后单独本地commit。实际Android显示/生命周期、三端联合验收与Connector发布仍未完成，marker继续禁发，无真实服务/模型/push/部署。
- 主JDK17/Kotlin2.2.0/JUnit4.13.2离线编译运行32项通过（0.267s），包括极端BigDecimal指数先幅度检查、非法scope不保留、JSONObject原始类型/安全Long、与既有门禁等价的生命周期/预算场景。仅纯模块编译，没有声称APK/真机通过。首次隔离Gradle缓存缺AGP8.7.3；核对本机已有AGP后改用现存缓存离线重试，工程配置阶段明确报SDK location not found，尚未运行完整Android单测/assembleDebug；没有安装SDK、联网或修改local.properties。此环境问题不妨碍继续离线纯逻辑开发，但实际客户端验收仍不能通过。
- 独立Android审阅APPROVE，单独编译正式32项和3个review-only探针共35项通过（与主测重叠，不累加）：3000随机UTF-16对严格Java编码器差分、3000安全整数不同JSON数值表征、不可变快照/别名验证。文档读者审APPROVE，另补TS/Kotlin混合trace差分后最终提交。
- 补充差分最终APPROVE：固定seed 0x72e10ab的10,382步（10,000随机+382确定性），逐步比较TS/Kotlin snapshot/nextExpiry/stats完全一致。另22个原始JSON数字lexeme中，9种合法safe整数及10种无效/越界/极端指数行为一致；3种非canonical小数被JS解析舍入成整数，而本地json-20240303.jar的BigDecimal保留原值并保守拒绝，不为对齐而放宽整数合同。这是JVM测试库的解析语义记录，不声称Android平台org.json必然保留BigDecimal。差分初跑的Java默认字符编码在临时harness修为UTF-8，与正式实现无关。代码/文档最终无阻断，仅本阶段正式文件本地提交，不push。

### 13.52 P2c-3 Windows实际接线前的原子状态owner（已提交cd9c3c90）

- 必要性：现SessionDetail的React.useState updater可被StrictMode/并发渲染重放，不能在其中直接推进mutable preview gate，否则canonical状态未提交而seen/clock已推进。先仅将SessionRemoteState迁移到组件局部、同步提交的serial store，通过useSyncExternalStore提供React快照；保留现setState的值/函数签名，其余UI状态、网络API、merge和交互语义不变，不做全应用状态重构。
- 文件：Windows session/session-remote-store.ts（同步事务、稳定getSnapshot、独立订阅cleanup、无计时器/I/O/历史缓存）、session/use-session-remote-state.ts（组件局部hook）、session-detail.tsx（替换远端状态hook）。一次业务updater在store执行一次，计算失败不提交、不通知，拒绝updater递归写；React初始化工厂仍可双跑，因此只创建无副作用内存对象。快照遵循现有不可变合并约定，不深拷贝整段历史。
- 独立预审补充：getSnapshot只返回已缓存引用，不能调用gate/clock等可变读取。通知阶段的listener写入仍同步串行提交，但合并通知并最多64轮，防止无限递归；各listener异常不阻止其它订阅者，已提交结果不回滚，通知完后聚合抛出。后继gate接线先计算/验证纯canonical合并，再推进gate并共同发布；若gate推进后的发布失败必须fail-close并恢复，不能把store对纯updater的回滚当成可回滚外部gate。overlay-only过期亦须新快照，旧WS cleanup不可关闭新gate。该接线事务尚未实现，不属于本阶段交付。
- 调度变化明确保留：setter调用时同步计算/提交，不能承诺useState原有的延后计算或非阻塞transition；只保留业务merge/API/结果合同。hook按sessionKey持有独立store，同key的setter/getSnapshot保持稳定，换会话新建owner，旧回调只能改旧store；StrictMode重新订阅不永久关闭store。回滚只保护store引用，不回滚callback外部对象/ref/gate修改。
- 测试：纯store的顺序写入/原子可见性/异常与递归拒绝/订阅释放；真实React StrictMode、重复render与transition验证业务updater只执行一次、不会丢失连续写入、SSR稳定快照和卸载后无订阅通知；源码接线检查确认实际SessionDetail使用该hook。随后专项/renderer回归/tsc、子代理审阅与文档同步、独立本地commit。已知CRLF基线独立记录，不顺便修无关文件。
- 此阶段只是实际会话canonical owner的准备，不调用gate、不渲染preview、不增加WS/expiry timer。后继Windows原子gate+canonical接线还要处理：物理WS对象及收到时timestamp随buffer保留、冷REST/recovery只记忆、marker在canonical copy/export/cache中的剥离、单owned timer和visibility/disconnect立即清理；这些需另有测试，不能用本阶段替代。三端全部验收前marker仍禁发，OpenCode默认未启用。
- 独立审阅在提交前发现并关闭两处新引入风险：removeNoticeFromState原空依赖会捕获初会话setter，scrollToBottom在同长度A→B时亦可能捕获旧setter。均补setState依赖，永久新增AST抽取实际生产callback的真实React StrictMode测试，验证B审批卡立即移除、同长度切换后裁剪B以及迟到A callback隔离；不是手抄模拟实现。
- 最终主/独立专项均23 passed（14项store+7项hook/源码+2项实际callback），完整renderer tsc通过。主全量453项：452 passed/1 failed（4.061s，无skip），唯一仍为既有task-composer-preferences CRLF源码标记故障；排除该模块后447 passed/4.627s，无skip，不宣称全量全绿。独立额外StrictMode+真实Suspense探针验证A→B transition中B挂起、A更新只执行一次，恢复后B独立初始化且晚到A setter不影响B。代码最终APPROVE；实际调用点专项独立2/2通过并APPROVE，计划读者审APPROVE。仅本阶段文件本地提交，不push/部署。

### 13.53 P2c-3 Windows实际canonical marker隔离（已提交f1fd9687）

- 本阶段完成真实客户端数据路径中的必要隔离，而不是增加另一个未引用helper：在timeline merge入口以copy-on-write剥离content.opencodeProjection.livePreview，覆盖初次snapshot、timeline.snapshot、实时upsert、older page、optimistic保留及review history。两侧输入均净化，防旧缓存中的marker被保留；未带预留namespace的Codex/Claude/Dsh项保持原引用与业务语义。不修改canonical text、source、server contentHash/revision/updatedSeq，不重算服务端wire身份，不深拷贝整段历史。
- 合法/非法livePreview均不属于canonical正文；record flags保留其余字段，非record的畸形opencodeProjection整体移除，防复制/导出不透明值夹带正文。净化不等于marker合法性验证，不赋予live资格。原始API/WS对象不就地修改，后继门禁仍必须在同次提交中读取原始输入的版本/序列，再丢弃原始正文；禁止在API层全局提前剥离，也不能从净化后的canonical重建marker证据。
- 防御入口：TimelineEntry先净化再交给正文/JSON卡片/右键菜单；remote全量导出逐页净化，不把prefix累计到allItems；下载序列化再统一净化，覆盖memory与remote。正式canonical/memory/review状态只接净化后的merge结果；API响应和原始事件缓冲仍可短暂保留marker，不能泛称所有缓存均无marker。该隔离只针对预留livePreview字段，不保证删除任意正文中用户自行粘贴的相同字符串，也不删除Server已落盘marker/备份。保留的contentHash仅是原服务端wire版本事实，不再是净化后content的本地摘要；不得把净化对象当原始wire重新提交或作完整性证明。
- 验证计划：pure helper的不可变性、幂等/引用、畸形marker/namespace与大正文；真实merge的旧缓存/双侧/sequence/optimistic回归；从生产TS AST提取实际snapshot、event merge、TimelineEntry和download函数执行，证明正式状态及copy/export没有marker而协议去重字段保真；同时证明原始输入在纯merge后仍可供gate记忆冷版本，不能先剥离再观察。专项、renderer回归/tsc后子代理审阅与修正，再更新文档单独本地提交。
- 后继实际WS/overlay阶段的已知门禁：SessionView目前不暴露sourceGeneration，不能假定会话metadata可读；必须明确从何种本会话/runtime匹配的原始item绑定generation，换代只关闭旧gate、不在同WS重绑。现connect与initial snapshot并行、recovery/live共用applyEvent且buffer会省略中间revision；须保留真实物理连接、收到时monotonic timestamp和来源，防冷prefix/中间退役代复活，失败时关预览但保留canonical。单owned expiry timer、前后台/断线/scope清理、独立临时标签及三端联合验收仍未实现。本阶段不调用gate、不增加UI/timer、不发布marker，Provider及synchronizationReady继续关闭。
- 独立设计/范围审阅APPROVE，并补充后继约束：初始latest100并非完整seen库存，每个未知part首次携带marker一律冷播种，后续更高keyVersion真实live才显示，不能仅凭seq大于subscribe就激活。coalesce已由独立离线探针复现会丢A→无marker→A和A→B→迟到A的永久退休事实，后继必须保留原顺序生命周期流。Server分享现直接存储/公开item，客户端隔离不覆盖公开JSON；发布marker前另补Server分享净化，作为明确发布阻断，不在本阶段宣称全链路清除。
- 实现后主专项27 passed，完整renderer tsc通过。首次专项23 passed/4 failed均因同一测试夹具给不同runtime项用了相同item ID，触发现有按ID保留较高sequence的正确合并；修正夹具唯一ID后27项全过，无生产规则放宽。主全量480项：479 passed/1 failed（3.767s，无skip），唯一仍既有task-composer-preferences.test.mjs:229的CRLF源码标记问题，未导入新模块且相关既有文件无本阶段diff。排除该模块后474 passed/3.717s、无skip，不宣称全量全绿。独立专项27 passed/0.531s及完整renderer tsc通过；计划/协议最终读者审APPROVE，独立实现最终APPROVE。额外确定seed探针：5000组深冻结/畸形namespace/特殊JSON键、15000组stale/equal/new双侧净化；与HEAD生产基线比较5000组无预留namespace的四runtime合并、另5000组snapshot(items+nextSeq)及optimistic保留均一致，不与正式用例数相加。仅本阶段7文件本地提交，不push/部署。

### 13.54 P2c-3 Windows实际WS接收来源与生命周期保真（已提交d19f93e1）

- 目的：在实际WS/recovery路径保留未来gate需要的事实，先关闭“恢复冒充live”和“合并丢退休事实”的接线缺口。本阶段仍不调用gate、不推进generation/seen、不显示overlay或新增expiry timer；后继真正原子gate+canonical及UI验收仍单独完成。marker/Provider继续关闭，不以本阶段代替实际预览交付。
- 本地ReceivedSessionEvent在ProtocolEventEnvelope上附只读receipt：真实WS为kind=live、原物理connection对象与onmessage开始接收时performance.now；REST恢复为kind=recovery，不伪造connection/receivedAt。原wire不就地修改，receipt不从服务端自报字段读取，也不写入canonical item/导出/网络协议。缓冲、drain、capability筛选及30Hz批提交均保留原事件/receipt对象，不在处理时重新打时间或绑定新socket。
- coalesce对OpenCode会话/条目身份、source或预留projection命名空间的upsert一律当屏障，含无marker/坏marker：先drain普通段，再原样保留自身，以免省略中间退休事实。普通Codex合并及drain现有sequence稳定排序不变；“保真”不承诺全链路收到顺序。后继应使用receipt计算寿命，另取单调处理now，不能把可能重排的receivedAt当gate处理时钟。
- WS回调闭包绑定const物理socket，onopen/onmessage/onclose在任何状态/时钟修改前检查cancelled与当前物理身份；onclose立即将socket置空，close到重连间的旧回调也无效。ticket成功、失败和重连timer均以attempt代数守卫，清理使代数失效；旧失败/已排队timer不能创建重复连接或覆盖新状态。session.subscribed仅接收本会话且同WS首次有效；等待既有recovery后的后续操作必须再次确认触发订阅的物理socket。
- 已合法入队的旧WS事件仍保留原receipt用于canonical，不因新连接重标live；已发起的REST恢复仍属session级cold事实，不因换socket直接丢整批。保持现有恢复先前/期间的因果顺序、nested recovery暂停余项、先解除recovery再drain、live capability只过滤read前旧capability，以及完整snapshot清覆盖队列语义。
- 验证：现有buffer/cursor/recovery/Codex测试；新增coalesce退休序列与gate联用回归、receipt对象/收到时间穿过delay/drain/筛选；AST抽取实际网络effect配mock WS/clock/timer/HTTP证明onmessage、close间隙、旧ticket成功与拒绝、旧timer、等待恢复时换socket、cleanup迟到回调均不误绑/误写。专项/全量renderer/tsc后子代理独立实现审与修正，更新两文档并单独本地commit，不动其他端或真实服务。
- 实际生产接线完成，完整renderer tsc通过；buffer/state专项28 passed，加实际effect 17项共45 passed，无skip，含1000事件/秒仍最多30批提交且全部OpenCode生命周期事件与receipt原对象保留、两组真实gate退休回归。effect测试执行生产完整网络effect、parser/reducer、serial store和buffer，只mock HTTP/WS/时钟/timer，未挂真实React UI或连接真实服务，不作为浏览器/原生联调证据。本阶段不新增原始HTTP/WS缓冲总预算或全链路内存界，相关发布前预算仍需后继owner/publisher落实。
- 主全量505项：504 passed/1 failed（4.186s，无skip），唯一仍既有task-composer-preferences.test.mjs:229的CRLF源码标记问题；排除该模块后499 passed/3.957s、无skip，不宣称全量全绿。独立实现最终APPROVE，独立复验45 passed/0.519s、完整tsc及限定diff-check通过；另10,000组普通runtime coalesce/drain/capability与HEAD基线差分、1,000组OpenCode批次逐事件/receipt保真通过，不累加正式测试数。仅本阶段8文件本地提交，不push/部署；gate/expiry/UI与三端验收仍未完成，marker继续禁发。

### 13.55 P2c-3 Windows实际预览owner与原子提交（已提交d90e1359，本阶段不含UI）

- 13.54已提交d19f93e1。本阶段把gate接入实际WS/canonical提交；组件effect内每个物理WS一个owner，generation仅从本会话/runtime严格合法且合并胜出的原始item锁定。首次有效subscribe高水位只记一次；冲突、坏时钟、溢出永久关闭当前owner，不在同WS重置。每个未知(partId, previewId)首次只冷播种（包括live）；由gate自身seen表控制，不另建正文/无界记忆表，后续真实live更高keyVersion才激活，首次通过live准入的冷播种也推进live全局水位；REST/snapshot不推进该live水位。
- 事务：先完成整批纯canonical merge/净化和每步观测计划，实际赢家及pre-item序列来自该步输入/输出，older相同序列输家不能退役预览。只有纯计算成功后推进gate并一次发布独立preview快照；gate失败关闭并清空预览，不影响已经计算出的canonical。通知抛错发生在提交后，不回滚、不重放/续TTL；getSnapshot/render只读缓存。actual snapshot移除项可保守退休已跟踪预览，但latest100缺席不推断原生删除、不创建墓碑。
- initial/refetch/recovery/older请求发起时捕获session和物理attempt owner；旧回包可保留既有canonical语义，不能读新owner重绑为cold/live。初次请求没有socket时捕获当时attempt。同会话换WS仍可合并分页；A→B/回A旧分页不得改新会话scroll/loading/toast等UI，明确request token隔离。
- 一个effect-owned expiry timer，只在提交后的缓存nextExpiry上调度；expiry-only必须发布新快照。断线/cleanup/visibility hidden/window blur立即关闭并撤timer；visibility visible和window focus仅对已识别OpenCode且关闭的旧owner走现有ticket/connect/recovery重连，废止旧attempt/timer/回调，连续信号不重复建连，不改变Codex。只验证这些DOM信号，不宣称覆盖Electron所有原生休眠事件。
- UI后续接线在canonical卡片/复制菜单外单列“未确认的临时预览”纯文本，readOnly/shared不显示，核对session/runtime/generation；不进入memory/review/export或整对象日志。本阶段不含UI，也未挂载真实React UI，不宣称实际显示交付。
- 独立设计有条件APPROVE，上述六项边界均已纳入。实现后实际effect/分页callback与owner测试覆盖未知ID冷播种、旧socket/HTTP、older同序列输家、A→无marker→A、计算中途失败、通知异常不重放、expiry-only及前后台重复信号；再执行renderer回归/tsc、独立审阅/修正和本地commit。Server分享、其余两端、原始队列预算及marker发布仍是后继门禁，不push/部署或真实会话/模型测试。
- 实现：gate新增默认关闭的coldStart可选参数，集成owner启用它，用gate自身seen冷播种每个新pair并正常消费live水位；Windows/Web纯模块同步保持source parity，默认调用行为不变，不代表Web已实际接线，Android纯gate尚无此可选路径，后继owner须补等价行为。新OpenCodePreviewOwner不持timer/listener/raw正文队列或第二seen表，缓存view/nextExpiry；scope绑定复用gate严格验证，invalid clock在未绑定期间亦sticky关闭。
- 实际effect执行“两段计算，一次发布”；REST receipt保持kind=recovery，WeakMap仅关联本地请求发起attempt，初次并行请求也捕获同attempt。snapshot返回短暂canonical/rawItems组合供该次观测，不把rawItems写入store。loadOlderTimeline执行正式callback的会话/lifecycle隔离，same-seq current胜出；older初始Map遇重复ID实际取最后raw项（并非最高sequence），prepare已与该规则一致。断线先关闭门禁及安排重连，再通知store，通知异常不丢重连。
- 独立审发现并修复启动hidden→建socket→visible/focus→首次snapshot才识别OpenCode的顺序：foreground fence即便runtime未知也保留，识别OC后消费一次并更换socket；对Codex不重连。永久实际effect回归覆盖这两种runtime。仅验证DOM visibilitychange/blur/focus，不代表真实Electron休眠/设备E2E已通过。
- 主专项83 passed/1.326s（owner13、actual older7、actual effect35、buffer/state28），完整renderer tsc通过；主全量543项：542 passed/1 failed（4.596s，无skip），唯一仍旧task-composer-preferences CRLF夹具故障，排除该模块后537 passed/3.963s，无skip。Web gate+source/test parity共95 passed/0.153s、完整Web tsc通过。初次owner测试2项失败均为夹具预期错误：较高合法keyVersion应续期，older重复ID初始Map实际最后项赢；修正测试并补后者prepare差异，无放宽门禁规则。
- 独立实现最终APPROVE：83项相关测试、两端gate各93项、renderer tsc、source parity及限定diff-check通过。另固定seed 0x1355bb1的10,000组实际merge赢家/prepare比对、10,000步owner对独立gate(coldStart)混合trace逐步一致（不累加正式用例数）。UI/readOnly展示尚未接入；不宣称预览已实际可见，更不宣称OpenCode可用。仅本阶段文件本地commit，不push/部署；Server分享/其余两端/总队列预算/发布门禁继续关闭。
- 计划/协议读者审完成，按意见消除旧“Windows仍未接线”的现状矛盾、明确blur和无UI边界，并限定只有live准入冷播种推进live高水位；条件修订已完成，无剩余文档阻断。

### 13.56 P2c-3 Windows临时预览展示（已完成测试与独立审阅）

- 13.55已提交d90e1359。本阶段仅把已提交的缓存view接入真实会话timeline，不新增gate/clock/timer或改正式文本。复用项目Marker，克制的辅助状态标签+有界高度纯文本区，不新增组件库、全局字体/颜色或滚动框架。最新版CLI离线索引未缓存，已使用项目已安装shadcn CLI查询info/docs；Marker无文档链接，按技能回退阅读本地已安装源码与组合规则，不下载/覆盖组件。
- 用组件局部context承载独立view，在正式TimelineEntry及其复制菜单之外渲染临时区；普通消息和已展开的推理分组共用wrapper，不强制展开现有折叠组。每次选择核对session/runtime/sourceGeneration、item归属及合法text/reasoning canonical形状。readOnly/shared、无context、跨scope/缺失/隐藏/partial项一律不显示；render只读已缓存值，不用当前时间延长或清理TTL。过期和断线仍由13.55正式owner提交空view。
- 新增中英标签，明确“未确认的临时预览”，文本只作React文本节点，不解析Markdown/HTML，不生成链接/执行/发送操作；item props不夹带overlay，memory/review/export继续显式投影且不含该字段。用户主动选择临时文本复制不受限制；所谓复制隔离仅指正式item的复制菜单与既有导出，不保证页面全选不含可见预览。
- 测试实际组件/context与真实scope selector，覆盖实时换view/过期空view、只读分享、跨session/runtime/generation、未知项、HTML/Markdown按原文显示及与canonical复制节点的兄弟结构；源码AST核对实际SessionDetail provider及三种group的wrapper引用。完整tsc/renderer回归后独立实现/文档审阅，按意见修正后单独本地commit。未运行真实服务/模型、未启用marker；其他两端、Server分享、预算与真实E2E仍是发布门禁。
- 主UI专项26 passed/0.943s，执行正式新模块声明、真实React/Marker/context、scope selector及原TimelineEntry dispatcher/sanitizer；重型Card/Menu primitive为stub，原27项真实copy/export路径测试是另组证据，不称本26项执行真实剪贴板/E2E。readOnly/无provider验证的是分享调用契约，并未挂载分享页；实际Collapsible没有挂载/点击，折叠语义不改来自源码审和真实3处wrapper引用检查。真实React context更新为新view再清空时只去掉临时区，正式卡片DOM节点保留。
- 主联合108 passed/1.155s（UI26+canonical27+owner13+actual effect35+actual older7），完整renderer tsc通过。主全量569项：568 passed/1 failed（4.751s，无skip），唯一仍既有task-composer-preferences CRLF夹具问题；排除该模块后563 passed/4.146s、无skip。独立实现限定APPROVE，独立UI/canonical/owner/effect组合101 passed及完整tsc/限定diff-check通过，无阻断；文档读者审建议已落实到本记录与协议，区分离线UI、历史owner阶段及未完成E2E。仅本阶段7文件本地commit，不push/部署，不把Windows展示当三端可用或marker发布授权。已提交85fe05e5。

### 13.57 P2c-3 Web实际canonical/owner/WS/临时展示接线（已完成测试与独立审阅）

- 复用Windows 13.52–13.56已验证合同，作为一个Web端移植/回归阶段，不重新设计gate。只读精确比较确认Web session-detail、timeline-entry、optimistic-timeline、event-buffer与13.51 Windows基线c125c507在规范化换行后逐字一致，可移植这些文件的已审差异；新store/hook/canonical/owner/view及专项测试使用Web本地副本，不跨应用生产import。gate已保持两端相同。
- 两个差异必须保留：Web session-event-state已有capability record预计算排序优化，只新增receipt与泛型保真，不复制覆盖该优化；Web session-view有不同的浮动面板/工具栏/host布局，只补逐页导出与统一download的canonical净化，保留所有Web布局差异。locale只加临时预览标签，不复制整份Windows词典。其余用户未提交文件继续不动。
- 先遵守web-next/AGENTS.md完整读取当前Next本地server/client与use-client指南；保持client边界和组件局部provider，不把物理WS/owner跨RSC序列化。沿shadcn本地组件查询/回退流程与已验证Marker样式，不新增下载/依赖/全局设计。浏览器DOM visibility/blur/focus语义与Windows合同一致，不能宣称真实浏览器休眠全覆盖。
- 依次落地并核对：同步serial store及sessionKey隔离/旧callback依赖；双侧canonical marker净化和copy/export；receipt/物理WS/attempt守卫及coalesce屏障；unknown-pair冷播种、旧HTTP隔离、原子canonical+view提交；owned expiry/前后台重连；局部context/readOnly/纯文本标签。每一步可独立跑相关专项，最后Web完整tsc/全量回归和Windows回归/跨端parity、独立审阅与文档修正后单独本地commit。
- 继承测试证据范围限制：AST执行实际effect/分页/dispatcher和React组件，WS/HTTP/clock/timer模拟，重型Card/Menu stub与真实copy/export另测；不称浏览器/分享页/设备E2E。Android实际接线、Server分享、原始队列预算和Connector增量发布仍未完成，marker/Provider/synchronizationReady继续关闭，无push/部署或真实服务/模型操作。
- 实施完成：Web本地专项162 passed/1.057s（含原有capability一次规范化/重复记录回归及纯gate parity），完整Web tsc通过。补充9个正式模块逐字parity及event-state仅排除既有优化的AST边界校验，共10项；session-view布局不纳入相同声明，其实际逐页导出/download通过canonical专项执行验证。测试用例名已改为Web，所有生产执行引用本端文件，不跨端借用实现。
- 实施前Web基线448项：445 passed/3 failed（3.815s）；实施后597项：594 passed/同3 failed（4.346s，无skip）。onboarding-page/privacy-policy两个模块为既有Next cjsCache/exports故障，task-composer-preferences为既有CRLF源码切片夹具故障，本阶段未修改其源文件/测试。排除这三个模块后589 passed/4.180s、无skip；不能称全量全绿。Windows关联gate/owner/UI/canonical/effect/older回归201 passed/1.034s，无skip。未运行Next生产build、真实浏览器或分享页E2E，不把tsc/离线React测试当作这些验收。
- 独立实现最终APPROVE，无阻断：本端专项170/170（11文件、1.104s）、完整tsc --noEmit --incremental false与限定diff-check通过；独立全量597项仍594 passed/3既有失败（4.319s），无新增失败。额外精确比较确认session-view只有三处预定净化替换、capability规范化优化与HEAD原文一致；实际SessionDetail及readOnly/memory/review/export调用、RSC边界和Codex 30Hz行为符合合同。主gate+两组parity105 passed/0.300s。文档一致性审APPROVE并修正两处旧现状描述；仅本阶段26文件单独本地commit，不push/部署，不启用marker或OpenCode。
- fresh-context读者复核后补清口径：9个生产parity路径为src/components/session-detail.tsx及src/components/session/下的session-timeline-entry.tsx、optimistic-timeline.ts、session-event-buffer.ts、session-remote-store.ts、use-session-remote-state.ts、opencode-canonical-timeline.ts、opencode-preview-owner.ts、opencode-preview-view.tsx。主162项不含后来新增的10项port parity；独立170、主105及全量597均与其他组重叠，不能相加。三个故障模块合计8项（5过/3败），整模块排除后为589，不是只删3个失败。
- 本阶段收尾后的门禁分三类：实现未完成的是Android实际接线、Server分享存储/public JSON净化、原始HTTP/WS队列总预算、Connector增量发布及完整同步/默认注册；验证未运行的是Next生产build、Android SDK/Gradle/APK、真实浏览器/分享页/原生三端验收与native时间戳/source-continuity探针；授权未取得的是P0b/D4真实服务/会话/模型实验。Next生产build须在Web发布启用前通过，不由本阶段tsc替代。Windows/Web接线已完成不等于实际验收通过，所有marker/Provider/synchronizationReady仍关闭。
- fresh-context文档复核最终APPROVE，无阻断；上述parity清单、计数重叠与三类门禁修订已复核，本轮读者未检查源码或运行测试，不重复算作实现测试证据。

### 13.58 P2c-3 Android正式投影marker隔离与hidden生命周期（已完成测试与独立审阅）

- Web实际接线已提交968cb317。Android不直接照搬React结构；本阶段先修实际SessionTimelineProjection入口，隔离预览marker并建立不丢版本的hidden表示，不接WS owner/timer/Compose，不启用任何发布开关。现有timeline/order/nextSeq的Int缩窄将紧接本阶段单独迁移，不能把当前Long事件序列当作已修复全链路数字合同。
- 新增Kotlin copy-on-write canonical helper：只移除content.opencodeProjection.livePreview，record保留其他字段，非record畸形namespace整体移除；原始RemoteTimelineItem及JSONObject不得就地修改。无需净化marker或畸形namespace时保持原引用；source、text、server contentHash/revision/updatedSeq保真，hash仍是wire版本事实，禁止当净化后内容摘要或重新回传。净化发生在正式投影而非API全局，后继gate仍能同次读取原始输入。
- Android会把content stringify到rawContent，所有类型必须在此前净化。hidden仅识别OpenCode来源及严格合法版本/布尔flags和generation，不让普通Codex/Claude/Dsh项的任意同名JSON控制隐藏。有效hidden不生成可见卡片，但在TimelineOrderingItem保留OpenCode身份、版本和隐藏事实；获胜hidden显式移除同sourceItemId整组旧可见行。两侧真实行在group空快捷分支之前，按最终OpenCode ordering的revision和updatedSeq精确过滤；hidden→较新空visible后零行也是正式结果，不能借旧行补空。
- 按设计审修订版本策略：任一侧带OpenCode身份时均以updatedSeq主序，live/同批/普通snapshot同序incoming胜；applyOlder显式同序current胜，且该策略同时用于ordering和消息选择，涵盖同seq/revision但不同正文。普通runtime继续原revision更大或updatedSeq不小的规则。单批重复ID、ordering及卡片必须选择同一版本，旧页更高revision不能越过更小updatedSeq。
- replace=true对于OpenCode不是删除凭据：保留已知OpenCode ordering及匹配可见行，同ID按上述序列仲裁；snapshot遗漏已知hidden、空投影或可见项均不删除其版本fence/正式行，不为未知缺席项造墓碑。原生删除/隐藏必须显式同ID更新。这使用现有canonical ordering库存，不另建无界seen注册表；不宣称已建立全历史/队列内存界。普通runtime仍保留既有replace语义。
- 核对reduceSnapshotWithLiveState、live批次、初始/older/optimistic归并都使用同一ordering事实；正式消息/rawContent与item复制不夹带预留marker，API/临时raw缓冲不作全局无marker承诺。Android无独立本地全量JSON导出，分享走Server createSessionShare，本阶段不修复公开JSON，仍是Server净化阻断。公共merge/sort只对含预留字段的旧rawContent做最小防御，不对每次普通runtime或已净化大JSON反复parse/stringify，不删用户正文中任意同名字串。若有独立直接写入路径，补最小防御或明确留为发布阻断，不假定仅入口helper即可覆盖。
- 测试编译并执行本端正式DTO/TimelineState/Projection/helper，覆盖不可变/引用/畸形namespace、多种卡片rawContent、failed→hidden/多行source、hidden→新visible、旧visible回放、旧hidden输家、snapshot+live/older及普通runtime/附件/optimistic回归；不只测试新helper。利用已有JDK/Kotlin/JUnit缓存离线跑；SDK缺失继续如实记录，不安装SDK或声称APK/真机/Compose验收。独立实现及文档审阅、修正、复验后仅本阶段文件本地commit，随后继续Long/raw receipt/owner和UI阶段。
- 三处设计审阻断按上述版本过滤、OpenCode主序/older来源策略、snapshot遗漏保留修订后，独立设计最终APPROVE。实现新增OpenCodeCanonicalTimeline.kt，实际Projection及OrderingItem接线，Controller.applyOlder同时传递ordering/messages的tie=false；没有移动API净化位置或改普通runtime版本合同。混合同ID批次即使后续source缺身份仍保留该批已知OpenCode仲裁，不因中途缺flags降级。
- 主离线JDK17/Kotlin2.2.0编译9个正式生产文件及4个正式测试文件，新增canonical投影21项与既有gate32/策略13项共66 passed（0.400s），无skip。执行完整DTO/投影/helper，不手抄枚举或stub这条生产闭包；Controller整体/Reducer/Compose未编入这组，older与snapshot+live语义用其实际公共merge生产函数验证，真实调用点另由源码审覆盖，不能称完整App/实际网络effect测试。独立实现审阅与普通runtime基线差分进行中。
- 本阶段另尝试Android工程级gradlew --offline --no-daemon :app:testDebugUnitTest，7s后在任务依赖解析报SDK location not found，尚未执行工程单测/Compose编译，不安装SDK、不改local.properties。离线生产逻辑仍可继续验证，此环境缺口属于真实Android构建/发布前门禁。
- 独立实现探针先复现3类缺口后已修正：同revision/seq的零行winner必须显式记录openCodeEmpty，不能只靠tuple过滤；OpenCode身份即使在较旧输入输家出现，也须sticky保留于ordering winner，replace前筛选使用任一侧已知ID，防卡片回退普通OR规则；合法hidden还必须partial=false，不能吞掉partial缺口项。正式投影现在净化后每item只生成一次行，零行事实与选中版本一起提交。补两项正式回归（含live/snapshot/older同tuple空值、身份输家及snapshot）并扩展partial用例，主9生产/4测试重新编译，68 passed/0.337s，无skip；待独立修后复验，不把首轮66通过当最终无问题证据。
- 第二轮独立探针发现零行库存还需在学到OpenCode身份之前保存：ordinary/缺失身份的空winner被较旧OpenCode观察提升后，仍可能被同tuple旧页补行；现字段改为通用emptyProjection，所有item投影记录，只有OpenCode仲裁应用过滤，不改ordinary空投影既有显示策略。另HotSpot探针实证200k已净化JSON只在无关位置增加livePreview键便使50次检查分配约39.7MB；改为定位root.opencodeProjection的直接字段、跳过字符串/嵌套容器后才决定是否调用JSONObject，既不删无关同名键，也不重复parse/stringify已净化正文。扫描器只筛查既有JSONObject序列化rawContent，不替代wire JSON/数值验证。补两项正式回归，主70 passed/0.339s（canonical25、既有gate/策略45）；测试组是递进复跑，不与首轮66/68相加。
- 独立实现最终APPROVE，无剩余阻断：扩展编译19个正式生产文件（含真实SessionDetailReducer/State、DTO/model/mappers）、4个正式测试及review harness，80/80通过（正式70+review10）。7个正确性探针及真实reduceSnapshotWithLiveState四种hidden/empty/visible组合通过；5,000组实际JSONObject序列化的scanner/canonical差分通过。200k正文/50次HotSpot分配探针从39,653,600字节降至14,392字节（无无关键对照10,400字节），不再随正文构建JSON树，但不声称零分配。扩展证据仍不是完整Controller/Compose/真实网络或平台org.json验收。
- 普通runtime独立基线差分以968cb317为基线、seed=0x1358d1ff，300 traces/10,500 steps/33,559个原字段检查点一致；通用emptyProjection另验74,854次（6,591为true，其中2,744保留旧visible行符合ordinary原策略），openCode/hidden保持false、原始JSON未变。这些trace及scanner探针不是额外正式JUnit用例，不与70/80相加。文档读者审的现状/引用与无操作引用措辞已修订，限定diff-check通过。仅本阶段7文件本地commit，不push/部署，不启用marker/Provider。

### 13.59 P2c-3 Android timeline Long与严格JSONObject数值入口（已提交97a56a3f）

- 13.58已提交d4887a7a；本阶段打通timeline的数值链，不提前接owner/UI或启用marker。RemoteTimelineItem的orderSeq/revision/updatedSeq、timeline page/snapshot/state的nextSeq、TimelineOrderingItem/TimelineMessage对应字段、SessionDetailState访问器及history/changes的API/Controller参数统一改Long。Reducer去除Int.MAX_VALUE钳位/toInt；投影排序、同tuple版本过滤、旧页及optimistic排序不得暗中缩回Int。普通runtime合法32位范围内行为不变，新增能力是保真接收大于2^31-1的合法序列。
- 新增API层safeJsonSequence共享验证函数，复用纯gate当前精确实现：只接受JSONObject已解析的数字，有限、非负、精确整数且不超过2^53-1；不接受字符串/Boolean/null、fraction、NaN/Infinity或超界。BigDecimal先比数量级再exact转换，极端指数不得展开巨型整数。gate复用同一实现以防两份验证漂移，gate现有32项及跨端合同回归继续执行。
- 实际timeline item/page/snapshot JSON转换提取为可离线执行的生产模块，由SessionsApi真实REST/snapshot/事件路径调用。缺省字段仅在原来允许的缺失位置沿用0/1默认值；字段存在但无效必须报错，禁止optLong/getLong宽松转换，禁止将坏数据修成0后推进游标。事件envelope.sequence也经共享验证而非getLong；失败沿现有解析/请求异常恢复路径，不静默跳过单个坏item后推进同批cursor。history/changes请求参数保留Long十进制，无toInt。
- 只读已发现RealtimeApi.parseSessionMessage把parseSessionEvent异常吞成null，直接加throw并不能防止坏帧越过；本阶段必须去掉session解析吞错，使坏JSON/坏数值/坏cursor触发现有连接catch/reconnect并从未推进游标恢复，keepalive仍返回null，dashboard解析不改。事件cursor须为规范seq:十进制ASCII数字、无leading zero、0..2^53-1且等于event.sequence；snapshot eventCursor/recovery nextCursor同样校验。eventCursorSequence统一这些规则，Reducer复用而非removePrefix宽松转换。测试必须实际执行session解析错误而非仅查源码，并验证坏批次不会交付/推进cursor；HTTP recovery坏数据整次请求失败。
- 设计审指出HTTP recovery目前是并行child launch，错误可取消parent，且只catch/snapshot后继续live仍可能越过坏补拉。本阶段增加小范围恢复交付屏障：已有recovery未结束时不交付live batch；处理subscribed触发新recovery后同样先等待。非取消错误记录该连接failure并关闭incoming，等待方检查failure后进入外层重连，不交付坏response/nextCursor或排队的live batch，不调用同cursor去重的snapshot作“假成功”。父取消仍传播；独立child取消按恢复失败重连。坏持久事件可持续失败，不声称自动自愈；不得清空/跳过其cursor。此改动不等于完整owner或raw队列预算实现。
- 这是“原始JSONObject值在DTO转换前验证”，不是保留原始wire数字词素或重写平台JSONTokener。非标准小数词素在平台/JS解析时可能已舍入，沿13.51既有范围说明，不承诺修复解析前精度。原始event/item、receipt、物理WS/attempt来源随后单独接线；本阶段不靠DTO反构raw marker，不将通过数字校验当live来源/新鲜度证明。
- 其他非timeline元数据（RemoteSession/runtime/notices及相应UI的Int版本）本阶段不迁移，不把timeline链修复称所有Android序列已Long化；它们不参与本阶段门禁marker的raw event/item验证。后继实际owner接入前须重新审计其scope/highwater及canonical来源，不能以这些Int元数据取代已验证的event/timeline Long。
- MAX_SAFE是wire证据上限，不是本地synthetic顺序上限：fallback/optimistic允许用Long生成MAX_SAFE+1等本地排序值，不把这些值重发为wire序列或用作gate的raw freshness证据。极限附近测试须覆盖这一差别。报错只含固定字段/协议说明，不包含原始正文、token或预览内容。
- 设计审条件已纳入：snapshot.eventCursor与timeline.nextSeq均存在时须一致（Server sessions.py实际同一next_seq生成），旧缺字段默认仍明确保留；subscribed payload.eventCursor若存在须严格且等于envelope.cursor。recovery nextCursor须不小于请求after及本页最高sequence，但允许高于它、也允许空页进位；坏response整体拒绝。Controller notices snapshot的eventSequence及所有Reducer/State游标转换也复用严格helper。未改变其他runtime合法数据合同，无新增用户边界。
- 正式回归：共享数值边界/恶意指数、实际JSONObject item/page/snapshot解码、存在无效与缺失默认、content/source不变；大于Int.MAX_VALUE及2^53-1的ordering/messages/hidden/empty/older/snapshot+live；实际Reducer游标推进且不钳位，optimistic排序和旧小数值回归；gate全部既有测试。尽可能离线编译真实API/Controller及调用闭包，明确缓存依赖与未编译Compose边界；SDK缺口仍不安装/不掩盖，工程级Gradle/APK/真机仍是门禁。独立设计审通过后实施，测试及独立实现/文档审通过后仅本阶段文件本地commit，不push/部署或真实服务/模型调用。
- 已实施并主测：JDK17/Kotlin2.2.0离线重编译36个正式生产文件（含真实ApiClient/SessionsApi/RealtimeApi、Controller/Reducer、session/dashboard实时控制器及所需DTO/model），7个正式测试文件共93 passed、无skip：既有70（仅类型迁移不删断言）+数值/实际JSON入口12+实际Controller Long6+实际实时内存传输5。没有混用旧cache DTO/Controller的Int ABI，没有手写API/枚举stub；缓存仅用stdlib/OkHttp/Okio/coroutines/JSON/JUnit jars。没有执行真实HTTP/WS、完整加载请求/Compose/SDK/APK/平台org.json。
- 独立实现审发现Job.join不会抛出child自身CancellationException，最初屏障可能把独立取消当成功且finally报恢复成功；已改为join后检查isCancelled，父取消仍直接传播，独立child取消转固定错误重连；只有recover正常完成才发恢复成功。永久实时回归覆盖坏帧拒绝整批、坏recovery挡住live并从原cursor重连、好recovery先于live、child独立取消不解锁live也不杀parent。当时独立复验仍在进行，最终结果见末条；SDK缺失门禁沿13.58，不安装依赖或启用marker。
- 第二次独立重复探针实证父任务取消后同步HTTP立即晚返回仍可抢先推进旧cursor（20轮中10轮失败），不是首轮单次通过即可排除。现于transport返回、事件/游标回调前及live交付前检查ensureActive，成功通知还须child active；join后重核connection generation，runtime refresh代际检查/安装在既有connectionLock内。新增正式父取消测试内置20次立即释放阻塞HTTP的交错，主93 passed/2.070s；独立98项（93正式+5review）修后通过，当时重复并发复验中，最终结果见末条。
- 独立实现最终APPROVE，无剩余阻断：稳定最新版36真实生产文件/7正式测试加5 review为98/98（2.873s）；5个并发review各20轮共100/100（15.526s），含好/坏恢复、父取消、独立child取消、旧连接迟到HTTP/WS不污染新连接。100是重复执行证据，不加到98或93，也不把正式父取消内部20次算20项。主最终93/93（2.079s）、限定diff-check通过。fresh-context读者审APPROVE，仅文档范围，不当实现证据。仅本阶段19文件本地commit，不push/部署，不启用marker；后继继续raw receipt/物理WS来源、生命周期保真、owner/expiry及UI。

### 13.60 P2c-3 Android原始wire evidence与物理WS接收凭据（已提交45c7cc82）

- 13.59已提交97a56a3f。本阶段保留后继gate必需的原始item/event及可信接收上下文，不接owner/定时器/Compose，不启用任何OpenCode发布。事件来源必须由本地transport建立，不能读取wire的同名receivedAt/connection/kind字段，也不能由已宽松转换的DTO反构JSON证明来源。
- 新增短命wire evidence类型：API timeline decoder保留原始JSONObject item引用，SessionEvent parser保留原始envelope引用；事件证据的receipt缺省为null，表示只有raw形状、没有live来源。public DTO可带可选证据（兼容既有构造调用），证据构造/原始字段仅模块内部可用，自身toString固定脱敏。不新建WeakMap/seen注册表，不复制大正文，不改原始JSONObject；外层DTO既有text/content仍非日志安全对象。
- evidence/receipt是public普通class而非data class，constructor和raw/本地凭据字段internal，避免public DTO的构造/copy暴露internal类型或自动component泄露raw。raw是borrowed引用，与DTO的content/source子树共享，并非深度不可变或不可伪造证明；普通DTO.copy也可携旧证据。后继owner必须在同一串行canonical/gate事务重验raw身份/tuple/scope和实际合并winner，不能凭evidence非null就准入。
- 正式canonicalTimelineItem除净化marker外还清除wire evidence，不让预留raw marker随canonical DTO继续流转；正式投影的ordering/messages/rawContent不承载evidence。无marker且无evidence时保持原引用；原始传输DTO/evidence/source/server hash/version不变。snapshot/REST item的raw证据暂不自动获得任何WS归属或live资格，HTTP attempt与实际canonical提交的关联留给后继owner阶段。
- SessionRealtimeController每次物理连接创建独立Any身份，不使用可被装箱/相等比较混淆的Long代际作referential gate token。新增仅session使用的typed frame/listener，在onMessage回调入口立即用注入的本地单调毫秒clock捕获receivedAt，再入队；默认System.nanoTime/1e6，非wall clock。dashboard仍沿现有String listener，不扩大修改面。frame/evidence/receipt的toString不包含正文。
- 默认clock使用共享origin的(System.nanoTime-origin)/1e6，避免原始nanoTime在Java规范中可为负；后继owner复用同clock，而不是各自归零。它不是Android elapsedRealtime或休眠/后台TTL验收；后台清理与真机验证门禁不变。
- live解析后只给已有原始event证据加本地live receipt，包含物理connection及原始receivedAt；若测试/其他transport仅提供DTO、无raw证据，保持缺证据，不重建JSON。每次HTTP recovery请求在调用前捕获独立attempt对象，返回事件仅加kind=recovery的receipt及当次物理连接/attempt，绝不冒充live、不得增加TTL。clock非法值保留给后继gate fail-closed，不回退Date/wall clock或重置收件时间。
- Transport的30Hz批次继续保留全部原始事件及receipt顺序，跨队列/复制/恢复回调不丢接收时间或混淆live/recovery；本阶段不声称Reducer已逐事件驱动gate，canonical批次折叠与生命周期门禁的原子接线下一阶段处理。现有UNLIMITED队列预算仍是发布阻断，不用本阶段短命引用当有界内存证明。后台/恢复清理仍需实际owner/lifecycle，单调clock不能替代它们。
- 独立设计条件已纳入：callback入口每frame只采样一次，排队/parse/copy不重新采样；每HTTP recovery页独立attempt；REST/snapshot本期仅raw/null receipt。证据不进入canonical/ordering/messages/state/持久存储，但未消费队列/最后batch仍可能保raw，不保证立即GC或内存界。原始item证据仅指item，不反链整个event/response；receipt只持Any身份/attempt和数字，不持socket/controller。额外覆盖无marker有evidence的canonical清除、多页attempt不等，以及本地入口覆盖不明transport既有receipt，未见raw时不反构。
- 正式离线测试执行真实API raw解码、canonical清除、session typed listener及真实RT controller：注入clock使队列/恢复延迟后仍保留onMessage时间；wire伪造凭据不能生效；live/HTTP recovery/无raw DTO三种来源隔离；不同物理连接referential不等；A→unmarked→A全事件顺序及copy后证据保留；旧连接迟到/cancel沿13.59回归。重编译真实闭包，无网络/SDK/真实OpenCode。独立设计审后实施，主测试、独立实现及文档审通过后仅本阶段文件单独本地commit，然后继续owner/expiry/UI。
- 已实施并主测：38个真实生产文件/8个正式测试文件，106/106通过（2.366s，无skip），包含上一阶段93+本阶段raw/listener 7+RT接线5+构造兼容1。不混用旧DTO类或API/枚举stub，只用缓存依赖jar；未打开真实HTTP/WS或执行SDK/Gradle/APK/Compose/platform org.json。独立审发现新增clock末尾默认lambda会破坏原public trailing retryDelay调用；已改为无默认internal五参注入构造+保留默认retryDelay的原public四参构造，正式测试编译并执行三参、trailing、positional和named四种原调用方式。测试数量按JUnit方法计，不把同一方法中的断言分别累加。独立最终证据见末条。
- 独立实现最终APPROVE：稳定版38真实生产文件/8正式测试及9 review独立重编115/115（106正式+9review，3.977s），9个并发review各20轮180/180（24.647s）；180仅为重复执行证据，不与115相加。覆盖本阶段全部来源/排队/多页/重连及13.59五项取消/恢复交错。独立外部Kotlin模块正负编译证明public opaque类型和DTO.copy(null)可用，而internal构造/raw不可访问；这不是Java反射安全边界承诺。来源/可变借用/无GC界/owner未接线文档已由实现审核对，fresh读者审APPROVE；按其建议在协议显式写明recovery也带当前物理token。限定diff-check通过，仅本阶段12文件本地提交，不push/部署，不启用marker。

### 13.61 P2c-3 Android串行owner与真实Reducer逐事件事务内核（已提交3f24cd4c）

- 13.60已提交45c7cc82。本阶段实现后继真实接线要用的同步事务内核，不声称SessionDetailScreen已经调用。owner每物理connection一份，不可重绑/复开；不持socket、timer/listener、原始正文历史或第二份seen表。缓存独立view/nextExpiry，读取不得看clock或刷新TTL。Compose、REST/older请求attempt归属与前后台重连由下一实际接线阶段实现，当前默认入口和marker仍关闭。
- Kotlin纯gate补与Windows/Web等价的observeLive可选coldStart=false；集成owner传true，每个未知pair首次只冷播种，但仍消费合法live高水位；默认已有测试行为不变。不能仅凭subscribe高水位及latest100就显示首次marker。
- owner.applyEvents调用真实reduceRealtimeEvent逐条计算，先完成整批纯canonical计算及每一步赢家观测计划，再推进gate并返回单个canonical+独立view结果；中途canonical计算抛错则gate/view完全不动。不得调用批量折叠reduceRealtimeEvents丢A→unmarked→A。只为OpenCode使用该内核，普通runtime仍保留原批处理，下一实际接线再调用并同步optimisticStore。
- 每步是否已接受来自真实Reducer去重/协议/session结果；item候选须匹配after ordering的revision/updatedSeq及该步实际incoming赢家，低序列输家、旧snapshot与重复event不得进gate。snapshot同ID最高updatedSeq、同序列最后项规则与实际projection一致，缺席known OC不当删除；hidden/零行保留ordering供退役。纯计算中暂存原始引用只到本次调用返回，不写正式state。
- 在同一同步调用重验raw envelope的protocol/id/session/type/sequence/cursor及DTO对应值、receipt物理token，Recovery还须attempt非null；raw item必须是raw payload.item/数组对应项的同一对象。item借用raw用真实decoder重验全部DTO字段（包括content/source引用、text/hash/order/revision/sequence），不从DTO反构JSON、不深复制正文；它只证明当次对象与canonical赢家一致，不证明不可变或原始数值词素。已接受的相关canonical更新若缺证据/证据矛盾，关闭该owner，不能跳过撤销事实还保留旧preview。非当前物理连接的迟到事件不得推进gate/clock或获得cold资格，原canonical语义保持独立。
- 只有真实Live receipt的合法session.subscribed能锁定一次高水位。generation只能由严格scope/runtime匹配、已接受的raw marker冷观察使临时gate恰有一个seen后锁定；不同generation/runtime冲突、坏/倒退clock和预算溢出永久关闭owner。Recovery/snapshot只冷记忆，不显示也不延长TTL；live TTL仍使用onMessage receivedAt，处理now单独注入。close/expiry刷新仅清独立view，不影响canonical结果；gate异常fail-closed不能回滚已算出的canonical。
- 正式测试执行真实API decoder+Reducer+owner，覆盖新pair冷播种、全局水位、同批A→clear→A/B→迟到A、hidden/零行、旧/同tuple赢家、snapshot重复ID与缺席、copy携旧raw/伪造字段、raw数组关联、外来连接/Recovery/无证据、scope/generation、坏clock、cached读取/expiry-only、整批计算失败不半推进。主离线真实闭包回归后独立实现审与文档读者审，修正后限定本地commit；不安装SDK或运行真实OpenCode，不push/部署。REST接线/实际lifecycle/owned timer/Compose/Server share/原始队列预算及发布仍阻断。
- 独立设计审APPROVE，补充约束：upsert在owner层强制event.sequence==raw/DTO item.updatedSeq、item.sessionId==owner session；每步meta/runtime后的实际session scope离开立即close。foreign receipt若实际选中了相关canonical赢家则不推进clock/TTL/seen而关闭owner，保留已计算canonical；foreign输家/重复/无相关变化完全不动。实际选中的OpenCode相关current Live upsert还须维护pre-lock scalar水位（非第二seen表、非所有event通用水位）：用处理前floor判断新鲜，再消费本次seq；未锁generation前的unmarked高序列同样消耗它。低于/等于floor或pre-item的canonical赢家只能对已绑定gate作snapshot冷观察，撤旧而不续TTL，不能从它新锁generation。snapshot完整长度/顺序/逐index raw对象及全部DTO字段绑定在推进候选观测前验证，覆盖DTO.copy删光/删尾/重排重复ID；所有关闭/校验也只能在整批纯计算成功后执行。每步仅暂存session与赢家引用，不保留各步完整timeline。
- 已实施并主测：39个真实生产文件/9正式测试文件128/128通过（2.659s，无skip），包含既有106+纯gate coldStart 2+新owner 20。真实API decoder、逐条Reducer和owner在同一闭包执行，不使用旧DTO类/API或枚举stub；正式测试内存夹具不打开HTTP/WS，不编译/执行Screen或Compose，不代表平台org.json/SDK/Gradle/APK验收。原Controller/Screen尚无调用，不改普通runtime批处理、optimisticStore或现有UI。fresh-context文档读者审APPROVE，按建议把协议last equal tuple改成highest updatedSeq/last input winning equal updatedSeq，以免暗示还要求revision相同。独立实现审APPROVE；主最终限定diff-check通过，独立最终证据见末条，尚未提交。
- 性能审指出snapshot已完整校验数组后逐winner又重复校验整页，形成O(n²)字段解码；已改为一次全页绑定+逐winner自身检查。新增40-item Counted JSONObject正式读取预算测试，拒绝逐赢家全页扫描，不把读取计数当真机耗时或完整历史内存界。scope未绑定也只维护已选中的OpenCode相关upsert scalar floor；普通无关item/合法loser不触gate、clock或floor。
- 独立实现APPROVE：最新39真实生产/9正式测试加18 review重新编译146/146（128正式+既有review9+本阶段owner review9，3.851s）。独立80-item线性读取probe通过；40×20批与真实逐条Reducer fold的canonical结果一致，不累加到正式用例数。缓存逆向修前实现自主复现两条证据绕过（8 review中2失败，0.477s），现实现同组全部通过。18 review重复稳定性结果随后补；无网络/SDK/真实模型。仅本阶段6文件本地commit，不push/部署，不启用marker。
- 自审与独立probe关注点发现两条绕过：payload.item=null/改成普通新ID会使候选消失而早退，snapshot非赢家DTO.copy改低tuple可改变实际选择、同时仍持相同raw引用。已对每个已接受upsert在零候选时也核对header/raw payload/完整DTO一致性后才允许合法loser无clock返回；snapshot逐index也重验全部字段，不只对象位置。新增2个永久JUnit方法覆盖候选消失和非赢家标量篡改；gate关闭保留计算后的canonical。两阶段异常测试另覆盖metadata离开scope后第二事件计算失败、坏now也不提前关闭gate。

### 13.62 P2c-3 Android实际owner/REST/生命周期及expiry接线（实现及独立审阅通过，随13.63收口）

- 13.61已提交3f24cd4c。本阶段把已审内核接入实际Screen/Controller/物理连接，先不做临时预览Compose排版；后续UI只读独立缓存值。普通runtime继续原Controller批处理和UI语义。OpenCode相关receipt全保真、marker/Provider/synchronizationReady仍关闭；无真实服务/模型调用、SDK安装、push或部署授权。
- 新增可离线执行的SessionPreviewLifecycle协调器，Screen的Main.immediate线程是唯一调用者，不靠Compose updater重放业务逻辑。它按页面session token、前后台epoch和物理连接token管理owner与短命HTTP request attempt，不持socket或原始正文历史/第二seen表。任何close不可同token重建，只有新物理连接创建新owner。核对session/runtime变化并关闭旧scope；未知/非OpenCode不增加预览或额外重连。
- 保留SessionRealtimeController.start原public参数/尾lambda兼容，用internal独立命名入口增加物理生命周期observer。每次连接attempt在任何事件交付前用suspend started通知Main安装token；native onClosed/onFailure和finally/cancel均发带原token的terminated，Main仅关闭匹配的现owner。cancel/background/页面dispose亦由Screen同步失效，不等HTTP recovery结束。native线程只排入Main，不直接改Compose/gate；重复终止及旧连接终止不得关新owner。物理通知不取wire自报字段，不改dashboard。
- REST初始snapshot及older增加internal短命observation返回（canonical state+原始items），原public返回类型与调用方式保留wrapper；真实API调用后经纯投影builder生成，不把raw写state。发请求前Screen捕获页面/可见epoch/当时物理attempt（包括无连接）；回包不能读取新owner给自己重绑。不同页面/后台epoch回包不改正文、scroll/loading/toast；同页面旧物理请求可沿既有canonical合并，但不能观察新gate。每个HTTP请求有独立attempt，不建全局注册表。
- owner补cold timeline提交接口：实际Controller先完成snapshot-with-live或older纯合并，再从原始items与before/after ordering选择该次实际赢家并冷观察；真实decoder重核全部raw/DTO字段，HTTP绝无live资格、不更新live floor或TTL。snapshot-with-live在已初始化current的相同seq由current赢，未初始化使用真实Reducer短路规则；older相同seq始终current赢。重复ID按原projection最高seq/同seq最后项规则，latestN缺席不当删除。旧/无socket attempt若实际选中相关OC赢家或改变scope，保canonical但关闭新owner，不读clock、不推进seen/TTL；合法loser/无关变化完全不动预览。门禁异常关闭预览，canonical纯计算失败不半推进。
- Screen实际onEvents在Main重新核对页面/visible/effect active与物理scope，OpenCode走协调器/真实逐事件内核，普通runtime走原批量Controller。canonical state与独立preview frame（view+nextExpiry+connection）用Compose Snapshot.withMutableSnapshot一次发布，不把preview放进SessionDetailState/messages/order或持久数据；optimisticStore仅在发布成功后同步一次。外部通知/滚动也只在提交后触发，失败不能重放gate或续TTL。
- 一个LaunchedEffect拥有expiry job，只按已提交frame的nextExpiry调度，复用SessionMonotonicClock；wake后核对页面/物理token并sweep、发布expiry-only新frame。render只读缓存不看时间；提前唤醒按剩余期限重排，不循环delay(0)。ON_STOP/dispose/断线同步关闭预览并失效request epoch，ON_START沿原既有实时effect建立新物理连接，不复活旧owner。关闭frame更新使旧timer取消；不宣称覆盖Android设备休眠/OS冻结。
- 测试：真实Controller纯builder+REST cold实际合并（重复/同seq/隐藏/零行/源字段/无rawstate）、真实RT observer顺序/旧token/取消/补拉阻塞时native终止，协调器真实Reducer/owner路径与旧页面/后台epoch/无socket请求/旧连接HTTP隔离/expiry-only/新连接重入；验证普通runtime保留原batch及optimistic路径。Screen可离线源码/AST调用检查，不伪造SDK/Compose API stub称工程编译通过。当前无Android SDK，完整Gradle/APK、platform org.json、Compose及设备交互仍未验收；若无法完整离线编译实际Screen，明确记录而不安装依赖掩盖。主测→独立实现审/修正→文档读者审→限定本地commit后继续Compose UI/Server分享/队列预算与发布门禁。
- 独立设计条件APPROVE并采纳：started在openWebSocket前await Main安装，Main重验页面/visible epoch/effect active/controller generation，协调器亦以scalar generation防旧start；native terminated投递不依赖realtime/recovery child活性，同token不可复开。页面token/DisposableEffect均按session/page identity建，A→B→A旧闭包自比较sessionId不当资格证明。旧/无socket HTTP若实际改变相关OC赢家或scope，保canonical但不clock/seen/TTL地关当前owner；只有合法loser/无关变化才能完全跳过。in-flight采用每请求身份CAS，ON_STOP/dispose同步失效epoch/释放loading，旧finally不能解锁新请求、旧failure不得toast。IO builder与Main compute方法不写optimisticStore；Snapshot块只赋预计算state/frame，成功后才reconcile/通知/滚动；发布失败不可重放gate，关闭preview并安全清frame。initialSession、takeover等非WS session metadata写入也同步scope检查。单timer读已提交绝对expiry，醒来重核token/epoch，提前唤醒最少正delay。独立测试与真实Screen调用映射必须覆盖这些边界，SDK缺口不伪称通过。
- 主离线闭包41个真实生产文件/10个正式测试文件152/152通过（4.043s，无skip）：既有128+生命周期/REST/纯builder20+实际RT observer4。阻塞补拉native close用例在synthetic单线程串行caller上，对非空事件和空页cursor分支各重复10轮；释放HTTP前确认owner已失活，释放后必须抛固定closed错误触发重连，不能默默丢弃事件再ACK cursor。20轮只是方法内部交错，不加到152项；这不是Android Main/Compose运行证据。保持原public start与构造兼容；observer抛错不阻止finally清理/后续attempt。
- 自审与独立审发现未初始化snapshot短路可真正选择比旧inventory低的seq，原helper按旧floor过滤会留下不属于新正文的overlay。已按真实after赢家纳入该情况，并在发生canonical回退时关闭owner，不降低floor或伪造冷准入；新增永久测试。同一修前独立probe真实重编171项仅该1失败，修后同断言通过。最新独立179/179（152正式+27review，5.972s）已通过，最终重复/源码审结果待补，不与主测相加。
- 实际Screen通过Kotlin2.2 PSI语法与AST/调用映射核对：初始/refetch、older、real RT、metadata、前后台/dispose、expiry全部连接；两个Snapshot发布块仅预计算state/frame赋值，store同步在其后；未再调用legacy timeline merge接口。PSI先将Windows CRLF按编辑器语义归一化，不修改源文件。此检查不解析Android/Compose符号，不等同SDK类型编译或APK/真机验收。当前无Android SDK，未安装依赖、未启动真实服务、未作模型调用、未push/部署，provider/marker/synchronizationReady仍关闭。

### 13.63 P2只读同步收口（代码与离线验收完成）

本节覆盖13.62之后的最终接线与门禁，前文为实施时的历史状态。本轮不再拆新子阶段，不实现P3写操作。

实施结果：

- Connector将真实SSE的step/part started、text/reasoning delta接到有界候选累积器。仅当同一物理流见证起点、REST已确认part和排序槽、原owner已sealed且原读ticket仍匹配时发布独立livePreview；正文仍只取REST。最多4个active step，seen ID每会话最多8192个、每ID最多128字符，active REST模板每会话最多256 KiB；preview文字每part最多64 KiB，保留既有候选总字节/chunk上限。不缓存全量历史正文。
- 预览与正常timeline共用publication lock、ledger revision及strict ACK journal；ended/ACK交错只丢本地候选并重新校准，不错误隔离整个来源；await期间新suffix不能被旧ACK吞掉。REST重校准清marker后换新previewId，不复活已退役ID。正常delta不触发全历史REST轮询。
- 现有恢复循环每30秒补偿一次库存、已知会话meta/state及LRU最多32个watched会话的完整历史；不取消健康的在途工作、不按事件建task。预览发布最多10Hz；重试严格遵守原cooldown，避免1ms空转。durable/unknown仍保守失效；持续原生改写可能推迟seal，不承诺无延迟或原生事务一致性。
- Android完成实际owner/REST/前后台/断线/expiry接线，并用独立纯文字临时预览显示text和展开的reasoning；空canonical不制造可复制消息，零行overlay不被welcome/loading空态遮挡。原始session队列限定16帧/每帧1 MiB UTF-8；溢出终止原owner并恢复，不静默丢帧后推进cursor。
- Windows/Web原始WS帧限定1 Mi字符，初始/恢复队列最多128事件/8 MiB原始UTF-16预算；超限立即fence旧回调并关连接，从已处理cursor恢复。提交buffer同步flush保序，单个超大HTTP恢复事件同步提交而不留pending；不丢生命周期撤销事实。
- Server在新分享snapshot写入和所有公开读取处剥离livePreview，覆盖旧分享；只净化保留命名空间，原始authenticated timeline、canonical内容、source/hash/revision均不改。marker实际使用durable timeline，并非内存专用通道，可能留在DB/备份；display TTL不是数据擦除。
- 默认Provider顺序保持Codex→Claude→DSH，再追加OpenCode；注册/发现不创建、启动或附着实例。写capabilities仍为空；Provider描述readOnly=True，实际runtime仅健康scoped同步器运行时readiness=True。未修改主力配置或启用现有设备实例。

测试与审阅：

- Connector全量：3806 passed / 23 failed / 3 skipped。隔离detached基线3f24cd4c为3798 passed / 24 failed / 3 skipped；当前23项失败全部在基线复现（旧Claude/Codex路径与SDK、配置/FS/DSH、sync-state），基线另一个ownership RPC失败在当前通过。没有新增失败，不宣称全量绿色。P2流式/恢复子集及独立SSE探针通过；最终Ruff通过。
- Server OpenCode及notice snapshot最终全组270/270通过（119.61s）；真实Connector子进程→scoped Host→authenticated HTTP→Server receipt覆盖canonical、拒绝/缺失与新增preview→同ID最终正文。preview桥接5项通过；分享回归通过。
- Windows 214、Web 226项P2相关测试通过，包含实际完整WS effect而不只有helper；两端TypeScript noEmit通过。溢出/恢复组独立复跑两端各55/55通过。
- Android重编41个真实生产源文件、10个正式测试文件，155/155 JVM测试通过；Screen PSI/实际调用映射通过，SessionMessages PSI语法通过。独立实现审APPROVE。没有Android SDK，因此**未做Compose符号/类型编译、Gradle/APK、platform org.json或设备验收**。
- Connector流式与Provider准入、Android实际接线及最小展示、Server分享与Windows/Web缓冲均经独立审阅。修正了审阅发现的ended/ACK错误隔离、previewId退役后复用、cooldown空转、零行空态遮挡、effect测试缺绑定和超大单事件留队列问题。

交付边界：仅本地提交；未push、部署、打包、安装依赖或执行真实OpenCode/模型请求。真实2.2.5服务/TUI联动、浏览器/桌面UI、Android完整编译与真机、长时RSS/后台休眠仍待验收。升级时需协调Connector、Server及三端marker隔离版本。P0b/P3及之后的创建/发送/steer/停止/目录/表单等仍未完成；P2只读代码收口不等于完整首版完成。

### 13.64 P3前置边界修订与版本策略（2026-11-11，本轮）

- 用户确认将原attach-only边界调整为：兼容现有服务优先，无服务时本地CLI/桌面内置CLI/随包CLI兜底；共享原生配置/会话，不要求安装或打开TUI。实时执行控制依赖同一后台，不将共用数据库等同于同一执行源。已同步1、2.2、5.2、6、11及D1；受控启动与打包列为一个有限前置交付，尚未实现。
- 只读核对本机桌面安装：resources/opencode-cli.exe、opencode-cli.version及app.asar存在；manifest和应用package版本为2.2.6。未执行CLI、启动服务或读取用户service.json/模型密钥；CLI的PE版本不作为OpenCode产品版本证明。
- 版本准入从精确2.2.5改为`>=2.2.5 <3.0.0`稳定版，允许v前缀/构建后缀；保留原始version，runtime identity改报实际连接版本，未连接/停止后为空。不因放宽版本移除认证、响应结构、注册一致性或来源锚点检查，也不开放写能力。
- 同一live bundle的PID/原始version变化仍quarantine并drain；重新attach时按既有锚点连续性校准，匹配后可保留原namespace与AA会话ID。自动跨进程重发现/恢复属于后续生命周期交付，不冒称本轮已有无感热升级。
- 离线验证完成：主专项discovery/provider/协议fixture 201/201（1.78s）；全部OpenCode回归2723/2723（76.59s），包括保留的live换版本quarantine测试。覆盖2.2.6/更高稳定2.x/v前缀/build准入、旧版/major/预发布拒绝、注册不匹配拒绝、实际版本显示与stop清空、2.2.5→2.2.6且换PID后重新attach保留锚定会话ID。专项包含在全组中，不相加；无真实服务流量。
- 七个Python文件Ruff check/format通过；独立代码审APPROVE，另跑discovery/provider/fixture/read_recovery 225/225（4.46s）；独立文档读者审APPROVE。仅提交本轮版本策略、测试与文档；没有模型请求、主力服务操作、依赖安装、push或部署。后续继续P3前置启动链路与打包，不能据此勾选P3写操作或原生验收完成。

### 13.65 P3前置：服务复用、CLI按需启动与随包兜底（审阅未通过；按用户要求暂停）

- 接续ee5b637a，按5.2实现一个完整前置交付，不重做P2。官方9bbb8ce源码核对启动命令为serve --service，原生负责注册记录、共享状态路径、固定服务端口仲裁和incumbent复用；不能使用会替换服务的Service.ensure/stop。
- 实现范围：discovery默认auto、可显式attach；endpoint仍只attach；配置路径/系统PATH/桌面内置/随包CLI选择与版本防降级；缺失或旧PID确已不存在才启动；保留单个未就绪候选跨取消/重试，普通停止不杀共享后台。自定义registrationFile可连接，但不重定向原生启动位置，需使用对应XDG环境的默认发现位置才能自动启动。
- 草稿已接线：新增binary.py/service.py及两组专项测试；Provider/config/runtime允许discovery auto及显式attach，并接入启动器；桌面主进程注入bundle目录；prepare-opencode.mjs、dist/pack和extraResources接入构建时CLI准备。构建输入固定官方2.2.6发行归档与release API SHA256，不改变运行时2.x兼容策略；未执行真实归档下载、打包或OpenCode CLI。
- Windows草稿使用短命隐藏PowerShell Start-Process转交，尝试使共享后台脱离Electron的taskkill /T清理树；注册准入等待短launcher退出。但跨重试交接有已复现缺口，不能称Windows真实生命周期已验收。

本轮验证结果（均为当前草稿，不覆盖整个P3）：

- 主Connector binary/service/provider专项82 passed、1 failed（2.01s）；失败是旧missing_service用例仍默认auto、未显式选择attach，因此预期not_running与实际custom-registration限制错误不一致。需保留显式attach回归，并另测新auto行为，不能删除旧语义保护。
- 主Ruff check尚有1项C408（tests/test_opencode_service.py的kwargs=dict(...)），未达到提交门禁。限定已跟踪文件diff-check通过；本轮未重新跑全部OpenCode或旧Provider全组。13.64的2723 passed属于ee5b637a版本策略提交，不能当本轮启动器回归结果。
- Node随包脚本离线测试主/独立均4/4通过；桌面主进程TypeScript noEmit主/独立均通过。缺少实际bundle时--verify明确报ENOENT；不是已成功生成、签名或安装exe的证据。
- Connector独立审阅33项binary/service测试通过（1.42s），另有两个fake探针复现下列启动交接和水位问题；桌面独立审阅以合成附属文件删除探针复现资源漏验。两位审阅者均已停止，无正式文件改动。

恢复时优先修复的明确待办（本轮按暂停要求不再修改）：

1. **启动交接跨重试**：Windows短launcher poll=0但原生尚未注册时，候选不再被保留；连续两次ensure超时的fake探针得到spawn_count=2。须独立记录尚未完成的交接，不以短launcher退出视为可再次启动，覆盖超时、取消和重新配置后的重试。
2. **版本水位按来源保留**：现仅一个KV槽；先记路径A=2.3.0，再记路径B=2.2.6，会覆盖A水位。fake探针确认回A选择器得到minimum=None。须按注册路径保留并设置容量边界，不让换配置绕过防降级。
3. **CLI探测严格有界**：cli_version阻塞read(stdout)，5秒timer只kill直接进程；.cmd/.ps1包装器的后代可能继续持有管道，不能保证EOF或线程结束。此项为静态确认，未做真实CLI复现；需补合成后代持管道测试及有界清理，同时核对启动器整体超时覆盖探测/HTTP等待，而非只限制轮询。
4. **候选优先级/兜底隔离**：当前把尚未使用的随包版本也纳入最高已知版本，可能迫使兼容的本地CLI升级；遍历时坏bundle还可能阻断健康本地CLI。应先依据本地安装/已观察服务水位选择本地候选，只有需要兜底时才校验/执行bundle，补相应回归。
5. **macOS签名与哈希**：打包前记录的主程序SHA256可能被后续codesign --force改写而失效，导致安装后Connector拒绝bundle。须协调最终签名产物与运行时完整性校验，验签名后的资源，不能只测预签名目录。
6. **完整资源清单**：--verify现只检查主程序/许可证。独立合成探针删除support/native.dll后仍通过，缺失附属资源可能被复用/打入安装包；须为完整解压资源记录并验证文件清单/哈希。
7. 修正上述旧attach用例及C408后，再跑新增故障注入、全部OpenCode和相关旧Provider/桌面主进程回归，重新独立审阅；未全部通过不提交该草稿。

暂停边界：本轮实现及文档留在工作区，**未提交、未推送、未部署**；保留原有.gitignore、Markdown文件链接/文件面板等无关改动，没有将其混入。未安装依赖、下载CLI资产、操作主力注册/配置/服务或调用模型。隔离无模型原生启动/空会话测试此前已询问但本轮未执行；暂停后不因先前询问自动恢复。P3创建/发送/steer/停止、接管和投递语义验收仍未完成，业务写能力继续关闭，P3前置及P3清单不勾选完成。恢复需用户明确指示；届时先修本节待办，再处理P0b原生测试授权与后续P3操作。

### 13.66 P3恢复：官方服务管理与原生控制（2026-11-25，代码与离线验证完成）

本节覆盖以ee5b637a为基线的本轮修改，替代13.65暂停时的草稿状态。保留Python Connector、既有Server RPC/ACK和同机REST/SSE结构，不新增SSH、Node桥接或第二套远控服务器。生命周期、打包及控制/Server模块分别实现、测试、独立审阅；因共享runtime接线，本轮收为一个P3代码里程碑提交，不伪称此前已有分段commit。P3整体仍待原生验收。

#### 参考与实现

- 官方基线：2.2.5提交`9bbb8ce18c80f099e0e448775f59d965ead40a21`与本机桌面版2.2.6提交`dc2ffcf8bf26f9e669b6aa22b95f50e12be15e06`。核对`packages/gui-plugins/src/ssh/{bootstrap,controller,command,main-machine}.ts`、`packages/client/src/promise/service.ts`及`packages/protocol/src/groups/session.ts`；借鉴发现/注册认证、就绪探测、候选交接、共享服务生命周期和原生会话API，不照搬严格同版本替换、联网升级或杀共享服务的策略。运行时仍接受稳定`>=2.2.5 <3.0.0`，不保证所有未来2.x都兼容。
- 服务链：新增`binary.py`、`service.py`；CLI优先级为显式路径→PATH→桌面内置→AA bundle。静态发现/校验不执行，runtime start才按需启动；活服务不替换、不停止。总deadline覆盖选择、版本探针及HTTP就绪；Windows短launcher已退出但尚未注册的交接状态跨超时/取消/重试保留，不能重复spawn。按注册路径保存版本水位，最多64路径，满时显式拒绝，不通过淘汰旧水位绕过防降级。
- CLI版本探针：有界时间/输出，Windows使用自有Job和挂起创建后恢复，POSIX独立process group；仅清理短命探针的后代，不把共享后台放入清理Job。未执行真实OpenCode CLI。
- 随包链：新增`bundle.py`、`prepare-opencode.mjs`及测试；manifest v2校验全部资源的精确集合、SHA256、来源/许可、路径/链接和目录预算。只有轮到bundle候选才验证，坏bundle不阻断健康本地CLI。Electron注入资源目录，pack/dist接准备和最终资源验证；mac在子代码签名后、外层app seal前更新哈希并在seal后复验；Windows保留第三方opencode.exe上游字节，AA主程序与安装包签名不变。未下载真实归档、运行真实codesign/Authenticode或生成本轮安装包。
- 控制链：新增`control.py`、`control_store.py`，接入runtime的create/start/steer/interrupt/takeover；新建首条传cwd、agent/model，send显式queue，steer显式steer，停止使用`interrupt?resume=false`。HTTP写入有界、禁环境代理/重定向、无自动重试；附件显式拒绝，完整目录、问答、命令及附件留P4。选择仅随创建/发送参数传递，本轮不提供独立selection写入口或动态目录UI。
- 持久化：runtime-scoped JSON KV在POST前写journal，绑定source generation、AA/native ID、接管事实和请求指纹；不保存prompt明文或原生凭据。原生session/message ID按generation、AA ID及clientMessageId确定，timeline回传精确clientMessageId，不按文本去重。每runtime最多1024绑定/4096操作，每次选择也占操作条目；满或损坏时明确拒绝写，不淘汰未知记录。该journal是去重/权限状态，不能当普通缓存删除；长期归档与容量扩展未实现。
- 创建与投递：原生创建前持久绑定，首prompt失败/未知仍返回`created:true`并保留绑定；重试只GET原生detail、inbox或精确message取证，不自动重复POST。接受仅表示inbox受理，不伪造running/完成；终态继续由P2原生读同步投影。已撤销或导入的绑定不能通过create重试重新授予控制。Server保留unknown平台ID/候选native ID；整个HTTP创建请求若改建新AA ID，没有自动跨ID恢复表，Connector会拒绝同clientMessageId跨AA重复create，必须在原会话核实，不能宣称HTTP重试恢复已闭环。
- 接管与并发：导入会话默认只读，撤销只禁止后续AA写，不停止原生执行或取消已受理输入。每AA会话串行，最多32个活锁，finally释放。每次操作重新校准detail/active/inbox/pending及最新user head，检测外部活动后冻结steer/interrupt/选择，须显式再接管；已观察AA消息原子标observed，回退旧消息不作为新的控制许可。选择变更先整体核对journal，预记已匹配值，超时只回读、不覆盖外部新值；204后必须确认生效，再次核对活动才投递。原生没有CAS，检查后仍有TUI竞态，不承诺排他锁或绝不影响共享会话。
- Server：OpenCode创建先检查runtime可写，先持久化readonly/blocked平台占位，不在请求层假造或清除active-run；严格核对ACK的AA/runtime/runtimeId/native binding。创建确认后才授接管。预分配AA ID，在插入前直到创建RPC/完成阶段持有独立`opencode-control:<AA ID>`协调锁，接管/撤销同锁等待后重读，避免迟到创建覆盖撤销；复用现有RedisCoordinator，lease120s/等待75s，续租与丢锁取消/提交前token fence。不跨创建RPC持timeline fence；有Redis可跨worker，无Redis仅支持单Server进程。Codex仍走既有分支。
- 默认门禁：`AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES`未设为`1`时所有runtime写入口拒绝、写能力不可用；保留Server客户端特性门禁，二者互不替代。未做原生验收，不建议开启日用。

#### 测试与独立审阅

复用既有`.cache/opencode-tests/connector-dev-313-011b4542c47e425d8c879b686b2db17b/Scripts/python.exe`及`server/.venv/Scripts/python.exe`；没有新建依赖环境或安装包。测试使用固定`.cache/opencode-p3-*`目录、fake HTTP/进程与合成资源，不读取主配置、主会话或模型密钥。

| 范围 | 最终证据 | 不代表什么 |
| --- | --- | --- |
| Connector全OpenCode | 在connector目录：`<isolated-python> -m pytest -q -k opencode --tb=short --basetemp=D:/Agents-Anywhere/.cache/opencode-p3-final`；2838 passed、1 skipped、1126 deselected，92.61s | skip为Windows文件symlink权限不足；目录/root junction拒绝已测。不是原生OpenCode或旧Provider全量绿色证明 |
| Connector旧Provider回归 | `pytest tests -q -p no:cacheprovider -k 'provider and not opencode'`：72 passed、5 failed、2 skipped、3886 deselected，8.68s；同解释器对干净ee5b637a源码单独复跑5个失败全部同因复现，1.61s | 5失败为Codex配置POSIX脚本在Windows执行/可执行位假定两项、Codex/DSH symlink权限两项、路径大小写断言一项；未修改旧Provider，不将此结果称为全仓绿色 |
| 生命周期专项/独立审 | binary/bundle/service/provider专项131 passed、1 skipped；另一审阅者交叉复跑资源/生命周期79 passed、3 skipped并APPROVE | 专项包含在全OpenCode组，不相加；较早交叉版本3 skip仍为symlink权限，不伪称所有平台实测 |
| 原生控制独立审 | control/client/read_sync/provider综合206/206；选择超时后外部改写、takeover基线observed与旧消息回退等独立探针通过，最终APPROVE | 都是离线假服务，不是原生协议运行验收 |
| Server最终专项 | 在server目录：`.venv/Scripts/python.exe -m pytest tests/test_opencode_session_control.py -q --tb=short --basetemp=D:/Agents-Anywhere/.cache/opencode-p3-server-final`；82/82，2.30s | pytest已有缓存nodeids权限警告，不影响测试；未连接生产Server/Redis |
| Server相关回归/独立审 | 最终综合209 passed、2 skipped、217 deselected，16.93s；覆盖control/client_features/backend_mvp/runtime_instance_routing/session_runtime_identity中OpenCode、接管、创建、steer、interrupt、失败恢复等选定用例。独立审通过，另复跑旧Codex/创建/接管/steer/interrupt/turn_failure 23 passed、1 skipped | 不把重叠组或独立复跑加总为新的通过数 |
| 桌面随包脚本 | `node --test scripts/prepare-opencode.test.mjs`：36/36；含本地真实WinPackager.shouldSignFile语义和合成最终资源验证 | 没有真实下载、签名或安装包 |
| 桌面主进程 | `tsc -p tsconfig.json --noEmit`通过；已编译的connector-supervisor/main-lifecycle/local-runtime测试15/15 | 不等于renderer、安装版或三端E2E |
| 静态/差异检查 | OpenCode生产与相关测试Ruff check/format通过。Server服务/ports/新测试4文件全规则通过，既有API/deps/仓储3文件按`--select F,E9`通过；`git diff --check`通过 | 不是Server全规则绿色：七文件全规则118条＝干净基线116条＋沿用FastAPI声明习惯的两个新增Depends B008；未借本轮重构旧风格。静态检查不替代运行验收 |

13.65全部7类待办均已修正并重新审阅。控制首轮审阅另外复现了创建重授、选择变更重放/省略绕过、204未生效继续投递、外部活动漏冻结、取消异常被fence覆盖及旧AA消息回退问题；修正并加入回归/独立探针后才取得最终APPROVE。没有把第一次失败或旧版本通过数冒充最终全组结果。独立文档读者审APPROVE，按建议将P0b的“实际2.2.5结果”改为如实记录实际版本，与本机2.2.6及当前验收口径一致。

#### 剩余门禁与提交边界

1. **唯一P3整体验收阻塞是未执行原生闭环**：已询问是否允许用独立XDG/数据/工作目录、仅本机端口及本地模拟模型启动真实CLI，费用为零、不读主账号、不停现有服务；尚未获答复，未执行。本机只有已安装桌面CLI 2.2.6的只读路径确认，不能冒称2.2.5实测。获准后记录实际版本及启动→创建→queue/steer→interrupt→失败后继续、重复ID/超时恢复证据，再决定写能力支持矩阵；未通过的能力继续关闭。P0b其他目录/附件/form/TUI探针仍按对应阶段验证。
2. P4及三端完整交互、Android SDK编译/真机、Windows/Web真实UI、真实归档/签名安装包、长时资源和独立TUI并发均未验收，不包含在本轮“代码与离线验证完成”中。
3. 本轮仅提交明确P3文件与本计划；保留`.gitignore`、renderer Markdown文件链接/文件面板等无关修改，不stage或覆盖。没有push、部署、操作主力服务或模型调用。提交说明为`feat(opencode): implement gated native session controls and service lifecycle`；实际hash以git日志为准，真实验收证据后续另记。

### 13.67 联调审查与执行顺序修订（2026-12-24）

基线 `14d2de04`。审查已复现：发现上报只有 runtime.config，创建被静态能力检查拦下；六会话轮换后第一次查询状态为空，发送被拒；重复创建超时产生多个平台占位；普通消息占三个操作槽，4096 槽耗尽后拒绝新写；已有会话发送不接受 selections。第 13.66 节的“唯一阻塞”结论撤回。

1. [x] P3 修正。按实例读取实时写能力，缓存未命中时有界等待并校准，创建按用户、Connector、实例、clientMessageId 恢复同一平台记录，原生投递未知不重发。控制日志改为有索引的 SQLite 增量事务，保护旧 JSON 迁移、接管撤销和去重。用真实协议序列化、超时、故障注入及越过旧容量的回归验证。
2. [x] P0b/P3 原生闭环。用独立 XDG/DB/工作目录、桌面内置 CLI、本机模型替身，验证首次发现/再附着、首条 plan、queue/steer/停止、失败后继续、重复与恢复。先验证协议，再依据实际结果修正实现。
3. [x] P4 核心。项目作用域模型、variant、Agent 目录及选择随消息透传，权限、问答和 typedForm，保持旧端写门禁。
4. [x] P6 Windows 核心。首次来源确认、创建、接管/撤销、发送/Steer/停止、目录与交互，验证 Windows 操作闭环及可用构建。
5. [x] P5 Android 与 P7 Web 核心已完成（13.73、13.74）。
6. [x] P4c 附件与跨端回显已完成（13.75）。
7. [x] P4d 命令与跨端适配（13.76）。
8. [x] P8 可隔离完成的联调、兼容性、性能、测试包、升级说明和停写演练见 13.77–13.90。稳定版的设备验收保留在第 11 节。

每个阶段先测试，再由独立子代理只读审阅，解决问题后记录证据并本地提交。继续保留付费模型、用户主力配置、真机与部署的授权边界。

### 13.68 P3 联调修正与回归（2026-12-24）

- Server 在创建前检查实例实时能力、消息 ID 和正文。用用户、Connector、实例和 clientMessageId 确定稳定 AA ID，重复创建只做原生核对，不重投或重新授予接管。校验失败不留 blocked 行。
- Connector 首次读取被淘汰会话时共用有界校准，8 个并发读者均可获取已确认状态。控制记录按实例增量写入 SQLite，保留未知投递与选择意图，旧 KV 按事务迁移，越过旧 4096 操作上限。CLI 版本串同时支持实际桌面版的 opencode v2.2.6 前缀。
- 隔离 pytest 的 OpenCode 组通过 Connector 2847 项，Windows 符号链接权限跳过 1 项，Server 339 项通过。两位独立审阅者分别复核存储恢复和跨层控制，阻断项均解决。两个子项目根目录 Ruff 检查及差异检查通过。
- Connector 全量 3946 通过、4 跳过、24 失败。在干净 14d2de04 上单独复跑这 24 项，有 23 项同样失败，涉及 Windows 可执行文件、权限、换行和编码等。另一项实例状态测试遇到 WinError 10013，当前和基线单独复跑都通过。Server 全量回归另记。
- 2.2.6 隔离探针已读到原生服务和 Plan 状态。发现切换 Agent 后的原生 synthetic 提醒被计作用户待处理消息，下一步修正并以可重跑的真实 CLI 用例验收。用户日用服务和全局写门禁不变。

### 13.69 P0b/P3 原生控制验收（2026-12-24）

- 基于 `ba72ed7f`，用桌面自带 CLI **2.2.6**。在 connector 目录设置 `AA_TEST_OPENCODE_CLI` 为本机 CLI 绝对路径，运行 `python -m pytest tests -k opencode -q`。2853 通过，1 项仅因 Windows 符号链接权限跳过。未设置路径时真实 CLI 用例默认跳过。上阶段 Server 全量另有 1551 通过、16 跳过、1 失败和 15 个 setup 错误，后两组 16 项均为 WinError 1314 符号链接权限。
- 真实 CLI 只使用独立数据库、配置、工作目录、临时注册和回环端口，由本地模型替身返回流式响应和指定失败。服务选择、版本、注册、认证、Provider/Runtime、原生 REST 与事件都走真实链路。Windows 隐藏启动器的交接由测试持有的直接子进程替代以便安全清理。Server 的摄入回执也由用例模拟。
- 通过首次来源确认、首条 Plan 和模型 variant、重复创建只查、切换 Build、queue、运行中 Steer、interrupt、失败后继续、模拟丢失 prompt 回执后再次附着并查证无重复、原生用户消息 ID 与时间线同步。2.2.6 的 Agent 切换会生成 synthetic steer，已排除其对用户队列的阻塞。用户消息等待入历史或两次读取间完成投递时，不会提前放行控制或永久冻结。独立审阅指出的两种竞态已补确定性用例并复审通过。
- 若刚提交 Steer 就停止，原生可能保留尚未执行的用户消息。沿用 pending 事实，不自动恢复执行。P4 与客户端需提示并处理。未验证付费服务、独立 TUI、真实安装器或生产部署。P0b 其余目录、表单、附件与命令随对应阶段验收。

### 13.70 P4a 项目目录与选择（2026-12-24）

- P3 原生修正提交 `1e6b836b`。基于原生 2.2.6 实测，模型、Agent 和命令均用 `location[directory]` 指定项目。首访有连续 project/provider/model/agent 更新，合并后最多再查一次。每实例至多缓存 16 个项目目录结果、8 MiB 公开字段，30 秒过期，可显式刷新。会话用已绑定原生目录，校验返回作用域，客户端上下文回显原请求。只提取展示名称、稳定 ID、provider 和 variant，不透传 settings、密钥、权限和 Agent 请求模板。
- 只列可选主 Agent。provider、id、variant 一起形成 selection ID，variant 展开为独立型号选项。首条 Plan 以及已有会话内联选择、独立 PATCH 均已接线。实际写入受本地开关、客户端标识、会话接管和运行状态约束。独立 PATCH 回读原生状态才确认。其他运行时保留既有选择入口。
- Connector OpenCode 组含隔离原生 CLI 2856 通过、1 项符号链接权限跳过，Server OpenCode 组 352 通过。跨项目并发、缓存失效、选择确认失败、Codex 旧路径有回归覆盖。独立审阅者已通过真实 RPC 与 Server 方法配合模拟原生服务验证命名实例、切换、PATCH、普通发送和 Codex/Claude 兼容。两个子项目 Ruff 通过。

### 13.71 P4b 权限与问答（2026-12-24）

- 目录选择提交 `9509fbdb`。OpenCode 在本地写门禁、接管与可信绑定都有效时投影权限和 typedForm 卡，旧端写请求仍由 Server 拒绝。权限逐项展示资源，只提供一次允许和拒绝。原生永久规则由用户在 OpenCode 中配置。外部 URL、未知类型、涉及隐藏字段的条件和无安全默认值的隐藏必填项回原生处理。global 不绑定 AA 会话。当前固定协议没有独立的表单取消接口，不伪造取消。
- Server 检查当前卡片、类型与回执，Connector 每次重新读取原生待处理请求，仅允许当前卡的操作。隐藏必填默认值只在 Connector 补入，选填隐藏值省略。卡片显示范围变更后旧卡失效。通过原生请求 ID 和类型去重，超时后换卡、重连也不会重复提交。
- 真实 2.2.6 验证单选、多选、重复作答、拒绝读取临时文件、拒绝后继续、隐藏字段、0 和 false。拒绝工具会导致原生 busy 比 idle 新，只有本地确认拒绝、执行时间和最后助手消息吻合、原生已中止且无 active/inbox/待审批时才恢复可发。保留原生时间戳。
- Connector OpenCode 组 2869 通过、1 项 Windows 符号链接权限跳过，Server 367 通过。独立审阅发现资源换行歧义、换卡绕过去重和跨会话拒绝证据问题，修正后真实 CLI 加交互专项 16 通过。两位审阅者分别复核通过，另有 Server 与实际 RuntimeRpcHandler 离线交叉验证。下一步按 13.67 做 Windows，附件和命令在 P4c/d 收口。

### 13.72 P6 Windows 核心适配与构建（2026-12-24）

- 设备页可核对来源并选择沿用或新导入。新建按 Connector、运行时和工作目录隔离原生 Agent、模型与 variant。已有会话按 session 加载，选择经过原生 PATCH 确认后再允许发送。读写权限随接管、前台和运行状态刷新，仅受信任的认证请求声明客户端支持。Connector 默认关闭写入，须在启动相应 Connector 前设置 `AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES=1`。
- 提供权限单次允许、拒绝、typedForm 输入、条件清理与原生降级。审阅发现并修正成功结果无 ok 字段误报、同状态原生进程及队列更新被忽略、旧能力误当作可用、自定义答案前缀截断。Server 与 Windows 只为 OpenCode 增加 processActive、inboxCount、blockingPending 比较。同时处理斜杠开头的多段文件路径。两位独立审阅者复测通过。
- Windows renderer 587/587、主进程与打包 167/167、Server OpenCode 370/370，通过 tsc、协议生成检查、隔离 Next 静态构建与 NSIS x64 构建。已检查安装资源中的 Connector、uv、OpenCode 2.2.6、许可文件、ASAR 入口和特性头。原工作区 Markdown 路径改动未纳入提交或安装包。
- 阶段产物 `desktop-workbench/release/Agents Anywhere OpenCode P6 x64 2.0.0.exe`，398438125 字节，SHA-256 `b8de9b7dfeb18efe8094780af8734d07cc57b71d4bd96e20648356d3bc9334d7`。无签名，未在用户环境安装、覆盖升级或接入现有账号。长历史输入、真机多端及附件/命令后的最终包留待后续验收。

### 13.73 P5 Android 核心适配（2026-12-24）

- 设备页支持发现、配置、启动及核对来源。新建按 Connector、实例和目录选 Agent、模型与 variant。首发前保存选择与消息 ID，避免超时、旋转后带着新选择重投同一 ID。既有会话以 PATCH 确认结果为准，迟到回包不覆盖较新的会话状态。仅认证请求声明 OpenCode 客户端能力。
- 运行中追加、停止、权限与问答根据当前会话的实时能力开放。状态、接管、重连及回前台时重新获取状态、能力和卡片。最多尝试三次，失败可手动刷新。条件隐藏移除旧值，0、false、精确整数、自定义选项、可选项与总字节数均有校验。多段 Unix 路径正常发送，首条或带附件的斜杠命令明确拦截。附件和原生命令按 P4c/d 继续。
- 复审修复未创建会话的未知命令误投、首发时编辑导致的身份丢失、旧选择覆盖、能力或卡片超时无重试入口、整数静默取整。两位独立审阅者均已通过。项目全部 JVM 测试 187 项通过，含本机回环模拟的请求头、目录、Steer、选择、作答，另含旧登录和 Composer 回归。
- 本机没有 Android SDK。使用 D 盘隔离的 Gradle 8.10.2 解析项目依赖、AAPT2 8.7.3 编译链接资源和生成 R，按项目配置生成本地调试 BuildConfig。以 Robolectric Android 15 框架包、Kotlin 与 Compose 编译器 2.2.0、JDK 17 完成全部 176 个 Kotlin 和 5 个 Java 主源文件及单测编译。框架包的 android.annotation 空值差异按警告报告。尚未完成 SDK 36 assembleDebug、APK 安装、真机前后台或多端联调。

### 13.74 P7 Web 与桌面交互一致性（2026-12-24）

- 完成 Web 设备配置、来源确认、项目目录、Agent 和模型选择、权限与 typedForm、追加和停止，保留 Web 自己的认证、刷新与下载路径。同步修正 Windows 与 Web 在重连、旧请求迟到、无权限、整数精度和空多选方面的问题。首发网络失败时在同页保留草稿、选择和原请求 ID，未修改重试可以安全复用。离开页面或整页刷新后不保留首发 ID。
- 隔离 Chromium 与本机 HTTP/WS 模拟服务验证双标签、刷新、选择 Plan 与 coder-high、单次 Steer、0 和 false 作答、失败后继续、连续三次能力读取失败后手动恢复。另测首条未知命令阻止、多段 Unix 路径作为正文发送、模拟网络中断后同草稿重试，两次请求正文与 ID 一致。
- Web Node 24.22.3 测试 627/627，Windows renderer Node 22.21.1 测试 591/591。两端类型检查、Web 协议校验和 Next.js 16.4.0 隔离生产构建 9 个页面通过。两位独立审阅者确认修复。Node 22 下两个 Web 旧页面加载器测试在干净的 1c8a933b 上也失败。Next 构建首次提示当前版本有安全更新并退出，复跑通过，未变更依赖。现有 P6 安装包不包含本节修复。

### 13.75 P4c 附件传递、回显与消息身份（2026-12-24）

- OpenCode 允许 PNG、JPEG、UTF-8 纯文本，支持首发、普通发送、运行中追加和仅附件。每条总量上限 1 MiB，沿用各端原文件数量上限。首发无效附件在创建平台会话前拒绝。已有会话按用户与会话归属整批预检上传，发送只读元数据。Connector 经授权通道限量读取、核对大小与 SHA-256、拒绝重定向，在内存中组装 inline data URI，不生成临时附件文件。图片仅核对类型和文件签名，实际可用性还取决于模型是否接受图像。
- 控制日志仅记录会话范围内的文件 ID 和摘要。首发超时重查不再存储和下载附件，元数据或内容变化会冲突。时间线将原生 inline 内容与已绑定摘要对照，匹配后回显已授权文件，外部文件仍回原生查看。大图历史页按当前游标缩小，下一页恢复原上限。独立复审核对了 Android MIME 参数、实际读取后重验总量和必填空多选，确认修复。
- 独立审阅还发现时间线组装时丢失 clientMessageId。现仅从同来源、同会话控制日志恢复用户消息 ID，最终批次重新校验，首发、普通发送、Steer 都能认领待发送项。已用 SQLite、PartLedger、最终 Host 通知核对，覆盖篡改及漏字段。两位审阅者复核通过。
- 隔离 2.2.6 和本机模拟模型验证中英文与空格文件名、纯附件首发、JPEG/PNG 图像输入、文本内容、追加和重连不重发。Connector OpenCode 组 2895 通过、1 项 Windows 符号链接权限跳过。Server 387 通过，另跑附件、会话和旧命令交叉回归 134 通过。Android 资源与全源码编译、189 项 JVM 测试通过。Web 628/628、Windows renderer 592/592 和两端类型检查通过。未接入生产账号或外部模型。

### 13.76 P4d 原生命令与三端恢复（2026-12-24）

- 仅在已接管的空闲或失败会话开放命令。原生 `/compact` 走压缩 API，动态项目命令走原生 `/command`。Connector 按会话 cwd 查询并再次核对目录。只启用能从当前配置唯一验证的单行纯文本模板，最多一个 `$ARGUMENTS`。命令名和可用性可见，模板、凭据、配置文档不进入 AA 目录或日志。内建副作用、含 shell/文件/模型覆盖、未知或无法验证的命令请回原生客户端处理。首发、附带文件、运行中以及用普通消息代发命令都会被拒绝。多段 Unix 路径仍作为普通文字。
- 同一会话、来源和 clientCommandId 的投递由 Connector 操作日志去重，已受理才清草稿。压缩须匹配原生 ID，项目命令的 204 回执还要核对新增用户消息、展开文字和活动状态。超时、结果不明或中途退出不自动重发。原草稿重试复用请求 ID，若仍未知请先在原生会话核对，有外部活动时需重新确认接管。明确拒绝清除旧 ID、保留文字，用户可手动再试。切会话或继续编辑不会被迟到回执清除。
- 独立初审指出归档后原生仍空闲、RPC 超时、命令 ID 跨刷新丢失、拒绝后无法再试与目录加载失败问题。Server 增加 409/504，三端区分拒绝与未知，核验 accepted，目录可重载。两位审阅者复核通过。Codex 不传新参数。
- 隔离 OpenCode 2.2.6 与回环模型验证 `/aa-summary`、`/compact`、重连不重发和压缩后继续。Connector OpenCode 组 2921 通过、1 项 Windows 符号链接权限跳过，Connector 改动 Ruff 通过。Server 400 通过，sessions.py 排除 B008 后的 4 条存量 Ruff 诊断在 HEAD 对照复现。Android 资源和全源码编译、190 项 JVM 测试通过。Web 636、Windows renderer 600 及两端类型检查通过，Web 协议检查及生产构建通过。Next.js 16.4.0 首次构建提示安全更新，未改依赖。隔离 Chromium 模拟后端验证目录重试、超时与未确认回执后刷新各一次共用同一 ID、明确拒绝后手动重发、中文空格文件名仅附件发送。

### 13.77 P8 联合回放发现与修正顺序（2026-12-24）

- 本机 D 盘隔离回放以真实 CodexRuntime、OpenCodeRuntime、同步调度器、严格 ACK/普通 HTTP 队列和本地文件存储为被测对象，SDK、原生事件与 HTTP 对端使用合成数据。仅 Codex 的短基线后加入 200 个会话、10 个活跃会话、250 条分页历史和单项 160 KiB 工具结果。首次库存与轻量状态约 7.28 秒，完整历史排队超过 90 秒。单独关闭定时补偿的诊断仍会反复读取，不能通过延长定时器解决。
- P8a 先修复历史明确降级后仍重复排队且状态和审批被阻塞的问题。历史有缺口时不签发完整证明、不用作删除依据，独立校验原生状态和当前待处理项，恢复状态查询。缩减大历史重复投递和全量存储开销，保留源身份、重连、迟到回执和失败保护。验证后独立审阅和提交。
- P8b 在修正版上用默认周期跑 2 小时、100 次断线、10 次运行时启停与 10 分钟静置，另跑跨端共享样本、隔离原生闭环、Codex 兼容及 Web/Windows 输入测试。P8c 再核验构建成品、升级回滚和剩余外部验证条件。

### 13.78 P8a 历史降级和状态同步（2026-12-24）

- 部分内容已接收或分页缩到单条仍超过 HTTP 限制时，仅保留再次核对通过的状态和待处理项。状态中标记 `history_partial` 或 `history_oversized`，不签发完整历史证明，不据此隐藏缺失消息。新事件、重连、换票或淘汰会撤销这一临时结果。
- 同连接最多缓存 4096 个历史摘要。两遍原生读取仍执行，只有当前 SQLite 槽位、修订、数量、投影和完整 ACK 均一致且无投递中条目时才复用。活动预览、变更、删除恢复、显式重同步和断线均重新投递。KV 保持原 JSON 格式、fsync 和原子替换，减少重复复制和逐字写入。
- 已知会话的变化直接触发该会话校准，未知会话、全局、断线和定时补偿仍核对目录。4 个槽最多 3 个读历史，事件优先，每 8 次状态调度保留一次普通 FIFO。处理已完成但回调尚未执行的任务、换票时序、过期扫描与失败轮转。
- 回放脚本 `connector/tests/opencode_soak.py --scratch <独立目录>` 在 D 盘临时数据上交替模拟 10 个会话运行与失败，并核对重连后的 200 个状态。短测撞上目录补偿时 P95 曾达 5.27 秒，修正后 90 个状态样本到模拟 ingest 的 P95 为 654 毫秒，单次新握手到 200 个状态 6.59 秒。这里不代表真实局域网、UI 或两小时结果。
- OpenCode 组阶段回归 2944 通过、1 项 Windows 符号链接权限跳过。后续联合回归和两位只读审阅指出后到状态被阻塞、回收前换票、失败优先级不轮转及测量口径问题，已修复，最新 4 模块 227 通过，Ruff 检查与格式通过，独立复审通过。全 Connector 还发现旧端协议要求公开方法不限定关键字参数及 Windows 相关失败，P8b 单独对照基线处理。

### 13.79 P8b 跨端契约与原生链路（2026-12-24）

- 用两个项目锁定的解释器、隔离的 XDG 与数据库启动真实 Uvicorn、Connector、HTTP/WS 和 OpenCode 2.2.6。回环模型无外部调用。三次独立登录同一用户，验证旧端缺特性 409 与零写、来源确认、项目选择、首条重试、运行中跨登录 Steer 及重复提交、三份一致的原生消息 ID 和 clientMessageId、纯附件中文名及下载、拒绝读文件、问答、命令去重、停止、撤销后原生 CLI 续聊、再接管及 Build 切 Plan。另用隔离真 TUI 向同一会话发送，再由 AA 继续，并在 TUI 仅允许一次 AA 请求的文件读取，原生待处理清空。没有验证独立服务的实时控制。
- 复现时在空白环境指定 AA_TEST_OPENCODE_CLI 和 OPENCODE_CONNECTOR_TEST_PYTHON 两个绝对路径，使用 Server 虚拟环境执行 `python -m pytest tests/test_opencode_native_bridge.py tests/test_opencode_peer_process.py -q`。默认 SQLite 与本机进程内协调。切勿给 pytest 使用日用数据库，Server 测试会清空表。分布式模式只使用新建的一次性 PostgreSQL（AGENT_SERVER_DB_URL）和 127.0.0.1 上的专属 Redis（AA_TEST_OPENCODE_REDIS_URL），显式校验 distributed。PostgreSQL 16.16、Redis 8.12.2 的单 Server 桥接通过，Redis 统计 14585 条命令，结束后两服务关闭。独立 PostgreSQL 生命周期脚本 35 通过。未验证多 Server 故障切换。
- 修正命令入口参数声明以保持既有协议的调用约定。选择成功样本补足原生 ID，缺失或错误 ID 必须拒绝。新增三端共用的 `contracts/opencode/aa-client-cases.json`，覆盖同名模型、variant、目录和实例错配、路径和命令、创建回执与 typedForm 的 0、false、空数组及条件省略。按 Runtime Control 清单固定 schema 文件 LF，未变更任何 schema 或摘要，校验 9 个 schema、11 个有效和 14 个无效样本。审阅后补充异常进程树回收、实际执行 Android 输入分类、真实切换 Agent 及重复 Steer，故障与超时测试通过，两位审阅者复核通过。
- `python -m pytest tests -k opencode` 含真实 CLI，Connector 2950 通过、1 项 Windows 符号链接权限跳过，Server 406 通过。最终桥接、进程和目录控制相关 4 个模块 163 通过。全量 Connector 4051 通过、4 跳过、22 失败，22 项在 94a86b2e 对照均可复现（主要为 Windows 下的 POSIX 权限、脚本、二进制查找与路径）。全量 Server 在新增进程回收测试前 1613 通过、17 跳过、1 失败和 15 个 setup 错误，16 项在相同基线复现 Windows 符号链接权限 1314。未修改系统权限。Web 638、Windows renderer 602、Android 全源码编译及 JVM 192 通过，双端类型检查通过。上述三个账号令牌的 HTTP 测试不能替代三端实机验证。
- 下一步继续两小时联合回放、前台和后台 UI 及成品检查。尚未授权主力服务、付费模型、真机或安装升级。

### 13.80 P8b 联调新增的修正项（2026-12-24）

- 用同一隔离服务和 2.2.6 回环模型分别跑两个真实 Web 登录，以及 Web 与干净的 Windows 静态 renderer。真实 HTTP 和 WS 已通过 Steer、回复一次、审批、问答、停止和继续。随后接入已编译的 Android ApiClient、SessionsApi 和表单求值，Android 可读两端消息、回复权限和表单、发送中文、追加与停止。原生端接手后两次在 Android 再读快照时遇到 SocketException，复用已断开的 HTTP 连接会中断这次读取。先只对该只读快照的瞬态断开增加一次恢复，不重发任何写操作，验证上限、HTTP 错误、超时和原链路。
- 100 项模拟历史含 192 KiB 单行用户 JSON、160 KiB 工具输出，输入 120 个中英文字符，期间 4 次状态变化。浏览器内从 input 到第二次 requestAnimationFrame，Web P95 87 毫秒，Windows renderer 101.7 毫秒，两侧均各有 120 个长任务。后续隔离草稿和历史列表重渲染，复测无丢字、滚动、交互、预览与后台状态。

### 13.81 P8b Android 快照读取恢复（2026-12-24）

- 只有会话快照 GET 显式开启一次断线补读。仅对响应头返回前遇到的连接中止或 EOF 生效，沿用同一请求，不重走已完成的路径探测。认证刷新前后共用一次额度。重发前校验原服务器、登录代次和撤销状态，退出登录或切换账号时停止。已收到 HTTP 响应头、连接或读取超时、TLS 错误、其他 GET、发送、Steer 和其他写操作保持原处理。
- 初审发现重发前的登录校验和响应体中断边界，已修正并通过复审。独立回环测试覆盖断线恢复、连续断线、401 前后断线、503 响应体中断、退出或以相同令牌更换登录代次、写入不重放。资源与全源码编译、JVM 199 项通过，仍是 13.73 的隔离构建环境。
- 用同一服务接入真实 Web 与导出的 Windows renderer 页面，以及 JVM 中的 Android ApiClient、SessionsApi 与表单逻辑。真实 HTTP/WS、Connector、CLI 2.2.6 与本地模型替身处理 Web 发送、Windows 追加、Android 拒绝权限及回答、Android 中文发送及追加、Android 停止、Windows 继续、解除接管、CLI 发言和重新接管。原生与 Android 快照的 11 条用户消息 ID 和内容一致，页面均只显示一次。Android 项目命令再次提交相同 ID 时原生写入次数不变。尚未验证 Android 界面、锁屏和安装版 Electron。

### 13.82 P8b Windows 和 Web 输入性能（2026-12-24）

- 草稿变化时复用已渲染的时间线。新消息、临时预览、切换会话、更新令牌、展开工具、评审、接管和审批卡操作仍按当前数据生成视图。回调同时依赖会话、权限、令牌和待处理状态。新增 React 测试执行实际缓存和交互回调声明，覆盖草稿、预览更新、审批状态、令牌与会话切换。
- 与 13.80 同口径，生产构建、本机无头 Chromium、默认折叠工具、页面含长 JSON，在同一会话连续插入 120 个中英字符，4 次状态变化。输入到第二帧 P95 从 Web 87 降至 33.1 毫秒，Windows renderer 从 101.7 降至 31.3 毫秒。每端 120 个超过 50 毫秒的主线程任务降至 0，最终文字完整。双帧包含浏览器帧间隔，不能等同物理键盘或中文输入法实测。
- Web 639、当前 Windows renderer 工作树 603 项通过，两端类型、协议校验和生产构建通过。Web Next 16.4.0 首次构建提示依赖安全更新，复跑通过，未改依赖。隔离真实会话链路重测见 13.81，独立审阅通过。最终安装包使用 Git 导出源码，工作树中额外的文件路径测试和改动不随包发布。

### 13.83 P8b 连续会话的延迟复现和修正计划（2026-12-24）

- 以同一隔离服务连接 Windows 静态 renderer 和 Web，在一个会话连续发送，另一端停留在其他会话观察侧栏。首轮 24 次发送后期，状态本身已经更新，能力查询却多次达到 4 秒等待上限。加测 8 轮时，第 8 轮完成后原会话的 27 条历史、另一会话的 3 条历史均重新投递，已接收历史复用数为 0，事件到选择控件可用约 2.25 秒。
- 原生 2.2.6 每轮向相同的 data.sessionID 发出 session.step.streamed、session.usage.updated 和 session.execution.succeeded，三者此前均触发全局重置。先以真实事件和跨会话隔离测试限定失效范围。未知事件、标识损坏、重新连接、主动重同步保持原保护，不放宽状态快照或写入门禁。复核延迟、重复投递数、控制动作及联合回放。

### 13.84 P8b 会话级事件和再次测量（2026-12-24）

- 原生 2.2.6 两个新会话首次执行时还分别观测到 `session.instructions.updated`，其 data.sessionID 与对应会话相同。与 13.83 的三类事件一并按明确的目标会话失效。仍撤销该会话的原读凭据、快照和进行中的目录扫描。缺失或无效 ID、未识别事件和断线仍会全局失效，主动重同步仍重放完整历史。没有更改写入条件或延长超时。
- 旧版 5 个新用例均失败。修改后订阅、读同步、重连、历史、流式和真实 CLI 共 244 项通过，Ruff 静态与格式检查通过。两位独立审阅通过。
- 本机隔离环境中，Connector 收到 2.2.6 的 execution.started 或 execution.succeeded 作为起点。分别用 Windows renderer 或 Web 打开目标会话，另一端留在别的会话，连续发送 24 次。每组 48 次切换，以下均为 P95 毫秒。在 Windows 当前页组，至严格 Server ACK 为 113，当前页停止按钮出现或消失后的下一帧 515，Web 侧栏 144，结束到 Agent 与模型按钮恢复可用 441。Web 当前页组分别为 111、501、141（Windows 侧栏）、426。两组第 24 轮结束时都是 75 条消息中复用 73 条、只投递新增的 2 条，另一会话全程重投 0 条。
- 本项使用真实 HTTP/WS、无头浏览器、生产构建页面与回环模型。窗口指标基于 DOM 转换后的 requestAnimationFrame，另一端页面仍可调度。没有模拟局域网丢包、系统挂起、App 退后台、Android 渲染或付费模型。

### 13.85 P8c 首次无服务启动的成品检查（2026-12-24）

- d6f7ec63 的 Connector OpenCode 组 2955 通过，1 项因创建符号链接需 Windows 权限跳过。隔离 PostgreSQL 与 Redis 桥接及 13.81 的三端控制流程复测通过。另有两次隔离 UI 测量在 runtime.start 约 5 秒后返回 RuntimeError，复跑成功，单独连续 28 次版本探测耗时 170 至 205 毫秒，尚无确证属于版本探测问题。
- 干净导出、类型和生产构建、NSIS 生成成功。检查未安装的 win-unpacked 时发现，真实 Windows 隐藏启动器退出码为 0 但服务始终不注册。沙箱内外均复现。相同 CLI 直接启动成功。13.79 的集成为便于可靠回收进程，替换了最后一步启动器，没覆盖这一差异。
- 先修正 Windows 启动参数，验证真实的短期启动进程、服务注册、同源复用、版本选择、退出回收与故障保护，修复通过审阅后再从新提交构建。当前未验证版本不作为交付物。

### 13.86 P8c Windows 隐藏启动修正（2026-12-24）

- Windows 会在指定 DETACHED_PROCESS 时忽略 CREATE_NO_WINDOW。原组合下，PowerShell 退出码为 0 但没有执行短期替身程序，相同安装包 CLI 也没有写出服务注册。只去掉冲突项后，原进程组与隐藏启动方式保留。相同隔离条件下，配置项、PATH、桌面 CLI 与随包 CLI 的优先级、并发两个启动请求只注册一个服务、移除 CLI 配置后重新附着同 PID 连续三次通过。再用已修改的源码和随包 CLI 实测通过。
- 两个注册和启动回归用例在修复前失败，修复后启动器、选择、发现、Provider、随包资源和真实 CLI 共 253 项通过、1 项 Windows 符号链接权限跳过，Ruff 和两位独立审阅通过。测试实际执行包含中文、空格、单引号及特殊字符路径的临时程序。该轮候选包从本提交导出，最终包见 13.89。尚未在用户桌面实际安装、观察闪窗或关闭日用应用。

### 13.87 P8c Windows 实例首次启动的端口冲突（2026-12-24）

- 464704b4 成品的服务优先复用、CLI 选择、真实隐藏启动、父进程退出后再连接、三端隔离联调通过。两次早期启动失败原日志只留错误类型，未能确认原因。另做 24 次真实 API 首次接入均成功。基线 94a86b2e 的 Codex 恢复测试偶现另一个具体错误，实例迁移锁遇到 WinError 10013，5 秒后报本机记录忙。与用户另一台 Windows 的同一迁移锁报错一致。
- 隔离重现。仅在临时 OpenCode 实例迁移对应的回环端口上持有测试套接字，原实现两次在运行时创建前报 WinError 10048，分别等待 5.02 秒和 5.00 秒。该路径对端口占用及拒绝访问均按锁竞争处理，在受限端口上持续无法启动。不能据此倒推 13.85 的两次失败一定同因。
- 只更改 Windows 上仅由 Python 使用的实例目录迁移锁，改用按规范化路径命名的系统互斥量。跨进程互斥、超时、异常退出回收、原子发布和已有目录不覆盖都要验证。不改 Python 与 Electron 共同使用的机器记录锁、不改变非 Windows 行为、不调整系统端口。验证后复审和重建最终包。

### 13.88 P8c 实例迁移锁修正和回归（2026-12-24）

- Windows 按规范化路径的 UTF-8 编码构造跨进程命名互斥量，等待上限 5 秒。占有者异常退出后由等待者重新检查目录。遇到更早版本抢先发布时不覆盖已有状态，仅清理本次副本，下一次使用已发布的版本。没有修改其他系统的锁或 Python 和 Electron 共用的机器记录锁。
- 保持 13.87 中旧迁移端口被测试程序占用，改后两次均能启动并回收。迁移和相关功能组 81 项通过，Ruff 通过。补测中文、大小写及旧编码路径互斥、旧版抢先发布。两位子代理复审通过。修复后再用独立 PostgreSQL 16、Redis 8.12.2 和 2.2.6 CLI 重跑真实桥接通过，临时数据库已关闭。
- Windows 本机全量 Connector 4066 通过、4 跳过、23 失败。22 项也见于 94a86b2e，涉及系统路径、可执行文件、权限等既有差异。剩余 1 项在未改的机器记录锁上遇到 WinError 10013。单独重跑时同一错误也曾落在另外两项测试上。三例换临时目录与 10 个迁移回归用例一同通过，不能据此视为共用锁问题已解决。没有修改系统保留端口或放宽共用锁。

### 13.89 P8c 最终测试包、跨进程控制及回退演练（2026-12-24）

- 迁移锁修复 `ebbc614a` 和[升级说明](upgrading.md#给现有部署启用-opencode) `651e7c93` 已提交。最终包从 `651e7c93` 的 Git 归档生成。与 `464704b4` 对比，desktop-workbench、logo、contracts 无变化，沿用其干净导出的主进程和页面构建。Windows renderer 601、主进程及打包测试 167、Web 639 和 Android JVM 199 项通过。Windows 构建使用 Node 22.21.1，在隔离的 desktop-workbench 中执行 `node scripts/dist-desktop.mjs win --x64 --skip-build`，未提交安装器。
- Windows x64 NSIS 测试包为 `D:\Agents-Anywhere\desktop-workbench\release\Agents Anywhere OpenCode P8 x64 2.0.0.exe`，398469848 字节，SHA256 `89FE27D8C2E3B4C3ABCDEC9C2B151AC39F42552DB2550DDA8EA2B083E960BF04`。已替换本轮同名初版并复核目标文件哈希。未签名，未安装，不包含工作树中的独立 Markdown 路径和文件面板修改。
- 用 7-Zip 读取安装器中的嵌入归档，提示归档末尾还有数据。解出 536 个文件，逐个与 win-unpacked 的 SHA256 一致。抽查范围内 604 个 Git 文件一致，267 个 Connector Python 模块含 48 个 OpenCode 模块和新增迁移锁，已核对随包 CLI 2.2.6 及许可证、uv 0.11.26、ASAR 主入口、特性头、启动环境和全部 383 个 renderer 导出文件。不等于 Windows 安装或签名校验。
- 用包内 Connector 源码、隔离测试解释器和随包 CLI 验证显式配置、PATH、桌面安装、随包候选以及已有服务复用。候选用隔离目录模拟。两个并发启动只注册一个服务。第一个 Python 宿主退出后，第二个没有可用 CLI 的宿主仍附着同一服务。结束测试时由专用 Windows Job 回收所有测试子进程。
- 两个 2.2.6 服务独立注册、共享隔离原生数据库。在另一进程的 TUI 发言，选定服务返回 active=false，另一服务为 true。AA 重读后显示 running、processActive=false，拒绝停止和追加，未向原生写入。原生结束后可重新接管，两个进程读出的三条用户消息一致。无法据共享数据库实时控制另一进程。
- 最终包解出的 ASAR 页面、Connector、隐藏启动器和 CLI 重新执行 13.81 的跨端流程。11 条用户消息一致，Android 重试命令无新增写入。另在隔离实例上移除写开关并重建运行时，历史可读，发送、接管和中断均拒绝，原生写入 0 次。重新启用后服务 PID 未变，原有创建请求核对到同一条消息，后续发送成功。没有执行生产降级。
- 本轮客户端联调用无头 Chromium 的 Windows 静态页面与 Web 生产构建，Android 使用 JVM 实际网络层和表单逻辑。限制浏览器 HTTP/WS 至本机，测试未观测到外部请求。OpenCode 连接只允许回环、禁用环境代理和重定向，核对了凭据脱敏与日志路径。隔离 Server 首次启动时会输出一次性测试凭据，本轮不分发原始日志。模型、原生插件与 MCP 的网络行为取决于用户配置，测试不涵盖用户日用环境。

### 13.90 P8d 两小时联合回放与验收边界（2026-12-24）

- 在 Connector 独立环境下，将 PYTHONPATH 指向 connector 根目录，使用 `python -B tests/opencode_soak.py --scratch <独立临时目录> --seconds 7200 --starts 10 --reconnects 10 --baseline 60 --cooldown 600`。正式运行从 `0459acee` 启动，固定事件集为 FIXTURE[2:7]。后续调整的 4 类原生事件未被此样本发出，真实隐藏启动器和实例目录迁移也不在回放路径中，三者另测见 13.84、13.86、13.88–13.89。
- 先单独回放 Codex 60 秒，再联合回放 7201.79 秒。200 个会话、10 个活跃会话，长历史含 250 条消息和 160 KiB 工具结果。10 次运行时启停，模拟 100 次断线。SDK、原生 REST/SSE 和摄入 HTTP 响应由本机替身提供，使用实际运行时、同步与摄入代码。延迟仅到模拟摄入端，客户端页面另见 13.84。
- OpenCode 状态 3640 次，P95 为 673.85 毫秒，最大 1386.71 毫秒。从每次 SSE 重新握手到收齐 200 个会话的新状态，P95 为 7.257 秒，最长 8.167 秒，不计断网和握手前退避。模拟重连的 100 次恢复均在 10 秒内。当前页和后台侧栏可见延迟以 13.84 为准，局域网指标仍待实测。Codex 增量 P95 为基线 47.32 毫秒、联合 83.32 毫秒，联合 22488 次中最大 763.53 毫秒。停止 P95 分别为 0.25 和 0.22 毫秒，联合 2811 次中最大 8.97 毫秒。模拟环境的调用延迟不代表真实模型速度。
- 100 次运行采样中，任务 6、持有的原生响应 1，事件、状态和全量待处理队列在采样时均为空。Codex 发送队列观测峰值 3。每次停止均验证旧连接关闭、池中无工作者及持有者。任务数在每次停止后为 4，全部关闭及静置 600 秒后为 1，句柄 170。临时目录文件总量从预热的 957699 字节到最终的 1006854 字节。
- 预热后到静置结束，私有内存从 80.05 到 90.55 MiB，增加 10.50 MiB。RSS 从 95.39 到 105.46 MiB，按原始字节计算增加 10.06 MiB。两项都低于本次 64 MiB 阈值。各次停止后的私有内存总体上升，回放程序本身也保留累计延迟样本。只测了一次完整静置，无法判定长期趋势，也不能解释日用环境中的高内存进程。
- 另用最终代码和 12 个模拟会话（2 个活跃），单独回放 OpenCode 共 20 轮启停和 20 次断线。每轮停止后移除测试夹具持有的引用并执行垃圾回收。用弱引用检查该轮的原生客户端、读同步对象、重连后的最后一个事件流和校准池。80 个被跟踪对象均已释放。未同时运行 Codex，该结果只覆盖这四类对象。
- 最后一轮 Connector OpenCode 专项 2956 通过、1 项 Windows 链接权限跳过，Server OpenCode 406、兼容组 230 通过。Connector Codex 相关组 576 通过、1 跳过、7 失败，失败项也在基线重现。全量回归遗留问题见 13.79 和 13.88。Android 缺 SDK 36 和已授权的测试机，未构建 APK。没有实测安装、覆盖升级、真实局域网、真实模型、日用插件或生产回滚。
- 两位独立审阅者已核对测试包记录、回放统计及适用范围。按复核意见区分模拟接收和界面可见的测量终点，保留设备与长期趋势验收项。

### 13.91 P8e 现有设备、长历史与子会话展示（2026-12-24）

- Android 只读取首批 100 条活跃会话时，较早的项目可能不会出现在首页。Web 已取完整元数据，但混合项目和会话未标出运行时。添加菜单取决于所选设备是否上报 OpenCode，更新另一台机器或 Web 不会改变该设备的能力。
- 一次会话清单同步超过 30 秒后，会被下一次定时刷新反复打断。已打开的会话因此迟迟没有历史，接管后的实时状态也可能被积压的历史拖住。`9402e96f`、`f3b5b064` 保留进行中的清单，优先处理明确打开的会话，长会话先同步最近 20 条原生消息，为旧消息保留原有顺序，后台补齐。实时状态有独立的有界读取路径。真正的写操作仍需来源、客户端能力和接管校验。确认来源后默认读写见 `6055944d`。服务端真实摄入与订阅去重回归见 `94d94716`。
- `86aa0aa1`、`248a4392`、`d9874cd5` 对齐 Android、Web 和桌面的来源标识、设备提示及添加流程。Android 改取完整会话元数据，旧服务器回退到游标分页。历史回填时若仅通知快照未就绪，普通操作仍需匹配会话与实例、活动和状态已校准、无待处理交互及有效操作权限。不会据此启用审批。设备升级步骤见[升级说明](upgrading.md#给现有部署启用-opencode)。
- 原生状态可先于审批卡片确认返回。`b967fb43` 让通知读取在连接和会话仍有效时最多等待 0.5 秒，复核发布凭据后才返回卡片。超时不会伪造空通知。`8c1795c7` 只在本次启动、同一注册路径的交接阶段对健康检查的 503 进行有时限的重试。2.4.1 的 14 次早期探测曾出现 8 次 503，修复后 14 次通过，认证失败不会触发重新启动。
- `5fc588d7` 修复子智能体在顶层重复展示。Connector 已发送 `metadata.nativeParentId`。服务端把合法的 OpenCode 导入子会话标记为 `connector_subagent`，在分页前过滤，并统一仪表盘推送、项目计数和批量归档范围。旧记录下次同步时重新分类。部分通知缺少有效身份时保留原分类。按 ID 读取、原始历史、接管及完整清单校准不变。未引入数据库迁移或子会话树。
- 验证使用本地隔离环境。Connector OpenCode 2990 项通过、1 项 Windows 符号链接权限跳过。Server OpenCode 409 项通过，项目、会话等相关回归 335 项通过、14 项跳过。Android release 单测 215 项、Web 654 项、桌面 renderer 624 项和主进程 133 项通过。2.2.6 与 2.4.1 均使用真实 CLI 和本地模拟模型，2.4.1 的两项跨端桥接连续三轮通过。两处 Connector 修复和服务端子会话分类均经独立审阅。
- 客户端构建基线为 `d9874cd5`。Android 发布包通过 v2/v3 验签和对齐检查。后续 Connector 与服务端修复不改变客户端产物。本轮未实测 Android 安装或真实模型调用。

### 13.92 P8f Web 和桌面端的 OpenCode 时间线折叠（2026-12-24）

- OpenCode 每个助手步骤都有稳定的根记录，重试成功后可用同一 ID 清除先前的失败。Web 和桌面端把已标为隐藏的空根显示成 `runtime: done`，导致连续推理和工具调用被分成多个折叠组。
- 两端在显示分组前跳过 OpenCode 的空系统占位，包括助手根、已移除的片段和整条消息。只接受 `system/done/system`、`kind=runtime`、空文本、有效的 v1 来源标记及严格的 `hidden=true`、`partial=false`。执行结果、真实错误、缺失提示和需要操作的工具仍可见。同步、分页和回放保留原记录，后续更高版本仍可以重新显示。
- 两端均先复现了空行和分组中断，再验证同一 ID 的失败、恢复、迟到旧事件及再次失败。测试也覆盖无效标记、其他运行时和待处理交互。Web 在 CI 同版 Node.js 22.23.2 下 659 项、桌面渲染端 628 项通过。两端类型检查、协议检查及独立审阅通过。此次调整不需要数据库迁移或 Connector 升级。

### 13.93 P8g 长会话优先同步最近一轮用户输入（2026-12-24）

- 较长的原生工具调用序列可能把用户指令挤出最近 20 条消息。旧历史从最早的记录开始回填，活跃事件又能中断本轮扫描，因此可能先看到工具记录，迟迟看不到触发它们的指令。
- Connector 优先查找最近的用户输入。使用原生倒序游标，额外查找最多 2 秒，整个优先窗口最多 240 个消息 ID。接续旧索引必须能确认与已知尾部重叠。先发布输入，再发最新记录，显示顺序仍采用原有位置。短会话直接复用已读的最后一页。
- 超过快速查找范围，或无法确认旧位置时，仍需等待首次正序扫描完成。扫描只记住最近输入所在页的游标及有限数量的 ID，确认位置后优先回填本轮。可选游标过期会回退到常规读取。历史完整性、缺失记录隐藏和回执仍按原完整扫描、事件和来源校验处理。无需数据库迁移。
- 先复现指令缺失，再验证长轮次、单页、旧索引、离线新增整轮、首尾重叠、游标失效和发布顺序。独立审阅补充的两个边界已修复并复审通过。OpenCode 专项 2981 项通过、6 项跳过，随后补充的两项完整顺序和游标回退测试均通过。

### 13.94 P8h 连续多轮输入与回填期间的新消息（2026-12-24）

- 新指令进入最近 20 条后，前一轮可能已经分配顺序位置却没收到服务端回执。Connector 先发最新输入，再从同一倒序窗口查找未确认的输入，最后发最近的助手步骤。额外原生读取共用 2 秒预算，最多检查 240 个 ID，额外优先补发至多 20 条输入。索引只用于安排顺序，不能代替当前连接的确认。
- 首次正序扫描按轮保留游标和最多 240 个 ID。核实顺序后，先补最新一轮，再连续补齐窗口内的前几轮，最后核对完整历史。未能验证位置的旧前缀仍需等首次布局完成。超长轮次保留输入和开头步骤，窗口以外的记录按原流程回填。部分结果不授权清理历史，也不表示整个会话已经同步完成。
- 其他原生进程可能写入共享会话却没有向当前服务发送事件。长回填过程中，Connector 每隔约 5 秒在消息处理间隙检查最后一个原生 ID。发现变化后重新读取该会话，沿用已有回执，不触发全局失败退避。探测失败不阻断正常读取。已打开且已知的会话收到事件时也可以在目录扫描期间优先刷新。5 秒是检查间隔，实际延迟还取决于读取和回执耗时。
- 用合成会话复现多轮输入、首遍中断、第二遍不可用、回填期间追加、探测失败及清单阻塞。独立复核通过。流式预览测试改为等待终止事件之后的新读取，同时保留版本递增、最终正文和预览清除检查。无需迁移数据库或修改原生会话。
- 最终 Windows OpenCode 专项 2991 项通过、6 项跳过。其中 5 项原生用例已另用随包 2.2.6 和本地模拟模型运行，均通过。另 1 项需 Windows 文件符号链接权限。Ruff 检查和格式检查通过。

### 13.95 P8i 长历史断线后的续传与完整回查（2026-12-24）

- 重连时会清空当前连接的确认缓存。逐条从头重放可能反复覆盖已送达的前缀，导致更早轮次之间仍有历史缺口。会话清单刷新较慢时，每次定时补偿允许一个已编入清单、用户曾打开的会话恢复同步。保留已有的交互优先级和并发上限，未打开的会话不读历史。
- 超过 240 条的会话在完成位置校验、优先发送最近输入后，按当前布局查找从未收到过根记录回执的位置。每次最多查询 100 个位置，按原生顺序重新读取消息并核对 ID。已确认的旧记录仍按完整扫描核对和重发。只有原始顺序、数量、摘要、逐条确认及投影完整性等校验全部满足后，才允许处理消失的消息。
- 新增的补发和长会话完整回查共用同一套分组逻辑。每组最多 16 条原生消息，按投影编码体积约 256 KiB 拆分。大消息单独处理，每个实际请求仍受严格摄入的字节数和通知数限制。每条消息保留独立的发布意图和回执，先校验整个响应再逐条匹配。中断、拒收或身份变化不会确认没有有效回执的记录。
- 在合成历史上复现中断后从头重放和长清单阻塞定时补偿。回归覆盖旧记录复核、跨 100 项的多通知消息、大消息拆批、部分拒收、错误回执、取消及过期读取。独立审阅和额外故障注入通过。无需修改自托管 API、协议或数据库。
- Windows OpenCode 专项 3001 项通过、6 项跳过。5 项原生用例使用随包 2.2.6 和本机模拟模型另跑通过。文件符号链接用例受 Windows 权限限制。Ruff 检查和格式检查通过。

### 13.96 P8j 项目模型优先显示、搜索和首次加载（2026-12-24）

- 在同一项目下，原生模型目录包含不同提供商的同名模型。变体逐项展开后，项目配置可能排在很后面。Connector 现在按目录读取原生 `/api/config`，将项目默认模型及其变体排在前面，随后是项目声明的其他模型。同一组内保留原生顺序。只有 `/api/model` 中已启用并可用的条目可以被选中，项目默认标记不改变现有会话选择。
- 配置读取有独立的 1.5 秒超时。仅在当前请求中使用模型标识来排序和判断是否需要重读，缓存和服务端响应均不包含配置文档、提供商设置或凭据。配置接口不可用时，仍可使用原生模型目录。完整的 `provider/model`、模型名和日期的组合简写、分词和变体搜索都在截取结果之前执行。写入仍使用原始的提供商、模型、变体三元组。
- 在隔离的 2.4.1 进程中复现了原生模型接口首次成功却返回空列表或只有内置模型的情况。项目模型尚未出现时，间隔 0.2 秒和 0.45 秒最多补读两次。同一配置版本只读取一次配置。仍未就绪时，等待中的并发请求共享这轮结果，不把它放进 30 秒缓存。
- 独立审阅和复核通过。Windows OpenCode 与目录测试 3021 项通过、6 项跳过，Ruff 检查通过。Linux 目录、控制、原生服务、提供商和客户端相关测试 230 项通过，包含隔离 CLI 和本地模拟模型。只读对照项目目录验证了同名模型、默认项及变体排序。无需修改服务端接口。

### 13.97 P8k Android 配置入口与同名模型（2026-12-24）

- 会话和待发送的首条消息共用左上角的模型配置入口，移除输入框上方重复的按钮。新建页将 OpenCode 配置放进原有配置卡。沿用接管、运行状态、发送和重试限制，切换设备、运行实例或项目时不沿用上个项目的选择。
- 使用 Android 现有底部面板展示模型和智能体。按提供商 ID 和模型 ID 分组，显示完整来源，区分项目默认与当前选择。多变体模型点开后再选默认项或具体变体，发送原始选择 ID。保留目录刷新、搜索、失败重试和只读提示。左上角图标添加读屏标签。
- 新增同名模型、跨提供商、变体单独命中、默认标记、无效值与目录作用域用例。独立审阅通过。Android Release 测试 219 项通过，旧路由检查及 APK 构建通过。隔离构建仅在编译 JVM 测试时将 JDK HTTP 服务类与已有的 JVM JSON 依赖置于 Android 桩之前，未加入发布包。构建报告 D8 元数据警告，未接入实体手机进行触控验证。
