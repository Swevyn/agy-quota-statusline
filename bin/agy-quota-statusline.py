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
- --demo / --version / --help

环境变量配置（均为可选）：
- AGY_STATUSLINE_LANG=zh|en         切换标签语言（默认 zh，支持 en）
- AGY_STATUSLINE_DB_PATH=...        自定义 SQLite 账本路径（默认 ~/.local/share/agy-quota-statusline/usage.db，设为 off 禁用）
- AGY_STATUSLINE_BURN_ALERT_USD=5   单会话烧钱红警阈值（USD，默认 5.0）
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

__version__ = "0.5.0"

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


BURN_SPIKE_WINDOW_SECONDS = 120.0
BURN_SPIKE_DELTA_TOKENS = 150_000
BURN_SPIKE_DELTA_USD = 1.50
LEDGER_SYNC_MIN_INTERVAL_SECONDS = 3.0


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
    burn_alert = usd >= threshold_usd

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
        return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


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
        + _pad_visible("SESSION / PROJECT", 24) + " "
        + _pad_visible("MODEL", 16) + " "
        + _pad_visible("TOKENS", 8, "right") + " "
        + _pad_visible("CACHE", 6, "right") + " "
        + _pad_visible("EST. USD", 10, "right") + " "
        + _pad_visible("ACTIVE", 8, "right")
        + f"{RESET}"
    )
    divider = f"{FG_GRAY}{'─' * 81}{RESET}"
    lines = [title, divider, hdr, divider]

    for idx, r in enumerate(ordered, start=1):
        proj = str(r.get("project") or "").strip()
        cid = str(r.get("conversation_id") or "")
        label = f"{proj} ({cid[:6]})" if proj else cid[:20]
        label = _truncate_text(label, 24)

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
            + _pad_visible(name_col, 24) + " "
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
    top_proj = str(top_cost.get("project") or top_cost.get("conversation_id", "")[:12])
    top_msg = (
        f"{FG_GRAY}Heaviest session:{RESET} {BOLD}{top_proj}{RESET} "
        f"({format_compact_tokens(int(top_cost.get('total_tokens') or 0))}, {FG_BRIGHT_YELLOW}~${float(top_cost.get('cost_usd') or 0.0):.2f}{RESET})"
        if en
        else f"{FG_GRAY}最高消耗会话：{RESET}{BOLD}{top_proj}{RESET} "
        f"({format_compact_tokens(int(top_cost.get('total_tokens') or 0))}，{FG_BRIGHT_YELLOW}~${float(top_cost.get('cost_usd') or 0.0):.2f}{RESET})"
    )
    lines.append(top_msg)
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

Environment:
  AGY_STATUSLINE_LANG=zh|en       UI language (default: zh)
  AGY_STATUSLINE_DB_PATH=PATH     Custom SQLite ledger path (set `off` to disable)
  AGY_STATUSLINE_BURN_ALERT_USD=5 Burn alert USD threshold (default: 5.0)"""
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
            summary = {
                "version": __version__,
                "db_path": db_file_path(),
                "total_sessions": len(rows),
                "total_tokens": sum(int(r.get("total_tokens") or 0) for r in rows),
                "total_cost_usd": round(sum(float(r.get("cost_usd") or 0.0) for r in rows), 4),
                "last_24h_sessions": len(_filter_rows(rows, since_ts=now_ts - 86400.0)),
                "last_7d_sessions": len(_filter_rows(rows, since_ts=now_ts - 7 * 86400.0)),
                "burn_alert_sessions": sum(1 for r in rows if r.get("burn_alert")),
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

    print(f"Unknown command: {sub}\nRun `agy-quota-statusline --help` for usage.", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if "--version" in args or "-v" in args:
        print(f"agy-quota-statusline {__version__}")
        return 0
    if args and args[0] in ("status", "sessions", "daily", "weekly", "monthly", "help", "-h", "--help"):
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
                f"\n{FG_GRAY}Tip: aq sessions --sort cost | aq daily | aq weekly | aq monthly | aq --help{RESET}"
                if is_english_mode()
                else f"\n{FG_GRAY}常用命令：aq sessions --sort cost | aq daily | aq weekly | aq monthly | aq --help{RESET}"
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
