#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Elysian Horizon Discord 邀请码人数监控脚本
==========================================

这个脚本会定期查询 Discord 邀请码对应服务器的总人数，只在【总人数增加】时
通过 Server酱（Server Chan）向微信推送通知，用来判断邀请是不是真的开放了。

为什么只看人数增加？
    Discord 邀请接口里的 guild.features / INVITES_DISABLED 并不可靠：
    管理员把「关闭邀请」改成「暂停邀请」时，接口就可能不再返回 INVITES_DISABLED，
    看起来像「开放」，但实际上仍然没人能加入，按状态推送只会误报。
    真正可靠的信号是服务器总人数（approximate_member_count）：
    - 总人数增加 -> 真的有人进来了，邀请确实开放 -> 发通知；
    - 总人数减少 -> 有人被踢/退出，不代表开放 -> 不通知，只更新基线；
    - 在线人数只在通知正文里展示，不触发通知。

通知渠道（两个渠道可以同时开启，互不影响）：
1. Discord Webhook（不限量，推荐）：配置环境变量 / Secret ``DISCORD_WEBHOOK_URL`` 后，
   每条通知都会发到这个 Webhook，不受每天 5 条的限制。
2. 微信 Server酱（保留原有渠道）：配置 ``SERVERCHAN_SENDKEY`` 后继续推送；
   免费版每天最多成功 5 条，额度用完/发送失败时基线不会更新，下次检查合并补发。

通知规则：
- 总人数增加                     -> 「📈 Elysian 人数增加了 +N」（两个渠道都发）
- 每隔 HEARTBEAT_INTERVAL_HOURS  -> 「✅ Elysian 监控正常运行中」心跳
- 总人数减少 / 只有在线人数变化 / 邀请接口状态变化 -> 都不通知

这个脚本被设计为在 GitHub Actions 里每 10 分钟运行一次。因为 GitHub Actions
的运行环境是「一次性」的（每次跑完就销毁），所以我们把状态保存到仓库里的
state.json 文件中，并自动提交（commit）回仓库，这样下一次运行时就能读到上一次
的状态了。
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import requests


# ---------------------------------------------------------------------------
# 配置区：这些值你一般不需要改，如有需要可以通过环境变量覆盖。
# ---------------------------------------------------------------------------

# 要监控的 Discord 邀请码（就是邀请链接 https://discord.gg/XXXX 里的 XXXX 部分）。
INVITE_CODE = os.environ.get("INVITE_CODE", "elysianhorizon")

# Server酱 的 SendKey，从环境变量读取（在 GitHub Secrets 里配置为 SERVERCHAN_SENDKEY）。
SERVERCHAN_SENDKEY = os.environ.get("SERVERCHAN_SENDKEY", "")

# Discord Webhook 地址（不限量推送渠道）。在 Discord 频道设置 → 整合 → Webhook 里创建，
# 把完整 URL 配到 GitHub Secrets 的 DISCORD_WEBHOOK_URL；留空则只使用 Server酱。
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

# 保存状态的文件名。
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

# 「心跳」通知的间隔（小时）。每隔这么久发一条「监控正常运行中」的微信，
# 让你即使没有人数变化也能确认脚本还活着。设为 0 可关闭心跳。
HEARTBEAT_INTERVAL_HOURS = float(os.environ.get("HEARTBEAT_INTERVAL_HOURS", "24"))

# 每天最多成功发送多少条通知。Server酱免费版限制为 5 条/天；设为 0 表示不限制。
DAILY_NOTIFY_LIMIT = int(os.environ.get("DAILY_NOTIFY_LIMIT", "5"))

# 两次「人数增加」通知之间的最小间隔（分钟）。默认 0：只要检测到总人数增加就尝试通知
# （实际仍受 DAILY_NOTIFY_LIMIT 限制，免费版每天最多成功发 5 条）。
# 如果不想短时间内连续收到多条，可以设成例如 60（至少间隔 1 小时，期间增加量会合并）。
MEMBER_NOTIFY_INTERVAL_MINUTES = int(os.environ.get("MEMBER_NOTIFY_INTERVAL_MINUTES", "0"))

# 心跳 / 人数通知里的时间按北京时间显示（Server酱 的每日额度也是按北京时间重置）。
BEIJING_TZ = timezone(timedelta(hours=8))

# 是否由脚本自己负责和 git 远端同步、提交并推送 state.json。
# 在 GitHub Actions 里默认开启（解决多个运行交接时 checkout 过旧、state.json 冲突的问题）；
# 本地调试时默认关闭，避免误改本地仓库。可用环境变量 GIT_SYNC=1/0 强制开关。
GIT_SYNC = os.environ.get("GIT_SYNC", "1" if os.environ.get("GITHUB_ACTIONS") == "true" else "0") == "1"

# Discord API 地址。with_counts=true 让接口顺便返回服务器的在线/成员人数。
DISCORD_API_URL = f"https://discord.com/api/v10/invites/{INVITE_CODE}?with_counts=true"

# Discord 要求请求里必须带 User-Agent，否则可能会被拒绝。
REQUEST_HEADERS = {
    "User-Agent": "ElysianWatcher/1.0 (+https://github.com/cyanusay/elysian-watcher)"
}


# ---------------------------------------------------------------------------
# 状态读写：把监控状态保存到本地 JSON 文件，方便跨次运行对比。
# ---------------------------------------------------------------------------

def default_state():
    """返回一份初始状态（也用于兼容旧版本 state.json 里缺失的字段）。"""
    return {
        "notified_member_count": None,    # 微信渠道：上次确认/通知过的总人数基线
        "discord_member_count": None,     # Discord Webhook 渠道：上次确认/通知过的总人数基线
        "notified_presence_count": None,  # 上次确认/通知时的在线人数（仅展示用，不触发通知）
        "last_member_notify_at": None,    # 上次发送「人数增加」通知的时间（任一渠道成功）
        "last_heartbeat": None,           # 上次发送心跳通知的时间
        "notify_day": None,               # 微信额度统计对应的北京时间日期 YYYY-MM-DD
        "notify_day_sent": 0,             # 微信当天已成功发送的通知条数
    }


def load_state():
    """读取上一次保存的状态。

    如果文件不存在（比如第一次运行），就返回初始状态。
    如果文件损坏（例如曾经出现过 git 冲突标记），则打印警告并回退到初始状态，
    保证脚本不会因为一份坏掉的 state.json 而直接崩溃。
    """
    state = default_state()
    if not os.path.exists(STATE_FILE):
        return state

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise ValueError("state.json 内容不是 JSON 对象")
    except (OSError, ValueError) as e:
        print(f"[警告] 读取 {STATE_FILE} 失败（{e}），本次使用默认状态继续。")
        return state

    # 只保留当前版本用到的字段，旧版本遗留的 status / open_since 等字段自动丢弃。
    for key in state:
        if key in loaded:
            state[key] = loaded[key]
    return state


def save_state(state):
    """把最新状态写回 JSON 文件。"""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"[状态] 已保存到 {STATE_FILE}: {state}")


# ---------------------------------------------------------------------------
# Git 同步：在 GitHub Actions 里防止 state.json 冲突（之前导致工作流失败的原因）。
# ---------------------------------------------------------------------------

def run_git(*args, extra_env=None):
    """执行一条 git 命令，返回 CompletedProcess；无法执行时返回 None。"""
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    try:
        return subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except OSError as e:
        print(f"[git] 无法执行 git: {e}")
        return None


def sync_repo_from_remote():
    """每次检查前把本地 state.json 对齐到远端最新，并清理遗留的变基 / 合并状态。

    背景：一次运行刚结束时推送了 state.json，下一轮运行的 checkout 可能拿到的是
    旧提交；两边各自提交 state.json 就会在 git pull --rebase 时冲突。每次检查前
    先 fetch 并（在没有本地未推送提交、工作区干净时）reset 到 origin/main 即可避免。
    """
    if not GIT_SYNC:
        return

    # 先判断是否存在上一次遗留的未完成变基 / 合并（冲突标记绝对不能留着）。
    def git_path_exists(rel):
        p = run_git("rev-parse", "--git-path", rel)
        return p is not None and p.returncode == 0 and os.path.exists(p.stdout.strip())

    in_progress = (
        git_path_exists("rebase-merge")
        or git_path_exists("rebase-apply")
        or git_path_exists("MERGE_HEAD")
    )

    # 清理上一次可能残留的变基 / 合并冲突状态。
    run_git("rebase", "--abort")
    run_git("merge", "--abort")

    fetch = run_git("fetch", "origin", "main")
    if fetch is None or fetch.returncode != 0:
        print("[git] 拉取远端失败，本轮先用当前本地版本继续。")
        return

    if in_progress:
        # 之前中途留下的变基 / 合并：本地提交处于半冲突状态，直接丢弃，回到远端最新状态。
        reset = run_git("reset", "--hard", "origin/main")
        if reset is not None and reset.returncode == 0:
            print("[git] 检测到上次遗留的变基/合并状态，已中止并恢复到 origin/main。")
        return

    status = run_git("status", "--porcelain")
    ahead = run_git("rev-list", "--count", "origin/main..HEAD")
    if (
        status is not None
        and ahead is not None
        and status.stdout.strip() == ""
        and ahead.stdout.strip() == "0"
    ):
        reset = run_git("reset", "--hard", "origin/main")
        if reset is not None and reset.returncode == 0:
            print(f"[git] 已对齐到 origin/main 最新提交（{run_git('rev-parse', '--short', 'HEAD').stdout.strip()}）。")
    else:
        print("[git] 本地有未提交或未推送的内容，跳过强制对齐。")


def commit_and_push_state():
    """提交并推送 state.json。推送被拒时 fetch + rebase 重试，state.json 冲突以本地为准。"""
    if not GIT_SYNC:
        return

    add = run_git("add", STATE_FILE)
    if add is None or add.returncode != 0:
        print("[git] git add state.json 失败，跳过提交。")
        return

    diff = run_git("diff", "--cached", "--quiet")
    if diff is None or diff.returncode == 0:
        print("[git] 状态没有变化，无需提交。")
        return

    commit = run_git("commit", "-m", "chore: 更新邀请码监控状态 [skip ci]")
    if commit is None or commit.returncode != 0:
        detail = (commit.stderr or commit.stdout).strip()[:300] if commit else ""
        print(f"[git] 提交 state.json 失败: {detail}")
        return

    for attempt in range(1, 6):
        push = run_git("push", "origin", "HEAD:main")
        if push is not None and push.returncode == 0:
            print("[git] state.json 已推送到远端。")
            return
        print(f"[git] 推送失败，第 {attempt} 次重试...")
        run_git("fetch", "origin", "main")
        rebase = run_git("rebase", "origin/main")
        if rebase is None or rebase.returncode != 0:
            # 变基冲突：state.json 以本地刚写入的状态为准。
            # 变基过程中 --theirs 指的是正在被应用的本地提交。
            print("[git] 变基冲突，state.json 以本地刚写入的最新状态为准。")
            run_git("checkout", "--theirs", "state.json")
            run_git("add", "state.json")
            # 用 true 作为编辑器，避免环境里 GIT_EDITOR=false 之类的设置让 --continue 失败。
            cont = run_git(
                "-c", "core.editor=true", "rebase", "--continue",
                extra_env={"GIT_EDITOR": "true", "EDITOR": "true"},
            )
            if cont is None or cont.returncode != 0:
                run_git("rebase", "--abort")
        time.sleep(attempt * 2)

    # 重试多次仍失败：清理变基状态，保留本地提交，下一次检查会继续尝试推送。
    run_git("rebase", "--abort")
    print("[git] 警告：state.json 推送失败，将在下次检查时继续尝试。")


def finish(state):
    """保存状态，并在 Actions 里提交推送回仓库。"""
    save_state(state)
    commit_and_push_state()


# ---------------------------------------------------------------------------
# 核心：查询 Discord 邀请码当前状态和人数。
# ---------------------------------------------------------------------------

def fetch_invite():
    """查询 Discord 邀请码接口，拿到服务器总人数 / 在线人数。

    返回一个字典：
        {
            "status": "open" / "paused" / "unknown",  # 仅用于日志，不用于通知判断
            "member_count": int 或 None,    # approximate_member_count 总人数
            "presence_count": int 或 None,  # approximate_presence_count 在线人数
        }

    说明：
        - 通知判断只看 member_count 是否增加；status（features 里有没有
          INVITES_DISABLED）仅打印日志参考，不再用于触发任何推送。
        - HTTP 404 / 410（邀请失效）        -> paused，人数返回 None，本轮跳过人数判断
        - 网络异常、429、5xx 等临时故障     -> unknown（保持原状态，本轮跳过）
    """
    empty = {"status": "unknown", "member_count": None, "presence_count": None}
    try:
        resp = requests.get(DISCORD_API_URL, headers=REQUEST_HEADERS, timeout=15)
    except requests.RequestException as e:
        print(f"[警告] 请求 Discord API 失败: {e}")
        return empty

    print(f"[查询] HTTP 状态码: {resp.status_code}")

    if resp.status_code in (404, 410):
        print(f"[查询] 邀请不可用(状态码 {resp.status_code}) -> 暂停(paused)")
        return {"status": "paused", "member_count": None, "presence_count": None}

    if resp.status_code != 200:
        # 429（限流）、5xx 等属于临时故障，不能当作「暂停」。
        print(f"[警告] Discord API 返回临时错误状态码 {resp.status_code}，本轮跳过。")
        return empty

    try:
        data = resp.json()
    except ValueError:
        print("[警告] 响应不是合法 JSON，本轮跳过。")
        return empty

    # 正常的邀请数据里 "code" 等于邀请码本身，并且包含 guild 信息；
    # 错误响应里 "code" 是一个数字错误码。先确认这是一份正常的邀请数据。
    if not isinstance(data, dict) or (data.get("code") != INVITE_CODE and "guild" not in data):
        print(f"[警告] 返回 200 但内容异常，本轮跳过: {str(data)[:200]}")
        return empty

    # 通过 with_counts=true 拿到的人数（Discord 官方标注为近似值，会有少量缓存延迟）。
    member_count = data.get("approximate_member_count")
    presence_count = data.get("approximate_presence_count")
    member_count = member_count if isinstance(member_count, int) and not isinstance(member_count, bool) else None
    presence_count = presence_count if isinstance(presence_count, int) and not isinstance(presence_count, bool) else None

    if member_count is not None:
        print(f"[查询] 总人数: {member_count:,}，在线: {presence_count if presence_count is not None else '未知'}")
    else:
        print("[警告] 响应里没有 approximate_member_count，无法获取人数。")

    # features 里是否含 INVITES_DISABLED 只打印日志参考，不用于通知判断。
    features = data.get("guild", {}).get("features", []) or []
    status = "paused" if "INVITES_DISABLED" in features else "open"
    print(f"[查询] 接口 features 状态: {status}（仅供参考，通知只看总人数是否增加）")

    return {"status": status, "member_count": member_count, "presence_count": presence_count}


# ---------------------------------------------------------------------------
# 通知渠道 1：Discord Webhook（不限量）。
# ---------------------------------------------------------------------------

def send_discord(title, content=""):
    """通过 Discord Webhook 发送消息（不限量推送渠道）。

    Discord Webhook 成功时返回 HTTP 204；失败返回 False（不抛异常）。
    注意：不打印完整 Webhook URL，避免密钥泄露到 Actions 日志里。
    """
    if not DISCORD_WEBHOOK_URL:
        print("[错误] 未配置 DISCORD_WEBHOOK_URL，无法发送 Discord 通知。")
        return False

    text = f"**{title}**\n{content}" if content else f"**{title}**"
    payload = {
        "username": "Elysian Watcher",
        "content": text[:2000],  # Discord 单条消息上限 2000 字符
        "allowed_mentions": {"parse": []},  # 不 @任何人
    }
    try:
        resp = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=15)
    except requests.RequestException as e:
        print(f"[错误] 发送 Discord 通知请求失败: {e}")
        return False

    if resp.status_code in (200, 204):
        print(f"[通知][Discord] 发送成功: {title}")
        return True

    print(f"[错误][Discord] 通知发送失败: HTTP {resp.status_code} {resp.text[:200]}")
    return False


# ---------------------------------------------------------------------------
# 通知渠道 2：微信 Server酱（保留原有渠道，每天 5 条额度）。
# ---------------------------------------------------------------------------

def send_serverchan(title, content=""):
    """通过 Server酱（Server Chan Turbo）发送微信服务通知。

    参数：
        title    通知标题（微信里看到的主标题）。
        content  通知正文，支持 Markdown。

    Server酱 的接口地址是 https://sctapi.ftqq.com/<SendKey>.send
    成功返回 True，失败返回 False（不会抛异常，避免一次通知失败导致整个任务报错）。
    """
    if not SERVERCHAN_SENDKEY:
        print("[错误] 未配置 SERVERCHAN_SENDKEY，无法发送通知。")
        return False

    url = f"https://sctapi.ftqq.com/{SERVERCHAN_SENDKEY}.send"
    payload = {"title": title, "desp": content}

    try:
        resp = requests.post(url, data=payload, timeout=15)
        result = resp.json()
    except requests.RequestException as e:
        print(f"[错误] 发送通知请求失败: {e}")
        return False
    except ValueError:
        print(f"[错误] 通知接口返回非 JSON: {resp.text[:200]}")
        return False

    # Server酱 成功时返回 {"code": 0, ...}
    if isinstance(result, dict) and result.get("code") == 0:
        print(f"[通知] 发送成功: {title}")
        return True

    print(f"[错误] 通知发送失败: {result}")
    return False


# ---------------------------------------------------------------------------
# 文案格式化小工具。
# ---------------------------------------------------------------------------

def counts_line(member_count, presence_count):
    parts = []
    if member_count is not None:
        parts.append(f"总人数 {member_count:,}")
    if presence_count is not None:
        parts.append(f"在线 {presence_count:,}")
    return " / ".join(parts) if parts else "暂时获取不到"


# ---------------------------------------------------------------------------
# 主流程：把上面的部件组合起来。
# ---------------------------------------------------------------------------

def build_increase_message(old_member, new_member, presence_count, now):
    """构造「人数增加」通知的标题和正文（两个渠道共用同一份内容）。"""
    delta = new_member - old_member
    beijing_now = now.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M")
    title = f"📈 Elysian 人数增加了 +{delta:,}"
    lines = [
        f"总人数：{old_member:,} → {new_member:,}（+{delta:,}）📈",
        f"在线人数：{presence_count:,}" if presence_count is not None else "在线人数：暂时获取不到",
        f"检测时间：{beijing_now}（北京时间）",
        f"链接: https://discord.gg/{INVITE_CODE}",
    ]
    return title, "\n\n".join(lines)


def main():
    # 当前时间（统一用 UTC 做比较，展示给用户时再换算成北京时间）。
    now = datetime.now(timezone.utc)

    # 1. 读取旧状态（在 Actions 里先从远端同步最新 state.json，并清理遗留冲突）。
    sync_repo_from_remote()
    state = load_state()
    print(f"[状态] 读取到旧状态: {state}")

    # 2. 查询服务器人数。
    info = fetch_invite()
    if info["status"] == "unknown":
        print("[判断] 本轮查询失败（网络或 Discord 临时故障），保持原状态不变，下次检查再试。")
        return

    member_count = info["member_count"]
    presence_count = info["presence_count"]

    discord_on = bool(DISCORD_WEBHOOK_URL)
    wechat_on = bool(SERVERCHAN_SENDKEY)
    print(f"[渠道] Discord Webhook: {'已配置（不限量）' if discord_on else '未配置'}；"
          f"微信 Server酱: {'已配置（每天 %d 条额度）' % DAILY_NOTIFY_LIMIT if wechat_on else '未配置'}")
    if not discord_on and not wechat_on:
        print("[警告] 没有配置任何推送渠道，本轮只更新状态、不会发送通知。")

    # 3. 微信额度控制（只统计 Server酱 成功发送的条数；Discord 不限量、不占额度）。
    today = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")

    def sent_today():
        if state.get("notify_day") != today:
            return 0
        try:
            return int(state.get("notify_day_sent") or 0)
        except (TypeError, ValueError):
            return 0

    def wechat_has_quota():
        return DAILY_NOTIFY_LIMIT <= 0 or sent_today() < DAILY_NOTIFY_LIMIT

    def record_wechat_sent():
        if state.get("notify_day") != today:
            state["notify_day"] = today
            state["notify_day_sent"] = 0
        state["notify_day_sent"] = int(state.get("notify_day_sent") or 0) + 1
        print(f"[额度] 微信今日已发送 {state['notify_day_sent']}/{DAILY_NOTIFY_LIMIT} 条。")

    # 4. 初始化各渠道的人数基线（第一次运行/第一次启用某渠道时只记录基线，不发通知）。
    if member_count is not None:
        if wechat_on and state.get("notified_member_count") is None:
            state["notified_member_count"] = member_count
            state["notified_presence_count"] = presence_count
            state["last_member_notify_at"] = None
            print(f"[人数][微信] 首次记录人数基线：{counts_line(member_count, presence_count)}（不发送通知）")
        if discord_on and state.get("discord_member_count") is None:
            # 第一次启用 Discord：沿用现有的人数基线（微信基线或当前人数），避免重复/漏报。
            inherited = state.get("notified_member_count")
            state["discord_member_count"] = inherited if inherited is not None else member_count
            print(f"[人数][Discord] 首次记录人数基线：{state['discord_member_count']:,}（不发送通知）")

    # 增加通知的冷却判断（默认 0 分钟 = 不冷却，检测到增加就立刻通知）。
    last_at = state.get("last_member_notify_at")
    elapsed_minutes = None
    if last_at:
        try:
            elapsed_minutes = (now - datetime.fromisoformat(last_at)).total_seconds() / 60.0
        except ValueError:
            elapsed_minutes = None
    cooldown_ok = (
        elapsed_minutes is None
        or MEMBER_NOTIFY_INTERVAL_MINUTES <= 0
        or elapsed_minutes >= MEMBER_NOTIFY_INTERVAL_MINUTES
    )

    # 5. 核心判断：只看【总人数】是否增加，各渠道按自己的基线独立记账。
    any_increase_sent = False

    if member_count is None:
        print("[人数] 本轮没有拿到总人数（邀请可能已失效），跳过人数判断。")
    else:
        # ---------- Discord Webhook（不限量渠道，优先，不占微信额度） ----------
        if discord_on:
            base = state.get("discord_member_count")
            if base is None:
                state["discord_member_count"] = member_count
                print(f"[人数][Discord] 记录人数基线：{member_count:,}（不发送通知）")
            elif member_count < base:
                # 人数减少 = 有人被踢/退出，不代表开放，不通知，只把基线降下来。
                print(f"[人数][Discord] 总人数减少：{base:,} → {member_count:,}（{member_count - base:+,}），不通知，更新基线。")
                state["discord_member_count"] = member_count
            elif member_count > base:
                delta = member_count - base
                if not cooldown_ok:
                    print(f"[人数][Discord] 总人数增加了 +{delta:,}，但距上次人数通知仅 {elapsed_minutes:.1f} 分钟"
                          f"（冷却 {MEMBER_NOTIFY_INTERVAL_MINUTES} 分钟），稍后合并通知。")
                else:
                    title, content = build_increase_message(base, member_count, presence_count, now)
                    if send_discord(title, content):
                        state["discord_member_count"] = member_count
                        any_increase_sent = True
                    else:
                        print("[人数][Discord] 发送失败，保留基线，下次检查会重试。")
            else:
                print(f"[人数][Discord] 总人数没有变化（{member_count:,}），无需通知。")

        # ---------- 微信 Server酱（保留原有渠道，受每天 5 条额度限制） ----------
        if wechat_on:
            base = state.get("notified_member_count")
            if base is None:
                state["notified_member_count"] = member_count
                print(f"[人数][微信] 记录人数基线：{member_count:,}（不发送通知）")
            elif member_count < base:
                print(f"[人数][微信] 总人数减少：{base:,} → {member_count:,}（{member_count - base:+,}），不通知，更新基线。")
                state["notified_member_count"] = member_count
            elif member_count > base:
                delta = member_count - base
                if not cooldown_ok:
                    print(f"[人数][微信] 总人数增加了 +{delta:,}，但距上次人数通知仅 {elapsed_minutes:.1f} 分钟"
                          f"（冷却 {MEMBER_NOTIFY_INTERVAL_MINUTES} 分钟），稍后合并通知。")
                elif not wechat_has_quota():
                    print(f"[人数][微信] 总人数增加了 +{delta:,}，但今日微信额度已用完"
                          f"（{sent_today()}/{DAILY_NOTIFY_LIMIT}），保留基线，留到下次补发。")
                else:
                    title, content = build_increase_message(base, member_count, presence_count, now)
                    if send_serverchan(title, content):
                        record_wechat_sent()
                        state["notified_member_count"] = member_count
                        any_increase_sent = True
                    else:
                        print("[人数][微信] 发送失败，保留基线，下次检查会重试。")
            else:
                print(f"[人数][微信] 总人数没有变化（{member_count:,}），无需通知。")

        if any_increase_sent:
            state["last_member_notify_at"] = now.isoformat()
            state["notified_presence_count"] = presence_count

    # 6. 心跳：每隔 HEARTBEAT_INTERVAL_HOURS 小时发一条「监控正常」通知，
    #    优先级低于人数增加通知；微信只使用当天剩余的额度。
    if HEARTBEAT_INTERVAL_HOURS > 0:
        last_heartbeat = state.get("last_heartbeat")
        if last_heartbeat:
            try:
                hb_elapsed = (now - datetime.fromisoformat(last_heartbeat)).total_seconds() / 3600.0
            except ValueError:
                hb_elapsed = HEARTBEAT_INTERVAL_HOURS
        else:
            hb_elapsed = HEARTBEAT_INTERVAL_HOURS  # 触发首次心跳
        if hb_elapsed >= HEARTBEAT_INTERVAL_HOURS:
            print("[心跳] 距上次心跳已满间隔，排队发送「监控正常」通知。")
            hb_title = "✅ Elysian 监控正常运行中"
            hb_content = (
                "脚本运行正常。\n\n"
                f"当前人数：{counts_line(member_count, presence_count)}\n\n"
                f"（这是每 {HEARTBEAT_INTERVAL_HOURS:.0f} 小时一次的例行心跳，"
                "用于确认监控还活着，无需理会）"
            )
            hb_sent = False
            if discord_on and send_discord(hb_title, hb_content):
                hb_sent = True
            if wechat_on:
                if wechat_has_quota():
                    if send_serverchan(hb_title, hb_content):
                        record_wechat_sent()
                        hb_sent = True
                else:
                    print(f"[心跳][微信] 今日微信额度已用完（{sent_today()}/{DAILY_NOTIFY_LIMIT}），本次心跳只走 Discord。")
            if hb_sent:
                state["last_heartbeat"] = now.isoformat()
            else:
                print("[心跳] 所有渠道均未发送成功，保留原心跳时间，下次检查重试。")

    # 7. 保存最新状态（在 Actions 里会顺便提交并推送回仓库）。
    finish(state)


if __name__ == "__main__":
    # 用 try/except 包一层，保证脚本异常时以非 0 退出码结束，便于在 Actions 里发现问题。
    try:
        main()
    except Exception as e:  # noqa: BLE001 - 这里有意捕获所有异常并打印
        print(f"[致命错误] 脚本运行出错: {e}")
        sys.exit(1)
