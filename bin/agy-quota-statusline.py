#!/usr/bin/env python3
"""Antigravity CLI (agy) 实时配额单行状态栏与本地消耗账本插件。

无参（stdin 管道模式）读取 agy 传入的会话状态 JSON，在同一行实时展示：
- 5 小时滚动窗口剩余额度（进度条、百分比与重置倒计时）
- 周剩余额度（进度条、百分比与重置倒计时）
- 当前输出 token 速度（t/s，活跃生成时高亮实时速率，空闲保留最近一轮速率）
- 当前 Agent 状态、模式、模型名、上下文窗口占用率、缓存命中率与预计消耗价值（USD，支持烧钱预警）
- 节流增量写入本地 SQLite 会话账本（零第三方依赖，不拖慢 300ms 刷新周期）

独立 CLI 子命令（亦可通过短别名 aq 调用）：
- status   [--demo] [--json]
- sessions [--sort cost|tokens|cache|time] [--limit N] [--today|--week] [--model STR] [--demo] [--json]
- daily    [--weeks N] [--model STR] [--demo] [--json]
- weekly   [--limit N] [--model STR] [--demo] [--json]
- monthly  [--limit N] [--model STR] [--demo] [--json]
- sidebar  [--split] [--once] [--interval SEC] [--session ID] [--model STR] [--limit N] [--width N] [--height N] [--demo] [--json]
- open     <SESSION_ID|TITLE> [--dry-run]
- doctor   [--no-bench] [--json]
- export   [--format csv|json] [--table sessions|daily] [--days N] [--model STR] [--output FILE] [--demo]
- --demo / --version / --help

环境变量配置（均为可选）：
- AGY_STATUSLINE_LANG=zh|en         切换标签语言（默认 zh，支持 en）
- AGY_STATUSLINE_DB_PATH=...        自定义 SQLite 账本路径（默认 ~/.local/share/agy-quota-statusline/usage.db，设为 off 禁用）
- AGY_STATUSLINE_BURN_ALERT_USD=5   单会话烧钱红警阈值（USD，默认 5.0）
- AGY_STATUSLINE_DAILY_BUDGET_USD=  每日估算费用预算上限（USD，超限触发红警与进度提示）
- AGY_STATUSLINE_WEEKLY_BUDGET_USD= 每周（近 7 天）估算费用预算上限（USD，超限触发红警与进度提示）
- AGY_STATUSLINE_DUMP=1             将脱敏后的 quota/model/cost/context_window 字段写入 /tmp/agy-quota-debug.json
- AGY_STATUSLINE_STATE_DIR=...      自定义 token 速率与防抖采样缓存目录（默认系统临时目录）
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
import os
import re
import sys
import tempfile
import time
import unicodedata
from typing import Any

__version__ = "0.6.2"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# 标准 ANSI 16 色，自动继承当前终端配色方案（Catppuccin / Tokyo Night / Solarized 等）
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"

FG_GREEN = "\033[32m"
FG_YELLOW = "\033[33m"
FG_MAGENTA = "\033[35m"
FG_CYAN = "\033[36m"
FG_WHITE = "\033[37m"
FG_GRAY = "\033[90m"
FG_BRIGHT_RED = "\033[91m"
FG_BRIGHT_GREEN = "\033[92m"
FG_BRIGHT_YELLOW = "\033[93m"
FG_BRIGHT_CYAN = "\033[96m"

WEEKLY_PATTERNS = ("week", "7d", "7_d", "weekly")
FIVE_HOUR_PATTERNS = ("5h", "5hr", "5_h", "five_hour", "fivehour", "hour", "short", "session", "rolling", "burst")
SIX_HOURS_SECONDS = 6 * 3600


def clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def is_english_mode() -> bool:
    return os.environ.get("AGY_STATUSLINE_LANG", "zh").strip().lower().startswith("en")


def parse_reset_seconds(bucket: dict[str, Any], now_utc: datetime) -> int | None:
    """优先使用 reset_in_seconds，缺失时回退解析 ISO 8601 reset_time。"""
    raw_sec = bucket.get("reset_in_seconds")
    if isinstance(raw_sec, (int, float)):
        return int(raw_sec)

    raw_time = bucket.get("reset_time")
    if isinstance(raw_time, str) and raw_time.strip():
        try:
            iso = raw_time.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int((dt - now_utc).total_seconds())
        except ValueError:
            return None
    return None


def format_duration(seconds: int | None, en: bool = False) -> str:
    """将剩余秒数格式化为紧凑倒计时。"""
    if seconds is None:
        return ""
    if seconds <= 0:
        return "soon" if en else "即将重置"
    if seconds < 60:
        return "<1m"

    total_minutes = seconds // 60
    days, rem_minutes = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem_minutes, 60)

    if days > 0:
        return f"{days}d{hours}h" if hours > 0 else f"{days}d"
    if hours > 0:
        return f"{hours}h{minutes:02d}m" if minutes > 0 else f"{hours}h"
    return f"{minutes}m"


def detect_model_family(model_obj: dict[str, Any] | None) -> str | None:
    """从当前模型标识推断配额所属家族。"""
    if not isinstance(model_obj, dict):
        return None
    text = f"{model_obj.get('id', '')} {model_obj.get('display_name', '')}".lower()
    if "gemini" in text:
        return "gemini"
    if "claude" in text or "anthropic" in text:
        return "claude"
    if "gpt" in text or "openai" in text or "oss" in text:
        return "gpt"
    return None


def bucket_matches_family(bucket_id: str, family: str) -> bool:
    bid = bucket_id.lower()
    if family == "gemini":
        return "gemini" in bid
    # agy 将 Claude / GPT 等第三方模型合并计入 3p-* 额度桶
    is_third_party = bid.startswith("3p")
    if family == "claude":
        return "claude" in bid or "anthropic" in bid or is_third_party
    if family == "gpt":
        return "gpt" in bid or "openai" in bid or "oss" in bid or is_third_party
    return False


def classify_bucket_kind(bucket_id: str, reset_sec: int | None) -> str:
    """判定配额桶属于 5h 窗口、周额度还是未知周期。"""
    bid = bucket_id.lower()
    if any(p in bid for p in WEEKLY_PATTERNS):
        return "weekly"
    if any(p in bid for p in FIVE_HOUR_PATTERNS):
        return "5h"
    if reset_sec is not None:
        if reset_sec <= SIX_HOURS_SECONDS:
            return "5h"
        return "weekly"
    return "other"


def _bucket_sort_key(bucket: dict[str, Any]) -> tuple[int, int, float]:
    disabled_rank = 1 if bucket.get("disabled", False) else 0
    frac = bucket.get("remaining_fraction")
    if isinstance(frac, (int, float)):
        return (disabled_rank, 0, float(frac))
    amt = bucket.get("remaining_amount")
    if isinstance(amt, (int, float)):
        return (disabled_rank, 1, float(amt))
    return (disabled_rank, 2, 1.0)


def select_quota_buckets(
    quota: Any,
    model_obj: dict[str, Any] | None,
    now_utc: datetime,
    fallback_family: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[tuple[str, dict[str, Any]]]]:
    """从 quota 映射中智能提取当前模型的 (5h 桶, 周桶, 其他兜底桶)。"""
    if not isinstance(quota, dict) or not quota:
        return None, None, []

    entries: list[tuple[str, dict[str, Any], int | None]] = []
    for bucket_id, bucket in quota.items():
        if isinstance(bucket, dict):
            entries.append((str(bucket_id), bucket, parse_reset_seconds(bucket, now_utc)))

    if not entries:
        return None, None, []

    family = detect_model_family(model_obj) or fallback_family
    if family:
        matched = [e for e in entries if bucket_matches_family(e[0], family)]
        if matched:
            entries = matched
        else:
            # 未命中当前家族时，严格排除明确属于其他家族的桶，绝不回退错显别家额度
            foreign = [f for f in ("gemini", "claude", "gpt") if f != family]
            entries = [e for e in entries if not any(bucket_matches_family(e[0], f) for f in foreign)]
            if not entries:
                return None, None, []

    five_h: dict[str, Any] | None = None
    weekly: dict[str, Any] | None = None
    others: list[tuple[str, dict[str, Any], int | None]] = []

    for bid, bucket, rsec in entries:
        kind = classify_bucket_kind(bid, rsec)
        enriched = {**bucket, "_id": bid, "_reset_sec": rsec}
        if kind == "5h":
            if five_h is None or _bucket_sort_key(enriched) < _bucket_sort_key(five_h):
                five_h = enriched
        elif kind == "weekly":
            if weekly is None or _bucket_sort_key(enriched) < _bucket_sort_key(weekly):
                weekly = enriched
        else:
            others.append((bid, enriched, rsec))

    # 若未命中明确关键字但恰好有两个候选桶，按重置时间短/长自动拆分 5h 与周额度
    if five_h is None and weekly is None and len(others) >= 2:
        others_sorted = sorted(
            others,
            key=lambda x: x[2] if x[2] is not None else 10**9,
        )
        five_h = others_sorted[0][1]
        weekly = others_sorted[-1][1]
        others = others_sorted[1:-1]

    return five_h, weekly, [(bid, b) for bid, b, _ in others]


def quota_color(pct: float) -> str:
    if pct <= 20.0:
        return FG_BRIGHT_RED
    if pct <= 50.0:
        return FG_BRIGHT_YELLOW
    return FG_BRIGHT_GREEN


def _split_bar_parts(pct: float, width: int = 8) -> tuple[str, str]:
    """将百分比拆分为 (已填充细轨, 未填充底轨)，采用半格精度 (━ / ╸ / ─)。"""
    if width <= 0:
        return "", ""
    pct = clamp(pct, 0.0, 100.0)
    units = int(round(pct / 100.0 * width * 2))
    # 非零极低余量至少保留半格提示，避免与 0% 混淆
    if pct > 0.0 and units == 0:
        units = 1
    full, half = divmod(units, 2)
    filled = "━" * full + ("╸" if half else "")
    empty = "─" * (width - full - half)
    return filled, empty


def render_bar(pct: float, width: int = 8) -> str:
    filled, empty = _split_bar_parts(pct, width=width)
    return f"{filled}{empty}"


def format_bar(pct: float, width: int, color: str) -> str:
    """渲染双色精工细轨进度条：前景为状态色粗线，背景为暗灰细轨。"""
    filled, empty = _split_bar_parts(pct, width=width)
    parts: list[str] = []
    if filled:
        parts.append(f"{color}{filled}{RESET}")
    if empty:
        parts.append(f"{DIM}{FG_GRAY}{empty}{RESET}")
    return "".join(parts)


def format_quota_segment(
    label: str,
    bucket: dict[str, Any] | None,
    bar_width: int,
    show_reset: bool = True,
    en: bool = False,
) -> str:
    if bucket is None:
        return f"{FG_GRAY}{label} --{RESET}"

    if bucket.get("disabled", False):
        disabled_txt = "off" if en else "已停用"
        return f"{FG_GRAY}{label} {disabled_txt}{RESET}"

    rsec = bucket.get("_reset_sec")
    reset_str = format_duration(rsec, en=en) if show_reset else ""
    reset_suffix = f" {FG_GRAY}({reset_str}){RESET}" if reset_str else ""

    frac = bucket.get("remaining_fraction")
    if isinstance(frac, (int, float)):
        pct = clamp(float(frac) * 100.0, 0.0, 100.0)
        color = quota_color(pct)
        pct_text = f"{pct:.0f}%" if pct >= 10 or pct == 0 else f"{pct:.1f}%"
        if bar_width > 0:
            bar = format_bar(pct, width=bar_width, color=color)
            return f"{FG_GRAY}{label}{RESET} {bar} {color}{BOLD}{pct_text}{RESET}{reset_suffix}"
        return f"{FG_GRAY}{label}{RESET} {color}{BOLD}{pct_text}{RESET}{reset_suffix}"

    amt = bucket.get("remaining_amount")
    if isinstance(amt, (int, float)):
        amt_text = str(int(amt)) if float(amt).is_integer() else f"{float(amt):.1f}"
        color = FG_BRIGHT_RED if float(amt) <= 0 else FG_BRIGHT_GREEN
        return f"{FG_GRAY}{label}{RESET} {color}{BOLD}{amt_text}{RESET}{reset_suffix}"

    return f"{FG_GRAY}{label} --{RESET}{reset_suffix}"


def format_state(agent_state: str) -> str:
    s = (agent_state or "idle").lower()
    mapping = {
        "idle": f"{FG_BRIGHT_GREEN}{BOLD}●{RESET}",
        "working": f"{FG_BRIGHT_CYAN}{BOLD}⚙{RESET}",
        "tool_use": f"{FG_MAGENTA}{BOLD}⚙{RESET}",
        "thinking": f"{FG_BRIGHT_YELLOW}{BOLD}◆{RESET}",
        "reviewing": f"{FG_BRIGHT_YELLOW}{BOLD}◆{RESET}",
        "authenticating": f"{FG_YELLOW}{BOLD}…{RESET}",
        "initializing": f"{FG_CYAN}{BOLD}…{RESET}",
        "error": f"{FG_BRIGHT_RED}{BOLD}✕{RESET}",
    }
    return mapping.get(s, f"{FG_WHITE}{BOLD}●{RESET}")


def format_model(model_obj: dict[str, Any] | None, compact: bool = False) -> str:
    if not isinstance(model_obj, dict):
        return ""
    name = str(model_obj.get("display_name") or model_obj.get("id") or "").strip()
    if not name:
        return ""
    if compact:
        name = re.sub(r"\s*\([^)]*\)\s*", "", name).strip()
    return f"{FG_CYAN}{name}{RESET}"


ACTIVE_STATES = frozenset({"working", "thinking", "tool_use", "reviewing"})
MAX_STATE_ENTRIES = 20
LIVE_SPEED_WINDOW_SECONDS = 15.0
IDLE_SPEED_TTL_SECONDS = 900.0
MIN_SAMPLE_DT = 0.1
STREAM_CONTINUITY_SECONDS = 10.0

# 额度防抖与短时丢桶保活参数
QUOTA_GRACE_TTL_SECONDS = 15.0
QUOTA_JITTER_MAX_DELTA = 0.08
QUOTA_JITTER_CONFIRM_SECONDS = 10.0
QUOTA_WINDOW_MATCH_TOLERANCE_SECONDS = 60.0


def extract_output_tokens(ctx_obj: dict[str, Any] | None) -> int | None:
    """提取累计输出 token 数（优先 total_output_tokens，缺失回退 current_usage.output_tokens）。"""
    if not isinstance(ctx_obj, dict):
        return None
    total_out = ctx_obj.get("total_output_tokens")
    if isinstance(total_out, (int, float)) and total_out >= 0:
        return int(total_out)
    cur_usage = ctx_obj.get("current_usage")
    if isinstance(cur_usage, dict):
        out = cur_usage.get("output_tokens")
        if isinstance(out, (int, float)) and out >= 0:
            return int(out)
    return None


def state_file_path() -> str:
    state_dir = os.environ.get("AGY_STATUSLINE_STATE_DIR", "").strip() or tempfile.gettempdir()
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return os.path.join(state_dir, f"agy-quota-statusline-state-{uid}.json")


def load_speed_state(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_speed_state(path: str, state: dict[str, Any]) -> None:
    # 仅保留最近活跃的会话槽位，防止状态文件无限增长
    if len(state) > MAX_STATE_ENTRIES:
        ordered = sorted(
            state.items(),
            key=lambda kv: kv[1].get("updated_at", 0) if isinstance(kv[1], dict) else 0,
            reverse=True,
        )
        state = dict(ordered[:MAX_STATE_ENTRIES])

    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".agy-speed-", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, separators=(",", ":"))
            os.replace(tmp_path, path)
        except OSError:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
    except OSError:
        pass


def compute_output_speed(
    payload: dict[str, Any],
    now_ts: float | None = None,
) -> tuple[float | None, bool]:
    """根据跨次采样的输出 token 增量计算实时输出速度 (tok/s) 与是否处于活跃输出中。"""
    ctx_obj = payload.get("context_window") if isinstance(payload.get("context_window"), dict) else None
    cur_tokens = extract_output_tokens(ctx_obj)
    if cur_tokens is None:
        return None, False

    ts = time.time() if now_ts is None else float(now_ts)
    conv_id = str(payload.get("conversation_id") or payload.get("session_id") or "default").strip() or "default"
    agent_state = str(payload.get("agent_state") or "idle").strip().lower()
    is_active = agent_state in ACTIVE_STATES

    path = state_file_path()
    state = load_speed_state(path)
    slot = state.get(conv_id) if isinstance(state.get(conv_id), dict) else None
    preserved_quota = slot.get("quota_cache") if isinstance(slot, dict) and isinstance(slot.get("quota_cache"), dict) else None
    preserved_family = slot.get("last_family") if isinstance(slot, dict) and isinstance(slot.get("last_family"), str) else None

    if slot is None or not isinstance(slot.get("last_tokens"), (int, float)):
        new_slot: dict[str, Any] = {
            "last_tokens": cur_tokens,
            "last_ts": ts,
            "last_rate": None,
            "rate_ts": None,
            "turn_start_tokens": cur_tokens,
            "turn_start_ts": ts if is_active else None,
            "was_active": is_active,
            "updated_at": ts,
        }
        if preserved_quota is not None:
            new_slot["quota_cache"] = preserved_quota
        if preserved_family is not None:
            new_slot["last_family"] = preserved_family
        state[conv_id] = new_slot
        save_speed_state(path, state)
        return None, False

    last_tokens = slot.get("last_tokens")
    last_ts = slot.get("last_ts")
    last_rate = slot.get("last_rate")
    rate_ts = slot.get("rate_ts")
    turn_start_tokens = slot.get("turn_start_tokens")
    turn_start_ts = slot.get("turn_start_ts")
    was_active = bool(slot.get("was_active", False))

    if not isinstance(last_tokens, (int, float)) or not isinstance(last_ts, (int, float)):
        last_tokens = cur_tokens
        last_ts = ts

    # 会话回滚（/rewind）或清零时重置计数基线，避免负速度
    if cur_tokens < last_tokens:
        reset_slot: dict[str, Any] = {
            "last_tokens": cur_tokens,
            "last_ts": ts,
            "last_rate": None,
            "rate_ts": None,
            "turn_start_tokens": cur_tokens,
            "turn_start_ts": ts if is_active else None,
            "was_active": is_active,
            "updated_at": ts,
        }
        if preserved_quota is not None:
            reset_slot["quota_cache"] = preserved_quota
        if preserved_family is not None:
            reset_slot["last_family"] = preserved_family
        state[conv_id] = reset_slot
        save_speed_state(path, state)
        return None, False

    # 从空闲进入活跃态：标记新一轮生成起点，兼容整轮批量上报场景
    if not was_active and is_active:
        turn_start_tokens = int(last_tokens)
        turn_start_ts = ts

    delta = cur_tokens - int(last_tokens)
    if delta > 0:
        dt_step = ts - float(last_ts)
        computed: float | None = None

        if (
            isinstance(last_rate, (int, float))
            and isinstance(rate_ts, (int, float))
            and 0 <= (ts - float(rate_ts)) <= STREAM_CONTINUITY_SECONDS
            and dt_step >= MIN_SAMPLE_DT
        ):
            # 连续流式采样：采用 EMA 平滑瞬时抖动
            inst = delta / dt_step
            computed = 0.55 * inst + 0.45 * float(last_rate)
        elif (
            isinstance(turn_start_ts, (int, float))
            and isinstance(turn_start_tokens, (int, float))
            and (ts - float(turn_start_ts)) >= MIN_SAMPLE_DT
            and cur_tokens > int(turn_start_tokens)
        ):
            # 首次/批量上报：按本轮起点计算平均输出速度
            computed = (cur_tokens - int(turn_start_tokens)) / (ts - float(turn_start_ts))
        elif MIN_SAMPLE_DT <= dt_step <= 60.0:
            computed = delta / dt_step

        if computed is not None and computed > 0:
            last_rate = round(computed, 2)
            rate_ts = ts

        last_tokens = cur_tokens
        last_ts = ts

    if not is_active:
        turn_start_ts = None
        turn_start_tokens = cur_tokens

    updated_slot: dict[str, Any] = {
        "last_tokens": int(last_tokens),
        "last_ts": float(last_ts),
        "last_rate": last_rate if isinstance(last_rate, (int, float)) else None,
        "rate_ts": float(rate_ts) if isinstance(rate_ts, (int, float)) else None,
        "turn_start_tokens": int(turn_start_tokens) if isinstance(turn_start_tokens, (int, float)) else cur_tokens,
        "turn_start_ts": float(turn_start_ts) if isinstance(turn_start_ts, (int, float)) else None,
        "was_active": is_active,
        "updated_at": ts,
    }
    if preserved_quota is not None:
        updated_slot["quota_cache"] = preserved_quota
    if preserved_family is not None:
        updated_slot["last_family"] = preserved_family
    state[conv_id] = updated_slot
    save_speed_state(path, state)

    if not isinstance(last_rate, (int, float)) or last_rate <= 0:
        return None, False

    age = (ts - float(rate_ts)) if isinstance(rate_ts, (int, float)) else IDLE_SPEED_TTL_SECONDS + 1
    if not is_active and age > IDLE_SPEED_TTL_SECONDS:
        return None, False

    is_live = is_active and age <= LIVE_SPEED_WINDOW_SECONDS
    return float(last_rate), is_live


def format_speed(rate: float | None, is_live: bool) -> str:
    """将输出 token 速度格式化为紧凑段落（活跃生成高亮，空闲柔和保留上一轮速度）。"""
    if rate is None or rate <= 0:
        return ""
    if rate >= 1000.0:
        num = f"{rate / 1000.0:.1f}k"
    elif rate >= 10.0:
        num = f"{rate:.0f}"
    else:
        num = f"{rate:.1f}"

    if is_live:
        return f"{FG_BRIGHT_CYAN}{BOLD}⚡{num} t/s{RESET}"
    return f"{FG_GRAY}{num} t/s{RESET}"


def format_context(ctx_obj: dict[str, Any] | None) -> str:
    if not isinstance(ctx_obj, dict):
        return ""
    used = ctx_obj.get("used_percentage")
    if not isinstance(used, (int, float)):
        return ""
    pct = clamp(float(used), 0.0, 100.0)
    if pct >= 90.0:
        color = FG_BRIGHT_RED
    elif pct >= 75.0:
        color = FG_BRIGHT_YELLOW
    else:
        color = FG_GRAY
    return f"{FG_GRAY}ctx{RESET} {color}{pct:.0f}%{RESET}"


# 当 agy 载荷未提供 cost.total_usd 时按公开 API 目录价兜底估算（USD / 1M tokens: input, output, cache_read）
def _valid_nonneg_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f) or f < 0.0:
        return None
    return f


def _lookup_fallback_pricing(model_obj: dict[str, Any] | None) -> tuple[float, float, float] | None:
    if not isinstance(model_obj, dict):
        return None
    text = f"{model_obj.get('id', '')} {model_obj.get('display_name', '')}".lower()
    if not text.strip():
        return None

    if "gemini" in text:
        if "carbon" in text or "argon" in text:
            return (4.0, 20.0, 0.20)
        if "neon" in text:
            return (3.0, 15.0, 0.15)
        if "hydrogen" in text:
            return (1.5, 7.5, 0.075)
        if "flash-lite" in text or "flash_lite" in text or "flash lite" in text:
            return (0.30, 2.50, 0.03)
        if "flash" in text:
            return (1.50, 7.50, 0.15)
        return (3.0, 15.0, 0.15)

    if "claude" in text or "anthropic" in text:
        if "opus" in text:
            return (4.0, 20.0, 0.20)
        if "haiku" in text:
            return (0.10, 0.50, 0.01)
        return (2.0, 10.0, 0.10)

    if "gpt" in text or "openai" in text or "oss" in text:
        return (2.0, 10.0, 0.10)

    return None


def estimate_consumed_cost_usd(payload: dict[str, Any]) -> float | None:
    """提取或估算当前会话累计消耗 token 的参考价值（USD）。

    优先使用 agy 推送的 cost.total_usd（已含子代理与缓存折算）；
    缺失或为 0 但存在已消耗 token 时，按模型目录价做参考估算。
    """
    cost_obj = payload.get("cost")
    if isinstance(cost_obj, dict):
        reported = _valid_nonneg_number(cost_obj.get("total_usd"))
        if reported is not None and reported > 0.0:
            return reported

    ctx_obj = payload.get("context_window") if isinstance(payload.get("context_window"), dict) else None
    model_obj = payload.get("model") if isinstance(payload.get("model"), dict) else None
    if not ctx_obj:
        return None

    pricing = _lookup_fallback_pricing(model_obj)
    if pricing is None:
        return None
    in_price, out_price, cache_read_price = pricing

    total_in = _valid_nonneg_number(ctx_obj.get("total_input_tokens"))
    total_out = _valid_nonneg_number(ctx_obj.get("total_output_tokens"))
    if total_in is not None or total_out is not None:
        in_tok = total_in or 0.0
        out_tok = total_out or 0.0
        usd = (in_tok * in_price + out_tok * out_price) / 1_000_000.0
        return usd if usd > 0.0 else None

    cur_usage = ctx_obj.get("current_usage")
    if isinstance(cur_usage, dict):
        in_tok = _valid_nonneg_number(cur_usage.get("input_tokens")) or 0.0
        out_tok = _valid_nonneg_number(cur_usage.get("output_tokens")) or 0.0
        cache_read = _valid_nonneg_number(cur_usage.get("cache_read_input_tokens")) or 0.0
        cache_create = _valid_nonneg_number(cur_usage.get("cache_creation_input_tokens")) or 0.0
        usd = (
            in_tok * in_price
            + out_tok * out_price
            + cache_read * cache_read_price
            + cache_create * in_price * 1.25
        ) / 1_000_000.0
        return usd if usd > 0.0 else None

    return None


def format_cost(usd: float | None, burn_alert: bool = False) -> str:
    """将预计消耗 token 价值格式化为紧凑美元段落（按消耗档位渐进着色，异常烧钱红警高亮）。"""
    if usd is None or isinstance(usd, bool) or not math.isfinite(usd) or usd <= 0.0:
        return ""
    if usd >= 100.0:
        text = f"~${usd:.1f}"
    elif usd >= 0.01:
        text = f"~${usd:.2f}"
    elif usd >= 0.001:
        text = f"~${usd:.3f}"
    else:
        text = "<$0.001"

    if burn_alert:
        return f"{BOLD}{FG_BRIGHT_RED}[!] {text}{RESET}"
    if usd >= 10.0:
        color = FG_BRIGHT_RED
    elif usd >= 2.0:
        color = FG_BRIGHT_YELLOW
    else:
        color = FG_GREEN
    return f"{color}{text}{RESET}"


def extract_cache_metrics(ctx_obj: dict[str, Any] | None) -> tuple[float | None, int, int]:
    """提取缓存读写 token 及命中率百分比：(hit_pct, cache_read_tokens, cache_create_tokens)。"""
    if not isinstance(ctx_obj, dict):
        return None, 0, 0
    cur_usage = ctx_obj.get("current_usage") if isinstance(ctx_obj.get("current_usage"), dict) else {}

    def _pick(*vals: Any) -> float:
        for v in vals:
            n = _valid_nonneg_number(v)
            if n is not None and n > 0.0:
                return n
        return 0.0

    cache_read = _pick(cur_usage.get("cache_read_input_tokens"), ctx_obj.get("cache_read_input_tokens"))
    cache_create = _pick(cur_usage.get("cache_creation_input_tokens"), ctx_obj.get("cache_creation_input_tokens"))
    cur_in = _pick(cur_usage.get("input_tokens"))
    total_in = _pick(ctx_obj.get("total_input_tokens"))

    if cache_read <= 0.0 and cache_create <= 0.0:
        return None, 0, 0

    if cur_in > 0.0:
        denom = cur_in + cache_read + cache_create
    elif total_in > 0.0:
        denom = max(total_in, cache_read + cache_create)
    else:
        denom = cache_read + cache_create

    hit_pct = clamp((cache_read / denom) * 100.0, 0.0, 100.0) if denom > 0.0 and cache_read > 0.0 else 0.0
    return hit_pct, int(round(cache_read)), int(round(cache_create))


def format_cache_hit(hit_pct: float | None) -> str:
    """将缓存命中率格式化为紧凑段落（高命中绿、中灰、低黄）。"""
    if hit_pct is None or isinstance(hit_pct, bool) or not math.isfinite(hit_pct):
        return ""
    pct = clamp(float(hit_pct), 0.0, 100.0)
    if pct >= 60.0:
        color = FG_GREEN
    elif pct >= 25.0:
        color = FG_CYAN
    else:
        color = FG_YELLOW
    return f"{FG_GRAY}cache{RESET} {color}{pct:.0f}%{RESET}"


def extract_token_totals(ctx_obj: dict[str, Any] | None) -> tuple[int, int, int, int]:
    """提取 (input_tokens, output_tokens, cache_read_tokens, cache_create_tokens)。"""
    if not isinstance(ctx_obj, dict):
        return 0, 0, 0, 0
    cur_usage = ctx_obj.get("current_usage") if isinstance(ctx_obj.get("current_usage"), dict) else {}
    _, cache_read, cache_create = extract_cache_metrics(ctx_obj)

    total_in = _valid_nonneg_number(ctx_obj.get("total_input_tokens"))
    total_out = _valid_nonneg_number(ctx_obj.get("total_output_tokens"))
    cur_in = _valid_nonneg_number(cur_usage.get("input_tokens"))
    cur_out = _valid_nonneg_number(cur_usage.get("output_tokens"))

    in_tok = int(round(total_in if total_in is not None else (cur_in or 0.0)))
    out_tok = int(round(total_out if total_out is not None else (cur_out or 0.0)))
    return in_tok, out_tok, cache_read, cache_create


def get_burn_alert_threshold_usd() -> float:
    raw = os.environ.get("AGY_STATUSLINE_BURN_ALERT_USD", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0.0:
                return val
        except ValueError:
            pass
    return 5.0


def _get_optional_positive_env_usd(env_name: str) -> float | None:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        if math.isfinite(val) and val > 0.0:
            return val
    except ValueError:
        pass
    return None


def get_daily_budget_usd() -> float | None:
    return _get_optional_positive_env_usd("AGY_STATUSLINE_DAILY_BUDGET_USD")


def get_weekly_budget_usd() -> float | None:
    return _get_optional_positive_env_usd("AGY_STATUSLINE_WEEKLY_BUDGET_USD")


def evaluate_budget_status(
    daily_used_usd: float,
    weekly_used_usd: float,
    daily_limit_usd: float | None = None,
    weekly_limit_usd: float | None = None,
) -> dict[str, Any]:
    """计算日／周预算占用百分比与告警状态（>=80% 预警，>=100% 超支）。"""
    d_lim = get_daily_budget_usd() if daily_limit_usd is None else daily_limit_usd
    w_lim = get_weekly_budget_usd() if weekly_limit_usd is None else weekly_limit_usd

    def _calc(used: float, limit: float | None) -> dict[str, Any] | None:
        if limit is None or limit <= 0.0:
            return None
        pct = (max(0.0, used) / limit) * 100.0
        level = "exceeded" if pct >= 100.0 else ("warn" if pct >= 80.0 else "ok")
        return {
            "limit_usd": round(limit, 4),
            "used_usd": round(max(0.0, used), 4),
            "pct": round(pct, 1),
            "level": level,
            "exceeded": pct >= 100.0,
        }

    daily_info = _calc(daily_used_usd, d_lim)
    weekly_info = _calc(weekly_used_usd, w_lim)
    return {
        "configured": daily_info is not None or weekly_info is not None,
        "daily": daily_info,
        "weekly": weekly_info,
        "any_exceeded": bool((daily_info and daily_info["exceeded"]) or (weekly_info and weekly_info["exceeded"])),
    }


BURN_SPIKE_WINDOW_SECONDS = 120.0
BURN_SPIKE_DELTA_TOKENS = 150_000
BURN_SPIKE_DELTA_USD = 1.50
LEDGER_SYNC_MIN_INTERVAL_SECONDS = 3.0
BUDGET_CACHE_TTL_SECONDS = 60.0


def db_file_path() -> str | None:
    """解析 SQLite 会话账本路径；环境变量设为 off/none 时返回 None 禁用落盘。"""
    custom = os.environ.get("AGY_STATUSLINE_DB_PATH")
    if custom is not None:
        cleaned = custom.strip()
        if not cleaned or cleaned.lower() in ("off", "none", "0", "false"):
            return None
        return os.path.expanduser(cleaned)
    return os.path.join(os.path.expanduser("~"), ".local", "share", "agy-quota-statusline", "usage.db")


def _extract_project_basename(payload: dict[str, Any]) -> str:
    """仅提取脱敏末级目录名，严禁保存绝对路径。"""
    for key in ("workspace", "cwd", "project_dir", "project"):
        val = payload.get(key)
        if isinstance(val, dict):
            val = val.get("current_dir") or val.get("project_dir") or val.get("name")
        if isinstance(val, str) and val.strip():
            cleaned = val.strip().rstrip("/\\")
            base = os.path.basename(cleaned)
            if base and base not in (".", ".."):
                return base[:48]
    return ""


def _init_ledger_schema(conn: Any) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            conversation_id TEXT PRIMARY KEY,
            agent TEXT NOT NULL DEFAULT 'agy',
            project TEXT NOT NULL DEFAULT '',
            model_id TEXT NOT NULL DEFAULT '',
            model_name TEXT NOT NULL DEFAULT '',
            model_family TEXT NOT NULL DEFAULT '',
            agent_state TEXT NOT NULL DEFAULT 'idle',
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens INTEGER NOT NULL DEFAULT 0,
            cache_create_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0,
            cost_estimated INTEGER NOT NULL DEFAULT 1,
            ctx_used_pct REAL NOT NULL DEFAULT 0.0,
            burn_alert INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_last_seen ON sessions(last_seen DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_cost ON sessions(cost_usd DESC)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS daily_usage (
            day TEXT NOT NULL,
            model_family TEXT NOT NULL DEFAULT 'other',
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens INTEGER NOT NULL DEFAULT 0,
            cache_create_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0,
            sessions_touched INTEGER NOT NULL DEFAULT 0,
            burn_alerts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, model_family)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_usage_day ON daily_usage(day DESC)")
    # 若是从 v0.4.0 平滑升级（daily_usage 为空但 sessions 已有存量记录），一次性按 last_seen 本地日期回填基线
    has_daily = conn.execute("SELECT 1 FROM daily_usage LIMIT 1").fetchone()
    if has_daily is None:
        old_rows = conn.execute(
            """
            SELECT last_seen, model_family, input_tokens, output_tokens,
                   cache_read_tokens, cache_create_tokens, total_tokens, cost_usd, burn_alert
            FROM sessions WHERE last_seen > 0
            """
        ).fetchall()
        for row in old_rows:
            last_ts, fam, inp, out, cr, cc, tot, usd, alert = row
            dk = _local_day_str(float(last_ts))
            fk = (str(fam or "").strip().lower()) or "other"
            conn.execute(
                """
                INSERT INTO daily_usage (
                    day, model_family, input_tokens, output_tokens,
                    cache_read_tokens, cache_create_tokens, total_tokens,
                    cost_usd, sessions_touched, burn_alerts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(day, model_family) DO UPDATE SET
                    input_tokens = daily_usage.input_tokens + excluded.input_tokens,
                    output_tokens = daily_usage.output_tokens + excluded.output_tokens,
                    cache_read_tokens = daily_usage.cache_read_tokens + excluded.cache_read_tokens,
                    cache_create_tokens = daily_usage.cache_create_tokens + excluded.cache_create_tokens,
                    total_tokens = daily_usage.total_tokens + excluded.total_tokens,
                    cost_usd = ROUND(daily_usage.cost_usd + excluded.cost_usd, 6),
                    sessions_touched = daily_usage.sessions_touched + 1,
                    burn_alerts = daily_usage.burn_alerts + excluded.burn_alerts
                """,
                (dk, fk, int(inp or 0), int(out or 0), int(cr or 0), int(cc or 0), int(tot or 0), float(usd or 0.0), 1 if alert else 0),
            )


def _local_day_str(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d")


def _upsert_session_row(
    db_path: str,
    conv_id: str,
    project: str,
    model_id: str,
    model_name: str,
    model_family: str,
    agent_state: str,
    now_ts: float,
    in_tok: int,
    out_tok: int,
    cache_read: int,
    cache_create: int,
    cost_usd: float,
    cost_estimated: bool,
    ctx_used_pct: float,
    burn_alert: bool,
) -> None:
    import sqlite3

    db_dir = os.path.dirname(os.path.abspath(db_path))
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    total_tok = max(in_tok + out_tok, in_tok + out_tok + cache_read + cache_create if in_tok == 0 else in_tok + out_tok)
    fam_key = (model_family or "").strip().lower() or "other"
    day_key = _local_day_str(now_ts)

    conn = sqlite3.connect(db_path, timeout=0.5)
    try:
        _init_ledger_schema(conn)
        prev = conn.execute(
            """
            SELECT input_tokens, output_tokens, cache_read_tokens, cache_create_tokens,
                   total_tokens, cost_usd, burn_alert, last_seen
            FROM sessions WHERE conversation_id = ?
            """,
            (conv_id,),
        ).fetchone()

        if prev is None:
            d_in, d_out, d_cr, d_cc, d_tot = in_tok, out_tok, cache_read, cache_create, total_tok
            d_usd = max(0.0, round(cost_usd, 6))
            d_sess = 1
            d_alert = 1 if burn_alert else 0
        else:
            p_in, p_out, p_cr, p_cc, p_tot, p_usd, p_alert, p_last = prev
            d_in = max(0, in_tok - int(p_in or 0))
            d_out = max(0, out_tok - int(p_out or 0))
            d_cr = max(0, cache_read - int(p_cr or 0))
            d_cc = max(0, cache_create - int(p_cc or 0))
            d_tot = max(0, total_tok - int(p_tot or 0))
            d_usd = max(0.0, round(cost_usd - float(p_usd or 0.0), 6))
            prev_day = _local_day_str(float(p_last)) if isinstance(p_last, (int, float)) else ""
            d_sess = 1 if (prev_day != day_key and (d_tot > 0 or d_usd > 0.0)) else 0
            d_alert = 1 if (burn_alert and not int(p_alert or 0)) else 0

        conn.execute(
            """
            INSERT INTO sessions (
                conversation_id, agent, project, model_id, model_name, model_family,
                agent_state, first_seen, last_seen,
                input_tokens, output_tokens, cache_read_tokens, cache_create_tokens, total_tokens,
                cost_usd, cost_estimated, ctx_used_pct, burn_alert
            ) VALUES (?, 'agy', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET
                project = CASE WHEN excluded.project != '' THEN excluded.project ELSE sessions.project END,
                model_id = CASE WHEN excluded.model_id != '' THEN excluded.model_id ELSE sessions.model_id END,
                model_name = CASE WHEN excluded.model_name != '' THEN excluded.model_name ELSE sessions.model_name END,
                model_family = CASE WHEN excluded.model_family != '' THEN excluded.model_family ELSE sessions.model_family END,
                agent_state = excluded.agent_state,
                last_seen = MAX(sessions.last_seen, excluded.last_seen),
                input_tokens = MAX(sessions.input_tokens, excluded.input_tokens),
                output_tokens = MAX(sessions.output_tokens, excluded.output_tokens),
                cache_read_tokens = MAX(sessions.cache_read_tokens, excluded.cache_read_tokens),
                cache_create_tokens = MAX(sessions.cache_create_tokens, excluded.cache_create_tokens),
                total_tokens = MAX(sessions.total_tokens, excluded.total_tokens),
                cost_usd = MAX(sessions.cost_usd, excluded.cost_usd),
                cost_estimated = CASE WHEN excluded.cost_estimated = 0 THEN 0 ELSE sessions.cost_estimated END,
                ctx_used_pct = excluded.ctx_used_pct,
                burn_alert = MAX(sessions.burn_alert, excluded.burn_alert)
            """,
            (
                conv_id,
                project,
                model_id,
                model_name,
                model_family,
                agent_state,
                now_ts,
                now_ts,
                in_tok,
                out_tok,
                cache_read,
                cache_create,
                total_tok,
                round(cost_usd, 6),
                1 if cost_estimated else 0,
                round(ctx_used_pct, 2),
                1 if burn_alert else 0,
            ),
        )

        if d_tot > 0 or d_usd > 0.0 or d_sess > 0 or d_alert > 0:
            conn.execute(
                """
                INSERT INTO daily_usage (
                    day, model_family, input_tokens, output_tokens,
                    cache_read_tokens, cache_create_tokens, total_tokens,
                    cost_usd, sessions_touched, burn_alerts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day, model_family) DO UPDATE SET
                    input_tokens = daily_usage.input_tokens + excluded.input_tokens,
                    output_tokens = daily_usage.output_tokens + excluded.output_tokens,
                    cache_read_tokens = daily_usage.cache_read_tokens + excluded.cache_read_tokens,
                    cache_create_tokens = daily_usage.cache_create_tokens + excluded.cache_create_tokens,
                    total_tokens = daily_usage.total_tokens + excluded.total_tokens,
                    cost_usd = ROUND(daily_usage.cost_usd + excluded.cost_usd, 6),
                    sessions_touched = daily_usage.sessions_touched + excluded.sessions_touched,
                    burn_alerts = daily_usage.burn_alerts + excluded.burn_alerts
                """,
                (day_key, fam_key, d_in, d_out, d_cr, d_cc, d_tot, d_usd, d_sess, d_alert),
            )
        conn.commit()
    finally:
        conn.close()


def evaluate_burn_and_sync_ledger(
    payload: dict[str, Any],
    cost_usd: float | None,
    now_ts: float,
    use_state: bool = True,
    record_ledger: bool = True,
) -> bool:
    """评估异常烧钱红警（绝对阈值或 2 分钟内短时骤增），并按节流条件增量写入 SQLite 账本。"""
    ctx_obj = payload.get("context_window") if isinstance(payload.get("context_window"), dict) else None
    in_tok, out_tok, cache_read, cache_create = extract_token_totals(ctx_obj)
    total_tok = in_tok + out_tok + (cache_read + cache_create if in_tok == 0 else 0)
    usd = float(cost_usd) if cost_usd is not None and math.isfinite(cost_usd) and cost_usd > 0.0 else 0.0

    threshold_usd = get_burn_alert_threshold_usd()
    daily_budget = get_daily_budget_usd()
    weekly_budget = get_weekly_budget_usd()
    burn_alert = usd >= threshold_usd
    if daily_budget is not None and usd >= daily_budget:
        burn_alert = True
    if weekly_budget is not None and usd >= weekly_budget:
        burn_alert = True

    conv_id = str(payload.get("conversation_id") or payload.get("session_id") or "").strip()
    state_key = conv_id or "default"

    if not use_state:
        return burn_alert

    path = state_file_path()
    state = load_speed_state(path)
    slot = state.get(state_key) if isinstance(state.get(state_key), dict) else {}
    new_slot = dict(slot)
    state_changed = False

    # 1. 滚动 120s 窗口检测短时高烧（如 Agent 陷入重试死循环）
    anchor_ts = slot.get("burn_anchor_ts")
    anchor_tok = slot.get("burn_anchor_tokens")
    anchor_usd = slot.get("burn_anchor_usd")
    if (
        not isinstance(anchor_ts, (int, float))
        or not isinstance(anchor_tok, (int, float))
        or not isinstance(anchor_usd, (int, float))
        or now_ts < float(anchor_ts)
        or (now_ts - float(anchor_ts)) > BURN_SPIKE_WINDOW_SECONDS
        or total_tok < int(anchor_tok)
    ):
        new_slot["burn_anchor_ts"] = now_ts
        new_slot["burn_anchor_tokens"] = total_tok
        new_slot["burn_anchor_usd"] = usd
        state_changed = True
    else:
        dt = now_ts - float(anchor_ts)
        delta_tok = total_tok - int(anchor_tok)
        delta_usd = usd - float(anchor_usd)
        if dt > 0.0 and (delta_tok >= BURN_SPIKE_DELTA_TOKENS or delta_usd >= BURN_SPIKE_DELTA_USD):
            burn_alert = True

    # 2. 节流写入 SQLite 账本（仅在有真实消耗且达到节流周期时延迟导入 sqlite3）
    has_meaningful_usage = bool(conv_id) and (total_tok > 0 or usd > 0.0)
    db_path = db_file_path() if record_ledger else None
    if has_meaningful_usage and db_path:
        last_sync_ts = slot.get("last_db_sync_ts")
        last_sync_tok = slot.get("last_db_tokens")
        last_sync_usd = slot.get("last_db_usd")
        is_first_sync = not isinstance(last_sync_ts, (int, float))
        elapsed = (now_ts - float(last_sync_ts)) if isinstance(last_sync_ts, (int, float)) else 9999.0
        usage_changed = (
            last_sync_tok != total_tok
            or not isinstance(last_sync_usd, (int, float))
            or abs(usd - float(last_sync_usd)) >= 0.0005
        )
        if is_first_sync or (usage_changed and elapsed >= LEDGER_SYNC_MIN_INTERVAL_SECONDS):
            try:
                model_obj = payload.get("model") if isinstance(payload.get("model"), dict) else {}
                cost_obj = payload.get("cost") if isinstance(payload.get("cost"), dict) else {}
                reported_usd = _valid_nonneg_number(cost_obj.get("total_usd"))
                cost_estimated = not (reported_usd is not None and reported_usd > 0.0 and not cost_obj.get("estimated", False))
                used_pct = _valid_nonneg_number(ctx_obj.get("used_percentage")) if ctx_obj else None
                _upsert_session_row(
                    db_path=db_path,
                    conv_id=conv_id,
                    project=_extract_project_basename(payload),
                    model_id=str(model_obj.get("id") or "").strip(),
                    model_name=str(model_obj.get("display_name") or model_obj.get("id") or "").strip(),
                    model_family=detect_model_family(model_obj) or "",
                    agent_state=str(payload.get("agent_state") or "idle").strip(),
                    now_ts=now_ts,
                    in_tok=in_tok,
                    out_tok=out_tok,
                    cache_read=cache_read,
                    cache_create=cache_create,
                    cost_usd=usd,
                    cost_estimated=cost_estimated,
                    ctx_used_pct=clamp(used_pct, 0.0, 100.0) if used_pct is not None else 0.0,
                    burn_alert=burn_alert,
                )
                new_slot["last_db_sync_ts"] = now_ts
                new_slot["last_db_tokens"] = total_tok
                new_slot["last_db_usd"] = usd
                state_changed = True
            except Exception:
                # 账本写入失败绝不影响单行状态栏渲染与退出码
                pass

    # 3. 若配置了日／周预算上限，借助 60s 缓存检查累计费用是否超支（未配置时零额外开销）
    if (daily_budget is not None or weekly_budget is not None) and db_path:
        bcache = state.get("_budget_cache") if isinstance(state.get("_budget_cache"), dict) else {}
        today_key = _local_day_str(now_ts)
        cache_fresh = (
            bcache.get("day") == today_key
            and isinstance(bcache.get("updated_at"), (int, float))
            and 0.0 <= (now_ts - float(bcache["updated_at"])) <= BUDGET_CACHE_TTL_SECONDS
            and isinstance(bcache.get("daily_usd"), (int, float))
            and isinstance(bcache.get("weekly_usd"), (int, float))
        )
        if cache_fresh and not state_changed:
            d_used = float(bcache["daily_usd"])
            w_used = float(bcache["weekly_usd"])
        else:
            try:
                d_rows = load_daily_rows(db_path=db_path)
                week_cutoff = (datetime.fromtimestamp(now_ts).date() - timedelta(days=6)).isoformat()
                d_used = sum(float(r.get("cost_usd") or 0.0) for r in d_rows if r.get("day") == today_key)
                w_used = sum(float(r.get("cost_usd") or 0.0) for r in d_rows if str(r.get("day") or "") >= week_cutoff)
                state["_budget_cache"] = {
                    "day": today_key,
                    "daily_usd": round(d_used, 4),
                    "weekly_usd": round(w_used, 4),
                    "updated_at": now_ts,
                }
                state_changed = True
            except Exception:
                d_used, w_used = usd, usd
        if (daily_budget is not None and d_used >= daily_budget) or (
            weekly_budget is not None and w_used >= weekly_budget
        ):
            burn_alert = True

    if state_changed:
        new_slot["updated_at"] = now_ts
        state[state_key] = new_slot
        save_speed_state(path, state)

    return burn_alert


def visible_width(text: str) -> int:
    """计算剥离 ANSI 颜色码后的终端显示宽度（全角／中文按 2 列计算）。"""
    plain = ANSI_RE.sub("", text)
    width = 0
    for ch in plain:
        if unicodedata.east_asian_width(ch) in ("W", "F"):
            width += 2
        else:
            width += 1
    return width


def maybe_dump_debug(payload: dict[str, Any]) -> None:
    """仅在显式开启调试开关时导出脱敏后的 quota/model/cost/context_window 结构，不含邮箱与路径。"""
    debug_flag = os.environ.get("AGY_STATUSLINE_DUMP") == "1" or os.path.exists(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".agy-quota-debug")
    )
    if not debug_flag:
        return
    try:
        sanitized = {
            "model": payload.get("model"),
            "plan_tier": payload.get("plan_tier"),
            "quota": payload.get("quota"),
            "cost": payload.get("cost"),
            "context_window": payload.get("context_window"),
        }
        with open("/tmp/agy-quota-debug.json", "w", encoding="utf-8") as f:
            json.dump(sanitized, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def build_single_line(
    state_icon: str,
    five_h: dict[str, Any] | None,
    weekly: dict[str, Any] | None,
    others: list[tuple[str, dict[str, Any]]],
    has_any_quota: bool,
    mode_str: str,
    model_obj: dict[str, Any] | None,
    ctx_obj: dict[str, Any] | None,
    speed_str: str,
    cost_str: str,
    bar_w: int,
    show_reset: bool,
    include_model: bool,
    compact_model: bool,
    include_meta: bool,
    include_speed: bool,
    include_cost: bool,
    en: bool,
    cache_str: str = "",
    include_cache: bool = False,
) -> str:
    sep = f" {FG_GRAY}·{RESET} "
    pipe = f" {FG_GRAY}│{RESET} "
    wk_label = "wk" if en else "周"

    if has_any_quota:
        q_parts: list[str] = [
            format_quota_segment("5h", five_h, bar_w, show_reset, en=en),
            format_quota_segment(wk_label, weekly, bar_w, show_reset, en=en),
        ]
        for bid, b in others[:1]:
            q_parts.append(format_quota_segment(bid[:10], b, min(bar_w, 5), show_reset, en=en))
        quota_str = sep.join(q_parts)
    else:
        hint = " (/usage)" if en else " (/usage 刷新)"
        quota_str = (
            f"{FG_GRAY}5h -- · {wk_label} --{hint}{RESET}"
            if show_reset
            else f"{FG_GRAY}5h -- · {wk_label} --{RESET}"
        )

    spd = speed_str if include_speed else ""
    cst = cost_str if include_cost else ""

    if not include_meta:
        tail_parts = [p for p in (spd, cst) if p]
        if tail_parts:
            return f"{state_icon} {quota_str}{pipe}{sep.join(tail_parts)}"
        return f"{state_icon} {quota_str}"

    model_str = format_model(model_obj, compact=compact_model) if include_model else ""
    ctx_str = format_context(ctx_obj)
    cch = cache_str if include_cache else ""
    meta_parts = [p for p in (spd, mode_str, model_str, ctx_str, cch, cst) if p]
    meta_str = sep.join(meta_parts)

    if meta_str:
        return f"{state_icon} {quota_str}{pipe}{meta_str}"
    return f"{state_icon} {quota_str}"


def _bucket_reset_epoch(bucket: dict[str, Any], now_ts: float) -> float | None:
    raw_time = bucket.get("reset_time")
    if isinstance(raw_time, str) and raw_time.strip():
        try:
            iso = raw_time.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    rsec = bucket.get("_reset_sec")
    if isinstance(rsec, (int, float)):
        return now_ts + float(rsec)
    return None


def _stabilize_single_bucket(
    bucket: dict[str, Any] | None,
    cached: dict[str, Any] | None,
    now_ts: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """对单个额度桶执行短时丢桶保活与同窗口小幅向上抖动防抖。"""
    if bucket is None:
        if (
            isinstance(cached, dict)
            and isinstance(cached.get("bucket"), dict)
            and isinstance(cached.get("updated_at"), (int, float))
            and 0.0 <= (now_ts - float(cached["updated_at"])) <= QUOTA_GRACE_TTL_SECONDS
        ):
            rebuilt = dict(cached["bucket"])
            c_ep = cached.get("reset_epoch")
            if isinstance(c_ep, (int, float)):
                rebuilt["_reset_sec"] = max(0, int(round(float(c_ep) - now_ts)))
            return rebuilt, cached
        return None, None

    bid = str(bucket.get("_id") or "")
    reset_ep = _bucket_reset_epoch(bucket, now_ts)
    frac = bucket.get("remaining_fraction")

    if not isinstance(frac, (int, float)) or bucket.get("disabled", False):
        entry = {
            "id": bid,
            "fraction": None,
            "reset_epoch": reset_ep,
            "updated_at": now_ts,
            "pending_since": None,
            "bucket": dict(bucket),
        }
        return bucket, entry

    frac_f = clamp(float(frac), 0.0, 1.0)
    same_bucket = (
        isinstance(cached, dict)
        and cached.get("id") == bid
        and isinstance(cached.get("fraction"), (int, float))
    )
    cached_ep = cached.get("reset_epoch") if same_bucket else None
    if same_bucket:
        if reset_ep is not None and isinstance(cached_ep, (int, float)):
            same_window = abs(reset_ep - float(cached_ep)) <= QUOTA_WINDOW_MATCH_TOLERANCE_SECONDS
        else:
            same_window = reset_ep is None and cached_ep is None
    else:
        same_window = False

    if same_window:
        prev_f = float(cached["fraction"])
        delta = frac_f - prev_f
        if 0.0 < delta <= QUOTA_JITTER_MAX_DELTA:
            pending_since = cached.get("pending_since")
            if not isinstance(pending_since, (int, float)):
                pending_since = now_ts
            if (now_ts - float(pending_since)) < QUOTA_JITTER_CONFIRM_SECONDS:
                held = {**bucket, "remaining_fraction": prev_f}
                entry = {
                    "id": bid,
                    "fraction": prev_f,
                    "reset_epoch": reset_ep if reset_ep is not None else cached_ep,
                    "updated_at": now_ts,
                    "pending_since": float(pending_since),
                    "bucket": dict(held),
                }
                return held, entry

    entry = {
        "id": bid,
        "fraction": frac_f,
        "reset_epoch": reset_ep,
        "updated_at": now_ts,
        "pending_since": None,
        "bucket": dict(bucket),
    }
    return bucket, entry


def stabilize_quota_selection(
    payload: dict[str, Any],
    quota_obj: Any,
    model_obj: dict[str, Any] | None,
    now_utc: datetime,
    now_ts: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[tuple[str, dict[str, Any]]]]:
    """结合会话状态记忆模型家族、过滤外家族串桶并平滑同窗口微抖动。"""
    conv_id = str(payload.get("conversation_id") or payload.get("session_id") or "default").strip() or "default"
    path = state_file_path()
    state = load_speed_state(path)
    slot = state.get(conv_id) if isinstance(state.get(conv_id), dict) else {}

    explicit_family = detect_model_family(model_obj)
    saved_family = slot.get("last_family") if isinstance(slot.get("last_family"), str) else None
    effective_family = explicit_family or saved_family

    five_h, weekly, others = select_quota_buckets(
        quota_obj, model_obj, now_utc, fallback_family=saved_family
    )

    quota_cache = slot.get("quota_cache") if isinstance(slot.get("quota_cache"), dict) else {}
    cache_family = quota_cache.get("family") if isinstance(quota_cache.get("family"), str) else None
    # 明确切换到不同模型家族时立即切桶，不沿用旧家族缓存
    if effective_family and cache_family and cache_family != effective_family:
        prev_5h = None
        prev_wk = None
    else:
        prev_5h = quota_cache.get("5h") if isinstance(quota_cache.get("5h"), dict) else None
        prev_wk = quota_cache.get("weekly") if isinstance(quota_cache.get("weekly"), dict) else None

    five_h, next_5h = _stabilize_single_bucket(five_h, prev_5h, now_ts)
    weekly, next_wk = _stabilize_single_bucket(weekly, prev_wk, now_ts)

    new_slot = dict(slot)
    if effective_family:
        new_slot["last_family"] = effective_family
    new_slot["quota_cache"] = {
        "family": effective_family,
        "5h": next_5h,
        "weekly": next_wk,
    }
    new_slot["updated_at"] = now_ts
    state[conv_id] = new_slot
    save_speed_state(path, state)
    return five_h, weekly, others


def render_statusline(
    payload: dict[str, Any],
    now_utc: datetime | None = None,
    now_ts: float | None = None,
    speed_override: tuple[float | None, bool] | None = None,
    use_quota_state: bool = True,
    record_ledger: bool = True,
) -> str:
    now = now_utc or datetime.now(timezone.utc)
    ts = time.time() if now_ts is None else float(now_ts)
    en = is_english_mode()
    maybe_dump_debug(payload)

    cols_raw = payload.get("terminal_width")
    cols = int(cols_raw) if isinstance(cols_raw, (int, float)) and cols_raw > 0 else 100

    state_icon = format_state(str(payload.get("agent_state") or "idle"))
    cycle_mode = str(payload.get("cycle_mode") or "").strip()
    mode_str = f"{FG_YELLOW}{cycle_mode}{RESET}" if cycle_mode else ""

    model_obj = payload.get("model") if isinstance(payload.get("model"), dict) else None
    ctx_obj = payload.get("context_window") if isinstance(payload.get("context_window"), dict) else None
    quota_obj = payload.get("quota")

    if speed_override is not None:
        rate, is_live = speed_override
    else:
        rate, is_live = compute_output_speed(payload, now_ts=ts)
    speed_str = format_speed(rate, is_live)

    cost_usd = estimate_consumed_cost_usd(payload)
    burn_alert = evaluate_burn_and_sync_ledger(
        payload=payload,
        cost_usd=cost_usd,
        now_ts=ts,
        use_state=use_quota_state,
        record_ledger=record_ledger and use_quota_state,
    )
    cost_str = format_cost(cost_usd, burn_alert=burn_alert)

    cache_hit_pct, _, _ = extract_cache_metrics(ctx_obj)
    cache_str = format_cache_hit(cache_hit_pct)

    if use_quota_state:
        five_h, weekly, others = stabilize_quota_selection(payload, quota_obj, model_obj, now, ts)
    else:
        five_h, weekly, others = select_quota_buckets(quota_obj, model_obj, now)
    has_any_quota = five_h is not None or weekly is not None or bool(others)

    # 严格单行：按终端实时宽度从完整到精简依次降级，优先保留 5h / 周额度、实时速度与预计价值
    # (bar_w, show_reset, include_model, compact_model, include_meta, include_speed, include_cost, include_cache)
    tiers = (
        (8, True, True, False, True, True, True, True),
        (8, True, True, False, True, True, True, False),
        (6, True, True, True, True, True, True, True),
        (6, True, True, True, True, True, True, False),
        (0, True, True, True, True, True, True, False),
        (0, True, False, True, True, True, True, False),
        (0, True, False, True, False, True, True, False),
        (0, True, False, True, False, True, False, False),
        (0, True, False, True, False, False, True, False),
        (0, True, False, True, False, False, False, False),
        (0, False, False, True, False, False, False, False),
    )

    last_line = ""
    for bar_w, show_reset, include_model, compact_model, include_meta, include_speed, include_cost, include_cache in tiers:
        line = build_single_line(
            state_icon=state_icon,
            five_h=five_h,
            weekly=weekly,
            others=others,
            has_any_quota=has_any_quota,
            mode_str=mode_str,
            model_obj=model_obj,
            ctx_obj=ctx_obj,
            speed_str=speed_str,
            cost_str=cost_str,
            bar_w=bar_w,
            show_reset=show_reset,
            include_model=include_model,
            compact_model=compact_model,
            include_meta=include_meta,
            include_speed=include_speed,
            include_cost=include_cost,
            en=en,
            cache_str=cache_str,
            include_cache=include_cache,
        )
        last_line = line
        if visible_width(line) <= max(cols - 2, 20):
            return line

    return last_line


def demo_payload() -> dict[str, Any]:
    return {
        "agent_state": "working",
        "cycle_mode": "auto",
        "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
        "context_window": {
            "used_percentage": 18.4,
            "total_input_tokens": 88244,
            "total_output_tokens": 1240,
            "current_usage": {
                "input_tokens": 24000,
                "output_tokens": 1240,
                "cache_read_input_tokens": 64244,
                "cache_creation_input_tokens": 0,
            },
        },
        "cost": {"total_usd": 0.4213, "subagent_usd": 0.0, "estimated": False},
        "terminal_width": 140,
        "quota": {
            "gemini-5h": {"remaining_fraction": 0.78, "reset_in_seconds": 9900},
            "gemini-weekly": {"remaining_fraction": 0.92, "reset_in_seconds": 518400},
        },
    }


# ---------------------------------------------------------------------------
# 独立 CLI 子命令：status / sessions / help（复用本地 SQLite 账本，零第三方依赖）
# ---------------------------------------------------------------------------
def format_compact_tokens(n: int) -> str:
    n = max(0, int(n))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _pad_visible(text: str, target_width: int, align: str = "left") -> str:
    vw = visible_width(text)
    pad = max(0, target_width - vw)
    if align == "right":
        return (" " * pad) + text
    return text + (" " * pad)


def _truncate_text(text: str, max_width: int) -> str:
    if visible_width(text) <= max_width:
        return text
    out: list[str] = []
    w = 0
    for ch in text:
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if w + cw + 1 > max_width:
            break
        out.append(ch)
        w += cw
    return "".join(out) + "…"


def _format_relative_time(ts: float, now_ts: float, en: bool) -> str:
    diff = max(0, int(now_ts - ts))
    if diff < 60:
        return f"{diff}s ago" if en else f"{diff}秒前"
    if diff < 3600:
        m = diff // 60
        return f"{m}m ago" if en else f"{m}分钟前"
    if diff < 86400:
        h = diff // 3600
        return f"{h}h ago" if en else f"{h}小时前"
    d = diff // 86400
    return f"{d}d ago" if en else f"{d}天前"


def _row_cache_hit_pct(row: dict[str, Any]) -> float | None:
    cr = int(row.get("cache_read_tokens") or 0)
    cc = int(row.get("cache_create_tokens") or 0)
    in_tok = int(row.get("input_tokens") or 0)
    if cr <= 0 and cc <= 0:
        return None
    denom = max(in_tok, cr + cc) if in_tok > 0 else (cr + cc)
    return clamp((cr / denom) * 100.0, 0.0, 100.0) if denom > 0 and cr > 0 else 0.0


def demo_ledger_rows(now_ts: float | None = None) -> list[dict[str, Any]]:
    ts = time.time() if now_ts is None else float(now_ts)
    return [
        {
            "conversation_id": "demo-payment-retry-01",
            "title": "Fix payment retry loop",
            "agent": "agy",
            "project": "mobile-android",
            "model_id": "claude-opus-5-5",
            "model_name": "Claude Opus 5.5",
            "model_family": "claude",
            "agent_state": "working",
            "first_seen": ts - 2400,
            "last_seen": ts - 18,
            "input_tokens": 362_400,
            "output_tokens": 55_800,
            "cache_read_tokens": 210_000,
            "cache_create_tokens": 28_000,
            "total_tokens": 418_200,
            "cost_usd": 5.84,
            "cost_estimated": 1,
            "ctx_used_pct": 64.0,
            "burn_alert": 1,
        },
        {
            "conversation_id": "demo-compose-nav-02",
            "title": "Compose navigation refactor",
            "agent": "agy",
            "project": "mobile-android",
            "model_id": "gemini-4-neon-high",
            "model_name": "Gemini 4 Neon (High)",
            "model_family": "gemini",
            "agent_state": "idle",
            "first_seen": ts - 14400,
            "last_seen": ts - 5400,
            "input_tokens": 182_000,
            "output_tokens": 23_600,
            "cache_read_tokens": 134_000,
            "cache_create_tokens": 12_000,
            "total_tokens": 205_600,
            "cost_usd": 2.19,
            "cost_estimated": 1,
            "ctx_used_pct": 31.0,
            "burn_alert": 0,
        },
        {
            "conversation_id": "demo-statusline-v04",
            "title": "Statusline SQLite ledger",
            "agent": "agy",
            "project": "agy-quota-statusline",
            "model_id": "gemini-4-neon-high",
            "model_name": "Gemini 4 Neon (High)",
            "model_family": "gemini",
            "agent_state": "idle",
            "first_seen": ts - 90000,
            "last_seen": ts - 86400,
            "input_tokens": 82_100,
            "output_tokens": 14_300,
            "cache_read_tokens": 64_000,
            "cache_create_tokens": 5_000,
            "total_tokens": 96_400,
            "cost_usd": 0.91,
            "cost_estimated": 0,
            "ctx_used_pct": 19.0,
            "burn_alert": 0,
        },
    ]


def agy_conversations_db_path() -> str | None:
    """解析 agy 官方会话摘要数据库路径（只读）；设为 off 可关闭标题回查。"""
    custom = os.environ.get("AGY_CONVERSATIONS_DB_PATH")
    if custom is not None:
        cleaned = custom.strip()
        if not cleaned or cleaned.lower() in ("off", "none", "0", "false"):
            return None
        return os.path.expanduser(cleaned)
    return os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "conversation_summaries.db")


def _clean_session_title(raw: Any, max_chars: int = 80) -> str:
    if not isinstance(raw, str):
        return ""
    compact = " ".join(raw.replace("\r", " ").replace("\n", " ").split()).strip()
    if not compact:
        return ""
    if len(compact) > max_chars:
        return compact[: max_chars - 1].rstrip() + "…"
    return compact


_TITLE_CACHE: dict[str, dict[str, str]] = {}


def _load_title_from_transcript(conv_id: str) -> str:
    """当 summaries DB 暂不可用或未入库时，回退读取该会话首条 USER_REQUEST 文本作为标题。"""
    cid = (conv_id or "").strip()
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return ""
    brain_root = os.environ.get("AGY_BRAIN_DIR", "").strip()
    base = os.path.expanduser(brain_root) if brain_root else os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "brain")
    tpath = os.path.join(base, cid, ".system_generated", "logs", "transcript.jsonl")
    if not os.path.isfile(tpath):
        return ""
    try:
        with open(tpath, "r", encoding="utf-8", errors="ignore") as f:
            for _ in range(12):
                line = f.readline(8192)
                if not line:
                    break
                if '"USER_INPUT"' not in line:
                    continue
                obj = json.loads(line)
                if obj.get("type") != "USER_INPUT":
                    continue
                content = str(obj.get("content") or "")
                s = content.find("<USER_REQUEST>")
                e = content.find("</USER_REQUEST>")
                if s != -1 and e != -1 and e > s:
                    req = content[s + len("<USER_REQUEST>"):e]
                    title = _clean_session_title(req, max_chars=60)
                    if title:
                        return title
    except Exception:
        return ""
    return ""


def load_agy_conversation_titles(
    conv_ids: list[str],
    summaries_db_path: str | None = None,
) -> dict[str, str]:
    """只读批量查询 agy conversation_summaries.db 中的会话标题，带 WAL 容错、transcript 兜底与进程内缓存防闪退。"""
    ids = [cid for cid in dict.fromkeys(str(c).strip() for c in conv_ids) if cid]
    if not ids:
        return {}
    path = agy_conversations_db_path() if summaries_db_path is None else summaries_db_path
    if not path:
        return {}

    cache_key = os.path.abspath(path)
    cache = _TITLE_CACHE.setdefault(cache_key, {})

    if os.path.exists(path):
        import sqlite3

        placeholders = ",".join("?" for _ in ids)
        sql = f"SELECT conversation_id, title, preview FROM conversation_summaries WHERE conversation_id IN ({placeholders})"
        rows: list[Any] | None = None

        # 1. 优先用普通连接 + query_only + busy_timeout（兼容 WAL 并发写，不触发只读锁失败）
        for conn_factory in (
            lambda: sqlite3.connect(path, timeout=1.5),
            lambda: sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, timeout=0.5),
        ):
            conn = None
            try:
                conn = conn_factory()
                conn.execute("PRAGMA query_only = ON")
                conn.execute("PRAGMA busy_timeout = 1500")
                rows = conn.execute(sql, ids).fetchall()
                break
            except Exception:
                rows = None
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        if rows:
            for cid, title, preview in rows:
                label = _clean_session_title(title) or _clean_session_title(preview)
                if label:
                    cache[str(cid)] = label

    out: dict[str, str] = {}
    for cid in ids:
        if cid in cache and cache[cid]:
            out[cid] = cache[cid]
            continue
        # 仅在非测试自定义隔离路径（或显式配置 AGY_BRAIN_DIR）时回退 transcript 首句
        if summaries_db_path is None and not os.environ.get("AGY_CONVERSATIONS_DB_PATH"):
            fallback = _load_title_from_transcript(cid)
            if fallback:
                cache[cid] = fallback
                out[cid] = fallback
    return out


def format_session_display_name(row: dict[str, Any], include_short_id: bool = False) -> str:
    """生成人类可区分的会话标识：优先真实会话标题，缺失时回退 项目名 #短ID。"""
    title = _clean_session_title(row.get("title"))
    proj = str(row.get("project") or "").strip()
    cid = str(row.get("conversation_id") or "").strip()
    short_id = cid[:6] if cid else ""

    if title:
        if include_short_id and short_id:
            return f"{title} (#{short_id})"
        return title
    if proj and short_id:
        return f"{proj} #{short_id}"
    return proj or (f"#{short_id}" if short_id else "-")


def load_ledger_rows(db_path: str | None = None) -> list[dict[str, Any]]:
    path = db_path if db_path is not None else db_file_path()
    if not path or not os.path.exists(path):
        return []
    import sqlite3

    conn = sqlite3.connect(path, timeout=1.0)
    conn.row_factory = sqlite3.Row
    try:
        _init_ledger_schema(conn)
        cur = conn.execute("SELECT * FROM sessions ORDER BY last_seen DESC")
        rows = [dict(r) for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()

    # 仅在独立 CLI 查询路径按需只读补充会话标题，绝不影响单行状态栏热路径
    titles = load_agy_conversation_titles([str(r.get("conversation_id") or "") for r in rows])
    for r in rows:
        cid = str(r.get("conversation_id") or "")
        if cid in titles:
            r["title"] = titles[cid]
        else:
            r.setdefault("title", "")
    return rows


def _filter_rows(
    rows: list[dict[str, Any]],
    since_ts: float | None = None,
    model_substr: str | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    m_low = (model_substr or "").strip().lower()
    for r in rows:
        if since_ts is not None and float(r.get("last_seen") or 0.0) < since_ts:
            continue
        if m_low:
            hay = f"{r.get('model_id', '')} {r.get('model_name', '')} {r.get('model_family', '')}".lower()
            if m_low not in hay:
                continue
        out.append(r)
    return out


def _sort_rows(rows: list[dict[str, Any]], sort_key: str) -> list[dict[str, Any]]:
    if sort_key == "cost":
        return sorted(rows, key=lambda r: (float(r.get("cost_usd") or 0.0), float(r.get("last_seen") or 0.0)), reverse=True)
    if sort_key == "tokens":
        return sorted(rows, key=lambda r: (int(r.get("total_tokens") or 0), float(r.get("last_seen") or 0.0)), reverse=True)
    if sort_key == "cache":
        return sorted(rows, key=lambda r: (_row_cache_hit_pct(r) or -1.0, int(r.get("total_tokens") or 0)), reverse=True)
    return sorted(rows, key=lambda r: float(r.get("last_seen") or 0.0), reverse=True)


def render_sessions_report(
    rows: list[dict[str, Any]],
    sort_key: str = "cost",
    limit: int = 10,
    en: bool = False,
    now_ts: float | None = None,
) -> str:
    ts = time.time() if now_ts is None else float(now_ts)
    ordered = _sort_rows(rows, sort_key)[: max(1, limit)]
    if not ordered:
        return (
            f"{FG_GRAY}No local session records yet. Run agy with agy-quota-statusline enabled, or try `--demo`.{RESET}"
            if en
            else f"{FG_GRAY}暂无本地会话记录。正常使用 agy 一段时间后将自动入库，或运行 `sessions --demo` 预览。{RESET}"
        )

    title = (
        f"{BOLD}{FG_CYAN}agy-quota-statusline · Sessions (sorted by {sort_key}, top {len(ordered)}){RESET}"
        if en
        else f"{BOLD}{FG_CYAN}agy-quota-statusline · 会话消耗排行（按 {sort_key} 排序，共 {len(ordered)} 条）{RESET}"
    )
    hdr = (
        f"{FG_GRAY}"
        + _pad_visible("#", 3) + " "
        + _pad_visible("SESSION / TITLE", 28) + " "
        + _pad_visible("MODEL", 16) + " "
        + _pad_visible("TOKENS", 8, "right") + " "
        + _pad_visible("CACHE", 6, "right") + " "
        + _pad_visible("EST. USD", 10, "right") + " "
        + _pad_visible("ACTIVE", 8, "right")
        + f"{RESET}"
    )
    divider = f"{FG_GRAY}{'─' * 85}{RESET}"
    lines = [title, divider, hdr, divider]

    for idx, r in enumerate(ordered, start=1):
        cid_short = str(r.get("conversation_id") or "").strip()[:6]
        base_name = format_session_display_name(r, include_short_id=False)
        if cid_short and f"#{cid_short}" not in base_name:
            label = f"{_truncate_text(base_name, 20)} #{cid_short}"
        else:
            label = _truncate_text(base_name, 28)

        m_raw = str(r.get("model_name") or r.get("model_id") or "--")
        m_short = _truncate_text(
            format_model({"id": r.get("model_id", ""), "display_name": m_raw}, compact=True),
            16,
        )
        m_plain = _truncate_text(ANSI_RE.sub("", m_short), 16)

        tok_str = format_compact_tokens(int(r.get("total_tokens") or 0))
        c_pct = _row_cache_hit_pct(r)
        cache_str = f"{c_pct:.0f}%" if c_pct is not None else "--"
        usd = float(r.get("cost_usd") or 0.0)
        is_alert = bool(r.get("burn_alert")) or usd >= get_burn_alert_threshold_usd()
        usd_plain = f"~${usd:.2f}" if usd >= 0.01 else (f"~${usd:.3f}" if usd > 0 else "$0.00")
        if is_alert:
            usd_col = f"{BOLD}{FG_BRIGHT_RED}! {usd_plain}{RESET}"
        elif usd >= 2.0:
            usd_col = f"{FG_BRIGHT_YELLOW}{usd_plain}{RESET}"
        else:
            usd_col = f"{FG_GREEN}{usd_plain}{RESET}"

        ago = _format_relative_time(float(r.get("last_seen") or ts), ts, en=en)
        rank_str = f"{BOLD}{FG_BRIGHT_YELLOW}#{idx}{RESET}" if idx == 1 else f"{FG_GRAY}#{idx}{RESET}"
        name_col = f"{BOLD}{FG_WHITE}{label}{RESET}" if idx == 1 else label

        row_line = (
            _pad_visible(rank_str, 3) + " "
            + _pad_visible(name_col, 28) + " "
            + _pad_visible(f"{FG_CYAN}{m_plain}{RESET}", 16) + " "
            + _pad_visible(tok_str, 8, "right") + " "
            + _pad_visible(cache_str, 6, "right") + " "
            + _pad_visible(usd_col, 10, "right") + " "
            + _pad_visible(f"{FG_GRAY}{ago}{RESET}", 8, "right")
        )
        lines.append(row_line)

    note = (
        f"{FG_GRAY}Note: USD values are estimates from public token pricing when provider billing is unavailable.{RESET}"
        if en
        else f"{FG_GRAY}说明：未返回官方账单时，美元金额按模型公开单价估算，最终消耗以官方账单为准。{RESET}"
    )
    lines.append(divider)
    lines.append(note)
    return "\n".join(lines)


def render_status_summary(rows: list[dict[str, Any]], en: bool = False, now_ts: float | None = None) -> str:
    ts = time.time() if now_ts is None else float(now_ts)
    if not rows:
        return (
            f"{FG_GRAY}No local usage ledger found yet. Use agy with statusLine enabled, or run `status --demo`.{RESET}"
            if en
            else f"{FG_GRAY}暂无本地消耗账本数据。使用 agy 后将自动记录，或运行 `status --demo` 查看示例。{RESET}"
        )

    day_start = ts - 86400.0
    week_start = ts - 7 * 86400.0

    def _agg(subset: list[dict[str, Any]]) -> tuple[int, int, float, float | None, int]:
        toks = sum(int(r.get("total_tokens") or 0) for r in subset)
        usd = sum(float(r.get("cost_usd") or 0.0) for r in subset)
        alerts = sum(1 for r in subset if r.get("burn_alert"))
        cr = sum(int(r.get("cache_read_tokens") or 0) for r in subset)
        cc = sum(int(r.get("cache_create_tokens") or 0) for r in subset)
        inp = sum(int(r.get("input_tokens") or 0) for r in subset)
        if cr > 0:
            denom = max(inp, cr + cc) if inp > 0 else (cr + cc)
            avg_cache = clamp((cr / denom) * 100.0, 0.0, 100.0) if denom > 0 else None
        else:
            avg_cache = None
        return len(subset), toks, usd, avg_cache, alerts

    today_n, today_tok, today_usd, today_cache, today_alerts = _agg(_filter_rows(rows, since_ts=day_start))
    wk_n, wk_tok, wk_usd, wk_cache, wk_alerts = _agg(_filter_rows(rows, since_ts=week_start))
    all_n, all_tok, all_usd, all_cache, all_alerts = _agg(rows)

    def _fmt_row(lbl: str, cnt: int, tok: int, usd: float, c_pct: float | None, alerts: int) -> str:
        c_str = f"{c_pct:.0f}%" if c_pct is not None else "--"
        a_str = f" {FG_BRIGHT_RED}[!] {alerts}{RESET}" if alerts > 0 else ""
        return (
            _pad_visible(f"{BOLD}{lbl}{RESET}", 14) + " "
            + _pad_visible(str(cnt), 6, "right") + "  "
            + _pad_visible(format_compact_tokens(tok), 9, "right") + "  "
            + _pad_visible(f"{FG_GREEN}~${usd:.2f}{RESET}", 10, "right") + "  "
            + _pad_visible(f"{FG_CYAN}{c_str}{RESET}", 7, "right")
            + a_str
        )

    title = (
        f"{BOLD}{FG_CYAN}agy-quota-statusline v{__version__} · Local Usage Summary{RESET}"
        if en
        else f"{BOLD}{FG_CYAN}agy-quota-statusline v{__version__} · 本地消耗总览{RESET}"
    )
    divider = f"{FG_GRAY}{'─' * 62}{RESET}"
    hdr = (
        f"{FG_GRAY}"
        + _pad_visible("WINDOW" if en else "周期", 14) + " "
        + _pad_visible("CHATS" if en else "会话", 6, "right") + "  "
        + _pad_visible("TOKENS", 9, "right") + "  "
        + _pad_visible("EST. USD", 10, "right") + "  "
        + _pad_visible("CACHE", 7, "right")
        + f"{RESET}"
    )

    lines = [
        title,
        divider,
        hdr,
        divider,
        _fmt_row("Last 24h" if en else "近 24 小时", today_n, today_tok, today_usd, today_cache, today_alerts),
        _fmt_row("Last 7d" if en else "近 7 天", wk_n, wk_tok, wk_usd, wk_cache, wk_alerts),
        _fmt_row("All Time" if en else "历史累计", all_n, all_tok, all_usd, all_cache, all_alerts),
        divider,
    ]

    top_cost = _sort_rows(rows, "cost")[0]
    top_proj = format_session_display_name(top_cost, include_short_id=True)
    top_msg = (
        f"{FG_GRAY}Heaviest session:{RESET} {BOLD}{top_proj}{RESET} "
        f"({format_compact_tokens(int(top_cost.get('total_tokens') or 0))}, {FG_BRIGHT_YELLOW}~${float(top_cost.get('cost_usd') or 0.0):.2f}{RESET})"
        if en
        else f"{FG_GRAY}最高消耗会话：{RESET}{BOLD}{top_proj}{RESET} "
        f"({format_compact_tokens(int(top_cost.get('total_tokens') or 0))}，{FG_BRIGHT_YELLOW}~${float(top_cost.get('cost_usd') or 0.0):.2f}{RESET})"
    )
    lines.append(top_msg)

    # 若配置了日／周预算上限，追加预算进度条与超支告警
    budget = evaluate_budget_status(today_usd, wk_usd)
    if budget["configured"]:
        lines.append(divider)
        lines.append(f"{BOLD}{'Budget Guard' if en else '预算守护'}{RESET}")
        for key, lbl_zh, lbl_en in (
            ("daily", "日预算", "Daily "),
            ("weekly", "周预算", "Weekly"),
        ):
            info = budget.get(key)
            if not info:
                continue
            pct = float(info["pct"])
            lvl = info["level"]
            col = FG_BRIGHT_RED if lvl == "exceeded" else (FG_BRIGHT_YELLOW if lvl == "warn" else FG_GREEN)
            bar = format_bar(clamp(pct, 0.0, 100.0), 16, col)
            tag = (
                f" {BOLD}{FG_BRIGHT_RED}[!] {'OVER' if en else '已超支'}{RESET}"
                if lvl == "exceeded"
                else (f" {FG_BRIGHT_YELLOW}{'WARN' if en else '接近上限'}{RESET}" if lvl == "warn" else "")
            )
            lbl = lbl_en if en else lbl_zh
            lines.append(
                "  "
                + _pad_visible(f"{FG_GRAY}{lbl}{RESET}", 8) + " "
                + bar + " "
                + _pad_visible(f"{col}{pct:5.0f}%{RESET}", 6, "right") + "  "
                + f"{col}~${info['used_usd']:.2f}{RESET}{FG_GRAY} / ${info['limit_usd']:.2f}{RESET}"
                + tag
            )

    return "\n".join(lines)


def load_daily_rows(db_path: str | None = None) -> list[dict[str, Any]]:
    """读取按日增量表 daily_usage；若旧库仅有 sessions 记录则自动按 last_seen 本地日期兜底聚合。"""
    path = db_path if db_path is not None else db_file_path()
    if not path or not os.path.exists(path):
        return []
    import sqlite3

    conn = sqlite3.connect(path, timeout=1.0)
    conn.row_factory = sqlite3.Row
    try:
        _init_ledger_schema(conn)
        rows = [dict(r) for r in conn.execute("SELECT * FROM daily_usage ORDER BY day DESC").fetchall()]
        if rows:
            return rows
        # 兼容 v0.4.0 既有账本：无 daily_usage 时从 sessions 回退按日汇总
        sess_rows = [dict(r) for r in conn.execute("SELECT * FROM sessions").fetchall()]
    except Exception:
        return []
    finally:
        conn.close()

    if not sess_rows:
        return []
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for s in sess_rows:
        last_ts = float(s.get("last_seen") or 0.0)
        if last_ts <= 0.0:
            continue
        day_k = _local_day_str(last_ts)
        fam_k = str(s.get("model_family") or "").strip().lower() or "other"
        key = (day_k, fam_k)
        slot = grouped.setdefault(
            key,
            {
                "day": day_k,
                "model_family": fam_k,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_create_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
                "sessions_touched": 0,
                "burn_alerts": 0,
            },
        )
        slot["input_tokens"] += int(s.get("input_tokens") or 0)
        slot["output_tokens"] += int(s.get("output_tokens") or 0)
        slot["cache_read_tokens"] += int(s.get("cache_read_tokens") or 0)
        slot["cache_create_tokens"] += int(s.get("cache_create_tokens") or 0)
        slot["total_tokens"] += int(s.get("total_tokens") or 0)
        slot["cost_usd"] = round(slot["cost_usd"] + float(s.get("cost_usd") or 0.0), 6)
        slot["sessions_touched"] += 1
        slot["burn_alerts"] += 1 if s.get("burn_alert") else 0
    return sorted(grouped.values(), key=lambda x: x["day"], reverse=True)


def demo_daily_rows(today_date: date | None = None, weeks: int = 12) -> list[dict[str, Any]]:
    """生成有机分布的多周多模型家族离线演示日数据（用于 daily/weekly/monthly --demo）。"""
    today = today_date or date.today()
    total_days = max(weeks * 7, 150)
    rows: list[dict[str, Any]] = []
    # 确定性伪随机权重，呈现真实工作日高、周末低的节奏
    for offset in range(total_days):
        d = today - timedelta(days=offset)
        wd = d.weekday()
        seed = (d.year * 37 + d.month * 101 + d.day * 29) % 17
        if wd >= 5 and seed < 9:
            continue
        if wd < 5 and seed == 0:
            continue
        base_tok = (85_000 + seed * 28_000) * (1.25 if wd in (1, 2, 3) else 0.72)
        if offset in (2, 11, 27):
            base_tok *= 1.85  # 模拟高峰日

        # 按模型家族拆分（Gemini 约 58%，Claude 约 32%，GPT 约 10%）
        splits = [
            ("gemini", 0.58, 3.0 / 1_000_000.0, 0.72),
            ("claude", 0.32, 5.2 / 1_000_000.0, 0.61),
            ("gpt", 0.10, 2.4 / 1_000_000.0, 0.50),
        ]
        day_str = d.strftime("%Y-%m-%d")
        for fam, ratio, rate_per_tok, cache_ratio in splits:
            if fam == "gpt" and seed % 3 != 0:
                continue
            tot = int(base_tok * ratio)
            if tot <= 0:
                continue
            out_t = int(tot * 0.14)
            in_t = tot - out_t
            cr_t = int(in_t * cache_ratio)
            cc_t = int(in_t * 0.06)
            usd = round(tot * rate_per_tok, 4)
            rows.append(
                {
                    "day": day_str,
                    "model_family": fam,
                    "input_tokens": in_t,
                    "output_tokens": out_t,
                    "cache_read_tokens": cr_t,
                    "cache_create_tokens": cc_t,
                    "total_tokens": tot,
                    "cost_usd": usd,
                    "sessions_touched": 1 + (seed % 3 if fam == "gemini" else 0),
                    "burn_alerts": 1 if (offset == 2 and fam == "claude") else 0,
                }
            )
    return rows


def _filter_daily_rows(rows: list[dict[str, Any]], model_substr: str | None = None) -> list[dict[str, Any]]:
    m_low = (model_substr or "").strip().lower()
    if not m_low:
        return list(rows)
    return [r for r in rows if m_low in str(r.get("model_family") or "").lower()]


def _calc_cache_pct(inp: int, cr: int, cc: int) -> float | None:
    if cr <= 0:
        return None
    denom = max(inp, cr + cc) if inp > 0 else (cr + cc)
    return clamp((cr / denom) * 100.0, 0.0, 100.0) if denom > 0 else None


def _heat_level(tokens: int, max_tokens: int) -> int:
    if tokens <= 0 or max_tokens <= 0:
        return 0
    ratio = tokens / float(max_tokens)
    if ratio <= 0.25:
        return 1
    if ratio <= 0.55:
        return 2
    if ratio <= 0.82:
        return 3
    return 4


def _heat_cell(level: int) -> str:
    if level <= 0:
        return f"{FG_GRAY}· {RESET}"
    if level == 1:
        return f"{FG_CYAN}▪ {RESET}"
    if level == 2:
        return f"{FG_GREEN}■ {RESET}"
    if level == 3:
        return f"{FG_BRIGHT_YELLOW}■ {RESET}"
    return f"{FG_BRIGHT_RED}■ {RESET}"


def render_daily_heatmap(
    rows: list[dict[str, Any]],
    weeks: int = 12,
    en: bool = False,
    today_date: date | None = None,
) -> str:
    """渲染 N 周 GitHub 风格标准 ANSI 16 色终端日热力图及周期汇总。"""
    weeks = max(4, min(26, int(weeks)))
    today = today_date or date.today()
    if not rows:
        return (
            f"{FG_GRAY}No local daily usage records yet. Use agy with statusLine enabled, or run `daily --demo`.{RESET}"
            if en
            else f"{FG_GRAY}暂无本地按日消耗记录。正常使用 agy 后将自动按日累加，或运行 `daily --demo` 预览。{RESET}"
        )

    # 按自然周（周一为第 0 行）对齐网格
    end_sunday = today + timedelta(days=(6 - today.weekday()))
    start_monday = end_sunday - timedelta(days=weeks * 7 - 1)

    by_day: dict[str, dict[str, Any]] = {}
    for r in rows:
        dk = str(r.get("day") or "")
        if not dk:
            continue
        slot = by_day.setdefault(
            dk,
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_create_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
                "sessions_touched": 0,
                "burn_alerts": 0,
            },
        )
        slot["input_tokens"] += int(r.get("input_tokens") or 0)
        slot["output_tokens"] += int(r.get("output_tokens") or 0)
        slot["cache_read_tokens"] += int(r.get("cache_read_tokens") or 0)
        slot["cache_create_tokens"] += int(r.get("cache_create_tokens") or 0)
        slot["total_tokens"] += int(r.get("total_tokens") or 0)
        slot["cost_usd"] += float(r.get("cost_usd") or 0.0)
        slot["sessions_touched"] += int(r.get("sessions_touched") or 0)
        slot["burn_alerts"] += int(r.get("burn_alerts") or 0)

    # 计算窗口内指标与峰值
    win_tok = 0
    win_in = 0
    win_cr = 0
    win_cc = 0
    win_usd = 0.0
    win_alerts = 0
    active_days = 0
    max_day_tok = 0
    peak_day = ""
    peak_usd = 0.0

    wk7_start = today - timedelta(days=6)
    wk7_tok = 0
    wk7_usd = 0.0
    wk7_in = 0
    wk7_cr = 0
    wk7_cc = 0
    wk7_days = 0

    for offset in range(weeks * 7):
        d = start_monday + timedelta(days=offset)
        if d > today:
            continue
        dk = d.strftime("%Y-%m-%d")
        info = by_day.get(dk)
        if not info or info["total_tokens"] <= 0:
            continue
        t = info["total_tokens"]
        u = info["cost_usd"]
        active_days += 1
        win_tok += t
        win_in += info["input_tokens"]
        win_cr += info["cache_read_tokens"]
        win_cc += info["cache_create_tokens"]
        win_usd += u
        win_alerts += info["burn_alerts"]
        if t > max_day_tok:
            max_day_tok = t
            peak_day = dk
            peak_usd = u
        if d >= wk7_start:
            wk7_days += 1
            wk7_tok += t
            wk7_usd += u
            wk7_in += info["input_tokens"]
            wk7_cr += info["cache_read_tokens"]
            wk7_cc += info["cache_create_tokens"]

    # 月份刻度行
    month_chars = [" "] * (weeks * 2 + 4)
    last_month = -1
    for col in range(weeks):
        col_date = start_monday + timedelta(days=col * 7)
        if col_date.month != last_month:
            last_month = col_date.month
            lbl = col_date.strftime("%b") if en else f"{col_date.month}月"
            pos = col * 2
            if pos + len(lbl) < len(month_chars):
                for j, ch in enumerate(lbl):
                    month_chars[pos + j] = ch
    month_line = "     " + f"{FG_GRAY}{''.join(month_chars).rstrip()}{RESET}"

    day_labels = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun") if en else ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
    grid_lines = [month_line]
    for row_idx in range(7):
        lbl = day_labels[row_idx] if row_idx in (0, 2, 4, 6) else ""
        prefix = _pad_visible(f"{FG_GRAY}{lbl}{RESET}", 4) + " "
        cells: list[str] = []
        for col in range(weeks):
            d = start_monday + timedelta(days=col * 7 + row_idx)
            if d > today:
                cells.append("  ")
            else:
                dk = d.strftime("%Y-%m-%d")
                tok = by_day[dk]["total_tokens"] if dk in by_day else 0
                cells.append(_heat_cell(_heat_level(tok, max_day_tok)))
        grid_lines.append(prefix + "".join(cells).rstrip())

    legend = (
        f"     {FG_GRAY}{'Less' if en else '少'} "
        + "".join(_heat_cell(lv) for lv in range(5)).rstrip()
        + f" {FG_GRAY}{'More' if en else '多'}{RESET}"
    )

    title = (
        f"{BOLD}{FG_CYAN}agy-quota-statusline · Daily Token Heatmap (Last {weeks} Weeks){RESET}"
        if en
        else f"{BOLD}{FG_CYAN}agy-quota-statusline · 每日消耗热力图（近 {weeks} 周）{RESET}"
    )
    divider = f"{FG_GRAY}{'─' * 66}{RESET}"

    c7 = _calc_cache_pct(wk7_in, wk7_cr, wk7_cc)
    cw = _calc_cache_pct(win_in, win_cr, win_cc)
    c7_str = f"{c7:.0f}%" if c7 is not None else "--"
    cw_str = f"{cw:.0f}%" if cw is not None else "--"
    peak_str = (
        f"{peak_day} ({format_compact_tokens(max_day_tok)}, ~${peak_usd:.2f})"
        if peak_day
        else "--"
    )

    if en:
        s1 = (
            f"{BOLD}Last 7d:{RESET} {format_compact_tokens(wk7_tok)}  ·  "
            f"{FG_GREEN}~${wk7_usd:.2f}{RESET}  ·  "
            f"{FG_GRAY}cache{RESET} {FG_CYAN}{c7_str}{RESET}  ·  {wk7_days} active days"
        )
        s2 = (
            f"{BOLD}{weeks}w Total:{RESET} {format_compact_tokens(win_tok)}  ·  "
            f"{FG_BRIGHT_YELLOW}~${win_usd:.2f}{RESET}  ·  "
            f"{FG_GRAY}cache{RESET} {FG_CYAN}{cw_str}{RESET}  ·  {active_days} active days"
        )
        s3 = f"{FG_GRAY}Peak day:{RESET} {BOLD}{peak_str}{RESET}" + (
            f"  ·  {FG_BRIGHT_RED}[!] {win_alerts} burn alert(s){RESET}" if win_alerts > 0 else ""
        )
    else:
        s1 = (
            f"{BOLD}近 7 天：{RESET}{format_compact_tokens(wk7_tok)}  ·  "
            f"{FG_GREEN}~${wk7_usd:.2f}{RESET}  ·  "
            f"{FG_GRAY}cache{RESET} {FG_CYAN}{c7_str}{RESET}  ·  活跃 {wk7_days} 天"
        )
        s2 = (
            f"{BOLD}近 {weeks} 周：{RESET}{format_compact_tokens(win_tok)}  ·  "
            f"{FG_BRIGHT_YELLOW}~${win_usd:.2f}{RESET}  ·  "
            f"{FG_GRAY}cache{RESET} {FG_CYAN}{cw_str}{RESET}  ·  活跃 {active_days} 天"
        )
        s3 = f"{FG_GRAY}单日峰值：{RESET}{BOLD}{peak_str}{RESET}" + (
            f"  ·  {FG_BRIGHT_RED}[!] 烧钱红警 {win_alerts} 次{RESET}" if win_alerts > 0 else ""
        )

    return "\n".join([title, divider, *grid_lines, "", legend, divider, s1, s2, s3])


def _aggregate_periods(rows: list[dict[str, Any]], period: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按 weekly (YYYY-Www) 或 monthly (YYYY-MM) 聚合周期行及对应模型家族占比。"""
    buckets: dict[str, dict[str, Any]] = {}
    day_sets: dict[str, set[str]] = {}

    for r in rows:
        dk = str(r.get("day") or "")
        if len(dk) < 10:
            continue
        try:
            d = date.fromisoformat(dk[:10])
        except ValueError:
            continue
        if period == "weekly":
            iso = d.isocalendar()
            pkey = f"{iso.year}-W{iso.week:02d}"
        else:
            pkey = dk[:7]

        slot = buckets.setdefault(
            pkey,
            {
                "period": pkey,
                "active_days": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_create_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
                "burn_alerts": 0,
                "by_family": {},
            },
        )
        tok = int(r.get("total_tokens") or 0)
        usd = float(r.get("cost_usd") or 0.0)
        if tok > 0 or usd > 0.0:
            day_sets.setdefault(pkey, set()).add(dk[:10])
        slot["input_tokens"] += int(r.get("input_tokens") or 0)
        slot["output_tokens"] += int(r.get("output_tokens") or 0)
        slot["cache_read_tokens"] += int(r.get("cache_read_tokens") or 0)
        slot["cache_create_tokens"] += int(r.get("cache_create_tokens") or 0)
        slot["total_tokens"] += tok
        slot["cost_usd"] = round(slot["cost_usd"] + usd, 6)
        slot["burn_alerts"] += int(r.get("burn_alerts") or 0)

        fam = str(r.get("model_family") or "").strip().lower() or "other"
        fslot = slot["by_family"].setdefault(fam, {"family": fam, "total_tokens": 0, "cost_usd": 0.0})
        fslot["total_tokens"] += tok
        fslot["cost_usd"] = round(fslot["cost_usd"] + usd, 6)

    for pkey, slot in buckets.items():
        slot["active_days"] = len(day_sets.get(pkey, set()))

    ordered = sorted(buckets.values(), key=lambda x: x["period"], reverse=True)
    return ordered, []


def render_period_report(
    rows: list[dict[str, Any]],
    period: str = "weekly",
    limit: int = 8,
    en: bool = False,
) -> str:
    """渲染 weekly / monthly 周期趋势表与底部模型家族消耗拆解条。"""
    ordered, _ = _aggregate_periods(rows, period)
    selected = ordered[: max(1, limit)]
    if not selected:
        cmd = "weekly" if period == "weekly" else "monthly"
        return (
            f"{FG_GRAY}No local {cmd} records yet. Use agy with statusLine enabled, or run `{cmd} --demo`.{RESET}"
            if en
            else f"{FG_GRAY}暂无本地{'周' if period == 'weekly' else '月'}度消耗记录，或运行 `{cmd} --demo` 预览。{RESET}"
        )

    max_tok = max((s["total_tokens"] for s in selected), default=1) or 1
    if period == "weekly":
        title = (
            f"{BOLD}{FG_CYAN}agy-quota-statusline · Weekly Usage (Last {len(selected)} Weeks){RESET}"
            if en
            else f"{BOLD}{FG_CYAN}agy-quota-statusline · 周度消耗报表（近 {len(selected)} 周）{RESET}"
        )
    else:
        title = (
            f"{BOLD}{FG_CYAN}agy-quota-statusline · Monthly Usage (Last {len(selected)} Months){RESET}"
            if en
            else f"{BOLD}{FG_CYAN}agy-quota-statusline · 月度消耗报表（近 {len(selected)} 个月）{RESET}"
        )

    divider = f"{FG_GRAY}{'─' * 74}{RESET}"
    hdr = (
        f"{FG_GRAY}"
        + _pad_visible("PERIOD" if en else "周期", 10) + " "
        + _pad_visible("DAYS" if en else "天数", 5, "right") + "  "
        + _pad_visible("TOKENS", 9, "right") + "  "
        + _pad_visible("CACHE", 6, "right") + "  "
        + _pad_visible("EST. USD", 10, "right") + "  "
        + _pad_visible("TREND" if en else "趋势", 16)
        + f"{RESET}"
    )
    lines = [title, divider, hdr, divider]

    fam_totals: dict[str, dict[str, Any]] = {}
    grand_tok = 0
    grand_usd = 0.0

    for idx, s in enumerate(selected):
        tok = s["total_tokens"]
        usd = s["cost_usd"]
        grand_tok += tok
        grand_usd += usd
        for fam, fdata in s["by_family"].items():
            ft = fam_totals.setdefault(fam, {"family": fam, "total_tokens": 0, "cost_usd": 0.0})
            ft["total_tokens"] += fdata["total_tokens"]
            ft["cost_usd"] += fdata["cost_usd"]

        c_pct = _calc_cache_pct(s["input_tokens"], s["cache_read_tokens"], s["cache_create_tokens"])
        c_str = f"{c_pct:.0f}%" if c_pct is not None else "--"
        bar_pct = clamp((tok / float(max_tok)) * 100.0, 0.0, 100.0)
        bar_col = FG_BRIGHT_YELLOW if idx == 0 else FG_CYAN
        bar_str = format_bar(bar_pct, 14, bar_col)
        usd_col = FG_BRIGHT_RED if usd >= 25.0 else (FG_BRIGHT_YELLOW if usd >= 10.0 else FG_GREEN)
        p_lbl = f"{BOLD}{FG_WHITE}{s['period']}{RESET}" if idx == 0 else s["period"]

        lines.append(
            _pad_visible(p_lbl, 10) + " "
            + _pad_visible(str(s["active_days"]), 5, "right") + "  "
            + _pad_visible(format_compact_tokens(tok), 9, "right") + "  "
            + _pad_visible(f"{FG_CYAN}{c_str}{RESET}", 6, "right") + "  "
            + _pad_visible(f"{usd_col}~${usd:.2f}{RESET}", 10, "right") + "  "
            + bar_str
        )

    lines.append(divider)
    fam_hdr = (
        f"{BOLD}Model Family Breakdown{RESET} ({format_compact_tokens(grand_tok)}, {FG_GREEN}~${grand_usd:.2f}{RESET})"
        if en
        else f"{BOLD}模型家族消耗占比{RESET}（合计 {format_compact_tokens(grand_tok)}，{FG_GREEN}~${grand_usd:.2f}{RESET}）"
    )
    lines.append(fam_hdr)

    fam_colors = {"gemini": FG_CYAN, "claude": FG_MAGENTA, "gpt": FG_GREEN, "other": FG_GRAY}
    for fdata in sorted(fam_totals.values(), key=lambda x: x["total_tokens"], reverse=True):
        share = (fdata["total_tokens"] / float(grand_tok) * 100.0) if grand_tok > 0 else 0.0
        fcol = fam_colors.get(fdata["family"], FG_GRAY)
        fbar = format_bar(share, 14, fcol)
        lines.append(
            "  "
            + _pad_visible(f"{fcol}{fdata['family']}{RESET}", 9) + " "
            + fbar + " "
            + _pad_visible(f"{share:4.0f}%", 5, "right") + "  "
            + _pad_visible(format_compact_tokens(fdata["total_tokens"]), 9, "right") + "  "
            + _pad_visible(f"~${fdata['cost_usd']:.2f}", 9, "right")
        )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Phase 3 (v0.6.0): 纯标准库实时侧边栏 `sidebar`、分屏启动器与子命令拼写纠错
# ---------------------------------------------------------------------------
KNOWN_SUBCOMMANDS = ("status", "sessions", "daily", "weekly", "monthly", "sidebar", "open", "doctor", "export", "help")
SIDEBAR_LIVE_TTL_SECONDS = 15.0
SIDEBAR_RATE_DISPLAY_TTL_SECONDS = 300.0


def _suggest_subcommand(bad_cmd: str) -> str | None:
    """对拼写错误的子命令提供最相近建议（如 stauts -> status）。"""
    cleaned = (bad_cmd or "").strip().lower()
    if not cleaned:
        return None
    import difflib

    matches = difflib.get_close_matches(cleaned, KNOWN_SUBCOMMANDS, n=1, cutoff=0.6)
    return matches[0] if matches else None


def _truncate_ansi(text: str, max_width: int) -> str:
    """按可见宽度安全截断带 ANSI 颜色序列的单行文本，避免窄屏折行。"""
    if max_width <= 0:
        return ""
    if visible_width(text) <= max_width:
        return text

    out: list[str] = []
    w = 0
    i = 0
    has_ansi = False
    n = len(text)
    limit = max(0, max_width - 1)
    while i < n:
        if text[i] == "\x1b":
            m = ANSI_RE.match(text, i)
            if m:
                out.append(m.group(0))
                has_ansi = True
                i = m.end()
                continue
        ch = text[i]
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if w + cw > limit:
            break
        out.append(ch)
        w += cw
        i += 1
    out.append("…")
    if has_ansi:
        out.append(RESET)
    return "".join(out)


def _render_kv_row(left: str, right: str, width: int) -> str:
    """左右对齐排布单行键值，确保总宽度不超过 width 且不折行。"""
    rw = visible_width(right)
    if rw >= width:
        return _truncate_ansi(right, width)
    avail_left = max(1, width - rw - 1)
    left_fit = _truncate_ansi(left, avail_left)
    gap = max(1, width - visible_width(left_fit) - rw)
    return f"{left_fit}{' ' * gap}{right}"


def _extract_quota_snapshot_from_state(
    state: dict[str, Any],
    now_ts: float,
    preferred_conv: str | None = None,
) -> dict[str, Any]:
    """从状态缓存中提取最新（或指定会话）的 5h / 周配额快照并实时折算倒计时。"""
    chosen_slot: dict[str, Any] | None = None
    if preferred_conv:
        pref = preferred_conv.strip()
        if pref in state and isinstance(state[pref], dict) and isinstance(state[pref].get("quota_cache"), dict):
            chosen_slot = state[pref]
        else:
            for cid, slot in state.items():
                if (
                    isinstance(slot, dict)
                    and isinstance(slot.get("quota_cache"), dict)
                    and (cid == pref or cid.startswith(pref))
                ):
                    chosen_slot = slot
                    break

    if chosen_slot is None:
        best_ts = -1.0
        for slot in state.values():
            if not isinstance(slot, dict):
                continue
            qc = slot.get("quota_cache")
            if not isinstance(qc, dict):
                continue
            if not (isinstance(qc.get("5h"), dict) or isinstance(qc.get("weekly"), dict)):
                continue
            upd = float(slot.get("updated_at") or 0.0)
            if upd >= best_ts:
                best_ts = upd
                chosen_slot = slot

    def _parse_entry(entry: Any) -> dict[str, Any] | None:
        if not isinstance(entry, dict):
            return None
        frac = entry.get("fraction")
        pct = clamp(float(frac) * 100.0, 0.0, 100.0) if isinstance(frac, (int, float)) else None
        reset_sec: int | None = None
        reset_ep = entry.get("reset_epoch")
        if isinstance(reset_ep, (int, float)):
            reset_sec = max(0, int(round(float(reset_ep) - now_ts)))
        else:
            bkt = entry.get("bucket")
            if isinstance(bkt, dict) and isinstance(bkt.get("_reset_sec"), (int, float)):
                reset_sec = max(0, int(bkt["_reset_sec"]))
        return {
            "id": str(entry.get("id") or ""),
            "pct": round(pct, 1) if pct is not None else None,
            "reset_sec": reset_sec,
            "updated_at": float(entry.get("updated_at") or 0.0),
        }

    if chosen_slot is None:
        return {"family": None, "5h": None, "weekly": None, "updated_at": 0.0}

    qc = chosen_slot.get("quota_cache") if isinstance(chosen_slot.get("quota_cache"), dict) else {}
    return {
        "family": qc.get("family") or chosen_slot.get("last_family"),
        "5h": _parse_entry(qc.get("5h")),
        "weekly": _parse_entry(qc.get("weekly")),
        "updated_at": float(chosen_slot.get("updated_at") or 0.0),
    }


def _compact_model_short(model_name: str, model_id: str) -> str:
    """将模型名压缩为适合窄屏侧边栏展示的简短标签。"""
    raw = (model_name or model_id or "-").strip()
    compact = format_model({"id": model_id, "display_name": raw}, compact=True)
    return compact or raw


def load_sidebar_snapshot(
    db_path: str | None = None,
    state_path: str | None = None,
    now_ts: float | None = None,
    session_filter: str | None = None,
    model_substr: str | None = None,
    limit: int = 6,
) -> dict[str, Any]:
    """只读聚合本地 SQLite 账本与状态缓存，生成 sidebar 所需的结构化快照。"""
    ts = time.time() if now_ts is None else float(now_ts)
    rows = load_ledger_rows(db_path=db_path)
    daily_rows = load_daily_rows(db_path=db_path)
    state = load_speed_state(state_path or state_file_path())

    # 融合 state 里的实时输出速率与活跃标记
    enriched: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        cid = str(item.get("conversation_id") or "")
        slot = state.get(cid) if isinstance(state.get(cid), dict) else None
        is_live = False
        rate: float | None = None
        if slot is not None:
            upd = float(slot.get("updated_at") or 0.0)
            recent = 0.0 <= (ts - upd) <= SIDEBAR_LIVE_TTL_SECONDS
            is_live = recent and (
                bool(slot.get("was_active", False))
                or str(item.get("agent_state") or "").lower() in ACTIVE_STATES
            )
            lr = slot.get("last_rate")
            rt = slot.get("rate_ts")
            if (
                isinstance(lr, (int, float))
                and lr > 0.0
                and isinstance(rt, (int, float))
                and 0.0 <= (ts - float(rt)) <= SIDEBAR_RATE_DISPLAY_TTL_SECONDS
            ):
                rate = round(float(lr), 1)
        else:
            last_seen = float(item.get("last_seen") or 0.0)
            is_live = (
                0.0 <= (ts - last_seen) <= SIDEBAR_LIVE_TTL_SECONDS
                and str(item.get("agent_state") or "").lower() in ACTIVE_STATES
            )
        item["is_live"] = is_live
        item["output_rate"] = rate
        enriched.append(item)

    # 计算今日汇总（优先按 daily_usage 当日行，缺失时回退近 24h 会话）
    today_str = _local_day_str(ts)
    today_daily = [d for d in daily_rows if d.get("day") == today_str]
    today_sessions = _filter_rows(enriched, since_ts=ts - 86400.0)
    if today_daily:
        today_tokens = sum(int(d.get("total_tokens") or 0) for d in today_daily)
        today_usd = round(sum(float(d.get("cost_usd") or 0.0) for d in today_daily), 4)
        today_in = sum(int(d.get("input_tokens") or 0) for d in today_daily)
        today_cr = sum(int(d.get("cache_read_tokens") or 0) for d in today_daily)
        today_cc = sum(int(d.get("cache_create_tokens") or 0) for d in today_daily)
        today_cache = _calc_cache_pct(today_in, today_cr, today_cc)
        today_burn_alerts = max(
            sum(int(d.get("burn_alerts") or 0) for d in today_daily),
            sum(1 for r in today_sessions if r.get("burn_alert")),
        )
    else:
        today_tokens = sum(int(r.get("total_tokens") or 0) for r in today_sessions)
        today_usd = round(sum(float(r.get("cost_usd") or 0.0) for r in today_sessions), 4)
        today_in = sum(int(r.get("input_tokens") or 0) for r in today_sessions)
        today_cr = sum(int(r.get("cache_read_tokens") or 0) for r in today_sessions)
        today_cc = sum(int(r.get("cache_create_tokens") or 0) for r in today_sessions)
        today_cache = _calc_cache_pct(today_in, today_cr, today_cc)
        today_burn_alerts = sum(1 for r in today_sessions if r.get("burn_alert"))

    filtered = _filter_rows(enriched, model_substr=model_substr)
    ordered = sorted(
        filtered,
        key=lambda r: (1 if r.get("is_live") else 0, float(r.get("last_seen") or 0.0)),
        reverse=True,
    )

    focused: dict[str, Any] | None = None
    if session_filter:
        needle = session_filter.strip().lower()
        for r in ordered:
            cid = str(r.get("conversation_id") or "").lower()
            if cid == needle:
                focused = r
                break
        if focused is None:
            for r in ordered:
                cid = str(r.get("conversation_id") or "").lower()
                if cid.startswith(needle) or needle in cid:
                    focused = r
                    break

    preferred_cid = str(focused.get("conversation_id")) if focused else (session_filter or None)
    quota_snap = _extract_quota_snapshot_from_state(state, ts, preferred_conv=preferred_cid)
    week_cutoff = (datetime.fromtimestamp(ts).date() - timedelta(days=6)).isoformat()
    week_usd = (
        round(sum(float(d.get("cost_usd") or 0.0) for d in daily_rows if str(d.get("day") or "") >= week_cutoff), 4)
        if daily_rows
        else round(sum(float(r.get("cost_usd") or 0.0) for r in _filter_rows(enriched, since_ts=ts - 7 * 86400.0)), 4)
    )
    budget_snap = evaluate_budget_status(today_usd, week_usd)

    return {
        "version": __version__,
        "generated_at": ts,
        "quota": quota_snap,
        "budget": budget_snap,
        "today": {
            "day": today_str,
            "total_tokens": today_tokens,
            "cost_usd": today_usd,
            "cache_hit_pct": round(today_cache, 1) if today_cache is not None else None,
            "sessions_count": len(today_sessions),
            "live_count": sum(1 for r in enriched if r.get("is_live")),
            "burn_alerts": today_burn_alerts,
        },
        "total_sessions": len(ordered),
        "session_filter": session_filter,
        "focused_session": focused,
        "sessions": ordered[: max(1, limit)],
    }


def demo_sidebar_snapshot(
    now_ts: float | None = None,
    tick: int = 0,
    session_filter: str | None = None,
    model_substr: str | None = None,
    limit: int = 6,
) -> dict[str, Any]:
    """生成高保真侧边栏演示快照（支持按 tick 微幅跳动速率与倒计时）。"""
    ts = time.time() if now_ts is None else float(now_ts)
    rows = demo_ledger_rows(now_ts=ts)
    # 注入示例实时速率与活跃状态
    demo_rates = (91.4, 78.2, None, None)
    enriched: list[dict[str, Any]] = []
    for idx, r in enumerate(rows):
        item = dict(r)
        base_rate = demo_rates[idx] if idx < len(demo_rates) else None
        if idx == 0:
            item["is_live"] = True
            item["output_rate"] = round((base_rate or 90.0) + ((tick % 5) - 2) * 2.3, 1)
        elif idx == 1:
            item["is_live"] = True
            item["output_rate"] = round((base_rate or 78.0) + ((tick % 3) - 1) * 1.8, 1)
        else:
            item["is_live"] = False
            item["output_rate"] = base_rate
        enriched.append(item)

    filtered = _filter_rows(enriched, model_substr=model_substr)
    focused: dict[str, Any] | None = None
    if session_filter:
        needle = session_filter.strip().lower()
        for r in filtered:
            cid = str(r.get("conversation_id") or "").lower()
            if cid == needle or cid.startswith(needle) or needle in cid:
                focused = r
                break

    five_h_rem = max(60, 2 * 3600 + 45 * 60 - tick)
    wk_rem = max(3600, 6 * 86400 + 4 * 3600 - tick)
    today_in = sum(int(r.get("input_tokens") or 0) for r in enriched[:3])
    today_cr = sum(int(r.get("cache_read_tokens") or 0) for r in enriched[:3])
    today_cc = sum(int(r.get("cache_create_tokens") or 0) for r in enriched[:3])
    today_cache = _calc_cache_pct(today_in, today_cr, today_cc)

    demo_today_usd = round(sum(float(r.get("cost_usd") or 0.0) for r in enriched[:3]), 4)
    demo_week_usd = round(sum(float(r.get("cost_usd") or 0.0) for r in enriched), 4)
    return {
        "version": __version__,
        "generated_at": ts,
        "quota": {
            "family": "gemini",
            "5h": {"id": "gemini_5h_quota", "pct": 78.0, "reset_sec": five_h_rem, "updated_at": ts},
            "weekly": {"id": "gemini_weekly_quota", "pct": 92.0, "reset_sec": wk_rem, "updated_at": ts},
            "updated_at": ts,
        },
        "budget": evaluate_budget_status(demo_today_usd, demo_week_usd),
        "today": {
            "day": _local_day_str(ts),
            "total_tokens": sum(int(r.get("total_tokens") or 0) for r in enriched[:3]),
            "cost_usd": demo_today_usd,
            "cache_hit_pct": round(today_cache, 1) if today_cache is not None else 76.0,
            "sessions_count": 3,
            "live_count": 2,
            "burn_alerts": 1,
        },
        "total_sessions": len(filtered),
        "session_filter": session_filter,
        "focused_session": focused,
        "sessions": filtered[: max(1, limit)],
    }


def render_sidebar_frame_with_layout(
    snapshot: dict[str, Any],
    width: int = 42,
    height: int = 30,
    en: bool = False,
    interval: float = 1.0,
    demo: bool = False,
    now_ts: float | None = None,
    selected_idx: int | None = None,
    notice: str | None = None,
    notice_is_error: bool = False,
) -> tuple[str, dict[int, int], list[dict[str, Any]]]:
    """渲染单帧侧边栏，并返回 (帧文本, 1-based 行号 -> 会话索引映射, 当前展示会话列表)。"""
    w = max(28, min(120, int(width)))
    h = max(14, int(height))
    ts = float(snapshot.get("generated_at") or (time.time() if now_ts is None else now_ts))
    divider = f"{FG_GRAY}{'─' * w}{RESET}"
    hit_map: dict[int, int] = {}
    shown_sessions: list[dict[str, Any]] = []

    clock = datetime.fromtimestamp(ts).strftime("%H:%M:%S")
    badge = f"{FG_YELLOW}DEMO{RESET} {FG_GRAY}{clock}{RESET}" if demo else f"{FG_GRAY}{clock}{RESET}"
    title = f"{BOLD}{FG_BRIGHT_CYAN}⚡ agy sidebar{RESET}"
    lines: list[str] = [_render_kv_row(title, badge, w), divider]

    # 1. 实时配额双窗口区
    quota = snapshot.get("quota") if isinstance(snapshot.get("quota"), dict) else {}
    fam = str(quota.get("family") or "").strip()
    q_hdr_left = f"{BOLD}{'QUOTA' if en else '实时配额'}{RESET}"
    q_hdr_right = f"{FG_MAGENTA}{fam}{RESET}" if fam else f"{FG_GRAY}--{RESET}"
    lines.append(_render_kv_row(q_hdr_left, q_hdr_right, w))

    bar_w = max(6, min(20, w - 24)) if w >= 32 else 0
    for key, lbl in (("5h", "5h"), ("weekly", "wk" if en else "周")):
        lbl_pad = _pad_visible(lbl, 2)
        bkt = quota.get(key) if isinstance(quota.get(key), dict) else None
        if bkt and isinstance(bkt.get("pct"), (int, float)):
            pct = clamp(float(bkt["pct"]), 0.0, 100.0)
            col = quota_color(pct)
            bar = f"{format_bar(pct, bar_w, col)} " if bar_w > 0 else ""
            left = f" {FG_GRAY}{lbl_pad}{RESET} {bar}{col}{pct:3.0f}%{RESET}"
            dur = format_duration(bkt.get("reset_sec"), en=en)
            right = f"{FG_GRAY}({dur}){RESET}" if dur else ""
            lines.append(_render_kv_row(left, right, w))
        else:
            left = f" {FG_GRAY}{lbl_pad} --{RESET}"
            right = f"{FG_GRAY}{'waiting' if en else '等待采样'}{RESET}"
            lines.append(_render_kv_row(left, right, w))

    lines.append(divider)

    # 2. 今日汇总区
    today = snapshot.get("today") if isinstance(snapshot.get("today"), dict) else {}
    today_usd = float(today.get("cost_usd") or 0.0)
    today_tok = int(today.get("total_tokens") or 0)
    today_cache = today.get("cache_hit_pct")
    today_sess = int(today.get("sessions_count") or 0)
    live_cnt = int(today.get("live_count") or 0)
    burn_cnt = int(today.get("burn_alerts") or 0)

    t_hdr_left = f"{BOLD}{'TODAY' if en else '今日累计'}{RESET}"
    if burn_cnt > 0:
        t_hdr_right = f"{BOLD}{FG_BRIGHT_RED}[!]{burn_cnt}{' burn' if en else ' 烧钱警报'}{RESET}"
    elif live_cnt > 0:
        t_hdr_right = f"{FG_BRIGHT_CYAN}⚡{live_cnt} {'live' if en else '活跃'}{RESET}"
    else:
        t_hdr_right = f"{FG_GRAY}{today.get('day', '')}{RESET}"
    lines.append(_render_kv_row(t_hdr_left, t_hdr_right, w))

    usd_col = FG_BRIGHT_RED if burn_cnt > 0 or today_usd >= 10.0 else (FG_BRIGHT_YELLOW if today_usd >= 3.0 else FG_GREEN)
    lines.append(
        _render_kv_row(
            f" {usd_col}{BOLD}~${today_usd:.2f}{RESET}",
            f"{FG_WHITE}{format_compact_tokens(today_tok)}{RESET} {FG_GRAY}tok{RESET}",
            w,
        )
    )
    cache_text = f"{FG_CYAN}cache {today_cache:.0f}%{RESET}" if isinstance(today_cache, (int, float)) else f"{FG_GRAY}cache --{RESET}"
    sess_text = (
        f"{FG_GRAY}{today_sess} sess{RESET}" if en else f"{FG_GRAY}{today_sess} 个会话{RESET}"
    )
    lines.append(_render_kv_row(f" {cache_text}", sess_text, w))

    # 若配置了日／周预算上限，在今日区块紧下方渲染紧凑预算进度行
    budget = snapshot.get("budget") if isinstance(snapshot.get("budget"), dict) else {}
    if budget.get("configured"):
        b_bar_w = max(4, min(10, w - 26)) if w >= 34 else 0
        for bkey, blbl in (("daily", "day" if en else "日限"), ("weekly", "wk" if en else "周限")):
            binfo = budget.get(bkey)
            if not isinstance(binfo, dict):
                continue
            bpct = float(binfo.get("pct") or 0.0)
            blvl = str(binfo.get("level") or "ok")
            bcol = FG_BRIGHT_RED if blvl == "exceeded" else (FG_BRIGHT_YELLOW if blvl == "warn" else FG_GREEN)
            bbar = f"{format_bar(clamp(bpct, 0.0, 100.0), b_bar_w, bcol)} " if b_bar_w > 0 else ""
            alert_tag = f"{BOLD}{FG_BRIGHT_RED}!{RESET}" if blvl == "exceeded" else ""
            left_b = f" {FG_GRAY}{_pad_visible(blbl, 4)}{RESET} {bbar}{bcol}{bpct:3.0f}%{RESET}{alert_tag}"
            right_b = f"{FG_GRAY}${float(binfo.get('used_usd') or 0.0):.1f}/${float(binfo.get('limit_usd') or 0.0):.0f}{RESET}"
            lines.append(_render_kv_row(left_b, right_b, w))

    lines.append(divider)

    # 3. 单会话聚焦模式或活跃会话卡片列表
    focused = snapshot.get("focused_session") if isinstance(snapshot.get("focused_session"), dict) else None
    session_filter = snapshot.get("session_filter")
    if session_filter:
        f_hdr = f"{BOLD}{'FOCUS SESSION' if en else '当前会话聚焦'}{RESET}"
        if focused is None:
            lines.append(_render_kv_row(f_hdr, f"{FG_GRAY}--{RESET}", w))
            miss = (
                f" {FG_GRAY}No session matches '{session_filter}'{RESET}"
                if en
                else f" {FG_GRAY}未找到匹配「{session_filter}」的会话{RESET}"
            )
            lines.append(_truncate_ansi(miss, w))
        else:
            is_live = bool(focused.get("is_live"))
            burn = bool(focused.get("burn_alert"))
            st_badge = (
                f"{BOLD}{FG_BRIGHT_RED}[!] BURN{RESET}"
                if burn
                else (f"{FG_BRIGHT_CYAN}⚡LIVE{RESET}" if is_live else f"{FG_GRAY}● IDLE{RESET}")
            )
            lines.append(_render_kv_row(f_hdr, st_badge, w))
            disp_name = format_session_display_name(focused, include_short_id=False)
            proj = str(focused.get("project") or "-")
            cid_short = str(focused.get("conversation_id") or "")[:6]
            usd = float(focused.get("cost_usd") or 0.0)
            usd_c = FG_BRIGHT_RED if burn else (FG_BRIGHT_YELLOW if usd >= 2.0 else FG_GREEN)
            lines.append(_render_kv_row(f" {BOLD}{FG_WHITE}{disp_name}{RESET}", f"{usd_c}~${usd:.2f}{RESET}", w))
            if _clean_session_title(focused.get("title")):
                sub_left = f" {FG_GRAY}{proj}{RESET}"
                sub_right = f"{FG_GRAY}#{cid_short}{RESET}" if cid_short else ""
                lines.append(_render_kv_row(sub_left, sub_right, w))

            m_short = _compact_model_short(str(focused.get("model_name") or ""), str(focused.get("model_id") or ""))
            rate = focused.get("output_rate")
            rate_s = (
                f"{FG_BRIGHT_CYAN}⚡{rate:.0f} t/s{RESET}"
                if isinstance(rate, (int, float)) and rate > 0
                else f"{FG_GRAY}{_format_relative_time(float(focused.get('last_seen') or ts), ts, en)}{RESET}"
            )
            lines.append(_render_kv_row(f" {FG_MAGENTA}{m_short}{RESET}", rate_s, w))

            ctx_pct = clamp(float(focused.get("ctx_used_pct") or 0.0), 0.0, 100.0)
            ctx_col = FG_BRIGHT_RED if ctx_pct >= 80 else (FG_YELLOW if ctx_pct >= 60 else FG_CYAN)
            ctx_bar = f"{format_bar(ctx_pct, bar_w, ctx_col)} " if bar_w > 0 else ""
            lines.append(_render_kv_row(f" {FG_GRAY}ctx{RESET} {ctx_bar}", f"{ctx_col}{ctx_pct:.0f}%{RESET}", w))

            in_t = int(focused.get("input_tokens") or 0)
            out_t = int(focused.get("output_tokens") or 0)
            cr_t = int(focused.get("cache_read_tokens") or 0)
            cc_t = int(focused.get("cache_create_tokens") or 0)
            lines.append(
                _render_kv_row(
                    f" {FG_GRAY}in {RESET}{format_compact_tokens(in_t)}",
                    f"{FG_GRAY}out {RESET}{format_compact_tokens(out_t)}",
                    w,
                )
            )
            c_pct = _row_cache_hit_pct(focused)
            c_lbl = f"{c_pct:.0f}%" if c_pct is not None else "--"
            lines.append(
                _render_kv_row(
                    f" {FG_GRAY}cacheR {RESET}{format_compact_tokens(cr_t)}",
                    f"{FG_CYAN}{c_lbl}{RESET} {FG_GRAY}W:{format_compact_tokens(cc_t)}{RESET}",
                    w,
                )
            )
    else:
        sessions = snapshot.get("sessions") if isinstance(snapshot.get("sessions"), list) else []
        total_sess = int(snapshot.get("total_sessions") or len(sessions))
        # 底部预留 2 行（分割线 + 快捷键栏），动态计算最多容纳多少张 2 行会话卡片
        avail_rows = max(2, h - len(lines) - 3)
        max_cards = max(1, avail_rows // 2)
        shown = sessions[:max_cards]
        s_hdr_left = f"{BOLD}{'SESSIONS' if en else '活跃会话'}{RESET}"
        s_hdr_right = f"{FG_GRAY}{len(shown)}/{total_sess}{RESET}"
        lines.append(_render_kv_row(s_hdr_left, s_hdr_right, w))

        if not shown:
            empty_msg = (
                f" {FG_GRAY}No ledger data yet. Try --demo.{RESET}"
                if en
                else f" {FG_GRAY}暂无本地会话，可先用 --demo 预览{RESET}"
            )
            lines.append(_truncate_ansi(empty_msg, w))
        else:
            shown_sessions = list(shown)
            for idx, r in enumerate(shown_sessions):
                is_selected = selected_idx is not None and idx == selected_idx
                burn = bool(r.get("burn_alert"))
                is_live = bool(r.get("is_live"))
                if is_selected:
                    icon = f"{BOLD}{FG_BRIGHT_CYAN}▸ {RESET}"
                elif burn:
                    icon = f"{BOLD}{FG_BRIGHT_RED}[!]{RESET}"
                elif is_live:
                    icon = f"{FG_BRIGHT_CYAN}⚡{RESET}"
                else:
                    icon = f"{FG_GRAY}● {RESET}"

                disp_name = format_session_display_name(r, include_short_id=False)
                cid_short = str(r.get("conversation_id") or "")[:6]
                usd = float(r.get("cost_usd") or 0.0)
                usd_c = FG_BRIGHT_RED if burn else (FG_BRIGHT_YELLOW if usd >= 2.0 else FG_GREEN)
                name_style = f"{BOLD}{FG_BRIGHT_CYAN}" if is_selected else (BOLD if is_live else "")
                row1 = _render_kv_row(f"{icon} {name_style}{disp_name}{RESET}", f"{usd_c}~${usd:.2f}{RESET}", w)

                m_short = _compact_model_short(str(r.get("model_name") or ""), str(r.get("model_id") or ""))
                ctx_pct = float(r.get("ctx_used_pct") or 0.0)
                id_prefix = f"{FG_GRAY}#{cid_short}{RESET} " if (cid_short and w >= 46) else ""
                meta_left = f"   {id_prefix}{FG_MAGENTA}{m_short}{RESET} {FG_GRAY}ctx {ctx_pct:.0f}%{RESET}"
                rate = r.get("output_rate")
                if isinstance(rate, (int, float)) and rate > 0 and is_live:
                    meta_right = f"{FG_BRIGHT_CYAN}{rate:.0f} t/s{RESET}"
                else:
                    c_pct = _row_cache_hit_pct(r)
                    rel = _format_relative_time(float(r.get("last_seen") or ts), ts, en)
                    if c_pct is not None and w >= 42:
                        meta_right = f"{FG_CYAN}{c_pct:.0f}%{RESET} {FG_GRAY}{rel}{RESET}"
                    else:
                        meta_right = f"{FG_GRAY}{rel}{RESET}"
                row2 = _render_kv_row(meta_left, meta_right, w)
                # 1-based 终端行号映射：卡片两行均可点击命中该会话
                r1_num = len(lines) + 1
                lines.append(row1)
                r2_num = len(lines) + 1
                lines.append(row2)
                hit_map[r1_num] = idx
                hit_map[r2_num] = idx

    lines.append(divider)
    if notice:
        n_col = FG_BRIGHT_RED if notice_is_error else FG_GREEN
        lines.append(_truncate_ansi(f"{n_col}{notice}{RESET}", w))
    else:
        int_str = f"{interval:g}s"
        if w >= 42:
            foot_left = (
                f"{FG_GRAY}Click/Enter open · r · q ({int_str}){RESET}"
                if en
                else f"{FG_GRAY}点击/回车打开 · r 刷新 · q 退出{RESET}"
            )
        else:
            foot_left = (
                f"{FG_GRAY}Click open · q quit{RESET}"
                if en
                else f"{FG_GRAY}点击打开 · q 退出{RESET}"
            )
        foot_right = f"{FG_GRAY}v{__version__}{RESET}"
        lines.append(_render_kv_row(foot_left, foot_right, w))
    return "\n".join(lines), hit_map, shown_sessions


def render_sidebar_frame(
    snapshot: dict[str, Any],
    width: int = 42,
    height: int = 30,
    en: bool = False,
    interval: float = 1.0,
    demo: bool = False,
    now_ts: float | None = None,
    selected_idx: int | None = None,
    notice: str | None = None,
    notice_is_error: bool = False,
) -> str:
    """渲染单帧纯标准库 ANSI 侧边栏，严格约束每行可见宽度不超过 width。"""
    frame, _, _ = render_sidebar_frame_with_layout(
        snapshot,
        width=width,
        height=height,
        en=en,
        interval=interval,
        demo=demo,
        now_ts=now_ts,
        selected_idx=selected_idx,
        notice=notice,
        notice_is_error=notice_is_error,
    )
    return frame


def _applescript_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def detect_split_backend(
    env: dict[str, str] | None = None,
    platform: str | None = None,
    which_fn: Any = None,
) -> str:
    """自动识别当前终端环境对应的右侧 1/3 分屏后端。"""
    import shutil

    e = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    which = shutil.which if which_fn is None else which_fn

    if (e.get("TMUX_PANE") or e.get("TMUX")) and which("tmux"):
        return "tmux"
    if plat == "darwin" and which("osascript"):
        if e.get("ITERM_SESSION_ID"):
            return "iterm2"
        if (e.get("TERM_PROGRAM") or "").strip().lower() == "ghostty":
            return "ghostty"
    return "unsupported"


def build_sidebar_launch_command(
    script_path: str,
    passthrough_args: list[str],
    env: dict[str, str] | None = None,
) -> str:
    """构造传递给新分屏的安全 shell 启动命令（自动透传关键环境变量）。"""
    import shlex

    e = os.environ if env is None else env
    env_parts: list[str] = []
    for k in (
        "AGY_STATUSLINE_LANG",
        "AGY_STATUSLINE_DB_PATH",
        "AGY_STATUSLINE_STATE_DIR",
        "AGY_STATUSLINE_BURN_ALERT_USD",
    ):
        val = e.get(k)
        if val:
            env_parts.append(f"{k}={shlex.quote(val)}")

    cmd_parts = [shlex.quote(script_path), "sidebar"] + [shlex.quote(a) for a in passthrough_args]
    return " ".join(env_parts + cmd_parts)


def build_split_invocation(backend: str, launch_cmd: str) -> list[str]:
    """根据终端后端生成具体的分屏子进程参数列表。"""
    if backend == "tmux":
        return ["tmux", "split-window", "-h", "-p", "33", "-d", launch_cmd]

    if backend == "iterm2":
        import shlex

        # iTerm2 的 `command` 参数直接 execvp 不经 shell 解析且 PATH 极简；用登录 zsh 包裹保证加载完整 PATH 与 Homebrew Python
        shell_bin = "/bin/zsh" if os.path.exists("/bin/zsh") else "/bin/sh"
        shell_cmd = f"{shell_bin} -lc {shlex.quote('exec ' + launch_cmd)}"
        escaped = _applescript_escape(shell_cmd)
        script = (
            'tell application id "com.googlecode.iterm2"\n'
            "  tell current window\n"
            "    set srcSession to current session\n"
            "    tell srcSession\n"
            f'      set sideSession to (split vertically with default profile command "{escaped}")\n'
            "    end tell\n"
            "    try\n"
            "      set totalCols to (columns of srcSession) + (columns of sideSession)\n"
            "      set targetCols to round (totalCols / 3)\n"
            "      if targetCols < 34 then set targetCols to 34\n"
            "      set columns of sideSession to targetCols\n"
            "    end try\n"
            "    select srcSession\n"
            "  end tell\n"
            "end tell"
        )
        return ["osascript", "-e", script]

    if backend == "ghostty":
        escaped = _applescript_escape(launch_cmd)
        script = (
            'tell application id "com.mitchellh.ghostty"\n'
            "  set win to front window\n"
            "  set srcTerm to focused terminal of selected tab of win\n"
            "  set cfg to new surface configuration\n"
            f'  set initial input of cfg to "{escaped}\\n"\n'
            "  split srcTerm direction right with configuration cfg\n"
            "  focus srcTerm\n"
            "end tell"
        )
        return ["osascript", "-e", script]

    raise ValueError(f"Unsupported split backend: {backend}")


def launch_sidebar_split(
    passthrough_args: list[str],
    dry_run: bool = False,
    en: bool = False,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    which_fn: Any = None,
    script_path: str | None = None,
) -> int:
    """在当前终端右侧 1/3 宽打开实时侧边栏分屏，保持原面板焦点。"""
    import subprocess

    backend = detect_split_backend(env=env, platform=platform, which_fn=which_fn)
    exe = script_path or os.path.abspath(sys.argv[0] or __file__)
    launch_cmd = build_sidebar_launch_command(exe, passthrough_args, env=env)

    if backend == "unsupported":
        if en:
            print(
                "Auto-split supports tmux, iTerm2, and Ghostty (macOS >= 1.3).\n"
                f"Open a right split manually and run:\n  {launch_cmd}",
                file=sys.stderr,
            )
        else:
            print(
                "自动分屏目前支持 tmux、iTerm2 与 Ghostty（macOS ≥ 1.3）。\n"
                f"请手动在右侧新建分屏并运行：\n  {launch_cmd}",
                file=sys.stderr,
            )
        return 1

    argv = build_split_invocation(backend, launch_cmd)
    if dry_run:
        print(f"[split:{backend}] {launch_cmd}")
        return 0

    try:
        res = subprocess.run(argv, text=True, capture_output=True, timeout=8)
    except Exception as exc:
        print(f"Failed to launch {backend} split: {exc}\nManual command:\n  {launch_cmd}", file=sys.stderr)
        return 1

    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        hint = ""
        if backend in ("iterm2", "ghostty") and ("-1743" in err or "-2741" in err or "not authorized" in err.lower()):
            hint = (
                "\nTip: Grant macOS Automation permission (System Settings -> Privacy & Security -> Automation) "
                "or run the command outside a restricted sandbox."
                if en
                else "\n提示：请在「系统设置 -> 隐私与安全性 -> 自动化」允许控制终端，或在非沙箱环境运行。"
            )
        print(
            f"Failed to split {backend}: {err or 'unknown error'}{hint}\nManual command:\n  {launch_cmd}",
            file=sys.stderr,
        )
        return 1

    msg = (
        f"Opened agy sidebar in right 1/3 split ({backend})."
        if en
        else f"已在右侧 1/3 分屏打开 agy sidebar（{backend}）。"
    )
    print(msg)
    return 0


SGR_MOUSE_RE = re.compile(rb"^\x1b\[<(\d+);(\d+);(\d+)([Mm])")


def agy_presence_dir() -> str:
    custom = os.environ.get("AGY_PRESENCE_DIR", "").strip()
    if custom:
        return os.path.expanduser(custom)
    return os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "presence")


def find_live_session_tty(conv_id: str, presence_dir: str | None = None) -> str | None:
    """通过 agy presence/*.lock 持锁进程定位正在运行该会话的终端 TTY（如 /dev/ttys001）。"""
    import shutil
    import subprocess

    cid = (conv_id or "").strip()
    if not cid:
        return None
    pdir = agy_presence_dir() if presence_dir is None else presence_dir
    lock_path = os.path.join(pdir, f"{cid}.lock")
    if not os.path.exists(lock_path) or not shutil.which("lsof"):
        return None

    try:
        r_lsof = subprocess.run(["lsof", "-t", lock_path], text=True, capture_output=True, timeout=1.5)
        if r_lsof.returncode != 0:
            return None
        pids = [line.strip() for line in r_lsof.stdout.splitlines() if line.strip().isdigit()]
    except Exception:
        return None

    for pid in pids:
        try:
            r_ps = subprocess.run(["ps", "-o", "tty=", "-p", pid], text=True, capture_output=True, timeout=1.5)
            tty_name = (r_ps.stdout or "").strip()
            if tty_name and tty_name not in ("?", "??"):
                return tty_name if tty_name.startswith("/dev/") else f"/dev/{tty_name}"
        except Exception:
            continue
    return None


def load_agy_conversation_workspace(
    conv_id: str,
    summaries_db_path: str | None = None,
) -> str | None:
    """从 agy conversation_summaries.db 只读解析会话原始工作目录，不存在时返回 None。"""
    cid = (conv_id or "").strip()
    if not cid:
        return None
    path = agy_conversations_db_path() if summaries_db_path is None else summaries_db_path
    if not path or not os.path.exists(path):
        return None

    import sqlite3
    import urllib.parse

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.3)
    except Exception:
        return None
    try:
        row = conn.execute(
            "SELECT workspace_uris FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
            (cid,),
        ).fetchone()
        if not row or not row[0]:
            return None
        uris = json.loads(row[0]) if isinstance(row[0], str) else []
        if not isinstance(uris, list):
            return None
        for u in uris:
            if not isinstance(u, str):
                continue
            parsed = urllib.parse.urlparse(u)
            fs_path = urllib.parse.unquote(parsed.path) if parsed.scheme == "file" else u
            if fs_path and os.path.isdir(fs_path):
                return fs_path
    except Exception:
        return None
    finally:
        conn.close()
    return None


def _resolve_agy_binary(agy_bin: str | None = None) -> str:
    import shutil

    if agy_bin:
        return agy_bin
    found = shutil.which("agy")
    if found:
        return found
    for candidate in (
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
        os.path.expanduser("~/.local/bin/agy"),
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "agy"


def build_resume_command(
    conv_id: str,
    workspace_dir: str | None = None,
    agy_bin: str | None = None,
) -> str:
    """构造安全的 agy --resume 恢复命令。"""
    import shlex

    exe = _resolve_agy_binary(agy_bin)
    cmd = f"{shlex.quote(exe)} --resume {shlex.quote(conv_id)}"
    if workspace_dir:
        return f"cd {shlex.quote(workspace_dir)} && {cmd}"
    return cmd


def resolve_session_by_query(query: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """按会话 ID 精确／前缀或标题子串查找单条会话（去掉前导 #）。"""
    needle = (query or "").strip().lstrip("#").lower()
    if not needle:
        return None
    for r in rows:
        cid = str(r.get("conversation_id") or "").lower()
        if cid == needle:
            return r
    for r in rows:
        cid = str(r.get("conversation_id") or "").lower()
        if cid.startswith(needle):
            return r
    for r in rows:
        title = _clean_session_title(r.get("title")).lower()
        if title and needle in title:
            return r
    for r in rows:
        cid = str(r.get("conversation_id") or "").lower()
        if needle in cid:
            return r
    return None


def _detect_open_backend(
    env: dict[str, str] | None = None,
    platform: str | None = None,
    which_fn: Any = None,
) -> str:
    import shutil

    backend = detect_split_backend(env=env, platform=platform, which_fn=which_fn)
    if backend != "unsupported":
        return backend
    plat = sys.platform if platform is None else platform
    which = shutil.which if which_fn is None else which_fn
    if plat == "darwin" and which("osascript"):
        return "terminal"
    return "unsupported"


def open_session_in_terminal(
    conv_id: str,
    title: str = "",
    dry_run: bool = False,
    en: bool = False,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    which_fn: Any = None,
    live_tty: str | None = None,
    workspace_dir: str | None = None,
    agy_bin: str | None = None,
) -> tuple[bool, str, str]:
    """跳转到运行中的对应会话窗口，若会话已关闭则在新标签页中 agy --resume 恢复。

    返回 (成功与否, 动作类型 focused|resumed|dry_run|error, 简短状态消息)。
    """
    import subprocess

    cid = (conv_id or "").strip()
    if not cid:
        return False, "error", ("Empty conversation ID" if en else "无效的会话 ID")

    short_label = _truncate_text(title or f"#{cid[:6]}", 24)
    tty_path = find_live_session_tty(cid) if live_tty is None else (live_tty or None)
    ws_dir = workspace_dir if workspace_dir is not None else (load_agy_conversation_workspace(cid) or os.path.expanduser("~"))
    resume_cmd = build_resume_command(cid, workspace_dir=ws_dir, agy_bin=agy_bin)
    backend = _detect_open_backend(env=env, platform=platform, which_fn=which_fn)

    if dry_run:
        if tty_path and backend in ("tmux", "iterm2"):
            return True, "dry_run", f"[focus:{backend}:{tty_path}] {short_label}"
        return True, "dry_run", f"[resume:{backend}] {resume_cmd}"

    # 1. 优先尝试直接切焦点到正在运行该会话的终端 Tab / Pane
    if tty_path:
        tty_short = os.path.basename(tty_path)
        if backend == "tmux":
            try:
                lst = subprocess.run(
                    ["tmux", "list-panes", "-a", "-F", "#{pane_tty}\t#{session_id}\t#{window_id}\t#{pane_id}"],
                    text=True, capture_output=True, timeout=3,
                )
                if lst.returncode == 0:
                    for line in lst.stdout.splitlines():
                        parts = line.split("\t")
                        if len(parts) == 4 and parts[0] == tty_path:
                            _, sess_id, win_id, pane_id = parts
                            subprocess.run(["tmux", "switch-client", "-t", sess_id], capture_output=True, timeout=2)
                            subprocess.run(["tmux", "select-window", "-t", win_id], capture_output=True, timeout=2)
                            subprocess.run(["tmux", "select-pane", "-t", pane_id], capture_output=True, timeout=2)
                            msg = (
                                f"✓ Focused {short_label} ({tty_short})"
                                if en
                                else f"✓ 已切换至 {short_label} ({tty_short})"
                            )
                            return True, "focused", msg
            except Exception:
                pass

        elif backend == "iterm2":
            esc_tty = _applescript_escape(tty_path)
            focus_script = (
                'tell application id "com.googlecode.iterm2"\n'
                "  repeat with w in windows\n"
                "    repeat with t in tabs of w\n"
                "      repeat with s in sessions of t\n"
                f'        if (tty of s) is "{esc_tty}" then\n'
                "          select t\n"
                "          select s\n"
                "          select w\n"
                "          activate\n"
                '          return "FOUND"\n'
                "        end if\n"
                "      end repeat\n"
                "    end repeat\n"
                "  end repeat\n"
                '  return "NOT_FOUND"\n'
                "end tell"
            )
            try:
                res = subprocess.run(["osascript", "-e", focus_script], text=True, capture_output=True, timeout=5)
                if res.returncode == 0 and "FOUND" in (res.stdout or ""):
                    msg = (
                        f"✓ Focused {short_label} ({tty_short})"
                        if en
                        else f"✓ 已切换至 {short_label} ({tty_short})"
                    )
                    return True, "focused", msg
            except Exception:
                pass

    # 2. 会话未运行（或未在当前终端实例中找到）：在新标签页／新窗口恢复历史会话
    if backend == "tmux":
        import shutil

        exe = agy_bin or shutil.which("agy") or "agy"
        argv = ["tmux", "new-window", "-c", ws_dir, exe, "--resume", cid]
    elif backend == "iterm2":
        # 使用交互式默认 Profile 新建 Tab 再 write text：自动加载 .zshrc/PATH，避免 iTerm2 `command` 直接 execvp("cd") 导致闪退弹窗
        esc_cmd = _applescript_escape(resume_cmd)
        script = (
            'tell application id "com.googlecode.iterm2"\n'
            "  if (count of windows) is 0 then\n"
            "    set newWin to (create window with default profile)\n"
            "    set targetSess to current session of newWin\n"
            "  else\n"
            "    tell current window\n"
            "      set newTab to (create tab with default profile)\n"
            "      set targetSess to current session of newTab\n"
            "    end tell\n"
            "  end if\n"
            f'  tell targetSess to write text "{esc_cmd}"\n'
            "  activate\n"
            "end tell"
        )
        argv = ["osascript", "-e", script]
    elif backend == "ghostty":
        esc_cmd = _applescript_escape(resume_cmd)
        script = (
            'tell application id "com.mitchellh.ghostty"\n'
            "  set cfg to new surface configuration\n"
            f'  set initial input of cfg to "{esc_cmd}\\n"\n'
            "  new tab in front window with configuration cfg\n"
            "  activate\n"
            "end tell"
        )
        argv = ["osascript", "-e", script]
    elif backend == "terminal":
        esc_cmd = _applescript_escape(resume_cmd)
        script = (
            'tell application "Terminal"\n'
            f'  do script "{esc_cmd}"\n'
            "  activate\n"
            "end tell"
        )
        argv = ["osascript", "-e", script]
    else:
        return False, "error", f"{'Run manually' if en else '请手动运行'}: {resume_cmd}"

    try:
        res = subprocess.run(argv, text=True, capture_output=True, timeout=6)
    except Exception as exc:
        return False, "error", f"{'Open failed' if en else '打开失败'}: {exc}"

    if res.returncode != 0:
        err = (res.stderr or res.stdout or "error").strip().splitlines()[0]
        return False, "error", f"{'Open failed' if en else '打开失败'}: {err}"

    msg = (
        f"✓ Resumed {short_label} in new tab"
        if en
        else f"✓ 已在新标签恢复 {short_label}"
    )
    return True, "resumed", msg


def parse_sidebar_input_events(buf: bytes) -> tuple[list[tuple[str, Any]], bytes]:
    """解析终端原始字节流中的 SGR 鼠标点击／滚轮与键盘控制事件。"""
    events: list[tuple[str, Any]] = []
    i = 0
    n = len(buf)
    while i < n:
        b = buf[i]
        if b == 0x1B:
            # 1. SGR 鼠标事件：\x1b[<btn;col;rowM 或 m
            if i + 2 < n and buf[i + 1:i + 3] == b"[<":
                m = SGR_MOUSE_RE.match(buf[i:])
                if m:
                    btn = int(m.group(1))
                    row = int(m.group(3))
                    suffix = m.group(4)
                    if suffix == b"M":
                        if btn == 0:
                            events.append(("click", row))
                        elif btn == 64:
                            events.append(("up", None))
                        elif btn == 65:
                            events.append(("down", None))
                    i += m.end()
                    continue
                # 序列尚未完整，保留剩余等待下次读取
                if n - i < 24:
                    return events, buf[i:]
                i += 1
                continue
            # 2. 方向键：\x1b[A / \x1b[B
            if i + 2 < n and buf[i + 1:i + 2] == b"[":
                code = buf[i + 2:i + 3]
                if code == b"A":
                    events.append(("up", None))
                elif code == b"B":
                    events.append(("down", None))
                i += 3
                continue
            if i + 1 == n:
                events.append(("quit", None))
                i += 1
                continue
            if i + 2 == n and buf[i + 1:i + 2] == b"[":
                return events, buf[i:]
            i += 1
            continue

        if b in (ord("q"), ord("Q"), 0x03):
            events.append(("quit", None))
        elif b in (ord("r"), ord("R")):
            events.append(("refresh", None))
        elif b in (ord("k"), ord("K")):
            events.append(("up", None))
        elif b in (ord("j"), ord("J")):
            events.append(("down", None))
        elif b in (0x0D, 0x0A):
            events.append(("open_selected", None))
        elif ord("1") <= b <= ord("9"):
            events.append(("open_index", b - ord("1")))
        i += 1

    return events, b""


def run_sidebar_loop(
    interval: float = 1.0,
    once: bool = False,
    demo: bool = False,
    session_filter: str | None = None,
    model_substr: str | None = None,
    limit: int = 6,
    width_override: int | None = None,
    height_override: int | None = None,
    en: bool = False,
) -> int:
    """运行侧边栏单帧或 ANSI 备用屏实时轮询循环（支持鼠标点击跳转、↑↓回车打开、r 刷新、q 退出）。"""
    import shutil

    def _cur_size() -> tuple[int, int]:
        tsize = shutil.get_terminal_size(fallback=(44, 30))
        cw = width_override if width_override is not None else tsize.columns
        ch = height_override if height_override is not None else tsize.lines
        return max(28, cw), max(14, ch)

    def _build_frame(
        tick: int,
        selected_idx: int | None = None,
        notice: str | None = None,
        notice_err: bool = False,
    ) -> tuple[str, dict[int, int], list[dict[str, Any]]]:
        cw, ch = _cur_size()
        snap = (
            demo_sidebar_snapshot(tick=tick, session_filter=session_filter, model_substr=model_substr, limit=limit)
            if demo
            else load_sidebar_snapshot(session_filter=session_filter, model_substr=model_substr, limit=limit)
        )
        return render_sidebar_frame_with_layout(
            snap,
            width=cw,
            height=ch,
            en=en,
            interval=interval,
            demo=demo,
            selected_idx=selected_idx,
            notice=notice,
            notice_is_error=notice_err,
        )

    if once or not sys.stdout.isatty():
        frame, _, _ = _build_frame(0)
        print(frame)
        return 0

    import select

    fd = None
    old_termios = None
    try:
        if sys.stdin.isatty():
            import termios
            import tty

            fd = sys.stdin.fileno()
            old_termios = termios.tcgetattr(fd)
            tty.setcbreak(fd)
    except Exception:
        fd = None
        old_termios = None

    tick = 0
    selected_idx: int | None = None
    notice_text: str | None = None
    notice_err = False
    notice_until = 0.0
    in_buf = b""
    hit_map: dict[int, int] = {}
    shown_sessions: list[dict[str, Any]] = []

    def _activate_session(idx: int) -> None:
        nonlocal selected_idx, notice_text, notice_err, notice_until
        if idx < 0 or idx >= len(shown_sessions):
            return
        selected_idx = idx
        sess = shown_sessions[idx]
        cid = str(sess.get("conversation_id") or "")
        title = format_session_display_name(sess, include_short_id=False)
        if demo:
            notice_err = False
            notice_text = (
                f"DEMO: would open {title} (#{cid[:6]})"
                if en
                else f"演示模式：点击将跳转/恢复 {title} (#{cid[:6]})"
            )
            notice_until = time.monotonic() + 3.5
            return
        ok, _, msg = open_session_in_terminal(cid, title=title, en=en)
        notice_err = not ok
        notice_text = msg
        notice_until = time.monotonic() + 4.0

    try:
        # 进入备用屏、隐藏光标并启用 SGR 鼠标点击／滚轮追踪
        sys.stdout.write("\033[?1049h\033[?25l\033[?1000h\033[?1006h")
        sys.stdout.flush()
        while True:
            now_mono = time.monotonic()
            active_notice = notice_text if (notice_text and now_mono < notice_until) else None
            if selected_idx is not None and shown_sessions and selected_idx >= len(shown_sessions):
                selected_idx = len(shown_sessions) - 1
            frame, hit_map, shown_sessions = _build_frame(
                tick,
                selected_idx=selected_idx,
                notice=active_notice,
                notice_err=notice_err,
            )
            lines = frame.split("\n")
            rendered = "\033[H" + "\n".join(line + "\033[K" for line in lines) + "\033[J"
            sys.stdout.write(rendered)
            sys.stdout.flush()
            tick += 1

            deadline = time.monotonic() + interval
            need_redraw = False
            while not need_redraw:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if fd is not None:
                    rlist, _, _ = select.select([fd], [], [], min(0.12, remaining))
                    if rlist:
                        chunk = os.read(fd, 64)
                        if not chunk:
                            return 0
                        # 孤立 ESC 极短等待 25ms，区分独立按 Esc 与多字节转义序列拆包
                        if chunk == b"\x1b" and not in_buf:
                            r2, _, _ = select.select([fd], [], [], 0.025)
                            if r2:
                                chunk += os.read(fd, 64)
                        in_buf += chunk
                        events, in_buf = parse_sidebar_input_events(in_buf)
                        for ev, payload in events:
                            if ev == "quit":
                                return 0
                            if ev == "refresh":
                                need_redraw = True
                            elif ev == "up" and shown_sessions:
                                selected_idx = (len(shown_sessions) - 1) if selected_idx is None else max(0, selected_idx - 1)
                                need_redraw = True
                            elif ev == "down" and shown_sessions:
                                selected_idx = 0 if selected_idx is None else min(len(shown_sessions) - 1, selected_idx + 1)
                                need_redraw = True
                            elif ev == "click":
                                target_idx = hit_map.get(int(payload))
                                if target_idx is not None:
                                    _activate_session(target_idx)
                                    need_redraw = True
                            elif ev == "open_selected" and shown_sessions:
                                _activate_session(0 if selected_idx is None else selected_idx)
                                need_redraw = True
                            elif ev == "open_index":
                                idx_val = int(payload)
                                if 0 <= idx_val < len(shown_sessions):
                                    _activate_session(idx_val)
                                    need_redraw = True
                else:
                    time.sleep(min(0.2, remaining))
    except KeyboardInterrupt:
        return 0
    finally:
        if fd is not None and old_termios is not None:
            try:
                import termios

                termios.tcsetattr(fd, termios.TCSADRAIN, old_termios)
            except Exception:
                pass
        # 退出时无条件关闭鼠标追踪、恢复光标与原屏幕
        sys.stdout.write("\033[?1006l\033[?1000l\033[?25h\033[?1049l")
        sys.stdout.flush()


# ---------------------------------------------------------------------------
# v0.6.1: `doctor` 一键自检诊断与 `export` 数据导出（零第三方依赖）
# ---------------------------------------------------------------------------
def _tilde_path(path: str) -> str:
    home = os.path.expanduser("~")
    abs_p = os.path.abspath(os.path.expanduser(path))
    if abs_p == home:
        return "~"
    if abs_p.startswith(home + os.sep):
        return "~" + abs_p[len(home):]
    return abs_p


def run_doctor_checks(
    run_bench: bool = True,
    en: bool = False,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """只读检查运行环境、安装文件、settings.json、Skills、SQLite 账本、分屏后端与渲染耗时。"""
    import shutil
    import subprocess

    e = os.environ if env is None else env
    checks: list[dict[str, Any]] = []

    def _add(key: str, status: str, label_zh: str, label_en: str, detail_zh: str, detail_en: str) -> None:
        checks.append(
            {
                "key": key,
                "status": status,  # ok | warn | fail
                "label": label_en if en else label_zh,
                "detail": detail_en if en else detail_zh,
            }
        )

    # 1. Python 版本
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 10):
        _add("python", "ok", "Python 运行环境", "Python runtime", f"Python {py_ver}（满足 3.10+）", f"Python {py_ver} (>= 3.10)")
    else:
        _add("python", "fail", "Python 运行环境", "Python runtime", f"Python {py_ver}（需要 3.10+）", f"Python {py_ver} (requires 3.10+)")

    # 2. 已安装脚本与 aq 短别名
    install_dir = os.path.expanduser(e.get("AGY_STATUSLINE_INSTALL_DIR", "").strip() or "~/.local/bin")
    target_bin = os.path.join(install_dir, "agy-quota-statusline")
    alias_bin = os.path.join(install_dir, "aq")
    if os.path.isfile(target_bin) and os.access(target_bin, os.X_OK):
        alias_ok = os.path.exists(alias_bin) and os.access(alias_bin, os.X_OK)
        in_path = shutil.which("aq") is not None
        if alias_ok and in_path:
            _add("binary", "ok", "插件脚本与 aq 别名", "Binary & aq alias", f"{_tilde_path(target_bin)} 可执行，aq 已在 PATH 中", f"{_tilde_path(target_bin)} executable; `aq` on PATH")
        elif alias_ok:
            _add("binary", "warn", "插件脚本与 aq 别名", "Binary & aq alias", f"脚本与 aq 存在，但 {_tilde_path(install_dir)} 未加入 PATH", f"Binary & `aq` exist, but {_tilde_path(install_dir)} is not in PATH")
        else:
            _add("binary", "warn", "插件脚本与 aq 别名", "Binary & aq alias", f"{_tilde_path(target_bin)} 存在，缺少 aq 短别名", f"{_tilde_path(target_bin)} exists; missing `aq` alias")
    else:
        _add("binary", "fail", "插件脚本与 aq 别名", "Binary & aq alias", f"未找到可执行文件 {_tilde_path(target_bin)}，请运行 ./install.sh", f"Executable not found at {_tilde_path(target_bin)}; run ./install.sh")

    # 3. Antigravity CLI settings.json 挂载检查
    settings_path = os.path.expanduser(e.get("AGY_SETTINGS_PATH", "").strip() or "~/.gemini/antigravity-cli/settings.json")
    if not os.path.exists(settings_path):
        _add("settings", "warn", "agy settings.json", "agy settings.json", f"未找到 {_tilde_path(settings_path)}（可运行 ./install.sh 自动写入）", f"{_tilde_path(settings_path)} not found (run ./install.sh)")
    else:
        try:
            with open(settings_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                raise ValueError("root is not JSON object")
            sl_cfg = cfg.get("statusLine")
            if isinstance(sl_cfg, dict):
                cmd = str(sl_cfg.get("command") or "").strip()
                enabled = sl_cfg.get("enabled", True) is not False
                stacked = bool(sl_cfg.get("stack_with_default", False))
                matches = "agy-quota-statusline" in cmd
                if matches and enabled:
                    mode_zh = "（叠加官方栏）" if stacked else "（替换官方栏）"
                    mode_en = " (stacked)" if stacked else " (replace)"
                    _add("settings", "ok", "agy settings.json", "agy settings.json", f"statusLine 已启用 -> {cmd}{mode_zh}", f"statusLine active -> {cmd}{mode_en}")
                elif matches and not enabled:
                    _add("settings", "warn", "agy settings.json", "agy settings.json", f"statusLine 指向本插件但 enabled=false", "statusLine points here but enabled=false")
                else:
                    _add("settings", "warn", "agy settings.json", "agy settings.json", f"当前 statusLine 指向其他命令：{cmd or '(empty)'}", f"statusLine points to another command: {cmd or '(empty)'}")
            else:
                _add("settings", "warn", "agy settings.json", "agy settings.json", "未配置 statusLine 字段，运行 ./install.sh 自动挂载", "No statusLine entry; run ./install.sh")
        except Exception as exc:
            _add("settings", "fail", "agy settings.json", "agy settings.json", f"JSON 解析失败：{exc}", f"Invalid JSON: {exc}")

    # 4. 斜杠命令 Skill 检查（/aq 与 /aq-sidebar）
    skills_base = os.path.expanduser(e.get("AGY_STATUSLINE_SKILLS_BASE_DIR", "").strip() or "~/.gemini/config/skills")
    aq_skill = os.path.join(os.path.expanduser(e.get("AGY_STATUSLINE_SKILL_DIR", "").strip() or os.path.join(skills_base, "aq")), "SKILL.md")
    sb_skill = os.path.join(os.path.expanduser(e.get("AGY_STATUSLINE_SIDEBAR_SKILL_DIR", "").strip() or os.path.join(skills_base, "aq-sidebar")), "SKILL.md")
    has_aq = os.path.isfile(aq_skill)
    has_sb = os.path.isfile(sb_skill)
    if has_aq and has_sb:
        _add("skills", "ok", "斜杠命令 Skill", "Slash command skills", "/aq 与 /aq-sidebar 均已安装", "/aq and /aq-sidebar installed")
    elif has_aq or has_sb:
        missing = "/aq-sidebar" if has_aq else "/aq"
        _add("skills", "warn", "斜杠命令 Skill", "Slash command skills", f"缺少 {missing}，重新运行 ./install.sh 补齐", f"Missing {missing}; re-run ./install.sh")
    else:
        _add("skills", "warn", "斜杠命令 Skill", "Slash command skills", "未安装 /aq 与 /aq-sidebar（运行 ./install.sh 自动注册）", "Neither /aq nor /aq-sidebar installed")

    # 5. SQLite 本地账本健康检查
    custom_db = e.get("AGY_STATUSLINE_DB_PATH")
    if custom_db is not None and custom_db.strip().lower() in ("", "off", "none", "0", "false"):
        db_p: str | None = None
    elif custom_db is not None:
        db_p = os.path.expanduser(custom_db.strip())
    else:
        db_p = os.path.join(os.path.expanduser("~"), ".local", "share", "agy-quota-statusline", "usage.db")

    if db_p is None:
        _add("ledger", "warn", "SQLite 本地账本", "SQLite local ledger", "已通过 AGY_STATUSLINE_DB_PATH=off 禁用落盘", "Disabled via AGY_STATUSLINE_DB_PATH=off")
    elif os.path.exists(db_p):
        try:
            size_kb = os.path.getsize(db_p) / 1024.0
            s_rows = load_ledger_rows(db_path=db_p)
            d_rows = load_daily_rows(db_path=db_p)
            unique_days = len({r["day"] for r in d_rows})
            writable = os.access(db_p, os.W_OK)
            if writable:
                _add(
                    "ledger", "ok", "SQLite 本地账本", "SQLite local ledger",
                    f"{_tilde_path(db_p)}（{size_kb:.1f} KB，{len(s_rows)} 会话 / {unique_days} 天）",
                    f"{_tilde_path(db_p)} ({size_kb:.1f} KB, {len(s_rows)} sessions / {unique_days} days)",
                )
            else:
                _add("ledger", "fail", "SQLite 本地账本", "SQLite local ledger", f"{_tilde_path(db_p)} 不可写", f"{_tilde_path(db_p)} is not writable")
        except Exception as exc:
            _add("ledger", "fail", "SQLite 本地账本", "SQLite local ledger", f"账本读取异常：{exc}", f"Ledger read error: {exc}")
    else:
        parent = os.path.dirname(os.path.abspath(db_p))
        parent_writable = os.access(parent, os.W_OK) if os.path.exists(parent) else os.access(os.path.dirname(parent) or "/", os.W_OK)
        if parent_writable:
            _add("ledger", "ok", "SQLite 本地账本", "SQLite local ledger", f"尚未生成账本（目录可写：{_tilde_path(db_p)}）", f"Not created yet (writable target: {_tilde_path(db_p)})")
        else:
            _add("ledger", "fail", "SQLite 本地账本", "SQLite local ledger", f"账本目录不可写：{_tilde_path(parent)}", f"Ledger dir not writable: {_tilde_path(parent)}")

    # 6. 状态缓存与分屏后端
    state_dir = e.get("AGY_STATUSLINE_STATE_DIR", "").strip() or tempfile.gettempdir()
    uid = os.getuid() if hasattr(os, "getuid") else 0
    st_path = os.path.join(state_dir, f"agy-quota-statusline-state-{uid}.json")
    st_data = load_speed_state(st_path)
    slot_cnt = sum(1 for k, v in st_data.items() if not k.startswith("_") and isinstance(v, dict))
    backend = detect_split_backend(env=e)
    _add(
        "runtime", "ok", "实时缓存与分屏支持", "Live cache & split backend",
        f"状态槽位 {slot_cnt} 个 · 分屏后端：{backend}",
        f"{slot_cnt} cached session slots · split backend: {backend}",
    )

    # 7. 预算守护配置
    burn_lim = get_burn_alert_threshold_usd()
    d_lim = get_daily_budget_usd()
    w_lim = get_weekly_budget_usd()
    b_zh = f"单会话 ${burn_lim:g}"
    b_en = f"session ${burn_lim:g}"
    b_zh += f" · 日限 ${d_lim:g}" if d_lim is not None else " · 日限未设"
    b_en += f" · daily ${d_lim:g}" if d_lim is not None else " · daily unset"
    b_zh += f" · 周限 ${w_lim:g}" if w_lim is not None else " · 周限未设"
    b_en += f" · weekly ${w_lim:g}" if w_lim is not None else " · weekly unset"
    _add("budget", "ok", "预算与烧钱阈值", "Burn & budget thresholds", b_zh, b_en)

    # 8. 单行冷启动延迟压测（3 次隔离 --demo，不碰真实账本）
    bench_avg_ms: float | None = None
    if run_bench:
        exe_target = target_bin if (os.path.isfile(target_bin) and os.access(target_bin, os.X_OK)) else os.path.abspath(__file__)
        bench_env = {**e, "AGY_STATUSLINE_DB_PATH": "off"}
        samples: list[float] = []
        bench_ok = True
        for _ in range(3):
            t0 = time.perf_counter()
            try:
                r = subprocess.run([sys.executable, exe_target, "--demo"], text=True, capture_output=True, env=bench_env, timeout=5)
                if r.returncode != 0:
                    bench_ok = False
                    break
                samples.append((time.perf_counter() - t0) * 1000.0)
            except Exception:
                bench_ok = False
                break
        if bench_ok and samples:
            bench_avg_ms = round(sum(samples) / len(samples), 1)
            st_lvl = "ok" if bench_avg_ms <= 180.0 else ("warn" if bench_avg_ms <= 280.0 else "fail")
            _add(
                "latency", st_lvl, "状态栏冷启动耗时", "Cold-start latency",
                f"均值 {bench_avg_ms:.1f} ms（3 次采样，刷新周期 300 ms）",
                f"avg {bench_avg_ms:.1f} ms (3 runs; refresh budget 300 ms)",
            )
        else:
            _add("latency", "fail", "状态栏冷启动耗时", "Cold-start latency", "演示子进程执行失败", "Demo subprocess failed")

    fail_n = sum(1 for c in checks if c["status"] == "fail")
    warn_n = sum(1 for c in checks if c["status"] == "warn")
    ok_n = sum(1 for c in checks if c["status"] == "ok")
    overall = "fail" if fail_n > 0 else ("warn" if warn_n > 0 else "ok")
    return {
        "version": __version__,
        "status": overall,
        "summary": {"ok": ok_n, "warn": warn_n, "fail": fail_n, "bench_avg_ms": bench_avg_ms},
        "checks": checks,
    }


def render_doctor_report(report: dict[str, Any], en: bool = False) -> str:
    title = (
        f"{BOLD}{FG_CYAN}agy-quota-statusline v{__version__} · Environment Doctor{RESET}"
        if en
        else f"{BOLD}{FG_CYAN}agy-quota-statusline v{__version__} · 环境自检诊断{RESET}"
    )
    divider = f"{FG_GRAY}{'─' * 66}{RESET}"
    lines = [title, divider]
    badges = {
        "ok": f"{FG_GREEN}[OK]  {RESET}",
        "warn": f"{FG_BRIGHT_YELLOW}[WARN]{RESET}",
        "fail": f"{BOLD}{FG_BRIGHT_RED}[FAIL]{RESET}",
    }
    for c in report.get("checks", []):
        b = badges.get(c["status"], f"{FG_GRAY}[INFO]{RESET}")
        lbl = _pad_visible(f"{BOLD}{c['label']}{RESET}", 22)
        lines.append(f"{b} {lbl} {c['detail']}")
    lines.append(divider)
    s = report.get("summary", {})
    overall = report.get("status", "ok")
    o_col = FG_GREEN if overall == "ok" else (FG_BRIGHT_YELLOW if overall == "warn" else FG_BRIGHT_RED)
    if en:
        foot = f"{o_col}{BOLD}Result: {overall.upper()}{RESET} ({s.get('ok', 0)} ok, {s.get('warn', 0)} warn, {s.get('fail', 0)} fail)"
    else:
        foot = f"{o_col}{BOLD}诊断结果：{overall.upper()}{RESET}（通过 {s.get('ok', 0)} · 提醒 {s.get('warn', 0)} · 异常 {s.get('fail', 0)}）"
    lines.append(foot)
    return "\n".join(lines)


def _ts_to_utc_iso(ts: Any) -> str:
    try:
        val = float(ts)
        if val <= 0:
            return ""
        return datetime.fromtimestamp(val, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def build_export_records(
    table: str = "sessions",
    days: int | None = None,
    model_substr: str | None = None,
    demo: bool = False,
    db_path: str | None = None,
    now_ts: float | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """构建可供 CSV / JSON 导出的标准化字段列表与行记录（仅含脱敏末级项目名）。"""
    ts = time.time() if now_ts is None else float(now_ts)
    if table == "daily":
        fields = [
            "day", "model_family", "input_tokens", "output_tokens",
            "cache_read_tokens", "cache_create_tokens", "total_tokens",
            "cache_hit_pct", "cost_usd", "sessions_touched", "burn_alerts",
        ]
        raw = demo_daily_rows(weeks=24) if demo else load_daily_rows(db_path=db_path)
        filtered = _filter_daily_rows(raw, model_substr=model_substr)
        if days is not None:
            cutoff = (datetime.fromtimestamp(ts).date() - timedelta(days=days - 1)).isoformat()
            filtered = [r for r in filtered if str(r.get("day") or "") >= cutoff]
        ordered = sorted(filtered, key=lambda r: (str(r.get("day") or ""), str(r.get("model_family") or "")), reverse=True)
        out: list[dict[str, Any]] = []
        for r in ordered:
            c_pct = _calc_cache_pct(
                int(r.get("input_tokens") or 0),
                int(r.get("cache_read_tokens") or 0),
                int(r.get("cache_create_tokens") or 0),
            )
            out.append(
                {
                    "day": str(r.get("day") or ""),
                    "model_family": str(r.get("model_family") or "other"),
                    "input_tokens": int(r.get("input_tokens") or 0),
                    "output_tokens": int(r.get("output_tokens") or 0),
                    "cache_read_tokens": int(r.get("cache_read_tokens") or 0),
                    "cache_create_tokens": int(r.get("cache_create_tokens") or 0),
                    "total_tokens": int(r.get("total_tokens") or 0),
                    "cache_hit_pct": round(c_pct, 1) if c_pct is not None else "",
                    "cost_usd": round(float(r.get("cost_usd") or 0.0), 6),
                    "sessions_touched": int(r.get("sessions_touched") or 0),
                    "burn_alerts": int(r.get("burn_alerts") or 0),
                }
            )
        return fields, out

    fields = [
        "conversation_id", "title", "agent", "project", "model_id", "model_name", "model_family",
        "agent_state", "first_seen_iso", "last_seen_iso",
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_create_tokens",
        "total_tokens", "cache_hit_pct", "cost_usd", "cost_estimated", "ctx_used_pct", "burn_alert",
    ]
    raw_s = demo_ledger_rows(now_ts=ts) if demo else load_ledger_rows(db_path=db_path)
    since_ts = (ts - days * 86400.0) if days is not None else None
    filtered_s = _filter_rows(raw_s, since_ts=since_ts, model_substr=model_substr)
    ordered_s = _sort_rows(filtered_s, "time")
    out_s: list[dict[str, Any]] = []
    for r in ordered_s:
        c_pct = _row_cache_hit_pct(r)
        out_s.append(
            {
                "conversation_id": str(r.get("conversation_id") or ""),
                "title": _clean_session_title(r.get("title")),
                "agent": str(r.get("agent") or "agy"),
                "project": str(r.get("project") or ""),
                "model_id": str(r.get("model_id") or ""),
                "model_name": str(r.get("model_name") or ""),
                "model_family": str(r.get("model_family") or ""),
                "agent_state": str(r.get("agent_state") or ""),
                "first_seen_iso": _ts_to_utc_iso(r.get("first_seen")),
                "last_seen_iso": _ts_to_utc_iso(r.get("last_seen")),
                "input_tokens": int(r.get("input_tokens") or 0),
                "output_tokens": int(r.get("output_tokens") or 0),
                "cache_read_tokens": int(r.get("cache_read_tokens") or 0),
                "cache_create_tokens": int(r.get("cache_create_tokens") or 0),
                "total_tokens": int(r.get("total_tokens") or 0),
                "cache_hit_pct": round(c_pct, 1) if c_pct is not None else "",
                "cost_usd": round(float(r.get("cost_usd") or 0.0), 6),
                "cost_estimated": 1 if r.get("cost_estimated") else 0,
                "ctx_used_pct": round(float(r.get("ctx_used_pct") or 0.0), 1),
                "burn_alert": 1 if r.get("burn_alert") else 0,
            }
        )
    return fields, out_s


def format_export_payload(
    fmt: str,
    table: str,
    fields: list[str],
    records: list[dict[str, Any]],
    now_ts: float | None = None,
) -> str:
    """将标准化导出记录序列化为 CSV 或 JSON 字符串。"""
    if fmt == "json":
        ts = time.time() if now_ts is None else float(now_ts)
        cleaned = [
            {k: (None if k == "cache_hit_pct" and v == "" else v) for k, v in rec.items()}
            for rec in records
        ]
        payload = {
            "version": __version__,
            "exported_at": _ts_to_utc_iso(ts),
            "table": table,
            "count": len(cleaned),
            "items": cleaned,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    import csv
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(records)
    return buf.getvalue()


def print_help() -> None:
    print(
        f"""agy-quota-statusline {__version__} (alias: aq)

Usage:
  agy-quota-statusline                 Read agy JSON from stdin and render single-line status bar
  agy-quota-statusline status [FLAGS]  Show local 24h / 7d / all-time token & cost summary
  agy-quota-statusline sessions [FLAGS] Rank sessions by cost, tokens, cache hit, or recency
  agy-quota-statusline daily [FLAGS]   Render N-week terminal token heatmap & peak summary
  agy-quota-statusline weekly [FLAGS]  Show weekly usage trend & model family breakdown
  agy-quota-statusline monthly [FLAGS] Show monthly usage trend & model family breakdown
  agy-quota-statusline sidebar [FLAGS] Live narrow-pane sidebar (click/Enter to jump/resume)
  agy-quota-statusline open <QUERY>    Focus live agy tab or resume saved session by ID/title
  agy-quota-statusline doctor [FLAGS]  Run read-only diagnostics (settings, skills, ledger, latency)
  agy-quota-statusline export [FLAGS]  Export local usage ledger to CSV or JSON
  agy-quota-statusline --demo          Preview single-line status bar offline
  agy-quota-statusline --version       Print version

Flags for `sessions`:
  --sort cost|tokens|cache|time   Sort order (default: cost)
  --limit N                       Max rows to show (default: 10)
  --today / --week                Filter to last 24h or 7d
  --model NAME                    Filter by model substring (e.g. claude, gemini)
  --demo / --json                 Preview sample data or output JSON

Flags for `daily` / `weekly` / `monthly`:
  --weeks N                       Weeks in `daily` heatmap (4--26, default: 12)
  --limit N                       Periods in `weekly` (default: 8) / `monthly` (default: 6)
  --model NAME                    Filter by model family substring (gemini, claude, gpt)
  --demo / --json                 Preview sample data or output JSON

Flags for `sidebar`:
  --split                         Open in right 1/3 terminal split (tmux / iTerm2 / Ghostty)
  --dry-run                       Print detected split backend & command without opening pane
  --once                          Render a single frame and exit (useful for checks/pipes)
  --interval SEC                  Refresh interval in seconds (0.5--30, default: 1.0)
  --session ID                    Focus a single conversation by ID or prefix
  --model NAME                    Filter sessions by model substring
  --limit N                       Max sessions to display (1--30, default: 6)
  --width N / --height N          Override render width / height for layout testing
  --demo / --json                 Preview sample data or output snapshot JSON

Flags for `doctor`:
  --no-bench                      Skip cold-start latency benchmark
  --json                          Output structured diagnostics JSON

Flags for `export`:
  --format csv|json               Output format (default: csv)
  --table sessions|daily          Table to export (default: sessions)
  --days N                        Limit to last N days (1--3650)
  --model NAME                    Filter by model or family substring
  -o, --output FILE               Write atomically to file instead of stdout
  --demo                          Export sample data offline

Environment:
  AGY_STATUSLINE_LANG=zh|en          UI language (default: zh)
  AGY_STATUSLINE_DB_PATH=PATH        Custom SQLite ledger path (set `off` to disable)
  AGY_STATUSLINE_BURN_ALERT_USD=5    Single-session burn alert USD threshold (default: 5.0)
  AGY_STATUSLINE_DAILY_BUDGET_USD=   Daily USD budget cap (enables progress bar & alert)
  AGY_STATUSLINE_WEEKLY_BUDGET_USD=  Weekly (7d) USD budget cap (enables progress bar & alert)"""
    )


def _run_cli_subcommand(args: list[str]) -> int:
    sub = args[0]
    rest = args[1:]
    en = is_english_mode()
    use_demo = "--demo" in rest
    as_json = "--json" in rest

    if sub in ("help", "-h", "--help"):
        print_help()
        return 0

    if sub == "status":
        rows = demo_ledger_rows() if use_demo else load_ledger_rows()
        if as_json:
            now_ts = time.time()
            day_rows = _filter_rows(rows, since_ts=now_ts - 86400.0)
            wk_rows = _filter_rows(rows, since_ts=now_ts - 7 * 86400.0)
            day_usd = round(sum(float(r.get("cost_usd") or 0.0) for r in day_rows), 4)
            wk_usd = round(sum(float(r.get("cost_usd") or 0.0) for r in wk_rows), 4)
            summary = {
                "version": __version__,
                "db_path": db_file_path(),
                "total_sessions": len(rows),
                "total_tokens": sum(int(r.get("total_tokens") or 0) for r in rows),
                "total_cost_usd": round(sum(float(r.get("cost_usd") or 0.0) for r in rows), 4),
                "last_24h_sessions": len(day_rows),
                "last_24h_cost_usd": day_usd,
                "last_7d_sessions": len(wk_rows),
                "last_7d_cost_usd": wk_usd,
                "burn_alert_sessions": sum(1 for r in rows if r.get("burn_alert")),
                "budget": evaluate_budget_status(day_usd, wk_usd),
            }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(render_status_summary(rows, en=en))
        return 0

    if sub == "sessions":
        sort_key = "cost"
        limit = 10
        since_ts: float | None = None
        model_substr: str | None = None
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--sort" and i + 1 < len(rest):
                sort_key = rest[i + 1].strip().lower()
                i += 2
            elif tok.startswith("--sort="):
                sort_key = tok.split("=", 1)[1].strip().lower()
                i += 1
            elif tok == "--limit" and i + 1 < len(rest):
                try:
                    limit = max(1, int(rest[i + 1]))
                except ValueError:
                    print(f"Invalid --limit value: {rest[i + 1]}", file=sys.stderr)
                    return 2
                i += 2
            elif tok.startswith("--limit="):
                try:
                    limit = max(1, int(tok.split("=", 1)[1]))
                except ValueError:
                    print(f"Invalid --limit value: {tok}", file=sys.stderr)
                    return 2
                i += 1
            elif tok == "--today":
                since_ts = time.time() - 86400.0
                i += 1
            elif tok == "--week":
                since_ts = time.time() - 7 * 86400.0
                i += 1
            elif tok == "--model" and i + 1 < len(rest):
                model_substr = rest[i + 1]
                i += 2
            elif tok.startswith("--model="):
                model_substr = tok.split("=", 1)[1]
                i += 1
            elif tok in ("--demo", "--json"):
                i += 1
            elif tok in ("-h", "--help"):
                print_help()
                return 0
            else:
                print(f"Unknown option for sessions: {tok}", file=sys.stderr)
                return 2

        if sort_key not in ("cost", "tokens", "cache", "time"):
            print(f"Invalid --sort key: {sort_key} (choose from: cost, tokens, cache, time)", file=sys.stderr)
            return 2

        rows = demo_ledger_rows() if use_demo else load_ledger_rows()
        filtered = _filter_rows(rows, since_ts=since_ts, model_substr=model_substr)
        ordered = _sort_rows(filtered, sort_key)[:limit]

        if as_json:
            print(json.dumps({"sort": sort_key, "count": len(ordered), "sessions": ordered}, ensure_ascii=False, indent=2))
        else:
            print(render_sessions_report(ordered, sort_key=sort_key, limit=limit, en=en))
        return 0

    if sub == "daily":
        weeks = 12
        model_substr = None
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--weeks" and i + 1 < len(rest):
                try:
                    weeks = int(rest[i + 1])
                except ValueError:
                    print(f"Invalid --weeks value: {rest[i + 1]}", file=sys.stderr)
                    return 2
                i += 2
            elif tok.startswith("--weeks="):
                try:
                    weeks = int(tok.split("=", 1)[1])
                except ValueError:
                    print(f"Invalid --weeks value: {tok}", file=sys.stderr)
                    return 2
                i += 1
            elif tok == "--model" and i + 1 < len(rest):
                model_substr = rest[i + 1]
                i += 2
            elif tok.startswith("--model="):
                model_substr = tok.split("=", 1)[1]
                i += 1
            elif tok in ("--demo", "--json"):
                i += 1
            elif tok in ("-h", "--help"):
                print_help()
                return 0
            else:
                print(f"Unknown option for daily: {tok}", file=sys.stderr)
                return 2

        if weeks < 4 or weeks > 26:
            print(f"Invalid --weeks value: {weeks} (must be between 4 and 26)", file=sys.stderr)
            return 2

        raw_rows = demo_daily_rows(weeks=weeks) if use_demo else load_daily_rows()
        filtered = _filter_daily_rows(raw_rows, model_substr=model_substr)
        if as_json:
            by_day: dict[str, dict[str, Any]] = {}
            for r in filtered:
                dk = r["day"]
                s = by_day.setdefault(dk, {"day": dk, "total_tokens": 0, "cost_usd": 0.0, "burn_alerts": 0})
                s["total_tokens"] += int(r.get("total_tokens") or 0)
                s["cost_usd"] = round(s["cost_usd"] + float(r.get("cost_usd") or 0.0), 6)
                s["burn_alerts"] += int(r.get("burn_alerts") or 0)
            days_list = sorted(by_day.values(), key=lambda x: x["day"], reverse=True)
            print(json.dumps({"weeks": weeks, "days": days_list}, ensure_ascii=False, indent=2))
        else:
            print(render_daily_heatmap(filtered, weeks=weeks, en=en))
        return 0

    if sub in ("weekly", "monthly"):
        limit = 8 if sub == "weekly" else 6
        model_substr = None
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--limit" and i + 1 < len(rest):
                try:
                    limit = int(rest[i + 1])
                except ValueError:
                    print(f"Invalid --limit value: {rest[i + 1]}", file=sys.stderr)
                    return 2
                i += 2
            elif tok.startswith("--limit="):
                try:
                    limit = int(tok.split("=", 1)[1])
                except ValueError:
                    print(f"Invalid --limit value: {tok}", file=sys.stderr)
                    return 2
                i += 1
            elif tok == "--model" and i + 1 < len(rest):
                model_substr = rest[i + 1]
                i += 2
            elif tok.startswith("--model="):
                model_substr = tok.split("=", 1)[1]
                i += 1
            elif tok in ("--demo", "--json"):
                i += 1
            elif tok in ("-h", "--help"):
                print_help()
                return 0
            else:
                print(f"Unknown option for {sub}: {tok}", file=sys.stderr)
                return 2

        if limit < 1 or limit > 52:
            print(f"Invalid --limit value: {limit} (must be between 1 and 52)", file=sys.stderr)
            return 2

        raw_rows = demo_daily_rows(weeks=24) if use_demo else load_daily_rows()
        filtered = _filter_daily_rows(raw_rows, model_substr=model_substr)
        if as_json:
            ordered, _ = _aggregate_periods(filtered, sub)
            print(json.dumps({"period": sub, "count": len(ordered[:limit]), "items": ordered[:limit]}, ensure_ascii=False, indent=2))
        else:
            print(render_period_report(filtered, period=sub, limit=limit, en=en))
        return 0

    if sub == "sidebar":
        interval = 1.0
        once = False
        do_split = False
        dry_run = False
        session_filter: str | None = None
        model_substr: str | None = None
        limit = 6
        width_override: int | None = None
        height_override: int | None = None
        passthrough: list[str] = []

        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--split":
                do_split = True
                i += 1
            elif tok == "--dry-run":
                dry_run = True
                i += 1
            elif tok == "--once":
                once = True
                i += 1
            elif tok in ("--demo", "--json"):
                if tok == "--demo":
                    passthrough.append(tok)
                i += 1
            elif tok == "--interval" and i + 1 < len(rest):
                try:
                    interval = float(rest[i + 1])
                except ValueError:
                    print(f"Invalid --interval value: {rest[i + 1]}", file=sys.stderr)
                    return 2
                passthrough.extend(["--interval", rest[i + 1]])
                i += 2
            elif tok.startswith("--interval="):
                raw_v = tok.split("=", 1)[1]
                try:
                    interval = float(raw_v)
                except ValueError:
                    print(f"Invalid --interval value: {tok}", file=sys.stderr)
                    return 2
                passthrough.append(tok)
                i += 1
            elif tok == "--session" and i + 1 < len(rest):
                session_filter = rest[i + 1]
                passthrough.extend(["--session", rest[i + 1]])
                i += 2
            elif tok.startswith("--session="):
                session_filter = tok.split("=", 1)[1]
                passthrough.append(tok)
                i += 1
            elif tok == "--model" and i + 1 < len(rest):
                model_substr = rest[i + 1]
                passthrough.extend(["--model", rest[i + 1]])
                i += 2
            elif tok.startswith("--model="):
                model_substr = tok.split("=", 1)[1]
                passthrough.append(tok)
                i += 1
            elif tok == "--limit" and i + 1 < len(rest):
                try:
                    limit = int(rest[i + 1])
                except ValueError:
                    print(f"Invalid --limit value: {rest[i + 1]}", file=sys.stderr)
                    return 2
                passthrough.extend(["--limit", rest[i + 1]])
                i += 2
            elif tok.startswith("--limit="):
                raw_v = tok.split("=", 1)[1]
                try:
                    limit = int(raw_v)
                except ValueError:
                    print(f"Invalid --limit value: {tok}", file=sys.stderr)
                    return 2
                passthrough.append(tok)
                i += 1
            elif tok == "--width" and i + 1 < len(rest):
                try:
                    width_override = int(rest[i + 1])
                except ValueError:
                    print(f"Invalid --width value: {rest[i + 1]}", file=sys.stderr)
                    return 2
                i += 2
            elif tok.startswith("--width="):
                try:
                    width_override = int(tok.split("=", 1)[1])
                except ValueError:
                    print(f"Invalid --width value: {tok}", file=sys.stderr)
                    return 2
                i += 1
            elif tok == "--height" and i + 1 < len(rest):
                try:
                    height_override = int(rest[i + 1])
                except ValueError:
                    print(f"Invalid --height value: {rest[i + 1]}", file=sys.stderr)
                    return 2
                i += 2
            elif tok.startswith("--height="):
                try:
                    height_override = int(tok.split("=", 1)[1])
                except ValueError:
                    print(f"Invalid --height value: {tok}", file=sys.stderr)
                    return 2
                i += 1
            elif tok in ("-h", "--help"):
                print_help()
                return 0
            else:
                print(f"Unknown option for sidebar: {tok}", file=sys.stderr)
                return 2

        if not math.isfinite(interval) or interval < 0.5 or interval > 30.0:
            print(f"Invalid --interval value: {interval} (must be between 0.5 and 30)", file=sys.stderr)
            return 2
        if limit < 1 or limit > 30:
            print(f"Invalid --limit value: {limit} (must be between 1 and 30)", file=sys.stderr)
            return 2
        if width_override is not None and (width_override < 28 or width_override > 200):
            print(f"Invalid --width value: {width_override} (must be between 28 and 200)", file=sys.stderr)
            return 2
        if height_override is not None and (height_override < 14 or height_override > 200):
            print(f"Invalid --height value: {height_override} (must be between 14 and 200)", file=sys.stderr)
            return 2

        if do_split:
            return launch_sidebar_split(passthrough_args=passthrough, dry_run=dry_run, en=en)

        if as_json:
            snap = (
                demo_sidebar_snapshot(session_filter=session_filter, model_substr=model_substr, limit=limit)
                if use_demo
                else load_sidebar_snapshot(session_filter=session_filter, model_substr=model_substr, limit=limit)
            )
            print(json.dumps(snap, ensure_ascii=False, indent=2))
            return 0

        return run_sidebar_loop(
            interval=interval,
            once=once,
            demo=use_demo,
            session_filter=session_filter,
            model_substr=model_substr,
            limit=limit,
            width_override=width_override,
            height_override=height_override,
            en=en,
        )

    if sub == "doctor":
        run_bench = True
        for tok in rest:
            if tok == "--no-bench":
                run_bench = False
            elif tok == "--json":
                pass
            elif tok in ("-h", "--help"):
                print_help()
                return 0
            else:
                print(f"Unknown option for doctor: {tok}", file=sys.stderr)
                return 2

        report = run_doctor_checks(run_bench=run_bench, en=en)
        if as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(render_doctor_report(report, en=en))
        return 1 if report["status"] == "fail" else 0

    if sub == "export":
        fmt = "csv"
        table = "sessions"
        days: int | None = None
        model_substr = None
        out_path: str | None = None

        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--format" and i + 1 < len(rest):
                fmt = rest[i + 1].strip().lower()
                i += 2
            elif tok.startswith("--format="):
                fmt = tok.split("=", 1)[1].strip().lower()
                i += 1
            elif tok == "--table" and i + 1 < len(rest):
                table = rest[i + 1].strip().lower()
                i += 2
            elif tok.startswith("--table="):
                table = tok.split("=", 1)[1].strip().lower()
                i += 1
            elif tok == "--days" and i + 1 < len(rest):
                try:
                    days = int(rest[i + 1])
                except ValueError:
                    print(f"Invalid --days value: {rest[i + 1]}", file=sys.stderr)
                    return 2
                i += 2
            elif tok.startswith("--days="):
                try:
                    days = int(tok.split("=", 1)[1])
                except ValueError:
                    print(f"Invalid --days value: {tok}", file=sys.stderr)
                    return 2
                i += 1
            elif tok == "--model" and i + 1 < len(rest):
                model_substr = rest[i + 1]
                i += 2
            elif tok.startswith("--model="):
                model_substr = tok.split("=", 1)[1]
                i += 1
            elif tok in ("--output", "-o") and i + 1 < len(rest):
                out_path = rest[i + 1]
                i += 2
            elif tok.startswith("--output="):
                out_path = tok.split("=", 1)[1]
                i += 1
            elif tok == "--demo":
                i += 1
            elif tok in ("-h", "--help"):
                print_help()
                return 0
            else:
                print(f"Unknown option for export: {tok}", file=sys.stderr)
                return 2

        if fmt not in ("csv", "json"):
            print(f"Invalid --format value: {fmt} (choose from: csv, json)", file=sys.stderr)
            return 2
        if table not in ("sessions", "daily"):
            print(f"Invalid --table value: {table} (choose from: sessions, daily)", file=sys.stderr)
            return 2
        if days is not None and (days < 1 or days > 3650):
            print(f"Invalid --days value: {days} (must be between 1 and 3650)", file=sys.stderr)
            return 2

        fields, records = build_export_records(table=table, days=days, model_substr=model_substr, demo=use_demo)
        serialized = format_export_payload(fmt=fmt, table=table, fields=fields, records=records)

        if out_path:
            target = os.path.abspath(os.path.expanduser(out_path))
            parent = os.path.dirname(target)
            try:
                os.makedirs(parent, exist_ok=True)
                fd, tmp_p = tempfile.mkstemp(prefix=".agy-export-", suffix=".tmp", dir=parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                        f.write(serialized)
                    os.replace(tmp_p, target)
                except OSError:
                    if os.path.exists(tmp_p):
                        os.unlink(tmp_p)
                    raise
            except OSError as exc:
                print(f"Failed to write export file: {exc}", file=sys.stderr)
                return 1
            msg = (
                f"Exported {len(records)} {table} rows ({fmt}) -> {_tilde_path(target)}"
                if en
                else f"已导出 {len(records)} 条 {table} 记录（{fmt}）-> {_tilde_path(target)}"
            )
            print(msg, file=sys.stderr)
        else:
            sys.stdout.write(serialized)
        return 0

    if sub == "open":
        dry_run = False
        query_parts: list[str] = []
        for tok in rest:
            if tok == "--dry-run":
                dry_run = True
            elif tok in ("-h", "--help"):
                print_help()
                return 0
            elif tok.startswith("-"):
                print(f"Unknown option for open: {tok}", file=sys.stderr)
                return 2
            else:
                query_parts.append(tok)

        query = " ".join(query_parts).strip()
        if not query:
            print("Usage: aq open <SESSION_ID_PREFIX|TITLE> [--dry-run]", file=sys.stderr)
            return 2

        rows = load_ledger_rows()
        matched = resolve_session_by_query(query, rows)
        if matched is None:
            # 若输入本身像完整会话 ID，允许直接按 ID 跳转／恢复
            raw_cid = query.lstrip("#")
            if len(raw_cid) >= 16 and " " not in raw_cid:
                cid = raw_cid
                title = f"#{raw_cid[:6]}"
            else:
                msg = (
                    f"No session matches '{query}'. Run `aq sessions` to list IDs."
                    if en
                    else f"未找到匹配「{query}」的会话，可运行 `aq sessions` 查看短 ID。"
                )
                print(msg, file=sys.stderr)
                return 1
        else:
            cid = str(matched.get("conversation_id") or "")
            title = format_session_display_name(matched, include_short_id=False)

        ok, _, msg = open_session_in_terminal(cid, title=title, dry_run=dry_run, en=en)
        stream = sys.stdout if ok else sys.stderr
        print(msg, file=stream)
        return 0 if ok else 1

    suggestion = _suggest_subcommand(sub)
    if suggestion:
        hint_line = f"Did you mean: {suggestion}?" if en else f"你是不是想输入：`{suggestion}`？（例如 `aq {suggestion}`）"
        print(f"Unknown command: {sub}\n{hint_line}\nRun `agy-quota-statusline --help` for usage.", file=sys.stderr)
    else:
        print(f"Unknown command: {sub}\nRun `agy-quota-statusline --help` for usage.", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if "--version" in args or "-v" in args:
        print(f"agy-quota-statusline {__version__}")
        return 0
    if args and args[0] in ("status", "sessions", "daily", "weekly", "monthly", "sidebar", "open", "doctor", "export", "help", "-h", "--help"):
        return _run_cli_subcommand(args)
    if "--demo" in args:
        print(
            render_statusline(
                demo_payload(),
                speed_override=(84.6, True),
                use_quota_state=False,
                record_ledger=False,
            )
        )
        return 0
    if args:
        return _run_cli_subcommand(args)

    # 在交互式终端里直接敲 `aq`（非 agy stdin 管道调用）时，直接展示 status 总览而非阻塞等 stdin
    try:
        if sys.stdin.isatty():
            print(render_status_summary(load_ledger_rows(), en=is_english_mode()))
            hint = (
                f"\n{FG_GRAY}Tip: aq sidebar --split | aq sessions --sort cost | aq daily | aq weekly | aq --help{RESET}"
                if is_english_mode()
                else f"\n{FG_GRAY}常用命令：aq sidebar --split | aq sessions --sort cost | aq daily | aq weekly | aq --help{RESET}"
            )
            print(hint)
            return 0
    except Exception:
        pass

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    try:
        print(render_statusline(payload))
    except Exception:
        wk_label = "wk" if is_english_mode() else "周"
        print(f"{FG_GRAY}● 5h -- · {wk_label} --{RESET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
