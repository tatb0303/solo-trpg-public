# Solo TRPG

Solo TRPG 是一个本机运行的多人/AI 跑团系统。当前产品统一从 Lobby 进入，支持 Human Player、Human DM、AI Player、AI DM、案件准备、房间招募、行动审核、真实 D100 判定、事件、地点可见性、结案和共享归档。

## 公开发行版说明

本仓库是清除原开发历史和私人运行数据后的公开发行版，采用 MIT 许可证。仓库只保留源码、测试、部署模板、安全默认配置、规则/状态词条、玩家功能介绍和官方示例案件 `sample_museum_case`。

- Windows 免安装版下载 `SoloTRPG-Windows-x64.zip` 后，必须先完整解压，再双击 `SoloTRPG.exe`；无需安装 Python。
- 免安装版把账号、人物、NPC、房间、案件运行、Session、随机记录、日志和备份保存在 `%LOCALAPPDATA%\SoloTRPG\TRPG_System`，更新或替换程序文件夹不会覆盖存档。源码运行仍使用项目内的 `TRPG_System`。
- 这些运行数据可能包含用户名、密码哈希、私人消息、角色资料、隐藏案件信息和 AI 连接元数据，已由 `.gitignore` 排除，不要使用 `git add -f` 强制提交。
- API Key 不应写入源码、JSON、日志或 Git。Windows 使用 Credential Manager；Linux/VPS 按 `deploy/README.md` 配置项目外凭据仓库。
- 从 GitHub 下载 ZIP 后可直接解压使用；使用 Git 时建议先检查 `git status`，确认没有运行数据进入暂存区。

环境要求：预编译免安装包支持 Windows 10/11 x64；从源码运行需要 Python 3.11 或更高版本。Linux/VPS 依赖见 `requirements-linux.txt`。

### Windows 免安装版

1. 从 GitHub 仓库右侧的 **Releases** 下载 `SoloTRPG-Windows-x64.zip`，不要下载 Source code 压缩包代替它。
2. 右键 ZIP 选择“全部解压”，不要直接在压缩包预览窗口运行 EXE。
3. 双击解压目录中的 `SoloTRPG.exe`，程序会启动本机服务并打开浏览器。
4. 首次运行未签名版本时，Windows SmartScreen 可能显示提示。先核对 Release 页面提供的 SHA-256；确认来源后可选择“更多信息”→“仍要运行”。

备份存档时复制 `%LOCALAPPDATA%\SoloTRPG`；删除该目录会永久删除此 Windows 账号下的本机账号、人物和全部游戏记录。Windows 防火墙若询问网络权限，只需允许专用网络；桌面版服务固定绑定 `127.0.0.1`，不需要开放公网端口。

维护者在 Windows x64 上构建发行包：

```powershell
powershell -ExecutionPolicy Bypass -File .\packaging\windows\build_windows.ps1 -Python "C:\path\to\python.exe"
```

生成的 ZIP 和 `.sha256` 位于 `dist`，该目录不会进入 Git。发布时在 GitHub 创建 Release 并上传这两个文件，不要把 EXE、ZIP、`build` 或 `.venv-build` 强制提交到仓库。

## 启动

推荐双击桌面快捷方式，或在项目目录运行：

```powershell
pythonw .\desktop_launcher.pyw
```

浏览器入口：

- 本机运营管理（仅桌面启动器授权）：`http://127.0.0.1:8766/local-admin`
- Lobby：`http://127.0.0.1:8765/lobby`
- Player：`http://127.0.0.1:8765/player`
- DM：`http://127.0.0.1:8765/dm`

需要在终端观察日志时（只启动业务端口，不提供网页关闭和本机模型管理）：

```powershell
python .\launcher.py serve --host 127.0.0.1 --port 8765
```

公网生产模式使用 Caddy 终止 HTTPS。先把 `Caddyfile.example` 复制为服务器自己的 Caddy 配置，设置 `TRPG_DOMAIN`，并在 `auth_config.json` 填写对应 `https://` 来源及仅 loopback 的 `trusted_proxy_ips`，再运行：

```powershell
$env:TRPG_DOMAIN = "trpg.example.com"
caddy run --config .\Caddyfile.example
python .\launcher.py serve --host 127.0.0.1 --port 8765 --production --supervise
```

生产模式会拒绝非 loopback 绑定、不完整的 HTTPS 来源或非 loopback 可信代理。防火墙只开放 80/443；不得开放 8765/8766，尤其不得把 8766 写入 Caddy 配置。

Ubuntu/Debian VPS 使用 [deploy/README.md](deploy/README.md) 中的完整流程与 systemd/Caddy 模板。Linux 下用户持久 BYOK 使用项目外 AES-256-GCM 凭据仓库，必须设置 `TRPG_CREDENTIAL_VAULT` 和 `TRPG_CREDENTIAL_MASTER_KEY_FILE`；可运行 `python .\launcher.py credential-vault-check` 检查后端状态，该命令不会输出 Key 或连接 ID。Windows 继续使用 Credential Manager，旧 Windows Key 不导出到 VPS，迁移后由用户在 HTTPS 页面重新提交。

VPS 磁盘检查定时器在使用率达到 70% 时写入系统告警；达到 85% 时创建 `TRPG_WRITE_PAUSE_FILE`，后端只暂停 DOCX 上传并返回 `503 storage_pressure`，登录和正在进行的游戏仍可继续。使用率恢复到 85% 以下后定时器自动解除上传暂停。

安装或更新桌面快捷方式：

```powershell
python .\install_desktop_shortcut.py
```

## 基本流程

### 账号登录

- 新用户在 Lobby 使用唯一用户名、显示名称和 6–12 位密码注册。
- 密码使用每账号独立随机盐的 scrypt 哈希；浏览器和服务器日志不保存明文密码。
- 登录状态由服务器 `trpg_session` HttpOnly Cookie 管理，闲置 7 天失效并在活动时滑动续期。
- 同一账号可多设备登录；可以退出当前设备或注销全部设备。
- 登录后选择 Player 或 DM 身份时，服务器把 active identity 写入当前登录 Session；后续业务 API 从 Session 推导 `user_id` 和操作者 `participant_id`，不采用浏览器自报身份。
- 升级前已有的无密码账号，只能在服务器本机 Lobby 使用 10 分钟、单次有效的认领凭证设置用户名和密码；接口不再向浏览器暴露旧账号 `user_id`，原 User、Participant、角色和历史不变。
- 忘记密码时，在服务器本机运行以下命令，密码通过隐藏输入读取，并自动撤销该账号全部登录 Session：

```powershell
python .\launcher.py auth-reset --username your_name
```

### 玩家

1. 在 Lobby 创建或选择账号。
2. 创建 Player 身份，导入或创建人物卡。
3. 选择开放房间并申请加入；等待 DM 批准。
4. 房间开始后进入 Player 页面。
5. 提交行动或移动请求。Human DM 模式下行动先进入待审核；AI DM 模式下由受控自主流程处理。

### Human DM

1. 创建 DM 身份并准备案件、地点、线索、NPC 和事件。
2. 创建房间，选择 Human DM 主持模式，批准玩家并开始 Session。
3. 在 DM 页面处理玩家行动：无需判定通过、判定并处理、驳回或要求重述。
4. 判定只使用后端人物属性和 `TRPG_System.random.random_core` 的 D100；同一行动不会重复掷骰。
5. 结束 Session 后生成共享归档；案件归档时再确认长期人物、NPC 和世界记录。

### AI Player / AI DM

1. 登录账号在 Lobby 通过 HTTPS 一次性提交自己的 API Key；保存后浏览器只能读取验证/暂停状态，服务器不会返回 Key 或鉴权模板。
2. Player 可用本人已验证连接和本人角色创建独立 AI Player，再向公开房间申请；房间 DM 只审批成员、角色与模型类型，不能读取连接 ID、Base URL 或 Secret。
3. DM 创建 AI Player / AI DM 时也只能选择该 DM 账号拥有并验证的连接；旧共享连接仅维持既有绑定，不能再展示或新绑定。
4. AI Player 只由人类消息或行动触发单轮响应，不递归自触发。
5. AI DM 自动开场或从当前运行状态接管；输出必须通过 JSON 协议、权限、判定、事件和可见性门禁。
6. AI 不得直接写角色、世界、随机结果或长期经历。

## 数据与安全

源码运行的正式数据位于项目内 `TRPG_System`；Windows 免安装版位于 `%LOCALAPPDATA%\SoloTRPG\TRPG_System`：

- `characters`、`npcs`、`world`：基础资料、当前状态和追加历史。
- `cases`、`events`、`scenarios`：案件、事件和场景数据。
- `participants`、`users`、`rooms`：身份、账号和房间关系。
- `sessions`：Session 索引、日志和共享归档。
- `experiences`、`aftermath`：经历链接和结案提案。
- `ai`：非敏感连接配置、触发审计和 AI DM 运行记录。

### JSON 持久化与自动备份

- 当前正式部署只支持一个 Python 进程中的 `ThreadingHTTPServer`；不得让多个进程或多台机器同时写同一个 `TRPG_System`。线程请求的 JSON 读改写由按文件可重入锁串行化。
- JSON 保存使用同目录临时文件、`flush`、`fsync`、JSON 校验和原子替换；JSONL 每行在锁内完整追加并同步。发现正式 JSON 损坏时会拒绝覆盖，需从已校验备份恢复。
- 每天首次写入会创建一次完整备份，保留 30 天；每个数据文件每天首次改写前另外保存快照，每文件保留最近 10 份。备份位于 `TRPG_System/backups`，不通过 Web/API 暴露，也不包含 Windows Credential Store 中的 AI 密钥。
- 服务启动会在后台检查当日备份，并报告遗留 `.tmp` 文件；遗留临时文件不会自动覆盖正式数据。
- 备份校验会拒绝清单版本错误、重复/越界路径、额外或缺失文件、重解析点及大小或 SHA-256 不匹配。原地恢复先保存原始隔离快照，并通过暂存、回滚目录和恢复事务日志避免中途形成混合版本。
- 可用 `TRPG_BACKUP_MIRROR_DIR` 指向另一磁盘、NAS 或同步盘目录。完整备份校验后才会原子镜像；镜像保留 30 个每日点、12 个每月点，手动和恢复前备份各保留 10 份。镜像失败不会覆盖本机备份，但会持久标记灾备降级。

维护命令：

```powershell
python .\launcher.py backup-create
python .\launcher.py backup-list
python .\launcher.py backup-verify "TRPG_System\backups\manual-..."
python .\launcher.py backup-mirror "TRPG_System\backups\manual-..."
python .\launcher.py recovery-check
python .\launcher.py backup-restore "TRPG_System\backups\manual-..." "C:\restore\TRPG_System"
# 原地恢复前必须正常停止服务；命令会先保存隔离快照
python .\launcher.py backup-restore "TRPG_System\backups\manual-..." ".\TRPG_System" --in-place
```

### 运维日志与异常恢复

- 安全/运维事件写入 `TRPG_System/runtime/logs/security-日期-分段.jsonl`，单段最多 10 MiB、保留 30 天。只记录启动关闭、认证/授权拒绝、限流、AI 连接状态、备份恢复和未处理异常，不记录请求正文、提示词、模型响应、Cookie、Key 或完整 URL 查询参数。
- 日志字段采用白名单并递归脱敏；账号、Participant 和客户端 IP 仅记录本机盐化 HMAC 标签。runtime 日志不进入业务备份、SQLite 或 Web API。
- 启动前会全量解析受管 JSON/JSONL。发现损坏或恢复事务中断时，公网只返回通用 `503 degraded`，不会自动选择或覆盖备份。桌面实例可在 `8766/local-admin` 校验并显式恢复；终端实例使用上述维护命令。
- 桌面启动器和 `--supervise` 使用 1、5、15 秒有限退避；连续失败后进入恢复专用安全模式。正常关闭不会触发重启。

### 数据库扩展路线

- 活跃人数约 30–50、共享 JSON 明显增大、持续出现锁等待，或需要多进程时，先停写并完整备份，再迁移 SQLite；不长期双写。
- `python .\launcher.py sqlite-export ".\migration\solo-trpg.sqlite3"` 可重复生成迁移库，启用 WAL、外键和 `busy_timeout`，逐文档保存源路径、格式、大小、SHA-256、顺序与完整 JSON 记录，并执行 `integrity_check`。
- 需要多应用实例、跨机器运行、数据库级监控和更高并发时再迁 PostgreSQL。迁移切换前须核对文档数、记录数、ID、引用、历史顺序和可见性，再跑完整产品回归。
- `rules`、`random`、`status`：规则、真实随机记录和状态词条。

注意：

- 用户 API Key 按“账号/连接”隔离保存在 Windows Credential Manager，不写入 JSON、日志、Replay、备份、SQLite 导出或 Git；删除、轮换、撤销及供应商 401/403 会暂停绑定 AI，不会回退到其他账号或管理员连接。
- 本机运营者可在独立的 `8766/local-admin` 页面或用 `python .\launcher.py ai-env-add --name "Server OpenAI" --preset openai --model "MODEL" --key-env TRPG_SERVER_OPENAI_KEY` 创建服务器环境变量连接；页面只保存变量名，绝不接收或返回变量值。修改操作系统环境变量后必须重启服务器进程。
- 私有连接限制为单连接并发 1、5 分钟 30 次、单次超时最多 30 秒；超限不排队也不会请求供应商。
- 桌面模式在同一进程中分别监听业务端口 `8765` 和本机运营端口 `127.0.0.1:8766`；launcher secret 只存在于被 Git 忽略的 `TRPG_System/runtime`，浏览器只接收一次性 ticket 换取的内存能力 Cookie。
- **禁止反向代理、端口转发或防火墙放行 8766。** 公网反向代理只能连接业务端口 8765；本机运营端拒绝代理头、非本机 Host/Origin 和跨站写请求。
- `TRPG_System/users/auth_sessions.json` 只保存 Session token 的 SHA-256，不保存 Cookie 原值，并被 Git 忽略。
- 不要手工修改运行中的 JSON；所有操作应通过 Lobby、Player、DM 或同源 API。
- Session ID 会同时避开现有索引、runtime、日志和归档编号；历史冲突归档会保留为 `*.conflict-*.json`。

### API 身份边界

Server authorization is centralized in `TRPG_System/app/authorization.py`. HTTP principals are always Human identities selected by the authenticated server Session; AI Participants never receive browser credentials. Human Players receive filtered Session views and may act only for bound characters. Human DMs may read raw Session state and manage Cases, Rooms, Sessions, and AI Participants only when ownership and membership match. AI execution additionally requires owner, active state, Session membership, character binding or active-DM mode. Stable authorization errors include `role_forbidden`, `resource_forbidden`, `session_forbidden`, `case_owner_required`, and `ai_delegation_invalid`.

Cases store `owner_user_id` and `owner_participant_id`. Legacy cross-owner Rooms are marked `legacy_cross_owner_read_only`; their owning DM can use `POST /api/rooms/{room_id}/copy-case` once to create a full owned copy without changing the original Room. AI connections are account-private resources: ownership is always derived from the authenticated Session, public responses contain only sanitized status metadata, and legacy server connections remain usable only by existing bindings.

- `POST /api/auth/active-identity` 只接受当前账号直接拥有的 `identity_id`；Human DM 创建的 AI Participant 不能作为网页登录身份。
- `GET /api/auth/me` 返回当前 `active_identity`、`active_participant` 和可选择的 `identities`。尚未选择身份的业务请求返回 `409 identity_required`。
- 旧客户端仍可在一版过渡期发送操作者 `user_id`、`participant_id`、`dm_participant_id` 或 `from_participant_id`：与服务器身份一致时忽略并返回 `Deprecation` 响应头，不一致时返回 `403 actor_mismatch`。
- `to_participant_id`、`player_participant_id`、`existing_participant_id`、`ai_dm_id` 以及 AI/角色绑定接口的目标 Participant 仍是业务目标，但必须通过 Session 成员、Human DM 权限和管理归属校验。
- Player/DM 切换是登录 Session 级别；同一浏览器登录会话的多个标签页共享 active identity。

### 公网请求安全配置

- 公网 8765 不注册 `/desktop-bootstrap/*`、`/api/server/shutdown`、`/api/local-admin/*` 或服务器模型管理页面；健康检查不返回 desktop-managed、实例 ID 或关闭能力。公开 Lobby 只提供当前账号的“我的模型连接”。
- 本机 8766 不提供登录、Lobby、Participant、Session 或私人 BYOK API；其独立能力 Cookie 与账号 Session/DM 身份互不授权，闲置 8 小时或服务重启后失效。
- `POST/PUT /api/ai/connections` 的 Secret 提交只允许 HTTPS，或服务端本机 loopback HTTP；前端输入使用密码字段，提交后立即清空且不写 URL、LocalStorage、SessionStorage 或客户端日志。所有 Secret 接口响应均为 `Cache-Control: no-store`。
- `TRPG_System/users/auth_config.json` 中的 `public_origin` 必须填写浏览器实际使用的完整来源，例如 `https://trpg.example.com`。服务绑定非本机地址但未配置该值时会给出警告，并拒绝非本机来源的修改请求。
- `trusted_proxy_ips` 只填写实际反向代理连接应用时使用的地址或网段。应用仅对这些来源采用 `X-Forwarded-For`、`X-Forwarded-Host` 和 `X-Forwarded-Proto`；不要把互联网网段加入此列表。
- 推荐反向代理终止 HTTPS，应用继续监听 `127.0.0.1`。只有可信代理声明 HTTPS 时，登录 Cookie 才会增加 `Secure`。
- 所有修改请求必须同时通过 Session CSRF token、Origin/Referer 和 Fetch Metadata 校验。标准失败码包括 `csrf_failed`、`origin_denied`、`length_required`、`payload_too_large`、`archive_limit_exceeded`、`unsupported_media_type` 和 `rate_limited`。
- 登录从第 5 次连续失败开始执行 30 秒、2 分钟、10 分钟、30 分钟渐进冷却；普通 API、写请求、注册、旧账号认领及 DOCX 上传分别限流，`429` 响应附带 `Retry-After`。
- 普通 JSON 请求体最大 2 MB；DOCX Base64 请求最大 14 MB、解码文件最大 10 MB。DOCX ZIP 还限制解压总量、单条目、条目数和压缩比，并拒绝路径穿越、加密条目和 XML 实体声明。

默认限额可在 `auth_config.json` 的 `limits` 中调整；公网边缘仍应由反向代理提供连接数、带宽和第二层频控。

## 项目结构

```text
desktop_launcher.pyw       无终端桌面启动器
install_desktop_shortcut.py
launcher.py                终端启动与隔离 playtest 工具
TRPG_System/
  api/server.py            本机 HTTP API
  api/web/                 Lobby、Player、DM 前端
  app/                     当前业务与运行服务
  random/                  独立公平随机核心
  rules/                   规则计算
tests/
  run_all.py               产品回归入口
  test_*.py                按能力组织的回归测试
  release/playtest_full_cycle.py
```

## 测试

```powershell
python -B .\tests\run_all.py
python -B .\tests\test_authorization_security.py
python -B .\tests\release\playtest_full_cycle.py
```

`run_all.py` 覆盖 Participant 权限、Lobby/房间/Session、Human DM 审核、地点可见性、AI 连接与自主门禁、共享归档和结案幂等。发布 playtest 使用临时数据根连续运行 10 回合，不修改正式数据。

## 故障排查

- 页面是旧版：检查 8765 是否被旧 Python 进程占用，再从 `desktop_launcher.pyw` 启动。
- 找不到“关闭服务器”：这是预期行为；公开 Lobby 不包含运营控件。请重新双击桌面启动器进入 `8766/local-admin`，手工服务只能从启动终端关闭。
- AI 连接失败：核对协议、Base URL、模型、鉴权类型和响应结构；云端请求由 Python 后端发出。
- AI 格式错误：查看 DM 开发者审计中的脱敏错误，不要输出或复制 API Key。
- 归档异常：运行 `tests/test_archive.py`，并确认没有手工改动 Session 索引或归档文件。

## Git 基线

标签 `solo-final-v1` 保存了产品化精简前、已修复 Session 归档缺陷的完整基线。精简结果位于其后的独立提交。
