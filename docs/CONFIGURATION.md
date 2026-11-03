# 配置与使用指南

先复制 `config.example.toml` 为 `config.local.toml`，再按本页填写真实值。仓库里的 `example/team`、`*.example.invalid`、`ou_example…` 和全零流水线 ID 都是占位符，不能直接连接你的服务。

本页只解释配置位置、字段含义和验证方式，不保存原安装的敏感值。真实配置、身份映射、凭据和浏览器状态留在本机；从 GitHub 克隆后需要自行补齐，不能从这个仓库恢复登录状态。以下命令均从项目根目录执行。

## 1. 准备本机环境

当前实现面向 macOS，使用本机 Python、Git、`lark-cli`、Codex CLI 和 Google Chrome。需要 Python 3.11+。部署浏览器明确使用 `channel="chrome"`，仅有 Playwright 自带 Chromium 不等于安装了 Google Chrome。电脑必须保持运行和联网；网页 CI/CD 由 Playwright 执行，不调用大模型。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
cp config.example.toml config.local.toml
cp identities.example.toml identities.local.toml
chmod 600 config.local.toml identities.local.toml
```

在现有 `lark-cli` 中配置并登录自己的飞书应用，在 Codex CLI 中保留自己的模型登录和所需 MCP 注册。不要把这些工具的 Token、完整配置或浏览器 Cookie 复制进本仓库。项目不提供真实应用 ID、密钥或通用登录脚本。

| 功能 | 需要的连接 |
| --- | --- |
| 群聊、管理员私聊、卡片 | `lark-cli` 的机器人身份、消息与卡片事件订阅，以及发送消息能力 |
| PR 审查、人工确认 | Codex CLI、Git 读取权限、注册 CNB MCP 的读取权限；发布另需评论/通过评审权限 |
| 通用查询分析 | Codex CLI；读取资料时还需要对应的飞书用户身份或只读 MCP 权限 |
| 网页构建部署 | Git 读取权限、Chrome、CNB 和 Arbess 网页登录及目标服务操作权限；执行流程不使用 CNB MCP |

审查 MCP 使用 `streamable_http`，所需读取工具包括 `cnb_get_pull`、`cnb_list_pull_comments`；自动发布需要 `cnb_create_pull_comment`、`cnb_approve_pull`。通用查询的其他 MCP 名称与允许工具在 `src/ashen_review_bot/query_policy.py`，没有注册的数据源不能查询。

## 2. 填写本机配置和身份

编辑 `config.local.toml`。不要把下面片段重复追加到已有文件，TOML 不允许重复键；应修改已有键，缺失的键再补充。

| 字段 | 填什么、从哪里取得 |
| --- | --- |
| `app_id` | 你正在使用的飞书机器人应用 ID。先运行 `lark-cli whoami --as bot`，核对返回的应用身份 |
| `chat_id` | 允许使用机器人的群 ID，形如 `oc_…`；从该群消息事件或群信息中取得，不填群名称 |
| `bot_open_id` | 该应用机器人的 `ou_…` ID；结合真实 @消息的 `mentions` 与应用/群成员信息核对，不用显示名猜测 |
| `private_user_id` | 唯一允许私聊的个人 `ou_…` ID；从该应用收到的本人消息事件核验。留空关闭私聊；启用部署时当前代码要求非空 |
| `allowed_repo` | CNB 默认仓库完整路径，例如 `example/team/agnes_core`，不带域名或 `/-/pulls/…` |
| `source_repo` | 默认仓库的本机 Git 目录，供只读读取与隔离复制使用，例如 `~/src/agnes_core` |
| `data_dir` | 本项目的运行数据目录，建议 `work/state`；必须在所有被审查源码仓库之外 |
| `lark_bin`、`codex_bin` | CLI 命令或实际可执行文件路径；PATH 可解析时分别填 `lark-cli`、`codex` |
| `mcp_server` | 已注册的 CNB MCP 名称，示例为 `agnes-cnb`，不是服务 URL 或 Token |
| `identity_map` | 本地身份映射文件路径，建议 `identities.local.toml` |

相对路径相对于配置文件所在目录解析，`~` 会展开。换配置路径时也要注意 `data_dir`：两个实例不能同时操作同一个数据目录。

增加第二个审查仓库时，用 TOML 内联表补充映射，例如：

```toml
review_repositories = { "example/team/pavo-cli" = "~/src/pavo-cli" }
```

在飞书应用的事件配置中启用 `im.message.receive_v1`；需要表单时还要启用 `card.action.trigger`，并让应用对目标群及使用者可用。实际接收由 `lark-cli event consume` 完成，具体平台接入方式沿用你的 CLI 配置，本项目不另外提供飞书 HTTP 回调服务器。需要群成员核验或资料读取时，另核对 `lark-cli` 的用户身份。权限不足时按 CLI 报错补对应权限，不以重新登录代替授权。

群内必须从候选列表真正 @机器人；文字输入“@阿审”不构成有效 mention。事件中的群、用户、机器人 ID 必须属于同一个应用上下文。

### 身份映射：用于人工确认和风险提醒

在 `identities.local.toml` 中填写人工核对过的对应关系，例如：

```toml
[[people]]
name = "示例成员"
lark_open_id = "ou_exampleuser"
cnb_username = "example-user"
git_emails = ["user@example.com"]
```

`name` 要与群成员接口返回的名称一致；`cnb_username` 是实际 CNB 账号，不是飞书显示名；`git_emails` 用于按提交记录归属风险。每条映射需人工核对，不能把示例直接当作授权。代码不读取 `verified` 字段，写 `verified=true` 不会增加权限。

私聊权限与这份身份映射独立：`private_user_id` 决定管理员；不需要额外私聊用户时，保持 `data_dir/private-users.json` 不存在或为 `[]`。群内使用 CI/CD 不会自动开放该用户的私聊。

### 按需要开启功能

| 配置 | 默认模板值 | 启用后的行为 |
| --- | --- | --- |
| `auto_comment` | `false` | 审查报告评论到对应 CNB PR |
| `auto_approve` | `false` | 满足完整审查、精确版本及回读条件时通过评审；必须同时启用 `auto_comment` |
| `manual_approval_enabled` | `false` | 接受群内真实 @后的精确 `pass` / `lgtm` / `确认通过` 命令，核验身份后评论并通过评审 |
| `notify_risk_authors` | `false` | 依据 Git 修改行及核验身份映射提醒相关成员 |
| `deployment_enabled` | `false` | 启用 CI/CD 表单与执行队列；先完成第 3 节配置 |
| `deployment_browser_login_saved` | `false` | 允许独立浏览器在本机保存登录状态；首次登录前需明确同意并设为 `true` |
| `scheduled_pr_enabled`、`credential_page_enabled` | `false` | 定时提单及其本地凭据填写页，配置方式见文末 |

审查和人工确认均不会合并 PR。这里的开关是程序配置，不能代替目标平台的账户权限。

## 3. 补齐 CNB / Arbess 网页部署配置

**当前版本有部署专用的源码固定值，仅修改 `config.local.toml` 不够。** 以下真实值在你本地填写，源码修改也不要把内部信息推送回 GitHub。

| 位置 | 要修改的值 | 核对方法 |
| --- | --- | --- |
| `config.local.toml` | `allowed_repo`、`source_repo`，或 `review_repositories` 中的部署仓库映射 | `deploy_catalog.REPO` 必须能在配置的仓库映射中找到 |
| `src/ashen_review_bot/deploy_catalog.py` | `REPO` | 替换 `example/team/agnes_core` 为 CNB 仓库完整路径 |
| 同上 | `ARBESS` | 替换 `https://arbess.example.invalid` 为真实站点根地址，不含 `/#/pipeline/…` |
| 同上 | `ENVIRONMENTS` | 每个环境分别填写页面标题和流水线 ID；标题必须与页面显示一致 |
| `src/ashen_review_bot/deploy_browser.py` | `verify_rollout()` 的镜像正则 | 将其中的 `example/team/agnes_core` 与 `REPO` 保持一致，否则成功日志也不能核验通过；仓库路径含正则特殊字符时须正确转义 |
| `src/ashen_review_bot/query_tools.py` | 飞书文档租户域名检查及对应提示 | 将 `tenant.example.invalid` 换成自己允许读取的飞书租户域名；这是资料查询配置，与网页部署无关 |

`ENVIRONMENTS` 的固定键与表单对应，保留键名，只改各自标题和 ID：

```python
ENVIRONMENTS = {
    "dev": ("国际 dev", "开发环境-更新版本-国际", "000000000001"),
    "test_cn": ("国内 test", "测试环境-更新版本-国内", "000000000002"),
    "test": ("国际 test", "测试环境-更新版本-国际", "000000000003"),
}
```

上面的三个 ID 都是假的。例如真实页面为 `https://arbess.example.invalid/#/pipeline/000000000001/config`，流水线 ID 是 `pipeline/` 后面的那一段。逐个进入实际环境核对标题、服务选项和运行参数，不能把三个环境填成同一个流水线。

### CNB 仓库需要满足的约定

1. 本机源码仓库有名为 `cnb` 的 Git remote，指向相同 CNB 仓库，地址不能内嵌 Token；Git/SSH 已有身份能读取分支。
2. 分支的 `.cnb/web_trigger.yml` 含服务选项，当前解析器识别 `value: kw-…-service` 形式，服务名匹配 `kw-[a-z0-9-]+-service`。
3. CNB 页面提供“执行 → 构建指定服务镜像”，事件为 `web_trigger_build_image`，支持一次选择多个服务。
4. 当前适配器核对“手动构建 … 服务镜像”等标题和父子构建关系；成功日志能读取 `构建 服务名:tag 版本的服务镜像` 及完整 `docker.cnb.cool/仓库/服务:tag` 地址。
5. 镜像 tag 为分支（斜杠转短横线）加 `-` 和完整提交 SHA。若你们的事件、标题、页面或镜像格式不同，需要调整网页适配器，不能只替换 URL。

Arbess 的运行表单需要 `ServiceName` 与 `DOCKER_TAG`，以及“镜像检测”和“Kubernetes部署”阶段。`DOCKER_TAG` 只填 tag，不填服务名、冒号或完整镜像地址。服务选项、执行编号、成功状态和滚动更新日志都参与核验。

### 首次保存浏览器登录

在本机配置里填写已核验的 `private_user_id`，并将两个部署开关设为 `true`：

```toml
deployment_enabled = true
deployment_browser_login_saved = true
```

没有发布任务占用浏览器时运行：

```sh
.venv/bin/ashen --config ./config.local.toml deploy-login
```

在弹出的独立 Chrome 中分别登录 CNB 和 Arbess，然后关闭窗口。登录状态保存在 `data_dir/arbess-browser`，默认 `work/state/arbess-browser`；不要拷贝到 GitHub。后续勾选“静默执行”使用后台浏览器；取消勾选才显示窗口。登录失效后重新运行相同命令。

## 4. 启动、验证和日常使用

先检查配置和机器人身份，再启动；`--config` 是全局参数，必须放在子命令前。

```sh
.venv/bin/ashen --config ./config.local.toml doctor --bot-only
.venv/bin/pytest -q
.venv/bin/ashen --config ./config.local.toml start
.venv/bin/ashen --config ./config.local.toml status
```

`doctor --bot-only` 只核对 CLI 机器人身份，不证明群权限、消息接收、卡片回调、网页登录或部署已经成功。新安装先在群里真正 `@阿审 帮助`，再发 `@阿审 cicd` 检查表单。打开表单和刷新选项不会构建部署；只有发起人提交最终表单才入队执行。最后自行选择一个允许发布的测试目标，核对完整结果。

| 需求 | 群内命令 | 管理员私聊 |
| --- | --- | --- |
| 构建并部署、多选服务 | `@阿审 cicd` | `cicd` |
| 填已有镜像 tag、直接部署 | `@阿审 deploy` | `deploy` |
| 查询自己的本会话发布状态 | `@阿审 cicd status` | `cicd status` |
| 只读分析 | `@阿审 问题或资料链接` | 直接发问题 |
| PR 审查 | `@阿审 review 完整PR链接` | `review 完整PR链接` |

群里发起的表单、关键进度和结果都回原群；私聊发起就回原私聊。群表单只有原请求者能刷新和提交。多人的发布任务共用一个串行执行器和保存的网页登录账号，各自参数和执行记录独立；表单准备也在同一队列。部署同一环境的同一服务时，后一次发布会更新前一次版本，不会自动生成每人独立环境。

| 运维动作 | 命令 |
| --- | --- |
| 查看状态 | `.venv/bin/ashen --config ./config.local.toml status` |
| 暂停 / 恢复队列 | `.venv/bin/ashen --config ./config.local.toml pause` / `resume`；恢复时也使用同一完整命令前缀 |
| 安全加载修改 | `.venv/bin/ashen --config ./config.local.toml reload`，等待现有任务和通知结束 |
| 前台排查 | `.venv/bin/ashen --config ./config.local.toml serve`，同一数据目录不要同时再启动后台实例 |
| 停止服务 | `.venv/bin/ashen --config ./config.local.toml stop`，会中断正在执行的工作；正常升级优先使用 `reload` |

**完整 `doctor` 的现有限制：** `cli.py` 的 `doctor()` 固定读取默认仓库 PR `#1131` 来测试 CNB MCP。新仓库不存在这个 PR 时，完整 `doctor` 会失败；`reload` 的预检查也使用它。需要在本地把该测试编号改为一个可读取的真实 PR。`--bot-only` 只能验证机器人身份，不能代替完整审查/MCP验证。网页 CI/CD 本身不调用 MCP，但当前 `reload` 仍有这项 MCP 预检查。

修改普通 TOML、身份映射路径或源码配置后，需要按实际加载时机重新启动/加载；`private-users.json` 的额外私聊授权列表是每次读取，无需重启。不要在不知道是否已提交构建/部署时重复点击。结果未知的任务应先核对 CNB/Arbess 历史记录，再决定下一步。

## 5. 故障定位、选配和数据保存

| 现象 | 检查位置与处理 |
| --- | --- |
| 群里不响应 | 检查 `app_id/chat_id/bot_open_id`、真正 @、应用可见范围、消息事件订阅及 `status` 的监听状态 |
| 私聊不响应 | 检查本人事件里的 `sender_id` 是否等于 `private_user_id`；其他人的私聊默认不开放 |
| 有表单但提交无效 | 检查 `card.action.trigger`、回调监听、是否本人操作当前卡片、是否超过 30 分钟，以及参数是否完整 |
| 表单未出现或提示排队 | 检查是否已有发布任务；发布及表单准备共用单个队列。再查 Git remote 和读取权限 |
| CNB/Arbess 登录或定位超时 | 检查独立浏览器登录、环境标题/ID、服务权限、页面是否变化；登录后先核对历史，不盲目重发 |
| 成功页面却未确认完成 | 检查仓库镜像正则、tag、服务、父子构建和滚动更新日志是否匹配，不能只看页面绿色图标 |
| 完整 `doctor` / `reload` 失败 | 检查注册 MCP、进程内的凭据环境变量，以及上述固定 PR 编号限制 |
| `AF_UNIX path too long` | 将项目和数据目录放在较短路径；macOS 的 Unix socket 路径长度有限 |

### 可选：定时提单

这不是 CI/CD 的必需功能。保持关闭时，不需要填写提单账户或 Token。启用时在本地设置 `scheduled_pr_enabled`、`scheduled_pr_author`、`scheduled_pr_routes`（每项为 `head/base`）和至少 60 秒的 `scheduled_pr_interval`。

若使用本地填写页，还需要 `credential_page_enabled`、经过核验的 `credential_contact_id` 与 `credential_contact_name`。`scheduled_pr_token_env` 填环境变量名称，不填 Token；必须与审查/审批使用的身份分开。若明确允许保存该提单账户凭据，配置 `scheduled_pr_credentials_file` 到 `data_dir` 内的文件，程序按 600 权限保存；其他账户的凭据不能由此推定获得落盘授权。入口地址从本机 `status` 读取，不把实际 Token 或内网入口写回文档。

### 哪些文件可以提交

| 可以提交 | 只留本机，已由忽略规则覆盖 |
| --- | --- |
| 占位符示例、代码、测试、说明文档 | `config.local.toml`、`identities.local.toml`、`.env*` |
| 不含真实环境的配置说明 | `work/` 下的浏览器状态、凭据文件、数据库、日志、报告和资料 |

`--config` 不会自动加载 `.env` 文件；不要把 Token 写进配置示例或可提交源码。真实域名/流水线 ID 若填在已跟踪源码中，`.gitignore` **不能**保护这些源码修改，推送前需要重新脱敏和检查差异。运行数据可能包含完整内部资料，即使没有 Token 也不应上传。

下一步：复制本机配置，填写第 2 节的应用、群、机器人、个人 ID 和仓库路径，先运行 `doctor --bot-only`。
