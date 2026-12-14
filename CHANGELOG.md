# Changelog

## 未发布

- 新增 `check_updates`，CLI、MCP 和 HTTP 共用本地进度。没有新邮件时只返回 `{"changed":false}`，有新邮件时每页最多返回 5 封的发件人、主题和引用。处理完成后用 `ack` 确认，不改变邮箱已读状态。
- `MAIL_POLL_SECONDS=300` 可让运行中的 MCP 或 HTTP 服务每 5 分钟只读检查收件箱的 UID。默认关闭。轮询不获取邮件头、正文或附件。

## v0.3.0 — 2026-12-14

- CLI、MCP 和 HTTP 现在提供 11 个工具。`folder_info` 用只读 UID 查询核对总数和未读数，若与服务器缓存不同会同时返回缓存值。
- `create_folder` 支持在服务器创建文件夹和子文件夹，重复请求已有路径时返回 `exists`。
- `move_emails` 在支持 UIDPLUS 的服务器上一次移动同一文件夹内 1–50 封邮件。先核对两端 UIDVALIDITY、复制回执、邮件头、大小和标记，再移出指定原件。遇到延迟只重查状态，失败后需检查源和目标再继续。
- 修复个别格式异常的地址头导致整页搜索失败的问题。
- 支持通过 `MAIL_DOH_ENDPOINTS` 配置备用 DNS 服务。为 DoH 预留建连时间，并在单条 DNS 记录无效时继续尝试其他公网 IP。

**升级**　已有 Codex 插件先刷新 `huaiwen-mail-tools` 市场，再安装 `netease-email@huaiwen-mail-tools` 并在新会话确认版本。原邮箱配置可以继续使用。Pi 用户请将 `create_folder` 和 `move_emails` 加入写操作审批列表。

## v0.2.3 — 2026-10-08

- 配置保存前验证 IMAP/SMTP TLS、登录及只读 INBOX 访问；连接失败不保存配置。doctor 同步检查两个协议。
- 海外 DNS/连接异常时自动通过 Google/Cloudflare DoH 查询备用地址；支持手动连接 IP，保留官方主机名的 SNI 和证书校验。
- DNS 和建连使用有限超时；回退仅发生在认证前，不自动重发邮件。README 和 Agent 安装说明同步更新。

## v0.2.2 — 2026-09-07

- 整信读取、发送、草稿及单附件上传/下载默认上限统一为 200 MiB。
- 支持 MAIL_MAX_MESSAGE_MIB / MAIL_MAX_ATTACHMENT_MIB，首次配置页面也可调整。
- CLI 输入与正文校验随配置调整，预留 JSON/Base64 开销；保留整信 MIME 总量校验。

## v0.2.1 — 2026-09-06

- 配置时自动匹配 163、126、yeah、VIP 163/126、188 和网易企业邮箱主机，空白主机使用默认值。
- Agent 可预填邮箱和写入偏好并打开本机配置页；授权码隐藏输入，保存后停止配置服务。
- 明确区分地址错误、空授权码和已有配置；已有账号不覆盖。
- 安装说明仅保留配置和使用步骤。

## v0.2.0 — 2026-09-06

- 可安装 Python CLI、Pi/npm 包、独立 Agent Skill 和 Codex/Grok Build 插件清单。
- 隐藏输入的配置向导、用户目录配置、只读默认值、无副作用 doctor、JSON 工具调用与 MCP 配置导出。
- 旧源码 `server.py` 启动方式保留；内部 Python 模块移入 `netease_email` 包。
- README 新增 Agent 一段话安装入口；INSTALL.md 提供确定步骤，配置文件不随升级覆盖。
- 新增安装/config/CLI/stdio 检查；延用 v0.1.0 的实测邮箱行为，本次不重复发送邮件。


## 0.1.0 — 2026-09-06

首次发布，提供单账号自托管的网易邮箱连接器。

- 8 个邮件工具：目录、搜索、读取、附件、发送、草稿、标记、移动。
- ChatGPT Actions/OpenAPI、Grok Remote MCP、Pi Agent 本地与远程配置。
- IMAP/SMTP 全程验证 TLS，网易授权码与连接器 API token 分开配置。
- UIDVALIDITY 校验、只读开关、MCP 写操作标注和 GPT Actions 确认标注。
- 网易企业邮箱 UIDPLUS 移动兼容；服务端搜索返回空时有上限地解码扫描并提供续页游标。
- SMTP 部分接受/结果不确定处理，不自动重发；真实自测记录发送尝试以避免重复邮件。
- 离线集成检查、独立真实邮箱自测脚本、Python 3.11–3.13 GitHub Actions CI。

已在一个网易企业邮箱完成 8 项真实邮件操作验证。协议检查覆盖 HTTP/OpenAPI、MCP Streamable HTTP 和 stdio。尚未完成公网 ChatGPT/Grok UI 会话与 Pi 实际模型会话联调；配置完成后应在自己的客户端验证。其他网易邮箱区域/账号策略可能不同。

当前为单账号版本，没有多用户 OAuth、永久删除、定时发送或幂等发送数据库。移动后搜索索引可能短暂滞后，应该重新查询；不应因此重发邮件。
