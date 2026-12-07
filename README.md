<p align="center"><img src="logo.png" width="128" alt="Disk Space Manager logo"></p>

<h1 align="center">Disk Space Manager</h1>

<p align="center">Free Windows app that shows which folders and files use your disk space, and helps you clean them up safely.</p>

<p align="center">
  <a href="https://github.com/shahbazclaudeproject/disk-manager/releases/latest/download/DiskSpaceManager.exe"><b>Download for Windows (.exe)</b></a> ·
  <a href="https://golpomotion.com/tools/disk-space-manager">Website</a>
</p>

## Features

- **All drives at a glance:** used and free space for every drive, colour-coded.
- **Folders & Files:** scan a drive or folder and see the biggest items first, with their share of the parent folder.
- **Search & Filter:** find files by name (`*` and `?` wildcards), extension, size and age.
- **File Types:** see how much space videos, images, archives, AI models and other kinds of files use.
- **C: Drive Cleanup:** finds the usual space hogs (Recycle Bin, temp files, Windows Update cache, crash dumps, browser caches, hibernation file, Docker and WSL disks, AI model caches) and explains what is safe to delete.
- **Act on results:** open, show in Explorer, copy path, move to Recycle Bin or delete permanently.
- Runs offline. Nothing is uploaded.

## Download and run

1. Download [`DiskSpaceManager.exe`](https://github.com/shahbazclaudeproject/disk-manager/releases/latest/download/DiskSpaceManager.exe). No installation is needed.
2. Double-click it. If Windows shows **"Windows protected your PC"**, click **More info → Run anyway**.
3. Click a drive to start. Use **Restart as Administrator** to also see protected system folders.

Works on Windows 10 and 11 (64-bit).

## Run from source

Needs Python 3.8+ (tkinter is included with Python):

```
pyw disk_manager.py
```

or double-click `Disk Space Manager.bat`.

Build the exe yourself with PyInstaller:

```
pyinstaller --onefile --windowed --name DiskSpaceManager --icon disk_manager.ico --add-data "disk_manager.ico;." disk_manager.py
```
