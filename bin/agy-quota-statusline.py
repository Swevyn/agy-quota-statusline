#!/usr/bin/env python3
"""Antigravity CLI (agy) 实时配额单行状态栏插件。

读取 agy 传入 stdin 的会话状态 JSON，在同一行实时展示：
- 5 小时滚动窗口剩余额度（进度条、百分比与重置倒计时）
- 周剩余额度（进度条、百分比与重置倒计时）
- 当前输出 token 速度（t/s，活跃生成时高亮实时速率，空闲保留最近一轮速率）
- 当前 Agent 状态、模式、模型名与上下文窗口占用率

环境变量配置（均为可选）：
- AGY_STATUSLINE_LANG=zh|en    切换标签语言（默认 zh，支持 en 显示 5h / wk）
- AGY_STATUSLINE_DUMP=1        将脱敏后的 quota/model 字段写入 /tmp/agy-quota-debug.json
- AGY_STATUSLINE_STATE_DIR=... 自定义 token 速率采样缓存目录（默认系统临时目录）
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from typing import Any

__version__ = "0.2.0"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# 标准 ANSI 16 色，自动继承当前终端配色方案（Catppuccin / Tokyo Night / Solarized 等）
RESET = "\033[0m"
BOLD = "\033[1m"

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

    family = detect_model_family(model_obj)
    if family:
        matched = [e for e in entries if bucket_matches_family(e[0], family)]
        if matched:
            entries = matched
        else:
            # 未命中当前家族时，排除明确属于其他家族的桶，避免误显示别家额度
            foreign = [f for f in ("gemini", "claude", "gpt") if f != family]
            neutral = [e for e in entries if not any(bucket_matches_family(e[0], f) for f in foreign)]
            if neutral:
                entries = neutral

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


def render_bar(pct: float, width: int = 8) -> str:
    pct = clamp(pct, 0.0, 100.0)
    scaled = pct / 100.0 * width
    full = int(scaled)
    rem = scaled - full
    chars: list[str] = []
    for i in range(width):
        if i < full:
            chars.append("█")
        elif i == full and full < width:
            if rem >= 0.75:
                chars.append("▓")
            elif rem >= 0.50:
                chars.append("▒")
            elif rem >= 0.25:
                chars.append("░")
            else:
                chars.append("·")
        else:
            chars.append("·")
    return "".join(chars)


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
            bar = render_bar(pct, width=bar_width)
            return f"{FG_GRAY}{label}{RESET} {color}{bar}{RESET} {color}{BOLD}{pct_text}{RESET}{reset_suffix}"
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

    if slot is None:
        state[conv_id] = {
            "last_tokens": cur_tokens,
            "last_ts": ts,
            "last_rate": None,
            "rate_ts": None,
            "turn_start_tokens": cur_tokens,
            "turn_start_ts": ts if is_active else None,
            "was_active": is_active,
            "updated_at": ts,
        }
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
        state[conv_id] = {
            "last_tokens": cur_tokens,
            "last_ts": ts,
            "last_rate": None,
            "rate_ts": None,
            "turn_start_tokens": cur_tokens,
            "turn_start_ts": ts if is_active else None,
            "was_active": is_active,
            "updated_at": ts,
        }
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

    state[conv_id] = {
        "last_tokens": int(last_tokens),
        "last_ts": float(last_ts),
        "last_rate": last_rate if isinstance(last_rate, (int, float)) else None,
        "rate_ts": float(rate_ts) if isinstance(rate_ts, (int, float)) else None,
        "turn_start_tokens": int(turn_start_tokens) if isinstance(turn_start_tokens, (int, float)) else cur_tokens,
        "turn_start_ts": float(turn_start_ts) if isinstance(turn_start_ts, (int, float)) else None,
        "was_active": is_active,
        "updated_at": ts,
    }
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
    """仅在显式开启调试开关时导出脱敏后的 quota/model 结构，不含邮箱与路径。"""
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
    bar_w: int,
    show_reset: bool,
    include_model: bool,
    compact_model: bool,
    include_meta: bool,
    include_speed: bool,
    en: bool,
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

    if not include_meta:
        if include_speed and speed_str:
            return f"{state_icon} {quota_str}{pipe}{speed_str}"
        return f"{state_icon} {quota_str}"

    model_str = format_model(model_obj, compact=compact_model) if include_model else ""
    ctx_str = format_context(ctx_obj)
    spd = speed_str if include_speed else ""
    meta_parts = [p for p in (spd, mode_str, model_str, ctx_str) if p]
    meta_str = sep.join(meta_parts)

    if meta_str:
        return f"{state_icon} {quota_str}{pipe}{meta_str}"
    return f"{state_icon} {quota_str}"


def render_statusline(
    payload: dict[str, Any],
    now_utc: datetime | None = None,
    now_ts: float | None = None,
    speed_override: tuple[float | None, bool] | None = None,
) -> str:
    now = now_utc or datetime.now(timezone.utc)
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
        rate, is_live = compute_output_speed(payload, now_ts=now_ts)
    speed_str = format_speed(rate, is_live)

    five_h, weekly, others = select_quota_buckets(quota_obj, model_obj, now)
    has_any_quota = five_h is not None or weekly is not None or bool(others)

    # 严格单行：按终端实时宽度从完整到精简依次降级，优先保留 5h / 周额度与实时速度
    # (bar_w, show_reset, include_model, compact_model, include_meta, include_speed)
    tiers = (
        (8, True, True, False, True, True),
        (6, True, True, True, True, True),
        (0, True, True, True, True, True),
        (0, True, False, True, True, True),
        (0, True, False, True, False, True),
        (0, True, False, True, False, False),
        (0, False, False, True, False, False),
    )

    last_line = ""
    for bar_w, show_reset, include_model, compact_model, include_meta, include_speed in tiers:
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
            bar_w=bar_w,
            show_reset=show_reset,
            include_model=include_model,
            compact_model=compact_model,
            include_meta=include_meta,
            include_speed=include_speed,
            en=en,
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
        "context_window": {"used_percentage": 18.4, "total_output_tokens": 1240},
        "terminal_width": 130,
        "quota": {
            "gemini-5h": {"remaining_fraction": 0.78, "reset_in_seconds": 9900},
            "gemini-weekly": {"remaining_fraction": 0.92, "reset_in_seconds": 518400},
        },
    }


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if "--version" in args or "-v" in args:
        print(f"agy-quota-statusline {__version__}")
        return 0
    if "--demo" in args:
        print(render_statusline(demo_payload(), speed_override=(84.6, True)))
        return 0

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
