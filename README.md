# 阿审 · ashen-review-bot

> 这是脱敏源码版本，所有身份、内部域名、流水线编号和本机路径均为示例。真实配置、凭据和登录状态不在仓库中，示例配置默认关闭外部写入功能。

**首次使用先看 [配置与使用指南](docs/CONFIGURATION.md)**：逐项说明真实值从哪里获取、写在哪个文件，以及如何验证。部署还有源码固定值需要修改，不能只填 TOML。数据保存规则见 [SECURITY.md](SECURITY.md)。

本机飞书机器人：目标群真正 `@阿审`，或已核验本人私聊 → SQLite 队列 → 审查、只读查询或个人构建部署表单 → 机器人回复原会话。

项目固定在 `/path/to/projects/ashen-review-bot`。`/path/to/projects/agnes_core` 仅作为规则来源和只读 Git 对象来源；服务代码、日志、队列和报告不写入源仓库。

## 1. 安装与检查

```sh
cd /path/to/projects/ashen-review-bot
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
cp config.example.toml config.local.toml
cp identities.example.toml identities.local.toml
chmod 600 config.local.toml identities.local.toml
.venv/bin/pytest -q
```

先按配置指南填写本机文件，再运行 `.venv/bin/ashen --config ./config.local.toml doctor --bot-only` 和启动命令。下面的功能说明描述启用后的行为，不表示占位符安装已经获得权限。

需要 Python 3.11+、现有 `lark-cli` 和已登录 ChatGPT 的 `codex`。已验证 CLI 版本为 lark-cli 1.0.91、codex-cli 0.153.4。不要更新或重新登录来替代缺失权限诊断。

`codex_bin` 默认设为 `codex`。每次读取 MCP 配置或启动审查/续审时重新解析程序位置；标准入口缺失或符号链接失效时，从 PATH 和已知 ChatGPT 应用内 CLI 位置寻找现有可执行文件，兼容应用升级后的目录变化。明确配置的自定义程序路径失效时给出错误，不擅自换到其他安装。此过程不修改系统符号链接、不安装程序、不复制凭据。

`doctor` 核验 lark-cli 当前 bot App ID，并实际连接已注册的 `agnes-cnb` MCP、调用 `cnb_get_pull` 和分页评论工具。仅列出 MCP 配置不算验证成功。PR 审查没有 CNB REST 或浏览器抓取回退；下述构建部署是独立的网页流程。

配置默认读取 `config.example.toml`，不含任何凭据。需要更改时复制为 `config.local.toml`，所有命令增加 `--config /绝对路径/config.local.toml`。现有飞书凭据仍由 lark-cli 管理；PR 审查只在内存中复用已注册 MCP 的环境凭据。构建部署按授权使用独立浏览器登录状态。

允许群由 `chat_id` 指定，默认审查仓库由 `allowed_repo/source_repo` 指定。可通过 `review_repositories` 增加其他仓库的本地只读源码来源；PR 的 base/head 必须属于同一仓库。每轮按 PR 链接选择来源并复制独立 Git 对象，元数据核验、版本重试及评论/通过评审始终绑定该任务的仓库。新安装必须核验机器人 `open_id` 与目标应用/群的对应关系；不能用同名机器人或文字 `@阿审` 替代真正的 mention。

## 2. 运行与触发

```sh
cd /path/to/projects/ashen-review-bot
.venv/bin/ashen --config ./config.local.toml serve
```

日常后台运行使用 `.venv/bin/ashen --config ./config.local.toml start`：继承当前已有凭据环境到服务内存，脱离终端后持续运行，直到 `stop`、注销或关机。启动命令等待真实 ready 标记；没有把密钥保存到文件。`serve` 用于前台排障。

日志出现 `event_ready` 才表示已收到 CLI 的 `[event] ready event_key=im.message.receive_v1` 标记。不会通过固定 sleep 猜测连接成功。父服务保留事件进程的 stdin PIPE，并并发读取 stdout/stderr。

在群里从候选列表选择 **@阿审**，发送：

```text
@阿审 帮我 review https://cnb.cool/example/team/agnes_core/-/pulls/1131
```

审查也支持「审查」「审阅」和富文本消息；支持 PR 首页和 `/diff` 链接，统一保存为 PR 首页 URL。每条审查请求只接受一个 PR，不接受带 query/fragment 的 PR URL 或多个 PR；同一 PR 的首页和 `/diff` 重复出现时视为一个目标。已通过身份校验的无效 PR/进度请求会回复支持的仓库及链接格式，不再静默丢弃。其他群、未授权人的私聊、机器人发送者及伪造显示名均不受理。不执行消息中的 shell 命令；审查流程只使用经过验证的 PR 坐标，通用查询将问题正文作为不可信数据交给 Codex。

支持常见拼写错误 `reiview`、`reveiw`、`reivew`、`reviwe`：带合法 PR 链接时直接按 `review` 处理，沿用指定强度、合并请求及并发规则；没有链接时提示补充完整 PR 链接，不创建审查任务。无效强度仍回复设置错误，不擅自修正强度或 PR 链接。

轻量对话同样需要在允许群里真正 @机器人：`@阿审 hi`、`@阿审 你好`、`@阿审 在吗` 会收到自我介绍；`@阿审 帮助` 会列出审查、查询分析、追问、进度、模型及强度的用法。这些固定命令不调用 Codex、不占审查名额；通过现有发送账本按消息 ID 去重。普通未 @ 聊天不回复。

### 本人私聊与群内构建部署

示例配置的 `private_user_id` 留空，默认关闭私聊；填入已核验管理员 ID 后，该用户可直接私聊，无需 @。额外私聊用户由本机数据目录的 `private-users.json` 控制；不需要时保持不存在或为空列表。默认强度、查询上下文及进度按各自会话隔离，卡片仅限请求者本人操作，回复持久绑定原会话。完成部署配置并启用后，原配置群的用户真正 `@阿审 cicd` 可打开群表单，`@阿审 deploy` 默认仅部署已有镜像，`@阿审 cicd status` 查询自己在本群的发布任务；详情全部回复原群。私聊发起仍回复原私聊，群入口不扩大私聊权限。人工确认 `pass/lgtm/确认通过` 仅接受原配置群的真正 @命令。

授权用户私聊发送 **`cicd`**（也支持 `CI/CD`、「构建部署」）：同一张表单先选择「构建并部署」或「仅部署已有镜像」，再多选服务、选择目标环境和“静默执行”。也可直接发送 **`deploy`**（或「仅部署」），默认选中仅部署模式。英文命令不区分大小写；`cicd status` / `deploy status` /「部署进度」查询状态。仅部署时填写镜像 tag（最多 128 个字母、数字、下划线、点和短横线；不含服务名、冒号或完整镜像地址），多个服务共用此 tag，分支字段不参与执行；不查询分支 HEAD，不调用 CNB 构建，直接进入 Arbess，由镜像检测和滚动更新日志确认实际镜像。构建模式忽略手填 tag、生成新镜像，提交前随时可换分支。输入关键词后点“刷新选项”会更新分支和服务列表，并保留模式、tag、环境、静默开关及仍支持的服务。构建模式最终提交也允许直接改选分支，执行前会按实际所选分支重新核验全部服务。仓库固定 `example/team/agnes_core`，表单选项通过既有 Git 身份只读列出，服务从选定版本的 `.cnb/web_trigger.yml` 读取到项目内独立副本，最多显示 30 个分支选项。表单有效期 30 分钟，构建模式提交后若分支更新会停止并要求刷新后重新提交。

最终 **「提交发布」** 按钮授权所选模式，刷新选项不会构建或部署。构建模式下，整批服务通过 CNB 和 Arbess 页面预检查后，在同一分支的 CNB 网页表单一次勾选全部服务并提交一次。从这次提交的成功弹窗读取构建链接，也支持新标签页或直接跳转；等待链接上限为 10 分钟，不从历史最新记录猜测本次任务。绑定父、子构建，核对提交版本与成功状态（构建完成等待上限 60 分钟），分别读取每个服务日志块中的实际 tag 和镜像地址。所有镜像就绪后才依次在选定环境部署。仅部署模式直接预检查全部目标服务，再逐个提交；两种模式都核对每个新执行编号、两个阶段成功、镜像和服务滚动更新日志。构建部署不调用 CNB MCP，不调用 Arbess API。

| 表单环境 | Arbess 流水线 |
| --- | --- |
| 国际 dev | [开发环境-更新版本-国际](https://arbess.example.invalid/#/pipeline/000000000001/config) |
| 国内 test | [测试环境-更新版本-国内](https://arbess.example.invalid/#/pipeline/000000000002/config) |
| 国际 test | [测试环境-更新版本-国际](https://arbess.example.invalid/#/pipeline/000000000003/config) |

例如成功页面显示 `构建 kw-pixa-service:pavo-dev-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 版本的服务镜像`，则 `ServiceName` 选 `kw-pixa-service`，`DOCKER_TAG` 只填 `pavo-dev-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`，不填服务名或仓库地址。

首次或登录过期时运行 `.venv/bin/ashen --config ./config.local.toml deploy-login`，在独立 Chrome 的两个标签页分别登录 CNB 和 Arbess，完成后关闭该窗口。按用户授权，登录状态仅保存在 `work/state/arbess-browser`（700 权限、Git 忽略），不输出或导出 Cookie/Token。默认勾选静默时整个流程使用 headless；取消勾选则显示独立浏览器，静默失败不会自动弹窗。电脑需保持运行和联网。

只有当前原始卡片、同一会话、原请求者本人提交的允许选项能进入持久发布队列；回调和执行均核验持久化会话与发起人，按 ID 去重，整批串行处理。其他人不能提交或刷新他人的群表单，转发卡片不能执行。整批构建及每个服务的部署开始点击前持久记录意图，结果未知或执行中重启会停止并通知，绝不重复提交。受理、提交构建、取得构建链接、全部镜像就绪、每个服务开始部署和完成时主动回复原会话；各节点通知持久去重，静默开关仅控制浏览器窗口，不关闭进度通知。可发「部署进度」查询自己在本会话的最近任务，或回复自己的对应卡片/进度消息发「查询进度」查看该任务，群内均须真正 @阿审。全部完成时统一汇总每个服务的状态、tag 和执行链接；中途异常立即停止余下操作，汇总已完成、已构建待部署、结果未确认和未执行的服务（超长结果分段完整发送）。升级等待执行和通知结束，并为未过期的旧版草稿重发新版表单，旧卡片不能触发新版任务。飞书应用须已订阅 `card.action.trigger`；监听 ready 只表示连接就绪，仍需实际点击卡片验证回调。

### 通用查询分析

除明确的审查、设置和帮助命令之外，已校验群身份的文字/富文本请求进入独立查询队列。例如：

```text
@阿审 帮我查询 https://tenant.example.invalid/wiki/ExampleDocument?table=ExampleResource&view=ExampleView
PAVO-BUG-0234 这个 bug 是什么问题，如何解决？
```

问题原文交给 Codex；飞书文档、多维表和已查询记录的图片附件由父服务使用现有 lark-cli 用户身份读取。源码读取固定 Git HEAD 的已跟踪内容，明确其不是部署版本。日志、Trace、Jira、Wiki、Langfuse 和数据库通过已注册 MCP 的明确只读工具名单读取，权限缺失如实返回。当前不支持公共网页检索。消息中的 PR 链接不会单独触发评论或通过评审，只有明确的 review 命令进入原发布流程。

每次查询使用独立 Codex 会话，默认 high，可在请求末尾指定 xhigh/ultra，支持空格或中英文逗号、分号、冒号分隔，例如 `@阿审 这个 PR 有什么问题，怎么彻底解决，ultra`。回复机器人回答并再次 @它可以追问：只载入同一群、同一请求者、引用链上的最多 6 轮已完成问答；新独立消息不带历史。回复任务消息并 @它发送「查询进度」可查看该查询任务，不消耗新的 Codex 调用。

`max_concurrent_analyses=2`、`analysis_timeout=1800`，与两个 PR 审查名额独立。每条原消息按 message_id 去重，答案通过原有 outbox 按每段 3500 字完整发送；模型/强度显示在首段。进度区分回答完成和真正发送成功。中断时只恢复有完整完成标记及摘要校验的回答，否则报未完成，不静默重复查询。

查询子进程关闭 shell、用户 MCP、插件、浏览器和多 agent，只有父服务提供的只读 MCP 工具；凭据留在父进程，工具 schema 和白名单在代码中校验。查询无法修改代码、飞书记录或 CNB。数据源资料和历史消息始终作为不可信资料处理。升级也须等待查询、回复与 PR 发布排空。

本机真实验证（不发群消息、不写远端资料）：

```sh
.venv/bin/ashen --config ./config.local.toml analyze-once '帮我查询 <飞书链接> PAVO-BUG-0234 的问题和解决方案'
```

回答保存在 `work/state/analyses/*/answer.md`；`tools.ndjson` 只记录工具名、状态与耗时，`completed.json` 是可恢复的完成凭据。查询问题、回复及资料含内部信息，沿用数据目录 0700 权限与 Git 忽略规则。

机器人依次回复已排队、开始、结论和 Markdown 报告附件。若附件上传明确缺少权限，则改为分段文字发送完整报告，不扩展应用权限；未知发送结果不会触发这种回退。用户已授权完整报告自动评论到对应 PR，结论为「建议合入」时提交通过评审；评论与评审均回读确认后，再向群里回复发布状态。不自动合并。报告包含审查 SHA，不能把旧 SHA 的结论当作新提交已审查。

机器人群回复显示模型名称及推理强度：排队显示计划值，开始、完成、失败、发布回执和模型/进度查询显示任务记录值。合并或复用审查时显示原任务的强度，旧任务未记录时明确显示「未记录」。PR 评论和报告正文不显示推理强度。每次尝试领取任务时固定调用设置；修改本机配置不会改变已在运行任务显示的模型和强度。

review 请求去掉机器人 @ 标记后的完整消息会交给 Codex，包括审查重点、业务背景、参考链接、指定忽略的问题和原因。例如：

```text
@阿审 review https://cnb.cool/example/team/agnes_core/-/pulls/1131
特别注意事务回滚和重复提交。
上一轮 P1「重复提交导致重复写入」本轮忽略，原因：入口已做幂等校验。
ultra
```

要求只对本轮及其续审/重试生效，不会成为群默认或永久忽略规则。报告单列本轮忽略事项及原因；没有提供原因会如实标明，不会写成已修复。以后未再次指定时正常审查，旧 PR 评论里的忽略说明不自动生效。补充说明不能省略源码覆盖或授权审查子进程执行外部写操作。

带补充说明的新请求不复用完成报告；同 PR 正在审查时，说明不同的请求会单独排队等待，说明相同的未完成请求仍合并。无说明的请求也不会复用带忽略项或其他说明的报告。消息重复投递仍按消息 ID 去重，不会触发多轮审查。

群内查询（同样需要真正 @机器人）：

```text
@阿审 当前模型
@阿审 查询进度
@阿审 查询进度 PR #1131
```

查询可附完整 PR 链接替代编号。不指定 PR 时优先查看正在运行、排队中的任务，再查看最近记录。查询只回复查询消息，不触发新审查，也不消耗审查次数；重复投递使用相同回复幂等键。进度包含阶段、耗时、尝试次数和最近一次覆盖回报；覆盖数在 Codex 每轮结果返回后更新，不是实时逐文件计数。未回报时明确说明，不能把“无回报”当作零进度。完成状态同时显示报告是否已确认发送。

多个仓库存在同号 PR 记录时，仅给编号会提示补充完整链接；带链接的进度查询只读取该仓库的任务。队列合并及完成结果复用也按归一后的完整 PR URL 隔离。

默认推理强度为 `high`，群内可明确选择 `high` / `xhigh` / `ultra`：

```text
@阿审 帮我 review https://cnb.cool/example/team/agnes_core/-/pulls/1131 推理强度 ultra
@阿审 推理强度 xhigh
```

第一种只影响本次请求；也支持链接后直接写 `ultra`。第二种持久设置本群后续新请求的默认强度，可用 `推理强度 high` 恢复默认。优先级为单次指定 > 明确设置的群默认 > `high`，不继承本机 Codex 的强度。已有队列、正在运行及其续审/重试不被群默认变更影响；设置回执会确认新的默认强度值。无效或冲突的设置只回复通用错误，且不启动审查。新代码须在当前审查结束后加载；修改文件本身不会给正在运行的进程热更新。

配置 `auto_comment=true` 开启 PR 评论，`auto_approve=true` 开启通过评审（必须同时开启评论）。「满足条件后合入」「暂不建议合入」仅评论，不提交通过评审。PR 已关闭、base/head 变化、覆盖不完整、评论回读失败时不提交通过评审。每次 CNB 写入前先持久记录意图；超时或重启后只核对已有证据，不盲目重发。已有相同正文及 head 的评论会复用；同一 head 上不同结论或多条旧评论不阻止新审查报告发布，旧评论保留。群内会明确报告发布失败或未确认，不会因此重新运行源码审查。

服务照实转交 Codex 的结论、摘要和完整报告，不截断摘要，也不以报告字数或旧评论的结论重新判定是否通过。结果检查负责三件事：明确完成且覆盖全部变更文件；审查副本与精确 PR 版本一致，发布时 PR 仍开放；评论和通过评审均有真实回读证据。非空的简短报告不会仅因不足 100 字被拒绝。身份、目标仓库和凭据隔离等执行约束保持有效。

独立副本的临时 review refs 清理属于维护工作；清理失败记录服务日志，不改写审查结果，也不覆盖原本的未完成原因。

配置 `notify_risk_authors=true` 后，完整报告中的 P0/P1/P2/P3 会按精确 head 的修改行运行 Git blame，且只接受属于本次 PR 的提交。不会把 PR 发起人或周围未修改行的作者当作风险提交者。父服务使用 `identity_map` 指定的本地 TOML 将已确认 Git 邮箱映射到飞书 open_id 与 CNB 用户名，格式见 `identities.example.toml`；真实映射文件 `identities.local.toml` 已被 Git 忽略。

群提醒用飞书原生 @ 元素，同一人在一次提醒中只 @ 一次；发送前通过已有身份读取目标群成员并核验。PR 完整评论附相关提交及已确认 CNB 账号的 @。身份未知、成员不在群内、定位不属于修改行或归因失败时明确说明，不猜测身份，不扩大通讯录权限。归因结果独立保存在父服务数据目录，不接受审查子进程提供的人员 ID。提醒失败不重新执行已完成的代码审查。

独立联调（真实 CNB/Codex，**不发群消息**）：

```sh
.venv/bin/ashen --config ./config.local.toml review-once https://cnb.cool/example/team/agnes_core/-/pulls/1131
```

该命令独占审查锁，与服务审查互斥；运行期间监听和队列仍可工作。服务中的不同 PR worker 共享该锁，可在配置并发上限内独立审查。已有服务审查时，该独立联调命令会明确拒绝启动。

## 群内人工确认通过

```text
@阿审 https://cnb.cool/example/team/agnes_core/-/pulls/1375 pass
@阿审 https://cnb.cool/example/team/agnes_core/-/pulls/1375 lgtm
```

`manual_approval_enabled=true` 启用独立的人工确认流程，同时支持 `pavo-cli` 和 `/diff` 链接。此命令直接依据发起人的人工确认执行，不调用 Codex、不创建 review/查询任务，也不要求已有自动审查结论为「建议合入」。它与 `auto_comment`、`auto_approve` 的自动审查发布开关独立。

父服务先用消息的真实 sender open_id 查找 `identities.local.toml` 中已人工核验的 CNB 账号，再核对当前群成员身份。例如示例用户乙发起时，评论首行为：

```text
@example-reviewer 已确认上述无阻断事件，允许通过合并。
```

评论还会注明本次为人工确认、没有重新自动审查及精确 base/head；评论与评审由服务现有 CNB 身份提交，评论中的 @ 是确认人。对外的评论和评审说明均不透露群聊来源、群成员身份或飞书信息。评论回读成功、PR 仍开放且版本一致后，提交通过评审并回读，再把实际结果回复群内原消息。**不会执行合并。** 不会把原来的风险改写为已修复，也不修改旧审查报告。

只匹配独立的 `pass`、`lgtm` 或「确认通过」命令，英文不区分大小写，命令可放在链接前或后。`lgtm` 是 Looks Good To Me 的缩写，三种命令触发相同流程。不把 `bypass`、`pass?`、`do not lgtm`、「不要确认通过」、引文或 review 备注当作授权。身份未映射、映射冲突、目标未支持、PR 已关闭或版本变化均会明确回复并停止。每条消息独立持久去重；评论/评审写前保存意图，结果未知不会自动重复发送。重启保留原发起人和版本，升级等待人工确认及其群回复结束。`ashen status` 的 `approvals` 列出任务与回执。

## 定时提 PR（两条分支规则）

此能力运行在现有父服务中，每 180 秒依次检查 `example/team/agnes_core` 的 `feat-ca → pavo-dev` 和 `pavo-dev → main`。不启动 Codex，不自动提交审查请求、审批或合并；当前 `credential_notify_group=false`，不发送 Token 群提醒。

新建 PR 的概览首行固定为「此pr由阿审robot创建」。两条规则分别检查、去重并保存创建回执，一条规则的未确认创建不会挡住另一条。

同仓库、同源分支、同目标分支有未关闭 PR 时跳过，与该 PR 的作者无关。没有待合入的代码变更时也跳过。已关闭或已合并的 PR 不阻止后续有新变更时提单。检查和创建前后核对远端版本；创建后回读确认 PR 作者是 `example-author`。网络超时、回读失败或作者不符时保留创建记录，后续只回读，不重复创建。

PR 列表持续翻页直到返回空页，不假设代理会按请求的每页数量返回；分页重复或未完成时停止创建，避免漏查已有 PR。

示例配置默认关闭此能力；启用时在 `config.local.toml` 设置 `scheduled_pr_enabled=true`、`scheduled_pr_head="feat-ca"`、`scheduled_pr_base="pavo-dev"`、`scheduled_pr_author="example-author"`、`scheduled_pr_interval=180`，`scheduled_pr_routes` 列出两组 head/base。关闭此能力可设置 `scheduled_pr_enabled=false`。

**组员只需提供他自己的 SXDevOps CNB MCP 配置中的鉴权 Token。** 该 SXDevOps 账号须已经接通他自己的 CNB 账号。当前注册的 `agnes-cnb` 是 SXDevOps 代理，不能把 CNB 个人访问令牌当作它的鉴权 Token 使用。服务复用注册 MCP 的地址，只有提单连接从 `ASHEN_PR_SXDEVOPS_TOKEN` 读取组员凭据；原审批连接仍读取原凭据。用户名配置只用于创建后的校验，不能改变 Token 所代表的身份。

默认使用内网填写页，地址可在 `.venv/bin/ashen --config ./config.local.toml status` 的 `credential_page.url` 查看。本机监听 `0.0.0.0:8766`，自动使用当前默认网卡的内网 IP；如需固定地址，设置 `credential_page_public_url`。页面与父服务一起启动，无需独立运行 Web 服务。

1. 缺少提单 Token 时打开本机填写页；当前已关闭群提醒。
2. 示例用户甲打开页面，粘贴自己的 SXDevOps MCP Token。页面只读检查 MCP 工具与目标仓库访问能力，不创建测试 PR；当前代理未提供查询当前 CNB 用户的工具，实际作者在创建后回读核验。
3. 验证成功后，按用户授权将示例用户甲的提单 Token 保存到 `work/state/pr-credentials.toml`（600 权限），并放入服务内存。立即检查两条规则，此后每 3 分钟检查；重启自动读取。页面、日志和数据库不回显或保存 Token，原审批账号凭据不写入此文件。

如果以后启用群提醒，同一次缺失只提醒一次，提醒状态持久化，尚未填写时反复检查或重启服务不重复提醒。实际电脑重启、成功填写后又丢失、或服务确认 Token 失效时开启新一轮提醒。发送结果不明时仅在飞书幂等窗口内使用同一个 key 有限重试，取得消息 ID 后只回读，不重复发；超出窗口保留待人工确认状态。普通网络超时不清空 Token，不触发填表提醒。

已保存的提单 Token 在服务退出或机器重启后自动恢复；确认失效时将本机配置标记为禁用，通过页面重新填写后恢复。原审批身份保持独立，不从本页填入的组员 Token 获取；重启后原审批凭据若也缺失，仍需由原有方式注入。`pause` 暂停后续提单检查；已经发出的创建请求继续回读完成。服务升级会等当前填写验证和群提醒完成。

备用终端入口仍可使用 `.venv/bin/ashen --config ./config.local.toml reload --prompt-pr-token`。输入隐藏、不保存；如果当前终端也缺原审批凭据，会先提示输入原账号 Token。此入口验证通过后等待现有任务完成再加载服务。

只读预览当前是否已有 PR、是否有变更（使用现有读取身份，不创建 PR）：

```sh
.venv/bin/ashen --config ./config.local.toml pr-check
```

`.venv/bin/ashen --config ./config.local.toml status` 的 `scheduled_pr` 显示最近检查状态、PR 链接和下一次检查时间；`scheduled_pr.routes` 分别显示每条规则的结果，条目中的 `last_created` 保存成功创建回执、`pending` 非空表示该规则创建结果尚需核对。常见状态是 `existing`（已有 PR）、`no_changes`（无变更）、`created`（创建并确认）、`missing_credential`（未输入组员 Token）和 `unknown`（结果待核对，不重复发送）。电脑睡眠或服务停止时不会执行检查，恢复后继续。

## 3. 状态、停止和恢复

| 动作 | 命令 |
|---|---|
| 查看连接、worker、最近任务和发送状态 | `.venv/bin/ashen --config ./config.local.toml status` |
| 暂停领取新审查，继续收消息与回传 | `.venv/bin/ashen --config ./config.local.toml pause` |
| 恢复队列 | `.venv/bin/ashen --config ./config.local.toml resume` |
| 优雅停止整个服务 | `.venv/bin/ashen --config ./config.local.toml stop` |
| 重排未达到次数上限的失败任务 | `.venv/bin/ashen --config ./config.local.toml retry om_消息ID` |

`stop` 写入控制状态，服务在 1 秒内开始关闭；子进程先关闭 stdin/SIGTERM，最多等待 12 秒，不使用 SIGKILL。SIGINT/SIGTERM 同样优雅停止。重新运行 `serve` 恢复持久队列；已完成的审查只恢复未发送的结果，不重新审查。中断的审查最多总计尝试 2 次；默认单次超时 1800 秒。

SQLite 使用 message_id 唯一键，event_id 改变不会重新入队。同一群、同一 PR 正在排队、审查或等待自动重试时，补充说明一致的请求合并到该轮并沿用该轮设置；说明不同则单独排队，同 PR 串行审查。每位请求者都会收到对应审查的结果、报告和发布回执，同一轮审查的风险 @ 与 CNB 评论/通过评审各最多执行一次。合并关系持久保存，重启不丢失。

同一 PR 在首条请求后 `coalesce_seconds=60` 秒内已经完成时，仅在新旧请求都无补充说明的情况下尝试复用：先回读 CNB 的 state/base/head，并核对本地完整报告，版本完全一致才复用。带说明、版本变化或无法核验时进入新审查，不复用旧结果。仍未完成且说明一致的同 PR 请求不受 60 秒限制，继续合并。

不同 PR 默认最多同时审查 `max_concurrent_reviews=2` 个，每个任务使用独立工作区、Codex session 和报告目录。超过并发上限的任务排队；单个审查失败不会取消其他 PR。群里不指定 PR 的「查询进度」和「当前模型」会列出多个当前任务。事件回调只解析和提交 SQLite，不等待审查。队列上限默认 20 个实际审查任务，合并请求不额外占用名额；满额时拒绝需要新建审查任务的请求。

因 PR 的 base/head 变化导致审查失效时，使用 `version_max_attempts=5` 的总尝试上限（含首轮），普通错误仍使用 `max_attempts=2`。30 秒后开始检查 PR 元数据，每 30 秒检查一次，base/head 连续 `version_stable_seconds=120` 秒不变才启动下一次完整审查；任一分支变化会重新计算稳定时间。等待阶段不启动 Codex，不因每次检查额外增加尝试次数；真正重新审查仍消耗模型用量。稳定等待最长 10 分钟，超过就停止并提示待分支稳定后重新发起。PR 关闭或合并时停止自动重试。

进度查询会显示“等待 PR 分支稳定（尚未启动 Codex）”和当前稳定秒数。每次审查结束仍严格核对 base/head/state，变化则丢弃旧版本结果，不发布或通过评审；差异另存 `version-change.json`，群内说明变化的是 base 还是 head。不能通过提高轮次保证在持续提交期间一定成功。`.venv/bin/ashen --config ./config.local.toml retry om_消息ID` 按错误类型判断剩余次数，可恢复原来在第 2 轮因版本变化停止、现在仍低于 5 轮上限的任务。

每个回复阶段拥有持久发送账本和稳定的 idempotency key；CLI 超时或崩溃后在同一个幂等窗口内有限重试。飞书只保证一小时内去重，因此第一次发送超过 55 分钟或达到重试上限后进入 `uncertain`，不会盲目重发。`blocked` 代表明确的发送门禁，`uncertain` 需要查看群内实际消息及本地报告后人工处理。不会因为发送失败重新运行 Codex。

## 4. macOS launchd

本次升级使用一次性 `ashen_review_bot.handover` 等待器：只在审查队列、群消息发送队列与 CNB 发布队列都清空后暂停领取、停止旧进程并启动新版；当前 review 及自动续审/重试不会被中断。加载时将本次升级开始时仍在处理、最终完整完成的请求加入发布队列。等待器继承已有环境到内存，不保存凭据；`ashen status` 的 `upgrade` 字段记录等待、加载、就绪或失败。如果期间服务被用户手工停止或更换，则取消自动加载。

配置填写页后，登录启动会读取本机保存的组员 Token；缺失时先启动填写页，群提醒由 `credential_notify_group` 控制。安装器在干净登录环境运行 `doctor --bot-only`，核对已有 lark-cli 机器人身份；完整 CNB 连接仍用普通 `doctor` 检查。

当前手动服务保持运行，安装下次登录启动：

```sh
cd /path/to/projects/ashen-review-bot
.venv/bin/ashen --config ./config.local.toml install-launchd --next-login
```

生成的 plist 保存在项目数据目录，通过 `~/Library/LaunchAgents/local.ashen-review-bot.plist` 符号链接注册；不把凭据写入 plist。电脑重启并登录 macOS 后自动启动，异常退出由 launchd 重启，正常 `stop` 不自动重启。`--next-login` 不加载第二个服务，也不打断当前任务；此时 `launchctl print` 尚不会显示已加载任务。

没有手动服务运行时，可用 `.venv/bin/ashen --config ./config.local.toml install-launchd` 立即加载；已加载后手动恢复用 `launchctl kickstart gui/$(id -u)/local.ashen-review-bot`。填写页和监听可在缺 CNB Token 时启动，但原有审批功能仍需要原账号的 MCP 凭据。

卸载停止该 launchd 服务并删除其 plist，保留所有运行数据：

```sh
.venv/bin/ashen --config ./config.local.toml uninstall-launchd
```

## 5. 审查边界与运行数据

父服务通过现有注册 MCP 的 **MCP SDK transport + tools/call** 取权威 snapshot 和完整评论。只读路径开放 `cnb_get_pull`、`cnb_list_pull_comments`；已授权发布路径额外允许 `cnb_create_pull_comment`、`cnb_approve_pull`。不允许 merge，不直接请求 CNB REST API。暂不支持 fork 仓库，遇到跨仓库 head 会明确失败。

每次审查在 `work/state/runs/` 下建立独立 clone，使用 `--no-hardlinks --dissociate` 复制 Git 对象，不共享开发仓库的对象文件或 alternates。开发目录只作为初始 Git 对象和规则的只读来源，其未提交代码不进入审查。父服务随后执行精确 refspec 的受限 fetch，禁止写入 FETCH_HEAD、tags 或 remote-tracking refs，并与 MCP SHA 核对。fetch 前后核对隔离副本的不变量；审查后记录副本审计、核对源码及 HEAD，并清理临时 refs。仅索引格式、额外 refs 或普通配置变化不否决源码和版本未变的报告。审查期间在开发目录编辑、提交或切换分支不影响已固定的 PR 快照；隔离副本源码或 HEAD 被改写、重新依赖外部对象、远端 PR 版本变化仍拒绝发布。不恢复、覆盖或清理开发目录。

每个 PR 尝试使用全新 `codex exec` session；文件覆盖未完成时在同一 session 内最多继续 2 次，总时限仍为 1800 秒。保留现有 Codex 模型名称，推理强度使用入队快照（默认 high），其余用户配置不载入。使用固定中文模板、结构化结果、workspace-write 沙箱和禁用 shell 网络。关闭应用连接器、插件、hooks、浏览器和多 agent；不传危险沙箱或审批绕过参数。子进程不继承 CNB/飞书 token 环境。模型只分析隔离 clone，父服务负责权威 MCP 获取和结束回读。源码审查未完成或变更文件未全部覆盖时不能标记为成功；测试依赖缺失会在报告中明确记录。

沙箱限制写入与网络，并非一个完整的秘密隔离容器。复制完成后，审查副本不再依赖开发仓库的 Git 对象；每次独立复制会增加磁盘占用。依赖不自动安装，synthetic merge 验证缺口会进入报告。

| 路径 | 用途 |
|---|---|
| `work/state/queue.sqlite3` | 队列、去重、回复账本、控制状态 |
| `work/state/service.log` | 轮转运行日志，不记录原始群消息或密钥 |
| `work/state/runs/*/packet.json` | 权威 PR 元数据、评论、完整变更清单 |
| `work/state/runs/*/report.md` | 完整审查报告 |
| `work/state/runs/*/isolation-audit.json` | 审查隔离副本前后不变量核对 |

这些目录均被 Git 忽略，数据目录权限 0700。报告/packet 含私有源码上下文，应按仓库访问范围保存。当前不会自动清理审查 clone；可在停止服务、保存所需报告后人工归档，不能删除仍待发送的报告。

电脑睡眠、关机、断网或凭据失效时无法实时处理。断线会退避重连，连接 ready 仅表示监听就绪；事件通道不提供可靠的长期离线补发，本服务不宣称能补齐睡眠期间遗漏的所有消息。需要全天在线时迁至常开机器。

接口依据：[Codex 非交互模式](https://learn.chatgpt.com/docs/non-interactive-mode)、本机 `lark-cli event schema im.message.receive_v1 --json` 和相关 CLI help。发送行为使用已授权的 [lark-im 技能](https://github.com/larksuite/cli/tree/main/skills/lark-im)。
