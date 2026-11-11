# OpenCode 2.2.5：源码级协议基线

这是上游协议的离线测试依据，不是 AA Runtime 协议的新版本，也不是实际服务兼容性声明。P0a 不安装/启动 OpenCode，不连接用户服务，不调用模型。

## 来源与文件

- 上游：anomalyco/opencode，tag v2.2.5，commit 9bbb8ce18c80f099e0e448775f59d965ead40a21。
- openapi-slice.json：21个原生路由的GET/POST操作，保留operationId、description、parameters、requestBody、2xx响应；122个被引用component schema递归闭包原样保留，不能把它当完整OpenAPI。
- sources.json：所读上游文件与Git blob；上游MIT许可见LICENSE.upstream。
- facts.json：源码能证明的事实与必须后续真实探针验证的行为，明确区分两者。
- connector/tests/fixtures/opencode/2.2.5/：人工合成的HTTP与原生事件fixture，非用户流量、非真实模型输出。隐藏默认值等演示数据也是合成值。
- connector/tests/opencode_fakes.py：注入式httpx transport；只接收opencode.invalid，不开监听端口、不启动子进程。能复现分页、逐字节UTF-8 SSE断开、受理结果未知；不是原生服务模拟实现。

## 已核对的接线事实

协议资料和fixture继续固定在2.2.5，便于复现，不代表运行时精确锁版本。2026-11-11用户确认的版本策略为：接受`>=2.2.5 <3.0.0`稳定版本，允许可选`v`前缀和SemVer构建后缀；不接受缺失、空白、预发布或其他major。保留服务返回的原始版本用于诊断、注册记录和连接世代校验。2.2.6及后续2.x无需逐patch改白名单，但仍须通过认证、响应结构与来源连续性检查；被接受不等于所有未来版本已实测，更不自动开启尚未实现/验收的写能力。注册声明与健康响应不一致仍拒绝；运行中换PID/版本需重新attach校准，不能拿兼容版本覆盖旧连接的身份。

| 项目 | 2.2.5事实 | AA后续实现约束 |
| --- | --- | --- |
| 服务发现 | service-probe.ts的fallback为XDG_STATE_HOME/opencode/service.json；未设置则用户目录/.local/state/opencode/service.json，Promise发现实现Windows也走此规则 | 按注册文件契约读取，不猜4096或Windows AppData路径；真实Windows安装仍需探针 |
| 认证/健康 | 注册password存在时，官方注册探测用Basic用户名opencode；/api/info返回version/pid，需与注册记录匹配 | 注册认证和手动Endpoint的可选自定义Basic认证分开；不把info的urls用于自动出网 |
| 生命周期 | discover只读；ensure会启动/替换，stop会发进程信号 | 已实现部分仍只attach；已确认后续增加复用优先的受控CLI启动，不直接调用会替换外部服务的ensure/stop，不删用户service.json；详见计划5.2与13.64 |
| 来源身份 | 注册id在server-process.ts中每次randomUUID；/api/info.paths仅有tmp，没有持久数据库UUID；数据库路径可受OPENCODE_DB影响 | 不把注册id/pid/端口/tmp当持久来源指纹，见下方来源连续性设计 |
| 模型/Agent | /api/model与/api/agent均支持location[directory]的deepObject查询；/api/provider不是模型目录 | 项目上下文独立缓存；Model.Info.id与modelID可能不同，不混用；Agent按primary/all、hidden事实筛选 |
| 分页 | session与message响应均为data+cursor{previous,next}，游标opaque | 不能按data.length或第一页判断全量；message带cursor时不再带order |
| 创建/投递 | 创建支持id、agent、model、location；prompt text必填，files输入使用uri，返回Session.Inbox.User | 新建第一条Agent在create时传入；admitted不等于running或completed |
| 附件 | PromptInput.FileAttachment是uri；存储/返回的Prompt.FileAttachment是data/mime/source | 不能混用输入与历史形状；MIME、data URI受理行为与文件大小上限由P0b验证 |
| 停止 | interrupt的resume是查询参数，返回interrupted布尔值 | 不把resume放JSON体；明确发送false；false响应不伪造停止成功 |
| 运行/终态 | execution.started的data只有sessionID，没有executionID；终态是execution.*，step.*仅单步 | 不编造原生executionID；AA turn关联见下方；状态依据原生stamp和执行事件，不用step.ended结束全会话 |
| 消息/部分身份 | user/assistant消息有msg_ ID；文本/思考part用assistantMessageID+ordinal，工具用assistantMessageID+id | 不假设每个part都有partID，不按文本去重 |
| 事件 | 原生封装id/type/created/data，durable附aggregateID/seq/version；server.connected例外不含created/durable | 不是Codex method/params封装；/api/event live-only，无补发保证；实验session log不纳入首版依赖 |
| 恢复 | Session.Info.time包含updated/busy/idle，outcome属于最近一次终态；新运行时可能保留旧idle/outcome | 旧idle不压过新busy；active只代表所选进程执行源，不推断其他TUI进程 |
| 表单 | typed answer支持字符串/数字/布尔/字符串数组；when为前序条件AND，未回答时eq/neq均false；hidden优先default；global是特殊非会话owner | 不把0/false转为空；不泄露hidden默认值；external/global及无法安全处理类型回原生；默认值实际省略行为交P0b验证 |

## 来源连续性与AA turn：P0a设计收敛

源码没有提供持久数据库UUID，因此不能实现“读取一个官方dataRootFingerprint字段”的假接口，也不直接读取/改写原生数据库。

首版拟采用以下可测试的保护：

1. 自动发现的逻辑source key取规范化注册文件路径，绑定Connector自己的持久source generation/namespace；显式endpoint模式须绑定一个持久逻辑source标识。配置变化不得静默复用旧namespace，认证轮换不改变namespace。
2. 注册的instance id/pid/url只表示连接世代，不参与AA session ID。世代变化时先进入隔离校准；连续性确认前只允许诊断与有界只读探测，暂停所有来源ingest（meta/source/state/timeline/notice及完整库存ACK）、业务写和missing清理，不能将待确认后端的数据先导入旧namespace。
3. 已绑定来源保留少量已ACK、未删除的原生session ID连续性锚点。重连后用原生详情确认已知绑定；全部锚点消失、数据源配置改变或事实冲突时，标为source_continuity_unverified，保持隔离并要求显式确认。锚点404与鉴权失败/超时分开，后两者不能推断来源已更换。确认延续才恢复旧namespace；确认新来源时先持久化新namespace，再进行首次发布，不能默默重绑。
4. 新来源没有锚点时，只有用户明确连接/创建该runtime后才可首次导入；完整初始库存ACK后建立连续性记录。所有锚点被合法删除的场景也须明确校准，宁可额外确认，不用空库推断后端身份。
5. 这不是密码学数据库身份保证，无法识别保留相同session ID的任意原地数据库篡改。P0b必须验证正常重启、端口/密码轮换、换库和空库；未证实前写能力不开放。来源检查只用metadata/原生API，不上传凭据或其他用户数据。

AA turn ID是平台关联，不冒充原生字段。活跃执行通过durable seq排序、Session.Info.busy及已持久化的运行关联校准；只有能证明属于同一次执行时复用turn。断线窗口不能可靠重建时turnId可为空，保持原生message/ordinal/tool ID稳定并补偿状态，不用虚构executionID或文本推断归属。确切映射与同毫秒/快速连续执行竞态在P0b/P3验证。

## 隔离与验证边界

当前机器PATH未发现opencode命令，未读取用户服务注册文件、密钥或真实会话。只读取固定提交的GitHub源码。测试使用仓库已有server/.venv（Python 3.13.0，conda-forge派生），不安装全局包。

隔离集成方案：后续使用工作区.cache下专用目录，明确设置XDG_STATE_HOME、XDG_DATA_HOME、XDG_CONFIG_HOME与独立数据库/工作目录，配置测试AA数据库/Redis。先核对实际启动环境与进程参数，禁止复用主力注册文件。服务启动/原生写入和模型调用仍需D4授权；不在P0a执行。

离线命令（从connector目录，用受控解释器执行）：

~~~powershell
New-Item -ItemType Directory -Path 'D:\Agents-Anywhere\.cache\opencode-tests' -Force | Out-Null
$testBase = 'D:\Agents-Anywhere\.cache\opencode-tests\p0a-' + [guid]::NewGuid().ToString('N')
if (Test-Path -LiteralPath $testBase) { throw 'Test directory must be new' }
& 'D:\Agents-Anywhere\server\.venv\Scripts\python.exe' -m pytest tests/test_opencode_protocol_fixtures.py -q --basetemp $testBase
& 'D:\Agents-Anywhere\server\.venv\Scripts\python.exe' -m ruff check tests/opencode_fakes.py tests/test_opencode_protocol_fixtures.py
~~~

默认系统临时目录pytest-of-MAPU有权限错误，使用上述新建的工作区内临时目录；不修改旧目录ACL、不删除其中用户文件。

P0b仍须验证：实际2.2.5安装/发现、来源连续性、prompt/create重复与超时、queue/steer/interrupt、首条plan、data URI/MIME、hidden默认省略、原生TUI同服务与独立进程行为。离线fixture通过不能替代这些结果。
