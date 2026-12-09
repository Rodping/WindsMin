# WindsMin

![Last commit](https://img.shields.io/github/last-commit/Rodping/WindsMin)
![Repository size](https://img.shields.io/github/repo-size/Rodping/WindsMin)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue)
![Platform: Debian GNU/Linux](https://img.shields.io/badge/Platform-Debian%20GNU%2FLinux-A81D33)
[![License: PolyForm Noncommercial](https://img.shields.io/badge/License-PolyForm_Noncommercial_1.0.0-blue)](https://polyformproject.org/licenses/noncommercial/1.0.0/)

WindsMin is a Debian GNU/Linux command-line tool for authorized backup and
recovery of local Windows disks. It finds supported partitions, detects
Windows installations, creates profile directory reports, and copies readable
files to a removable USB partition.

> This copies files. It does not unlock BitLocker, reinstall applications,
> restore registry or system state, or copy data that is not readable.

## Run

Debian GNU/Linux 13.7 or newer is recommended. Run the launcher from the
project directory:

```sh
sudo sh backup.sh
```

For user `AppData` and standard Windows application folders:

```sh
sudo sh backup.sh --apps
```

To disable the timestamped terminal-output log, add `--no-logs` (or
`-no-logs`):

```sh
sudo sh backup.sh --no-logs
```

To power off automatically after a successful backup, add `--poweroff`. The
script shows a 5-second countdown; pressing `Ctrl+C` during the countdown
cancels shutdown without stopping or undoing the completed backup:

```sh
sudo sh backup.sh --poweroff
```

Options can be combined, for example
`sudo sh backup.sh --apps --no-logs --poweroff`.

The launcher best-effort updates packages and the local repository, then starts
`backup_users_to_usb.py`. It does not require `/mnt/usb`; the backup target is
selected automatically. Check `Using backup target:` and
`Backup files will be written to:` in the output to confirm the destination.

Already installed dependencies can be used directly:

```sh
sudo python3 backup_users_to_usb.py
sudo python3 backup_users_to_usb.py --apps
```

## Requirements

- Debian GNU/Linux with Python 3.10 or newer
- Root privileges
- `lsblk`, `findmnt`, `mount`, `umount`, and `blkid`
- Python package `tqdm`
- `git`
- NTFS, exFAT, FAT, ext2/3/4, Btrfs, or XFS support for source partitions

The launcher installs `python3`, `python3-tqdm`, `util-linux`, `ntfs-3g`,
and `git` when package repositories are available. Network and package-update
failures are reported as warnings and do not necessarily stop the backup.

## What is backed up

The script scans supported local partitions for a `Users` directory at the
partition root. At least one partition must also contain a `Windows` directory
at its root to be recognized as a Windows installation. Other partitions with
a root-level `Users` directory are backed up separately.

By default, it copies profile files while excluding these directories:

```text
AppData  Windows  Program Files  ProgramData
$Recycle.Bin  All Users  Default User  Public
```

With `--apps`, it also copies:

- each selected user's `AppData`
- existing `ProgramData`, `Program Files`, and `Program Files (x86)` folders

Application data is stored under `Applications/<device>/` and profile paths.
Custom application installation locations are not discovered. Copied programs
may require registry entries, services, drivers, or licenses and may not run
after restoration.

`.lnk` shortcut files are copied normally. Any target that can be read from
the shortcut metadata is recorded in `shortcut_targets.jsonl`; targets and
network shares are not followed.

For each profile, a `*_tree.txt` report records directory and file names, not
file contents. Excluded directories are left out of the report too. The scan
also estimates the total backup size without reading file contents. Symbolic
links and junctions are skipped.

With `--apps`, the script checks whether it can keep at least 5 GiB free after
the optional copy. If not, the normal profile backup is still complete, the
application copy is skipped, and progress is kept so you can retry later.

## Destination layout

The script prefers a suitable larger writable partition on the same removable
drive as the running system. Otherwise, it looks for a unique removable drive
with a FAT boot partition up to 3 GiB and a writable data partition of at least
10 GiB. If it cannot identify one safely or finds multiple candidates, it
stops rather than guessing. This supports the provided Debian 13.7 USB layout,
where the larger Debian system partition can be the backup target.

Backups are written below:

```text
<backup partition>/windows_backup/
└── source_<12-hex-digits>/
    ├── Users/
    ├── OtherVolumes/<device>/Users/
    ├── Applications/<device>/
    ├── *_tree.txt
    └── shortcut_targets.jsonl
```

A different set of source disk IDs creates a separate `source_<id>` directory.
The ID is based on source filesystem UUIDs, falling back to Linux device names
when a UUID is unavailable.
Terminal output is additionally saved as a timestamped file under
`windows_backup/logs/`.
Use `--no-logs` to skip creating a log file; terminal output remains visible.

The destination must be writable. The script does not format or erase it; if
the selected partition is not mounted, it mounts it read/write and leaves it
mounted until shut down or unmounted. Source partitions mounted by the script
are read-only; existing source mounts keep their existing mode. NTFS mounting
tries the `ntfs3` driver, then `ntfs-3g`.

FAT32 cannot store a file larger than 4 GiB. Use an appropriate filesystem such
as exFAT for larger backups.

## Resume interrupted backups

The script records completed files in a progress file inside the source backup
and keeps that index after a successful run. On later runs for the same source
disks, it offers to reuse completed files or start over. For example, after a
normal backup, run `sudo sh backup.sh --apps` and choose to reuse completed
files; the normal user files are checked and skipped, and application data is
added. If a previous version completed a backup without leaving an index, the
script offers to rebuild one by matching existing destination files to source
size and modification time.

Resume skips files only when:

- the source size and modification time match
- the destination file exists with the expected size
- the file is recorded as completed

Changed or incomplete files are copied again. Starting over does not delete
unrelated files, but it overwrites copied files as needed.

Progress checkpoints are synced every 64 files and when the run stops, so up
to the last 63 files may be copied again after sudden power loss. Resume also
requires the same source disk identities; cloned disks with identical IDs or
disks without stable UUIDs can affect identification.

While the script scans a profile, press `Ctrl+Space` to skip that user's tree
and files for the current run in an interactive terminal. It does not remove
files or reports copied previously. During copying, a percentage progress bar
refreshes about every 0.1 seconds and advances as each file is read. Backup
scanning and copying run in a worker thread so `Ctrl+C` can request a controlled
stop; shutdown waits for the current filesystem operation so source volumes
are not unmounted while still in use. An in-progress file is discarded before
publication when interrupted.

## Delete backups

Run the separate interactive deletion tool as root:

```sh
sudo python3 delete_backup.py
```

It lists only `source_<12-hex-digits>` folders on the detected backup partition.
Choose a folder or all folders, then confirm the exact prompt. It never deletes
the `windows_backup` parent or unrelated files.

## Limitations and safety

- It only scans attached local partitions with supported filesystems.
- A Windows installation must be detectable from `Windows` and `Users` at the
  partition root.
- It does not scan network shares or arbitrary Windows paths.
- It warns when it detects BitLocker volumes, but cannot read them while
  locked; unlock them in Windows or with authorized recovery credentials.
- It reports whether Debian detects a TPM interface. This does not establish
  that a TPM exists if the interface is missing, or that BitLocker uses it.
- Domain profiles stored outside the PC cannot be copied.
- The script does not verify copied files with checksums.
- It does not erase existing destination files.
- Protect the backup drive: it may contain private documents.
- Keeping a backup on the Debian system USB risks losing both the system and
  backups if that drive fails. Use a separate backup drive where possible.

## License

This repository is licensed under the
[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0/).
See [LICENSE](./LICENSE) for the complete terms.
