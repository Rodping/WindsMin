# WindsMin Agent Guide

## Project overview

WindsMin is a Debian GNU/Linux command-line tool for authorized recovery
backups of local Windows disks to a selected writable USB partition. The main
workflow detects supported attached partitions, looks for Windows `Users`
folders, creates profile tree reports, and copies files into a
`windows_backup/source_<id>/` directory.

The project does not unlock BitLocker, connect to network shares, retrieve
roaming profiles, or follow Windows shortcuts, symbolic links, or junctions.
It cannot copy data that is not present and readable on the attached disks.
Treat backup data as private.

## Start here

1. Read [README.md](README.md) for user-facing behavior, limitations, supported
   filesystems, backup layout, and operating instructions.
2. Read the relevant implementation before changing behavior:
   - [backup_users_to_usb.py](backup_users_to_usb.py): partition selection and
     mounting, source discovery, scanning, reports, resume journal, copy logic,
     optional application-data mode, and CLI.
   - [backup.sh](backup.sh): package setup, best-effort repository update, and
     forwarding command-line arguments to the Python backup program.
   - [delete_backup.py](delete_backup.py): interactive deletion of selected
     `source_<12-hex-digits>` backup sets.
3. Check `git status` before editing. Preserve unrelated work and do not
   rewrite or push history unless explicitly requested.

## Important behavior and constraints

- The Debian system normally runs from a USB flash drive. Avoid unnecessary
  sustained I/O or parallel disk work that could increase heat on that drive.
- The normal backup copies eligible files under detected `Users` profiles.
  `AppData`, `ProgramData`, `Program Files`, and `Program Files (x86)` are
  excluded by default.
- `sudo sh backup.sh --apps` additionally copies user `AppData` and existing
  `ProgramData`, `Program Files`, and `Program Files (x86)` directories from
  detected Windows installations. It estimates incremental space and requires
  at least 5 GiB to remain free before starting that optional copy. Application
  data is stored in profile paths and `Applications/<device>/` under the
  source-specific backup.
- This is a file copy, not an application installer or a system image. Do not
  claim that copied programs will run after restoration. Custom install
  locations, registry state, services, drivers, and licensing data are not
  discovered or guaranteed.
- Shortcut `.lnk` targets are recorded in `shortcut_targets.jsonl`; targets
  are not followed. Per-run terminal logs are written under
  `windows_backup/logs/` by default. `--no-logs` (also accepted as
  `-no-logs`) disables log-file creation without suppressing terminal output.
- The script mounts source partitions read-only when it mounts them itself.
  Preserve that safety property. It must not format disks or delete unrelated
  destination data.
- The resume journal is kept after successful backups so later runs can skip
  unchanged files (for example, adding `--apps` after a normal backup).
  When upgrading from a version that removed the journal after success, offer
  to reuse only destination files matching source size and modification time.
- The launcher installs `python3`, `python3-tqdm`, `util-linux`, `ntfs-3g`,
  and `git`. Python modules other than `tqdm` are from the standard library.
  Package installation and `git pull` are best effort; do not describe them as
  guaranteed successful.
- `--poweroff` requests system shutdown only after a successful backup and
  source-volume cleanup. It requires root privileges, shows a five-second
  cancellable countdown, and must not power off after a failed or interrupted
  backup.
- The deletion tool only targets matching source backup directories and asks
  for exact confirmation. Preserve its narrow deletion boundary.

## Change and validation guidance

- Make focused changes that preserve existing CLI defaults and backup layout
  unless the request explicitly requires a behavior change.
- Update this guide or `README.md` when relevant user-facing behavior,
  limitations, paths, or commands change.
- Validate Python changes with:

  ```sh
  python3 -m py_compile backup_users_to_usb.py delete_backup.py
  ```

- Validate shell changes with:

  ```sh
  sh -n backup.sh
  ```

- Run focused tests for the changed behavior and check whitespace with
  `git diff --check`. Tests that exercise copying or deletion should use
  temporary synthetic directories; do not operate on a user's real backup
  drive unless explicitly requested.
- There is no assumption of a full automated test suite. Report clearly which
  checks ran and which hardware-dependent behavior was not exercised.
