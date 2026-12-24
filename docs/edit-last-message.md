# 编辑最后一条用户消息

2026-12-24，开发基线 239b34d3。范围为 Codex、OpenCode，Windows、Web 和 Android。保留文件修改，不处理 Claude Code、任意历史位置、Steer 单独撤回或多轮撤销。

## 行为与边界

- 最新普通用户消息提供编辑入口。正在执行时先请求停止对应回合，等待实际停止后才能重新发送。原文、可复用的附件回到输入框。取消恢复进入编辑前的草稿，原对话不变，已停止的运行不会自动恢复。
- 只有明确提交才执行回退和重发。服务端复用会话归属、接管、状态、能力与附件校验，单独的 RPC 阻止老 Connector 把编辑当普通追加。Connector 按最新原生记录核对目标，拒绝过期请求、额外用户输入、来源不明的附件与不支持的历史。失联不自动重放写操作。
- [Codex 0.180.0](https://developers.openai.com/codex/app-server/#revert-thread-history) 按最新 turn 回退，重新读取保留的时间线。仅适用于持久化、分页历史。回退成功和新一轮成功是两个不同结果，后者失败时保留修改内容，明确提示重新发送。
- [OpenCode 2.2.5 / 2.2.6](https://github.com/anomalyco/opencode/blob/v2.2.6/packages/protocol/src/groups/session.ts#L470-L500) 使用原生消息 ID、明确设置 `files: false`，遇到已有待确认回退则拒绝。沿用受控写入、投递确认、消息缺失同步，禁止把 HTTP 超时当作未执行。

## 使用方法

1. 更新自托管服务端和目标机器的 Connector，重启对应进程。Windows 客户端需要安装新版，Web 需要重新构建并发布，Android 需要更新 APK。无需新增环境变量或数据库迁移。
2. 在在线、已接管的 Codex 或 OpenCode 会话中，点最后一条普通用户消息旁边的铅笔。若本轮正在运行，先停止这一轮，等它停止后才允许重新发送。
3. 编辑框会回填原文和可复用附件。可点击附件移除它。选择“重新发送”替换原回合。Windows 和 Web 也可用 Ctrl+Enter 或 Cmd+Enter 提交。取消会保留原对话及原输入框的草稿，已停止的任务不会自动恢复。
4. 编辑期间若其他客户端发了新消息，原编辑不能覆盖它。若网络中断，先核对当前历史。Codex 已撤回而重发未确认时，先复制编辑框文字，确认消息没有送达再作为新消息发送。OpenCode 如果留有未确认的回退，请先在原生客户端检查处理。

## 实现与限制

- `POST /sessions/{session_id}/runtime/messages/edit-last` 接收 `action=stop` 或 `action=resend`，目标为平台时间线的 `targetItemId`。仅重发时发送 `content`、新的 `clientMessageId` 和可选的 `attachments[].fileId`。客户端按 `session.send_message.metadata.editLastMessage` 显示入口，服务端再次校验能力和权限。
- Codex 在同一会话内串行检查、回退、同步和重发。按原生 turn ID 调用 `thread/revert`，不回滚工作区。首轮重发也能同步空历史。若一轮包含追加的用户输入，无法安全拆分，会拒绝编辑。旧版、临时会话及不支持原生回退的历史无法使用。
- OpenCode 仅支持能从本 Connector 投递记录确认的普通输入。Connector 先校验原生会话归属、最后消息 ID、收件箱和已有回退，暂存后再次核对消息与回退位置。新消息提交后通过现有的同步机制隐藏旧消息。遇到外部写入、重复请求或连接中断时，编辑操作不会变成普通追加。
- 仅编辑最后一条普通消息。Claude Code、Steer 单独撤回、结构化问题回复、无法复用的原生附件和文件回滚不在范围内。原生回退和新请求之间仍可能断网，两个操作无法跨进程原子提交。

## 本地进度

| 模块 | 提交 | 验证结果 |
| --- | --- | --- |
| Connector | `5eeb3463` | Codex、RPC 与编辑回归 377 项通过。OpenCode 相关回归 2,963 项通过，1 项因 Windows 无符号链接创建权限跳过。另跑 OpenCode 原生用例 5 项通过 |
| 服务端 | `2f28082f` | 425 项相关测试和 2 项本地完整链路测试通过。最终整理后重跑编辑与完整链路 11 项通过 |
| Android | `83293394` | AAPT2 资源编译链接、Kotlin/Compose 和 Java 编译通过，JUnit 208 项通过。使用隔离的 Android 15 框架验证，未做 SDK 36 正式构建或手机实机测试 |
| Windows | `4675eca6` | 渲染端类型检查和 621 项测试通过 |
| Web | `f61cdb42` | 类型检查和 651 项测试通过，包含编辑框交互、过期目标、附件、取消、切换会话和重试 |

真实 CLI 测试使用 D 盘临时目录和本地模拟模型。Codex 0.180.0 验证首轮替换、运行中停止后重发、保留先前回合以及中文文件名附件。OpenCode 2.2.6 验证两个登录客户端的停止、编辑、同步、旧目标拒绝和附件复用，并核对磁盘文件不变。另外，把 Codex 首轮编辑生成的真实时间线数据交给本地服务端持久化，验证旧问答、空历史、新问答依次生效。没有读取日常会话、使用签名密钥、推送或部署。Ruff 与开发基线比较没有新增问题。

## Windows 本地安装包

- 代码基线为 `f61cdb42`，安装包为 `desktop-workbench/release/Agents Anywhere Edit Last Message x64 2.0.0.exe`，共 398,510,232 字节，未签名。
- SHA-256 为 `2349745130943b324d957815ad15587f78a7886eb9a3a5aff90e6f333121b8f5`。
- 从 Git 导出源代码，在独立目录完成主进程与渲染端编译、协议类型校验和 NSIS 构建。解包后 548 个文件与构建结果一致，核对了 276 个 Connector Python 模块、ASAR 内的编辑功能、OpenCode 2.2.6、uv 0.11.26 和安装包整体 CRC。未在日用环境执行安装。
- 在自托管环境使用时，先更新服务端再更新使用中的 Connector 和客户端。仅安装 Windows 包不会更新远程服务器或其他机器上的 Connector。
