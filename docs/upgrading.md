# 升级到 v2 主线

## 先区分三个版本

本次产品与客户端版本为 **2.0.0**。当前源码中的数据库 revision 为 **`v2_36`**，schema version 为 **`2.36`**。Connector 包仍有独立版本号。不要用这些数字互相推断兼容性。

`main` 现在承载 v2。本文所说的 **v1 / 旧主线** 指主线切换前的实现，源代码提交为 `6c47e419`，不再指当前 `main`。早期 [main-to-v2 文档](migrations/main-to-v2/README.md)保留作历史参考。

## 已经运行 v2 的部署

1. 记录当前镜像或提交、环境配置、客户端版本和数据库 revision。备份 PostgreSQL、文件存储及 Connector 配置；保留原镜像。
2. 在隔离环境演练迁移。所有旧 Server 和外部数据库写入进程都停止后，才执行生产迁移。
3. 使用准备部署的同一份源码或镜像执行迁移：

   ```bash
   cd server
   uv sync
   uv run python -m agent_server.infra.db.migrations current --verbose
   uv run python -m agent_server.infra.db.migrations upgrade
   uv run python -m agent_server.infra.db.migrations current --verbose
   ```

   以上命令使用该环境的 `AGENT_SERVER_DB_URL`。当前目标应为 `v2_36`。以后升级时，以待部署源码的 `CURRENT_SCHEMA_REVISION` 为准。
4. 启动同一版本的 Server/Web，检查 `/api/v2/health/ready`，再恢复入口流量和 Connector。验证账号登录、设备连接、会话恢复、消息、审批、文件和终端。
5. 使用 [2.0.0 下载入口](../README.md#下载与入口)升级客户端。当前安装包没有可用的应用内下载地址，需手动分发。

Compose 的 `migrate-next` 会在新 Server 前执行迁移，但不会停止另一个 Compose 项目、旧容器或外部写入者。部署者需要先停止旧写入进程。不要把代码分支切换当成数据库迁移。

## 给现有部署启用 OpenCode

已配置的 OpenCode 实例在确认来源后默认允许兼容客户端读写。原生导入的会话仍须手动接管。**如果原部署依赖旧版默认只读行为，请在升级前为 Connector 显式设置 `AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES=0`。**

升级前请备份 PostgreSQL、Redis、附件和 Connector 状态目录。从 `94a86b2e` 升级没有新增数据库迁移。若从更早版本升级，仍应按上文核对目标版本。已有 OpenCode 数据请按原生工具的方式备份，避免直接复制正在写入的数据库。

### 升级顺序

1. 先更新自托管 Server 和 Web。检查就绪接口及原有 Codex 会话，再升级实际运行 OpenCode 的那台机器上的 Connector。Web、Windows、Android 都要使用支持本次协议的版本。旧客户端发出的 OpenCode 写请求会被 Server 拒绝，不能通过手填请求头代替升级。
   在 Windows 上先完全退出旧 Connector，桌面内置版从托盘退出。新版本为初始化实例目录改用系统命名互斥量，不再占用临时 TCP 端口。新旧版同时首次创建同一个实例时，后创建的一方可能失败，退出旧版后再启动即可。已有目录不会被覆盖。桌面应用与 Connector 共用的机器记录锁仍使用原来的回环端口。
2. 在设备页添加一个 OpenCode 实例。每个 Connector 支持一个来源。使用与本机 OpenCode 相同的系统账户、配置目录与数据目录。默认 `connectionMode=discovery`、`startupMode=auto`，一般不需填 CLI 路径。先只读检查新旧会话是否来自预期的项目和数据库。
   添加列表来自当前设备上报的运行时类型。列表里没有 OpenCode 时，先检查设备在线状态并刷新发现结果。如果仍未上报，请更新并重启这台设备的 Connector。仅升级 Web 或手机无法替另一台设备安装运行时。已添加的实例可直接打开配置，不要为了刷新列表删除实例。
3. 第一次启动可能提示 `source_continuity_unverified`。回到设备页查看已经保存的实例，按提示核对来源。首次接入或确定换库时选“按新来源导入”，之前的绑定不再沿用。只有确认为同一份原生数据库且界面允许时才选“沿用原来源”。无法确认时保持停用，不要删除实例、状态目录或注册文件来绕过检查。
4. 用已升级的客户端在测试项目核对 Agent、模型、接管、追加、停止、审批和失败后继续，再用于日常会话。已启用 OpenCode 的用户可沿用原来的 `AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES=1`，也可移除它。

独立部署沿用原配置和启动参数。例如在仓库的 `connector` 目录中，已配置的 Linux Connector 可执行以下命令。服务管理器托管的实例应更新其进程环境后重启，避免重复启动。

```bash
uv run anywhere-cli start
```

Windows 内置 Connector 随桌面应用更新。完全退出托盘中的旧版本，安装新版后正常启动即可。只读设置由 Connector 进程读取，Windows 内置版继承桌面应用的进程环境。变量未设置或值为 `1` 时允许写入，显式设置为 `0`、空字符串或其他值时保持只读。更改后需要重启 Connector。

### 服务选择与限制

- 优先复用同机已注册且校验通过的服务。默认读取 `$XDG_STATE_HOME/opencode/service.json`，未设置时使用用户主目录下的 `.local/state/opencode/service.json`。文件可能包含凭据，请勿上传或粘贴。只希望连接已有服务时选 `startupMode=attach`。自定义注册文件缺失时不会改用默认目录启动。
- 缺少服务时，若显式设置 `executablePath`，自动模式只允许启动这个绝对路径下的 CLI，失败时不自动回退。留空时按系统 PATH、桌面版自带 CLI、AA 随包 CLI 的顺序选取通过版本检查的候选。若 PATH 和桌面版同时存在，两者中较旧的版本会被跳过。Windows 桌面版的常见位置是 `%LOCALAPPDATA%\Programs\ai.opencode.desktop\resources\opencode-cli.exe`。Windows x64 包内有 2.2.6 兜底，无需另外打开 TUI。独立 Connector 需在所在主机提供可用 CLI、本地服务或受支持的完整随包资源。不会自动联网安装或替换 OpenCode。
- 支持稳定版 `>=2.2.5 <3.0.0`，协议基线为 2.2.5，隔离实测版本包括 2.2.6 和 2.4.1。实际响应还需符合协议。自动启动时会检查本地及曾记录的更高版本，避免用旧 CLI 打开新数据库。已在运行的兼容服务仍优先复用。显式路径错误、本地版本无法验证、已有服务不兼容或认证失败时，先检查同机安装、版本和配置。
- 手动 `connectionMode=endpoint` 只连接同机回环地址，不启动服务。需要口令时将其保存在 Connector 本机环境变量中，`passwordEnv` 只填变量名。不要在 URL 或公开配置中写密码。跨机器时在目标主机部署 Connector，由自托管 Server 转发。模型、插件和 MCP 的网络访问由原生 OpenCode 配置决定。
- 从原生导入的会话默认只读。开启接管后，同一账号的各端共享接管状态。AA 新建会话自动接管。接管不会阻止 TUI 输入，实时同步和中断要求连接同一服务进程。检测到外部操作时先核对原生会话，按提示重新确认控制。中断可能影响原生客户端正在执行的任务，已排队的补充消息可能仍在原生队列中。
- 首页、项目计数和归档列表只展示 OpenCode 主会话。升级服务端后，原来显示在顶层的子智能体会话会随对应 Connector 的元数据同步移出列表。此操作保留原生会话、已有历史和接管记录，无需手动归档或删库。当前没有独立的子会话树。
- 会话列表读取元数据，打开长会话时优先同步近期消息，旧消息在后台补齐。首次打开时向上翻页可能暂时看不到全部历史。审批和问题卡片须收到服务端确认后才能操作。状态仍在校准时请稍后重试，不要在原生端和 AA 重复发送同一条指令。
- “Agent 与模型”按项目加载，选项包含当前可用的变体。运行中使用“追加到当前回合”，Android 提示“向当前回合追加指令”。权限卡提供一次允许和拒绝。外部链接、全局请求和无法表示的表单请在对应原生客户端处理。每条消息最多 10 个附件，合计最多 1 MiB，支持 UTF-8 纯文本、PNG 和 JPEG，各端和模型还可能有更低限制。
- 在已接管的空闲或失败会话中执行 `/compact` 和目录中确认可用的单行项目命令。首条消息、运行中和带附件时不执行命令。遇到投递结果未知，先在原生会话核实，不要复制到新草稿反复提交。未开放全部斜杠命令、Goal 或 @ 补全。

### 停用和回滚 OpenCode

先停止从各客户端提交新操作。核对运行中任务、待审批和队列，必要时在原生客户端处理。关闭接管或停用实例不会中断原生执行。如需保留只读同步，设置 `AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES=0` 并重启 Connector。如需完全停用，在设备页停用该实例。共享服务由原生客户端管理，不要随 Connector 一起强制结束。

保留整个 Connector 状态根目录（默认 `~/.agents-anywhere`，自定义 `statePath` 时查看其父目录）及其中按 Connector 与实例存放的 KV、SQLite、绑定和操作记录。保留原生配置与会话库。不要删除去重记录或用旧版本重新投递未确认的请求。如需回退 AA 组件，依次处理客户端、Connector 和 Server/Web，并按下文恢复匹配的备份。恢复后检查 Codex 登录、发送、停止和审批。

## 从 v1 SQLite 部署迁移

v2 Server 运行时使用 PostgreSQL。SQLite 仅作为旧数据导入源和隔离测试工具，不是 v2 的生产数据库选项。

1. 盘点旧版数据库、文件存储、账号、Connector 数据目录和 Runtime。旧版 ACP adapters 没有被重新引入当前 providers；依赖它们的机器应先确定迁移方案。
2. 停止 v1 写入，备份 SQLite、文件数据和部署配置。首次运行 v2 Connector 前备份 `~/.agent-server` 或自己的配置目录。
3. 先向独立、空的 PostgreSQL 目标演练导入：

   ```bash
   cd server
   uv sync
   uv run python -m agent_server.infra.db.migrations rehearse-v1 \
     --source-sqlite /backup/agent-server.sqlite3 \
     --target-url postgresql+asyncpg://agents:password@db/agents_rehearsal \
     --report migration-report.json
   ```

   工具只读打开源文件，升级它的副本，导入并核对行数和 SHA-256。保留报告；文件 payload 需要另外复制和验证。正式导入同样需要空目标，并在停止旧写入后的最终备份上执行。
4. 完成 v2 schema 升级、文件后端配置和 Redis 配置，再一起切换 Server、Web、Connector 与客户端。
5. 检查旧账号的邮箱登录迁移。[邮箱账号与昵称](migrations/main-to-v2/email-accounts.md)说明旧用户名登录停止支持的边界，不能假定数据库升级后所有账号无需处理即可登录。

旧版客户端不能仅通过补上 `/api/v2` 就获得兼容性：Session、Runtime 和实时恢复契约也发生了变化。

## Redis 与备份

当前 Compose 使用 Redis AOF、`appendfsync everysec`、持久化卷和 `noeviction`。Redis 中存在尚未刷入 PostgreSQL 的 Timeline 数据，因此不能再按早期文档把它当成可随意清空的临时协调层。Redis ACL 还需要允许 `INFO server`。

AOF 每秒同步仍存在最后未同步区间的数据丢失窗口。完整的 Timeline 刷写与 revision lease 语义见 [Server README](../server/README.md)；部署前结合实际数据量安排维护窗口。

## 回滚

保留旧应用、数据库和文件存储的配套备份。若新版已写入，直接换回旧二进制不等于安全回滚；默认采用停止流量并恢复旧环境的方式。不要让旧版 Server 连接迁移后的数据库，也不要让不同 schema 预期的写入者同时运行。恢复旧备份会失去切换后的新数据，需先明确如何保留这些数据。

## 升级验收

- 目标 revision 与待部署源码一致，readiness 成功。
- PostgreSQL、文件存储、Connector 配置的备份和恢复已经演练。
- 实际使用的 Runtime 能发现、启动、恢复会话，并报告可用能力。
- 登录、设备连接、消息和审批、文件与终端在所用客户端可用。
- 原有账号的邮箱绑定与登录流程确认可用。
- 部署记录保留提交、镜像、安装包和验证结果，不包含凭据。

这是运维验收清单；源码主线合并和安装包发布并不证明某个生产实例已经完成上述迁移。
