# macOS 27 + 微信 4.2.x 与 wxkey 接入实操指南

本文总结在 **Apple Silicon + macOS 27.x（保持开启 SIP）+ 官方微信 4.2.2（Hardened Runtime）** 环境下，通过修补后的 `wxkey` 获取本地只读授权、经 `wechat-cli` 安全中转导入 `rion-wechat-cli`，并最终跑通 `w2f-cli` 实时同步的完整可复现方法与排坑记录。

> **安全边界与红线**
> - **严禁关闭 SIP**，严禁修改官方 `/Applications/WeChat.app`，严禁写入真实微信数据容器 `~/Library/Containers/com.tencent.xinWeChat`（仅只读访问）。
> - **严禁泄露凭据与隐私**：密钥、开机密码、账号 `wxid`、`~/.config/wxcli/config.json` 原文、群 ID 与聊天内容均不得写入 Git 仓库、日志或对话；核对状态时只看布尔标记、计数和脱敏摘要。
> - **提权与影子窗口事先确认**：`wxkey bootstrap` 会校验管理员权限，必要时还会以 `sudo` 提权扫描影子微信内存，操作前应明确知情并确认。

---

## 一、背景：`wxkey v1.4.11` 在 macOS 27 + 微信 4.2.2 上的两类不适配及修复

在官方微信 4.2.2 + `wechat-cli` 2.0.11 自带的 `wxkey v1.4.11` 上，直接执行 `wxkey bootstrap` 会先后遇到两类阻塞问题。我们基于 `r266-tech/wxkey` `v1.4.11` 在本地维护了两项最小补丁（分支 `litianc/fix-shadow-home`），验证全部通过：

### 1. 影子微信假 HOME 被改址到 `~/Library/Containers/wx-mcp/`（补丁 `1d34fb1`）

- **现象**：`wxkey bootstrap` 能拉起影子微信，LLDB 也能拦截到 `CCKeyDerivationPBKDF` 调用，但最终报错退出：
  ```text
  PBKDF diagnostics: dbs=19 unique_salts=19 breakpoint_stops=88 pbkdf_calls=88 matching_db_salt_calls=0 matching_mac_salt_calls=0
  ```
- **根因**：上游 `wxkey v1.4.11` 将影子微信的假 `HOME` / `CFFIXED_USER_HOME` 及其 APFS 克隆数据放在 `~/Library/Application Support/wx-mcp/WeChat-shadow-home`。在 macOS 27 + 微信 4.2.2 上，该 GUI 进程落盘时前缀会被重定向至 `~/Library/Containers/wx-mcp/`，结果影子微信在重定向目录下新建了一套空库，根本没有打开克隆出的真实数据库，导致全部 salt 不匹配。
- **修复**：
  - 在 `cmd/wxkey/shadowhome.go` 中新增 `shadowHomePath()`，将假 HOME 从 `~/Library/Application Support/wx-mcp/WeChat-shadow-home` 移至 **`~/.cache/wx-mcp/WeChat-shadow-home`**（影子 `.app` 路径保持不变，避免触发 `~/Library` 容器路径改址）。
  - 同步让 `prepareShadowHome()` 与 `removeShadowHome()` 走新路径，并由 `openManagedShadowRoot()` 校验 `~/.cache/wx-mcp`（拒绝软链接）。
  - 在 `cmd/wxkey/main.go` 启动日志打印实际影子 HOME 路径，并在盐不匹配报错提示中补充“影子数据路径落到影子 HOME 之外即发生 macOS 路径重定位”的诊断线索。
- **残留清理**：若此前使用未修补版失败过，可能残留约数百 MB 空目录 `~/Library/Containers/wx-mcp/`，可在已授予「完全磁盘访问」权限的终端中执行 `rm -rf ~/Library/Containers/wx-mcp` 清理。

### 2. 仅补图片密钥时未等待影子微信点击登录（补丁 `ada37a4`）

- **现象**：官方微信 4.2.2 的影子副本每次都会停在「进入微信」界面，必须人工点击后才加载内存密钥。当数据库密钥已齐全、仅缺 `image_key` 时，上游 `bootstrap` 启动影子几秒后仅探测一次 `image_key`，立刻报 `image_key not found` 并销毁影子窗口，用户完全来不及点击。
- **修复**：
  - 在 `runBootstrap` 的“只取图片密钥”分支接入 `waitForImageKey` 退避重试：首次探测照旧立即执行；若失败原因仅为 `image_key not found` 且影子微信仍在运行，则按 `3s → 6s → 12s → 15s...` 间隔重试，默认最长等待 **5 分钟**（可通过 `WXKEY_IMAGE_KEY_WAIT` 调整，`0` 表示恢复单次探测）。
  - 等待期间每 30 秒最多提示一次剩余时间与点击「进入微信」的操作指引；若进程退出或遇到不可重试错误立即中止并保留清理流程。
  - 新增 `WXKEY_IMAGE_KEY_SCAN_TIMEOUT`（默认 60s，透传至 `sudo` 子环境）控制内存扫描超时，命令总超时随之联动计算。

### 3. 补丁二进制替换与升级注意

- 使用 Go 工具链编译补丁版 `wxkey` 后，先备份官方原版再覆盖安装：
  ```bash
  cp ~/.local/share/wechat-cli/wxkey ~/.local/share/wechat-cli/wxkey.backup-official
  go build -o ~/.local/share/wechat-cli/wxkey ./cmd/wxkey
  ```
- **注意**：后续升级 `wechat-cli` 时安装器可能将 `~/.local/share/wechat-cli/wxkey` 覆盖回官方版；在上游合并上述修复前，升级后需检查并重新替换补丁版。

---

## 二、最终成功跑通的完整接入步骤

### 第 1 步：准备基础环境与原生 `ffmpeg`

1. 安装并登录官方桌面微信 4.2.2。
2. 为执行接入的终端授予 **系统设置 → 隐私与安全性 → 完全磁盘访问权限**（用于只读访问微信 `db_storage` 目录）。
3. 安装 Apple Silicon 原生 `ffmpeg`（微信 4.x 原图采用 WXGF/HEVC 封装，解码原图必需；缩略图仅需图片密钥）：
   - 可选用带 Apple 开发者签名及公证校验的 macOS arm64 静态构建（如放入 `~/.local/bin/ffmpeg` 并确保在 `PATH` 中，或通过 `WECHAT_CLI_FFMPEG` 指定），安装前核对 SHA-256 与 `codesign -dv --verbose=4`。
   - 用 `ffmpeg -version` 验证可执行。
4. 安装 `wechat-cli`（若准备先替换补丁版 `wxkey`，可带 `--no-bootstrap` 安装）以及 `rion-wechat-cli`（来自 [Rion-Wu-tech/wechat-intelligence-hub](https://github.com/Rion-Wu-tech/wechat-intelligence-hub)，包含 SQLCipher 依赖）。

### 第 2 步：运行补丁版 `wxkey bootstrap` 获取数据库密钥与图片密钥

1. 替换补丁版 `wxkey` 后，在具备完全磁盘访问权限的本机终端运行：
   ```bash
   wxkey bootstrap
   ```
2. **现场配合要点**：
   - 首次运行会弹窗请求管理员密码并存入钥匙串，用于后续 `sudo` 校验。
   - 弹出影子微信窗口并停在 **「进入微信」** 时，**需要人工点击「进入微信」**（如触发二次验证则在手机确认），等待自动抓取全部库密钥并关闭影子窗口、恢复真实微信。
3. **关于图片密钥的磁盘推导优先原则**：
   - 仅当**真实微信已处于登录状态**时，图片密钥才能直接从磁盘 `kvcomm` 统计文件离线推导，耗时数秒且无需再次切 `root` 扫内存；若真实微信未登录，磁盘推导会失败并回落到提权扫描影子内存。
   - 动手前可先做一次只读无提权探测（只检查结果标记，不打印密钥值）：
     ```bash
     WXKEY_NO_ELEVATE=1 wxkey image-key --quiet --pid 999999 | python3 -c "import json,sys; d=json.load(sys.stdin); print('ok=', bool(d.get('image_key')), 'source=', d.get('source'))"
     ```
4. 完成后检查 `wechat-cli` 状态（严格只读，不改配置存储）：
   ```bash
   wechat-cli --strict-read-only status
   ```
   确认 `ready`、`live_read_ok`、`image_key_ready`、`image_originals` 均为真。

### 第 3 步：将密钥从 `wechat-cli` 钥匙串安全导入 `rion-wechat-cli`

> **关键机制**：`wechat-cli` 2.0.3+ 在首次非严格只读命令时会自动将 `~/.config/wxcli/config.json` 中的密钥迁入 **macOS 钥匙串**（配置文件缩减为仅含元信息）。而 `w2f-cli` 在 macOS 上通过 `rion-wechat-cli` 读库，`rion-wechat-cli` 需要单独执行一次 `onboard` 导入。

为了做到**导入完成即刻收回明文、不留长期明文在 `wxcli/config.json`**，请按以下顺序在一条带 `trap` 的命令中执行（将 `<本人db_storage目录>` 替换为实际路径）：

```bash
(
  set -euo pipefail
  trap 'wechat-cli keychain migrate >/dev/null 2>&1 || true' EXIT
  wechat-cli keychain handoff
  chmod 600 ~/.config/wxcli/config.json
  rion-wechat-access onboard \
    --source ~/.config/wxcli/config.json \
    --database-root "<本人db_storage目录>" \
    --apply
)
```

- 导入完成后立即核对两处状态：
  - `wechat-cli keychain status`：应为 `store: "keychain"`、`migration_needed: false`（`~/.config/wxcli/config.json` 不再含明文密钥）。
  - `rion-wechat-cli doctor` 与 `rion-wechat-cli access-plan`：应为 `ready`、`live_database_read_ok: true`、`keys_file_permissions_safe: true`。
- **关于两份密钥存储与轮换**：`wechat-cli` 将密钥存在 macOS 钥匙串；`rion-wechat-cli` 按其自身设计将导入后的数据库密钥存于 `~/.config/rion-wechat-reader/verified-access-*/keys.json`（目录 `0700`、文件 `0600`）。后续若因重登微信或重跑 `wxkey bootstrap` 导致密钥轮换，需重新执行本步导入，`w2f-cli` 才能继续读库。

### 第 4 步：注入 `w2f-cli` 读取器扩展并执行零写入自检

1. 停止所有读取器消费者（如有旧 Worker 先停止），在 `w2f-cli` 仓库根目录注入最新只读扩展：
   ```bash
   .venv/bin/python scripts/install_reader_sync.py ~/.local/share/rion-wechat-cli/rion_wechat_reader.py
   ```
2. 执行合成库 I/O 自检（不触碰真实微信数据库，也不连接飞书）：
   ```bash
   .venv/bin/python -m client doctor --check-io
   ```
   确认退出码为 `0`，且 `ok`、`fclonefileat`、`same_volume`、`apfs`、`no_shm`、`unchanged`、`cleanup`、`wal_read` 均为 `true`，`residue: 0`。
3. 核对单测与公开树隐私检查：
   ```bash
   .venv/bin/python -m unittest discover -s tests -q
   .venv/bin/python scripts/check_public_tree.py
   ```

### 第 5 步：部署 `w2f-cli` 配置文件与后台常驻实操要点

1. **配置与数据彻底脱离代码仓库**：
   - 本机配置放在 `~/.config/w2f-cli/wechat_feishu_mirror.json`（权限 `0600`），明确指定：
     - `"wechat_reader": "~/.local/bin/rion-wechat-cli"`（建议写绝对路径）
     - `"reader_wakeup": true`
     - `"macos_image_key_derivation": true`（允许 `w2f-cli` 独立解码 V2 图片缓存）
   - SQLite、日志与管理会话放在 `~/.local/share/w2f-cli/`，仓库工作树保持干净。
2. **后台启动守护进程与 Worker 的两个 macOS 关键细节**：
   - **显式指定持久 `TMPDIR=/tmp`**：若从自动化工具或临时子会话拉起管理台、`watchdog` 或 Worker，继承的临时 `TMPDIR` 在会话结束后会被清理，导致后续 `rion-wechat-cli` 快照读取失败。
   - **重定向标准输入 `</dev/null`**：避免后台 Worker 继承交互式 PTY 的 `fd 0`；一旦启动终端关闭，macOS 会吊销该 PTY（`lsof` 显示 `0 (revoked)`），导致 Worker 后续拉起 `rion-wechat-cli` 子进程异常并持续报「微信读取失败，请检查 CLI 和 sync-page 扩展」。
   - 示例启动方式（在仓库根目录执行）：
     ```bash
     env TMPDIR=/tmp nohup .venv/bin/python -m agents.manage serve --host 127.0.0.1 --port 18765 >> ~/.local/share/w2f-cli/logs/console.log 2>&1 </dev/null &
     env TMPDIR=/tmp nohup .venv/bin/python -m agents.manage watchdog --interval 15 >> ~/.local/share/w2f-cli/logs/watchdog.log 2>&1 </dev/null &
     env TMPDIR=/tmp .venv/bin/python -m agents.manage --config ~/.config/w2f-cli/wechat_feishu_mirror.json bindings --op start --id <绑定ID> </dev/null
     ```
3. **微信端附件自动缓存**：
   - `w2f-cli` 只读取本机已落盘的缓存文件，不直连微信 CDN。若希望新收到的群文件自动同步，请在 Mac 版微信中开启 **「设置 → 通用 → 文件管理 → 文件自动下载」**。

---

## 三、常见问题排查速查

| 现象 | 常见原因 | 处理方式 |
| --- | --- | --- |
| `wxkey bootstrap` 报 `matching_db_salt_calls=0` | 未打补丁的 `wxkey v1.4.11` 假 HOME 放在 `~/Library/Application Support/wx-mcp/`，被 macOS 27 改址至 `~/Library/Containers/wx-mcp/` | 换用含补丁 `1d34fb1`（假 HOME 移至 `~/.cache/wx-mcp/WeChat-shadow-home`）的 `wxkey` 重跑，并清理残留 `~/Library/Containers/wx-mcp` |
| `wxkey bootstrap` 报 `breakpoint_stops=0` 或秒退 `image_key not found` | 微信 4.2.2 影子窗口停在「进入微信」未点击；或仅补图片密钥时上游未等待登录 | 换用含补丁 `ada37a4` 的 `wxkey`，确保真实微信已登录或弹出影子窗口后及时人工点击「进入微信」 |
| `wechat-cli status` 显示 `image_key_ready: true` 但 `image_originals: false` | 缺少本机 `ffmpeg`（WXGF 原图解码依赖） | 安装 Apple Silicon 原生 `ffmpeg` 至 `PATH` 或配置 `WECHAT_CLI_FFMPEG` 后重测 |
| `rion-wechat-access onboard` 提示源配置无密钥 | `wechat-cli` 2.0.3+ 已自动把密钥迁进 macOS 钥匙串，`config.json` 中无明文密钥 | 按第 3 步先执行 `wechat-cli keychain handoff`，`onboard --apply` 完成后立刻 `wechat-cli keychain migrate` |
| 终端直接跑 `rion-wechat-cli sync-page` 正常，但管理台 Worker 持续报「微信读取失败，请检查 CLI 和 sync-page 扩展」 | Worker 继承了已销毁的临时 `TMPDIR` 或已吊销的终端 PTY `stdin`（`lsof -p <pid>` 可见 `0 (revoked)`） | 停止绑定并清理孤儿 `watch-changes` 子进程，使用 `env TMPDIR=/tmp ... </dev/null` 重启管理台、`watchdog` 与 Worker |
