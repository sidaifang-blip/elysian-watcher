# Elysian Watcher 🛰️

一个用来**监控 Discord 服务器总人数变化**的小项目。它每 10 分钟查询一次下面三个
Discord 邀请码（可在 `INVITE_CODES` 里增删），**只有当某个服务器总人数增加时**才推送通知——
因为总人数增加才说明真的有人加入了、邀请确实开放了：

- `elysianhorizon`
- `puppyboo`
- `TvenmeVWKd`

支持两个推送渠道（**互不影响，可同时开启**）：
- **Discord Webhook（不限量，推荐）**：每条通知都会发到你的 Discord 频道，不受每天 5 条的限制。
- **微信 Server酱（保留原有渠道）**：继续推送到微信，受免费版每天 5 条额度限制。

> 为什么不再按邀请状态推送？
> Discord 邀请接口里的 `guild.features / INVITES_DISABLED` 并不可靠：管理员只是把
> 「关闭邀请」改成「暂停邀请」，接口就可能看起来像「开放」，但实际上仍然没人能加入。
> 所以现在的判断依据只有一个：**总人数是否增加**。
> - 总人数**增加** → 真的有人进来了 → 发通知
> - 总人数**减少** → 有人被踢/退出，不代表开放 → 不通知，只把基线更新为更小的值
> - 在线人数变化、接口的开放/暂停状态 → 都不触发通知

> 适合新手：全部用 Python 编写，部署在 GitHub Actions 上，**不需要自己的服务器**，
> 而且完全免费。

---

## ✨ 功能特性

- ✅ **纯 Python 实现**，依赖极少（只用到 `requests`）。
- ✅ **GitHub Actions 每 10 分钟自动运行一次**，无需手动操作。
- ✅ **同时监控多个邀请码**（默认 `elysianhorizon`、`puppyboo`、`TvenmeVWKd`）：每个邀请码独立查询、独立记录人数基线；某个邀请码失效（404/410）只跳过它，不影响其它邀请码。**同一服务器的多个邀请码会按服务器 ID 去重**，只通知一次。
- ✅ 通过 Discord 官方 API（`with_counts=true`）读取服务器**总人数 / 在线人数**。
- ✅ **只在总人数增加时通知**：标题 `📈 {邀请码} 人数增加了 +N`，正文包含服务器名、邀请码、旧值 → 新值、在线人数、检测时间和对应邀请链接，方便直接点进去加入。
  ```
  服务器：旅程ΟΡΙΖΟΝΤΑΣ

  邀请码：elysianhorizon

  总人数：169,515 → 169,530（+15）📈

  在线人数：6,500

  检测时间：2026-12-31 20:10（北京时间）

  链接: https://discord.gg/elysianhorizon
  ```
- ✅ **总人数减少不通知**（视为被踢/退出），直接把比较基线更新为更小的值，之后从新基线重新判断增加。
- ✅ **每日心跳**：每隔 24 小时发一条 `✅ Elysian 监控正常运行中`（列出每个邀请码当前状态/人数），即使没有人数变化也能确认脚本还活着。
- ✅ **双向推送**：
  - **Discord Webhook（不限量）**：配置 `DISCORD_WEBHOOK_URL` 后，每次人数增加和每日心跳都会发到 Discord，不受条数限制。
  - **微信 Server酱**：配置 `SERVERCHAN_SENDKEY` 后继续推送到微信，每天最多成功 5 条。
  - 两个渠道各自记录人数基线、互不占用额度：微信额度用完时 Discord 照常每条都发，微信则保留基线、等额度恢复后合并补发。
- ✅ 使用 **Server酱** 推送到微信，使用 **Discord Webhook** 做不限量通知。
- ✅ **微信每日额度控制**：Server酱免费版每天最多成功发送 **5 条**通知。人数增加通知优先发送，心跳使用剩余额度；额度不够或发送失败时基线不会变化，下次检查会把期间的变化合并后再补发，不会丢。
- ✅ 状态保存在仓库的 `state.json` 中，自动跨运行记忆；自动同步远端、自动处理 `state.json` 冲突，不会因为并发提交而失败。

---

## 🧩 工作原理

```
GitHub Actions 定时器（每 10 分钟）
        │
        ▼
  运行 check_invite.py
        │
        ├─ 从远端同步最新 state.json（自动处理冲突/遗留变基）
        ├─ 依次查询每个邀请码（如 elysianhorizon / puppyboo / TvenmeVWKd）
        │     └─ 失效(404)的只跳过它自己，同一服务器的多个邀请码按 guild_id 去重
        ├─ 对每个邀请码比较总人数（每个邀请码 + 每个渠道各自记基线）
        │     ├─ 增加     ：发「📈 {邀请码} 人数增加了 +N」，更新基线
        │     ├─ 减少     ：不通知，更新基线（被踢/退出）
        │     └─ 没变化   ：不通知
        ├─ 满 24 小时      ：发「✅ 监控正常运行中」心跳（列出各邀请码状态）
        ├─ 推送：Discord Webhook（每条都发，不限量）
        │        + 微信 Server酱（每天 5 条额度，用完留到下次补发）
        └─ 写回 state.json 并提交推送回仓库（自动处理冲突和重试）
```

由于 GitHub Actions 每次运行的环境都是全新的、用完即销毁，所以脚本会把状态保存到
仓库里的 `state.json` 文件，并自动 `commit` 回仓库。这样下一次运行就能读到上一次
记录的总人数基线，从而判断人数是增加还是减少。

---

## 📁 项目结构

```
elysian-watcher/
├── check_invite.py            # 核心脚本：查询人数 + 发通知 + 提交状态
├── requirements.txt           # Python 依赖清单
├── state.json                 # 保存当前监控状态（会被自动更新）
├── README.md                  # 就是你正在看的这份文档
└── .github/
    └── workflows/
        └── check.yml          # GitHub Actions 定时任务配置
```

---

## 🚀 部署步骤（新手向，照着做即可）

### 第 1 步：获取 Server酱 的 SendKey

1. 打开 [Server酱官网](https://sct.ftqq.com/)。
2. 使用微信扫码登录。
3. 登录后在「**SendKey**」页面可以看到你的密钥，形如 `SCT123456xxxxxxxxxxxxxxxxxxxx`。
4. **复制这个 SendKey**，下一步要用到。
5. （建议）在「消息通道」里绑定并测试一下，确保微信能收到通知。

### 第 2 步：把项目放到你自己的 GitHub 仓库

你有两种方式：

**方式 A：Fork 本仓库**
- 直接点击页面右上角的 **Fork** 按钮，复制一份到你自己的账号下。

**方式 B：新建仓库并上传文件**
1. 在 GitHub 上点 **New repository** 新建仓库。
2. 把本项目的所有文件（`check_invite.py`、`requirements.txt`、`state.json`、
   `README.md`、`.github/workflows/check.yml`）上传上去。

### 第 3 步：创建 Discord Webhook（不限量渠道，推荐）

1. 在 Discord 里打开你想接收通知的服务器（建议自己建一个只有自己的私人服务器），进入 **服务器设置 → 整合 → Webhook**（手机端：频道设置 → 整合 → Webhook）。
2. 点击 **新建 Webhook**，选择要发消息的频道，复制 **Webhook URL**（形如 `https://discord.com/api/webhooks/...`）。
3. 打开 GitHub 仓库页面 → **Settings → Secrets and variables → Actions → New repository secret**：
   - **Name（名称）**：`DISCORD_WEBHOOK_URL`
   - **Secret（值）**：粘贴刚复制的 Webhook URL
4. 点击 **Add secret** 保存。

> ⚠️ Webhook URL 相当于密码，不要发到公开场合；如果泄露，可以在 Discord 里删除并重建 Webhook。

### 第 4 步：配置微信 Server酱（保留原有渠道，可选）

原来的微信推送不用关。把你已有的 SendKey 填到 GitHub Secrets：

1. 进入仓库 **Settings → Secrets and variables → Actions → New repository secret**。
2. 填写：
   - **Name（名称）**：`SERVERCHAN_SENDKEY`  ← 必须**完全一致**，注意大小写！
   - **Secret（值）**：你的 Server酱 SendKey（形如 `SCT123456...`）。
3. 点击 **Add secret** 保存。

> 两个 Secret 都配置 = Discord + 微信双渠道推送；只配其中一个也能正常工作。

### 第 5 步：开启 GitHub Actions

1. 进入仓库的 **Actions** 标签页。
2. 如果看到提示「Workflows aren't being run on this forked repository」，
   点击绿色按钮 **I understand my workflows, go ahead and enable them** 启用。
3. 启用后，定时任务（每 10 分钟）就会开始自动运行了。

### 第 6 步：手动测试一次（可选但推荐）

不想等 10 分钟？可以手动触发一次来验证配置是否正确：

1. 进入 **Actions** 标签页。
2. 左侧选择 **Check Discord Invite** 工作流。
3. 点击右侧的 **Run workflow** 按钮，再点一次确认。
4. 等待运行完成，点进去查看日志（Log），确认脚本正常运行、没有报错。

完成！之后只要服务器总人数增加，Discord（以及微信）就会收到通知 🎉

---

## ⚙️ 可选配置（高级）

脚本支持通过环境变量自定义行为，一般保持默认即可（下面这些默认值已经写在脚本里，
不用改 workflow 就能生效）。如需修改，可以在 `.github/workflows/check.yml` 的运行
步骤的 `env:` 里添加同名变量：

| 环境变量              | 说明                                | 默认值            |
| --------------------- | ----------------------------------- | ----------------- |
| `INVITE_CODES`        | 要监控的 Discord 邀请码列表（逗号分隔）；旧变量 `INVITE_CODE` 仍兼容 | `elysianhorizon,puppyboo,TvenmeVWKd` |
| `DISCORD_WEBHOOK_URL` | Discord Webhook 地址（**不限量渠道**，配到 Secret 同名） | 无（不配置则不启用） |
| `SERVERCHAN_SENDKEY`  | Server酱 的 SendKey（微信渠道，配到 Secret 同名） | 无（不配置则不启用） |
| `HEARTBEAT_INTERVAL_HOURS` | 心跳通知间隔（小时），设 `0` 关闭 | `24`              |
| `MEMBER_NOTIFY_INTERVAL_MINUTES` | 两次人数增加通知的最小间隔（分钟），`0` = 检测到增加就通知（两个渠道都适用） | `0` |
| `DAILY_NOTIFY_LIMIT`  | **微信渠道**每天最多成功发送多少条通知，`0` = 不限制 | `5`（Server酱免费版上限） |
| `STATE_FILE`          | 状态文件名                          | `state.json`      |

### 两个渠道的额度与节奏

- **Discord Webhook（不限量）**：每次检测到任意邀请码对应服务器总人数增加都会立刻发一条 `📈 {邀请码} 人数增加了 +N`，每日心跳也会发到这里，不受 5 条限制（Discord 自身只有很宽松的频率限制，10 分钟一条完全够用）。
- **微信 Server酱（每天 5 条）**：免费版**每天最多只能成功发送 5 条**通知（按北京时间零点重置），多个邀请码共用这 5 条额度。人数增加通知优先按邀请码列表顺序发送，心跳用剩余额度；额度用完或发送失败时**只有微信渠道对应邀请码的基线不更新**，等额度恢复后把期间累计的增加量合并成一条补发。
- **多个邀请码**：每个邀请码（更准确地说每个服务器）各自独立记录基线。如果两个邀请码指向同一个服务器，会按服务器 ID 去重，只由列表里第一个有效的邀请码负责通知，另一个的基线自动镜像，不会重复推送。
- 某个邀请码失效（例如 404）时只跳过它，其它邀请码照常检测；之后它重新有效时会先静默记录一次基线，再按人数增加情况通知。
- 两个渠道**各自独立记录人数基线**：即使微信额度用完了，Discord 依然每条增加都会通知；微信补发时显示的是它自己上次通知以来累计的变化。
- 默认没有冷却间隔。如果不想短时间内连续收到多条，可以把 `MEMBER_NOTIFY_INTERVAL_MINUTES` 设成
  例如 `60`（至少间隔 1 小时，两个渠道的期间增加量都会合并为一条）。
- 如果升级了 Server酱额度，可以调大 `DAILY_NOTIFY_LIMIT`。

### 修改检查频率

打开 `.github/workflows/check.yml`，找到这一行：

```yaml
- cron: "*/10 * * * *"
```

`*/10` 表示每 10 分钟。例如改成 `*/30` 就是每 30 分钟检查一次。

> 说明：GitHub Actions 的定时任务用的是 **UTC 时间**，并且在平台繁忙时可能延迟几分钟，
> 这属于正常现象。

---

## 🛠️ 本地运行（用于调试）

如果你想在自己电脑上先跑一下试试：

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 设置 SendKey（Linux / macOS）
export SERVERCHAN_SENDKEY="你的SendKey"

# Windows PowerShell 用：
# $env:SERVERCHAN_SENDKEY="你的SendKey"

# 3. 运行脚本
python check_invite.py
```

运行后会在当前目录生成/更新 `state.json`，并在控制台打印检查过程的日志。
本地运行时不会执行 git 提交/推送（只有在 GitHub Actions 里才开启）。

---

## ❓ 常见问题（FAQ）

**Q：为什么我没收到通知？**
- 确认对应渠道的 Secret 名称拼写完全正确：Discord 是 `DISCORD_WEBHOOK_URL`，微信是 `SERVERCHAN_SENDKEY`；并且 workflow 的运行步骤已经通过 `env:` 把它们传进脚本（本仓库已配置好）。
- 只有**总人数增加**才会通知：总人数没变、减少（被踢），或者只有在线人数变化，都不会发消息，这是正常的。
- 微信 Server酱免费版每天最多成功发送 5 条；额度用完后微信通知会被暂缓，第二天（北京时间零点后）自动补发；Discord 渠道不受此限制，每条增加都会发。
- 如果 Discord 没收到：确认 Webhook URL 没有失效/被删除，且机器人有权限在目标频道发消息；Actions 日志里 `[渠道]` 那行会显示是否识别到了两个渠道。

**Q：人数增加通知是什么格式？多久发一次？**
- 标题是 `📈 elysianhorizon 人数增加了 +14`（其它邀请码同理），Discord 和微信两个渠道内容一样，正文类似：
  ```
  服务器：旅程ΟΡΙΖΟΝΤΑΣ

  邀请码：elysianhorizon

  总人数：169,516 → 169,530（+14）📈

  在线人数：6,050

  检测时间：2026-12-31 20:10（北京时间）

  链接: https://discord.gg/elysianhorizon
  ```
- 默认每 10 分钟检查三个邀请码，任意一个的总人数增加就立即通知：Discord 每条都发；微信每天最多成功 5 条（三个邀请码共用额度）。
- 如果微信发送失败或额度已满，微信自己的基线不会更新，下次检查会把期间累计的增加量合并后再通知（Discord 不受影响，照常每条发）；
  期间如果人数又跌回基线以下（被踢），则按减少处理，不通知。
- 人数来自 Discord 的 `approximate_member_count`，是官方给出的近似值，会有几分钟的缓存延迟，属正常现象。

**Q：为什么总人数减少了不通知？**
- 人数减少代表有人被踢/退出，并不代表邀请开放，没有提醒价值；脚本会悄悄把基线更新为新的更小值，之后从新基线重新判断「增加」。

**Q：定时任务没有按时运行？**
- GitHub 对定时任务（schedule）有一定延迟，尤其在整点等高峰期，延迟几分钟是正常的。
- 长期没有任何提交活动的仓库，GitHub 可能会暂停其定时任务；偶尔手动跑一次即可。

**Q：怎么知道脚本有没有在正常跑？**
- 两种办法：
  1. 打开仓库的 **Actions** 页面，每次运行都会有一条记录，**绿勾**就是成功（这是最权威的方式）。
  2. 看**每日心跳**通知 `✅ Elysian 监控正常运行中`——每 24 小时一条，Discord 一定会收到，微信在还有额度时也会收到。
- 注意：总人数没有变化时，脚本不会提交也不会发通知，所以**仓库首页的提交历史不会变化**，这是正常的。

---

## 📄 许可证

本项目仅供学习与个人使用。
