#!/usr/bin/env python3
"""Hermetic verdict tests for doctor's bridge-status parser."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccc_doctor import USAGE_BUDGET_TOKENS_DEFAULT, Doctor  # noqa: E402


class TelegramRetiredNodeTest(unittest.TestCase):
    """#2342: an operator frontend list without `telegram` retires the probe."""

    DEAD = "🔴 Bot status: unavailable\n   Process: dead (no PID file)\n   Claude: unavailable (process not running)\n"
    ALIVE = "🟢 Bot status: available\n   Process: alive (PID: 4242)\n   Telegram: healthy\n   Claude: healthy\n"

    def _doctor(self, tmp: Path, start_output: str | None) -> Doctor:
        repo = tmp / "repo"
        (repo / "bridge").mkdir(parents=True)
        if start_output is not None:
            start = repo / "bridge/start.sh"
            start.write_text("#!/usr/bin/env bash\ncat <<'OUT'\n" + start_output + "OUT\n")
            start.chmod(0o755)
        claude = tmp / ".claude"
        claude.mkdir()
        doctor = Doctor(repo, claude, "settings")
        doctor.running_bridge_home = lambda: str(tmp)  # type: ignore[method-assign]
        return doctor

    def _row(self, doctor: Doctor):
        rows = [row for row in doctor.rows if row.item == "bridge status"]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_frontend_list_parsing(self) -> None:
        with TemporaryDirectory() as raw, patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("CCC_FRONTENDS", None)
            doctor = self._doctor(Path(raw), None)
            self.assertIsNone(doctor.frontends())
            self.assertFalse(doctor.telegram_retired())
            (doctor.claude_dir / "frontends").write_text("# retired 2026-10-16\nmatrix   # main\n\n")
            self.assertEqual(doctor.frontends(), {"matrix"})
            self.assertTrue(doctor.telegram_retired())
            (doctor.claude_dir / "frontends").write_text("matrix\ntelegram\n")
            self.assertFalse(doctor.telegram_retired())
            with patch.dict("os.environ", {"CCC_FRONTENDS": "matrix"}):
                self.assertTrue(doctor.telegram_retired())
            with patch.dict("os.environ", {"CCC_FRONTENDS": "matrix, telegram"}):
                self.assertFalse(doctor.telegram_retired())

    def test_retired_and_stopped_is_normal(self) -> None:
        with TemporaryDirectory() as raw, patch.dict("os.environ", {"CCC_FRONTENDS": "matrix"}):
            doctor = self._doctor(Path(raw), self.DEAD)
            doctor.check_bridge_status()
            row = self._row(doctor)
            self.assertEqual((row.klass, row.status), ("정상", "telegram retired (frontend list)"))
            # provider detection is unchanged by the retired branch
            self.assertEqual(doctor.provider, "claude")

    def test_retired_but_running_is_drift_warning(self) -> None:
        with TemporaryDirectory() as raw, patch.dict("os.environ", {"CCC_FRONTENDS": "matrix"}):
            doctor = self._doctor(Path(raw), self.ALIVE)
            doctor.check_bridge_status()
            row = self._row(doctor)
            self.assertEqual((row.klass, row.status), ("경고", "telegram retired but running"))

    def test_retired_without_start_sh_is_normal(self) -> None:
        with TemporaryDirectory() as raw, patch.dict("os.environ", {"CCC_FRONTENDS": "matrix"}):
            doctor = self._doctor(Path(raw), None)
            doctor.check_bridge_status()
            self.assertEqual(self._row(doctor).klass, "정상")

    def test_no_frontend_list_keeps_legacy_warning(self) -> None:
        with TemporaryDirectory() as raw, patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("CCC_FRONTENDS", None)
            doctor = self._doctor(Path(raw), self.DEAD)
            doctor.check_bridge_status()
            row = self._row(doctor)
            self.assertEqual((row.klass, row.status), ("경고", "unavailable"))


class BridgeStatusVerdictTest(unittest.TestCase):
    def test_available_is_normal(self) -> None:
        klass, status = Doctor.bridge_status_verdict(
            0, "🟢 Bot status: available\n   Telegram: healthy\n"
        )
        self.assertEqual((klass, status), ("정상", "available"))

    def test_degraded_is_not_normal_readable(self) -> None:
        klass, status = Doctor.bridge_status_verdict(
            0, "🟡 Bot status: degraded\n   Telegram: degraded (health stale)\n"
        )
        self.assertEqual((klass, status), ("경고", "degraded"))

    def test_unavailable_is_not_normal_readable(self) -> None:
        klass, status = Doctor.bridge_status_verdict(
            0, "🔴 Bot status: unavailable\n   Process: dead\n"
        )
        self.assertEqual((klass, status), ("경고", "unavailable"))

    def test_nonzero_or_unrecognized_output_is_warning(self) -> None:
        self.assertEqual(Doctor.bridge_status_verdict(3, "some output")[0], "경고")
        self.assertEqual(Doctor.bridge_status_verdict(0, "some output")[0], "경고")

    def test_provider_parser_identifies_one_live_piri_lane(self) -> None:
        output = "🟢 Bot status: available\n   Telegram: healthy\n   Piri: healthy\n"
        self.assertEqual(Doctor.bridge_status_provider(output), ("piri", "healthy"))

    def test_provider_parser_rejects_ambiguous_or_missing_labels(self) -> None:
        self.assertIsNone(Doctor.bridge_status_provider("Bot status: available"))
        self.assertIsNone(
            Doctor.bridge_status_provider("Codex: healthy\nPiri: healthy\n")
        )

    def test_healthy_live_piri_status_is_ready(self) -> None:
        doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
        doctor.provider = "piri"
        doctor._bridge_provider_state = ("piri", "healthy")

        doctor.check_provider_readiness()

        self.assertEqual(doctor.readiness, "ready")
        self.assertEqual(doctor.rows[-1].item, "Piri runtime")
        self.assertEqual(doctor.rows[-1].klass, "정상")

    def test_danso_status_and_readiness_require_matching_live_bridge(self) -> None:
        self.assertEqual(Doctor.bridge_status_provider("Danso: healthy\n"), ("danso", "healthy"))
        doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
        doctor.provider = "danso"
        for state, expected in ((("piri", "healthy"), "failed"), (("danso", "healthy"), "ready")):
            doctor._bridge_provider_state = state
            doctor.check_provider_readiness()
            self.assertEqual(doctor.readiness, expected)
            self.assertEqual(doctor.rows[-1].item, "Danso runtime")

    def test_distill_auto_follows_live_piri_runtime(self) -> None:
        doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
        doctor.provider = "piri"
        doctor._bridge_provider_state = ("piri", "healthy")
        with patch.dict("os.environ", {"CCC_MEMORY_DISTILL_PROVIDER": "auto", "CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED": "1"}), patch(
            "ccc_doctor.shutil.which", return_value="/bin/true"
        ):
            doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "ready")
        self.assertIn("effective=piri", doctor.rows[-1].status)

    def test_piri_distill_path_falls_back_to_matching_bridge_unit(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp) / "ccc-node"
            root.mkdir()
            executable = Path(temp) / "ccc-piri"
            executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            executable.chmod(0o700)
            unit = Path(temp) / "ccc-telegram-bridge.service"
            unit.write_text(
                "[Service]\n"
                f'Environment="CCC_PIRI_CLI_PATH={executable}"\n'
                f"ExecStart=/bin/bash {root}/bridge/start.sh --path {temp}\n",
                encoding="utf-8",
            )
            stale_unit = Path(temp) / "stale-bridge.service"
            stale_unit.write_text(
                "[Service]\n"
                "Environment=CCC_PIRI_CLI_PATH=/missing/stale/ccc-piri\n"
                f"ExecStart=/bin/bash {temp}/stale/bridge/start.sh --path {temp}\n",
                encoding="utf-8",
            )
            doctor = Doctor(root, Path(temp) / ".claude", "settings")
            doctor.provider = "piri"
            doctor._bridge_provider_state = ("piri", "healthy")
            with patch.dict(
                "os.environ", {"CCC_MEMORY_DISTILL_PROVIDER": "auto", "CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED": "1"}, clear=True
            ), patch.object(
                doctor, "bridge_systemd_units", return_value=[stale_unit, unit]
            ), patch.object(
                doctor, "running_bridge_root", return_value=str(root)
            ):
                doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "ready")
        self.assertIn("executable=available", doctor.rows[-1].status)
        self.assertNotIn(str(executable), doctor.rows[-1].status)

    def test_codex_distill_check_does_not_read_bridge_unit_environment(self) -> None:
        doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
        doctor.provider = "codex"
        doctor._bridge_provider_state = ("codex", "healthy")
        with patch.dict(
            "os.environ", {"CCC_MEMORY_DISTILL_PROVIDER": "auto", "CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED": "1"}, clear=True
        ), patch(
            "ccc_doctor.shutil.which", return_value=None
        ), patch.object(
            doctor,
            "bridge_unit_environment_value",
            # The budget lookup may consult the unit (#1318), but the CLI
            # path must never: the Codex readiness check runs live probes
            # and its service wrapper is not a probe-safe binary.
            side_effect=lambda key: (
                AssertionError("Codex path must not come from the bridge unit")
                if key == "CCC_PIRI_CLI_PATH"
                else None
            ),
        ):
            doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "failed")
        self.assertIn("effective=codex", doctor.rows[-1].status)

    def test_cross_runtime_override_requires_separate_live_auth_proof(self) -> None:
        doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
        doctor.provider = "claude"
        doctor._bridge_provider_state = ("claude", "healthy")
        with patch.dict(
            "os.environ", {"CCC_MEMORY_DISTILL_PROVIDER": "piri", "CCC_MEMORY_DISTILL_ALLOW_UNBOUNDED": "1"}
        ), patch("ccc_doctor.shutil.which", return_value="/bin/true"):
            doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "static-ready")
        self.assertIn("live auth unproven", doctor.rows[-1].status)

    def test_budget_falls_back_to_matching_bridge_unit_dropin(self) -> None:
        """Clean-shell sweeps read the drop-in budget, not just os.environ (#1318)."""

        with TemporaryDirectory() as temp:
            root = Path(temp) / "ccc-node"
            root.mkdir()
            executable = Path(temp) / "ccc-piri"
            executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            executable.chmod(0o700)
            unit = Path(temp) / "ccc-telegram-bridge.service"
            unit.write_text(
                "[Service]\n"
                f"ExecStart=/bin/bash {root}/bridge/start.sh --path {temp}\n",
                encoding="utf-8",
            )
            dropin_dir = unit.parent / f"{unit.name}.d"
            dropin_dir.mkdir()
            dropin = dropin_dir / "memory-budget.conf"
            dropin.write_text(
                "[Service]\n"
                "Environment=CCC_USAGE_BUDGET_TOKENS_PIRI=4000000\n",
                encoding="utf-8",
            )
            stale_unit = Path(temp) / "stale-bridge.service"
            stale_unit.write_text(
                "[Service]\n"
                "Environment=CCC_USAGE_BUDGET_TOKENS_PIRI=1\n"
                f"ExecStart=/bin/bash {temp}/stale/bridge/start.sh --path {temp}\n",
                encoding="utf-8",
            )
            doctor = Doctor(root, Path(temp) / ".claude", "settings")
            doctor.provider = "piri"
            doctor._bridge_provider_state = ("piri", "healthy")
            with patch.dict(
                "os.environ",
                {"CCC_MEMORY_DISTILL_PROVIDER": "auto"},
                clear=True,
            ), patch.object(
                doctor,
                "bridge_systemd_units",
                return_value=[stale_unit, unit],
            ), patch.object(
                doctor, "running_bridge_root", return_value=str(root)
            ), patch(
                "ccc_doctor.shutil.which", return_value=str(executable)
            ):
                doctor.check_distill_readiness()

        # The drop-in budget resolves: fail-closed must NOT fire. The stale
        # twin unit's budget=1 is ignored (ExecStart root mismatch).
        self.assertEqual(doctor.distill_readiness, "ready")
        self.assertNotIn("fail-closed", doctor.rows[-1].status)

    def test_budget_fallback_keeps_fail_closed_without_any_unit(self) -> None:
        """No unit, explicit zero budget: the fail-closed warning stays hermetic (#1318)."""

        doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
        doctor.provider = "codex"
        doctor._bridge_provider_state = ("codex", "healthy")
        with patch.dict(
            "os.environ",
            {"CCC_MEMORY_DISTILL_PROVIDER": "auto", "CCC_USAGE_BUDGET_TOKENS_CODEX": "0"},
            clear=True,
        ), patch.object(doctor, "bridge_systemd_units", return_value=[]):
            doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "blocked")
        self.assertIn("fail-closed", doctor.rows[-1].status)

    def test_piri_unset_budget_is_fleet_policy_not_fail_closed(self) -> None:
        """Piri's fleet default is 0 (2026-09-18): metered but uncapped — not blocked, no 경고."""

        with TemporaryDirectory() as temp:
            # Hermetic executable stub, exactly like the drop-in test above.
            executable = Path(temp) / "piri"
            executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            executable.chmod(0o700)
            doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
            doctor.provider = "piri"
            doctor._bridge_provider_state = ("piri", "healthy")
            with patch.dict(
                "os.environ",
                {"CCC_MEMORY_DISTILL_PROVIDER": "auto"},
                clear=True,
            ), patch.object(
                doctor, "bridge_systemd_units", return_value=[]
            ), patch(
                "ccc_doctor.shutil.which", return_value=str(executable)
            ):
                doctor.check_distill_readiness()

        self.assertNotEqual(doctor.distill_readiness, "blocked")
        self.assertNotIn("fail-closed", doctor.rows[-1].status)

    def test_piri_explicit_zero_budget_still_warns(self) -> None:
        """An operator-set CCC_USAGE_BUDGET_TOKENS_PIRI=0 keeps the fail-close nudge."""

        doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
        doctor.provider = "piri"
        doctor._bridge_provider_state = ("piri", "healthy")
        with patch.dict(
            "os.environ",
            {"CCC_MEMORY_DISTILL_PROVIDER": "auto", "CCC_USAGE_BUDGET_TOKENS_PIRI": "0"},
            clear=True,
        ), patch.object(doctor, "bridge_systemd_units", return_value=[]):
            doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "blocked")
        self.assertIn("fail-closed", doctor.rows[-1].status)

    def test_piri_launcher_fallback_when_no_unit_exposes_the_path(self) -> None:
        """Termux: no unit, no env — the harness launcher hooks/ccc-piri counts as the executable."""

        with TemporaryDirectory() as temp:
            claude_dir = Path(temp) / ".claude"
            (claude_dir / "hooks").mkdir(parents=True)
            launcher = claude_dir / "hooks" / "ccc-piri"
            launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            launcher.chmod(0o700)
            doctor = Doctor(Path.cwd(), claude_dir, "settings")
            doctor.provider = "piri"
            doctor._bridge_provider_state = ("piri", "healthy")
            with patch.dict(
                "os.environ",
                {"CCC_MEMORY_DISTILL_PROVIDER": "auto"},
                clear=True,
            ), patch.object(doctor, "bridge_systemd_units", return_value=[]), patch(
                "ccc_doctor.shutil.which", return_value=None
            ):
                doctor.check_distill_readiness()

        self.assertNotEqual(doctor.distill_readiness, "failed")
        self.assertNotIn("executable=missing", doctor.rows[-1].status)

    def test_piri_without_launcher_or_unit_is_still_missing(self) -> None:
        """The fallback only helps when the launcher file really exists."""

        with TemporaryDirectory() as temp:
            claude_dir = Path(temp) / ".claude"
            (claude_dir / "hooks").mkdir(parents=True)
            doctor = Doctor(Path.cwd(), claude_dir, "settings")
            doctor.provider = "piri"
            doctor._bridge_provider_state = ("piri", "healthy")
            with patch.dict(
                "os.environ",
                {"CCC_MEMORY_DISTILL_PROVIDER": "auto"},
                clear=True,
            ), patch.object(doctor, "bridge_systemd_units", return_value=[]), patch(
                "ccc_doctor.shutil.which", return_value=None
            ):
                doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "failed")
        self.assertIn("executable=missing", doctor.rows[-1].status)

    def test_unset_budget_uses_the_fleet_default_and_is_ready(self) -> None:
        """No env, no unit: doctor judges the same 2M default the bridge runs with."""

        with TemporaryDirectory() as temp:
            # Hermetic against the host: CI runners have no provider CLI, so the
            # executable probe is stubbed exactly like the drop-in test above.
            executable = Path(temp) / "codex"
            executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            executable.chmod(0o700)
            doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
            doctor.provider = "codex"
            doctor._bridge_provider_state = ("codex", "healthy")
            with patch.dict(
                "os.environ",
                {"CCC_MEMORY_DISTILL_PROVIDER": "auto"},
                clear=True,
            ), patch.object(doctor, "bridge_systemd_units", return_value=[]), patch(
                "ccc_doctor.shutil.which", return_value=str(executable)
            ):
                doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "ready")
        self.assertNotIn("fail-closed", doctor.rows[-1].status)
        self.assertGreater(USAGE_BUDGET_TOKENS_DEFAULT, 0)

    def test_distill_without_finite_budget_is_safely_blocked(self) -> None:
        doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
        doctor.provider = "codex"
        doctor._bridge_provider_state = ("codex", "healthy")
        with patch.dict(
            "os.environ",
            # The fleet default is finite now; "without finite budget" must be
            # spelled out as an explicit 0.
            {"CCC_MEMORY_DISTILL_PROVIDER": "auto", "CCC_USAGE_BUDGET_TOKENS_CODEX": "0"},
            clear=True,
        ), patch.object(
            # Hermetic against the host: a node whose own unit drop-in sets
            # this budget must not flip the expectation (#1318 follow-up).
            doctor,
            "bridge_unit_environment_value",
            return_value=None,
        ):
            doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "blocked")
        self.assertIn("fail-closed", doctor.rows[-1].status)

    def test_global_distill_marker_wins_before_provider_probe(self) -> None:
        with TemporaryDirectory() as temp:
            claude_dir = Path(temp) / ".claude"
            state = claude_dir / "state"
            state.mkdir(parents=True)
            (state / "distill.disabled").touch()
            doctor = Doctor(Path.cwd(), claude_dir, "settings")
            doctor.provider = "piri"
            with patch.dict("os.environ", {}, clear=True):
                doctor.check_distill_readiness()

        self.assertEqual(doctor.distill_readiness, "disabled")
        self.assertIn("global off-switch active", doctor.rows[-1].status)


class HandeBridgeStatusTest(unittest.TestCase):
    """#2380: the ccc-hande-bridge unit gets its own `hande bridge status` row."""

    ITEM = "hande bridge status"
    ALIVE = "📡 Channel: hande (health: /home/u/.ccc-hande/health.json)\n🟢 Bot status: available\n   Hande: healthy\n"
    DEAD = "🔴 Bot status: unavailable\n   Process: dead (no Hande frontend for this --path)\n"
    MULTI = "🟡 Bot status: degraded\n   Process: alive (multiple Hande frontends: 11 12)\n"

    def _doctor(self, tmp: Path, start_output: str, procs, unknown=()) -> Doctor:
        repo = tmp / "repo"
        (repo / "bridge").mkdir(parents=True)
        start = repo / "bridge/start.sh"
        # Records its argv so the probed --path can be asserted.
        start.write_text(f'#!/usr/bin/env bash\necho "$*" > "{tmp}/argv"\ncat <<\'OUT\'\n{start_output}OUT\n')
        start.chmod(0o755)
        (tmp / ".claude").mkdir()
        doctor = Doctor(repo, tmp / ".claude", "settings")
        doctor.hande_bridge_processes = lambda: (list(procs), list(unknown))  # type: ignore[method-assign]
        return doctor

    def _rows(self, doctor: Doctor):
        return [row for row in doctor.rows if row.item == self.ITEM]

    def _run(self, frontends: str, start_output: str, procs, unknown=()):
        with TemporaryDirectory() as raw, patch.dict("os.environ", {"CCC_FRONTENDS": frontends}):
            tmp = Path(raw)
            doctor = self._doctor(tmp, start_output, procs, unknown)
            doctor.check_hande_bridge_status()
            argv = (tmp / "argv").read_text().split() if (tmp / "argv").exists() else None
            return self._rows(doctor), argv

    def test_alive_is_normal_and_probes_the_hande_process_home(self) -> None:
        rows, argv = self._run("hande", self.ALIVE, [("4242", "/home/u")])
        self.assertEqual([(r.klass, r.status, r.action) for r in rows], [("정상", "available", "none")])
        self.assertEqual(argv, ["--path", "/home/u", "--channel", "hande", "--status"])

    def _danso_readiness(self, frontends: str, hande_output: str, telegram_state: tuple[str, str]):
        """Doctor rows after the Telegram probe left ``telegram_state`` behind."""
        with TemporaryDirectory() as raw, patch.dict("os.environ", {"CCC_FRONTENDS": frontends}):
            doctor = self._doctor(Path(raw), hande_output, [("4242", "/home/u")])
            doctor._bridge_provider_state = telegram_state
            doctor.provider = telegram_state[0]
            doctor.check_hande_bridge_status()
            if doctor.provider == "danso":
                doctor.check_danso_readiness()
            return doctor.provider, doctor.readiness

    def test_retired_telegram_takes_the_provider_state_from_hande(self) -> None:
        live = self.ALIVE + "   Danso: healthy\n"
        self.assertEqual(self._danso_readiness("hande", live, ("danso", "unavailable")), ("danso", "ready"))
        # A stale provider in the old Telegram .env no longer hides the danso check.
        self.assertEqual(self._danso_readiness("hande", live, ("claude", "unavailable")), ("danso", "ready"))

    def test_retired_telegram_keeps_failing_without_a_healthy_hande_provider(self) -> None:
        for output in (self.DEAD, self.ALIVE, self.ALIVE + "   Danso: degraded\n"):
            with self.subTest(output=output):
                self.assertEqual(
                    self._danso_readiness("hande", output, ("danso", "unavailable")), ("danso", "failed"))

    def test_live_telegram_provider_state_is_not_replaced_by_hande(self) -> None:
        live = self.ALIVE + "   Claude: healthy\n"
        self.assertEqual(self._danso_readiness("telegram hande", live, ("danso", "healthy")), ("danso", "ready"))

    def test_dead_unit_warns_unavailable_from_doctor_home(self) -> None:
        with patch.dict("os.environ", {"HOME": "/home/doctor"}):
            rows, argv = self._run("matrix hande", self.DEAD, [])
        self.assertEqual([(r.klass, r.status) for r in rows], [("경고", "unavailable")])
        self.assertIn("ccc-hande-bridge", rows[0].action)
        self.assertEqual(argv[:2], ["--path", "/home/doctor"])

    def test_degraded_status_output_warns(self) -> None:
        rows, _ = self._run("hande", self.MULTI, [("11", "/home/u")])
        self.assertEqual([(r.klass, r.status) for r in rows], [("경고", "degraded")])

    def test_multiple_hande_processes_warn_without_probe(self) -> None:
        rows, argv = self._run("hande", self.ALIVE, [("11", "/home/a"), ("12", "/root")])
        self.assertEqual([(r.klass, r.status) for r in rows], [("경고", "degraded (multiple hande bridge processes: 11 12)")])
        self.assertIsNone(argv)

    def test_running_but_not_listed_is_drift(self) -> None:
        rows, argv = self._run("matrix", self.ALIVE, [("4242", "/home/u")])
        self.assertEqual([(r.klass, r.status) for r in rows], [("경고", "running but hande not in frontend list (PID: 4242)")])
        self.assertIsNone(argv)

    def test_not_configured_and_not_running_adds_no_row(self) -> None:
        rows, argv = self._run("telegram", self.DEAD, [], unknown=["99"])
        self.assertEqual(rows, [])
        self.assertIsNone(argv)

    def test_unreadable_environment_is_unknown_not_crash(self) -> None:
        rows, argv = self._run("hande", self.ALIVE, [], unknown=["77"])
        self.assertEqual([(r.klass, r.status) for r in rows], [("경고", "unknown (environment unreadable for PID: 77)")])
        self.assertIn("root", rows[0].action)
        self.assertIsNone(argv)

    def test_process_discovery_reads_channel_and_home_from_each_process(self) -> None:
        ps = (
            "  10 /opt/ccc-node/bridge/venv/bin/python -m telegram_bot --path /root\n"
            "  20 /opt/ccc-node/bridge/venv/bin/python -m telegram_bot --path /home/u\n"
            "  30 /opt/ccc-node/bridge/venv/bin/python -m telegram_bot --path /home/v\n"
            "  40 /opt/ccc-node/bridge/venv/bin/python -m telegram_bot --path /home/w\n"
            "  50 /usr/bin/claude --print\n"
        )
        environs = {"10": b"HOME=/root\0", "20": b"HOME=/home/u\0CCC_CHANNEL=hande\0BOT_DATA_DIR=/home/u/.ccc-hande\0"}

        def fake_environ(pid: str) -> bytes:
            if pid == "30":
                raise PermissionError(13, "Permission denied")
            if pid == "40":
                raise FileNotFoundError(2, "gone")
            return environs[pid]

        doctor = Doctor(Path.cwd(), Path.cwd() / ".claude", "settings")
        doctor._proc_environ = fake_environ  # type: ignore[method-assign]
        completed = subprocess.CompletedProcess(["ps"], 0, stdout=ps, stderr="")
        with patch("ccc_doctor.subprocess.run", return_value=completed):
            self.assertEqual(doctor.hande_bridge_processes(), ([("20", "/home/u")], ["30"]))
        with patch("ccc_doctor.subprocess.run", side_effect=OSError("no ps")):
            self.assertEqual(doctor.hande_bridge_processes(), ([], []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
