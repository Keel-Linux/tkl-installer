"""Rootfs unpacking, bootloader installation, and post-install steps."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import sys
import time
from collections.abc import Callable
from glob import glob
from os.path import dirname, isfile, join
from typing import Any, TextIO

from .config import PartitionScheme  # noqa: TC001
from . import runner
from .partitioner import _dev_path
from .runner import RunError, run, run_output

log = logging.getLogger(__name__)


def find_squashfs(file_path: str = "", strict: bool = False) -> str:
    """Locate the rootfs squashfs file and return its absolute path.

    Search order (unless ``strict=True`` with a ``file_path``):

    1. ``file_path`` argument, if given.
    2. The default TKL location
       (``/run/live/medium/live/10root.squashfs``).
    3. A range of common Debian-live paths.
    4. Any ``*.squashfs`` file mounted under ``/run``, ``/lib``, or
       ``/live`` as listed in ``/proc/mounts``.

    The first match is returned.

    Args:
        file_path (str): Explicit path to check first.  Does not require
            a ``.squashfs`` extension.  Defaults to ``""``.
        strict (bool): Only meaningful when ``file_path`` is set.  If
            ``True``, raise ``FileNotFoundError`` immediately when
            ``file_path`` does not exist rather than falling back to the
            search paths.  Defaults to ``False``.

    Returns:
        str: Absolute path to the squashfs file found.

    Raises:
        FileNotFoundError: If no squashfs file can be located, or if
            ``strict=True`` and ``file_path`` does not exist.

    """
    if file_path and strict:
        if not isfile(file_path):
            raise FileNotFoundError(
                f"Squashfs file not found: {file_path} (strict=True)",
            )
        log.info("Found squashfs at: %s", file_path)
        return file_path

    candidates = []
    if file_path:
        candidates.append(file_path)

    candidates.extend(
        [
            "/run/live/medium/live/10root.squashfs",
            "/run/live/medium/live/filesystem.squashfs",
            "/lib/live/mount/medium/live/filesystem.squashfs",
            "/cdrom/live/filesystem.squashfs",
            "/run/initramfs/live/filesystem.squashfs",
            "/live/image/live/filesystem.squashfs",
        ],
    )

    try:
        with open("/proc/mounts") as fob:
            for line in fob:
                parts = line.split()
                if len(parts) >= 2:
                    mount = parts[1]
                    if (
                        mount.endswith(".squashfs")
                        and mount.startswith("/")
                        and len(mount.split("/")) > 1
                        and mount.split("/")[1] in ("run", "lib", "live")
                    ):
                        candidates.append(mount)
    except OSError:
        pass

    for c in candidates:
        if isfile(c):
            log.info("Found squashfs at: %s", c)
            return c

    raise FileNotFoundError(
        "Could not locate the rootfs squashfs file. "
        "Please specify its path with --squashfs or in the config file.",
    )


def unpack_rootfs(squashfs_path: str, target: str) -> None:
    """Unpack a squashfs image directly into a target directory.

    Uses ``unsquashfs -dest`` so the content lands directly in ``target``
    rather than in a ``squashfs-root`` subdirectory.

    Args:
        squashfs_path (str): Path to the squashfs file.
        target (str): Destination directory; created if it does not
            exist.

    Raises:
        FileNotFoundError: If ``squashfs_path`` does not exist.

    """
    if not isfile(squashfs_path):
        raise FileNotFoundError(f"squashfs not found: {squashfs_path}")

    os.makedirs(target, exist_ok=True)
    log.info("Unpacking %s -> %s", squashfs_path, target)
    run(
        ["unsquashfs", "-f", "-d", target, squashfs_path],
        destructive=True,
        timeout=3600,
        capture=False,
    )
    log.info("Rootfs unpacked.")


def _get_uuid(dev_path: str) -> str:
    """Return the filesystem UUID of a block device, or ``""`` on failure.

    Args:
        dev_path (str): Block device path - e.g. ``"/dev/sda1"``.

    Returns:
        str: UUID string, or ``""`` if ``blkid`` cannot determine one.

    """
    try:
        return run_output(
            ["blkid", "--match-tag", "UUID", "--output", "value", dev_path],
            check=False,
        )
    except RunError:
        return ""


def generate_fstab(scheme: PartitionScheme, target: str) -> None:
    """Write ``/etc/fstab`` into the target rootfs.

    Entries are sorted root-first then by mount-point depth.  Swap
    entries are appended last.  UUID-based references are used where
    available.

    Args:
        scheme (PartitionScheme): Resolved partition layout - see
            ``.config.PartitionScheme``.
        target (str): Path to the installed OS root - e.g.
            ``"/mnt/target"``.

    """
    fstab_path = join(target, "etc", "fstab")
    os.makedirs(dirname(fstab_path), exist_ok=True)

    lines = [
        "# /etc/fstab - generated by tkl-installer",
        "# <file system>  <mount point>  <type>  <options>  <dump>  <pass>",
        "",
    ]

    ordered = sorted(
        [p for p in scheme.partitions if p.mount not in ("", "swap")],
        key=lambda p: (len(p.mount), p.mount),
    )
    swaps = [p for p in scheme.partitions if p.is_swap()]

    for part in ordered + swaps:
        dev = _dev_path(part, scheme)
        uuid = _get_uuid(dev)
        spec = f"UUID={uuid}" if uuid else dev

        if part.is_swap():
            lines.append(f"{spec}  none  swap  sw  0  0")
        elif part.is_efi():
            lines.append(f"{spec}  {part.mount}  vfat  umask=0077  0  1")
        elif part.mount == "/":
            lines.append(f"{spec}  /  {part.fs}  errors=remount-ro  0  1")
        else:
            lines.append(f"{spec}  {part.mount}  {part.fs}  defaults  0  2")

    content = "\n".join(lines) + "\n"
    log.debug("fstab:\n%s", content)

    with open(fstab_path, "w") as fob:
        fob.write(content)
    log.info("Wrote fstab: %s", fstab_path)


def install_grub(scheme: PartitionScheme, target: str) -> None:
    """Install and configure GRUB inside the target rootfs chroot.

    Handles both UEFI (``grub-efi-amd64``) and legacy BIOS
    (``grub-pc``).  The appropriate GRUB package must already be
    installed in the rootfs for UEFI systems.

    Args:
        scheme (PartitionScheme): Resolved partition layout - see
            ``.config.PartitionScheme``.
        target (str): Path to the installed OS root - e.g.
            ``"/mnt/target"``.

    """
    disk = scheme.disk
    _bind_mounts(target)
    try:
        if scheme.uefi:
            _install_grub_uefi(target)
        else:
            _install_grub_bios(target, disk)
        _update_grub(target)
    finally:
        _unbind_mounts(target)


# The GRUB steps read the modules and write the boot sector or the EFI
# partition, and update-grub probes every disk. On BR2 (2026-11-09)
# grub-install took 26 s on an idle host, and the step failed on a busy host
# at the old limit of 120 s. On a VM disk throttled to 10 IOPS the GRUB
# steps took more than 120 s on the first try and 112 s again with a
# warm cache (evidence tkl-installer-grub-timeout). The
# limit only stops a command that hangs; it must not stop a slow one.
GRUB_TIMEOUT = 1800


def _chroot(
    target: str,
    cmd: list[str],
    timeout: int = 120,
    **kwargs: Any,  # noqa: ANN401
) -> None:
    """Run a command inside the target chroot, and log how long it took.

    Args:
        target (str): Chroot root path.
        cmd (list[str]): Command to run inside the chroot.
        timeout (int): Seconds before the command is stopped.
            Defaults to ``120``.
        **kwargs: Additional keyword arguments forwarded to ``run()``.

    """
    start = time.monotonic()
    try:
        run(
            ["chroot", target, *cmd],
            destructive=True,
            timeout=timeout,
            **kwargs,
        )
    finally:
        log.info(
            "chroot %s: %.1f s (limit %d s)",
            cmd[0],
            time.monotonic() - start,
            timeout,
        )


def _install_grub_uefi(target: str) -> None:
    """Install GRUB for UEFI inside the chroot.

    Args:
        target (str): Chroot root path.

    """
    log.info("Installing GRUB (EFI)")
    efi_dir = os.path.join(target, "boot", "efi")
    os.makedirs(efi_dir, exist_ok=True)
    _chroot(
        target,
        [
            "grub-install",
            "--target=x86_64-efi",
            "--efi-directory=/boot/efi",
            "--bootloader-id=debian",
            "--recheck",
        ],
        timeout=GRUB_TIMEOUT,
        capture=True,
    )


def _install_grub_bios(target: str, disk: str) -> None:
    """Install GRUB for legacy BIOS inside the chroot.

    Args:
        target (str): Chroot root path.
        disk (str): Target disk device path - e.g. ``"/dev/sda"``.

    """
    log.info("Installing GRUB (BIOS) to %s", disk)
    _chroot(
        target,
        [
            "grub-install",
            "--target=i386-pc",
            "--recheck",
            disk,
        ],
        timeout=GRUB_TIMEOUT,
        capture=True,
    )


def _update_grub(target: str) -> None:
    """Run ``update-grub`` inside the chroot.

    Args:
        target (str): Chroot root path.

    """
    log.info("Running update-grub")
    _chroot(target, ["update-grub"], timeout=GRUB_TIMEOUT, capture=True)


def _bind_mounts(target: str) -> None:
    """Bind required mount points into the chroot.

    Mount points are: ``/dev``, ``/proc``, ``/sys``, ``/run``, and ``devpts``.

    Args:
        target (str): Chroot root path.

    """
    for src, rel in [
        ("/dev", "dev"),
        ("/proc", "proc"),
        ("/sys", "sys"),
        ("/run", "run"),
    ]:
        dst = os.path.join(target, rel)
        os.makedirs(dst, exist_ok=True)
        run(["mount", "--bind", src, dst], destructive=True, check=False)
    devpts = os.path.join(target, "dev", "pts")
    os.makedirs(devpts, exist_ok=True)
    run(
        [
            "mount",
            "--types",
            "devpts",
            "devpts",
            devpts,
            "--options",
            "gid=5,mode=620",
        ],
        destructive=True,
        check=False,
    )


def _unbind_mounts(target: str) -> None:
    """Lazily unmount all bind mounts created by ``_bind_mounts``.

    Args:
        target (str): Chroot root path.

    """
    for rel in ["dev/pts", "dev", "proc", "sys", "run"]:
        mp = os.path.join(target, rel)
        run(["umount", "--lazy", mp], check=False, destructive=True)


def run_extra_commands(commands: list[str], target: str) -> None:
    """Run each command inside the chroot via ``/bin/bash -c``.

    Failures are logged as warnings but do not abort the install.

    Args:
        commands (list[str]): Shell commands to run - one per item.
        target (str): Chroot root path.

    """
    if not commands:
        return

    _bind_mounts(target)
    try:
        for cmd in commands:
            log.info("Extra command: %s", cmd)
            try:
                run(
                    ["chroot", target, "/bin/bash", "-c", cmd],
                    destructive=True,
                    timeout=300,
                    capture=True,
                )
            except RunError as e:
                log.warning("Extra command failed (continuing): %s", e)
    finally:
        _unbind_mounts(target)


def copy_installer_log(log_path: str, target: str) -> None:
    """Copy the installer log file into the installed system.

    Non-fatal: logs a warning on failure rather than aborting.

    Args:
        log_path (str): Path of the installer log file.
        target (str): Installed OS root path - e.g. ``"/mnt/target"``.

    """
    if not log_path or not os.path.isfile(log_path):
        log.warning("Installer log not found at %s - skipping copy.", log_path)
        return
    dest_dir = os.path.join(target, "var", "log")
    dest = os.path.join(dest_dir, "min-installer.log")
    try:
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copy2(log_path, dest)
        log.info("Installer log copied to %s", dest)
    except OSError as exc:
        log.warning("Could not copy installer log to target: %s", exc)


def prepare_live_media_for_reboot() -> None:
    """Attempt to unmount or eject live media so the system can reboot cleanly.

    Best-effort; non-fatal. Calls ``sync`` then attempts to eject any CD/DVD
    drives found under ``/dev/sr*``.
    """
    sync = run(["sync"], check=False, destructive=True)
    if sync.returncode != 0:
        log.error(
            "sync exited %d (%s)- filesystem buffers may not be flushed",
            sync.returncode,
            sync.stderr,
        )
    # We probably should also look for & eject USB drives here too?!
    sr_devs = glob("/dev/sr*")
    if not sr_devs:
        log.debug("No optical drives found - skipping eject")
        return
    for dev in sr_devs:
        eject = run(["eject", dev], check=False, destructive=True)
        if eject.returncode == 0:
            log.info("Ejected %s", dev)
        else:
            log.warning(
                "eject %s exited %d (%s)",
                dev,
                eject.returncode,
                eject.stderr,
            )


SYSRQ_TRIGGER = "/proc/sysrq-trigger"
PROC_MOUNTS = "/proc/mounts"
MEDIUM_PROMPT = (
    "Please REMOVE the live installation medium (USB/CD/DVD) now,\n"
    "    then press Enter to reboot.\n"
)


def _mounted_under(mount_root: str) -> list[str]:
    """Return the mount points at or below ``mount_root``."""
    root = mount_root.rstrip("/")
    try:
        with open(PROC_MOUNTS, encoding="utf-8") as handle:
            points = [line.split()[1] for line in handle if line.strip()]
    except OSError:
        return []
    return [p for p in points if p == root or p.startswith(root + "/")]


MCL_CURRENT = 1


def _lock_in_memory() -> bool:
    """Read in and lock all pages that this process maps now (mlockall).

    The program files of this process (python3, its libraries, the C
    library) are files of the live medium too. A page of them that the
    kernel dropped cannot come back after the eject. mlockall() reads
    each mapped page in while the medium is there, and keeps it.

    Returns:
        bool: ``True`` if the pages are locked.

    """
    try:
        import ctypes  # noqa: PLC0415 - only needed here, before the eject

        libc = ctypes.CDLL(None, use_errno=True)
        if libc.mlockall(MCL_CURRENT) != 0:
            raise OSError(ctypes.get_errno(), "mlockall failed")
    except (OSError, AttributeError) as exc:
        log.warning("Could not lock the installer in memory: %s", exc)
        return False
    return True


def reboot_without_medium(
    mount_root: str,
    ask: Callable[[], str] = input,
    out: TextIO | None = None,
) -> bool:
    """Eject the live medium, ask the operator to remove it, then reboot.

    The live root file system is a squashfs on the live medium. Once the
    medium is out, each read of a file that is not in the page cache fails
    with EIO. The reboot of systemd reads programs of the medium:
    ``reboot`` (VM 9367 on BR1, 2026-11-06: "OSError: [Errno 5]
    Input/output error: 'reboot'"), and at its end ``systemd-shutdown``,
    which PID 1 executes. When that exec failed, PID 1 stopped with
    "Failed to execute shutdown binary" and the machine stayed in the live
    system (VM 9612 on BR2, 2026-12-03). It is a race with the page cache:
    the install reads the full squashfs, and the memory that the install
    uses can push the pages of these programs out.

    Thus, after the eject, this function runs no program and opens no
    file: the trigger of the kernel's reboot is opened before the eject,
    the pages of this process are read in and locked (mlockall), the
    prompt is plain text (no dialog program), and the kernel reboots
    after a sync. The target must be unmounted before: when it stays
    mounted, the medium stays in and the function returns ``False``.

    Args:
        mount_root (str): Base path of the target - e.g. ``"/mnt/target"``.
        ask (Callable[[], str]): Waits for the operator's Enter.
        out (TextIO | None): Where the prompt goes; ``sys.stdout`` if
            ``None``.

    Returns:
        bool: ``False`` if the target stayed mounted and no reboot came.

    """
    out = out if out is not None else sys.stdout
    if _mounted_under(mount_root):
        run(["umount", "--recursive", mount_root], check=False, destructive=True)
        left = _mounted_under(mount_root)
        if left and not runner.DRY_RUN:
            log.error(
                "%s is still mounted (%s): the installer does not reboot",
                mount_root,
                ", ".join(left),
            )
            return False
    trigger = None if runner.DRY_RUN else os.open(SYSRQ_TRIGGER, os.O_WRONLY)
    try:
        if trigger is not None:
            _lock_in_memory()
        prepare_live_media_for_reboot()
        if out.isatty():
            out.write("\033[H\033[2J")
        out.write("\n\n    " + MEDIUM_PROMPT)
        out.flush()
        with contextlib.suppress(EOFError, KeyboardInterrupt):
            ask()
        reboot_now(trigger)
    finally:
        if trigger is not None:
            os.close(trigger)
    return True


def reboot_now(trigger: int | None) -> None:
    """Sync, then reboot by the kernel (SysRq b) with no program.

    Args:
        trigger (int | None): Open descriptor of /proc/sysrq-trigger;
            ``None`` in a dry run, which only logs.

    """
    os.sync()
    if trigger is None:
        log.info("[DRY-RUN] Would reboot (SysRq b)")
        return
    log.info("The kernel reboots (SysRq b)")
    os.write(trigger, b"b")
