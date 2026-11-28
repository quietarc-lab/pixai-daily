from __future__ import annotations

import argparse
import json
import logging
import re
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageChops, ImageStat


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"


class AutomationError(RuntimeError):
    pass


@dataclass
class Config:
    mumu_root: str
    vm_index: int
    package: str
    adb_serial: str
    cooldown_seconds: int
    ad_start_timeout: int
    ad_timeout: int
    applovin_post_play_timeout: int
    max_start_retries: int
    app_load_seconds: int
    screenshot_width: int
    screenshot_height: int
    physical_width: int
    physical_height: int
    taps: dict[str, list[int]]
    # MuMu exposes the running Android app on its external display.  Motion
    # events sent without an explicit display default to display 0, where the
    # tap is silently ignored even though screenshots still show PixAI.
    input_display_id: int = 2
    # Keep diagnostic images bounded without removing the text/XML evidence
    # needed to understand a failed run.  Successful runs can discard the
    # high-frequency polling captures immediately; other images remain for a
    # short review window.
    success_image_retention_days: int = 7
    failure_image_retention_days: int = 30
    remove_success_poll_images: bool = True
    # Shut the emulator down after the reward run so MuMu cannot remain in the
    # background.  The shutdown path is also used after a safe stop; a failed
    # reward run must not leave the emulator behind.
    shutdown_mumu_after_run: bool = True
    shutdown_on_failure: bool = True
    mumu_shutdown_timeout: int = 120
    mumu_force_close_residual: bool = True
    # The manual MuMu launcher starts NxMain before the VM.  Mirror that
    # sequence once before the VM control RPC so the automated path uses the
    # same launcher/session initialization.
    mumu_main_launch_first: bool = True
    # MuMu's main close can leave RemoteService/RemoteBackend alive and
    # respawning crashpad/health processes.  Ask the official CLI to kill the
    # main application before the path-scoped PID fallback.
    mumu_main_kill_on_residual: bool = True
    # A guarded outer retry lets a safe-stopped run resume from the current
    # PixAI counter instead of ending below the user-requested 10/10 target.
    resume_after_safe_stop: bool = True
    max_resume_attempts: int = 10
    resume_delay_seconds: int = 5

    @classmethod
    def load(cls, path: Path) -> "Config":
        return cls(**json.loads(path.read_text(encoding="utf-8")))


@dataclass
class AttemptOutcome:
    exit_code: int
    run_dir: Path
    last_reward_count: int | None
    failure_reason: str | None = None


class PixAIAutomation:
    AD_ACTIVITY_MARKERS = (
        "TTLandingPageActivity",
        "TTRewardExpressVideoActivity",
        "TTRewardVideoActivity",
        "AppLovinFullscreenActivity",
        "com.google.android.gms.ads.AdActivity",
        "com.google.android.libraries.ads.mobile.sdk.common.AdActivity",
    )
    # AppLovin may open either Google Play or an installed browser (Chromium
    # in the observed Galaxy Store flow) for an install/link action. Treat all
    # known external destinations uniformly and never install anything.
    BROWSER_ACTIVITY_MARKERS = (
        "com.android.chromium",
        "com.android.chrome",
        "com.brave.browser",
        "com.opera.browser",
        "com.talpa.hibrowser",
        "org.mozilla.firefox",
        "com.vivaldi.browser",
    )
    EXTERNAL_ACTIVITY_MARKERS = ("com.android.vending",) + BROWSER_ACTIVITY_MARKERS

    def __init__(self, config: Config, dry_run: bool = False) -> None:
        self.cfg = config
        self.dry_run = dry_run
        # Keep the automation outside MuMu's managed install tree.  The
        # emulator binaries are therefore resolved from an explicit absolute
        # path instead of being inferred from this script's location.
        self.mumu_root = Path(self.cfg.mumu_root)
        self.adb = self.mumu_root / "adb.exe"
        self.mumu_cli = self.mumu_root / "mumu-cli.exe"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_dir = ROOT / "logs" / stamp
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.log = logging.getLogger("pixai_auto")
        self._shot_seq = 0
        self._mumu_baseline_processes: dict[int, dict[str, object]] = {}
        self._mumu_lifecycle_touched = False
        self._mumu_launch_requested = False
        self._mumu_started_by_run = False
        self._adb_server_was_running = False
        self._adb_server_shutdown_requested = False
        self.last_reward_count: int | None = None

    def command(self, args: Iterable[str], timeout: int = 30, check: bool = True) -> str:
        proc = subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        output = (proc.stdout + proc.stderr).strip()
        if check and proc.returncode != 0:
            raise AutomationError(f"Command failed ({proc.returncode}): {output}")
        return output

    def adb_cmd(self, *args: str, timeout: int = 30, check: bool = True) -> str:
        return self.command(
            [str(self.adb), "-s", self.cfg.adb_serial, *args],
            timeout=timeout,
            check=check,
        )

    def input_motion(self, command: str, *args: str) -> str:
        """Send a touch/gesture to PixAI's MuMu display, not display 0."""
        return self.adb_cmd(
            "shell",
            "input",
            "-d",
            str(self.cfg.input_display_id),
            command,
            *args,
        )

    def check_environment(self) -> None:
        for binary in (self.adb, self.mumu_cli):
            if not binary.exists():
                raise AutomationError(f"Required binary not found: {binary}")
        self.log.info("Environment check OK")

    def read_mumu_info(self, *, check: bool = True) -> dict[str, object]:
        """Read the authoritative state for the configured MuMu instance."""
        output = self.command(
            [str(self.mumu_cli), "info", "--vmindex", str(self.cfg.vm_index)],
            check=check,
        )
        if not output:
            raise AutomationError("MuMu info returned no state")
        try:
            info = json.loads(output)
        except json.JSONDecodeError as exc:
            raise AutomationError(f"MuMu info was not JSON: {output[:200]}") from exc
        if not isinstance(info, dict):
            raise AutomationError("MuMu info returned an unexpected value")
        return info

    def try_read_mumu_info(self) -> dict[str, object] | None:
        try:
            return self.read_mumu_info(check=False)
        except (AutomationError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
            self.log.debug("MuMu info unavailable while shutting down: %s", exc)
            return None

    def mumu_process_snapshot(self) -> dict[int, dict[str, object]]:
        """Return MuMu-install processes with PID/parent/path metadata.

        WMI via PowerShell is preferred, with a Get-Process fallback for hosts
        where the CIM provider is unavailable.  The executable-path check is
        the safety boundary: a generic ``adb.exe`` or ``crashpad_handler.exe``
        from another application is never selected.
        """
        install_root = str(self.mumu_root.parent).rstrip("\\/")
        root_ps = install_root.replace("'", "''")
        known_names = (
            "MuMuNxMain.exe",
            "MuMuNxDevice.exe",
            "MuMuNxLauncher.exe",
            "MuMuManager.exe",
            "MuMuNxService.exe",
            "MuMuRemoteBackend.exe",
            "MumuRemoteHealthd.exe",
            "MuMuRemoteService.exe",
            "MuMuStatisticsReporter.exe",
            "CefViewWing.exe",
            "QtWebEngineProcess.exe",
            "crashpad_handler.exe",
            "adb.exe",
            "MuMuVMMHeadless.exe",
            "MuMuVMMManage.exe",
            "MuMuVMMSVC.exe",
            "MuMuVMMNetDHCP.exe",
            "MuMuVMMNetNAT.exe",
        )
        names_ps = ",".join(f"'{name}'" for name in known_names)
        ps_script = (
            "$ErrorActionPreference='Stop';"
            f"$root='{root_ps}';"
            "$rootLower=$root.ToLowerInvariant();"
            f"$known=@({names_ps});"
            "$items=@(Get-CimInstance Win32_Process | Where-Object {"
            "$path=[string]$_.ExecutablePath;"
            "$cmd=[string]$_.CommandLine;"
            "(($path -and $path.ToLowerInvariant().StartsWith($rootLower)) -or "
            "($_.Name -in $known -and $cmd -and "
            "$cmd.ToLowerInvariant().Contains($rootLower)))"
            "} | Select-Object ProcessId,ParentProcessId,Name,CreationDate,ExecutablePath,CommandLine);"
            "@($items) | ConvertTo-Json -Compress -Depth 3"
        )
        try:
            output = self.command(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    ps_script,
                ],
                timeout=30,
            )
        except AutomationError as exc:
            # Some managed Windows sessions deny the CIM/WMI provider while
            # still allowing Get-Process.  Keep the same path boundary and
            # return the metadata needed for safe shutdown without treating
            # the provider restriction as a PixAI safe stop.
            self.log.warning(
                "MuMu process snapshot WMI query failed; using Get-Process fallback: %s",
                str(exc).splitlines()[0],
            )
            fallback_script = (
                "$ErrorActionPreference='SilentlyContinue';"
                f"$root='{root_ps}';$rootLower=$root.ToLowerInvariant();"
                f"$known=@({names_ps});"
                "$items=@(Get-Process -ErrorAction SilentlyContinue | ForEach-Object {"
                "$name=([string]$_.ProcessName + '.exe');"
                "if($known -notcontains $name){ return };"
                "$path=''; try{$path=[string]$_.Path}catch{};"
                "if(-not $path -or -not $path.ToLowerInvariant().StartsWith($rootLower)){ return };"
                "$created=''; try{$created=$_.StartTime.ToString('o')}catch{};"
                "[pscustomobject]@{ProcessId=$_.Id;ParentProcessId=$null;Name=$name;"
                "CreationDate=$created;ExecutablePath=$path;CommandLine=''}"
                "});@($items) | ConvertTo-Json -Compress -Depth 3"
            )
            output = self.command(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    fallback_script,
                ],
                timeout=30,
            )
        if not output:
            return {}
        try:
            data = json.loads(output)
        except json.JSONDecodeError as exc:
            raise AutomationError(f"MuMu process snapshot was not JSON: {output[:200]}") from exc
        if data is None:
            return {}
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise AutomationError("MuMu process snapshot returned an unexpected value")
        snapshot: dict[int, dict[str, object]] = {}
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                pid = int(item.get("ProcessId"))
            except (TypeError, ValueError):
                continue
            if pid <= 0:
                continue
            snapshot[pid] = {
                "parent_pid": item.get("ParentProcessId"),
                "name": item.get("Name") or "",
                "creation_date": item.get("CreationDate") or "",
                "path": item.get("ExecutablePath") or "",
                "command_line": item.get("CommandLine") or "",
            }
        return snapshot

    def log_mumu_process_snapshot(
        self, label: str, snapshot: dict[int, dict[str, object]]
    ) -> None:
        if not snapshot:
            self.log.info("MuMu process snapshot %s: none", label)
            return
        details = []
        for pid, record in sorted(snapshot.items()):
            name = str(record.get("name") or "unknown")
            parent = record.get("parent_pid") or "?"
            path = str(record.get("path") or "")
            details.append(f"{name}[{pid}]<-{parent} {path}")
        self.log.info(
            "MuMu process snapshot %s: %d process(es): %s",
            label,
            len(snapshot),
            "; ".join(details),
        )

    def adb_serial_present(self, devices_output: str) -> bool:
        for line in devices_output.splitlines():
            if line.startswith(f"{self.cfg.adb_serial}\t"):
                return True
        return False

    def adb_devices_output(self) -> str:
        return self.command([str(self.adb), "devices"], check=False)

    def ensure_emulator(self) -> None:
        info = self.read_mumu_info()
        if self.dry_run:
            self.log.info(
                "MuMu check: process_started=%s android_started=%s",
                info.get("is_process_started"),
                info.get("is_android_started"),
            )
            return
        self._mumu_lifecycle_touched = True
        self._mumu_baseline_processes = self.mumu_process_snapshot()
        self.log_mumu_process_snapshot("baseline", self._mumu_baseline_processes)
        self._adb_server_was_running = any(
            str(record.get("name") or "").casefold() == "adb.exe"
            for record in self._mumu_baseline_processes.values()
        )
        self.log.info("MuMu ADB baseline server present: %s", self._adb_server_was_running)
        baseline_active = bool(info.get("is_process_started") or info.get("is_android_started"))
        if not info.get("is_android_started"):
            if info.get("is_process_started"):
                self.log.info("MuMu instance %s is already starting; waiting", self.cfg.vm_index)
            else:
                if self.cfg.mumu_main_launch_first:
                    self.log.info("Launching MuMu main application before instance %s", self.cfg.vm_index)
                    try:
                        # Keep detached MuMu children from inheriting Python's
                        # stdout/stderr handles and blocking the automation.
                        main_launch = subprocess.run(
                            [str(self.mumu_cli), "main", "launch"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=15,
                            check=False,
                        )
                        self.log.info("MuMu main launch requested: returncode=%s", main_launch.returncode)
                    except subprocess.TimeoutExpired:
                        self.log.info("MuMu main launch RPC timed out; continuing with VM polling")
                self.log.info("Launching MuMu instance %s", self.cfg.vm_index)
                self._mumu_launch_requested = True
                try:
                    # Do not capture launch output. MuMu's detached VM process
                    # can inherit the pipe handles, which leaves Python waiting
                    # for EOF even after the CLI timeout kills its direct child.
                    subprocess.run(
                        [
                            str(self.mumu_cli),
                            "control",
                            "--vmindex",
                            str(self.cfg.vm_index),
                            "launch",
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                        check=True,
                    )
                except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                    # MuMu can keep the launch RPC open after the VM is already
                    # booting. Continue with the authoritative info polling.
                    self.log.info("MuMu launch RPC did not return cleanly; polling VM state")
            deadline = time.time() + 90
            while time.time() < deadline:
                time.sleep(2)
                info = json.loads(
                    self.command(
                        [str(self.mumu_cli), "info", "--vmindex", str(self.cfg.vm_index)]
                    )
                )
                if info.get("is_android_started"):
                    break
            else:
                raise AutomationError("MuMu did not finish starting")

        self._mumu_started_by_run = bool(
            self._mumu_launch_requested
            and not baseline_active
            and (info.get("is_process_started") or info.get("is_android_started"))
        )
        self.log.info(
            "MuMu lifecycle: launch_requested=%s started_by_run=%s",
            self._mumu_launch_requested,
            self._mumu_started_by_run,
        )

        if not self.dry_run:
            self.command(
                [
                    str(self.mumu_cli),
                    "adb",
                    "--vmindex",
                    str(self.cfg.vm_index),
                    "--cmd",
                    "connect",
                ]
            )
            devices = self.command([str(self.adb), "devices"])
            if self.cfg.adb_serial not in devices:
                raise AutomationError(f"ADB device is unavailable: {self.cfg.adb_serial}")
            after_launch = self.mumu_process_snapshot()
            self.log_mumu_process_snapshot("after launch", after_launch)
        self.log.info("MuMu/ADB ready")

    def wait_for_mumu_vm_shutdown(self) -> bool:
        """Wait until the Android VM and its configured ADB endpoint are down."""
        deadline = time.time() + max(1, self.cfg.mumu_shutdown_timeout)
        last_state: tuple[object, object, bool | None] | None = None
        while time.time() < deadline:
            info = self.try_read_mumu_info()
            process_started = info.get("is_process_started") if info else None
            android_started = info.get("is_android_started") if info else None
            adb_present = self.adb_serial_present(self.adb_devices_output())
            process_snapshot: dict[int, dict[str, object]] | None = None
            if info is None:
                # If NxMain has already gone away, ``mumu-cli info`` may fail.
                # A process snapshot plus the ADB endpoint is then the safe
                # fallback instead of waiting for the full timeout.
                process_snapshot = self.mumu_process_snapshot()
            state = (process_started, android_started, adb_present)
            if state != last_state:
                self.log.info(
                    "MuMu shutdown poll: process_started=%s android_started=%s adb_present=%s",
                    process_started,
                    android_started,
                    adb_present,
                )
                last_state = state
            if info is not None and not process_started and not android_started and not adb_present:
                return True
            if info is None and process_snapshot is not None and not process_snapshot and not adb_present:
                return True
            time.sleep(2)
        return False

    def wait_for_all_mumu_processes_gone(self, timeout: int | None = None) -> bool:
        """Wait for all processes under the MuMu installation to exit."""
        deadline = time.time() + max(
            1,
            self.cfg.mumu_shutdown_timeout if timeout is None else timeout,
        )
        last_count: int | None = None
        while time.time() < deadline:
            snapshot = self.mumu_process_snapshot()
            # Do not call ``adb devices`` after ``adb kill-server``: the command
            # would start a fresh server and make a successful cleanup look like
            # a leak.
            adb_present = False
            if not self._adb_server_shutdown_requested:
                adb_present = self.adb_serial_present(self.adb_devices_output())
            if len(snapshot) != last_count:
                self.log_mumu_process_snapshot("shutdown poll", snapshot)
                self.log.info("MuMu shutdown poll: process_count=%d adb_present=%s", len(snapshot), adb_present)
                last_count = len(snapshot)
            if not snapshot and not adb_present:
                return True
            time.sleep(2)
        return False

    def stop_mumu_adb_server(self) -> None:
        """Stop the configured MuMu ADB server without touching other ADBs.

        The process/path filter limits this operation to the ``adb.exe`` that
        belongs to this MuMu installation.  A server that happened to exist
        before the reward run is still part of the MuMu process set the user
        asked to close, so it is stopped as well.
        """
        snapshot = self.mumu_process_snapshot()
        adb_records = [
            record
            for record in snapshot.values()
            if str(record.get("name") or "").casefold() == "adb.exe"
            and str(record.get("path") or "").casefold().startswith(str(self.mumu_root.parent).casefold())
        ]
        if not adb_records:
            self.log.info("MuMu ADB server is already stopped")
            self._adb_server_shutdown_requested = True
            return
        output = self.command([str(self.adb), "kill-server"], check=False)
        self.log.info("MuMu ADB server stop requested: %s", output or "(no output)")
        self._adb_server_shutdown_requested = True

    def stop_mumu_remote_service(self) -> bool:
        """Stop the verified MuMu service through SCM so recovery does not restart it."""
        service = "MuMuPlayerRemoteService"
        expected = str(self.mumu_root / (service + ".exe"))
        try:
            config = self.command(["sc.exe", "qc", service], timeout=15)
            if ('"' + expected + '"').casefold() not in config.casefold():
                self.log.error("MuMu service binary path did not match; refusing to stop it")
                return False
            state = self.command(["sc.exe", "query", service], timeout=15)
            if not re.search(r"STATE\s*:\s*1\b", state):
                self.log.info("Requesting a normal stop of %s", service)
                self.command(["sc.exe", "stop", service], timeout=15)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                state = self.command(["sc.exe", "query", service], timeout=15)
                if re.search(r"STATE\s*:\s*1\b", state):
                    self.log.info("MuMu remote service is stopped")
                    return True
                time.sleep(1)
        except (AutomationError, subprocess.TimeoutExpired) as exc:
            self.log.error("MuMu remote service stop failed: %s", exc)
            return False
        self.log.error("MuMu remote service did not stop within 30 seconds")
        return False

    def force_close_mumu_residual(self) -> None:
        """Stop only currently observed MuMu-install PIDs after graceful close."""
        install_root = str(self.mumu_root.parent).rstrip("\\/")
        root_ps = install_root.replace("'", "''")
        for attempt in range(1, 4):
            snapshot = self.mumu_process_snapshot()
            if not snapshot:
                return

            # Stop parents before descendants.  The previous PID order was
            # numeric, so RemoteService could be killed after its children;
            # it then respawned the very processes we had just stopped.
            def depth(pid: int, seen: set[int] | None = None) -> int:
                seen = set() if seen is None else seen
                if pid in seen:
                    return 0
                seen.add(pid)
                parent = snapshot.get(pid, {}).get("parent_pid")
                try:
                    parent_pid = int(parent)
                except (TypeError, ValueError):
                    return 0
                if parent_pid not in snapshot:
                    return 0
                return 1 + depth(parent_pid, seen)

            ordered_pids = sorted(snapshot, key=lambda pid: (depth(pid), pid))
            pids = ",".join(str(pid) for pid in ordered_pids)
            self.log.warning(
                "MuMu residual force-close attempt %d/3: %s",
                attempt,
                ", ".join(f"{snapshot[pid].get('name')}[{pid}]" for pid in ordered_pids),
            )
            ps_script = (
                "$ErrorActionPreference='SilentlyContinue';"
                f"$root='{root_ps}';$rootLower=$root.ToLowerInvariant();"
                f"$ids=@({pids});"
                "foreach($id in $ids){"
                "$proc=Get-Process -Id $id -ErrorAction SilentlyContinue;"
                "if($proc){$path=''; try{$path=[string]$proc.Path}catch{};"
                "if($path -and $path.ToLowerInvariant().StartsWith($rootLower)){"
                "Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue;"
                "Start-Sleep -Milliseconds 150}}}"
            )
            try:
                self.command(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        ps_script,
                    ],
                    timeout=30,
                )
            except (AutomationError, subprocess.TimeoutExpired) as exc:
                self.log.warning("MuMu residual force-close command failed: %s", exc)
                return
            time.sleep(2)

    def kill_mumu_main(self) -> None:
        """Request MuMu's own main-app kill before PID-scoped cleanup."""
        try:
            output = self.command(
                [str(self.mumu_cli), "main", "kill"],
                check=False,
                timeout=30,
            )
            self.log.warning("MuMu main kill requested: %s", output or "(no output)")
        except (AutomationError, subprocess.TimeoutExpired) as exc:
            self.log.warning("MuMu main kill request failed: %s", exc)

    def shutdown_mumu(self) -> bool:
        """Gracefully close MuMu, then remove only verified residual processes."""
        if self.dry_run or not self._mumu_lifecycle_touched:
            self.log.info("MuMu shutdown skipped: no live run lifecycle to close")
            return True

        try:
            before = self.mumu_process_snapshot()
            self.log_mumu_process_snapshot("before shutdown", before)
        except AutomationError as exc:
            self.log.error("MuMu shutdown could not inspect processes: %s", exc)
            return False

        info = self.try_read_mumu_info()
        vm_active = bool(
            (info is None and before)
            or (info and (info.get("is_process_started") or info.get("is_android_started")))
        )
        if vm_active:
            output = self.command(
                [
                    str(self.mumu_cli),
                    "control",
                    "--vmindex",
                    str(self.cfg.vm_index),
                    "shutdown",
                ],
                check=False,
            )
            self.log.info("MuMu shutdown requested: %s", output or "(no output)")
        else:
            self.log.info("MuMu VM already reports stopped; no VM shutdown request needed")

        vm_shutdown_confirmed = self.wait_for_mumu_vm_shutdown()
        if not vm_shutdown_confirmed:
            # Continue with ``main close`` and the exact-path residual check
            # even when the CLI state poll is inconclusive.  This gives the
            # user the best chance of leaving no hidden MuMu processes while
            # still reporting the uncertain VM state as a cleanup failure.
            self.log.error(
                "MuMu VM did not reach a stopped state within %s seconds; continuing process cleanup",
                self.cfg.mumu_shutdown_timeout,
            )

        # ``main close`` is graceful and closes NxMain/CEF.  It is attempted
        # after the shutdown request/poll, including an inconclusive poll, so
        # a stuck CLI state query cannot leave the manager running forever.
        try:
            current = self.mumu_process_snapshot()
        except AutomationError as exc:
            self.log.error("MuMu shutdown could not recheck processes: %s", exc)
            return False
        if current:
            output = self.command([str(self.mumu_cli), "main", "close"], check=False)
            self.log.info("MuMu main close requested: %s", output or "(no output)")

        self.stop_mumu_adb_server()

        # Killing a Windows service process triggers its recovery policy. Stop
        # the verified MuMu service normally only after the VM is confirmed off.
        if vm_shutdown_confirmed and not self.stop_mumu_remote_service():
            self.log.error("MuMu remote service could not be stopped safely")
            return False

        if self.wait_for_all_mumu_processes_gone():
            if not vm_shutdown_confirmed:
                self.log.error("MuMu processes stopped, but VM shutdown could not be confirmed")
                return False
            self.log.info("MuMu shutdown complete: no MuMu processes or configured ADB endpoint remain")
            return True

        try:
            residual = self.mumu_process_snapshot()
        except AutomationError as exc:
            self.log.error("MuMu shutdown could not inspect residual processes: %s", exc)
            return False
        self.log_mumu_process_snapshot("residual", residual)
        if residual and self.cfg.mumu_main_kill_on_residual:
            self.kill_mumu_main()
            # Give MuMu's manager a short window to terminate its service tree
            # before falling back to exact-path PID termination.
            if self.wait_for_all_mumu_processes_gone(timeout=min(15, self.cfg.mumu_shutdown_timeout)):
                if not vm_shutdown_confirmed:
                    self.log.error("MuMu processes stopped after main kill, but VM shutdown could not be confirmed")
                    return False
                self.log.info("MuMu shutdown complete after main kill")
                return True
            residual = self.mumu_process_snapshot()
            self.log_mumu_process_snapshot("after main kill", residual)
        if residual and self.cfg.mumu_force_close_residual:
            self.force_close_mumu_residual()
            try:
                residual = self.mumu_process_snapshot()
            except AutomationError as exc:
                self.log.error("MuMu shutdown final process check failed: %s", exc)
                return False
            self.log_mumu_process_snapshot("after residual force-close", residual)
        # Do not call ``adb devices`` here.  If ``adb kill-server`` succeeded,
        # that command would start a new server while we are verifying that
        # no MuMu processes remain.  The configured ADB server is itself
        # included in the exact-install-root process snapshot above.
        if residual:
            self.log.error("MuMu shutdown incomplete: residual MuMu process remains")
            return False
        if not vm_shutdown_confirmed:
            self.log.error("MuMu processes stopped, but VM shutdown could not be confirmed")
            return False
        self.log.info("MuMu shutdown complete after residual force-close")
        return True

    def foreground(self) -> str:
        text = self.adb_cmd("shell", "dumpsys", "activity", "activities")
        match = re.search(r"topResumedActivity=ActivityRecord\{[^}]*? u\d+ ([^ ]+)", text)
        return match.group(1) if match else "unknown"

    @classmethod
    def is_ad_activity(cls, activity: str) -> bool:
        return any(marker in activity for marker in cls.AD_ACTIVITY_MARKERS)

    @classmethod
    def is_external_activity(cls, activity: str) -> bool:
        return any(marker in activity for marker in cls.EXTERNAL_ACTIVITY_MARKERS)

    @classmethod
    def external_activity_label(cls, activity: str) -> str:
        if "com.android.vending" in activity:
            return "Google Play"
        if any(marker in activity for marker in cls.BROWSER_ACTIVITY_MARKERS):
            return "browser"
        return "external app"

    def start_pixai(self) -> None:
        if self.dry_run:
            return
        output = self.adb_cmd(
            "shell",
            "am",
            "start",
            "-n",
            f"{self.cfg.package}/.main.MainActivity",
            check=False,
        )
        if "Error" in output or "Exception" in output:
            self.log.warning("Direct MainActivity launch failed; using launcher intent")
            self.adb_cmd(
                "shell",
                "monkey",
                "-p",
                self.cfg.package,
                "-c",
                "android.intent.category.LAUNCHER",
                "1",
            )
        time.sleep(self.cfg.app_load_seconds)
        self.log.info("PixAI launched: %s", self.foreground())

    def screenshot(self, label: str) -> Path:
        self._shot_seq += 1
        name = f"{self._shot_seq:04d}-{label}.png"
        remote = "/sdcard/pixai_codex_auto.png"
        target = self.run_dir / name
        self.adb_cmd("shell", "screencap", "-p", remote)
        self.adb_cmd("pull", remote, str(target))
        return target

    def ui_xml(self, label: str) -> str:
        remote = "/sdcard/pixai_codex_window.xml"
        local = self.run_dir / f"ui-{label}.xml"
        self.adb_cmd("shell", "uiautomator", "dump", remote, timeout=15, check=False)
        self.adb_cmd("pull", remote, str(local), timeout=15, check=False)
        return local.read_text(encoding="utf-8", errors="replace") if local.exists() else ""

    def tap_screen(self, x: int, y: int, reason: str) -> None:
        px = round(x * self.cfg.physical_width / self.cfg.screenshot_width)
        py = round(y * self.cfg.physical_height / self.cfg.screenshot_height)
        self.log.info(
            "Tap %-24s display=%d screenshot=(%d,%d) physical=(%d,%d)",
            reason,
            self.cfg.input_display_id,
            x,
            y,
            px,
            py,
        )
        if not self.dry_run:
            self.input_motion("tap", str(px), str(py))

    def tap_named(self, name: str) -> None:
        point = self.cfg.taps[name]
        self.tap_screen(point[0], point[1], name)

    def tap_visible_text(self, text: str, label: str, max_swipes: int = 0) -> bool:
        """Tap the nearest visible clickable ancestor of a UI text/description."""
        bounds_pattern = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
        for attempt in range(max_swipes + 1):
            xml_text = self.ui_xml(f"find-{label}-{attempt}")
            try:
                root = ET.fromstring(xml_text)
            except ET.ParseError:
                root = None
            if root is not None:
                parents = {child: parent for parent in root.iter() for child in parent}
                for node in root.iter("node"):
                    if node.get("text") != text and node.get("content-desc") != text:
                        continue
                    candidate = node
                    while candidate is not None:
                        match = bounds_pattern.fullmatch(candidate.get("bounds", ""))
                        if (
                            candidate.get("clickable") == "true"
                            and match
                            and match.group(1, 2, 3, 4) != ("0", "0", "0", "0")
                        ):
                            x1, y1, x2, y2 = map(int, match.groups())
                            self.log.info(
                                "Tap UI text %-16s device=(%d,%d)",
                                label,
                                (x1 + x2) // 2,
                                (y1 + y2) // 2,
                            )
                            if not self.dry_run:
                                self.input_motion(
                                    "tap",
                                    str((x1 + x2) // 2),
                                    str((y1 + y2) // 2),
                                )
                            return True
                        candidate = parents.get(candidate)
            if attempt < max_swipes and not self.dry_run:
                self.log.info("Scroll to reveal UI text: %s", label)
                self.input_motion("swipe", "1000", "1250", "1000", "500", "500")
                time.sleep(2)
        return False

    def tap_visible_close_priority(self, label: str = "close-priority") -> bool:
        """Tap a visible ad close control before trying any ad CTA.

        Native ad SDK overlays expose their close button as a small clickable
        ImageView.  Google rewarded ads can instead expose a two-step semantic
        control in the same top-right position: ``次へ`` followed by
        ``報酬を獲得しました`` and an X.  Advance those states without touching
        the install CTA.  WebView ads often expose no semantic text at all, so
        any other right-edge candidate is accepted only when its image has two
        balanced diagonal strokes (an X), rather than merely being a small icon
        such as the mute/speaker control.
        Coordinates from uiautomator are device coordinates; do not apply the
        screenshot-to-physical scaling used by tap_screen here.
        """
        bounds_pattern = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
        close_words = (
            "close",
            "dismiss",
            "exit",
            "cancel",
            "閉じる",
            "クローズ",
            "×",
            "✕",
            "✖",
        )
        xml_text = self.ui_xml(label)
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return False

        semantic_text = {
            value
            for node in root.iter("node")
            for value in (node.get("text", ""), node.get("content-desc", ""))
            if value
        }
        for state_text in ("次へ", "報酬を獲得しました"):
            if state_text in semantic_text:
                self.log.info("Google rewarded-ad top-right state detected: %s", state_text)
                self.tap_named("ad_top_right")
                return True

        root_match = bounds_pattern.fullmatch(root.get("bounds", ""))
        root_width = int(root_match.group(3)) if root_match else self.cfg.physical_width
        root_height = int(root_match.group(4)) if root_match else self.cfg.physical_height
        candidates: list[tuple[int, int, int, int, int, str, bool]] = []
        for node in root.iter("node"):
            if node.get("clickable") != "true" or node.get("enabled") == "false":
                continue
            match = bounds_pattern.fullmatch(node.get("bounds", ""))
            if not match:
                continue
            x1, y1, x2, y2 = map(int, match.groups())
            width, height = x2 - x1, y2 - y1
            if width <= 0 or height <= 0 or width > 220 or height > 220:
                continue
            description = " ".join(
                (node.get(key) or "")
                for key in ("text", "content-desc", "resource-id", "class")
            )
            lowered = description.casefold()
            explicit = any(word.casefold() in lowered for word in close_words)
            right_edge = x1 >= root_width * 0.72 or x2 >= root_width * 0.94
            if not explicit and not right_edge:
                continue
            candidates.append((0, x1, y1, x2, y2, description, explicit))

        if not candidates:
            return False
        shot = self.screenshot(f"{label}-scan")
        scored: list[tuple[int, int, int, int, int, str]] = []
        for _, x1, y1, x2, y2, description, explicit in candidates:
            if explicit:
                shape_score = 10000
            else:
                shape_score = self._close_shape_score(shot, x1, y1, x2, y2)
                if shape_score <= 0:
                    continue
            # Explicit close semantics win. Otherwise prefer a strong X near
            # the right edge; no generic right-edge icon is accepted.
            score = shape_score
            score += int((x2 / max(root_width, 1)) * 300)
            score -= abs(x2 - x1 - (y2 - y1)) * 2
            score -= int(y1 / max(root_height, 1) * 50)
            scored.append((score, x1, y1, x2, y2, description))

        if not scored:
            return False
        score, x1, y1, x2, y2, description = max(scored, key=lambda item: item[0])
        x, y = (x1 + x2) // 2, (y1 + y2) // 2
        self.log.info(
            "Close-priority candidate score=%d device=(%d,%d) bounds=[%d,%d][%d,%d] meta=%s",
            score,
            x,
            y,
            x1,
            y1,
            x2,
            y2,
            description.strip(),
        )
        if not self.dry_run:
            self.input_motion("tap", str(x), str(y))
        return True

    def _close_shape_score(self, screenshot: Path, x1: int, y1: int, x2: int, y2: int) -> int:
        """Return a positive score only for two balanced diagonal strokes."""
        with Image.open(screenshot).convert("L") as image:
            width, height = image.size
            scale_x = width / max(self.cfg.physical_width, 1)
            scale_y = height / max(self.cfg.physical_height, 1)
            cx = ((x1 + x2) / 2) * scale_x
            cy = ((y1 + y2) / 2) * scale_y
            # UI nodes can cover a generous 130px container around a 45–55px
            # speaker/X glyph. Use a fixed glyph-sized radius for large nodes;
            # otherwise the surrounding WebView artwork can look like two
            # diagonal strokes. Small feedback-modal nodes use their own size.
            radius = max(
                8,
                min(
                    25,
                    int(min(x2 - x1, y2 - y1) * min(scale_x, scale_y) * 0.40),
                ),
            )
            pixels = image.load()

            ring: list[int] = []
            for dx in range(-radius - 5, radius + 6):
                for dy in range(-radius - 5, radius + 6):
                    if max(abs(dx), abs(dy)) < radius + 2:
                        continue
                    px, py = int(cx + dx), int(cy + dy)
                    if 0 <= px < width and 0 <= py < height:
                        ring.append(pixels[px, py])
            if not ring:
                return 0
            background = statistics.median(ring)

            def contrast(px: float, py: float) -> float:
                ix = max(0, min(width - 1, int(px)))
                iy = max(0, min(height - 1, int(py)))
                return abs(pixels[ix, iy] - background)

            arms = [
                sum(
                    contrast(
                        cx + sign_x * radius * fraction + offset,
                        cy + sign_y * radius * fraction,
                    )
                    for fraction in (0.35, 0.5, 0.65, 0.8)
                    for offset in (-2, -1, 0, 1, 2)
                )
                / 20
                for sign_x, sign_y in ((-1, -1), (1, 1), (1, -1), (-1, 1))
            ]
            low, high = min(arms), max(arms)
            balance = low / max(high, 1.0)
            if balance < 0.75 or low < 35:
                return 0
            return round(low * balance)

    def back(self, reason: str) -> None:
        self.log.info("Back: %s", reason)
        if not self.dry_run:
            self.adb_cmd("shell", "input", "keyevent", "4")
            time.sleep(2)

    def wait_activity(self, patterns: tuple[str, ...], timeout: float) -> str | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            activity = self.foreground()
            if any(pattern in activity for pattern in patterns):
                return activity
            time.sleep(0.75)
        return None

    def _login_bonus_sheet_visible(self, label: str) -> bool:
        """Detect the login-bonus overlay, including its post-claim state.

        The Compose sheet is sometimes hosted by MainActivity and sometimes by
        ClaimCreditsActivity.  Its accessibility bounds are unreliable (the
        button can be reported as ``[0,0][0,0]``), so presence is based on the
        two mutually exclusive action labels rather than a single header or the
        always-present rewarded-ad text.
        """
        activity = self.foreground()
        if "ClaimCreditsActivity" in activity:
            return True
        xml = self.ui_xml(label)
        return (
            "広告を見てさらに5000クレジットをゲット" in xml
            and ("クレジットを獲得" in xml or "閉じる" in xml)
        )

    def claim_login_bonus_if_present(self) -> None:
        """Claim or dismiss the login-bonus sheet before navigating Rewards.

        The sheet can be a separate ClaimCreditsActivity or a Compose overlay
        hosted by MainActivity (notably after the bonus was already claimed on
        the web).  In both cases we close/ignore it so the normal My Page ->
        Rewards navigation can continue to the rewarded-ad controls.
        """
        activity = self.foreground()
        xml = ""
        if "ClaimCreditsActivity" not in activity:
            xml = self.ui_xml("login-bonus-probe")
        has_claim = "クレジットを獲得" in xml
        has_close = "閉じる" in xml
        has_ad_action = "広告を見てさらに5000クレジットをゲット" in xml
        visible = "ClaimCreditsActivity" in activity or (
            has_ad_action and (has_claim or has_close)
        )
        if not visible:
            return

        self.log.info("Login bonus screen detected; claiming daily credits")
        self.log.info(
            "Login bonus state before action: activity=%s claim=%s close=%s",
            activity,
            has_claim,
            has_close,
        )
        if "ClaimCreditsActivity" not in activity:
            self.log.info("Login bonus sheet is hosted by MainActivity; pressing the credit button")

        # The action label changes from ``クレジットを獲得`` to ``閉じる``.
        # Compose can keep the old accessibility tree for several seconds, and
        # the close node often has no usable bounds.  Always use the calibrated
        # display-2 coordinate, but drive it from the observed label and retry
        # until the overlay/activity actually disappears.
        if has_claim or not has_close:
            self.tap_named("login_claim_or_close")

        for attempt in range(1, 7):
            time.sleep(2 if attempt == 1 else 1)
            activity = self.foreground()
            xml = self.ui_xml(f"login-bonus-state-{attempt}")
            has_claim = "クレジットを獲得" in xml
            has_close = "閉じる" in xml
            has_ad_action = "広告を見てさらに5000クレジットをゲット" in xml
            still_activity = "ClaimCreditsActivity" in activity
            still_sheet = has_ad_action and (has_claim or has_close)
            self.log.info(
                "Login bonus state after action %d: activity=%s claim=%s close=%s",
                attempt,
                activity,
                has_claim,
                has_close,
            )
            if not still_activity and not still_sheet:
                return

            # If the first tap did not change the claim label, retry the claim;
            # otherwise keep tapping the now-visible close control.  This avoids
            # sending Back while the sheet is still transitioning.
            self.log.info(
                "Login bonus %s tap retry %d/6",
                "claim" if has_claim else "close",
                attempt,
            )
            self.tap_named("login_claim_or_close")

        # Back is only a final fallback after the explicit close retries.  Some
        # versions leave the activity alive for an extra frame after the tap.
        self.back("close login bonus after tap retries")
        time.sleep(2)
        activity = self.foreground()
        xml = self.ui_xml("login-bonus-final")
        if "ClaimCreditsActivity" not in activity and not (
            "広告を見てさらに5000クレジットをゲット" in xml
            and ("クレジットを獲得" in xml or "閉じる" in xml)
        ):
            return
        self.screenshot("login-bonus-unverified")
        raise AutomationError("Login bonus screen did not close after credit claim")

    def dismiss_update_prompt_if_present(self) -> None:
        """Skip PixAI's optional update prompt without downloading anything."""
        xml = self.ui_xml("update-prompt-probe")
        if "PixAI を更新しますか" not in xml and "ダウンロード サイズ" not in xml:
            return
        self.log.info("PixAI update prompt detected; skipping download")
        if not self.tap_visible_text("ダウンロードしない", "skip-pixai-update"):
            # The prompt is a modal dialog; Back is a safe fallback if the
            # accessibility tree temporarily omits the button ancestor.
            self.back("dismiss PixAI update prompt")
        time.sleep(2)

    def dismiss_membership_if_present(self) -> None:
        """Return from the one-time membership offer shown after My Page."""
        if "MembershipListActivity" not in self.foreground():
            return
        self.log.info("Membership offer detected; returning to My Page")
        self.back("close membership offer")
        if not self.wait_activity(("MainActivity", "RewardsActivity"), 8):
            self.screenshot("membership-return-unverified")
            raise AutomationError("Membership offer did not return to My Page")

    def enter_rewards(self) -> None:
        activity = self.foreground()
        if "RewardsActivity" in activity:
            return
        if "GenerateRedesignV2Activity" in activity:
            # After closing the login-bonus sheet, PixAI can leave the app on
            # the generation surface.  Return to MainActivity before opening
            # My Page; otherwise the navigation guard would treat this normal
            # state as an unexpected screen.
            for attempt in range(1, 5):
                time.sleep(2 if attempt == 1 else 1)
                if "GenerateRedesignV2Activity" not in self.foreground():
                    break
                self.log.info("Generate screen: tapping profile back arrow (%d/4)", attempt)
                self.tap_named("generate_back")
            if not self.wait_activity(("MainActivity", "RewardsActivity", "ClaimCreditsActivity"), 8):
                self.screenshot("generate-return-unverified")
                raise AutomationError("Generate screen did not return to PixAI profile")
            activity = self.foreground()
        if self.is_ad_activity(activity):
            # A rewarded SDK can finish loading after the 8-second start probe
            # has timed out. In that case the ad may still appear during our
            # cooldown sleep; consume it here instead of mistaking the SDK
            # Activity for a broken PixAI navigation state.
            self.log.info("Delayed rewarded ad detected while entering Rewards: %s", activity)
            self.handle_ad()
            if not self.wait_activity(("RewardsActivity",), 10):
                raise AutomationError("Delayed rewarded ad did not return to Rewards")
            return
        if self.cfg.package not in activity:
            self.start_pixai()
        self.dismiss_update_prompt_if_present()
        self.claim_login_bonus_if_present()
        self.dismiss_membership_if_present()
        if "WebViewActivity" in self.foreground():
            self.back("close unexpected PixAI web view")
        if "RewardsActivity" in self.foreground():
            return
        # ClaimCreditsActivity can be presented a few seconds after MainActivity
        # finishes loading.  The first probe may therefore see MainActivity while
        # UIAutomator is dumping the window, then the bonus Activity appears just
        # before navigation.  Treat that late presentation as a claimable state,
        # not as an unexpected screen.
        if "ClaimCreditsActivity" in self.foreground():
            self.log.info("Late login bonus screen detected before profile navigation")
            self.claim_login_bonus_if_present()
            self.dismiss_membership_if_present()
        if "MainActivity" not in self.foreground():
            self.screenshot("unexpected-before-navigation")
            raise AutomationError(f"PixAI is not on MainActivity: {self.foreground()}")
        self.tap_named("my_page")
        time.sleep(3)
        self.dismiss_update_prompt_if_present()
        # The login-bonus sheet can be presented by My Page itself. Dismiss it
        # before looking for the Rewards tile underneath the sheet.
        self.claim_login_bonus_if_present()
        self.dismiss_membership_if_present()
        if not self.tap_visible_text("報酬", "rewards-tile", max_swipes=2):
            self.screenshot("rewards-tile-not-found")
            raise AutomationError("Could not find the Rewards tile")
        if not self.wait_activity(("RewardsActivity",), 8):
            self.screenshot("failed-enter-rewards")
            raise AutomationError("Could not open the Rewards screen")
        self.screenshot("rewards")

    @staticmethod
    def daily_bonus_is_claimed(xml: str) -> bool:
        # Only the login-bonus row counts; other rows can also be claimed.
        start = xml.find("ログインボーナス")
        end = xml.find("広告を見る", start + 1) if start >= 0 else -1
        if start < 0 or end < 0:
            return False
        row = xml[start:end]
        return any(label in row for label in ('text="申請済み"', 'text="受取済み"',
                                               'content-desc="申請済み"', 'content-desc="受取済み"'))

    def claim_daily_if_available(self) -> None:
        xml = self.ui_xml("daily")
        if "ログインボーナス" not in xml:
            self.screenshot("daily-screen-unreadable")
            raise AutomationError("Rewards UI was not ready for daily-bonus detection")
        if self.daily_bonus_is_claimed(xml):
            self.log.info("Daily login bonus already claimed")
            return
        self.log.info("Daily login bonus appears claimable")
        self.tap_named("daily_claim")
        time.sleep(3)
        after = self.ui_xml("daily-after")
        if not self.daily_bonus_is_claimed(after):
            self.screenshot("daily-unverified")
            raise AutomationError("Daily bonus claim could not be verified")
        self.log.info("Daily login bonus claimed")

    @staticmethod
    def ad_progress_from_xml(xml: str) -> tuple[int, int] | None:
        marker = xml.find("広告を見る")
        sample = xml[marker : marker + 6000] if marker >= 0 else xml
        matches = re.findall(r"\((\d+)/(\d+)\)", sample)
        return (int(matches[0][0]), int(matches[0][1])) if matches else None

    def ad_progress(self) -> tuple[int, int] | None:
        return self.ad_progress_from_xml(self.ui_xml("ad-count"))

    @staticmethod
    def _corner_change(before: Path, after: Path, side: str) -> float:
        with Image.open(before).convert("RGB") as first, Image.open(after).convert("RGB") as second:
            width, _ = first.size
            box = (0, 0, 180, 180) if side == "left" else (width - 180, 0, width, 180)
            diff = ImageChops.difference(first.crop(box), second.crop(box))
            return sum(ImageStat.Stat(diff).mean) / 3

    @staticmethod
    def _region_change(before: Path, after: Path, box: tuple[int, int, int, int]) -> float:
        with Image.open(before).convert("RGB") as first, Image.open(after).convert("RGB") as second:
            diff = ImageChops.difference(first.crop(box), second.crop(box))
            return sum(ImageStat.Stat(diff).mean) / 3

    @staticmethod
    def _region_bright_fraction(image_path: Path, box: tuple[int, int, int, int], threshold: int = 100) -> float:
        with Image.open(image_path).convert("L") as image:
            crop = image.crop(box)
            values = list(crop.getdata())
        return sum(value > threshold for value in values) / max(len(values), 1)

    @classmethod
    def _applovin_play_signal(
        cls, before: Path, after: Path
    ) -> tuple[float, float, float, float]:
        """Return image deltas for AppLovin's two upper-left Play controls.

        Top Heroes can show either a compact circular ``▶`` control or a wider
        ``Google Play`` pill.  The circular variant occupies only the first
        ~70px of the corner, so measuring one large box diluted its change and
        caused the short-lived control to be missed.
        """
        icon_box = (25, 15, 95, 90)
        pill_box = (25, 15, 230, 80)
        icon_change = cls._region_change(before, after, icon_box)
        pill_change = cls._region_change(before, after, pill_box)
        # The animated game board can change the larger pill box without any
        # Play control. Requiring a bright glyph in the changed frame rejects
        # that false-positive while preserving the dimmed white ▶/text.
        icon_bright = cls._region_bright_fraction(after, icon_box)
        pill_bright = cls._region_bright_fraction(after, pill_box)
        return icon_change, pill_change, icon_bright, pill_bright

    @staticmethod
    def _cross_score(image_path: Path, side: str) -> float:
        """Score an X-shaped high-contrast control in a top corner.

        Both black-on-light and white-on-dark controls are supported. Four
        diagonal arms must have similar contrast; this rejects MuMu's
        speaker/mute icon, which has only one strong diagonal stroke. The scan
        is limited to the top 130px so an install button or ad body cannot be
        chosen.
        """
        with Image.open(image_path).convert("L") as image:
            width, height = image.size
            pixels = image.load()
            scale_x = width / 1440
            scale_y = height / 1920
            radius = max(12, round(25 * min(scale_x, scale_y)))
            cy = round(64 * scale_y)
            edge_offsets = (55, 65, 75)
            centers = (
                [round(offset * scale_x) for offset in edge_offsets]
                if side == "left"
                else [width - round(offset * scale_x) for offset in edge_offsets]
            )
            best = 0.0
            for cx in centers:
                ring: list[int] = []
                for x in range(cx - radius - 5, cx + radius + 6):
                    for y in range(cy - radius - 5, cy + radius + 6):
                        if max(abs(x - cx), abs(y - cy)) < radius + 2:
                            continue
                        if 0 <= x < width and 0 <= y < height:
                            ring.append(pixels[x, y])
                if not ring:
                    continue
                background = statistics.median(ring)

                def contrast(x: float, y: float) -> float:
                    ix = max(0, min(width - 1, int(x)))
                    iy = max(0, min(height - 1, int(y)))
                    return abs(pixels[ix, iy] - background)

                arms = [
                    sum(
                        contrast(
                            cx + sign_x * radius * fraction + offset,
                            cy + sign_y * radius * fraction,
                        )
                        for fraction in (0.35, 0.5, 0.65, 0.8)
                        for offset in (-2, -1, 0, 1, 2)
                    )
                    / 20
                    for sign_x, sign_y in ((-1, -1), (1, 1), (1, -1), (-1, 1))
                ]
                low, high = min(arms), max(arms)
                balance = low / max(high, 1.0)
                if low >= 35 and balance >= 0.55:
                    best = max(best, low * balance)
            return best

    def detect_corner_cross(self, screenshot: Path) -> str | None:
        left = self._cross_score(screenshot, "left")
        right = self._cross_score(screenshot, "right")
        self.log.debug("Corner X scores left=%.1f right=%.1f", left, right)
        threshold = 42.0
        if max(left, right) < threshold:
            return None
        return "ad_top_left" if left >= right else "ad_top_right"

    def wait_rewards_or_external(self, timeout: float) -> str | None:
        return self.wait_activity(("RewardsActivity",) + self.EXTERNAL_ACTIVITY_MARKERS, timeout)

    def close_google_play_anr_dialog(self) -> bool:
        """Close Android's Google Play "not responding" dialog when present.

        AppLovin can launch Google Play successfully, but the Play process may
        then show the system ANR dialog instead of accepting Back.  Treat the
        dialog as a recoverable external-activity state and choose the safe
        ``アプリを閉じる`` action; never tap the coordinate unless the window
        manager identifies an ANR dialog.
        """
        if "com.android.vending" not in self.foreground():
            return False
        windows = self.adb_cmd(
            "shell",
            "dumpsys",
            "window",
            "windows",
            timeout=15,
            check=False,
        )
        markers = (
            "AppNotRespondingDialog",
            "Application Not Responding",
            "Not Responding",
            "応答していません",
        )
        if not any(marker.casefold() in windows.casefold() for marker in markers):
            return False
        self.log.warning("Google Play not responding; closing the store app")
        self.tap_named("google_play_anr_close")
        time.sleep(2)
        return True

    def handle_external_activity(self, activity: str | None = None) -> None:
        current = activity or self.foreground()
        label = self.external_activity_label(current)
        self.log.info("%s detected; returning without installing", label)
        time.sleep(3)
        for attempt in range(1, 4):
            if not self.is_external_activity(self.foreground()):
                return
            if self.close_google_play_anr_dialog():
                if not self.is_external_activity(self.foreground()):
                    return
                continue
            self.back(f"return from {label} ({attempt}/3)")
        if self.is_external_activity(self.foreground()):
            self.screenshot("external-return-failed")
            raise AutomationError(f"Could not return from {label} after three Back actions")

    def handle_play_store(self) -> None:
        """Backward-compatible wrapper for callers that specifically name Play."""
        self.handle_external_activity()

    def open_applovin_external_link(self, label: str) -> str | None:
        """Open AppLovin's Google Play pill, including its centered follow-up button.

        The observed King Shot end card first shows a small ``Google Play`` pill
        in the upper-left.  Tapping that pill can leave the ad activity in place
        while a dimmed card exposes a larger centered ``今すぐ遊ぶ`` button.  The
        old flow waited only for an Activity change and consequently stopped
        before tapping this second, user-confirmed control.
        """
        # Tap the left edge of the control: it is the play icon on the compact
        # variant and remains inside the hit target of the wider Google Play
        # pill.  The compact icon can disappear between the screenshot and the
        # input event, so make two guarded immediate retries before moving to
        # the dimmed-card fallback.
        result = None
        for play_attempt in range(1, 4):
            if play_attempt > 1:
                time.sleep(0.25)
            self.log.info("AppLovin %s: tapping upper-left Play (attempt %d/3)", label, play_attempt)
            self.tap_named("ad_play_top_left")
            result = self.wait_rewards_or_external(4 if play_attempt < 3 else 8)
            if result and ("RewardsActivity" in result or self.is_external_activity(result)):
                return result
            if "AppLovinFullscreenActivity" not in self.foreground():
                return result or self.foreground()

        self.log.info(
            "AppLovin %s: top-left Google Play pill opened a dimmed card; "
            "tapping centered Google Play button",
            label,
        )
        self.screenshot(f"{label}-center-link")
        for attempt in range(1, 3):
            self.tap_named("ad_play_center")
            result = self.wait_rewards_or_external(5)
            if result and ("RewardsActivity" in result or self.is_external_activity(result)):
                return result
            if "AppLovinFullscreenActivity" not in self.foreground():
                return result or self.foreground()
            if attempt == 1:
                time.sleep(0.6)

        # Hero Wars/King Shot end cards can leave a large green INSTALL/今すぐ
        # 遊ぶ CTA in the upper-left after the small pill was tapped.  The user
        # confirmed this safe route: tap the CTA, let Google Play open, return,
        # and then close the ad without installing anything.
        self.log.info("AppLovin %s: trying upper-left INSTALL CTA", label)
        self.tap_named("ad_install_top_left")
        result = self.wait_rewards_or_external(8)
        if result and ("RewardsActivity" in result or self.is_external_activity(result)):
            return result
        if "AppLovinFullscreenActivity" not in self.foreground():
            return result or self.foreground()
        return result or self.foreground()

    def finish_applovin_after_external(self, label: str) -> bool:
        """Close the ad after returning from Google Play/browser."""
        if self.wait_activity(("RewardsActivity",), 5):
            return True
        if "AppLovinFullscreenActivity" not in self.foreground():
            return False
        # On this Top Heroes variant the upper-right X is already visible as
        # soon as Google Play is closed.  Try the user's confirmed route first:
        # return from Play, then tap the X.  Older variants keep the end card
        # dimmed and need a neutral tap before the same X, so retain that as a
        # guarded fallback.
        self.log.info("AppLovin %s: tapping final close/reward control", label)
        self.tap_named("ad_top_right")
        if self.wait_activity(("RewardsActivity",), 8):
            return True
        if "AppLovinFullscreenActivity" not in self.foreground():
            return False
        self.log.info("AppLovin %s: tapping dimmed card before final close (fallback)", label)
        self.tap_named("ad_neutral")
        self.tap_named("ad_top_right")
        return bool(self.wait_activity(("RewardsActivity",), 8))

    def recover_rewards_after_ad_close(self, label: str) -> bool:
        """Re-open Rewards when an ad closes back to PixAI's MainActivity.

        Some AppLovin end cards finish the ad after the external round-trip and
        return to MainActivity instead of directly resuming RewardsActivity.
        That is a valid completion state; navigate back to Rewards so the
        caller can verify the counter rather than treating it as an ad error.
        """
        activity = self.foreground()
        if "RewardsActivity" in activity:
            return True
        if "MainActivity" not in activity:
            return False
        self.log.info(
            "AppLovin %s closed to MainActivity; reopening Rewards for verification",
            label,
        )
        self.enter_rewards()
        return "RewardsActivity" in self.foreground()

    def handle_applovin_post_play(self) -> None:
        if "AppLovinFullscreenActivity" not in self.foreground():
            raise AutomationError("AppLovin post-external recovery was requested on another Activity")
        deadline = time.time() + self.cfg.applovin_post_play_timeout
        # The second external-link control is transient and only appears after
        # tapping the ad once the post-external wait has elapsed. Do not tap
        # during the first 45s.
        time.sleep(45)
        while time.time() < deadline:
            if "RewardsActivity" in self.foreground():
                return
            baseline = self.screenshot("applovin-before-transient-reveal")
            self.tap_named("ad_neutral")
            for _ in range(16):
                time.sleep(0.25)
                current = self.screenshot("applovin-transient-poll")
                # The compact circular play icon and the wider Play pill have
                # different footprints.  Use both exact bands and lower
                # thresholds so the circular icon (observed delta ~5-6) is not
                # lost among the animated ad background.
                icon_change, pill_change, icon_bright, pill_bright = self._applovin_play_signal(
                    baseline, current
                )
                # Both the compact circle and the wider pill contain the same
                # small ▶ glyph.  The surrounding app logo can make the wider
                # box bright even when no control exists, so require the
                # localized icon signal and use the pill values for logging
                # only.
                icon_visible = icon_change >= 4.5 and icon_bright >= 0.01
                if not icon_visible:
                    continue
                self.log.info(
                    "AppLovin transient upper-left Play control detected "
                    "(icon=%.1f/%.3f pill=%.1f/%.3f)",
                    icon_change,
                    icon_bright,
                    pill_change,
                    pill_bright,
                )
                second = self.open_applovin_external_link("applovin-transient")
                if second and "RewardsActivity" in second:
                    return
                if second and self.is_external_activity(second):
                    self.handle_external_activity(second)
                    if self.finish_applovin_after_external("transient"):
                        return
                    if self.recover_rewards_after_ad_close("transient"):
                        return
                    if "AppLovinFullscreenActivity" in self.foreground():
                        # The second external round-trip can reveal a final X in the
                        # upper-right. The whole overlay is dimmed, making the
                        # low-contrast X unreliable for generic image scoring;
                        # its position is fixed in this observed format.
                        self.screenshot("applovin-final-close")
                        self.tap_named("ad_top_right")
                        if self.wait_activity(("RewardsActivity",), 8):
                            return
                        raise AutomationError("AppLovin final close control did not return to Rewards")
                    raise AutomationError("Unexpected Activity after AppLovin second external visit")
                break
            # Some end cards keep a fixed "Open Store" pill in the upper-left
            # instead of flashing a transient control.  The image-delta probe
            # above cannot distinguish that static pill from the ad background.
            # A single guarded tap is safe here: any external destination is
            # handled by the no-install return path below, while a miss simply
            # leaves us on the AppLovin activity for the next poll.
            self.log.info("AppLovin static top-left external-link fallback")
            second = self.open_applovin_external_link("applovin-static")
            if second and "RewardsActivity" in second:
                return
            if second and self.is_external_activity(second):
                self.handle_external_activity(second)
                if self.finish_applovin_after_external("static"):
                    return
                if self.recover_rewards_after_ad_close("static"):
                    return
                if "AppLovinFullscreenActivity" in self.foreground():
                    self.screenshot("applovin-static-final-close")
                    self.tap_named("ad_top_right")
                    if self.wait_activity(("RewardsActivity",), 8):
                        return
                    raise AutomationError("AppLovin static final close control did not return to Rewards")
                raise AutomationError("Unexpected Activity after AppLovin static external visit")
            time.sleep(8)
        self.screenshot("applovin-second-play-timeout")
        raise AutomationError("AppLovin second external-link control did not appear")

    def try_applovin_transient_play(self, baseline: Path, label: str) -> bool:
        """Catch a short-lived top-left external-link control after an ad tap."""
        for _ in range(16):
            time.sleep(0.25)
            current = self.screenshot(f"applovin-{label}-transient-poll")
            icon_change, pill_change, icon_bright, pill_bright = self._applovin_play_signal(
                baseline, current
            )
            icon_visible = icon_change >= 4.5 and icon_bright >= 0.01
            if not icon_visible:
                continue
            self.log.info(
                "AppLovin %s transient upper-left Play control detected "
                "(icon=%.1f/%.3f pill=%.1f/%.3f)",
                label,
                icon_change,
                icon_bright,
                pill_change,
                pill_bright,
            )
            result = self.open_applovin_external_link(f"applovin-{label}")
            if result and "RewardsActivity" in result:
                return True
            if not result or not self.is_external_activity(result):
                if "AppLovinFullscreenActivity" in self.foreground():
                    # A transient icon can vanish just after the screenshot;
                    # keep polling instead of treating one missed tap as a
                    # fatal ad failure.
                    self.log.info(
                        "AppLovin %s Play control was missed; continuing transient polling",
                        label,
                    )
                    continue
                raise AutomationError("AppLovin transient Play control did not open Google Play or a browser")
            self.handle_external_activity(result)
            if self.try_applovin_immediate_second_play(f"{label}-first"):
                return True
            if self.finish_applovin_after_external(label):
                return True
            if self.recover_rewards_after_ad_close(label):
                return True
            if "AppLovinFullscreenActivity" not in self.foreground():
                raise AutomationError("Unexpected Activity after AppLovin transient external visit")
            self.screenshot("applovin-transient-final-close")
            self.tap_named("ad_top_right")
            if self.wait_activity(("RewardsActivity",), 8):
                return True
            raise AutomationError("AppLovin transient final close did not return to Rewards")
        return False

    def try_applovin_immediate_second_play(self, label: str) -> bool:
        """Catch the short-lived second Play button immediately after Play returns.

        The Hero Wars end card can expose its second upper-left Google Play
        control for only a few seconds after the first Play-store round trip.
        Waiting for the older long-delay branch loses that control, so make a
        small guarded burst of taps before trying the generic close path.
        """
        # The control can disappear in well under a second. Use the same
        # short fixed-coordinate burst confirmed manually, instead of a long
        # wait that misses the window.
        for attempt in range(1, 13):
            self.log.info(
                "AppLovin %s: checking immediate upper-left Play (attempt %d/12)",
                label,
                attempt,
            )
            self.tap_named("ad_play_top_left")
            for _ in range(3):
                activity = self.foreground()
                if "RewardsActivity" in activity:
                    return True
                if self.is_external_activity(activity):
                    self.handle_external_activity(activity)
                    if self.finish_applovin_after_external(f"{label}-second"):
                        return True
                    if self.recover_rewards_after_ad_close(f"{label}-second"):
                        return True
                    return False
                time.sleep(0.1)
        return False

    def handle_applovin(self, started: float) -> None:
        self.log.info("AppLovin pattern: passive wait and reveal the next action")
        elapsed = time.time() - started
        if elapsed < 35:
            time.sleep(35 - elapsed)
        baseline = self.screenshot("applovin-before-reveal")
        self.tap_named("ad_neutral")
        # Some playable AppLovin ads flash a narrow external-link control in the
        # top-left immediately after any gameplay tap. Poll rapidly before the
        # older two-second reveal check so this short-lived branch is not lost.
        if self.try_applovin_transient_play(baseline, "initial"):
            return
        revealed = self.screenshot("applovin-revealed")
        left_score = self._corner_change(baseline, revealed, "left")
        right_score = self._corner_change(baseline, revealed, "right")
        self.log.info("AppLovin corner changes left=%.1f right=%.1f", left_score, right_score)
        result = None
        if max(left_score, right_score) >= 12:
            # Previously observed variant: an external-link control appears directly in a top corner.
            corner = "ad_top_left" if left_score > right_score else "ad_top_right"
            self.tap_named(corner)
        else:
            # Hero Wars/King Shot variant: the first actionable control is the
            # large upper-left INSTALL CTA.  If that card does not open an
            # external destination, fall back to the centered CTA used by
            # other AppLovin variants.
            self.tap_named("ad_install_top_left")
            result = self.wait_rewards_or_external(8)
            if not result and "AppLovinFullscreenActivity" in self.foreground():
                self.tap_named("ad_install_center")

        if not result:
            result = self.wait_rewards_or_external(8)
        if not result and "AppLovinFullscreenActivity" in self.foreground():
            self.tap_named("ad_install_bottom_right")
            result = self.wait_rewards_or_external(8)
        if not result and "AppLovinFullscreenActivity" in self.foreground():
            # Playable ads such as Top War expose a Retry/Continue button near
            # the lower center; tapping it flashes the same transient Play pill.
            retry_baseline = self.screenshot("applovin-before-retry")
            self.tap_named("ad_retry_center")
            if self.try_applovin_transient_play(retry_baseline, "retry"):
                return
        if result and "RewardsActivity" in result:
            return
        if not result or not self.is_external_activity(result):
            self.screenshot("applovin-first-play-not-found")
            raise AutomationError("AppLovin did not reach Google Play or a browser after the revealed action")

        # Some AppLovin variants require a first external visit, a long wait
        # after returning, and then a second link button in the top-left corner.
        self.handle_external_activity(result)
        if self.wait_activity(("RewardsActivity",), 5):
            return
        if "AppLovinFullscreenActivity" not in self.foreground():
            self.screenshot("applovin-unexpected-after-first-play")
            raise AutomationError("AppLovin did not resume after the first external visit")

        # Hero Wars can show the second upper-left Play button only briefly
        # after returning from the first Google Play visit.  Catch it before
        # the older direct-X and delayed-recovery branches.
        if self.try_applovin_immediate_second_play("first"):
            return

        # The common Top Heroes flow ends immediately after the first Play
        # round: return from Google Play and close the upper-right X.  Only use
        # the long second-link recovery when that direct close does not finish.
        if self.finish_applovin_after_external("first"):
            return
        if self.recover_rewards_after_ad_close("first"):
            return
        if "AppLovinFullscreenActivity" not in self.foreground():
            raise AutomationError("AppLovin did not remain active after first close attempt")

        self.handle_applovin_post_play()

    def handle_ad(self) -> None:
        started = time.time()
        last_activity = ""
        while time.time() - started < self.cfg.ad_timeout:
            activity = self.foreground()
            if activity != last_activity:
                self.log.info("Ad state: %s", activity)
                self.screenshot("state-change")
                last_activity = activity

            if "RewardsActivity" in activity:
                return
            if self.is_external_activity(activity):
                self.handle_external_activity(activity)
                continue
            if "TTLandingPageActivity" in activity:
                if self.tap_visible_close_priority("close-priority-landing"):
                    time.sleep(1)
                    continue
                self.back("return from ByteDance landing page")
                continue
            if "AppLovinFullscreenActivity" in activity:
                if self.tap_visible_close_priority("close-priority-applovin"):
                    time.sleep(1)
                    if "RewardsActivity" in self.foreground():
                        return
                    continue
                self.handle_applovin(started)
                continue
            if (
                "TTRewardExpressVideoActivity" in activity
                or "TTRewardVideoActivity" in activity
                or "com.google.android.gms.ads.AdActivity" in activity
                or "com.google.android.libraries.ads.mobile.sdk.common.AdActivity" in activity
            ):
                # Native SDK controls are the safest close signal. Check the
                # accessibility tree first so a feedback-modal X (which can be
                # below the top edge) wins over any CTA or corner heuristic.
                if self.tap_visible_close_priority():
                    time.sleep(1)
                    if "RewardsActivity" in self.foreground():
                        return
                    if self.is_external_activity(self.foreground()):
                        self.handle_external_activity()
                    continue
                # WebView ads expose no useful UI nodes. Poll for a real X
                # shape instead of tapping a corner by time.
                shot = self.screenshot("ad-poll")
                corner = self.detect_corner_cross(shot)
                if corner:
                    self.log.info("Detected close control: %s", corner)
                    self.tap_named(corner)
                    time.sleep(2)
                    if "RewardsActivity" in self.foreground():
                        return
                    if self.is_external_activity(self.foreground()):
                        self.handle_external_activity()
                else:
                    time.sleep(0.75)
                continue

            self.screenshot("unknown-ad-state")
            raise AutomationError(f"Unknown foreground activity during ad: {activity}")

        self.screenshot("ad-timeout")
        raise AutomationError("Ad did not finish before timeout")

    def start_one_ad(self) -> bool:
        self.tap_named("watch_ad")
        activity = self.wait_activity(
            (
                "TTRewardExpressVideoActivity",
                "TTRewardVideoActivity",
                "com.google.android.gms.ads.AdActivity",
                "com.google.android.libraries.ads.mobile.sdk.common.AdActivity",
                "com.android.vending",
                "AppLovinFullscreenActivity",
            ),
            self.cfg.ad_start_timeout,
        )
        if not activity:
            self.log.warning("Ad did not start; cooldown/inventory delay suspected")
            self.screenshot("ad-did-not-start")
            return False
        self.handle_ad()
        return True

    def return_to_main_and_cooldown(self) -> None:
        if "RewardsActivity" in self.foreground():
            self.back("return to My Page between rewarded ads")
        self.log.info("Cooldown: %s seconds", self.cfg.cooldown_seconds)
        time.sleep(self.cfg.cooldown_seconds)

    def run(self) -> None:
        self.check_environment()
        self.ensure_emulator()
        if self.dry_run:
            self.log.info("Dry run complete; no UI actions performed")
            return
        self.start_pixai()
        self.enter_rewards()
        self.claim_daily_if_available()

        retries = 0
        while True:
            before_progress = self.ad_progress()
            if before_progress is None:
                self.screenshot("ad-count-unreadable")
                raise AutomationError("Could not read rewarded-ad count")
            before, _displayed_limit = before_progress
            # PixAI can briefly expose a stale per-day denominator (for
            # example 8) before refreshing to the normal 10-ad allowance.
            # The user-confirmed operating limit is 10; use the numerator
            # only and ignore that transient denominator.
            daily_limit = 10
            self.last_reward_count = before
            self.log.info("Rewarded ads used: %d/%d", before, daily_limit)
            if before >= daily_limit:
                self.log.info("All rewarded ads are complete")
                return

            if not self.start_one_ad():
                retries += 1
                if retries > self.cfg.max_start_retries:
                    raise AutomationError("Ad start retry limit reached")
                self.back("return to My Page after failed ad start")
                time.sleep(self.cfg.cooldown_seconds)
                self.enter_rewards()
                continue

            retries = 0
            if not self.wait_activity(("RewardsActivity",), 10):
                self.screenshot("reward-return-unverified")
                raise AutomationError("PixAI did not return to Rewards after ad")
            time.sleep(3)
            after_progress = self.ad_progress()
            if after_progress is None:
                self.screenshot("reward-not-incremented")
                raise AutomationError(f"Reward count disappeared after ad: before={before}/{daily_limit}")
            after, _after_displayed_limit = after_progress
            if after <= before:
                self.screenshot("reward-not-incremented")
                raise AutomationError(
                    f"Reward was not verified: before={before}/{daily_limit}, "
                    f"after={after}/{daily_limit}"
                )
            self.log.info(
                "Reward verified: %d/%d -> %d/%d",
                before,
                daily_limit,
                after,
                daily_limit,
            )
            self.last_reward_count = after
            if after >= daily_limit:
                self.log.info("All rewarded ads are complete")
                return
            self.return_to_main_and_cooldown()
            self.enter_rewards()


def configure_logging(run_log: Path | None = None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if run_log:
        handlers.append(logging.FileHandler(run_log, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )


def cleanup_log_images(
    log_root: Path,
    *,
    success_image_retention_days: int,
    failure_image_retention_days: int,
    remove_success_poll_images: bool,
) -> tuple[int, int, int]:
    """Remove expired diagnostic PNGs while keeping run.log and XML evidence.

    A successful run is identified by its completion marker.  Its frequent
    ``*-poll.png`` captures are no longer needed after the run and are removed
    immediately; the remaining PNGs are kept for the configured success
    window.  Non-successful runs keep all PNGs for the longer failure window so
    that safe stops remain diagnosable.  The cleanup is best-effort: one locked
    or already-removed file must not make a reward run fail.
    """
    if not log_root.exists():
        return 0, 0, 0

    now = datetime.now()
    removed_files = 0
    removed_bytes = 0
    affected_runs: set[str] = set()

    for run_dir in log_root.iterdir():
        if not run_dir.is_dir():
            continue
        run_log = run_dir / "run.log"
        try:
            log_text = run_log.read_text(encoding="utf-8", errors="replace") if run_log.exists() else ""
        except OSError:
            log_text = ""
        successful = "All rewarded ads are complete" in log_text

        try:
            run_stamp = datetime.strptime(run_dir.name, "%Y%m%d-%H%M%S")
        except ValueError:
            try:
                run_stamp = datetime.fromtimestamp(run_dir.stat().st_mtime)
            except OSError:
                continue
        age_days = max(0.0, (now - run_stamp).total_seconds() / 86400)
        retention_days = (
            success_image_retention_days if successful else failure_image_retention_days
        )
        expired = age_days >= retention_days

        try:
            png_files = list(run_dir.glob("*.png"))
        except OSError:
            continue
        if not png_files:
            continue

        if expired:
            candidates = png_files
        elif successful and remove_success_poll_images:
            candidates = [p for p in png_files if "-poll" in p.stem.casefold()]
        else:
            candidates = []

        for image_path in candidates:
            try:
                size = image_path.stat().st_size
                image_path.unlink()
            except OSError:
                continue
            removed_files += 1
            removed_bytes += size
            affected_runs.add(run_dir.name)

    return removed_files, removed_bytes, len(affected_runs)


def run_attempt(config: Config, args: argparse.Namespace, attempt_number: int) -> AttemptOutcome:
    """Run one complete attempt and always close MuMu before returning."""
    automation = PixAIAutomation(config, dry_run=args.check or args.dry_run)
    root_logger = logging.getLogger()
    file_handler = logging.FileHandler(automation.run_dir / "run.log", encoding="utf-8")
    root_logger.addHandler(file_handler)
    exit_code = 1
    failure_reason: str | None = None
    if attempt_number > 1:
        automation.log.info("Resume attempt %d: starting from the current PixAI reward count", attempt_number)
    try:
        if args.resume_applovin_after_play:
            automation.check_environment()
            automation.ensure_emulator()
            if automation.finish_applovin_after_external("resume"):
                exit_code = 0
            else:
                automation.handle_applovin_post_play()
                exit_code = 0
        else:
            automation.run()
            exit_code = 0
    except (AutomationError, subprocess.TimeoutExpired, json.JSONDecodeError, ET.ParseError) as exc:
        failure_reason = str(exc)
        automation.log.error("Stopped safely: %s", exc)
        try:
            if not automation.dry_run:
                automation.screenshot("fatal")
        except Exception:
            pass
        exit_code = 1
    except Exception as exc:
        # Keep the same cleanup/recovery guarantees for an unexpected Python
        # or OS exception, while retaining the concrete exception type in the
        # run log for diagnosis.
        failure_reason = f"{type(exc).__name__}: {exc}"
        automation.log.error("Stopped safely: unexpected %s", failure_reason)
        try:
            if not automation.dry_run:
                automation.screenshot("fatal")
        except Exception:
            pass
        exit_code = 1
    finally:
        if (
            not automation.dry_run
            and automation.cfg.shutdown_mumu_after_run
            and (exit_code == 0 or automation.cfg.shutdown_on_failure)
        ):
            try:
                if not automation.shutdown_mumu() and exit_code == 0:
                    failure_reason = "MuMu shutdown verification failed after a successful reward run"
                    automation.log.error(failure_reason)
                    exit_code = 2
            except Exception as shutdown_error:
                failure_reason = f"MuMu shutdown failed unexpectedly: {shutdown_error}"
                automation.log.error(failure_reason)
                if exit_code == 0:
                    exit_code = 2
        # ``--check`` remains read-only.  Each real attempt cleans old
        # diagnostic images after its final screenshot has been written.
        if not automation.dry_run:
            try:
                removed_files, removed_bytes, affected_runs = cleanup_log_images(
                    ROOT / "logs",
                    success_image_retention_days=automation.cfg.success_image_retention_days,
                    failure_image_retention_days=automation.cfg.failure_image_retention_days,
                    remove_success_poll_images=automation.cfg.remove_success_poll_images,
                )
                if removed_files:
                    automation.log.info(
                        "Log cleanup: removed %d PNG files (%.1f MiB) from %d run(s)",
                        removed_files,
                        removed_bytes / (1024 * 1024),
                        affected_runs,
                    )
            except Exception as cleanup_error:
                automation.log.warning("Log cleanup skipped: %s", cleanup_error)
        root_logger.removeHandler(file_handler)
        file_handler.close()
    return AttemptOutcome(
        exit_code=exit_code,
        run_dir=automation.run_dir,
        last_reward_count=automation.last_reward_count,
        failure_reason=failure_reason,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="PixAI daily/rewarded-ad automation for MuMu")
    parser.add_argument("--check", action="store_true", help="Check dependencies without UI actions")
    parser.add_argument("--dry-run", action="store_true", help="Alias of --check")
    parser.add_argument(
        "--resume-applovin-after-play",
        action="store_true",
        help="Resume an AppLovin ad after returning from its first external visit",
    )
    args = parser.parse_args()

    config = Config.load(CONFIG_PATH)
    dry_run = args.check or args.dry_run
    configure_logging()
    max_resume_attempts = (
        max(0, int(config.max_resume_attempts))
        if config.resume_after_safe_stop and not dry_run
        else 0
    )
    attempt_limit = 1 + max_resume_attempts
    last_outcome: AttemptOutcome | None = None

    for attempt_number in range(1, attempt_limit + 1):
        outcome = run_attempt(config, args, attempt_number)
        last_outcome = outcome
        if outcome.exit_code == 0:
            return 0

        # A safe stop below 10/10 is recoverable: the next attempt launches a
        # fresh MuMu lifecycle and lets ``run()`` read the persisted PixAI
        # counter before continuing.  A cleanup-only failure after 10/10 is
        # not retried because the reward work is already complete.
        reason = (outcome.failure_reason or "").casefold()
        non_retryable_markers = (
            "mumu",
            "adb",
            "virtualbox",
            "vm ",
            "environment",
            "required binary",
            "command failed",
            "executionpolicy",
        )
        retryable_reward_stop = not any(marker in reason for marker in non_retryable_markers)
        can_resume = (
            config.resume_after_safe_stop
            and not dry_run
            and outcome.exit_code == 1
            and (outcome.last_reward_count is None or outcome.last_reward_count < 10)
            and retryable_reward_stop
            and attempt_number < attempt_limit
        )
        if not can_resume:
            break

        next_attempt = attempt_number + 1
        logging.getLogger("pixai_auto").warning(
            "Safe stop before 10/10 (last=%s/10, reason=%s); resuming attempt %d/%d",
            outcome.last_reward_count if outcome.last_reward_count is not None else "unknown",
            outcome.failure_reason or "unknown",
            next_attempt,
            attempt_limit,
        )
        delay = max(0, int(config.resume_delay_seconds))
        if delay:
            time.sleep(delay)

    if last_outcome is None:
        return 1
    return last_outcome.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
