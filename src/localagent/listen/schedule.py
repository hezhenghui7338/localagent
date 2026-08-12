"""OS-level KeepAlive schedule for `la listen daemon run`."""

from __future__ import annotations

import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from localagent import config
from localagent.i18n import t
from localagent.listen.profile import load_profile, save_profile

LAUNCH_LABEL = "dev.localagent.listen-daemon"
CRON_MARKER = "# localagent-listen-daemon"
SCHTASKS_NAME = "LocalAgentListenDaemon"


@dataclass
class ScheduleStatus:
    enabled: bool
    backend: str
    detail: str


def _resolve_la_bin() -> str:
    which = shutil.which("la") or shutil.which("LA")
    if which:
        return which
    import sys

    return f"{sys.executable} -m localagent.cli"


def _launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def _plist_path() -> Path:
    return _launch_agents_dir() / f"{LAUNCH_LABEL}.plist"


def _plist_body(*, la_bin: str) -> str:
    parts = la_bin.split()
    if len(parts) == 1:
        args_xml = (
            f"        <string>{parts[0]}</string>\n"
            "        <string>listen</string>\n"
            "        <string>daemon</string>\n"
            "        <string>run</string>\n"
        )
    else:
        arg_lines = "\n".join(f"        <string>{p}</string>" for p in parts)
        args_xml = (
            f"{arg_lines}\n"
            "        <string>listen</string>\n"
            "        <string>daemon</string>\n"
            "        <string>run</string>\n"
        )
    log = config.LISTEN_DAEMON_LOG_FILE
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCH_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
{args_xml}    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>10</integer>
    <key>StandardOutPath</key>
    <string>{log}</string>
    <key>StandardErrorPath</key>
    <string>{log}</string>
</dict>
</plist>
"""


def schedule_status() -> ScheduleStatus:
    profile = load_profile()
    system = platform.system()
    if system == "Darwin":
        path = _plist_path()
        if path.exists():
            return ScheduleStatus(True, "launchd", str(path))
        return ScheduleStatus(False, "launchd", t("listen.sched_launchd_missing"))
    if system == "Windows":
        proc = subprocess.run(
            ["schtasks", "/Query", "/TN", SCHTASKS_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return ScheduleStatus(True, "schtasks", SCHTASKS_NAME)
        return ScheduleStatus(False, "schtasks", t("listen.sched_schtasks_missing"))
    listed = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    text = listed.stdout or ""
    enabled = CRON_MARKER in text
    return ScheduleStatus(
        enabled,
        "cron",
        t("listen.sched_cron_on") if enabled else t("listen.sched_cron_off"),
    )


def enable_daemon() -> ScheduleStatus:
    profile = load_profile()
    profile.daemon_enabled = True
    save_profile(profile)
    config.ensure_data_dirs()
    la_bin = _resolve_la_bin()
    system = platform.system()

    if system == "Darwin":
        agents = _launch_agents_dir()
        agents.mkdir(parents=True, exist_ok=True)
        path = _plist_path()
        path.write_text(_plist_body(la_bin=la_bin), encoding="utf-8")
        subprocess.run(["launchctl", "unload", str(path)], capture_output=True, check=False)
        loaded = subprocess.run(
            ["launchctl", "load", str(path)], capture_output=True, text=True, check=False
        )
        detail = str(path)
        if loaded.returncode != 0:
            msg = (loaded.stderr or loaded.stdout or "").strip() or t(
                "listen.sched_launchctl_manual"
            )
            detail += t("listen.sched_launchctl_suffix", msg=msg)
        return ScheduleStatus(True, "launchd", detail)

    if system == "Windows":
        cmd = [
            "schtasks",
            "/Create",
            "/F",
            "/TN",
            SCHTASKS_NAME,
            "/TR",
            f'"{la_bin}" listen daemon run',
            "/SC",
            "ONLOGON",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                (proc.stderr or proc.stdout or t("listen.sched_schtasks_fail")).strip()
            )
        return ScheduleStatus(True, "schtasks", SCHTASKS_NAME)

    # cron @reboot KeepAlive-ish
    existing = ""
    listed = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    if listed.returncode == 0:
        existing = listed.stdout or ""
    lines = [ln for ln in existing.splitlines() if CRON_MARKER not in ln]
    lines.append(f"@reboot {la_bin} listen daemon run {CRON_MARKER}")
    proc = subprocess.run(
        ["crontab", "-"],
        input="\n".join(lines) + "\n",
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or t("listen.sched_cron_write_fail"))
    return ScheduleStatus(True, "cron", t("listen.sched_cron_written"))


def disable_daemon() -> ScheduleStatus:
    profile = load_profile()
    profile.daemon_enabled = False
    save_profile(profile)
    system = platform.system()

    if system == "Darwin":
        path = _plist_path()
        if path.exists():
            subprocess.run(["launchctl", "unload", str(path)], capture_output=True, check=False)
            try:
                path.unlink()
            except OSError:
                pass
        return ScheduleStatus(False, "launchd", t("listen.sched_launchd_unloaded"))

    if system == "Windows":
        subprocess.run(
            ["schtasks", "/Delete", "/F", "/TN", SCHTASKS_NAME],
            capture_output=True,
            check=False,
        )
        return ScheduleStatus(False, "schtasks", t("listen.sched_schtasks_deleted"))

    listed = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    if listed.returncode == 0 and listed.stdout:
        lines = [ln for ln in listed.stdout.splitlines() if CRON_MARKER not in ln]
        subprocess.run(
            ["crontab", "-"],
            input=("\n".join(lines) + "\n") if lines else "\n",
            text=True,
            capture_output=True,
            check=False,
        )
    return ScheduleStatus(False, "cron", t("listen.sched_cron_removed"))
