"""agy-quota-statusline 核心渲染与一键安装脚本端到端测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
import unicodedata

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "agy-quota-statusline.py"
INSTALLER = ROOT / "install.sh"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def visible_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in strip_ansi(text))


class StatuslineRenderTests(unittest.TestCase):
    def run_script(self, payload: str, args: list[str] | None = None, env_extra: dict[str, str] | None = None):
        env = os.environ.copy()
        env.pop("AGY_STATUSLINE_LANG", None)
        env.pop("AGY_STATUSLINE_DUMP", None)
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

    def test_cli_flags_demo_and_version(self):
        ver = self.run_script("", args=["--version"])
        self.assertTrue(ver.startswith("agy-quota-statusline "))
        demo = strip_ansi(self.run_script("", args=["--demo"]))
        self.assertNotIn("\n", demo)
        self.assertIn("5h", demo)
        self.assertIn("周", demo)


class InstallerEndToEndTests(unittest.TestCase):
    def run_installer(self, home: Path, extra_args: list[str] | None = None):
        env = os.environ.copy()
        env["HOME"] = str(home)
        env.pop("AGY_SETTINGS_PATH", None)
        env.pop("AGY_STATUSLINE_INSTALL_DIR", None)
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

            # 1. 本地安装并验证保留原有字段与自动备份
            res = self.run_installer(home)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            target_bin = home / ".local" / "bin" / "agy-quota-statusline"
            self.assertTrue(target_bin.is_file())
            self.assertTrue(os.access(target_bin, os.X_OK))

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

            # 3. 卸载后脚本删除且 statusLine 干净移除，原有配置完好
            res_un = self.run_installer(home, ["--uninstall"])
            self.assertEqual(res_un.returncode, 0, msg=res_un.stderr)
            self.assertFalse(target_bin.exists())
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

            res = self.run_installer(home, ["--uninstall"])
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            cfg = json.loads(settings_file.read_text(encoding="utf-8"))
            self.assertEqual(cfg["statusLine"], foreign)


if __name__ == "__main__":
    unittest.main()
