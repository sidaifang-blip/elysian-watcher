#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Elysian Horizon Discord 邀请码监控脚本
=====================================

这个脚本会定期检查指定的 Discord 邀请码（默认是 ``elysianhorizon``）当前
是处于「开放」还是「暂停」状态，同时记录服务器的总人数 / 在线人数，并在
需要时通过 Server酱（Server Chan）向你的微信推送通知。

通知规则：
- 邀请从「暂停」变为「开放」     -> 「🚨 Elysian Horizon开放了！」+ 纯链接通知
- 仍然开放且已满提醒间隔         -> 「⚠️ Elysian Horizon仍然开放中」
- 总人数 / 在线人数有变化         -> 「📊 Elysian 人数变化」（默认最多每 12 小时一条）
- 每隔 HEARTBEAT_INTERVAL_HOURS   -> 「✅ Elysian 监控正常运行中」心跳

关于 Server酱 的每日额度：
    Server酱免费版每天最多成功发送 5 条消息。为了避免额度被日常提醒用光、
    导致真正重要的「开放了」通知发不出去，脚本内置了一个每日额度控制：
    - 邀请暂停时，预留 OPEN_ALERT_RESERVE 条额度给「开放了 + 纯链接」通知；
    - 人数变化通知默认最多每 12 小时发一条（期间的变化会合并成一条）；
    - 额度不足或发送失败时，通知不会丢失，下次检查会自动补发（状态里会
      保留「尚未通知」的标记）。

这个脚本被设计为在 GitHub Actions 里每 10 分钟运行一次。因为 GitHub Actions
的运行环境是「一次性」的（每次跑完就销毁），所以我们把状态保存到仓库里的
state.json 文件中，并在 workflow 里把它提交（commit）回仓库，这样下一次运行
时就能读到上一次的状态了。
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

# 保存状态的文件名。
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

# 「仍然开放」提醒的间隔（分钟）。默认 720 分钟（12 小时），配合 Server酱
# 免费版每天 5 条的额度；开放后每隔这么久再提醒一次，直到关闭为止。
REMIND_AFTER_MINUTES = int(os.environ.get("REMIND_AFTER_MINUTES", "720"))

# 「心跳」通知的间隔（小时）。每隔这么久发一条「监控正常运行中」的微信，
# 让你即使状态没变化也能确认脚本还活着。设为 0 可关闭心跳。
HEARTBEAT_INTERVAL_HOURS = float(os.environ.get("HEARTBEAT_INTERVAL_HOURS", "24"))

# 每天最多成功发送多少条通知。Server酱免费版限制为 5 条/天；设为 0 表示不限制。
DAILY_NOTIFY_LIMIT = int(os.environ.get("DAILY_NOTIFY_LIMIT", "5"))

# 邀请暂停时，为「开放了 + 纯链接」两条通知预留的额度（条）。
OPEN_ALERT_RESERVE = int(os.environ.get("OPEN_ALERT_RESERVE", "2"))

# 人数变化通知的最小间隔（分钟）。默认 720 分钟（12 小时）：期间人数再怎么变，
# 都会合并成一条「从 A 变成 B」的通知，不会把每天 5 条的额度瞬间用光。
# 设为 0 表示只要人数有变化就尝试通知（会受 DAILY_NOTIFY_LIMIT 限制）。
MEMBER_NOTIFY_INTERVAL_MINUTES = int(os.environ.get("MEMBER_NOTIFY_INTERVAL_MINUTES", "720"))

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
        "status": "paused",              # "paused"（暂停）或 "open"（开放）
        "open_since": None,              # 最近一次变为开放的时间
        "notified_open": False,          # 是否已经发出「开放了」通知
        "last_remind_at": None,          # 上次发送「仍然开放」提醒的时间
        "last_heartbeat": None,          # 上次发送心跳通知的时间
        # ---- 以下为人数监控相关字段 ----
        "notified_member_count": None,   # 上次通知（或初始基线）里的总人数
        "notified_presence_count": None,  # 上次通知（或初始基线）里的在线人数
        "last_member_notify_at": None,   # 上次发送人数变化通知的时间
        "pending_open_link": False,      # 「开放了」之后附带的纯链接通知是否还没发出
        "notify_day": None,              # 额度统计对应的北京时间日期 YYYY-MM-DD
        "notify_day_sent": 0,            # 当天已成功发送的通知条数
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

    state.update(loaded)
    if state.get("status") not in ("open", "paused"):
        state["status"] = "paused"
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
    """查询 Discord 邀请码当前状态和服务器人数。

    返回一个字典：
        {
            "status": "open" / "paused" / "unknown",
            "member_count": int 或 None,    # approximate_member_count 总人数
            "presence_count": int 或 None,  # approximate_presence_count 在线人数
        }

    判断逻辑（重点）：
        - Discord 在暂停邀请（Pause Invites）时，接口**仍然返回 HTTP 200** 并带有
          完整的服务器数据，所以**不能只看状态码**！真正的暂停标志是
          guild.features 数组里是否包含 "INVITES_DISABLED"。
        - HTTP 200 且没有 INVITES_DISABLED  -> open（开放）
        - HTTP 200 且含有 INVITES_DISABLED  -> paused（暂停）
        - HTTP 404 / 410（邀请失效）        -> paused（暂停）
        - 网络异常、429、5xx 等临时故障     -> unknown（保持原状态，本轮跳过）
          这样一次网络抖动不会被误判成「暂停」，避免下一次检查重复发送开放通知。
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

    # 关键：检查服务器是否开启了「暂停邀请」。
    features = data.get("guild", {}).get("features", []) or []
    if "INVITES_DISABLED" in features:
        print("[查询] 检测到 INVITES_DISABLED -> 邀请已暂停(paused)")
        status = "paused"
    else:
        print("[查询] 邀请有效且未暂停 -> 开放(open)")
        status = "open"

    return {"status": status, "member_count": member_count, "presence_count": presence_count}


# ---------------------------------------------------------------------------
# 通知：通过 Server酱 推送微信通知。
# ---------------------------------------------------------------------------

def send_notification(title, content=""):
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

def status_cn(status):
    return "开放中 ✅" if status == "open" else "暂停中 ⏸️"


def counts_line(member_count, presence_count):
    parts = []
    if member_count is not None:
        parts.append(f"总人数 {member_count:,}")
    if presence_count is not None:
        parts.append(f"在线 {presence_count:,}")
    return " / ".join(parts) if parts else "暂时获取不到"


def format_change(old, new):
    """把人数变化格式化成 '+14' / '-3' / '无变化'。"""
    if old is None or new is None:
        return "未知"
    diff = new - old
    if diff == 0:
        return "无变化"
    return f"{diff:+,}"


def format_interval(minutes):
    if minutes > 0 and minutes % 60 == 0:
        return f"每 {minutes // 60} 小时"
    return f"每 {minutes} 分钟"


# ---------------------------------------------------------------------------
# 主流程：把上面的部件组合起来。
# ---------------------------------------------------------------------------

def main():
    # 当前时间（统一用 UTC 做比较，展示给用户时再换算成北京时间）。
    now = datetime.now(timezone.utc)

    # 1. 读取旧状态（在 Actions 里先从远端同步最新 state.json，并清理遗留冲突）。
    sync_repo_from_remote()
    state = load_state()
    print(f"[状态] 读取到旧状态: {state}")

    # 2. 查询当前状态和人数。
    info = fetch_invite()
    if info["status"] == "unknown":
        print("[判断] 本轮查询失败（网络或 Discord 临时故障），保持原状态不变，下次检查再试。")
        return

    current_status = info["status"]
    member_count = info["member_count"]
    presence_count = info["presence_count"]

    # 3. 第一次运行（或从旧版本升级）时，先把当前人数记为基线，不发通知，
    #    否则一升级就会立刻收到一条「从空变成 16 万」的误报。
    if state.get("notified_member_count") is None and member_count is not None:
        state["notified_member_count"] = member_count
        state["notified_presence_count"] = presence_count
        state["last_member_notify_at"] = None
        print(f"[人数] 首次记录人数基线：{counts_line(member_count, presence_count)}（不发送通知）")

    # 4. 更新邀请状态（只改状态字段；通知是否发送成功由下面的步骤单独记录）。
    if current_status == "open":
        if state["status"] != "open":
            print("[判断] 状态变化：暂停 -> 开放，排队发送首次开放通知。")
            state["status"] = "open"
            state["open_since"] = now.isoformat()
            state["notified_open"] = False
            state["last_remind_at"] = None
            state["pending_open_link"] = False
    else:
        if state["status"] != "paused":
            print("[判断] 状态变化：开放 -> 暂停，重置状态。")
        else:
            print("[判断] 仍然暂停。")
        state["status"] = "paused"
        state["open_since"] = None
        state["notified_open"] = False
        state["last_remind_at"] = None
        state["pending_open_link"] = False

    # 5. 准备发送通知。当天额度按北京时间计算；Server酱免费版每天 5 条。
    today = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
    # 邀请暂停时，给「开放了 + 纯链接」预留额度；已经开放时就不需要预留了。
    reserve = 0 if current_status == "open" else max(0, OPEN_ALERT_RESERVE)

    def sent_today():
        if state.get("notify_day") != today:
            return 0
        try:
            return int(state.get("notify_day_sent") or 0)
        except (TypeError, ValueError):
            return 0

    def remaining():
        if DAILY_NOTIFY_LIMIT <= 0:
            return 10 ** 9  # 不限制
        return max(0, DAILY_NOTIFY_LIMIT - sent_today())

    def send_with_budget(title, content="", allow_reserved=False):
        """在当天额度内发送一条通知。额度不足或发送失败都返回 False。"""
        need = 1 if allow_reserved else 1 + reserve
        if remaining() < need:
            print(
                f"[额度] 今日额度不足（已发 {sent_today()}/{DAILY_NOTIFY_LIMIT}，"
                f"需保留 {reserve} 条给开放提醒），暂缓发送: {title}"
            )
            return False
        ok = send_notification(title, content)
        if ok:
            if state.get("notify_day") != today:
                state["notify_day"] = today
                state["notify_day_sent"] = 0
            state["notify_day_sent"] = int(state.get("notify_day_sent") or 0) + 1
            print(f"[额度] 今日已发送 {state['notify_day_sent']}/{DAILY_NOTIFY_LIMIT} 条。")
        return ok

    # (a) 暂停 -> 开放的首次通知（优先级最高，可以使用预留额度）。
    if current_status == "open" and not state.get("notified_open"):
        if not send_with_budget(
            "🚨 Elysian Horizon开放了！",
            f"Discord 邀请码 `{INVITE_CODE}` 现在已经开放，赶紧加入！\n\n"
            f"链接: https://discord.gg/{INVITE_CODE}\n\n"
            f"当前人数：{counts_line(member_count, presence_count)}",
            allow_reserved=True,
        ):
            finish(state)
            return
        state["notified_open"] = True
        state["pending_open_link"] = True
        state["last_remind_at"] = now.isoformat()

    # (b) 紧接着单独发一条「纯链接」通知，标题就是链接本身，方便直接长按复制。
    if current_status == "open" and state.get("pending_open_link"):
        if not send_with_budget(f"https://discord.gg/{INVITE_CODE}", "", allow_reserved=True):
            finish(state)
            return
        state["pending_open_link"] = False

    # (c) 人数变化通知：总人数或在线人数与上次通知时的基线不同就触发。
    #     受「最小间隔」和「每日额度」双重限制；没发出去之前基线不会变，
    #     所以期间的所有变化会自动合并到下一次通知里。
    old_member = state.get("notified_member_count")
    old_presence = state.get("notified_presence_count")
    count_changed = (
        (member_count is not None and old_member is not None and member_count != old_member)
        or (presence_count is not None and old_presence is not None and presence_count != old_presence)
    )
    if count_changed:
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
        if not cooldown_ok:
            print(
                f"[人数] 人数有变化，但距上次人数通知仅 {elapsed_minutes:.1f} 分钟"
                f"（至少间隔 {MEMBER_NOTIFY_INTERVAL_MINUTES} 分钟），稍后合并通知。"
            )
        else:
            lines = []
            if member_count is not None:
                if old_member is not None:
                    lines.append(
                        f"总人数：{old_member:,} → {member_count:,}（{format_change(old_member, member_count)}）"
                    )
                else:
                    lines.append(f"总人数：{member_count:,}")
            if presence_count is not None:
                if old_presence is not None:
                    lines.append(
                        f"在线人数：{old_presence:,} → {presence_count:,}（{format_change(old_presence, presence_count)}）"
                    )
                else:
                    lines.append(f"在线人数：{presence_count:,}")
            lines.append(f"当前状态：{status_cn(current_status)}")
            if elapsed_minutes is not None:
                lines.append(f"距上次人数通知：约 {elapsed_minutes / 60.0:.1f} 小时")
            lines.append(f"链接: https://discord.gg/{INVITE_CODE}")
            if not send_with_budget("📊 Elysian 人数变化", "\n\n".join(lines)):
                finish(state)
                return
            if member_count is not None:
                state["notified_member_count"] = member_count
            if presence_count is not None:
                state["notified_presence_count"] = presence_count
            state["last_member_notify_at"] = now.isoformat()

    # (d) 「仍然开放」提醒。
    if current_status == "open" and state.get("notified_open"):
        last_remind_at = state.get("last_remind_at") or state.get("open_since")
        if last_remind_at:
            try:
                remind_elapsed = (now - datetime.fromisoformat(last_remind_at)).total_seconds() / 60.0
            except ValueError:
                remind_elapsed = REMIND_AFTER_MINUTES
            print(f"[判断] 距离上次开放提醒约 {remind_elapsed:.1f} 分钟。")
            if remind_elapsed >= REMIND_AFTER_MINUTES:
                if not send_with_budget(
                    "⚠️ Elysian Horizon仍然开放中",
                    f"Discord 邀请码 `{INVITE_CODE}` 依然处于开放状态，可以加入！\n\n"
                    f"（{format_interval(REMIND_AFTER_MINUTES)}提醒一次，直到关闭为止）\n\n"
                    f"当前人数：{counts_line(member_count, presence_count)}\n\n"
                    f"链接: https://discord.gg/{INVITE_CODE}",
                ):
                    finish(state)
                    return
                state["last_remind_at"] = now.isoformat()

    # (e) 心跳：每隔 HEARTBEAT_INTERVAL_HOURS 小时发一条「监控正常」通知。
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
            if not send_with_budget(
                "✅ Elysian 监控正常运行中",
                f"脚本运行正常。当前邀请状态：**{status_cn(current_status)}**\n\n"
                f"当前人数：{counts_line(member_count, presence_count)}\n\n"
                f"链接: https://discord.gg/{INVITE_CODE}\n\n"
                f"（这是每 {HEARTBEAT_INTERVAL_HOURS:.0f} 小时一次的例行心跳，"
                f"用于确认监控还活着，无需理会）",
            ):
                finish(state)
                return
            state["last_heartbeat"] = now.isoformat()

    # 6. 保存最新状态。
    finish(state)


if __name__ == "__main__":
    # 用 try/except 包一层，保证脚本异常时以非 0 退出码结束，便于在 Actions 里发现问题。
    try:
        main()
    except Exception as e:  # noqa: BLE001 - 这里有意捕获所有异常并打印
        print(f"[致命错误] 脚本运行出错: {e}")
        sys.exit(1)
