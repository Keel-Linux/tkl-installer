"""The reboot at the end of the install, with the live medium gone.

The installer asks the operator to remove the live medium, then reboots.
The live root file system is a squashfs on that medium. With the medium
out, each read of a file that is not in the page cache fails with EIO.
The reboot of systemd reads two programs: ``reboot`` (systemctl), and at
its end ``systemd-shutdown``, which PID 1 executes. When that exec failed,
PID 1 stopped with "Failed to execute shutdown binary" and the machine
stayed in the live system (NodeBB ISO, VM 9612 on BR2, 2026-12-03).
``reboot`` gave 0 before this, so its exit code tells nothing.

After the eject, the installer must run no program and open no file: it
syncs and writes "b" to /proc/sysrq-trigger, which it opened before the
eject. No program runs and no machine reboots here: run, the trigger file
and the mount table are stand-ins.
"""

from __future__ import annotations

import importlib
import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

if "dialog" not in sys.modules:
    _stub = types.ModuleType("dialog")
    _stub.Dialog = mock.MagicMock  # type: ignore[attr-defined]
    sys.modules["dialog"] = _stub

installer = importlib.import_module("tkl_installer.installer")
runner = importlib.import_module("tkl_installer.runner")

TARGET = "/mnt/target"
LIVE_MOUNTS = (
    "/dev/sr0 /run/live/medium iso9660 ro 0 0\n"
    "/dev/loop0 /run/live/rootfs/10root.squashfs squashfs ro 0 0\n"
)
TARGET_MOUNTS = (
    "/dev/mapper/turnkey-root /mnt/target ext4 rw 0 0\n"
    "/dev/vda1 /mnt/target/boot ext2 rw 0 0\n"
)


class RebootWithoutMedium(unittest.TestCase):
    """reboot_without_medium(): eject, prompt, then the kernel reboots."""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.trigger = os.path.join(self.dir.name, "sysrq-trigger")
        self.gone = os.path.join(self.dir.name, "sysrq-trigger.gone")
        self.mounts = os.path.join(self.dir.name, "mounts")
        open(self.trigger, "w").close()
        self.write_mounts(LIVE_MOUNTS)
        self.events: list[str] = []
        self.patch(installer, "SYSRQ_TRIGGER", self.trigger)
        self.patch(installer, "PROC_MOUNTS", self.mounts)
        self.patch(installer, "glob", lambda pattern: ["/dev/sr0"])
        self.patch(runner, "DRY_RUN", False)
        self.sync = self.patch(installer.os, "sync")
        self.sync.side_effect = lambda: self.events.append("sync")
        self.run = self.patch(installer, "run")
        self.run.side_effect = self.fake_run
        self.popen = self.patch(subprocess, "Popen")
        self.popen.side_effect = AssertionError("a program ran")
        self.lock = self.patch(installer, "_lock_in_memory")
        self.lock.side_effect = lambda: self.events.append("lock") or True
        self.out = io.StringIO()

    def patch(self, target: object, name: str, value: object = None) -> mock.MagicMock:
        patcher = (
            mock.patch.object(target, name)
            if value is None
            else mock.patch.object(target, name, value)
        )
        patched = patcher.start()
        self.addCleanup(patcher.stop)
        return patched

    def write_mounts(self, text: str) -> None:
        with open(self.mounts, "w", encoding="ascii") as handle:
            handle.write(text)

    def fake_run(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        self.events.append("run " + " ".join(cmd))
        if cmd[0] == "eject":
            # the medium is gone: from now on no file can be opened, so
            # the trigger must be open already
            os.rename(self.trigger, self.gone)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def ask(self) -> str:
        self.events.append("ask")
        return ""

    def written(self) -> str:
        path = self.gone if os.path.exists(self.gone) else self.trigger
        with open(path, encoding="ascii") as handle:
            return handle.read()

    def reboot(self) -> bool:
        return installer.reboot_without_medium(TARGET, ask=self.ask, out=self.out)

    def test_the_kernel_reboots_when_the_operator_presses_enter(self) -> None:
        self.assertTrue(self.reboot())
        self.assertEqual(self.written(), "b")
        self.assertIn("REMOVE the live installation medium", self.out.getvalue())

    def test_no_program_runs_after_the_eject(self) -> None:
        self.reboot()
        ejected = self.events.index("run eject /dev/sr0")
        after = self.events[ejected + 1 :]
        self.assertEqual(after, ["ask", "sync"])
        self.popen.assert_not_called()

    def test_the_installer_is_locked_in_memory_before_the_eject(self) -> None:
        self.reboot()
        self.assertLess(
            self.events.index("lock"),
            self.events.index("run eject /dev/sr0"),
        )

    def test_the_eject_comes_before_the_prompt(self) -> None:
        self.reboot()
        self.assertLess(
            self.events.index("run eject /dev/sr0"),
            self.events.index("ask"),
        )

    def test_end_of_input_also_reboots(self) -> None:
        def closed() -> str:
            raise EOFError

        self.assertTrue(installer.reboot_without_medium(TARGET, ask=closed, out=self.out))
        self.assertEqual(self.written(), "b")

    def test_a_dry_run_does_not_reboot(self) -> None:
        self.patch(runner, "DRY_RUN", True)
        self.assertTrue(self.reboot())
        self.assertEqual(self.written(), "")

    def test_a_target_left_mounted_is_unmounted_first(self) -> None:
        self.write_mounts(LIVE_MOUNTS + TARGET_MOUNTS)

        def unmount(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            if cmd[0] == "umount":
                self.write_mounts(LIVE_MOUNTS)
            return self.fake_run(cmd, **kwargs)

        self.run.side_effect = unmount
        self.assertTrue(self.reboot())
        self.assertEqual(self.events[0], "run umount --recursive " + TARGET)
        self.assertEqual(self.written(), "b")

    def test_a_target_that_stays_mounted_stops_the_reboot(self) -> None:
        self.write_mounts(LIVE_MOUNTS + TARGET_MOUNTS)
        with self.assertLogs(installer.log, "ERROR") as logs:
            self.assertFalse(self.reboot())
        self.assertIn("still mounted", logs.output[0])
        self.assertNotIn("run eject /dev/sr0", self.events)
        self.assertEqual(self.written(), "")


class LockInMemory(unittest.TestCase):
    """_lock_in_memory(): mlockall, and a failure is only a warning."""

    def test_the_pages_are_locked(self) -> None:
        libc = mock.MagicMock()
        libc.mlockall.return_value = 0
        with mock.patch("ctypes.CDLL", return_value=libc):
            self.assertTrue(installer._lock_in_memory())
        libc.mlockall.assert_called_once_with(installer.MCL_CURRENT)

    def test_a_failed_lock_gives_a_warning(self) -> None:
        libc = mock.MagicMock()
        libc.mlockall.return_value = -1
        with (
            mock.patch("ctypes.CDLL", return_value=libc),
            self.assertLogs(installer.log, "WARNING"),
        ):
            self.assertFalse(installer._lock_in_memory())


class RebootNow(unittest.TestCase):
    """reboot_now(): the kernel reboots, and no reboot program runs."""

    def test_the_kernel_reboots_also_when_a_reboot_program_would_work(self) -> None:
        done = subprocess.CompletedProcess(["reboot"], 0)
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        with (
            mock.patch.object(installer, "run", return_value=done) as run,
            mock.patch.object(installer.os, "sync") as sync,
            mock.patch.object(runner, "DRY_RUN", False),
        ):
            installer.reboot_now(write)
        os.close(write)
        self.assertEqual(os.read(read, 8), b"b")
        run.assert_not_called()
        sync.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
