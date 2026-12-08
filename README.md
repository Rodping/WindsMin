# WindsMin Windows user backup
![Last commit](https://img.shields.io/github/last-commit/Rodping/WindsMin)
[![License: PolyForm Noncommercial](https://img.shields.io/badge/License-PolyForm_Noncommercial_1.0.0-blue)](https://polyformproject.org/licenses/noncommercial/1.0.0/)
![Repo size](https://img.shields.io/github/repo-size/Rodping/WindsMin)

This project contains a script for copying user-profile files from Windows
disks while running Debian GNU/Linux 13.7 (Trixie) from a USB drive installed
from the `debian-13.7.0-amd64-netinst` installer with the command-line system.
It is intended for authorized backups and recovery.

## What the backup script does

`backup_users_to_usb.py`:

1. Uses `lsblk` to inspect the computer's partitions.
2. Looks for partitions whose root contains a `Users` folder. A volume is
   identified as a Windows installation when its root contains both `Windows`
   and `Users`.
3. If a supported partition is not already mounted, temporarily mounts it
   read-only while checking it. Temporary mounts are unmounted when the script
   finishes.
4. Writes a tree of the detected `Users` folders and copies profile files to
   the backup drive.

At startup it also checks the attached partitions for BitLocker metadata and
prints a highly visible warning if it finds any. It continues with other
readable volumes, but cannot copy data from a BitLocker volume while it is
locked. Unlock it in Windows or with an authorized recovery method first; do
not format it. The detection uses the filesystem type reported by `lsblk` and
the `blkid` probe provided by Debian's `util-linux` package. See the
[util-linux BitLocker probe](https://github.com/util-linux/util-linux/blob/master/libblkid/src/superblocks/bitlocker.c).

The script checks whether Debian exposes a TPM device through
`/sys/class/tpm` or `/dev/tpm*`. It reports a TPM interface as detected or
not detected. A missing interface does not prove that the computer has no TPM:
the firmware may disable it or the running Debian kernel may lack its driver.
Detecting a TPM also does not prove BitLocker is configured to use it.
The kernel documents the
[TPM sysfs interface](https://github.com/torvalds/linux/blob/master/Documentation/ABI/stable/sysfs-class-tpm).

It searches supported local disk partitions, not just Windows drive letters.
Windows letters such as `C:`, `D:`, and `H:` are not used by Debian; Linux
identifies partitions by device names such as `/dev/sda2` or `/dev/nvme0n1p3`.
The script can find a `Users` folder at the root of another attached volume,
but it does not search arbitrary paths such as `D:\Profiles`.

Windows does not store local and domain-account profiles in separate top-level
folders by account type. A domain user's profile that is stored on the PC is
normally one of the folders under `Users`, so the script copies it along with
the other profiles. It does not connect to a server or copy network shares,
roaming profiles, or network home folders. Those need to be mounted and backed
up separately.

## What is copied and excluded

By default, the script copies files under each detected `Users` folder, except
directories whose names match one of these exclusions:

- `AppData`
- `Windows`
- `Program Files`
- `ProgramData`
- `$Recycle.Bin`
- `All Users`
- `Default User`
- `Public`

By default, these directories are omitted from the copy. The profile tree
reports omit excluded directories in every mode and record names and directory
structure only, not file contents. The script also skips symbolic links and
junctions.

Run `sudo sh backup.sh --apps` to additionally copy each selected user's
`AppData` and the Windows volume's `ProgramData`, `Program Files`, and
`Program Files (x86)` directories when present. The extra application data is
stored in the same profile paths for `AppData` and under
`Applications/<device>/` for system-wide folders. Before copying these
additional files, the script estimates required space and proceeds only if it
can keep at least 5 GiB free on the backup destination. If space is
insufficient, the normal profile backup remains completed, the optional copy
is skipped, and progress is retained so the run can be resumed later.

This is a file backup, not a way to reinstall or make copied applications run
on another Windows installation. Programs may also depend on registry entries,
services, drivers, licenses, or data outside these standard folders. Custom
application install locations are not discovered automatically.

Windows `.lnk` shortcut files are copied as ordinary files. During copying,
the script saves any target it can read from the shortcut metadata to
`shortcut_targets.jsonl` in that backup set's directory. The report includes
the source volume ID, shortcut path, target (if found), and status. It does not
follow the target, connect to network shares, or copy files referenced by the
shortcut. Network-share access must be authorized and configured separately.

## Backup destination

The script automatically selects a writable partition on a removable USB
drive. It does not need a volume label. It prefers a suitable sibling
partition on the same USB drive as the script; otherwise, it looks for a
unique removable drive with a small FAT boot partition (up to 3 GB) and a
larger writable partition (at least 10 GiB).

On the Debian 13.7 USB installation described here, `/dev/sda1` is the small
FAT EFI boot partition and `/dev/sda2` is the larger ext4 Debian system
partition. The script therefore selects `/dev/sda2` for backups when this
partition layout is present. Backup files are stored in
`/windows_backup` on that partition, alongside the Debian system. Linux device
names can change between boots (the installer recorded this partition as
`/dev/sdb2`), so the script detects the target from the live partition layout
rather than relying on a fixed `/dev/sda2` name. Keeping the backup on the
system USB means a failure or loss of that flash drive can destroy both the
system and its backups; use a separate backup drive if that risk is not
acceptable.

The selected partition must already have a supported filesystem. The script
does not format, rename, or erase it. If it is not mounted, the script mounts
it read-write at a path such as `/mnt/windsmin-backup-sdb2`. If there is more
than one possible USB drive, or the intended partition cannot be identified
safely, the script stops and reports the problem instead of writing to the
Debian system disk.

Backups are stored in a `windows_backup` directory on the selected partition:

```text
<backup partition>/windows_backup/
└── source_<disk-set-id>/
    ├── Users/                          # Profiles from one Windows installation
    ├── OtherVolumes/<device>/Users/     # Profiles from other volumes/installations
    ├── Applications/<device>/           # Optional --apps system folders
    └── <device>_<user>_tree.txt         # One directory tree per profile
```

Terminal output and errors from each backup run are also saved to a uniquely
named `.log` file under `<backup partition>/windows_backup/logs/`. The filename
includes the date and time, for example `backup_20261208_153102_123456789.log`.
Output remains visible in the terminal. The log starts after the backup
destination has been identified; failures that happen before that point can
only be shown in the terminal.

When multiple Windows installations are found, their profiles are placed under
`OtherVolumes/<device>/Users/` to avoid mixing them. Make sure the data
partition has enough free space for the files being copied. A destination
partition mounted by the script stays mounted at its `/mnt/windsmin-backup-*`
path until it is unmounted or the computer shuts down. When the selected
partition is already mounted as `/`, backups are written under
`/windows_backup`.
FAT32 volumes cannot store a single file larger than 4 GB. The script warns
when the selected partition is reported as `vfat`; use a suitable filesystem
such as exFAT if your backup includes larger files. Formatting a partition
erases its contents, so the script never formats it automatically.

## Resuming an interrupted backup

The script keeps a small progress file beside each source-specific backup.
After each file is safely copied, its source disk identity, path, size, and
modification time are queued in the progress log. To reduce slow writes to USB,
the script flushes a durable checkpoint after every 64 files and when it exits.
File contents are first copied to a temporary file and synced, then renamed
into place; progress is saved only after the destination directories are synced.
This keeps resume reliable without forcing a progress-log and directory sync
after every single file.
Temporary files left by a sudden power loss are cleaned up when that same
source-specific backup is run again.

If you press `Ctrl+C`, the script stops and keeps the progress file. If the PC
loses power, completed-file progress already saved on the data partition remains
there. At most the last 63 files since the previous checkpoint may be copied
again after a sudden power loss; they are not skipped unless their progress was
durably recorded. On the next run, when the same source disk is detected, the
script asks whether to resume or start over. Resuming skips files already
recorded as complete when their source size and modification time still match
and the destination file exists with the expected size. Changed or incomplete
files are copied again.

The source-specific directory is based on the attached source volume IDs, so
backups from different PCs with different disk IDs are kept separately. If a
disk does not provide a filesystem UUID, the Linux device name is used as a
fallback; in that case, the script cannot reliably recognize the same disk
after its device name changes. The directory name is a hash of the whole set of
source volume IDs, not the computer name. Therefore, separate PCs normally get
separate directories, but replacing a disk can create a new directory and
cloned disks with identical IDs can share one. Disconnect other computers'
source disks while resuming, and make sure the original source disk is
attached. If you choose to start over, existing copied files are overwritten
as needed; unrelated files are not deleted.

While a user's directory tree is being scanned, the screen shows which user
can be skipped. Press `Ctrl+Space` to omit that user's tree and files from this
run. The key is listened for continuously during that user's scan, so a fast
scan will not carry the skip over to the next profile. This requires an
interactive terminal. If a previous run already copied that user's files,
skipping does not delete the older files or tree report from the backup; it
only skips this run.

During the copy, the console names each profile being processed, while the
progress indicator reports the overall percentage rather than printing every
file name. It refreshes to the final percentage when copying finishes.

## Requirements

- Debian GNU/Linux 13.7 (Trixie) or a newer release that provides Python 3.10
  or later and the packages listed below. Run the scripts as `root`.
- `lsblk`, `findmnt`, `mount`, `umount`, and `blkid` from Debian's `util-linux`
  package.
- Python 3 and the Python `tqdm` progress-bar package, installed as
  `python3` and `python3-tqdm`.
- `git`, used by the launcher to update this repository.
- Filesystem support for the source partitions. The script considers NTFS,
  exFAT, FAT, ext2/3/4, Btrfs, and XFS partitions. NTFS mounting tries the
  `ntfs3` driver and then `ntfs-3g`.
- Python 3.10 is the minimum because the scripts use modern type-annotation
  syntax. Debian releases with a newer Python 3 are compatible; newer releases
  have not all been separately tested.
- A removable USB drive with a small FAT boot partition and a larger,
  writable partition formatted with a supported filesystem. For the Debian
  installation described above, the larger partition is also the system
  partition.

## Running it on Debian 13.7 or newer

From the project directory, run:

```sh
sudo sh backup.sh
```

To include AppData and the standard installed-application folders, run:

```sh
sudo sh backup.sh --apps
```

`backup.sh` updates Debian's package index, installs `python3`,
`python3-tqdm`, `util-linux`, `ntfs-3g`, and `git` with `apt-get`, pulls the
latest project changes with `git pull`, then starts the Python script and
forwards any supplied options such as `--apps`. The
`blkid` utility is included in Debian's `util-linux` package. The script's
Python dependency (`tqdm`) is installed as `python3-tqdm`; it does not need
`pip install`. All other Python imports use the standard library. Package
installation and `git pull` require network access.

If the requirements are already installed and the project is up to date, run
the script directly as root:

```sh
sudo python3 backup_users_to_usb.py
```

The optional application-data mode can also be requested directly:

```sh
sudo python3 backup_users_to_usb.py --apps
```

The script does not require `/mnt/usb`; it selects the backup partition and
mounts it under `/mnt/windsmin-backup-<device>` if needed. In the described
Debian layout, `/dev/sda2` is already mounted as `/`, so the backup directory
is `/windows_backup`. Check the startup message `Using backup target:` before
proceeding.

The source partitions that the script mounts itself are mounted read-only.
Already-mounted source partitions keep their existing mount mode.

## Deleting backups

To delete stored backup sets, run the separate interactive script as root:

```sh
sudo python3 delete_backup.py
```

It uses the same removable-drive detection as the backup script and lists the
found `source_<12-hex-digits>` backup folders. Choose one folder or all listed
folders, then enter the requested exact confirmation. It does not format the
USB, delete the `windows_backup` parent folder, or touch unrelated files or
the Debian system. Deleted backups cannot be recovered from this script.

## Limitations and safety

- The script needs at least one detected volume whose root contains both
  `Windows` and `Users`; otherwise it stops instead of treating an arbitrary
  `Users` folder as the Windows installation.
- It only scans attached local partitions with the supported filesystem types.
  It does not scan network shares.
- Some domain accounts may not have a local profile on the computer. The script
  can only copy files that are present and readable on the attached disks.
- It does not distinguish local from domain profiles, verify copies with
  checksums, or erase old files already at the destination.
- Protect the backup drive: it may contain private user documents.

## Speed and progress display

Before copying, the script prints the total data size in GiB. It calculates
that size while creating the directory-tree reports, without reading the file
contents or doing an extra directory scan. During copying, the progress bar
shows only the percentage and refreshes about every three seconds. It is
updated in the main copy loop; no extra thread is needed. Copy speed still
depends on the source disk, USB port, and flash drive.

The directory-tree pass uses `os.scandir` metadata to count file sizes while
listing entries. The copy pass uses the same operating-system directory
iteration API without sorting entries, avoiding extra metadata lookups and
sorting work when a profile contains many files. Resume records are read
incrementally rather than loading the entire log as text into memory.

## License

This repository is licensed under the
[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0/).
It allows copying and use only for purposes permitted by that license; it is
not a general permission for commercial use or resale. Read [LICENSE](./LICENSE)
for the complete terms. The license is also available from the
[official PolyForm license source](https://github.com/polyformproject/polyform-licenses/blob/1.0.0/PolyForm-Noncommercial-1.0.0.md).

The repository previously contained an AGPL-3.0 license. Changing the license
does not automatically withdraw permissions already granted for earlier
versions. Make sure you have the rights to relicense all project files before
redistributing this repository under the new license. This README is
informational and is not legal advice.
