"""agy-quota-statusline 核心渲染与一键安装脚本端到端测试。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
import unicodedata

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "agy-quota-statusline.py"
INSTALLER = ROOT / "install.sh"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_SPEC = importlib.util.spec_from_file_location("agy_quota_statusline", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
SL = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(SL)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def visible_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in strip_ansi(text))


class StatuslineRenderTests(unittest.TestCase):
    def run_script(self, payload: str, args: list[str] | None = None, env_extra: dict[str, str] | None = None):
        with tempfile.TemporaryDirectory() as td:
            env = os.environ.copy()
            env.pop("AGY_STATUSLINE_LANG", None)
            env.pop("AGY_STATUSLINE_DUMP", None)
            env["AGY_STATUSLINE_STATE_DIR"] = td
            if env_extra:
                env.update(env_extra)
            proc = subprocess.run(
                ["python3", str(SCRIPT), *(args or [])],
                input=payload,
                text=True,
                capture_output=True,
                env=env,
                timeout=5,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r}")
            self.assertEqual(proc.stderr, "")
            return proc.stdout.rstrip("\n")

    def test_wide_dual_quota_zh_and_en(self):
        data = json.dumps({
            "agent_state": "idle",
            "cycle_mode": "auto",
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {"used_percentage": 14.2},
            "terminal_width": 132,
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.82, "reset_in_seconds": 8100},
                "gemini-weekly": {"remaining_fraction": 0.9378, "reset_in_seconds": 560580},
            },
        })
        zh = strip_ansi(self.run_script(data))
        self.assertNotIn("\n", zh)
        self.assertIn("5h", zh)
        self.assertIn("82%", zh)
        self.assertIn("2h15m", zh)
        self.assertIn("周", zh)
        self.assertIn("94%", zh)
        self.assertIn("6d11h", zh)
        self.assertIn("Gemini 4 Neon (High)", zh)
        self.assertIn("ctx 14%", zh)

        en = strip_ansi(self.run_script(data, env_extra={"AGY_STATUSLINE_LANG": "en"}))
        self.assertIn("wk", en)
        self.assertNotIn("周", en)

    def test_multi_family_follows_active_model(self):
        data = json.dumps({
            "agent_state": "working",
            "cycle_mode": "plan",
            "model": {"id": "claude-sonnet-4", "display_name": "Claude Sonnet 4"},
            "context_window": {"used_percentage": 88.5},
            "terminal_width": 120,
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.99, "reset_in_seconds": 17000},
                "gemini-weekly": {"remaining_fraction": 0.95, "reset_in_seconds": 500000},
                "claude-short": {"remaining_fraction": 0.145, "reset_in_seconds": 2700},
                "claude-weekly": {"remaining_fraction": 0.42, "reset_in_seconds": 172800},
            },
        })
        raw = self.run_script(data)
        plain = strip_ansi(raw)
        self.assertNotIn("\n", plain)
        self.assertIn("45m", plain)
        self.assertIn("42%", plain)
        self.assertIn("2d", plain)
        self.assertNotIn("99%", plain)
        # <=20% 触发亮红预警色 \033[91m
        self.assertIn("\033[91m", raw)

    def test_third_party_model_uses_3p_buckets_not_gemini(self):
        # 真实 agy 载荷：Claude 计入 3p-*，不得回退显示剩余更少的 gemini 桶
        quota = {
            "3p-5h": {"remaining_fraction": 0.8832314, "reset_in_seconds": 17688},
            "3p-weekly": {"remaining_fraction": 0.9416157, "reset_in_seconds": 604488},
            "gemini-5h": {"remaining_fraction": 0.009174467, "reset_in_seconds": 554},
            "gemini-weekly": {"remaining_fraction": 0.14592627, "reset_in_seconds": 250273},
        }
        for model in ("Claude Opus 5.5 (Medium)", "GPT-OSS 120B"):
            data = json.dumps({"model": {"id": model, "display_name": model},
                               "terminal_width": 200, "quota": quota})
            plain = strip_ansi(self.run_script(data))
            self.assertIn("88%", plain, msg=model)
            self.assertIn("94%", plain, msg=model)
            self.assertNotIn("0.9%", plain, msg=model)
            self.assertNotIn("15%", plain, msg=model)

        # Gemini 模型仍只看 gemini-* 桶
        data = json.dumps({"model": {"id": "gemini-4-neon"}, "terminal_width": 200, "quota": quota})
        plain = strip_ansi(self.run_script(data))
        self.assertIn("0.9%", plain)
        self.assertIn("15%", plain)
        self.assertNotIn("88%", plain)

    def test_family_without_own_bucket_ignores_foreign_buckets(self):
        data = json.dumps({
            "model": {"id": "claude-x"}, "terminal_width": 200,
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.01, "reset_in_seconds": 600},
                "pool-5h": {"remaining_fraction": 0.7, "reset_in_seconds": 9000},
            },
        })
        plain = strip_ansi(self.run_script(data))
        self.assertIn("70%", plain)
        self.assertNotIn("1.0%", plain)

    def test_only_foreign_family_buckets_never_leak(self):
        # 仅返回外家族桶时绝不跨家族错显，避免 Gemini 会话闪现 3p 额度
        data = json.dumps({
            "model": {"id": "Gemini 4 Neon (High)", "display_name": "Gemini 4 Neon (High)"},
            "terminal_width": 200,
            "quota": {
                "3p-5h": {"remaining_fraction": 0.78, "reset_in_seconds": 10300},
                "3p-weekly": {"remaining_fraction": 0.69, "reset_in_seconds": 560000},
            },
        })
        plain = strip_ansi(self.run_script(data))
        self.assertIn("5h --", plain)
        self.assertNotIn("78%", plain)
        self.assertNotIn("69%", plain)

    def test_unknown_bucket_inferred_by_reset_seconds_and_iso_time(self):
        data = json.dumps({
            "agent_state": "tool_use",
            "model": {"id": "gemini-pro", "display_name": "Gemini Pro"},
            "terminal_width": 125,
            "quota": {
                "bucket_a": {"remaining_fraction": 0.052, "reset_in_seconds": 14400},
                "bucket_b": {"remaining_fraction": 0.65, "reset_time": "2099-01-01T00:00:00Z"},
            },
        })
        plain = strip_ansi(self.run_script(data))
        self.assertIn("5.2%", plain)
        self.assertIn("4h", plain)
        self.assertIn("65%", plain)

    def test_remaining_amount_and_disabled_bucket(self):
        data = json.dumps({
            "agent_state": "idle",
            "terminal_width": 120,
            "quota": {
                "gemini-5h": {"remaining_amount": 35, "reset_in_seconds": 30},
                "gemini-weekly": {"disabled": True},
            },
        })
        plain = strip_ansi(self.run_script(data))
        self.assertIn("35", plain)
        self.assertIn("<1m", plain)
        self.assertIn("已停用", plain)

    def test_strict_single_line_across_all_widths(self):
        base = {
            "agent_state": "idle",
            "cycle_mode": "auto",
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {"used_percentage": 18.4},
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.76, "reset_in_seconds": 10920},
                "gemini-weekly": {"remaining_fraction": 0.92, "reset_in_seconds": 489600},
            },
        }
        for width in (140, 115, 95, 72, 55, 36):
            out = self.run_script(json.dumps({**base, "terminal_width": width}))
            self.assertNotIn("\n", out, msg=f"width={width} wrapped")
            self.assertLessEqual(visible_width(out), width, msg=f"width={width} overflowed")

    def test_invalid_and_empty_inputs_never_crash(self):
        for raw in ("", "{broken", "{}", json.dumps({"quota": None, "model": None}), "[]"):
            plain = strip_ansi(self.run_script(raw))
            self.assertNotIn("\n", plain)
            self.assertIn("5h --", plain)
            self.assertIn("周 --", plain)

    def test_sleek_bar_rendering_and_dual_tone_track(self):
        # 正常值、半格精度与极值边界
        self.assertEqual(SL.render_bar(0.0, 8), "────────")
        self.assertEqual(SL.render_bar(0.9, 8), "╸───────")
        self.assertEqual(SL.render_bar(15.0, 8), "━───────")
        self.assertEqual(SL.render_bar(44.0, 8), "━━━╸────")
        self.assertEqual(SL.render_bar(88.0, 8), "━━━━━━━─")
        self.assertEqual(SL.render_bar(96.0, 8), "━━━━━━━╸")
        self.assertEqual(SL.render_bar(100.0, 8), "━━━━━━━━")
        self.assertEqual(SL.render_bar(-5.0, 8), "────────")
        self.assertEqual(SL.render_bar(120.0, 8), "━━━━━━━━")
        self.assertEqual(SL.render_bar(50.0, 0), "")

        # 双色渲染：前景为状态色、未填充底轨为暗灰，且不再输出粗块或网纹字符
        colored = SL.format_bar(88.0, 8, SL.FG_BRIGHT_GREEN)
        self.assertIn(f"{SL.FG_BRIGHT_GREEN}━━━━━━━{SL.RESET}", colored)
        self.assertIn(f"{SL.DIM}{SL.FG_GRAY}─{SL.RESET}", colored)
        for legacy in ("█", "▓", "▒", "░"):
            self.assertNotIn(legacy, strip_ansi(colored))

    def test_cli_flags_demo_and_version(self):
        ver = self.run_script("", args=["--version"])
        self.assertTrue(ver.startswith("agy-quota-statusline "))
        demo = strip_ansi(self.run_script("", args=["--demo"]))
        self.assertNotIn("\n", demo)
        self.assertIn("5h", demo)
        self.assertIn("周", demo)
        self.assertIn("t/s", demo)
        self.assertIn("~$0.42", demo)


class TokenCostTests(unittest.TestCase):
    def test_reported_cost_precedence_and_formatting_tiers(self):
        # 优先采用 agy 上报的 cost.total_usd，不被 token 估算覆盖
        payload = {
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {"total_input_tokens": 500_000, "total_output_tokens": 100_000},
            "cost": {"total_usd": 0.4213, "subagent_usd": 0.05, "estimated": False},
        }
        self.assertAlmostEqual(SL.estimate_consumed_cost_usd(payload), 0.4213, places=4)

        # 各金额区间格式与渐进着色
        tiny = SL.format_cost(0.0004)
        self.assertEqual(strip_ansi(tiny), "<$0.001")
        self.assertIn(SL.FG_GREEN, tiny)

        sub_cent = SL.format_cost(0.0046)
        self.assertEqual(strip_ansi(sub_cent), "~$0.005")
        self.assertIn(SL.FG_GREEN, sub_cent)

        normal = SL.format_cost(0.4213)
        self.assertEqual(strip_ansi(normal), "~$0.42")
        self.assertIn(SL.FG_GREEN, normal)

        medium = SL.format_cost(3.5)
        self.assertEqual(strip_ansi(medium), "~$3.50")
        self.assertIn(SL.FG_BRIGHT_YELLOW, medium)

        high = SL.format_cost(12.34)
        self.assertEqual(strip_ansi(high), "~$12.34")
        self.assertIn(SL.FG_BRIGHT_RED, high)

        huge = SL.format_cost(125.44)
        self.assertEqual(strip_ansi(huge), "~$125.4")
        self.assertIn(SL.FG_BRIGHT_RED, huge)

        # 0、负值、非有限数与 bool 均静默忽略
        for bad in (None, 0, 0.0, -1.5, float("nan"), float("inf"), True):
            self.assertEqual(SL.format_cost(bad), "")

    def test_fallback_estimation_when_cost_absent_or_zero(self):
        # Gemini 4 Neon: $3/M input, $15/M output -> 100k in ($0.30) + 20k out ($0.30) = $0.60
        p_neon = {
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {"total_input_tokens": 100_000, "total_output_tokens": 20_000},
        }
        self.assertAlmostEqual(SL.estimate_consumed_cost_usd(p_neon), 0.60, places=4)

        # cost.total_usd 为 0 或非法类型时回退 token 估算（Claude Opus: $4/M in, $20/M out）
        p_opus = {
            "model": {"id": "claude-opus-5-5", "display_name": "Claude Opus 5.5"},
            "cost": {"total_usd": 0},
            "context_window": {"total_input_tokens": 50_000, "total_output_tokens": 10_000},
        }
        self.assertAlmostEqual(SL.estimate_consumed_cost_usd(p_opus), 0.40, places=4)

        # 无累计字段时回退 current_usage（含缓存读/写折算，Claude Sonnet: $2/$10/$0.10）
        p_cur = {
            "model": {"id": "claude-sonnet-5-5"},
            "context_window": {
                "current_usage": {
                    "input_tokens": 100_000,
                    "output_tokens": 10_000,
                    "cache_read_input_tokens": 200_000,
                    "cache_creation_input_tokens": 40_000,
                }
            },
        }
        # 0.20 + 0.10 + 0.02 + 0.10 = 0.42
        self.assertAlmostEqual(SL.estimate_consumed_cost_usd(p_cur), 0.42, places=4)

        # 未知模型且无 cost 时不伪造金额；无 token 消耗时也不显示
        self.assertIsNone(SL.estimate_consumed_cost_usd({
            "model": {"id": "mystery-local-llm"},
            "context_window": {"total_input_tokens": 50_000, "total_output_tokens": 10_000},
        }))
        self.assertIsNone(SL.estimate_consumed_cost_usd({
            "model": {"id": "gemini-4-neon-high"},
            "context_window": {"total_input_tokens": 0, "total_output_tokens": 0},
        }))

    def test_single_line_width_with_speed_and_cost(self):
        base = {
            "conversation_id": "conv-cost-w",
            "agent_state": "working",
            "cycle_mode": "auto",
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {"used_percentage": 22.0, "total_output_tokens": 1240},
            "cost": {"total_usd": 0.85, "subagent_usd": 0.12, "estimated": False},
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.80, "reset_in_seconds": 7200},
                "gemini-weekly": {"remaining_fraction": 0.90, "reset_in_seconds": 345600},
            },
        }
        for width in (140, 115, 95, 72, 55, 36):
            out = SL.render_statusline(
                {**base, "terminal_width": width},
                speed_override=(86.4, True),
                use_quota_state=False,
            )
            plain = strip_ansi(out)
            self.assertNotIn("\n", plain, msg=f"width={width} wrapped")
            self.assertLessEqual(visible_width(out), width, msg=f"width={width} overflowed: {plain!r}")
            if width >= 72:
                self.assertIn("~$0.85", plain, msg=f"width={width} missing cost: {plain!r}")
                self.assertIn("86 t/s", plain, msg=f"width={width} missing speed: {plain!r}")


class OutputSpeedTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._old_dir = os.environ.get("AGY_STATUSLINE_STATE_DIR")
        self._old_db = os.environ.get("AGY_STATUSLINE_DB_PATH")
        os.environ["AGY_STATUSLINE_STATE_DIR"] = self._td.name
        os.environ["AGY_STATUSLINE_DB_PATH"] = "off"

    def tearDown(self):
        if self._old_dir is None:
            os.environ.pop("AGY_STATUSLINE_STATE_DIR", None)
        else:
            os.environ["AGY_STATUSLINE_STATE_DIR"] = self._old_dir
        if self._old_db is None:
            os.environ.pop("AGY_STATUSLINE_DB_PATH", None)
        else:
            os.environ["AGY_STATUSLINE_DB_PATH"] = self._old_db
        self._td.cleanup()

    def _payload(self, conv_id: str, state: str, total_out: int, width: int = 135):
        return {
            "conversation_id": conv_id,
            "agent_state": state,
            "cycle_mode": "auto",
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {"used_percentage": 22.0, "total_output_tokens": total_out},
            "terminal_width": width,
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.80, "reset_in_seconds": 7200},
                "gemini-weekly": {"remaining_fraction": 0.90, "reset_in_seconds": 345600},
            },
        }

    def test_streaming_ema_and_idle_retention(self):
        # 首次采样：建立基线，不显示虚构速度
        r0, live0 = SL.compute_output_speed(self._payload("c1", "working", 100), now_ts=1000.0)
        self.assertIsNone(r0)
        self.assertFalse(live0)

        # 2 秒后新增 160 tokens -> 80 t/s，活跃高亮
        r1, live1 = SL.compute_output_speed(self._payload("c1", "working", 260), now_ts=1002.0)
        self.assertAlmostEqual(r1, 80.0, places=1)
        self.assertTrue(live1)

        # 再过 1 秒新增 120 tokens (瞬时 120 t/s) -> EMA: 0.55*120 + 0.45*80 = 102.0 t/s
        r2, live2 = SL.compute_output_speed(self._payload("c1", "working", 380), now_ts=1003.0)
        self.assertAlmostEqual(r2, 102.0, places=1)
        self.assertTrue(live2)

        # 输出结束进入 idle -> 保留最近速度但取消实时高亮
        r3, live3 = SL.compute_output_speed(self._payload("c1", "idle", 380), now_ts=1005.0)
        self.assertAlmostEqual(r3, 102.0, places=1)
        self.assertFalse(live3)

        # 空闲超过 15 分钟 -> 自动隐藏陈旧速度
        r4, live4 = SL.compute_output_speed(self._payload("c1", "idle", 380), now_ts=2000.0)
        self.assertIsNone(r4)
        self.assertFalse(live4)

    def test_batch_turn_completion_speed_and_rewind_reset(self):
        # idle 建立基线 500
        SL.compute_output_speed(self._payload("c2", "idle", 500), now_ts=100.0)
        # 进入 working，流式期间未更新 token
        SL.compute_output_speed(self._payload("c2", "working", 500), now_ts=110.0)
        # 4 秒后回答结束一次性上报新增 300 tokens -> 75 t/s
        r, live = SL.compute_output_speed(self._payload("c2", "idle", 800), now_ts=114.0)
        self.assertAlmostEqual(r, 75.0, places=1)
        self.assertFalse(live)

        # /rewind 回滚导致 token 减少 -> 归零不出现负值
        r_rw, live_rw = SL.compute_output_speed(self._payload("c2", "idle", 400), now_ts=120.0)
        self.assertIsNone(r_rw)
        self.assertFalse(live_rw)

    def test_session_isolation_and_corrupted_state_recovery(self):
        # 写入损坏缓存文件，验证静默恢复不崩溃
        Path(SL.state_file_path()).write_text("{corrupt", encoding="utf-8")
        SL.compute_output_speed(self._payload("conv-a", "working", 100), now_ts=10.0)
        ra, _ = SL.compute_output_speed(self._payload("conv-a", "working", 200), now_ts=12.0)
        self.assertAlmostEqual(ra, 50.0, places=1)

        # 切到 conv-b 不受 conv-a 影响
        rb, _ = SL.compute_output_speed(self._payload("conv-b", "working", 50), now_ts=13.0)
        self.assertIsNone(rb)

    def test_single_line_width_with_live_speed(self):
        for width in (140, 115, 95, 72, 55, 36):
            out = SL.render_statusline(
                self._payload("conv-w", "working", 500, width=width),
                speed_override=(86.4, True),
            )
            self.assertNotIn("\n", out)
            self.assertLessEqual(visible_width(out), width)
            if width >= 55:
                self.assertIn("86 t/s", strip_ansi(out))


class QuotaStabilityTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._old_dir = os.environ.get("AGY_STATUSLINE_STATE_DIR")
        self._old_db = os.environ.get("AGY_STATUSLINE_DB_PATH")
        os.environ["AGY_STATUSLINE_STATE_DIR"] = self._td.name
        os.environ["AGY_STATUSLINE_DB_PATH"] = "off"

    def tearDown(self):
        if self._old_dir is None:
            os.environ.pop("AGY_STATUSLINE_STATE_DIR", None)
        else:
            os.environ["AGY_STATUSLINE_STATE_DIR"] = self._old_dir
        if self._old_db is None:
            os.environ.pop("AGY_STATUSLINE_DB_PATH", None)
        else:
            os.environ["AGY_STATUSLINE_DB_PATH"] = self._old_db
        self._td.cleanup()

    def test_missing_model_and_partial_quota_hold_without_jump(self):
        full_quota = {
            "gemini-5h": {"remaining_fraction": 0.86, "reset_time": "2026-12-01T11:10:34Z", "reset_in_seconds": 10000},
            "gemini-weekly": {"remaining_fraction": 0.96, "reset_time": "2026-12-08T06:10:34Z", "reset_in_seconds": 590000},
            "3p-5h": {"remaining_fraction": 0.78, "reset_time": "2026-12-01T11:07:59Z", "reset_in_seconds": 9800},
            "3p-weekly": {"remaining_fraction": 0.69, "reset_time": "2026-12-07T19:52:10Z", "reset_in_seconds": 560000},
        }
        # 1. 建立 Gemini 基线
        out1 = strip_ansi(SL.render_statusline({
            "conversation_id": "stab-1", "terminal_width": 160,
            "model": {"id": "Gemini 4 Neon (High)", "display_name": "Gemini 4 Neon (High)"},
            "quota": full_quota,
        }, now_ts=1000.0, speed_override=(None, False)))
        self.assertIn("86%", out1)
        self.assertIn("96%", out1)

        # 2. 瞬时 model 缺失/auto：沿用已记住的 gemini 家族，不跳到更低的 3p 额度
        out2 = strip_ansi(SL.render_statusline({
            "conversation_id": "stab-1", "terminal_width": 160,
            "model": {"id": "auto", "display_name": "Auto"},
            "quota": full_quota,
        }, now_ts=1001.0, speed_override=(None, False)))
        self.assertIn("86%", out2)
        self.assertIn("96%", out2)
        self.assertNotIn("78%", out2)

        # 3. 瞬时仅收到 3p 桶：短时宽限期内保持 gemini 快照，不闪烁 78% 也不闪 --
        out3 = strip_ansi(SL.render_statusline({
            "conversation_id": "stab-1", "terminal_width": 160,
            "model": {"id": "Gemini 4 Neon (High)"},
            "quota": {"3p-5h": full_quota["3p-5h"], "3p-weekly": full_quota["3p-weekly"]},
        }, now_ts=1005.0, speed_override=(None, False)))
        self.assertIn("86%", out3)
        self.assertIn("96%", out3)

        # 4. 超过 15s 仍无本家族桶：宽限过期，如实降级为 --
        out4 = strip_ansi(SL.render_statusline({
            "conversation_id": "stab-1", "terminal_width": 160,
            "model": {"id": "Gemini 4 Neon (High)"},
            "quota": {},
        }, now_ts=1025.0, speed_override=(None, False)))
        self.assertIn("5h --", out4)

    def test_same_window_jitter_damped_and_real_reset_or_switch_instant(self):
        def call(ts: float, model: str, g5: float, g5_reset: str = "2026-12-01T11:10:34Z", tp5: float = 0.78):
            return strip_ansi(SL.render_statusline({
                "conversation_id": "stab-2", "terminal_width": 160,
                "model": {"id": model, "display_name": model},
                "quota": {
                    "gemini-5h": {"remaining_fraction": g5, "reset_time": g5_reset, "reset_in_seconds": 10000},
                    "gemini-weekly": {"remaining_fraction": 0.95, "reset_time": "2026-12-08T06:10:34Z", "reset_in_seconds": 590000},
                    "3p-5h": {"remaining_fraction": tp5, "reset_time": "2026-12-01T11:07:59Z", "reset_in_seconds": 9800},
                    "3p-weekly": {"remaining_fraction": 0.69, "reset_time": "2026-12-07T19:52:10Z", "reset_in_seconds": 560000},
                },
            }, now_ts=ts, speed_override=(None, False)))

        # 1. 基线 86%
        self.assertIn("86%", call(1000.0, "Gemini 4 Neon (High)", 0.86))
        # 2. 同窗口 2s 后小幅向上抖动到 88% -> 抑制，维持 86%
        self.assertIn("86%", call(1002.0, "Gemini 4 Neon (High)", 0.88))
        # 3. 4s 后正常下降到 85% -> 立刻跟进，全程无向上跳变
        self.assertIn("85%", call(1004.0, "Gemini 4 Neon (High)", 0.85))
        # 4. 真实持续返还 89%：首次挂起维持 85%，持续 10s+ 后如实放行 89%
        self.assertIn("85%", call(1006.0, "Gemini 4 Neon (High)", 0.89))
        self.assertIn("89%", call(1017.0, "Gemini 4 Neon (High)", 0.89))
        # 5. 新窗口重置（reset_time 推进）：零延迟立刻展示 100%
        self.assertIn("100%", call(1020.0, "Gemini 4 Neon (High)", 1.0, g5_reset="2026-12-01T16:10:34Z"))
        # 6. 主动切换模型到 Claude：零延迟立刻切换为 3p-5h (78%)
        out_claude = call(1022.0, "Claude Opus 5.5 (Medium)", 1.0, g5_reset="2026-12-01T16:10:34Z", tp5=0.78)
        self.assertIn("78%", out_claude)
        self.assertNotIn("100%", out_claude)


class InstallerEndToEndTests(unittest.TestCase):
    def run_installer(self, home: Path, extra_args: list[str] | None = None):
        env = os.environ.copy()
        env["HOME"] = str(home)
        env.pop("AGY_SETTINGS_PATH", None)
        env.pop("AGY_STATUSLINE_INSTALL_DIR", None)
        env.pop("AGY_STATUSLINE_SKILL_DIR", None)
        env.pop("AGY_STATUSLINE_SKILLS_BASE_DIR", None)
        env.pop("AGY_STATUSLINE_SIDEBAR_SKILL_DIR", None)
        return subprocess.run(
            ["bash", str(INSTALLER), *(extra_args or [])],
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
        )

    def test_fresh_install_preserves_existing_and_uninstalls_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            settings_file = home / ".gemini" / "antigravity-cli" / "settings.json"
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text(
                json.dumps({"colorScheme": "terminal", "trustedWorkspaces": ["/tmp/demo"]}, indent=2),
                encoding="utf-8",
            )

            # 1. 本地安装并验证保留原有字段、aq 短别名创建与自动备份
            res = self.run_installer(home)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            target_bin = home / ".local" / "bin" / "agy-quota-statusline"
            alias_bin = home / ".local" / "bin" / "aq"
            skill_file = home / ".gemini" / "config" / "skills" / "aq" / "SKILL.md"
            sidebar_skill_file = home / ".gemini" / "config" / "skills" / "aq-sidebar" / "SKILL.md"
            self.assertTrue(target_bin.is_file())
            self.assertTrue(os.access(target_bin, os.X_OK))
            self.assertTrue(alias_bin.is_symlink())
            self.assertEqual(os.readlink(alias_bin), "agy-quota-statusline")
            self.assertTrue(skill_file.is_file())
            self.assertTrue(sidebar_skill_file.is_file())

            backups = list(settings_file.parent.glob("settings.json.bak.*"))
            self.assertGreaterEqual(len(backups), 1)

            cfg = json.loads(settings_file.read_text(encoding="utf-8"))
            self.assertEqual(cfg["colorScheme"], "terminal")
            self.assertEqual(cfg["trustedWorkspaces"], ["/tmp/demo"])
            self.assertEqual(
                cfg["statusLine"],
                {"type": "command", "command": "~/.local/bin/agy-quota-statusline", "enabled": True},
            )

            # 2. --stack 与 --link 模式覆盖验证
            res_stack = self.run_installer(home, ["--stack", "--link"])
            self.assertEqual(res_stack.returncode, 0, msg=res_stack.stderr)
            self.assertTrue(target_bin.is_symlink())
            cfg_stack = json.loads(settings_file.read_text(encoding="utf-8"))
            self.assertTrue(cfg_stack["statusLine"]["stack_with_default"])

            # 3. 卸载后脚本与 aq 软链删除且 statusLine 干净移除，原有配置完好
            res_un = self.run_installer(home, ["--uninstall"])
            self.assertEqual(res_un.returncode, 0, msg=res_un.stderr)
            self.assertFalse(target_bin.exists())
            self.assertFalse(alias_bin.exists())
            self.assertFalse(alias_bin.is_symlink())
            self.assertFalse(skill_file.exists())
            self.assertFalse(sidebar_skill_file.exists())
            cfg_after = json.loads(settings_file.read_text(encoding="utf-8"))
            self.assertNotIn("statusLine", cfg_after)
            self.assertEqual(cfg_after["colorScheme"], "terminal")

    def test_uninstall_does_not_clobber_foreign_statusline(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            settings_file = home / ".gemini" / "antigravity-cli" / "settings.json"
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            foreign = {"type": "command", "command": "~/.local/bin/my-other-bar", "enabled": True}
            settings_file.write_text(json.dumps({"statusLine": foreign}), encoding="utf-8")

            # 同时预置用户自有同名 aq 可执行文件，验证安装不覆盖、卸载不误删
            bin_dir = home / ".local" / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            foreign_aq = bin_dir / "aq"
            foreign_aq.write_text("#!/bin/sh\necho foreign-aq\n", encoding="utf-8")

            res_in = self.run_installer(home)
            self.assertEqual(res_in.returncode, 0, msg=res_in.stderr)
            self.assertFalse(foreign_aq.is_symlink())
            self.assertIn("foreign-aq", foreign_aq.read_text(encoding="utf-8"))

            settings_file.write_text(json.dumps({"statusLine": foreign}), encoding="utf-8")
            res = self.run_installer(home, ["--uninstall"])
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            cfg = json.loads(settings_file.read_text(encoding="utf-8"))
            self.assertEqual(cfg["statusLine"], foreign)
            self.assertTrue(foreign_aq.exists())
            self.assertIn("foreign-aq", foreign_aq.read_text(encoding="utf-8"))


class LedgerCacheBurnAndCliTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._env_backup = {
            k: os.environ.get(k)
            for k in (
                "AGY_STATUSLINE_STATE_DIR",
                "AGY_STATUSLINE_DB_PATH",
                "AGY_STATUSLINE_BURN_ALERT_USD",
                "AGY_STATUSLINE_LANG",
            )
        }
        os.environ["AGY_STATUSLINE_STATE_DIR"] = self._td.name
        os.environ["AGY_STATUSLINE_DB_PATH"] = str(Path(self._td.name) / "usage.db")
        os.environ.pop("AGY_STATUSLINE_BURN_ALERT_USD", None)
        os.environ.pop("AGY_STATUSLINE_LANG", None)

    def tearDown(self):
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def _make_payload(
        self,
        conv_id: str,
        in_tok: int,
        out_tok: int,
        cost_usd: float,
        cache_read: int = 0,
        cache_create: int = 0,
        model_id: str = "gemini-4-neon-high",
        model_name: str = "Gemini 4 Neon (High)",
        cwd: str = "/Users/demo/secret/mobile-android",
        width: int = 145,
    ):
        return {
            "conversation_id": conv_id,
            "agent_state": "working",
            "cycle_mode": "auto",
            "cwd": cwd,
            "model": {"id": model_id, "display_name": model_name},
            "context_window": {
                "used_percentage": 35.0,
                "total_input_tokens": in_tok,
                "total_output_tokens": out_tok,
                "current_usage": {
                    "input_tokens": max(0, in_tok - cache_read - cache_create),
                    "output_tokens": out_tok,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_create,
                },
            },
            "cost": {"total_usd": cost_usd, "estimated": False},
            "terminal_width": width,
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.78, "reset_in_seconds": 9900},
                "gemini-weekly": {"remaining_fraction": 0.92, "reset_in_seconds": 518400},
            },
        }

    def test_cache_hit_ratio_wide_display_and_narrow_degradation(self):
        p = self._make_payload("cache-1", in_tok=100_000, out_tok=2_000, cost_usd=0.42, cache_read=72_000)
        hit, cr, cc = SL.extract_cache_metrics(p["context_window"])
        self.assertAlmostEqual(hit, 72.0, places=1)
        self.assertEqual(cr, 72_000)
        self.assertEqual(cc, 0)

        out_wide = SL.render_statusline(p, now_ts=1000.0, speed_override=(80.0, True), use_quota_state=False)
        self.assertIn("cache 72%", strip_ansi(out_wide))
        self.assertLessEqual(visible_width(out_wide), 145)

        for width in (95, 72, 55, 36):
            p_narrow = {**p, "terminal_width": width}
            out = SL.render_statusline(p_narrow, now_ts=1000.0, speed_override=(80.0, True), use_quota_state=False)
            self.assertNotIn("\n", out)
            self.assertLessEqual(visible_width(out), width)

    def test_burn_spike_absolute_threshold_and_short_window_surge(self):
        p_high = self._make_payload("burn-abs", in_tok=120_000, out_tok=10_000, cost_usd=6.20)
        out_abs = SL.render_statusline(p_high, now_ts=2000.0, speed_override=(50.0, True))
        self.assertIn("[!] ~$6.20", strip_ansi(out_abs))
        self.assertIn(SL.FG_BRIGHT_RED, out_abs)

        p_base = self._make_payload("burn-surge", in_tok=20_000, out_tok=1_000, cost_usd=0.15)
        out1 = SL.render_statusline(p_base, now_ts=3000.0, speed_override=(40.0, True))
        self.assertNotIn("[!]", strip_ansi(out1))

        p_surge = self._make_payload("burn-surge", in_tok=195_000, out_tok=8_000, cost_usd=1.85)
        out2 = SL.render_statusline(p_surge, now_ts=3030.0, speed_override=(95.0, True))
        self.assertIn("[!] ~$1.85", strip_ansi(out2))

    def test_sqlite_ledger_persistence_throttle_rewind_and_privacy(self):
        p1 = self._make_payload("sess-a", in_tok=80_000, out_tok=5_000, cost_usd=0.55, cache_read=50_000)
        SL.render_statusline(p1, now_ts=5000.0, speed_override=(None, False))

        # 1 秒后（小于 3 秒节流窗口）跳过写盘
        p2 = self._make_payload("sess-a", in_tok=90_000, out_tok=6_000, cost_usd=0.62, cache_read=55_000)
        SL.render_statusline(p2, now_ts=5001.0, speed_override=(None, False))
        rows_mid = SL.load_ledger_rows()
        self.assertEqual(len(rows_mid), 1)
        self.assertEqual(rows_mid[0]["total_tokens"], 85_000)

        # 5 秒后更新入库
        p3 = self._make_payload("sess-a", in_tok=120_000, out_tok=10_000, cost_usd=1.10, cache_read=80_000)
        SL.render_statusline(p3, now_ts=5005.0, speed_override=(None, False))
        rows_upd = SL.load_ledger_rows()
        self.assertEqual(rows_upd[0]["total_tokens"], 130_000)
        self.assertAlmostEqual(rows_upd[0]["cost_usd"], 1.10, places=3)
        self.assertEqual(rows_upd[0]["project"], "mobile-android")
        self.assertNotIn("/Users/demo", rows_upd[0]["project"])

        # /rewind 回滚后账本保留真实已烧峰值不缩水
        p_rw = self._make_payload("sess-a", in_tok=40_000, out_tok=2_000, cost_usd=0.30, cache_read=10_000)
        SL.render_statusline(p_rw, now_ts=5015.0, speed_override=(None, False))
        rows_after_rw = SL.load_ledger_rows()
        self.assertEqual(rows_after_rw[0]["total_tokens"], 130_000)
        self.assertAlmostEqual(rows_after_rw[0]["cost_usd"], 1.10, places=3)

    def test_unwritable_db_path_never_breaks_statusline(self):
        blocker = Path(self._td.name) / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        os.environ["AGY_STATUSLINE_DB_PATH"] = str(blocker / "usage.db")
        p = self._make_payload("sess-err", in_tok=50_000, out_tok=3_000, cost_usd=0.40)
        out = SL.render_statusline(p, now_ts=6000.0, speed_override=(None, False))
        self.assertIn("78%", strip_ansi(out))
        self.assertNotIn("\n", out)

    def test_cli_status_and_sessions_subcommands_filters_and_errors(self):
        now = time.time()
        p_cheap = self._make_payload(
            "cli-cheap", in_tok=30_000, out_tok=2_000, cost_usd=0.25, cache_read=24_000,
            model_id="gemini-4-neon-high", model_name="Gemini 4 Neon (High)", cwd="/work/alpha",
        )
        p_exp = self._make_payload(
            "cli-exp", in_tok=300_000, out_tok=40_000, cost_usd=6.40, cache_read=90_000,
            model_id="claude-opus-5-5", model_name="Claude Opus 5.5", cwd="/work/beta",
        )
        SL.render_statusline(p_cheap, now_ts=now - 120, speed_override=(None, False))
        SL.render_statusline(p_exp, now_ts=now - 60, speed_override=(None, False))

        env = os.environ.copy()
        res_cost = subprocess.run(
            [sys.executable, str(SCRIPT), "sessions", "--sort", "cost", "--json"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_cost.returncode, 0, msg=res_cost.stderr)
        data = json.loads(res_cost.stdout)
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["sessions"][0]["conversation_id"], "cli-exp")

        res_mod = subprocess.run(
            [sys.executable, str(SCRIPT), "sessions", "--model", "gemini", "--sort", "cache", "--json"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_mod.returncode, 0)
        self.assertEqual(json.loads(res_mod.stdout)["count"], 1)

        res_st = subprocess.run(
            [sys.executable, str(SCRIPT), "status", "--json"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_st.returncode, 0)
        st = json.loads(res_st.stdout)
        self.assertEqual(st["total_sessions"], 2)
        self.assertEqual(st["burn_alert_sessions"], 1)

        res_demo_en = subprocess.run(
            [sys.executable, str(SCRIPT), "sessions", "--demo", "--sort", "cost"],
            text=True, capture_output=True, env={**env, "AGY_STATUSLINE_LANG": "en"}, timeout=5,
        )
        self.assertEqual(res_demo_en.returncode, 0)
        plain_demo_en = strip_ansi(res_demo_en.stdout)
        self.assertIn("Fix payment retry", plain_demo_en)
        self.assertIn("#demo-p", plain_demo_en)

        res_bad = subprocess.run(
            [sys.executable, str(SCRIPT), "sessions", "--sort", "invalid_key"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_bad.returncode, 2)

    def test_daily_usage_cross_day_delta_and_rewind_safety(self):
        # 构造两天前的本地中午时间戳，与今天中午时间戳，验证同一会话跨天只记正向增量
        day1_ts = time.time() - 86400.0
        day2_ts = time.time()
        day1_str = SL._local_day_str(day1_ts)
        day2_str = SL._local_day_str(day2_ts)
        self.assertNotEqual(day1_str, day2_str)

        p_d1 = self._make_payload("cross-1", in_tok=90_000, out_tok=10_000, cost_usd=0.60, cache_read=40_000)
        SL.render_statusline(p_d1, now_ts=day1_ts, speed_override=(None, False))

        # 第二天同一会话继续消耗到 220k / $1.40 -> 第二天只增量记录 120k / $0.80
        p_d2 = self._make_payload("cross-1", in_tok=200_000, out_tok=20_000, cost_usd=1.40, cache_read=100_000)
        SL.render_statusline(p_d2, now_ts=day2_ts, speed_override=(None, False))

        # 第二天发生 /rewind 计数下降 -> 绝不扣减已记录日增量
        p_rw = self._make_payload("cross-1", in_tok=70_000, out_tok=5_000, cost_usd=0.45, cache_read=20_000)
        SL.render_statusline(p_rw, now_ts=day2_ts + 10.0, speed_override=(None, False))

        drows = {r["day"]: r for r in SL.load_daily_rows()}
        self.assertEqual(drows[day1_str]["total_tokens"], 100_000)
        self.assertAlmostEqual(drows[day1_str]["cost_usd"], 0.60, places=3)
        self.assertEqual(drows[day2_str]["total_tokens"], 120_000)
        self.assertAlmostEqual(drows[day2_str]["cost_usd"], 0.80, places=3)

    def test_legacy_v04_sessions_fallback_when_daily_usage_empty(self):
        import sqlite3

        db_path = Path(os.environ["AGY_STATUSLINE_DB_PATH"])
        conn = sqlite3.connect(db_path)
        try:
            SL._init_ledger_schema(conn)
            now = time.time()
            conn.execute(
                """
                INSERT INTO sessions (
                    conversation_id, agent, project, model_id, model_name, model_family,
                    agent_state, first_seen, last_seen,
                    input_tokens, output_tokens, cache_read_tokens, cache_create_tokens,
                    total_tokens, cost_usd, cost_estimated, ctx_used_pct, burn_alert
                ) VALUES ('legacy-1', 'agy', 'demo', 'claude-opus-5-5', 'Claude Opus 5.5', 'claude',
                          'idle', ?, ?, 80000, 10000, 50000, 5000, 90000, 1.25, 1, 20.0, 0)
                """,
                (now - 300, now),
            )
            conn.commit()
        finally:
            conn.close()

        drows = SL.load_daily_rows()
        self.assertEqual(len(drows), 1)
        self.assertEqual(drows[0]["model_family"], "claude")
        self.assertEqual(drows[0]["total_tokens"], 90_000)

    def test_cli_daily_weekly_monthly_reports_and_validation(self):
        env = os.environ.copy()
        # 1. daily --demo（中英文）与 --json
        res_d_zh = subprocess.run(
            [sys.executable, str(SCRIPT), "daily", "--demo", "--weeks", "8"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_d_zh.returncode, 0, msg=res_d_zh.stderr)
        self.assertIn("每日消耗热力图", strip_ansi(res_d_zh.stdout))

        res_d_en = subprocess.run(
            [sys.executable, str(SCRIPT), "daily", "--demo", "--weeks", "12"],
            text=True, capture_output=True, env={**env, "AGY_STATUSLINE_LANG": "en"}, timeout=5,
        )
        self.assertEqual(res_d_en.returncode, 0, msg=res_d_en.stderr)
        self.assertIn("Daily Token Heatmap", strip_ansi(res_d_en.stdout))

        res_d_json = subprocess.run(
            [sys.executable, str(SCRIPT), "daily", "--demo", "--model", "claude", "--json"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_d_json.returncode, 0)
        self.assertGreater(len(json.loads(res_d_json.stdout)["days"]), 10)

        # 2. weekly / monthly --demo & --json
        res_w = subprocess.run(
            [sys.executable, str(SCRIPT), "weekly", "--demo", "--limit", "6", "--json"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_w.returncode, 0)
        wdata = json.loads(res_w.stdout)
        self.assertEqual(wdata["period"], "weekly")
        self.assertEqual(wdata["count"], 6)

        res_m = subprocess.run(
            [sys.executable, str(SCRIPT), "monthly", "--demo", "--limit", "4"],
            text=True, capture_output=True, env={**env, "AGY_STATUSLINE_LANG": "en"}, timeout=5,
        )
        self.assertEqual(res_m.returncode, 0)
        plain_m = strip_ansi(res_m.stdout)
        self.assertIn("Monthly Usage", plain_m)
        self.assertIn("Model Family Breakdown", plain_m)

        # 3. 非法 --weeks / --limit 参数返回 2
        res_bad_w = subprocess.run(
            [sys.executable, str(SCRIPT), "daily", "--weeks", "99"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_bad_w.returncode, 2)

        res_bad_l = subprocess.run(
            [sys.executable, str(SCRIPT), "weekly", "--limit", "0"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_bad_l.returncode, 2)


class SidebarAndSplitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_state = os.environ.get("AGY_STATUSLINE_STATE_DIR")
        self._prev_db = os.environ.get("AGY_STATUSLINE_DB_PATH")
        self._prev_lang = os.environ.get("AGY_STATUSLINE_LANG")
        self._prev_conv_db = os.environ.get("AGY_CONVERSATIONS_DB_PATH")
        os.environ["AGY_STATUSLINE_STATE_DIR"] = self._tmp.name
        os.environ["AGY_STATUSLINE_DB_PATH"] = str(Path(self._tmp.name) / "usage.db")
        os.environ["AGY_STATUSLINE_LANG"] = "zh"
        os.environ["AGY_CONVERSATIONS_DB_PATH"] = "off"

    def tearDown(self):
        for key, prev in (
            ("AGY_STATUSLINE_STATE_DIR", self._prev_state),
            ("AGY_STATUSLINE_DB_PATH", self._prev_db),
            ("AGY_STATUSLINE_LANG", self._prev_lang),
            ("AGY_CONVERSATIONS_DB_PATH", self._prev_conv_db),
        ):
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        self._tmp.cleanup()

    def test_sidebar_frame_width_bounds_and_cjk_alignment(self):
        snap = SL.demo_sidebar_snapshot(now_ts=1_780_000_000.0)
        for en in (False, True):
            for width in (30, 36, 42, 56, 80):
                frame = SL.render_sidebar_frame(snap, width=width, height=26, en=en, demo=True)
                lines = frame.split("\n")
                self.assertGreaterEqual(len(lines), 10)
                for line in lines:
                    self.assertLessEqual(
                        SL.visible_width(line),
                        width,
                        msg=f"Overflow at width={width}, en={en}: {strip_ansi(line)!r}",
                    )

        # 验证中文 `5h` 与 `周` 进度条列起点严格对齐
        zh_lines = [strip_ansi(l) for l in SL.render_sidebar_frame(snap, width=42, height=26, en=False, demo=True).split("\n")]
        l_5h = next(l for l in zh_lines if l.startswith(" 5h "))
        l_wk = next(l for l in zh_lines if l.startswith(" 周 "))
        self.assertEqual(SL.visible_width(l_5h.split("━")[0]), SL.visible_width(l_wk.split("━")[0]))

    def test_sidebar_snapshot_merges_ledger_and_live_state(self):
        base_ts = 1_780_000_000.0
        # 模拟一次真实状态栏调用以写入 state_file (quota_cache + speed) 与 SQLite 账本
        p1 = {
            "conversation_id": "conv-live-001",
            "agent_state": "working",
            "workspace": {"project_dir": "/Users/demo/my-app"},
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {
                "used_percentage": 35.0,
                "total_input_tokens": 120_000,
                "total_output_tokens": 4_000,
                "cache_read_input_tokens": 80_000,
                "cache_creation_input_tokens": 5_000,
            },
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.74, "reset_in_seconds": 7200},
                "gemini-weekly": {"remaining_fraction": 0.88, "reset_in_seconds": 400000},
            },
        }
        p2 = {
            **p1,
            "context_window": {
                **p1["context_window"],
                "total_output_tokens": 4_400,
            },
        }
        SL.render_statusline(p1, now_ts=base_ts)
        SL.render_statusline(p2, now_ts=base_ts + 4.0)

        snap = SL.load_sidebar_snapshot(now_ts=base_ts + 6.0)
        self.assertEqual(snap["quota"]["family"], "gemini")
        self.assertAlmostEqual(snap["quota"]["5h"]["pct"], 74.0, places=1)
        self.assertAlmostEqual(snap["quota"]["weekly"]["pct"], 88.0, places=1)
        self.assertEqual(snap["today"]["live_count"], 1)
        self.assertEqual(len(snap["sessions"]), 1)
        self.assertTrue(snap["sessions"][0]["is_live"])
        self.assertGreater(snap["sessions"][0]["output_rate"], 50.0)
        self.assertEqual(snap["sessions"][0]["project"], "my-app")

        # 单会话前缀聚焦匹配 & 未命中降级
        snap_focus = SL.load_sidebar_snapshot(now_ts=base_ts + 6.0, session_filter="conv-live")
        self.assertIsNotNone(snap_focus["focused_session"])
        frame_focus = strip_ansi(SL.render_sidebar_frame(snap_focus, width=42, height=26, en=False))
        self.assertIn("当前会话聚焦", frame_focus)
        self.assertIn("my-app", frame_focus)

        snap_miss = SL.load_sidebar_snapshot(now_ts=base_ts + 6.0, session_filter="not-exist-xyz")
        self.assertIsNone(snap_miss["focused_session"])
        frame_miss = strip_ansi(SL.render_sidebar_frame(snap_miss, width=42, height=26, en=True))
        self.assertIn("No session matches", frame_miss)

    def test_sidebar_cli_once_demo_json_and_validation(self):
        env = os.environ.copy()
        res_once = subprocess.run(
            [sys.executable, str(SCRIPT), "sidebar", "--demo", "--once", "--width", "40", "--height", "24"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_once.returncode, 0, msg=res_once.stderr)
        plain = strip_ansi(res_once.stdout)
        self.assertIn("agy sidebar", plain)
        self.assertIn("实时配额", plain)

        res_json = subprocess.run(
            [sys.executable, str(SCRIPT), "sidebar", "--demo", "--json", "--model", "claude"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_json.returncode, 0, msg=res_json.stderr)
        data = json.loads(res_json.stdout)
        self.assertEqual(data["version"], SL.__version__)
        self.assertTrue(all("claude" in (s.get("model_family", "") + s.get("model_name", "").lower()) for s in data["sessions"]))

        for bad_args in (
            ["sidebar", "--interval", "0.1"],
            ["sidebar", "--interval", "abc"],
            ["sidebar", "--limit", "0"],
            ["sidebar", "--width", "10"],
            ["sidebar", "--height", "5"],
            ["sidebar", "--unknown-flag"],
        ):
            r = subprocess.run([sys.executable, str(SCRIPT), *bad_args], text=True, capture_output=True, env=env, timeout=5)
            self.assertEqual(r.returncode, 2, msg=f"Expected exit 2 for {bad_args}, got {r.returncode}")

    def test_split_backend_detection_invocation_and_dry_run(self):
        fake_which = lambda name: f"/usr/bin/{name}"
        self.assertEqual(SL.detect_split_backend({"TMUX_PANE": "%1"}, "darwin", fake_which), "tmux")
        self.assertEqual(SL.detect_split_backend({"ITERM_SESSION_ID": "w0t0p0"}, "darwin", fake_which), "iterm2")
        self.assertEqual(SL.detect_split_backend({"TERM_PROGRAM": "ghostty"}, "darwin", fake_which), "ghostty")
        self.assertEqual(SL.detect_split_backend({"TERM_PROGRAM": "Apple_Terminal"}, "darwin", fake_which), "unsupported")
        self.assertEqual(SL.detect_split_backend({"ITERM_SESSION_ID": "w0t0p0"}, "linux", fake_which), "unsupported")

        cmd = SL.build_sidebar_launch_command("/tmp/my bar/aq", ["--demo", "--interval", "2"], env={"AGY_STATUSLINE_LANG": "en"})
        self.assertIn("AGY_STATUSLINE_LANG=en", cmd)
        self.assertIn("'/tmp/my bar/aq' sidebar --demo --interval 2", cmd)

        tmux_argv = SL.build_split_invocation("tmux", cmd)
        self.assertEqual(tmux_argv[:6], ["tmux", "split-window", "-h", "-p", "33", "-d"])
        iterm_argv = SL.build_split_invocation("iterm2", cmd)
        self.assertEqual(iterm_argv[0], "osascript")
        self.assertIn("com.googlecode.iterm2", iterm_argv[2])
        self.assertIn("-lc", iterm_argv[2])
        self.assertIn("select srcSession", iterm_argv[2])
        ghostty_argv = SL.build_split_invocation("ghostty", cmd)
        self.assertIn("com.mitchellh.ghostty", ghostty_argv[2])
        self.assertIn("focus srcTerm", ghostty_argv[2])

        # CLI --split --dry-run 端到端测试（模拟不支持环境返回 1 并给手动命令）
        env_unsup = os.environ.copy()
        for k in ("TMUX", "TMUX_PANE", "ITERM_SESSION_ID", "TERM_PROGRAM"):
            env_unsup.pop(k, None)
        res_unsup = subprocess.run(
            [sys.executable, str(SCRIPT), "sidebar", "--split", "--dry-run", "--demo"],
            text=True, capture_output=True, env=env_unsup, timeout=5,
        )
        self.assertEqual(res_unsup.returncode, 1)
        self.assertIn("sidebar --demo", res_unsup.stderr)

        # 若本机装有 osascript，模拟 iTerm2 环境 dry-run 返回 0
        if subprocess.run(["which", "osascript"], capture_output=True).returncode == 0 and sys.platform == "darwin":
            env_iterm = {**env_unsup, "ITERM_SESSION_ID": "w0t0p0:demo"}
            res_it = subprocess.run(
                [sys.executable, str(SCRIPT), "sidebar", "--split", "--dry-run", "--demo"],
                text=True, capture_output=True, env=env_iterm, timeout=5,
            )
            self.assertEqual(res_it.returncode, 0, msg=res_it.stderr)
            self.assertIn("[split:iterm2]", res_it.stdout)
            self.assertIn("--demo", res_it.stdout)

    def test_unknown_subcommand_typo_suggestion(self):
        env = os.environ.copy()
        r1 = subprocess.run([sys.executable, str(SCRIPT), "stauts"], text=True, capture_output=True, env=env, timeout=5)
        self.assertEqual(r1.returncode, 2)
        self.assertIn("status", r1.stderr)

        r2 = subprocess.run(
            [sys.executable, str(SCRIPT), "sidbar"],
            text=True, capture_output=True, env={**env, "AGY_STATUSLINE_LANG": "en"}, timeout=5,
        )
        self.assertEqual(r2.returncode, 2)
        self.assertIn("Did you mean: sidebar?", r2.stderr)

        r3 = subprocess.run([sys.executable, str(SCRIPT), "zzzzz999"], text=True, capture_output=True, env=env, timeout=5)
        self.assertEqual(r3.returncode, 2)
        self.assertNotIn("Did you mean", r3.stderr)

    def test_conversation_title_resolution_and_short_id_fallback(self):
        import sqlite3

        # 构造模拟的 agy conversation_summaries.db，验证 title 优先、preview 回退与缺失时回退 project #short_id
        conv_db = Path(self._tmp.name) / "conversation_summaries.db"
        conn = sqlite3.connect(conv_db)
        try:
            conn.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT)"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES ('cid-aaa111', '公众号选题策划', '第一句')"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES ('cid-bbb222', '', '排查抖音发布脚本报错\n第二行')"
            )
            conn.commit()
        finally:
            conn.close()

        os.environ["AGY_CONVERSATIONS_DB_PATH"] = str(conv_db)
        base_ts = 1_780_000_000.0
        for cid, delta in (("cid-aaa111", 0), ("cid-bbb222", 10), ("cid-ccc333", 20)):
            SL.render_statusline(
                {
                    "conversation_id": cid,
                    "workspace": {"project_dir": "/Users/demo/haoshiwei"},
                    "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
                    "context_window": {"used_percentage": 12.0, "total_input_tokens": 20000, "total_output_tokens": 1000},
                },
                now_ts=base_ts + delta,
                speed_override=(None, False),
            )

        rows = {r["conversation_id"]: r for r in SL.load_ledger_rows()}
        self.assertEqual(rows["cid-aaa111"]["title"], "公众号选题策划")
        self.assertEqual(rows["cid-bbb222"]["title"], "排查抖音发布脚本报错 第二行")
        self.assertEqual(rows["cid-ccc333"]["title"], "")

        snap = SL.load_sidebar_snapshot(now_ts=base_ts + 30.0)
        frame = strip_ansi(SL.render_sidebar_frame(snap, width=48, height=28, en=False))
        self.assertIn("公众号选题策划", frame)
        self.assertIn("排查抖音发布脚本报错", frame)
        self.assertIn("haoshiwei #cid-cc", frame)
        self.assertIn("#cid-aa", frame)
        for line in frame.splitlines():
            self.assertLessEqual(SL.visible_width(line), 48, msg=line)

        # 模拟 summaries DB 瞬时损坏或锁定：进程内缓存保活不丢失既有标题
        conv_db.write_bytes(b"corrupted-during-wal-checkpoint")
        cached_titles = SL.load_agy_conversation_titles(["cid-aaa111", "cid-bbb222"])
        self.assertEqual(cached_titles["cid-aaa111"], "公众号选题策划")
        self.assertEqual(cached_titles["cid-bbb222"], "排查抖音发布脚本报错 第二行")

    def test_sidebar_mouse_keyboard_parser_and_hit_map(self):
        # 1. SGR 左键按下触发 click，松开(m)忽略；滚轮与方向键正确解析；不完整序列留存残余缓冲
        events, rem = SL.parse_sidebar_input_events(b"\x1b[<0;12;15M\x1b[<0;12;15m\x1b[<64;5;5M\x1b[B\r3q")
        self.assertEqual(rem, b"")
        self.assertEqual(
            events,
            [("click", 15), ("up", None), ("down", None), ("open_selected", None), ("open_index", 2), ("quit", None)],
        )

        # 拆包缓冲测试
        ev1, rem1 = SL.parse_sidebar_input_events(b"\x1b[<0;10;")
        self.assertEqual(ev1, [])
        self.assertEqual(rem1, b"\x1b[<0;10;")
        ev2, rem2 = SL.parse_sidebar_input_events(rem1 + b"18M")
        self.assertEqual(ev2, [("click", 18)])
        self.assertEqual(rem2, b"")

        # 2. 渲染布局 hit_map 每张卡片两行精确映射到对应索引，选中项高亮 `▸`
        snap = SL.demo_sidebar_snapshot(now_ts=1_780_000_000.0)
        frame, hit_map, shown = SL.render_sidebar_frame_with_layout(
            snap, width=46, height=28, en=False, demo=True, selected_idx=1, notice="✓ 已切换至测试会话"
        )
        self.assertEqual(len(shown), 3)
        self.assertEqual(len(hit_map), 6)  # 3 张卡片 x 2 行
        rows_for_idx1 = sorted(r for r, idx in hit_map.items() if idx == 1)
        self.assertEqual(len(rows_for_idx1), 2)
        self.assertEqual(rows_for_idx1[1] - rows_for_idx1[0], 1)
        plain_lines = [strip_ansi(l) for l in frame.splitlines()]
        self.assertIn("▸", plain_lines[rows_for_idx1[0] - 1])
        self.assertIn("✓ 已切换至测试会话", plain_lines[-1])

    def test_open_session_focus_vs_resume_and_cli_open(self):
        fake_which = lambda name: f"/usr/bin/{name}"
        # 1. 运行中会话（有 live_tty）在 iTerm2 / tmux 走 focus 路径
        ok_f, kind_f, msg_f = SL.open_session_in_terminal(
            "12dd2641-demo",
            title="Live Chat",
            dry_run=True,
            env={"ITERM_SESSION_ID": "w0t0p0"},
            platform="darwin",
            which_fn=fake_which,
            live_tty="/dev/ttys004",
        )
        self.assertTrue(ok_f)
        self.assertEqual(kind_f, "dry_run")
        self.assertIn("[focus:iterm2:/dev/ttys004]", msg_f)

        # 2. 已关闭会话（无 live_tty）走 resume 路径并带 workspace + agy --resume
        ok_r, kind_r, msg_r = SL.open_session_in_terminal(
            "f53eba9b-demo",
            title="Old Chat",
            dry_run=True,
            env={"TMUX_PANE": "%2"},
            platform="darwin",
            which_fn=fake_which,
            live_tty="",
            workspace_dir="/tmp/my proj",
            agy_bin="/opt/bin/agy",
        )
        self.assertTrue(ok_r)
        self.assertIn("[resume:tmux]", msg_r)
        self.assertIn("cd '/tmp/my proj' && /opt/bin/agy --resume f53eba9b-demo", msg_r)

        # 3. resolve_session_by_query 支持 ID 前缀、带 # 前缀与标题关键字
        demo_rows = SL.demo_ledger_rows()
        self.assertEqual(SL.resolve_session_by_query("#demo-compose", demo_rows)["conversation_id"], "demo-compose-nav-02")
        self.assertEqual(SL.resolve_session_by_query("SQLite", demo_rows)["conversation_id"], "demo-statusline-v04")
        self.assertIsNone(SL.resolve_session_by_query("not-found-999", demo_rows))

        # 4. CLI `open` 缺少参数返回 2，未匹配返回 1
        env = os.environ.copy()
        r_empty = subprocess.run([sys.executable, str(SCRIPT), "open"], text=True, capture_output=True, env=env, timeout=5)
        self.assertEqual(r_empty.returncode, 2)
        r_miss = subprocess.run([sys.executable, str(SCRIPT), "open", "no-such-id"], text=True, capture_output=True, env=env, timeout=5)
        self.assertEqual(r_miss.returncode, 1)


class DoctorBudgetAndExportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved_env: dict[str, str | None] = {}
        for k in (
            "AGY_STATUSLINE_STATE_DIR",
            "AGY_STATUSLINE_DB_PATH",
            "AGY_STATUSLINE_LANG",
            "AGY_STATUSLINE_DAILY_BUDGET_USD",
            "AGY_STATUSLINE_WEEKLY_BUDGET_USD",
            "AGY_STATUSLINE_INSTALL_DIR",
            "AGY_SETTINGS_PATH",
            "AGY_STATUSLINE_SKILLS_BASE_DIR",
            "AGY_STATUSLINE_SKILL_DIR",
            "AGY_STATUSLINE_SIDEBAR_SKILL_DIR",
        ):
            self._saved_env[k] = os.environ.get(k)
        os.environ["AGY_STATUSLINE_STATE_DIR"] = self._tmp.name
        os.environ["AGY_STATUSLINE_DB_PATH"] = str(Path(self._tmp.name) / "usage.db")
        os.environ["AGY_STATUSLINE_LANG"] = "zh"
        os.environ.pop("AGY_STATUSLINE_DAILY_BUDGET_USD", None)
        os.environ.pop("AGY_STATUSLINE_WEEKLY_BUDGET_USD", None)

    def tearDown(self):
        for k, prev in self._saved_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
        self._tmp.cleanup()

    def test_doctor_reports_healthy_and_broken_sandbox_environments(self):
        # 1. 在隔离沙箱中先跑安装器，再跑 doctor --json --no-bench，应无 fail
        sandbox = Path(self._tmp.name) / "home"
        sandbox.mkdir()
        env = os.environ.copy()
        env["HOME"] = str(sandbox)
        env["AGY_STATUSLINE_INSTALL_DIR"] = str(sandbox / ".local" / "bin")
        env["AGY_SETTINGS_PATH"] = str(sandbox / ".gemini" / "antigravity-cli" / "settings.json")
        env["AGY_STATUSLINE_SKILLS_BASE_DIR"] = str(sandbox / ".gemini" / "config" / "skills")
        env.pop("AGY_STATUSLINE_SKILL_DIR", None)
        env.pop("AGY_STATUSLINE_SIDEBAR_SKILL_DIR", None)

        res_in = subprocess.run(["bash", str(INSTALLER)], text=True, capture_output=True, env=env, timeout=10)
        self.assertEqual(res_in.returncode, 0, msg=res_in.stderr)

        res_doc = subprocess.run(
            [sys.executable, str(SCRIPT), "doctor", "--json", "--no-bench"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_doc.returncode, 0, msg=res_doc.stderr)
        data = json.loads(res_doc.stdout)
        self.assertEqual(data["summary"]["fail"], 0)
        by_key = {c["key"]: c["status"] for c in data["checks"]}
        self.assertEqual(by_key["settings"], "ok")
        self.assertEqual(by_key["skills"], "ok")

        # 2. 损坏 settings.json 后应返回退出码 1 且标记 settings=fail
        Path(env["AGY_SETTINGS_PATH"]).write_text("{broken json", encoding="utf-8")
        res_bad = subprocess.run(
            [sys.executable, str(SCRIPT), "doctor", "--no-bench"],
            text=True, capture_output=True, env={**env, "AGY_STATUSLINE_LANG": "en"}, timeout=5,
        )
        self.assertEqual(res_bad.returncode, 1)
        self.assertIn("[FAIL]", strip_ansi(res_bad.stdout))

        # 3. 未知参数返回 2
        res_opt = subprocess.run([sys.executable, str(SCRIPT), "doctor", "--bad"], text=True, capture_output=True, env=env, timeout=5)
        self.assertEqual(res_opt.returncode, 2)

    def test_daily_and_weekly_budget_guards_across_status_sidebar_and_statusline(self):
        env = {
            **os.environ,
            "AGY_STATUSLINE_DAILY_BUDGET_USD": "8",
            "AGY_STATUSLINE_WEEKLY_BUDGET_USD": "20",
        }
        # 1. status --demo 展示预算进度条与超支标记，--json 带 budget 结构
        res_st = subprocess.run([sys.executable, str(SCRIPT), "status", "--demo"], text=True, capture_output=True, env=env, timeout=5)
        self.assertEqual(res_st.returncode, 0)
        plain_st = strip_ansi(res_st.stdout)
        self.assertIn("预算守护", plain_st)
        self.assertIn("已超支", plain_st)

        res_st_json = subprocess.run([sys.executable, str(SCRIPT), "status", "--demo", "--json"], text=True, capture_output=True, env=env, timeout=5)
        self.assertEqual(res_st_json.returncode, 0)
        bdata = json.loads(res_st_json.stdout)["budget"]
        self.assertTrue(bdata["configured"])
        self.assertTrue(bdata["daily"]["exceeded"])
        self.assertFalse(bdata["weekly"]["exceeded"])

        # 2. sidebar --demo --once 窄屏不溢出且包含预算行
        res_sb = subprocess.run(
            [sys.executable, str(SCRIPT), "sidebar", "--demo", "--once", "--width", "38", "--height", "26"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_sb.returncode, 0)
        sb_lines = res_sb.stdout.splitlines()
        for line in sb_lines:
            self.assertLessEqual(SL.visible_width(line), 38, msg=strip_ansi(line))
        self.assertIn("日限", strip_ansi(res_sb.stdout))

        # 3. 单行状态栏：单会话仅 $1.20（低于 $5 烧钱阈值），但设置日预算 $1.00 时触发 [!] 预警
        os.environ["AGY_STATUSLINE_DAILY_BUDGET_USD"] = "1.0"
        payload = {
            "conversation_id": "conv-budget-test",
            "terminal_width": 140,
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "cost": {"total_usd": 1.20},
            "context_window": {"used_percentage": 15.0, "total_input_tokens": 20000, "total_output_tokens": 1000},
            "quota": {"gemini-5h": {"remaining_fraction": 0.9, "reset_in_seconds": 9000}},
        }
        line_alert = strip_ansi(SL.render_statusline(payload, now_ts=1_780_000_000.0, speed_override=(None, False)))
        self.assertIn("[!]", line_alert)

    def test_export_csv_json_file_write_and_validation(self):
        import csv
        import io

        env = os.environ.copy()
        # 1. CSV 导出 sessions 到 stdout
        res_csv = subprocess.run(
            [sys.executable, str(SCRIPT), "export", "--demo", "--table", "sessions", "--format", "csv"],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_csv.returncode, 0, msg=res_csv.stderr)
        rows = list(csv.DictReader(io.StringIO(res_csv.stdout)))
        self.assertGreaterEqual(len(rows), 3)
        self.assertIn("conversation_id", rows[0])
        self.assertIn("cost_usd", rows[0])

        # 2. JSON 导出 daily + --days + --model 到指定文件（原子写入）
        out_file = Path(self._tmp.name) / "exports" / "daily.json"
        res_file = subprocess.run(
            [
                sys.executable, str(SCRIPT), "export", "--demo",
                "--table", "daily", "--format", "json", "--days", "14", "--model", "claude",
                "-o", str(out_file),
            ],
            text=True, capture_output=True, env=env, timeout=5,
        )
        self.assertEqual(res_file.returncode, 0, msg=res_file.stderr)
        self.assertTrue(out_file.is_file())
        exported = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(exported["table"], "daily")
        self.assertGreater(exported["count"], 0)
        self.assertTrue(all(item["model_family"] == "claude" for item in exported["items"]))

        # 3. 非法参数均返回 2
        for bad in (
            ["export", "--format", "xml"],
            ["export", "--table", "unknown"],
            ["export", "--days", "0"],
            ["export", "--days", "abc"],
            ["export", "--bad-flag"],
        ):
            r = subprocess.run([sys.executable, str(SCRIPT), *bad], text=True, capture_output=True, env=env, timeout=5)
            self.assertEqual(r.returncode, 2, msg=f"Expected 2 for {bad}, got {r.returncode}")


if __name__ == "__main__":
    unittest.main()
