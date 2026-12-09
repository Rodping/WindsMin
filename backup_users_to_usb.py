#!/usr/bin/env python3
import argparse
import errno
import hashlib
import json
import ntpath
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Generator, Iterator

try:
    from tqdm import tqdm
except ImportError:
    print("Missing dependency: tqdm")
    print("Install with: apt-get install python3-tqdm")
    sys.exit(1)


BOOT_PARTITION_MAX_SIZE = 3 * 1024**3
DATA_PARTITION_MIN_SIZE = 10 * 1024**3
SYS_BLOCK_PATH = Path("/sys/class/block")
SYS_TPM_PATH = Path("/sys/class/tpm")
DEV_PATH = Path("/dev")
BITLOCKER_FILESYSTEMS = {"bitlocker"}
WRITABLE_FILESYSTEMS = {
    "exfat",
    "vfat",
    "fat",
    "fat12",
    "fat16",
    "fat32",
    "ext2",
    "ext3",
    "ext4",
    "btrfs",
    "xfs",
}


@dataclass
class BackupSummary:
    file_count: int = 0
    total_bytes: int = 0

    def add_file(self, size: int) -> None:
        self.file_count += 1
        self.total_bytes += size


class SkipCurrentUser(Exception):
    pass


class BackupCancelled(Exception):
    pass


def raise_if_cancelled(cancel_event: threading.Event) -> None:
    if cancel_event.is_set():
        raise BackupCancelled


def run_in_background(
    task: Callable[[], None],
    cancel_event: threading.Event,
) -> None:
    errors: list[Exception] = []

    def run() -> None:
        try:
            task()
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=run, name="backup-worker")
    try:
        worker.start()
        while worker.is_alive():
            worker.join(timeout=0.1)
    except KeyboardInterrupt:
        cancel_event.set()
        print(
            "\nCtrl+C received; stopping the backup after the current filesystem operation...",
            file=sys.stderr,
            flush=True,
        )
        if worker.ident is not None:
            while worker.is_alive():
                try:
                    worker.join(timeout=0.1)
                except KeyboardInterrupt:
                    cancel_event.set()
        if errors and not isinstance(errors[0], BackupCancelled):
            raise RuntimeError(
                f"Backup failed while stopping: {errors[0]}"
            ) from errors[0]
        raise

    if errors:
        raise errors[0]


class TeeTextIO:
    def __init__(self, terminal, log_file) -> None:
        self.terminal = terminal
        self.log_file = log_file

    def write(self, text: str) -> int:
        self.terminal.write(text)
        self.log_file.write(text)
        return len(text)

    def flush(self) -> None:
        self.terminal.flush()
        self.log_file.flush()

    def isatty(self) -> bool:
        return self.terminal.isatty()

    def fileno(self) -> int:
        return self.terminal.fileno()

    @property
    def encoding(self):
        return self.terminal.encoding

    @property
    def errors(self):
        return self.terminal.errors


@contextmanager
def log_terminal_output(log_dir: Path) -> Generator[Path, None, None]:
    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = log_dir / f"backup_{timestamp}_{time.time_ns() % 1_000_000_000:09d}.log"
    with open(log_path, "x", encoding="utf-8", buffering=1) as log_file:
        stdout_tee = TeeTextIO(sys.stdout, log_file)
        stderr_tee = TeeTextIO(sys.stderr, log_file)
        with redirect_stdout(stdout_tee), redirect_stderr(stderr_tee):
            yield log_path


class CtrlSpaceSkipListener:
    def __init__(self) -> None:
        self.file_descriptor: int | None = None
        self.original_terminal_settings = None
        self.available = False
        self._stop_event = threading.Event()
        self._skip_event = threading.Event()
        self._state_lock = threading.Lock()
        self._active_user: tuple[str, str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._reader_error: OSError | ValueError | None = None

    def start(self) -> None:
        if not sys.stdin.isatty():
            return

        self.file_descriptor = sys.stdin.fileno()
        self.original_terminal_settings = termios.tcgetattr(self.file_descriptor)
        tty.setcbreak(self.file_descriptor)
        self.available = True
        self._reader_thread = threading.Thread(
            target=self._read_keys,
            name="ctrl-space-listener",
            daemon=True,
        )
        self._reader_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._reader_thread is not None:
            self._reader_thread.join()
            self._reader_thread = None
        if self.original_terminal_settings is not None:
            termios.tcsetattr(
                self.file_descriptor,
                termios.TCSADRAIN,
                self.original_terminal_settings,
            )
            self.original_terminal_settings = None

    def begin_user(self, identity: str, user_name: str) -> None:
        with self._state_lock:
            self._skip_event.clear()
            self._active_user = (identity, user_name)

    def end_user(self) -> None:
        with self._state_lock:
            self._active_user = None

    def skip_requested(self) -> bool:
        with self._state_lock:
            if self._reader_error is not None:
                raise RuntimeError(
                    "Could not monitor keyboard input for Ctrl+Space."
                ) from self._reader_error
        return self._skip_event.is_set()

    def _read_keys(self) -> None:
        if self.file_descriptor is None:
            return
        while not self._stop_event.is_set():
            try:
                readable, _, _ = select.select(
                    [self.file_descriptor],
                    [],
                    [],
                    0.1,
                )
            except InterruptedError:
                continue
            except (OSError, ValueError) as error:
                with self._state_lock:
                    self._reader_error = error
                return
            if not readable:
                continue
            try:
                key = os.read(self.file_descriptor, 1)
            except InterruptedError:
                continue
            except OSError as error:
                with self._state_lock:
                    self._reader_error = error
                return
            if not key:
                return
            if key == b"\x00":
                with self._state_lock:
                    if self._active_user is not None:
                        self._skip_event.set()


@contextmanager
def capture_ctrl_space() -> Generator[CtrlSpaceSkipListener, None, None]:
    listener = CtrlSpaceSkipListener()
    listener.start()
    try:
        yield listener
    finally:
        listener.stop()


def list_partitions() -> list[dict]:
    result = subprocess.run(
        [
            "lsblk",
            "--json",
            "--bytes",
            "--paths",
            "--output",
            "NAME,TYPE,PKNAME,RM,TRAN,SIZE,FSTYPE,UUID,MOUNTPOINTS,RO",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Could not inspect disks with lsblk: {result.stderr.strip()}")

    partitions = []

    def walk(devices: list[dict], parent: dict | None = None) -> None:
        for device in devices:
            if device.get("type") == "part":
                partition = dict(device)
                partition["_parent_name"] = device.get("pkname") or (
                    parent.get("name") if parent else None
                )
                partition["_parent_rm"] = parent.get("rm") if parent else device.get("rm")
                partition["_parent_tran"] = (
                    parent.get("tran") if parent else device.get("tran")
                )
                partitions.append(partition)
            walk(device.get("children", []), device)

    walk(json.loads(result.stdout).get("blockdevices", []))
    return partitions


def detect_bitlocker_partitions(partitions: list[dict]) -> list[dict]:
    detected = []
    for partition in partitions:
        filesystem = str(partition.get("fstype") or "").strip().casefold()
        if filesystem in BITLOCKER_FILESYSTEMS:
            detected.append(partition)
            continue
        if filesystem:
            continue

        try:
            result = subprocess.run(
                ["blkid", "-p", "-s", "TYPE", "-o", "value", partition["name"]],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(
                f"BitLocker probe timed out for {partition['name']}."
            ) from error
        except FileNotFoundError as error:
            raise RuntimeError(
                "The blkid utility is required for BitLocker detection. "
                "Install Debian's util-linux package and try again."
            ) from error

        if (
            result.returncode == 0
            and result.stdout.strip().casefold() in BITLOCKER_FILESYSTEMS
        ):
            partition["fstype"] = "BitLocker"
            detected.append(partition)
    return detected


def detect_tpm_devices(
    sys_tpm_path: Path = SYS_TPM_PATH,
    dev_path: Path = DEV_PATH,
) -> list[str]:
    devices = []
    for tpm_path in sorted(sys_tpm_path.glob("tpm[0-9]*")):
        if not re.fullmatch(r"tpm\d+", tpm_path.name):
            continue
        enabled_path = tpm_path / "device" / "enabled"
        if enabled_path.is_file():
            state = "enabled" if enabled_path.read_text(encoding="ascii").strip() == "1" else "disabled"
        else:
            state = "status unavailable"
        devices.append(f"{tpm_path.name} ({state})")

    if devices:
        return devices

    for device_path in sorted(dev_path.glob("tpm[0-9]*")):
        if re.fullmatch(r"tpm\d+", device_path.name):
            devices.append(f"{device_path}")
    return devices


def print_hardware_security_status(bitlocker_partitions: list[dict]) -> None:
    tpm_devices = detect_tpm_devices()
    if tpm_devices:
        print("TPM: Debian detected " + ", ".join(tpm_devices) + ".")
        print("     This does not confirm that BitLocker is using this TPM.")
    else:
        print(
            "TPM: No TPM interface detected by Debian. It may be absent, disabled "
            "in firmware, or unsupported by the running kernel."
        )

    if not bitlocker_partitions:
        print("BitLocker: No BitLocker volumes detected.")
        return

    warning = (
        "\n"
        + "!" * 76
        + "\n!!! BITLOCKER ENCRYPTION DETECTED - BACKUP CANNOT READ LOCKED FILES !!!\n"
        + "!" * 76
    )
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ:
        warning = f"\033[1;31m{warning}\033[0m"
    print(warning)
    for partition in bitlocker_partitions:
        print(f"  Encrypted volume: {partition['name']}")
    print(
        "Do not format or repair these volumes. Unlock them in Windows or with an "
        "authorized recovery method before attempting to back up their files."
    )
    print("The script will continue checking other readable volumes.\n")


def is_path_inside(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def find_script_partition(partitions: list[dict]) -> dict | None:
    script_directory = Path(__file__).resolve().parent
    matches = [
        (mountpoint, partition)
        for partition in partitions
        for mountpoint in get_mountpoints(partition)
        if is_path_inside(script_directory, mountpoint)
    ]
    if not matches:
        return None
    return max(matches, key=lambda match: len(str(match[0])))[1]


def is_removable_disk(partition: dict) -> bool:
    if str(partition.get("_parent_rm", "")).lower() in {"1", "true"}:
        return True
    if str(partition.get("_parent_tran", "")).lower() == "usb":
        return True

    parent_name = partition.get("_parent_name")
    if not parent_name:
        return False

    sysfs_device = SYS_BLOCK_PATH / Path(parent_name).name / "device"
    try:
        device_path = sysfs_device.resolve(strict=True)
    except OSError:
        return False

    return any(part.lower().startswith("usb") for part in device_path.parts)


def get_backup_partition(partitions: list[dict]) -> dict:
    script_partition = find_script_partition(partitions)

    if script_partition and is_removable_disk(script_partition):
        siblings = [
            partition
            for partition in partitions
            if partition.get("_parent_name") == script_partition.get("_parent_name")
            and partition.get("name") != script_partition.get("name")
            and partition.get("fstype") in WRITABLE_FILESYSTEMS
            and int(partition.get("size") or 0) >= DATA_PARTITION_MIN_SIZE
            and int(partition.get("size") or 0) > int(script_partition.get("size") or 0)
        ]
        if siblings:
            return max(siblings, key=lambda partition: int(partition.get("size") or 0))

    # Otherwise, identify a unique removable disk with a small FAT boot
    # partition and a larger writable partition.
    disks: dict[str, list[dict]] = {}
    for partition in partitions:
        parent = partition.get("_parent_name")
        if parent and is_removable_disk(partition):
            disks.setdefault(parent, []).append(partition)

    candidates = []
    for disk_partitions in disks.values():
        has_small_boot_partition = any(
            partition.get("fstype") in {"vfat", "fat", "fat12", "fat16", "fat32"}
            and int(partition.get("size") or 0) <= BOOT_PARTITION_MAX_SIZE
            for partition in disk_partitions
        )
        data_partitions = [
            partition
            for partition in disk_partitions
            if partition.get("fstype") in WRITABLE_FILESYSTEMS
            and int(partition.get("size") or 0) >= DATA_PARTITION_MIN_SIZE
        ]
        if has_small_boot_partition and data_partitions:
            candidates.append(
                max(data_partitions, key=lambda partition: int(partition.get("size") or 0))
            )

    if len(candidates) == 1:
        return candidates[0]

    if not candidates:
        raise RuntimeError(
            "Could not identify the backup partition. Expected a larger writable "
            "partition on a removable USB drive with a small FAT boot partition. "
            "No disk was changed."
        )
    raise RuntimeError(
        "More than one removable USB drive could be the backup target. "
        "Disconnect other removable drives and try again. No disk was changed."
    )


def is_mount_read_write(path: Path) -> bool:
    result = subprocess.run(
        ["findmnt", "--noheadings", "--output", "OPTIONS", "--target", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and "rw" in result.stdout.strip().split(",")


def resolve_backup_root(partitions: list[dict] | None = None) -> Path:
    if partitions is None:
        partitions = list_partitions()
    partition = get_backup_partition(partitions)
    device = partition["name"]
    if partition.get("fstype") == "vfat":
        print(
            "Warning: the backup partition uses FAT. If it is FAT32, individual "
            "files larger than 4 GB cannot be stored.",
            file=sys.stderr,
        )

    mounted_paths = get_mountpoints(partition)
    for mountpoint in mounted_paths:
        if is_mount_read_write(mountpoint) and os.access(mountpoint, os.W_OK):
            return mountpoint

    if mounted_paths:
        mountpoint = mounted_paths[0]
        raise RuntimeError(
            f"Backup partition {device} is mounted read-only at {mountpoint}. "
            "Remount it read-write and try again."
        )

    mountpoint = Path("/mnt") / f"windsmin-backup-{Path(device).name}"
    mountpoint.mkdir(parents=True, exist_ok=True)
    existing_mount = subprocess.run(
        [
            "findmnt",
            "--noheadings",
            "--output",
            "SOURCE",
            "--mountpoint",
            str(mountpoint),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if existing_mount.returncode == 0:
        raise RuntimeError(
            f"Mount path {mountpoint} is already in use by "
            f"{existing_mount.stdout.strip()}; refusing to write there."
        )

    filesystem = partition["fstype"]
    if filesystem in {"fat", "fat12", "fat16", "fat32"}:
        filesystem = "vfat"
    result = subprocess.run(
        ["mount", "-t", filesystem, "-o", "rw", device, str(mountpoint)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not mount backup partition {device} read-write: "
            f"{result.stderr.strip()}"
        )
    if not is_mount_read_write(mountpoint):
        raise RuntimeError(
            f"Backup partition {device} did not mount read-write at {mountpoint}."
        )
    return mountpoint


EXCLUDED_DIRS = {
    "AppData",
    "Windows",
    "Program Files",
    "ProgramData",
    "$Recycle.Bin",
    "All Users",
    "Default User",
    "Public",
}
APPLICATIONS_FREE_SPACE_RESERVE = 5 * 1024**3
COPY_CHUNK_SIZE = 1024**2
NTFS_FILESYSTEMS = {"ntfs", "ntfs3"}
MOUNTABLE_FILESYSTEMS = NTFS_FILESYSTEMS | {
    "exfat",
    "vfat",
    "fat",
    "ext2",
    "ext3",
    "ext4",
    "btrfs",
    "xfs",
}


@dataclass(frozen=True)
class UserVolume:
    device: str
    identity: str
    root: Path
    is_windows_installation: bool


@dataclass(frozen=True)
class BackupTreeRoot:
    source: Path
    destination: Path
    source_id: str
    progress_key_prefix: str
    report_path_prefix: Path
    label: str


def is_windows_root(path: Path) -> bool:
    return (path / "Windows").is_dir() and (path / "Users").is_dir()


def get_mountpoints(partition: dict) -> list[Path]:
    mountpoints = partition.get("mountpoints") or []
    if isinstance(mountpoints, str):
        mountpoints = [mountpoints]
    return [Path(path) for path in mountpoints if path]


def mount_partition_read_only(device: str, filesystem: str, mountpoint: str) -> None:
    mount_errors = []
    drivers = ("ntfs3", "ntfs-3g") if filesystem in NTFS_FILESYSTEMS else (filesystem,)
    for driver in drivers:
        result = subprocess.run(
            ["mount", "-t", driver, "-o", "ro", device, mountpoint],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            return
        mount_errors.append(f"{driver}: {result.stderr.strip()}")

    raise RuntimeError(
        f"Could not mount {device} read-only ({'; '.join(mount_errors)}). "
        "Check that the filesystem driver is installed and run with permission to mount."
    )


def unmount(mountpoint: str) -> None:
    result = subprocess.run(
        ["umount", mountpoint],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not unmount temporary Windows volume {mountpoint}: "
            f"{result.stderr.strip()}"
        )


def is_backup_volume(mountpoint: Path) -> bool:
    backup_path = USB.resolve()
    source_path = mountpoint.resolve()
    if backup_path == Path("/"):
        # Every mounted source path is below /, but it may be another device.
        return source_path == backup_path
    try:
        backup_path.relative_to(source_path)
        return True
    except ValueError:
        try:
            source_path.relative_to(backup_path)
            return True
        except ValueError:
            return False


@contextmanager
def find_user_volumes(
    partitions: list[dict] | None = None,
) -> Generator[list[UserVolume], None, None]:
    if partitions is None:
        partitions = list_partitions()
    temporary_mounts = []
    user_volumes = []
    seen_roots = set()
    mount_errors = []

    try:
        for partition in partitions:
            filesystem = (partition.get("fstype") or "").lower()
            if filesystem not in MOUNTABLE_FILESYSTEMS:
                continue

            device = partition.get("name", "unknown")
            mountpoints = get_mountpoints(partition)

            if not mountpoints:
                mountpoint = tempfile.mkdtemp(prefix="windows-source-")
                try:
                    mount_partition_read_only(device, filesystem, mountpoint)
                except RuntimeError as error:
                    os.rmdir(mountpoint)
                    mount_errors.append(str(error))
                    continue
                temporary_mounts.append(mountpoint)
                mountpoints = [Path(mountpoint)]

            for mountpoint in mountpoints:
                if is_backup_volume(mountpoint):
                    continue
                users_path = mountpoint / "Users"
                if not users_path.is_dir():
                    continue

                resolved_root = mountpoint.resolve()
                if resolved_root in seen_roots:
                    continue
                seen_roots.add(resolved_root)
                user_volumes.append(
                    UserVolume(
                        device=device,
                        identity=partition.get("uuid") or device,
                        root=mountpoint,
                        is_windows_installation=is_windows_root(mountpoint),
                    )
                )

        if not any(volume.is_windows_installation for volume in user_volumes):
            details = f" Mount errors: {'; '.join(mount_errors)}" if mount_errors else ""
            bitlocker_partitions = [
                partition
                for partition in partitions
                if str(partition.get("fstype") or "").casefold() in BITLOCKER_FILESYSTEMS
            ]
            if bitlocker_partitions:
                details += (
                    " BitLocker volumes were detected and cannot be read while locked: "
                    + ", ".join(partition["name"] for partition in bitlocker_partitions)
                    + "."
                )
            raise FileNotFoundError(
                "Could not find a Windows installation and Users folder on an "
                f"available disk partition.{details}"
            )

        volume_ids = [volume.identity for volume in user_volumes]
        if len(volume_ids) != len(set(volume_ids)):
            raise RuntimeError(
                "Two source partitions have the same filesystem UUID. "
                "Cannot safely separate backup progress for these disks."
            )

        yield user_volumes
    finally:
        cleanup_errors = []
        for mountpoint in reversed(temporary_mounts):
            try:
                unmount(mountpoint)
            except RuntimeError as error:
                cleanup_errors.append(error)
                continue
            os.rmdir(mountpoint)
        if cleanup_errors:
            raise RuntimeError(
                "Could not clean up temporary Windows mounts: "
                + "; ".join(str(error) for error in cleanup_errors)
            ) from cleanup_errors[0]


def sanitize_filename(value: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "_", value)
    return sanitized.strip("._") or "user"


def iter_real_user_dirs(users_root: Path) -> list[Path]:
    if not users_root.is_dir():
        return []

    user_dirs = []
    with os.scandir(users_root) as entries:
        for entry in entries:
            if entry.name in EXCLUDED_DIRS:
                continue
            if entry.is_dir(follow_symlinks=False):
                user_dirs.append(Path(entry.path))
    return sorted(user_dirs, key=lambda path: path.name.lower())


def write_directory_tree(
    current: Path,
    handle,
    summary: BackupSummary,
    prefix: str = "",
    skip_check: Callable[[], bool] | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    if cancel_event is not None:
        raise_if_cancelled(cancel_event)
    if skip_check is not None and skip_check():
        raise SkipCurrentUser

    with os.scandir(current) as scan:
        entries = sorted(
            (
                entry
                for entry in scan
                if entry.name not in EXCLUDED_DIRS and not entry.is_symlink()
            ),
            key=lambda entry: entry.name.lower(),
        )

    for index, entry in enumerate(entries):
        if cancel_event is not None:
            raise_if_cancelled(cancel_event)
        if skip_check is not None and skip_check():
            raise SkipCurrentUser
        connector = "└── " if index == len(entries) - 1 else "├── "
        handle.write(f"{prefix}{connector}{entry.name}\n")
        if entry.is_dir(follow_symlinks=False):
            next_prefix = prefix + ("    " if index == len(entries) - 1 else "│   ")
            write_directory_tree(
                entry,
                handle,
                summary,
                next_prefix,
                skip_check,
                cancel_event,
            )
        elif entry.is_file(follow_symlinks=False):
            summary.add_file(entry.stat(follow_symlinks=False).st_size)

    if skip_check is not None and skip_check():
        raise SkipCurrentUser
    if cancel_event is not None:
        raise_if_cancelled(cancel_event)


def save_directory_trees(
    volumes: list[UserVolume],
    out_dir: Path,
    skip_listener: CtrlSpaceSkipListener,
    skipped_users: set[tuple[str, str]],
    cancel_event: threading.Event,
) -> BackupSummary:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = BackupSummary()

    if skip_listener.available:
        print(
            "While a user tree is being scanned, press Ctrl+Space to skip that "
            "user's tree and file copy."
        )
    else:
        print(
            "Ctrl+Space skipping is unavailable because stdin is not an "
            "interactive terminal."
        )

    for volume in volumes:
        raise_if_cancelled(cancel_event)
        users_root = volume.root / "Users"
        for user_dir in iter_real_user_dirs(users_root):
            raise_if_cancelled(cancel_event)
            device_name = Path(volume.device).name or "unknown"
            file_name = f"{sanitize_filename(device_name)}_{user_dir.name}_tree.txt"
            tree_path = out_dir / file_name
            user_summary = BackupSummary()
            temp_fd, temp_name = tempfile.mkstemp(
                prefix=".windsmin-tree-",
                suffix=".partial",
                dir=out_dir,
            )
            temp_path = Path(temp_name)

            skip_listener.begin_user(volume.identity, user_dir.name)
            print(
                f"Now scanning user '{user_dir.name}'. "
                "Ctrl+Space skips this user's tree and file copy.",
                flush=True,
            )
            try:
                with os.fdopen(
                    temp_fd,
                    "w",
                    encoding="utf-8",
                    errors="ignore",
                ) as handle:
                    handle.write(f"{user_dir.name}\n")
                    write_directory_tree(
                        user_dir,
                        handle,
                        user_summary,
                        skip_check=skip_listener.skip_requested,
                        cancel_event=cancel_event,
                    )
                os.replace(temp_path, tree_path)
            except SkipCurrentUser:
                skipped_users.add((volume.identity, user_dir.name))
                print(
                    f"Skipped user '{user_dir.name}': no tree or files will be "
                    "copied for this user in this run."
                )
                continue
            finally:
                skip_listener.end_user()
                temp_path.unlink(missing_ok=True)

            summary.file_count += user_summary.file_count
            summary.total_bytes += user_summary.total_bytes
            print(f"Saved directory tree: {tree_path}")
    return summary


def get_backup_path(volume: UserVolume, windows_volume_count: int, dst: Path) -> Path:
    if volume.is_windows_installation and windows_volume_count == 1:
        return dst / "Users"
    device_name = Path(volume.device).name or "unknown"
    return dst / "OtherVolumes" / device_name / "Users"


def get_source_backup_dir(volumes: list[UserVolume], out_dir: Path) -> Path:
    source_ids = sorted(volume.identity for volume in volumes)
    fingerprint = hashlib.sha256("\n".join(source_ids).encode("utf-8")).hexdigest()[:12]
    return out_dir / f"source_{fingerprint}"


def load_completed_files(
    progress_file: Path,
    source_ids: list[str],
    cancel_event: threading.Event,
) -> dict[str, dict]:
    completed = {}
    with open(progress_file, encoding="utf-8") as handle:
        first_line = handle.readline()
        if not first_line:
            raise RuntimeError(f"Resume file is empty and cannot be read: {progress_file}")

        try:
            header = json.loads(first_line)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                f"Resume file has an invalid header: {progress_file}"
            ) from error

        if header.get("type") != "header" or header.get("source_ids") != source_ids:
            raise RuntimeError(
                "The saved progress belongs to a different source disk set. "
                "Refusing to resume it."
            )

        for line_number, line in enumerate(handle, start=2):
            raise_if_cancelled(cancel_event)
            try:
                record = json.loads(line)
            except json.JSONDecodeError as error:
                if not line.endswith("\n"):
                    print("Ignoring an incomplete final resume record.", file=sys.stderr)
                    continue
                raise RuntimeError(
                    f"Resume file contains invalid data on line {line_number}: "
                    f"{progress_file}"
                ) from error

            if record.get("type") == "file":
                try:
                    completed[record["path"]] = {
                        "size": record["size"],
                        "mtime_ns": record["mtime_ns"],
                    }
                except KeyError as error:
                    raise RuntimeError(
                        f"Resume file contains an incomplete record on line "
                        f"{line_number}."
                    ) from error
    return completed


def start_progress_file(progress_file: Path, volumes: list[UserVolume]) -> None:
    header = {
        "type": "header",
        "version": 1,
        "source_ids": sorted(volume.identity for volume in volumes),
        "sources": [
            {"device": volume.device, "identity": volume.identity}
            for volume in volumes
        ],
    }
    with open(progress_file, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(header, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


class ProgressJournal:
    """Write progress in durable batches after copied files are safely published."""

    CHECKPOINT_EVERY_FILES = 64

    def __init__(
        self,
        handle,
        cancel_event: threading.Event | None = None,
    ):
        self.handle = handle
        self.cancel_event = cancel_event
        self.pending_directories: set[Path] = set()
        self.pending_records = 0

    def record(
        self,
        relative_path: str,
        signature: dict[str, int],
        destination_directory: Path,
    ) -> None:
        record = {"type": "file", "path": relative_path, **signature}
        self.handle.write(json.dumps(record, sort_keys=True) + "\n")
        self.pending_directories.add(destination_directory)
        self.pending_records += 1
        if self.pending_records >= self.CHECKPOINT_EVERY_FILES:
            self.sync()

    def sync(self) -> None:
        for directory in self.pending_directories:
            if self.cancel_event is not None and self.cancel_event.is_set():
                break
            directory_fd = os.open(
                directory,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

        self.handle.flush()
        os.fsync(self.handle.fileno())
        self.pending_directories.clear()
        self.pending_records = 0


def ask_to_resume(progress_file: Path, volumes: list[UserVolume]) -> bool:
    print(f"Found saved backup progress: {progress_file.parent}")
    print(
        "Current source disks: "
        + ", ".join(f"{volume.device} (ID {volume.identity})" for volume in volumes)
    )
    try:
        answer = input("Reuse completed files and resume? [Y/n] ").strip().lower()
    except EOFError as error:
        raise RuntimeError(
            "An unfinished backup exists, but no interactive terminal is available. "
            "Run the script interactively to choose resume or restart."
        ) from error
    return answer not in {"n", "no"}


def has_existing_user_backup(volumes: list[UserVolume], dst: Path) -> bool:
    windows_volume_count = sum(volume.is_windows_installation for volume in volumes)
    return any(
        get_backup_path(volume, windows_volume_count, dst).is_dir()
        for volume in volumes
    )


def ask_to_reuse_existing_backup() -> bool:
    print("Existing user backup files were found without a resume index.")
    try:
        answer = input(
            "Reuse files matching source size and modification time? [Y/n] "
        ).strip().lower()
    except EOFError as error:
        raise RuntimeError(
            "Existing backup files were found, but no interactive terminal is "
            "available to choose whether to reuse them."
        ) from error
    return answer not in {"n", "no"}


def iter_backup_directories(
    users_root: Path,
    skipped_user_dirs: set[str] | None = None,
    excluded_dirs: set[str] | frozenset[str] = EXCLUDED_DIRS,
    cancel_event: threading.Event | None = None,
) -> Iterator[tuple[Path, list[os.DirEntry[str]], list[os.DirEntry[str]]]]:
    pending = [users_root]
    while pending:
        if cancel_event is not None:
            raise_if_cancelled(cancel_event)
        current_root = pending.pop()
        with os.scandir(current_root) as scan:
            entries = list(scan)

        directories = []
        files = []
        for entry in entries:
            if cancel_event is not None:
                raise_if_cancelled(cancel_event)
            if entry.name in excluded_dirs or entry.is_symlink():
                continue
            if (
                current_root == users_root
                and skipped_user_dirs is not None
                and entry.name in skipped_user_dirs
            ):
                continue
            if entry.is_dir(follow_symlinks=False):
                directories.append(entry)
            elif entry.is_file(follow_symlinks=False):
                files.append(entry)

        yield current_root, directories, files
        pending.extend(Path(entry.path) for entry in reversed(directories))


def get_application_backup_roots(
    volumes: list[UserVolume],
    dst: Path,
    skipped_users: set[tuple[str, str]],
) -> list[BackupTreeRoot]:
    windows_volumes = [volume for volume in volumes if volume.is_windows_installation]
    roots: list[BackupTreeRoot] = []

    for volume in windows_volumes:
        users_root = volume.root / "Users"
        users_dst = get_backup_path(volume, len(windows_volumes), dst)
        device_name = sanitize_filename(Path(volume.device).name or "unknown")

        for user_dir in iter_real_user_dirs(users_root):
            if (volume.identity, user_dir.name) in skipped_users:
                continue
            app_data = user_dir / "AppData"
            if app_data.is_dir() and not app_data.is_symlink():
                roots.append(
                    BackupTreeRoot(
                        source=app_data,
                        destination=users_dst / user_dir.name / "AppData",
                        source_id=volume.identity,
                        progress_key_prefix=(
                            f"{volume.identity}/{user_dir.name}/AppData"
                        ),
                        report_path_prefix=Path("Users") / user_dir.name / "AppData",
                        label=f"{user_dir.name}/AppData",
                    )
                )

        for directory_name in ("ProgramData", "Program Files", "Program Files (x86)"):
            app_directory = volume.root / directory_name
            if not app_directory.is_dir() or app_directory.is_symlink():
                continue
            roots.append(
                BackupTreeRoot(
                    source=app_directory,
                    destination=dst / "Applications" / device_name / directory_name,
                    source_id=volume.identity,
                    progress_key_prefix=(
                        f"{volume.identity}/Applications/{directory_name}"
                    ),
                    report_path_prefix=Path(directory_name),
                    label=f"{directory_name} ({volume.device})",
                )
            )

    return roots


def summarize_application_roots(
    roots: list[BackupTreeRoot],
    completed_files: dict[str, dict],
    cancel_event: threading.Event,
) -> tuple[BackupSummary, int]:
    summary = BackupSummary()
    net_additional_bytes = 0
    peak_additional_bytes = 0

    for root in roots:
        for _, _, files in iter_backup_directories(
            root.source,
            excluded_dirs=frozenset(),
            cancel_event=cancel_event,
        ):
            for file_entry in files:
                raise_if_cancelled(cancel_event)
                source_file = Path(file_entry.path)
                source_stat = file_entry.stat(follow_symlinks=False)
                relative_path = source_file.relative_to(root.source)
                destination = root.destination / relative_path
                progress_key = (
                    f"{root.progress_key_prefix}/{relative_path.as_posix()}"
                )
                signature = {
                    "size": source_stat.st_size,
                    "mtime_ns": source_stat.st_mtime_ns,
                }
                summary.add_file(source_stat.st_size)
                if (
                    completed_files.get(progress_key) == signature
                    and destination.is_file()
                    and destination.stat().st_size == source_stat.st_size
                ):
                    continue

                existing_size = (
                    destination.stat().st_size if destination.is_file() else 0
                )
                peak_additional_bytes = max(
                    peak_additional_bytes,
                    net_additional_bytes + source_stat.st_size,
                )
                net_additional_bytes += source_stat.st_size - existing_size

    return summary, peak_additional_bytes


def require_application_backup_space(destination: Path, required_bytes: int) -> None:
    free_bytes = shutil.disk_usage(destination).free
    required_with_reserve = required_bytes + APPLICATIONS_FREE_SPACE_RESERVE
    if free_bytes < required_with_reserve:
        raise RuntimeError(
            "The normal user backup is complete, but --apps was not started: "
            f"the application data needs up to {required_bytes / 1024**3:.2f} GiB "
            f"of additional space and at least 5 GiB must remain free. "
            f"Available now: {free_bytes / 1024**3:.2f} GiB."
        )


def copy_application_roots(
    roots: list[BackupTreeRoot],
    progress_file: Path,
    completed_files: dict[str, dict],
    total_bytes: int,
    shortcut_report: Path,
    cancel_event: threading.Event,
) -> None:
    shortcut_counts = {"resolved": 0, "unresolved": 0, "read_error": 0}
    print("Copying AppData and installed application folders...")

    with tqdm(
        total=total_bytes,
        desc="Copying apps",
        bar_format="{desc}: {percentage:3.0f}%",
        mininterval=0.1,
        miniters=1,
        dynamic_ncols=True,
    ) as pbar, open(progress_file, "a", encoding="utf-8") as progress_handle, open(
        shortcut_report,
        "a",
        encoding="utf-8",
    ) as shortcut_handle:
        journal = ProgressJournal(progress_handle, cancel_event)
        try:
            for root in roots:
                print(f"Copying {root.label}...")
                for current_root, directories, files in iter_backup_directories(
                    root.source,
                    excluded_dirs=frozenset(),
                    cancel_event=cancel_event,
                ):
                    relative_root = current_root.relative_to(root.source)
                    target_dir = root.destination / relative_root
                    target_dir.mkdir(parents=True, exist_ok=True)
                    for directory in directories:
                        (target_dir / directory.name).mkdir(exist_ok=True)

                    for file_entry in files:
                        raise_if_cancelled(cancel_event)
                        source_file = Path(file_entry.path)
                        source_stat = file_entry.stat(follow_symlinks=False)
                        relative_path = source_file.relative_to(root.source)
                        destination = root.destination / relative_path
                        progress_key = (
                            f"{root.progress_key_prefix}/{relative_path.as_posix()}"
                        )
                        signature = {
                            "size": source_stat.st_size,
                            "mtime_ns": source_stat.st_mtime_ns,
                        }

                        if source_file.suffix.casefold() == ".lnk":
                            status = save_shortcut_target(
                                shortcut_handle,
                                source_file,
                                root.source_id,
                                root.report_path_prefix / relative_path,
                            )
                            shortcut_counts[status] += 1

                        if (
                            completed_files.get(progress_key) == signature
                            and destination.is_file()
                            and destination.stat().st_size == signature["size"]
                        ):
                            pbar.update(signature["size"])
                            continue

                        copy_file_atomically(
                            source_file,
                            destination,
                            cancel_event,
                            pbar.update,
                        )
                        journal.record(progress_key, signature, destination.parent)
                        completed_files[progress_key] = signature
        finally:
            journal.sync()
            shortcut_handle.flush()
            os.fsync(shortcut_handle.fileno())
        pbar.refresh()
    print(
        "Application data copy complete. "
        f"Shortcut targets: {shortcut_counts['resolved']} resolved, "
        f"{shortcut_counts['unresolved']} unresolved, "
        f"{shortcut_counts['read_error']} read errors."
    )


def copy_file_atomically(
    source: Path,
    destination: Path,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[int], None] | None = None,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=".windsmin-copy-",
        suffix=".partial",
        dir=destination.parent,
    )
    os.close(file_descriptor)
    temporary_path = Path(temporary_name)
    try:
        with open(source, "rb") as source_file, open(temporary_path, "wb") as copied_file:
            use_sendfile = hasattr(os, "sendfile")
            while True:
                if cancel_event is not None:
                    raise_if_cancelled(cancel_event)
                if use_sendfile:
                    try:
                        copied_bytes = os.sendfile(
                            copied_file.fileno(),
                            source_file.fileno(),
                            None,
                            COPY_CHUNK_SIZE,
                        )
                    except InterruptedError:
                        continue
                    except OSError as error:
                        unsupported_errors = {
                            errno.EINVAL,
                            errno.ENOSYS,
                            errno.EXDEV,
                            errno.EOPNOTSUPP,
                            errno.ENOTSUP,
                            errno.EPERM,
                        }
                        if error.errno not in unsupported_errors:
                            raise
                        use_sendfile = False
                        continue
                    if not copied_bytes:
                        break
                else:
                    chunk = source_file.read(COPY_CHUNK_SIZE)
                    if not chunk:
                        break
                    copied_file.write(chunk)
                    copied_bytes = len(chunk)
                if progress_callback is not None:
                    progress_callback(copied_bytes)
            shutil.copystat(source, temporary_path, follow_symlinks=False)
            copied_file.flush()
            os.fsync(copied_file.fileno())
        if cancel_event is not None:
            raise_if_cancelled(cancel_event)
        os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)


def shortcut_target(data: bytes) -> str | None:
    if len(data) < 0x4C or data[:4] != b"\x4c\x00\x00\x00":
        return None

    flags = struct.unpack_from("<I", data, 0x14)[0]
    cursor = 0x4C
    if flags & 0x1:
        if cursor + 2 > len(data):
            return None
        cursor += 2 + struct.unpack_from("<H", data, cursor)[0]

    def read_null_terminated(offset: int, wide: bool) -> str | None:
        if offset <= 0 or offset >= len(data):
            return None
        terminator = b"\x00\x00" if wide else b"\x00"
        end = offset
        while end < len(data):
            if wide:
                end += 2
                if data[end - 2 : end] == terminator:
                    break
            else:
                if data[end : end + 1] == terminator:
                    break
                end += 1
        else:
            return None
        try:
            return data[offset : end - (len(terminator) if wide else 0)].decode(
                "utf-16le" if wide else "cp1252",
                errors="replace",
            )
        except UnicodeDecodeError:
            return None

    def link_info_string(base: int, offset: int, wide_offset: int) -> str | None:
        if not offset:
            return None
        if wide_offset and base + wide_offset + 2 <= len(data):
            value = read_null_terminated(base + wide_offset, True)
            if value is not None:
                return value
        return read_null_terminated(base + offset, False)

    if flags & 0x2 and cursor + 0x1C <= len(data):
        info_size, info_header_size = struct.unpack_from("<II", data, cursor)
        if info_size >= 0x1C and cursor + info_size <= len(data):
            _, local_offset, network_offset, suffix_offset = struct.unpack_from(
                "<IIII", data, cursor + 8
            )
            local_wide_offset = suffix_wide_offset = 0
            if info_header_size >= 0x24 and cursor + 0x24 <= len(data):
                local_wide_offset, suffix_wide_offset = struct.unpack_from(
                    "<II", data, cursor + 28
                )
            suffix = link_info_string(cursor, suffix_offset, suffix_wide_offset) or ""
            local_path = link_info_string(cursor, local_offset, local_wide_offset)
            if local_path:
                return ntpath.normpath(ntpath.join(local_path, suffix))

            if network_offset and cursor + network_offset + 0x14 <= len(data):
                network = cursor + network_offset
                network_size, = struct.unpack_from("<I", data, network)
                if network_size >= 0x14 and network + network_size <= len(data):
                    net_name_offset, = struct.unpack_from("<I", data, network + 8)
                    net_name_wide_offset = 0
                    if network_size >= 0x1C:
                        net_name_wide_offset, = struct.unpack_from(
                            "<I", data, network + 20
                        )
                    net_name = link_info_string(
                        network,
                        net_name_offset,
                        net_name_wide_offset,
                    )
                    if net_name:
                        return ntpath.normpath(ntpath.join(net_name, suffix))

    if flags & 0x80:
        encoding = "utf-16le"
        unit_size = 2
    else:
        encoding = "cp1252"
        unit_size = 1
    string_flags = (
        (0x4, "name"),
        (0x8, "relative"),
        (0x10, "working"),
        (0x20, "arguments"),
        (0x40, "icon"),
    )
    for flag, kind in string_flags:
        if not flags & flag:
            continue
        if cursor + 2 > len(data):
            return None
        char_count, = struct.unpack_from("<H", data, cursor)
        cursor += 2
        byte_count = char_count * unit_size
        if cursor + byte_count > len(data):
            return None
        if kind == "relative":
            return data[cursor : cursor + byte_count].decode(
                encoding,
                errors="replace",
            )
        cursor += byte_count
    return None


def save_shortcut_target(
    handle,
    path: Path,
    identity: str,
    relative_path: Path,
) -> str:
    try:
        target = shortcut_target(path.read_bytes())
    except OSError as error:
        record = {
            "source_id": identity,
            "path": relative_path.as_posix(),
            "status": "read_error",
            "error": str(error),
        }
        status = "read_error"
    else:
        record = {
            "source_id": identity,
            "path": relative_path.as_posix(),
            "target": target,
            "status": "resolved" if target else "unresolved",
        }
        status = record["status"]
    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return status


def remove_abandoned_temporary_files(
    out_dir: Path,
    cancel_event: threading.Event,
) -> None:
    for root, dirs, files in os.walk(out_dir):
        raise_if_cancelled(cancel_event)
        dirs.sort()
        for file_name in files:
            raise_if_cancelled(cancel_event)
            if (
                file_name.startswith((".windsmin-copy-", ".windsmin-tree-"))
                and file_name.endswith(".partial")
            ):
                (Path(root) / file_name).unlink(missing_ok=True)


def copy_users_to_usb(
    volumes: list[UserVolume],
    dst: Path,
    progress_file: Path,
    completed_files: dict[str, dict],
    total_bytes: int,
    skipped_users: set[tuple[str, str]],
    cancel_event: threading.Event,
    reuse_existing: bool = False,
) -> None:
    windows_volume_count = sum(volume.is_windows_installation for volume in volumes)
    shortcut_report = dst / "shortcut_targets.jsonl"
    shortcut_counts = {"resolved": 0, "unresolved": 0, "read_error": 0}
    print("Copying files. Progress refreshes approximately every 0.1 seconds.")

    with tqdm(
        total=total_bytes,
        desc="Copying Users",
        bar_format="{desc}: {percentage:3.0f}%",
        mininterval=0.1,
        miniters=1,
        dynamic_ncols=True,
    ) as pbar, open(progress_file, "a", encoding="utf-8") as progress_handle, open(
        shortcut_report,
        "w",
        encoding="utf-8",
    ) as shortcut_handle:
        journal = ProgressJournal(progress_handle, cancel_event)
        try:
            for volume in volumes:
                users_src = volume.root / "Users"
                users_dst = get_backup_path(volume, windows_volume_count, dst)
                print(f"Copying {volume.device} Users folder to: {users_dst}")
                skipped_user_dirs = {
                    user_name
                    for identity, user_name in skipped_users
                    if identity == volume.identity
                }

                for current_root, dirs, files in iter_backup_directories(
                    users_src,
                    skipped_user_dirs,
                    cancel_event=cancel_event,
                ):
                    target_dir = users_dst / current_root.relative_to(users_src)
                    target_dir.mkdir(parents=True, exist_ok=True)
                    for directory in dirs:
                        if current_root == users_src:
                            print(f"Copying files for user '{directory.name}'...")
                        (target_dir / directory.name).mkdir(exist_ok=True)

                    for file_entry in files:
                        raise_if_cancelled(cancel_event)
                        source_file = Path(file_entry.path)
                        source_stat = file_entry.stat(follow_symlinks=False)
                        relative_to_users = source_file.relative_to(users_src)
                        destination = users_dst / relative_to_users
                        if source_file.suffix.casefold() == ".lnk":
                            status = save_shortcut_target(
                                shortcut_handle,
                                source_file,
                                volume.identity,
                                relative_to_users,
                            )
                            shortcut_counts[status] += 1
                        progress_key = f"{volume.identity}/{relative_to_users.as_posix()}"
                        signature = {
                            "size": source_stat.st_size,
                            "mtime_ns": source_stat.st_mtime_ns,
                        }
                        saved_signature = completed_files.get(progress_key)

                        if (
                            saved_signature == signature
                            and destination.is_file()
                            and destination.stat().st_size == signature["size"]
                        ):
                            pbar.update(signature["size"])
                            continue
                        if (
                            reuse_existing
                            and saved_signature is None
                            and destination.is_file()
                            and not destination.is_symlink()
                        ):
                            destination_stat = destination.stat()
                            if (
                                destination_stat.st_size == signature["size"]
                                and destination_stat.st_mtime_ns
                                == signature["mtime_ns"]
                            ):
                                journal.record(
                                    progress_key,
                                    signature,
                                    destination.parent,
                                )
                                completed_files[progress_key] = signature
                                pbar.update(signature["size"])
                                continue

                        copy_file_atomically(
                            source_file,
                            destination,
                            cancel_event,
                            pbar.update,
                        )
                        journal.record(progress_key, signature, destination.parent)
                        completed_files[progress_key] = signature
        finally:
            journal.sync()
            shortcut_handle.flush()
            os.fsync(shortcut_handle.fileno())
        pbar.refresh()
    print(
        f"Shortcut target report saved to {shortcut_report} "
        f"({shortcut_counts['resolved']} resolved, "
        f"{shortcut_counts['unresolved']} unresolved, "
        f"{shortcut_counts['read_error']} read errors)."
    )


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Back up Windows user profiles to the selected USB drive."
    )
    parser.add_argument(
        "--apps",
        action="store_true",
        help=(
            "also back up user AppData, ProgramData, Program Files, and "
            "Program Files (x86), while preserving a 5 GiB free-space reserve"
        ),
    )
    parser.add_argument(
        "--no-logs",
        "-no-logs",
        action="store_true",
        help="do not save terminal output to a log file",
    )
    parser.add_argument(
        "--poweroff",
        action="store_true",
        help="power off the system 5 seconds after a successful backup",
    )
    return parser.parse_args(argv)


def poweroff_after_countdown(seconds: int = 5) -> bool:
    print("System will power off after the backup.", flush=True)
    for remaining in range(seconds, 0, -1):
        print(f"\r{remaining} sec to poweroff", end="", flush=True)
        try:
            time.sleep(1)
        except KeyboardInterrupt:
            print("\nPoweroff cancelled; the system will remain on.", flush=True)
            return False

    print("\nPowering off...", flush=True)
    result = subprocess.run(
        ["systemctl", "poweroff"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        message = result.stderr.strip() or f"exit status {result.returncode}"
        raise RuntimeError(f"Could not power off the system: {message}")
    return True


def run_backup_workflow(
    volumes: list[UserVolume],
    out_dir: Path,
    progress_file: Path,
    resume: bool,
    include_apps: bool,
    cancel_event: threading.Event,
    reuse_existing: bool = False,
) -> None:
    raise_if_cancelled(cancel_event)
    if resume:
        completed_files = load_completed_files(
            progress_file,
            sorted(volume.identity for volume in volumes),
            cancel_event,
        )
    else:
        start_progress_file(progress_file, volumes)
        completed_files = {}

    remove_abandoned_temporary_files(out_dir, cancel_event)
    skipped_users: set[tuple[str, str]] = set()
    with capture_ctrl_space() as skip_listener:
        summary = save_directory_trees(
            volumes,
            out_dir,
            skip_listener,
            skipped_users,
            cancel_event,
        )
    required_gib = summary.total_bytes / (1024**3)
    print(
        f"Backup size: {required_gib:.2f} GiB "
        f"({summary.file_count:,} files)."
    )
    if skipped_users:
        skipped_names = ", ".join(sorted(user_name for _, user_name in skipped_users))
        print(f"Skipped users for this run: {skipped_names}")

    print("\nCopying user folders to the backup destination...")
    copy_users_to_usb(
        volumes,
        out_dir,
        progress_file,
        completed_files,
        summary.total_bytes,
        skipped_users,
        cancel_event,
        reuse_existing,
    )

    if include_apps:
        app_roots = get_application_backup_roots(volumes, out_dir, skipped_users)
        app_summary, app_required_bytes = summarize_application_roots(
            app_roots,
            completed_files,
            cancel_event,
        )
        app_size_gib = app_summary.total_bytes / (1024**3)
        print(
            f"Optional application data: {app_size_gib:.2f} GiB across "
            f"{app_summary.file_count:,} files."
        )
        if app_roots:
            require_application_backup_space(out_dir, app_required_bytes)
            copy_application_roots(
                app_roots,
                progress_file,
                completed_files,
                app_summary.total_bytes,
                out_dir / "shortcut_targets.jsonl",
                cancel_event,
            )
        else:
            print("No AppData or standard application folders found.")

    raise_if_cancelled(cancel_event)
    print("\nBackup completed" + (" with application data." if include_apps else "."))
    print(f"Directory trees and backup saved to: {out_dir}")


def main(argv: list[str] | None = None):
    global USB

    args = parse_arguments(argv)
    try:
        partitions = list_partitions()
        bitlocker_partitions = detect_bitlocker_partitions(partitions)
        USB = resolve_backup_root(partitions)
    except (FileNotFoundError, RuntimeError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)

    try:
        log_context = (
            nullcontext(None)
            if args.no_logs
            else log_terminal_output(USB / "windows_backup" / "logs")
        )
        with log_context as log_path:
            if log_path is not None:
                print(f"Terminal output is also being saved to: {log_path}")
            print_hardware_security_status(bitlocker_partitions)
            print(f"Using backup target: {USB}")
            print(f"Backup files will be written to: {USB / 'windows_backup'}")

            try:
                with find_user_volumes(partitions) as volumes:
                    print(f"Found {len(volumes)} volume(s) with a Users folder.")
                    out_dir = get_source_backup_dir(volumes, USB / "windows_backup")
                    out_dir.mkdir(parents=True, exist_ok=True)
                    progress_file = out_dir / ".resume.jsonl"
                    resume = (
                        ask_to_resume(progress_file, volumes)
                        if progress_file.exists()
                        else False
                    )
                    reuse_existing = (
                        not resume
                        and not progress_file.exists()
                        and has_existing_user_backup(volumes, out_dir)
                        and ask_to_reuse_existing_backup()
                    )
                    cancel_event = threading.Event()
                    run_in_background(
                        lambda: run_backup_workflow(
                            volumes,
                            out_dir,
                            progress_file,
                            resume,
                            args.apps,
                            cancel_event,
                            reuse_existing,
                        ),
                        cancel_event,
                    )
            except (BackupCancelled, KeyboardInterrupt):
                print(
                    "\nBackup stopped. Completed files and progress were saved. "
                    "Run the script again with the same source disk to choose whether "
                    "to resume or start over.",
                    file=sys.stderr,
                )
                sys.exit(130)
            except (FileNotFoundError, RuntimeError) as error:
                print(error, file=sys.stderr)
                sys.exit(1)
            if args.poweroff:
                try:
                    poweroff_after_countdown()
                except RuntimeError as error:
                    print(error, file=sys.stderr)
                    sys.exit(1)
    except OSError as error:
        print(
            f"Backup or log I/O failed: {error}",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
