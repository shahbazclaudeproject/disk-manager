"""
Disk Space Manager
------------------
See which folders and files use your disk space, filter them, open them in
Explorer and delete them - all from one window.

Windows only. Needs only Python 3.8+ (tkinter is included with Python).
Run:  pyw disk_manager.py      (or double-click "Disk Space Manager.bat")
"""

import ctypes
import fnmatch
import glob
import heapq
import os
import queue
import shutil
import stat
import string
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

APP_NAME = "Disk Space Manager"

# Deep folder trees are scanned recursively, so give worker threads a big stack.
sys.setrecursionlimit(20000)
threading.stack_size(128 * 1024 * 1024)

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003   # junctions
IO_REPARSE_TAG_SYMLINK = 0xA000000C

CATEGORIES = {
    "Videos": "mp4 mkv avi mov wmv flv webm m4v mpg mpeg 3gp ts mts m2ts vob",
    "Images": "jpg jpeg png gif bmp tif tiff webp heic raw cr2 nef arw dng psd svg ico",
    "Audio": "mp3 wav flac aac ogg m4a wma opus aiff",
    "Documents": "pdf doc docx xls xlsx ppt pptx txt rtf odt ods odp csv epub md",
    "Archives": "zip rar 7z tar gz bz2 xz tgz cab",
    "Programs & Installers": "exe msi msix msixbundle appx dll sys",
    "Disk Images & VMs": "iso img vhd vhdx vmdk vdi qcow2 wim esd",
    "AI Models": "safetensors ckpt pt pth gguf onnx bin",
    "Code & Dev": "py js ts java c cpp h cs go rs php html css json xml yml yaml ipynb",
    "Temp, Logs & Backups": "tmp temp log dmp etl bak old cache",
}
EXT_TO_CAT = {"." + e: cat for cat, exts in CATEGORIES.items() for e in exts.split()}

MOD_FILTERS = {
    "Any time": None,
    "In the last 7 days": ("newer", 7),
    "In the last 30 days": ("newer", 30),
    "Older than 30 days": ("older", 30),
    "Older than 6 months": ("older", 182),
    "Older than 1 year": ("older", 365),
    "Older than 2 years": ("older", 730),
}

SIZE_UNITS = {"KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------

def fmt_size(n):
    if n is None:
        return ""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_time(ts):
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (OSError, OverflowError, ValueError):
        return ""


def share_bar(frac, width=10):
    frac = max(0.0, min(1.0, frac))
    full = int(round(frac * width))
    return "\u2588" * full + "\u2591" * (width - full) + f" {frac * 100:5.1f}%"


def file_category(name):
    return EXT_TO_CAT.get(os.path.splitext(name)[1].lower(), "Other")


def file_type_label(name):
    ext = os.path.splitext(name)[1]
    return f"{ext[1:].upper()} file" if ext else "File"


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_drive_root(path):
    drive, rest = os.path.splitdrive(path)
    return bool(drive) and rest.strip("\\/") == ""


def is_link_dir(entry, st):
    """True for symlinks and junctions - following them would count data twice."""
    if entry.is_symlink():
        return True
    if st.st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        return getattr(st, "st_reparse_tag", 0) in (IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_SYMLINK)
    return False


def dir_size(path):
    """Total size of a folder. Returns None if the folder itself can't be read."""
    total = 0
    stack = [path]
    first = True
    while stack:
        p = stack.pop()
        try:
            it = os.scandir(p)
        except OSError:
            if first:
                return None
            continue
        first = False
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if not is_link_dir(e, st):
                        stack.append(e.path)
                elif not e.is_symlink():
                    total += st.st_size
    return total


def path_size(path):
    """Size of a file or folder, or None if it does not exist / can't be read."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        # Locked system files (pagefile.sys ...) can still be measured from
        # their parent folder's listing.
        parent, name = os.path.split(path)
        try:
            with os.scandir(parent) as it:
                for e in it:
                    if e.name.lower() == name.lower():
                        return e.stat(follow_symlinks=False).st_size
        except OSError:
            pass
        return None
    if stat.S_ISDIR(st.st_mode):
        return dir_size(path)
    return st.st_size


# ----------------------------------------------------------------------------
# Drives
# ----------------------------------------------------------------------------

DRIVE_TYPES = {2: "Removable Drive", 3: "Local Disk", 4: "Network Drive", 5: "CD Drive", 6: "RAM Disk"}


def list_drives():
    drives = []
    k32 = ctypes.windll.kernel32
    mask = k32.GetLogicalDrives()
    for i, letter in enumerate(string.ascii_uppercase):
        if not (mask >> i) & 1:
            continue
        root = f"{letter}:\\"
        dtype = k32.GetDriveTypeW(root)
        label_buf = ctypes.create_unicode_buffer(261)
        fs_buf = ctypes.create_unicode_buffer(261)
        ok = k32.GetVolumeInformationW(root, label_buf, 261, None, None, None, fs_buf, 261)
        label = label_buf.value if ok else ""
        try:
            usage = shutil.disk_usage(root)
            total, free = usage.total, usage.free
        except OSError:
            total = free = None
        drives.append({
            "letter": letter, "root": root, "type": dtype,
            "label": label or DRIVE_TYPES.get(dtype, "Drive"),
            "fs": fs_buf.value if ok else "", "total": total, "free": free,
        })
    return drives


# ----------------------------------------------------------------------------
# Deleting
# ----------------------------------------------------------------------------

class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", ctypes.c_void_p),
        ("pTo", ctypes.c_void_p),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_void_p),
    ]


FO_DELETE = 3
FOF_NOCONFIRMATION = 0x10
FOF_ALLOWUNDO = 0x40
FOF_WANTNUKEWARNING = 0x4000


def send_to_recycle_bin(path):
    buf = ctypes.create_unicode_buffer(path + "\0")   # list must end with two NULs
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = ctypes.addressof(buf)
    # We already asked the user. WANTNUKEWARNING makes Windows ask again if the
    # item is too big for the Recycle Bin instead of silently destroying it.
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_WANTNUKEWARNING
    ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return not os.path.lexists(path)


def _force_remove(func, path, _exc):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def delete_permanently(path):
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, onerror=_force_remove)
        else:
            try:
                os.chmod(path, stat.S_IWRITE)
            except OSError:
                pass
            os.remove(path)
    except OSError:
        pass
    return not os.path.lexists(path)


def clean_folder_contents(folder):
    """Delete everything inside a folder (but keep the folder). Returns bytes freed."""
    before = path_size(folder) or 0
    if os.path.isfile(folder):
        delete_permanently(folder)
    else:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            entries = []
        for e in entries:
            delete_permanently(e.path)
    after = path_size(folder) or 0
    return max(0, before - after)


def protected_reason(path):
    """Returns why a path must not be deleted, or None if it is fine."""
    env = os.environ.get
    p = os.path.normcase(os.path.abspath(path)).rstrip("\\")
    if len(p) <= 2:
        return "a whole drive"
    sd = os.path.normcase(env("SystemDrive", "C:"))
    windir = os.path.normcase(env("WINDIR", r"C:\Windows"))
    home = os.path.normcase(env("USERPROFILE", sd + r"\Users\x"))
    critical = {
        windir, sd + r"\program files", sd + r"\program files (x86)", sd + r"\programdata",
        sd + r"\users", sd + r"\boot", sd + r"\recovery", sd + r"\system volume information",
        sd + r"\$recycle.bin", home, home + r"\appdata", home + r"\appdata\local",
        home + r"\appdata\roaming", home + r"\appdata\locallow", sd + r"\users\public",
        sd + r"\users\default",
    }
    if p in critical:
        return "a critical Windows folder"
    for sub in (r"\system32", r"\syswow64", r"\winsxs", r"\installer", r"\boot", r"\fonts"):
        if p == windir + sub or p.startswith(windir + sub + "\\"):
            return "part of Windows itself"
    if os.path.dirname(p).rstrip("\\") == sd and os.path.basename(p) in (
            "pagefile.sys", "hiberfil.sys", "swapfile.sys", "bootmgr", "dumpstack.log.tmp"):
        return "a Windows system file (see the Cleanup tab for the safe way to shrink it)"
    return None


# ----------------------------------------------------------------------------
# Scanning
# ----------------------------------------------------------------------------

class Node:
    """A scanned folder. Files are stored as (name, size, mtime) tuples to save memory."""
    __slots__ = ("name", "parent", "size", "nfiles", "ndirs", "mtime", "dirs", "files", "denied", "iid")

    def __init__(self, name, parent, mtime=0.0):
        self.name = name
        self.parent = parent
        self.size = 0
        self.nfiles = 0
        self.ndirs = 0
        self.mtime = mtime
        self.dirs = []
        self.files = []
        self.denied = False
        self.iid = None

    def path(self):
        parts = []
        n = self
        while n is not None:
            parts.append(n.name)
            n = n.parent
        return os.path.join(*reversed(parts))

    def is_inside(self, other):
        n = self
        while n is not None:
            if n is other:
                return True
            n = n.parent
        return False


class Scanner:
    def __init__(self, path):
        self.root_path = path
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            mtime = 0
        self.root = Node(path, None, mtime)
        self.files_seen = 0
        self.bytes_seen = 0
        self.denied = 0
        self.current = path
        self.ext_stats = {}
        self.cancelled = False
        self.done = False
        self.error = None
        self.started = time.time()
        self.elapsed = 0.0

    def run(self):
        try:
            self._scan(self.root, self.root_path)
        except Exception as exc:     # never leave the UI waiting forever
            self.error = exc
            traceback.print_exc()
        finally:
            self.elapsed = time.time() - self.started
            self.done = True

    def _scan(self, node, path):
        try:
            it = os.scandir(path)
        except OSError:
            node.denied = True
            self.denied += 1
            return
        self.current = path
        subdirs = []
        files = []
        size = 0
        ext_stats = self.ext_stats
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if not is_link_dir(e, st):
                        subdirs.append((e.name, e.path, st.st_mtime))
                elif not e.is_symlink():
                    sz = st.st_size
                    files.append((e.name, sz, st.st_mtime))
                    size += sz
                    ext = os.path.splitext(e.name)[1].lower()
                    rec = ext_stats.get(ext)
                    if rec is None:
                        ext_stats[ext] = [sz, 1]
                    else:
                        rec[0] += sz
                        rec[1] += 1
        node.files = files
        nfiles = len(files)
        ndirs = 0
        self.files_seen += nfiles
        self.bytes_seen += size
        for name, p, mt in subdirs:
            if self.cancelled:
                break
            child = Node(name, node, mt)
            self._scan(child, p)
            node.dirs.append(child)
            size += child.size
            nfiles += child.nfiles
            ndirs += 1 + child.ndirs
        node.size = size
        node.nfiles = nfiles
        node.ndirs = ndirs


# ----------------------------------------------------------------------------
# C: drive cleanup suggestions
# ----------------------------------------------------------------------------

def browser_caches(user_data):
    """Cache folders of every browser profile (Default, Profile 1, Profile 2 ...)."""
    found = []
    for sub in ("Cache", "Code Cache", "GPUCache"):
        found += glob.glob(os.path.join(user_data, "*", sub))
    return sorted(found)


def cleanup_targets():
    env = os.environ.get
    sd = env("SystemDrive", "C:") + "\\"
    windir = env("WINDIR", r"C:\Windows")
    local = env("LOCALAPPDATA", "")
    home = env("USERPROFILE", "")
    temp = env("TEMP", os.path.join(local, "Temp"))
    j = os.path.join

    wsl_disks = (glob.glob(j(local, "Packages", "*", "LocalState", "*.vhdx"))
                 + glob.glob(j(local, "wsl", "*", "*.vhdx")))

    return [
        dict(name="Recycle Bin", paths=[], action="empty_bin", safety="Safe to clean",
             advice="Everything you delete in Explorer (or with 'Move to Recycle Bin' here) still uses "
                    "disk space until the Recycle Bin is emptied. 'Clean Now' empties it permanently."),
        dict(name=f"Your temporary files ({temp})", paths=[temp], action="clean", safety="Safe to clean",
             advice="Leftovers from installers and programs. Safe to delete - files that are still in "
                    "use are skipped automatically."),
        dict(name="Windows temporary files", paths=[j(windir, "Temp")], action="clean", safety="Safe to clean",
             advice="Temporary files created by Windows and installers. Needs 'Restart as Administrator' "
                    "to clean fully."),
        dict(name="Windows Update download cache", paths=[j(windir, "SoftwareDistribution", "Download")],
             action="clean", safety="Safe to clean",
             advice="Update installers that were already downloaded. Windows downloads again anything it "
                    "still needs. Needs 'Restart as Administrator'."),
        dict(name="Crash dumps", paths=[j(local, "CrashDumps"), j(windir, "Minidump"), j(windir, "MEMORY.DMP"),
                                        j(windir, "LiveKernelReports")],
             action="clean", safety="Safe to clean",
             advice="Memory dumps written when a program or Windows crashed. Only useful for debugging."),
        dict(name="Chrome cache (all profiles)", paths=browser_caches(j(local, "Google", "Chrome", "User Data")),
             action="clean", safety="Safe to clean",
             advice="Web page cache only - passwords, bookmarks and history are not touched. Close Chrome first."),
        dict(name="Edge cache (all profiles)", paths=browser_caches(j(local, "Microsoft", "Edge", "User Data")),
             action="clean", safety="Safe to clean",
             advice="Web page cache only - passwords, bookmarks and history are not touched. Close Edge first."),
        dict(name="Developer caches (pip, npm, yarn)",
             paths=[j(local, "pip", "cache"), j(local, "npm-cache"), j(local, "Yarn", "Cache")],
             action="clean", safety="Safe to clean",
             advice="Downloaded package caches. They are re-downloaded automatically when needed."),
        dict(name="CapCut cache", paths=[j(local, "CapCut", "User Data", "Cache")], action="clean",
             safety="Safe to clean",
             advice="CapCut's temporary cache (smart-crop renders, thumbnails, recognition data). Your projects "
                    "are kept in 'User Data\\Projects' and are not touched. Close CapCut first."),
        dict(name="Camtasia proxy files",
             paths=glob.glob(j(env("ProgramData", r"C:\ProgramData"), "TechSmith", "Camtasia*", "Proxy Files")),
             action="clean", safety="Safe to clean",
             advice="Low-resolution preview copies Camtasia makes of your videos. Camtasia recreates them if "
                    "needed. Close Camtasia first."),
        dict(name="Hibernation file (hiberfil.sys)", paths=[sd + "hiberfil.sys"], action="hibernate_off",
             safety="Your choice",
             advice="Windows reserves this file for Hibernate and Fast Startup; it is often as big as 40-75% "
                    "of your RAM. If you never use Hibernate, 'Turn Off Hibernation' runs 'powercfg /h off' "
                    "as Administrator and the file disappears immediately."),
        dict(name="Page file (pagefile.sys, swapfile.sys)", paths=[sd + "pagefile.sys", sd + "swapfile.sys"],
             action="perf_options", safety="Do not delete",
             advice="Virtual memory used by Windows. Don't delete it. To free C: you can move it to another "
                    "drive: Performance Options > Advanced > Virtual memory > Change."),
        dict(name="Previous Windows installation (Windows.old)", paths=[sd + "Windows.old"], action="cleanmgr",
             safety="Safe to clean",
             advice="Left behind after a big Windows upgrade. Remove it with Disk Cleanup > 'Clean up system "
                    "files' > 'Previous Windows installation(s)'."),
        dict(name="System Restore points / shadow copies", paths=[sd + "System Volume Information"],
             action="sysprotect", safety="Your choice",
             advice="Restore points can silently use 10% or more of the drive and can't be measured without "
                    "special rights. If the scan reports a large 'not visible' amount, this is the usual cause. "
                    "In System Protection > Configure, lower 'Max Usage' or click 'Delete'."),
        dict(name="Google Drive offline cache", paths=[j(local, "Google", "DriveFS")], action="open",
             safety="Do not delete by hand",
             advice="Google Drive for desktop keeps a local copy of your Google Drive files here, and it can "
                    "grow to many GB. Don't delete it manually. In Google Drive's Settings > Preferences > "
                    "gear icon, change 'Local cached files directory' to another drive with free space, "
                    "and use 'Stream files' instead of 'Mirror files'."),
        dict(name="WSL / Linux virtual disks", paths=wsl_disks, action="open", safety="Your choice",
             advice="Each Linux (WSL) distribution lives in a virtual disk (ext4.vhdx) that grows but never "
                    "shrinks by itself. Delete unneeded files inside Linux, then compact it, or move the "
                    "distro to another drive with 'wsl --export' and 'wsl --import'."),
        dict(name="Docker data", paths=[j(local, "Docker")], action="open", safety="Your choice",
             advice="Docker images and containers. Clean with 'docker system prune -a', or move the disk "
                    "image location in Docker Desktop > Settings > Resources."),
        dict(name="AI model caches (Hugging Face, Ollama, Torch)",
             paths=[j(home, ".cache", "huggingface"), j(home, ".ollama"), j(home, ".cache", "torch")],
             action="open", safety="Your choice",
             advice="Downloaded AI models - often tens of GB. Delete models you no longer use, or store them "
                    "on another drive by setting HF_HOME / OLLAMA_MODELS environment variables."),
        dict(name="Downloads folder", paths=[j(home, "Downloads")], action="scan", safety="Review",
             advice="Old installers, zips and videos pile up here. 'Scan This Folder' shows the biggest items."),
        dict(name="Videos, Pictures, Documents, Desktop",
             paths=[j(home, "Videos"), j(home, "Pictures"), j(home, "Documents"), j(home, "Desktop")],
             action="open", safety="Review",
             advice="Your personal files. Move large ones to another drive with more free space."),
        dict(name="Windows Installer cache", paths=[j(windir, "Installer")], action=None, safety="Do not delete",
             advice="Needed to repair and uninstall programs. Never delete files here by hand."),
        dict(name="Windows component store (WinSxS)", paths=[j(windir, "WinSxS")], action="cleanmgr",
             safety="Do not delete",
             advice="Looks huge but most files are shared with System32, so its real size is smaller than "
                    "shown. Trim it safely with Disk Cleanup > 'Clean up system files' > 'Windows Update Cleanup'."),
    ]


class SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_int64), ("i64NumItems", ctypes.c_int64)]


def recycle_bin_size():
    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
        return info.i64Size
    return None


def empty_recycle_bin():
    # SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND
    ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x1 | 0x2 | 0x4)


# ----------------------------------------------------------------------------
# The application window
# ----------------------------------------------------------------------------

class App:
    def __init__(self, root):
        self.root = root
        root.title(APP_NAME + (" (Administrator)" if is_admin() else ""))
        self.scale = root.winfo_fpixels("1i") / 96.0
        root.geometry(f"{self.px(1320)}x{self.px(860)}")
        root.minsize(self.px(900), self.px(600))

        self.ui_queue = queue.Queue()
        self.scanner = None
        self.scan_root = None
        self.busy = False
        self.iid_map = {}        # folder tree row -> item
        self.file_iids = {}      # (id(folder), file name) -> folder tree row
        self.dummies = set()     # placeholder rows for folders not expanded yet
        self.results_map = {}    # search result row -> item
        self.types_map = {}
        self.sort_state = {}
        self.cleanup = []
        self.cleanup_loaded = False

        self._setup_style()
        self._build_ui()
        self.root.after(100, self._drain_queue)
        self.refresh_drives()

    # ---- infrastructure -------------------------------------------------

    def px(self, n):
        return int(n * self.scale)

    def post(self, fn, *args):
        """Run fn on the UI thread (safe to call from worker threads)."""
        self.ui_queue.put((fn, args))

    def _drain_queue(self):
        try:
            while True:
                fn, args = self.ui_queue.get_nowait()
                try:
                    fn(*args)
                except Exception:
                    traceback.print_exc()
        except queue.Empty:
            pass
        self.root.after(100, self._drain_queue)

    def _setup_style(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
            tkfont.nametofont(name).configure(family="Segoe UI", size=10)
        self.font = tkfont.nametofont("TkDefaultFont")
        self.bold = tkfont.Font(family="Segoe UI", size=10, weight="bold")
        self.title_font = tkfont.Font(family="Segoe UI", size=15, weight="bold")
        style.configure("Treeview", rowheight=self.font.metrics("linespace") + self.px(6))
        style.configure("Treeview.Heading", font=self.bold)
        style.configure("Big.TButton", font=self.bold)

    def _build_ui(self):
        top = ttk.Frame(self.root, padding=(12, 10, 12, 4))
        top.pack(fill="x")
        ttk.Label(top, text=APP_NAME, font=self.title_font).pack(side="left")
        ttk.Button(top, text="Scan a Folder\u2026", command=self.choose_folder).pack(side="right", padx=4)
        ttk.Button(top, text="Refresh Drives", command=self.refresh_drives).pack(side="right", padx=4)
        if is_admin():
            ttk.Label(top, text="Running as Administrator", foreground="#2e7d32").pack(side="right", padx=8)
        else:
            ttk.Button(top, text="Restart as Administrator", command=self.restart_as_admin).pack(side="right", padx=4)
            ttk.Label(top, text="Tip: run as Administrator to see protected system folders.",
                      foreground="#777").pack(side="right", padx=8)

        self.drives_frame = ttk.LabelFrame(
            self.root, text=" Drives - click a drive to see what is using its space ", padding=8)
        self.drives_frame.pack(fill="x", padx=12, pady=(4, 6))

        status = ttk.Frame(self.root, padding=(12, 0))
        status.pack(fill="x")
        self.status_var = tk.StringVar(value="Click a drive above to start.")
        self.progress = ttk.Progressbar(status, mode="indeterminate", length=self.px(160))
        self.progress.pack(side="left", padx=(0, 8))
        self.cancel_btn = ttk.Button(status, text="Cancel Scan", command=self.cancel_scan)
        ttk.Label(status, textvariable=self.status_var).pack(side="left", fill="x", expand=True)

        self.summary_var = tk.StringVar()
        self.summary = ttk.Label(self.root, textvariable=self.summary_var, padding=(12, 4),
                                 wraplength=self.px(1250), foreground="#1f4e8c")
        self.summary.pack(fill="x")
        self.root.bind("<Configure>", lambda e: self.summary.configure(
            wraplength=max(300, self.root.winfo_width() - self.px(40))) if e.widget is self.root else None)

        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(4, 12))
        self._build_tree_tab()
        self._build_search_tab()
        self._build_types_tab()
        self._build_cleanup_tab()
        self.nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _make_tree(self, parent, columns, headings, widths, anchors=None):
        frame = ttk.Frame(parent)
        tree = ttk.Treeview(frame, columns=columns, selectmode="extended")
        vs = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        hs = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vs.grid(row=0, column=1, sticky="ns")
        hs.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        anchors = anchors or {}
        for col, text, width in zip(("#0",) + tuple(columns), headings, widths):
            tree.heading(col, text=text, anchor="w")
            tree.column(col, width=self.px(width), minwidth=self.px(40),
                        anchor=anchors.get(col, "w"), stretch=(col == "#0" or col == "location"))
        tree.tag_configure("file", foreground="#555555")
        tree.tag_configure("huge", foreground="#c62828", font=self.bold)
        tree.tag_configure("big", foreground="#e65100")
        tree.tag_configure("info", foreground="#999999")
        tree.tag_configure("denied", foreground="#9e9e9e")
        return frame, tree

    def _action_bar(self, parent, get_items, with_rescan=False):
        bar = ttk.Frame(parent)
        ttk.Button(bar, text="Open", command=lambda: self.open_items(get_items())).pack(side="left", padx=(0, 4))
        ttk.Button(bar, text="Show in Explorer", command=lambda: self.reveal_items(get_items())).pack(side="left", padx=4)
        ttk.Button(bar, text="Move to Recycle Bin",
                   command=lambda: self.delete_items(get_items(), False)).pack(side="left", padx=4)
        ttk.Button(bar, text="Delete Permanently",
                   command=lambda: self.delete_items(get_items(), True)).pack(side="left", padx=4)
        ttk.Button(bar, text="Copy Path", command=lambda: self.copy_paths(get_items())).pack(side="left", padx=4)
        if with_rescan:
            ttk.Button(bar, text="Rescan Folder", command=lambda: self.rescan_selected(get_items())).pack(side="left", padx=4)
        return bar

    def _bind_item_keys(self, tree, get_items, with_rescan=False):
        menu = tk.Menu(tree, tearoff=0)
        menu.add_command(label="Open", command=lambda: self.open_items(get_items()))
        menu.add_command(label="Show in Explorer", command=lambda: self.reveal_items(get_items()))
        menu.add_separator()
        menu.add_command(label="Move to Recycle Bin        Del", command=lambda: self.delete_items(get_items(), False))
        menu.add_command(label="Delete Permanently   Shift+Del", command=lambda: self.delete_items(get_items(), True))
        menu.add_separator()
        menu.add_command(label="Copy Path", command=lambda: self.copy_paths(get_items()))
        if with_rescan:
            menu.add_command(label="Rescan This Folder", command=lambda: self.rescan_selected(get_items()))

        def popup(event):
            row = tree.identify_row(event.y)
            if row and row not in tree.selection():
                tree.selection_set(row)
                tree.focus(row)
            if tree.selection():
                menu.tk_popup(event.x_root, event.y_root)

        tree.bind("<Button-3>", popup)
        tree.bind("<Delete>", lambda e: self.delete_items(get_items(), False))
        tree.bind("<Shift-Delete>", lambda e: self.delete_items(get_items(), True))
        tree.bind("<Return>", lambda e: self.open_items(get_items()))

    # ---- drives -----------------------------------------------------------

    def refresh_drives(self):
        for w in self.drives_frame.winfo_children():
            w.destroy()
        ttk.Label(self.drives_frame, text="Loading drives\u2026").grid(row=0, column=0)
        threading.Thread(target=lambda: self.post(self._show_drives, list_drives()), daemon=True).start()

    def _show_drives(self, drives):
        for w in self.drives_frame.winfo_children():
            w.destroy()
        cols = 5
        bar_w, bar_h = self.px(200), self.px(12)
        for i, d in enumerate(drives):
            usable = bool(d["total"])
            card = tk.Frame(self.drives_frame, bg="white", highlightthickness=1,
                            highlightbackground="#d0d0d0", padx=self.px(10), pady=self.px(6),
                            cursor="hand2" if usable else "arrow")
            card.grid(row=i // cols, column=i % cols, padx=4, pady=4, sticky="nsew")
            name = tk.Label(card, text=f"{d['label']} ({d['letter']}:)", bg="white", font=self.bold, anchor="w")
            name.pack(fill="x")
            canvas = tk.Canvas(card, width=bar_w, height=bar_h, bg="#e6e6e6", highlightthickness=0)
            canvas.pack(fill="x", pady=3)
            if usable:
                used = d["total"] - d["free"]
                frac = used / d["total"]
                color = "#d32f2f" if frac >= 0.9 else "#f9a825" if frac >= 0.75 else "#1e88e5"
                canvas.create_rectangle(0, 0, bar_w * frac, bar_h, fill=color, width=0)
                text = f"{fmt_size(d['free'])} free of {fmt_size(d['total'])}  ({frac * 100:.0f}% used)"
            else:
                text = "Not available / no media"
            info = tk.Label(card, text=text, bg="white", fg="#666666", anchor="w")
            info.pack(fill="x")
            if usable:
                for w in (card, name, canvas, info):
                    w.bind("<Button-1>", lambda e, drv=d: self.scan_drive(drv))
                    w.bind("<Enter>", lambda e, c=card: c.configure(highlightbackground="#1e88e5"))
                    w.bind("<Leave>", lambda e, c=card: c.configure(highlightbackground="#d0d0d0"))
        for c in range(cols):
            self.drives_frame.columnconfigure(c, weight=1)

    def scan_drive(self, d):
        if d["type"] == 4 or "google" in d["label"].lower():
            if not messagebox.askyesno(
                    APP_NAME,
                    f"{d['label']} ({d['letter']}:) is a cloud or network drive.\n\n"
                    "Scanning it can be slow, and the files shown there are stored online "
                    "(any local cache lives on C:). Scan it anyway?"):
                return
        self.start_scan(d["root"])

    def choose_folder(self):
        path = filedialog.askdirectory(title="Choose a folder to scan")
        if path:
            self.start_scan(os.path.normpath(path))

    def restart_as_admin(self):
        exe = sys.executable
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(pyw):
            exe = pyw
        script = os.path.abspath(sys.argv[0])
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, f'"{script}"', None, 1)
        if rc > 32:
            self.root.destroy()

    # ---- scanning ---------------------------------------------------------

    def start_scan(self, path):
        if self.busy:
            messagebox.showinfo(APP_NAME, "Please wait - a scan or delete is already running.")
            return
        self.busy = True
        self.scanner = Scanner(os.path.abspath(path))
        self.scan_root = None
        self._clear_views()
        self.summary_var.set("")
        self.progress.start(12)
        self.cancel_btn.pack(side="left", padx=(0, 8), before=self.progress)
        threading.Thread(target=self.scanner.run, daemon=True).start()
        self._poll_scan()

    def cancel_scan(self):
        if self.scanner:
            self.scanner.cancelled = True

    def _poll_scan(self):
        s = self.scanner
        if s.done:
            self.progress.stop()
            self.cancel_btn.pack_forget()
            self.busy = False
            self._scan_finished()
            return
        cur = s.current if len(s.current) < 90 else s.current[:40] + "\u2026" + s.current[-45:]
        self.status_var.set(f"Scanning {s.root_path}   {s.files_seen:,} files, {fmt_size(s.bytes_seen)}   {cur}")
        self.root.after(200, self._poll_scan)

    def _scan_finished(self):
        s = self.scanner
        r = s.root
        self.scan_root = r
        self.status_var.set(f"Scan finished in {s.elapsed:.0f} seconds.")
        msg = (f"{r.path()} contains {fmt_size(r.size)} in {r.nfiles:,} files and {r.ndirs:,} folders.")
        if s.cancelled:
            msg = "Scan cancelled - showing partial results.  " + msg
        if s.error:
            msg += f"  Scan error: {s.error}"
        if s.denied:
            msg += f"  {s.denied:,} folders could not be read (access denied)."
        if is_drive_root(r.path()) and not s.cancelled:
            try:
                u = shutil.disk_usage(r.path())
                gap = (u.total - u.free) - r.size
                if gap > 1024 ** 3:
                    msg += (f"  {fmt_size(gap)} of used space is not visible to this scan - usually System "
                            f"Restore points / shadow copies, or folders that need Administrator rights. "
                            f"See the 'C: Drive Cleanup' tab.")
            except OSError:
                pass
        self.summary_var.set(msg)
        self.build_tree()
        self.build_types()
        self.nb.select(0)

    def _clear_views(self):
        self.tree.delete(*self.tree.get_children())
        self.results.delete(*self.results.get_children())
        self.types.delete(*self.types.get_children())
        self.iid_map.clear()
        self.file_iids.clear()
        self.dummies.clear()
        self.results_map.clear()
        self.types_map.clear()
        self.results_status.set("")

    # ---- item helpers -----------------------------------------------------
    # An "item" is ('d', folder_node) or ('f', parent_node, (name, size, mtime)).

    @staticmethod
    def item_path(it):
        return it[1].path() if it[0] == "d" else os.path.join(it[1].path(), it[2][0])

    @staticmethod
    def item_size(it):
        return it[1].size if it[0] == "d" else it[2][1]

    @staticmethod
    def item_name(it):
        return it[1].name if it[0] == "d" else it[2][0]

    @staticmethod
    def item_mtime(it):
        return it[1].mtime if it[0] == "d" else it[2][2]

    @staticmethod
    def item_type(it):
        return "Folder" if it[0] == "d" else file_type_label(it[2][0])

    @staticmethod
    def size_tags(size, base):
        if size >= 10 * 1024 ** 3:
            return (base, "huge")
        if size >= 1024 ** 3:
            return (base, "big")
        return (base,)

    # ---- Folders & Files tab ------------------------------------------------

    def _build_tree_tab(self):
        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="  Folders & Files  ")
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="Hide items smaller than").pack(side="left")
        self.min_size_var = tk.StringVar(value="0 MB")
        cb = ttk.Combobox(bar, textvariable=self.min_size_var, state="readonly", width=8,
                          values=["0 MB", "1 MB", "10 MB", "100 MB", "500 MB", "1 GB", "5 GB"])
        cb.pack(side="left", padx=6)
        cb.bind("<<ComboboxSelected>>", lambda e: self.build_tree())
        self.show_files_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Show files", variable=self.show_files_var,
                        command=self.build_tree).pack(side="left", padx=10)
        ttk.Label(bar, text="Biggest items are listed first.  Red = over 10 GB, orange = over 1 GB.  "
                            "Right-click for options.", foreground="#777").pack(side="left", padx=10)

        frame, self.tree = self._make_tree(
            f, ("size", "share", "files", "modified", "type"),
            ("Name", "Size", "Share of parent folder", "Files", "Modified", "Type"),
            (420, 100, 190, 90, 140, 150), anchors={"size": "e", "files": "e"})
        frame.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewOpen>>", self._on_tree_open)
        self.tree.bind("<Double-1>", self._on_tree_double)
        get = self.tree_selected_items
        self._bind_item_keys(self.tree, get, with_rescan=True)
        self._action_bar(f, get, with_rescan=True).pack(fill="x", pady=(6, 0))

    def tree_selected_items(self):
        return [self.iid_map[i] for i in self.tree.selection() if i in self.iid_map]

    def _min_size(self):
        num, unit = self.min_size_var.get().split()
        return float(num) * SIZE_UNITS[unit]

    def _dir_values(self, node, parent_size):
        frac = node.size / parent_size if parent_size else 0
        kind = "Folder (access denied)" if node.denied else "Folder"
        return (fmt_size(node.size), share_bar(frac), f"{node.nfiles:,}", fmt_time(node.mtime), kind)

    def build_tree(self):
        self.tree.delete(*self.tree.get_children())
        self.iid_map.clear()
        self.file_iids.clear()
        self.dummies.clear()
        r = self.scan_root
        if r is None:
            return
        iid = self.tree.insert("", "end", text=r.path(), values=self._dir_values(r, r.size),
                               open=True, tags=("dir",))
        r.iid = iid
        self.iid_map[iid] = ("d", r)
        self._populate(iid, r)

    def _populate(self, parent_iid, node):
        min_size = self._min_size()
        rows = [(c.size, 0, c) for c in node.dirs if c.size >= min_size]
        if self.show_files_var.get():
            rows += [(f[1], 1, f) for f in node.files if f[1] >= min_size]
        rows.sort(key=lambda t: t[0], reverse=True)
        limit = 1000
        shown = rows[:limit]
        psize = node.size
        for size, kind, obj in shown:
            frac = size / psize if psize else 0
            if kind == 0:
                iid = self.tree.insert(parent_iid, "end", text=obj.name, values=self._dir_values(obj, psize),
                                       tags=self.size_tags(size, "denied" if obj.denied else "dir"))
                obj.iid = iid
                self.iid_map[iid] = ("d", obj)
                if obj.dirs or obj.files:
                    self.dummies.add(self.tree.insert(iid, "end", text="\u2026"))
            else:
                iid = self.tree.insert(parent_iid, "end", text=obj[0], tags=self.size_tags(size, "file"),
                                       values=(fmt_size(size), share_bar(frac), "", fmt_time(obj[2]),
                                               file_type_label(obj[0])))
                self.iid_map[iid] = ("f", node, obj)
                self.file_iids[(id(node), obj[0])] = iid
        total_children = len(node.dirs) + len(node.files)
        hidden = total_children - len(shown)
        if hidden > 0:
            hidden_size = psize - sum(t[0] for t in shown)
            self.tree.insert(parent_iid, "end", tags=("info",),
                             text=f"({hidden:,} smaller or hidden items, {fmt_size(hidden_size)} in total)")

    def _on_tree_open(self, _event=None):
        iid = self.tree.focus()
        children = self.tree.get_children(iid)
        if len(children) == 1 and children[0] in self.dummies:
            self.dummies.discard(children[0])
            self.tree.delete(children[0])
            it = self.iid_map.get(iid)
            if it and it[0] == "d":
                self._populate(iid, it[1])

    def _on_tree_double(self, event):
        row = self.tree.identify_row(event.y)
        it = self.iid_map.get(row)
        if it and it[0] == "f":
            self.reveal_items([it])

    def _refresh_row(self, node):
        iid = node.iid
        if iid and self.tree.exists(iid) and self.iid_map.get(iid, (None, None))[1] is node:
            psize = node.parent.size if node.parent else node.size
            self.tree.item(iid, values=self._dir_values(node, psize))

    # ---- Search & Filter tab ----------------------------------------------

    def _build_search_tab(self):
        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="  Search & Filter  ")
        filt = ttk.LabelFrame(f, text=" Filters ", padding=8)
        filt.pack(fill="x")

        self.s_show = tk.StringVar(value="Files")
        self.s_name = tk.StringVar()
        self.s_cat = tk.StringVar(value="All types")
        self.s_ext = tk.StringVar()
        self.s_min = tk.StringVar()
        self.s_min_unit = tk.StringVar(value="MB")
        self.s_max = tk.StringVar()
        self.s_max_unit = tk.StringVar(value="GB")
        self.s_mod = tk.StringVar(value="Any time")
        self.s_limit = tk.StringVar(value="1000")
        self.s_inside = tk.BooleanVar(value=False)

        def lbl(r, c, text):
            ttk.Label(filt, text=text).grid(row=r, column=c, sticky="e", padx=(10, 4), pady=4)

        lbl(0, 0, "Show:")
        ttk.Combobox(filt, textvariable=self.s_show, state="readonly", width=16,
                     values=["Files", "Folders", "Files and Folders"]).grid(row=0, column=1, sticky="w")
        lbl(0, 2, "Name contains:")
        name_entry = ttk.Entry(filt, textvariable=self.s_name, width=24)
        name_entry.grid(row=0, column=3, sticky="w")
        lbl(0, 4, "File type:")
        ttk.Combobox(filt, textvariable=self.s_cat, state="readonly", width=22,
                     values=["All types"] + list(CATEGORIES) + ["Other"]).grid(row=0, column=5, sticky="w")
        lbl(0, 6, "Extensions:")
        ext_entry = ttk.Entry(filt, textvariable=self.s_ext, width=18)
        ext_entry.grid(row=0, column=7, sticky="w")

        lbl(1, 0, "Min size:")
        mn = ttk.Frame(filt)
        mn.grid(row=1, column=1, sticky="w")
        ttk.Entry(mn, textvariable=self.s_min, width=8).pack(side="left")
        ttk.Combobox(mn, textvariable=self.s_min_unit, values=list(SIZE_UNITS), state="readonly",
                     width=4).pack(side="left", padx=3)
        lbl(1, 2, "Max size:")
        mx = ttk.Frame(filt)
        mx.grid(row=1, column=3, sticky="w")
        ttk.Entry(mx, textvariable=self.s_max, width=8).pack(side="left")
        ttk.Combobox(mx, textvariable=self.s_max_unit, values=list(SIZE_UNITS), state="readonly",
                     width=4).pack(side="left", padx=3)
        lbl(1, 4, "Modified:")
        ttk.Combobox(filt, textvariable=self.s_mod, state="readonly", width=22,
                     values=list(MOD_FILTERS)).grid(row=1, column=5, sticky="w")
        lbl(1, 6, "Max results:")
        ttk.Combobox(filt, textvariable=self.s_limit, width=8,
                     values=["100", "500", "1000", "5000", "20000"]).grid(row=1, column=7, sticky="w")

        row2 = ttk.Frame(filt)
        row2.grid(row=2, column=0, columnspan=8, sticky="w", pady=(6, 0))
        ttk.Checkbutton(row2, text="Only inside the folder selected in the 'Folders & Files' tab",
                        variable=self.s_inside).pack(side="left", padx=(10, 20))
        ttk.Button(row2, text="Search", style="Big.TButton", command=self.run_search).pack(side="left", padx=4)
        ttk.Button(row2, text="Reset Filters", command=self.reset_filters).pack(side="left", padx=4)
        ttk.Label(row2, text="Name accepts * and ? wildcards.  Extensions: e.g.  mp4, mkv, zip",
                  foreground="#777").pack(side="left", padx=14)
        for w in (name_entry, ext_entry):
            w.bind("<Return>", lambda e: self.run_search())

        frame, self.results = self._make_tree(
            f, ("size", "type", "modified", "location"),
            ("Name", "Size", "Type", "Modified", "Location"),
            (320, 100, 130, 140, 520), anchors={"size": "e"})
        self.results.configure(show="tree headings")
        self.results.column("#0", stretch=False)
        frame.pack(fill="both", expand=True, pady=(8, 0))
        for col in ("#0", "size", "type", "modified", "location"):
            self.results.heading(col, command=lambda c=col: self.sort_results(c))
        self.results.bind("<Double-1>", lambda e: self.reveal_items(self.results_selected_items()))

        bottom = ttk.Frame(f)
        bottom.pack(fill="x", pady=(6, 0))
        get = self.results_selected_items
        self._bind_item_keys(self.results, get)
        self._action_bar(bottom, get).pack(side="left")
        self.results_status = tk.StringVar()
        ttk.Label(bottom, textvariable=self.results_status, font=self.bold).pack(side="right")

    def results_selected_items(self):
        return [self.results_map[i] for i in self.results.selection() if i in self.results_map]

    def reset_filters(self):
        self.s_show.set("Files")
        self.s_name.set("")
        self.s_cat.set("All types")
        self.s_ext.set("")
        self.s_min.set("")
        self.s_max.set("")
        self.s_mod.set("Any time")
        self.s_inside.set(False)

    def _parse_size(self, text, unit):
        text = text.strip().replace(",", "")
        if not text:
            return None
        return float(text) * SIZE_UNITS[unit]

    def run_search(self):
        if self.scan_root is None:
            messagebox.showinfo(APP_NAME, "Scan a drive or folder first (click a drive at the top).")
            return
        start = self.scan_root
        if self.s_inside.get():
            folders = [it[1] for it in self.tree_selected_items() if it[0] == "d"]
            if not folders:
                messagebox.showinfo(APP_NAME, "Select a folder in the 'Folders & Files' tab first, "
                                              "or untick 'Only inside the selected folder'.")
                return
            start = folders[0]
        try:
            min_b = self._parse_size(self.s_min.get(), self.s_min_unit.get()) or 0
            max_b = self._parse_size(self.s_max.get(), self.s_max_unit.get())
            limit = max(1, int(self.s_limit.get()))
        except ValueError:
            messagebox.showerror(APP_NAME, "Sizes and 'Max results' must be numbers.")
            return

        show = self.s_show.get()
        want_files = show in ("Files", "Files and Folders")
        want_dirs = show in ("Folders", "Files and Folders")
        pattern = self.s_name.get().strip().lower()
        wildcard = any(ch in pattern for ch in "*?[")
        exts = {("." + e.strip().lstrip(".").lower()) for e in self.s_ext.get().replace(";", ",").split(",")
                if e.strip()}
        cat = self.s_cat.get()
        cat = None if cat == "All types" else cat
        type_filter = bool(exts or cat)
        mod = MOD_FILTERS.get(self.s_mod.get())
        older_than = newer_than = None
        if mod:
            cutoff = time.time() - mod[1] * 86400
            if mod[0] == "older":
                older_than = cutoff
            else:
                newer_than = cutoff

        def name_ok(name):
            if not pattern:
                return True
            n = name.lower()
            return fnmatch.fnmatchcase(n, pattern) if wildcard else pattern in n

        def time_ok(mt):
            if older_than is not None and mt > older_than:
                return False
            if newer_than is not None and mt < newer_than:
                return False
            return True

        def candidates():
            stack = [start]
            while stack:
                node = stack.pop()
                if node.size < min_b:
                    continue     # nothing inside can be big enough
                stack.extend(node.dirs)
                if want_dirs and node is not start and not type_filter:
                    if (max_b is None or node.size <= max_b) and name_ok(node.name) and time_ok(node.mtime):
                        yield (node.size, ("d", node))
                if want_files:
                    for fl in node.files:
                        sz = fl[1]
                        if sz < min_b or (max_b is not None and sz > max_b):
                            continue
                        if exts:
                            if os.path.splitext(fl[0])[1].lower() not in exts:
                                continue
                        elif cat and file_category(fl[0]) != cat:
                            continue
                        if time_ok(fl[2]) and name_ok(fl[0]):
                            yield (sz, ("f", node, fl))

        self.root.config(cursor="watch")
        self.root.update_idletasks()
        try:
            found = heapq.nlargest(limit + 1, candidates(), key=lambda t: t[0])
        finally:
            self.root.config(cursor="")
        truncated = len(found) > limit
        found = found[:limit]

        self.results.delete(*self.results.get_children())
        self.results_map.clear()
        for size, it in found:
            self._insert_result(it)
        total = sum(t[0] for t in found)
        text = f"{len(found):,} results, {fmt_size(total)} in total"
        if truncated:
            text += f"  (showing the {limit:,} largest)"
        self.results_status.set(text)
        self.nb.select(1)

    def _insert_result(self, it):
        size = self.item_size(it)
        loc = it[1].parent.path() if it[0] == "d" and it[1].parent else it[1].path()
        iid = self.results.insert("", "end", text=self.item_name(it),
                                  tags=self.size_tags(size, "dir" if it[0] == "d" else "file"),
                                  values=(fmt_size(size), self.item_type(it), fmt_time(self.item_mtime(it)), loc))
        self.results_map[iid] = it

    def sort_results(self, col):
        keys = {
            "#0": lambda it: self.item_name(it).lower(),
            "size": self.item_size,
            "type": lambda it: self.item_type(it).lower(),
            "modified": self.item_mtime,
            "location": lambda it: self.item_path(it).lower(),
        }
        default_desc = col in ("size", "modified")
        desc = not self.sort_state.get(col, not default_desc)
        self.sort_state = {col: desc}
        rows = sorted(self.results_map.items(), key=lambda kv: keys[col](kv[1]), reverse=desc)
        for index, (iid, _) in enumerate(rows):
            self.results.move(iid, "", index)

    # ---- File Types tab -----------------------------------------------------

    def _build_types_tab(self):
        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="  File Types  ")
        ttk.Label(f, text="How much space each kind of file uses (from the last scan). "
                          "Double-click a type or extension to list those files.",
                  foreground="#777").pack(fill="x", pady=(0, 6))
        frame, self.types = self._make_tree(
            f, ("size", "share", "count"), ("Type / Extension", "Size", "Share", "Files"),
            (320, 110, 200, 110), anchors={"size": "e", "count": "e"})
        frame.pack(fill="both", expand=True)
        self.types.bind("<Double-1>", self._on_type_double)

    def build_types(self):
        self.types.delete(*self.types.get_children())
        self.types_map.clear()
        if not self.scanner:
            return
        by_cat = {}
        for ext, (size, count) in self.scanner.ext_stats.items():
            cat = EXT_TO_CAT.get(ext, "Other")
            rec = by_cat.setdefault(cat, [0, 0, []])
            rec[0] += size
            rec[1] += count
            rec[2].append((size, count, ext))
        total = sum(v[0] for v in by_cat.values()) or 1
        for cat, (size, count, exts) in sorted(by_cat.items(), key=lambda kv: kv[1][0], reverse=True):
            iid = self.types.insert("", "end", text=cat, tags=self.size_tags(size, "dir"),
                                    values=(fmt_size(size), share_bar(size / total), f"{count:,}"))
            self.types_map[iid] = ("cat", cat)
            for esize, ecount, ext in sorted(exts, reverse=True)[:40]:
                eiid = self.types.insert(iid, "end", text=ext if ext else "(no extension)",
                                         tags=self.size_tags(esize, "file"),
                                         values=(fmt_size(esize), share_bar(esize / total), f"{ecount:,}"))
                if ext:
                    self.types_map[eiid] = ("ext", ext)

    def _on_type_double(self, event):
        entry = self.types_map.get(self.types.identify_row(event.y))
        if not entry:
            return
        self.reset_filters()
        if entry[0] == "cat":
            self.s_cat.set(entry[1])
        else:
            self.s_ext.set(entry[1][1:])
        self.run_search()

    # ---- C: Drive Cleanup tab ----------------------------------------------

    def _build_cleanup_tab(self):
        f = ttk.Frame(self.nb, padding=8)
        sd = os.environ.get("SystemDrive", "C:")
        self.nb.add(f, text=f"  {sd} Drive Cleanup  ")
        ttk.Label(f, text=f"Common reasons why the {sd} drive fills up. Select a row to see what it is "
                          f"and what you can safely do about it.", foreground="#777").pack(fill="x", pady=(0, 6))
        frame, self.clean_tree = self._make_tree(
            f, ("size", "safety", "location"), ("What", "Size", "Safe?", "Location"),
            (360, 110, 170, 520), anchors={"size": "e"})
        self.clean_tree.configure(selectmode="browse")
        self.clean_tree.tag_configure("safe", foreground="#2e7d32")
        self.clean_tree.tag_configure("leave", foreground="#9e9e9e")
        frame.pack(fill="both", expand=True)
        self.clean_tree.bind("<<TreeviewSelect>>", self._on_cleanup_select)

        self.advice = tk.Text(f, height=4, wrap="word", relief="flat", bg="#f5f8fc",
                              font=self.font, padx=10, pady=8)
        self.advice.pack(fill="x", pady=(8, 0))
        self.advice.configure(state="disabled")

        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(8, 0))
        ttk.Button(bar, text="Recalculate Sizes", command=self.load_cleanup).pack(side="left", padx=(0, 4))
        ttk.Button(bar, text="Open Location", command=self.cleanup_open).pack(side="left", padx=4)
        self.clean_action_btn = ttk.Button(bar, text="Clean Now", command=self.cleanup_action, state="disabled")
        self.clean_action_btn.pack(side="left", padx=4)
        self.clean_status = tk.StringVar()
        ttk.Label(bar, textvariable=self.clean_status, font=self.bold).pack(side="right")

    def _on_tab_changed(self, _event):
        if self.nb.index("current") == 3 and not self.cleanup_loaded:
            self.load_cleanup()

    def load_cleanup(self):
        self.cleanup_loaded = True
        self.cleanup = cleanup_targets()
        self.clean_tree.delete(*self.clean_tree.get_children())
        for i, t in enumerate(self.cleanup):
            loc = "; ".join(t["paths"]) if t["paths"] else "(all drives)"
            tag = "safe" if t["safety"] == "Safe to clean" else "leave" if t["safety"].startswith("Do not") else ""
            self.clean_tree.insert("", "end", iid=str(i), text=t["name"],
                                   values=("calculating\u2026", t["safety"], loc), tags=(tag,))
        self.clean_status.set("Measuring\u2026")
        targets = list(enumerate(self.cleanup))

        def work():
            for i, t in targets:
                self.post(self._set_cleanup_size, i, self._measure_target(t))
            self.post(self.clean_status.set, "")

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _measure_target(t):
        if t["action"] == "empty_bin":
            return recycle_bin_size()
        sizes = [path_size(p) for p in t["paths"] if os.path.lexists(p)]
        if not sizes:
            return 0 if t["paths"] or t["action"] else None
        known = [s for s in sizes if s is not None]
        return sum(known) if known else None

    def _set_cleanup_size(self, i, size):
        iid = str(i)
        if not self.clean_tree.exists(iid):
            return
        t = self.cleanup[i]
        t["size"] = size
        if size is None:
            text = "protected"
        elif size == 0 and not any(os.path.lexists(p) for p in t["paths"]) and t["action"] != "empty_bin":
            text = "not found"
        else:
            text = fmt_size(size)
        tags = list(self.clean_tree.item(iid, "tags"))
        if size and size >= 10 * 1024 ** 3:
            tags.append("huge")
        elif size and size >= 1024 ** 3:
            tags.append("big")
        self.clean_tree.item(iid, values=(text,) + tuple(self.clean_tree.item(iid, "values")[1:]), tags=tags)

    def _selected_cleanup(self):
        sel = self.clean_tree.selection()
        return self.cleanup[int(sel[0])] if sel else None

    def _on_cleanup_select(self, _event=None):
        t = self._selected_cleanup()
        if not t:
            return
        self.advice.configure(state="normal")
        self.advice.delete("1.0", "end")
        self.advice.insert("1.0", t["advice"])
        self.advice.configure(state="disabled")
        labels = {"clean": "Clean Now", "empty_bin": "Empty Recycle Bin", "hibernate_off": "Turn Off Hibernation",
                  "cleanmgr": "Open Disk Cleanup", "sysprotect": "Open System Protection",
                  "perf_options": "Open Performance Options", "scan": "Scan This Folder",
                  "open": "Scan This Folder"}
        action = t["action"]
        if action == "open" and not any(os.path.isdir(p) for p in t["paths"]):
            action = None
        self.clean_action_btn.configure(text=labels.get(action, "No action"),
                                        state="normal" if action else "disabled")

    def cleanup_open(self):
        t = self._selected_cleanup()
        if not t:
            return
        if t["action"] == "empty_bin":
            os.startfile("shell:RecycleBinFolder")
            return
        for p in t["paths"]:
            if os.path.isdir(p):
                os.startfile(p)
                return
            if os.path.lexists(p):
                subprocess.Popen(f'explorer /select,"{p}"')
                return
        messagebox.showinfo(APP_NAME, "This location does not exist on your computer.")

    def cleanup_action(self):
        t = self._selected_cleanup()
        if not t:
            return
        action = t["action"]
        sd = os.environ.get("SystemDrive", "C:")
        if action == "clean":
            size = t.get("size")
            if not messagebox.askyesno(
                    APP_NAME, f"Delete everything inside:\n\n" + "\n".join(t["paths"]) +
                    f"\n\nAbout {fmt_size(size or 0)} will be freed. Files that are in use are skipped.",
                    icon="warning"):
                return
            i = self.cleanup.index(t)
            self.clean_status.set("Cleaning\u2026")

            def work():
                freed = sum(clean_folder_contents(p) for p in t["paths"] if os.path.lexists(p))
                self.post(self._cleanup_done, i, freed)

            threading.Thread(target=work, daemon=True).start()
        elif action == "empty_bin":
            if messagebox.askyesno(APP_NAME, f"Permanently delete everything in the Recycle Bin "
                                             f"({fmt_size(t.get('size') or 0)})?", icon="warning"):
                empty_recycle_bin()
                self._cleanup_done(self.cleanup.index(t), t.get("size") or 0)
        elif action == "hibernate_off":
            if messagebox.askyesno(APP_NAME, "Turn off Hibernate and Fast Startup to remove hiberfil.sys?\n\n"
                                             "Windows will ask for Administrator permission. You can turn it back "
                                             "on any time with:  powercfg /h on"):
                ctypes.windll.shell32.ShellExecuteW(None, "runas", "powercfg.exe", "/h off", None, 0)
                self.root.after(4000, self.load_cleanup)
                self.root.after(4000, self.refresh_drives)
        elif action == "cleanmgr":
            subprocess.Popen(["cleanmgr.exe", "/d", sd])
        elif action == "sysprotect":
            subprocess.Popen(["SystemPropertiesProtection.exe"])
        elif action == "perf_options":
            subprocess.Popen(["SystemPropertiesPerformance.exe"])
        elif action in ("scan", "open"):
            for p in t["paths"]:
                if os.path.isdir(p):
                    self.start_scan(p)
                    return

    def _cleanup_done(self, i, freed):
        self.clean_status.set(f"Freed {fmt_size(freed)}")
        t = self.cleanup[i]
        self._set_cleanup_size(i, self._measure_target(t))
        self.refresh_drives()

    # ---- actions on items -----------------------------------------------------

    def open_items(self, items):
        if not items:
            messagebox.showinfo(APP_NAME, "Select one or more items first.")
            return
        for it in items[:5]:
            try:
                os.startfile(self.item_path(it))
            except OSError as exc:
                messagebox.showerror(APP_NAME, f"Could not open:\n{self.item_path(it)}\n\n{exc}")

    def reveal_items(self, items):
        if not items:
            messagebox.showinfo(APP_NAME, "Select one or more items first.")
            return
        for it in items[:5]:
            subprocess.Popen(f'explorer /select,"{self.item_path(it)}"')

    def copy_paths(self, items):
        if items:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(self.item_path(it) for it in items))
            self.status_var.set(f"Copied {len(items)} path(s) to the clipboard.")

    def delete_items(self, items, permanent):
        if not items:
            messagebox.showinfo(APP_NAME, "Select one or more items first.")
            return
        if self.busy:
            messagebox.showinfo(APP_NAME, "Please wait - a scan or delete is already running.")
            return
        # A folder that is selected together with its own contents only needs deleting once.
        folders = [it[1] for it in items if it[0] == "d"]
        items = [it for it in items
                 if not any((it[1] if it[0] == "f" else it[1].parent) is not None and
                            (it[1] if it[0] == "f" else it[1].parent).is_inside(f) for f in folders)]
        entries = [(it, self.item_path(it), self.item_size(it)) for it in items]
        for _, path, _ in entries:
            reason = protected_reason(path)
            if reason:
                messagebox.showerror(APP_NAME, f"{path}\n\nis {reason}. Deleting it could break Windows, "
                                               f"so this app will not delete it.")
                return
        total = sum(e[2] for e in entries)
        lines = "\n".join(f"   {fmt_size(s):>10}   {p}" for _, p, s in entries[:12])
        if len(entries) > 12:
            lines += f"\n   \u2026 and {len(entries) - 12} more"
        how = "PERMANENTLY DELETE (this cannot be undone)" if permanent else "move to the Recycle Bin"
        if not messagebox.askyesno(APP_NAME, f"Do you want to {how} {len(entries)} item(s), "
                                             f"{fmt_size(total)} in total?\n\n{lines}", icon="warning"):
            return
        self.busy = True
        self.progress.start(12)
        self.status_var.set("Deleting\u2026")

        def work():
            done = []
            for it, path, size in entries:
                ok = delete_permanently(path) if permanent else send_to_recycle_bin(path)
                done.append((it, path, size, ok))
            self.post(self._after_delete, done, permanent)

        threading.Thread(target=work, daemon=True).start()

    def _after_delete(self, done, permanent):
        self.busy = False
        self.progress.stop()
        freed = 0
        failed = []
        for it, path, size, ok in done:
            if ok:
                freed += size
                self.remove_from_model(it)
            else:
                failed.append(path)
                if it[0] == "d" and os.path.isdir(path):
                    self.rescan_node(it[1])     # partly deleted - refresh its real size
        if permanent:
            msg = f"Deleted {len(done) - len(failed)} item(s) and freed {fmt_size(freed)}."
        else:
            msg = (f"Moved {len(done) - len(failed)} item(s), {fmt_size(freed)}, to the Recycle Bin. "
                   f"Empty the Recycle Bin to actually free the space.")
        self.status_var.set(msg)
        if failed:
            messagebox.showwarning(APP_NAME, msg + "\n\nThese could not be deleted completely (files in use, "
                                   "no permission, or cancelled):\n\n" + "\n".join(failed[:15]))
        self.refresh_drives()
        if self.cleanup_loaded:
            self.load_cleanup()

    def remove_from_model(self, it):
        if it[0] == "d":
            node = it[1]
            parent = node.parent
            if parent is None:              # the scanned folder itself was deleted
                self.scan_root = None
                self._clear_views()
                return
            try:
                parent.dirs.remove(node)
            except ValueError:
                return
            dsize, dfiles, ddirs = node.size, node.nfiles, node.ndirs + 1
            iid = node.iid
            if iid and self.tree.exists(iid) and self.iid_map.get(iid, (None, None))[1] is node:
                self.tree.delete(iid)
                self.iid_map.pop(iid, None)
        else:
            parent, fl = it[1], it[2]
            try:
                parent.files.remove(fl)
            except ValueError:
                return
            dsize, dfiles, ddirs = fl[1], 1, 0
            iid = self.file_iids.pop((id(parent), fl[0]), None)
            if iid and self.tree.exists(iid):
                self.tree.delete(iid)
                self.iid_map.pop(iid, None)
        n = parent
        while n is not None:
            n.size -= dsize
            n.nfiles -= dfiles
            n.ndirs -= ddirs
            self._refresh_row(n)
            n = n.parent
        self._drop_results(lambda r: r == it or (it[0] == "d" and r[1].is_inside(it[1])))

    def _drop_results(self, pred):
        for riid, rit in list(self.results_map.items()):
            if pred(rit):
                self.results.delete(riid)
                del self.results_map[riid]

    def rescan_selected(self, items):
        folders = [it[1] for it in items if it[0] == "d"]
        if not folders:
            messagebox.showinfo(APP_NAME, "Select a folder to rescan.")
            return
        for node in folders[:3]:
            self.rescan_node(node)

    def rescan_node(self, node):
        sc = Scanner(node.path())
        self.status_var.set(f"Rescanning {node.path()}\u2026")

        def work():
            sc.run()
            self.post(self._apply_rescan, node, sc)

        threading.Thread(target=work, daemon=True).start()

    def _apply_rescan(self, node, sc):
        if self.scan_root is None or not node.is_inside(self.scan_root):
            return
        new = sc.root
        dsize, dfiles, ddirs = new.size - node.size, new.nfiles - node.nfiles, new.ndirs - node.ndirs
        node.dirs = new.dirs
        for c in node.dirs:
            c.parent = node
        node.files = new.files
        node.size, node.nfiles, node.ndirs, node.denied = new.size, new.nfiles, new.ndirs, new.denied
        n = node.parent
        while n is not None:
            n.size += dsize
            n.nfiles += dfiles
            n.ndirs += ddirs
            self._refresh_row(n)
            n = n.parent
        self._refresh_row(node)
        iid = node.iid
        if iid and self.tree.exists(iid) and self.iid_map.get(iid, (None, None))[1] is node:
            children = self.tree.get_children(iid)
            self.dummies.difference_update(children)
            self.tree.delete(*children)
            if self.tree.item(iid, "open"):
                self._populate(iid, node)
            elif node.dirs or node.files:
                self.dummies.add(self.tree.insert(iid, "end", text="\u2026"))
        self._drop_results(lambda r: r[1].is_inside(node))
        self.status_var.set(f"Rescanned {node.path()}: {fmt_size(node.size)}")


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)   # crisp text on high-DPI screens
    except Exception:
        pass
    try:   # own taskbar icon instead of the generic Python one
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("GolpoMotion.DiskSpaceManager")
    except Exception:
        pass
    root = tk.Tk()
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    icon = os.path.join(base, "disk_manager.ico")
    if os.path.exists(icon):
        try:
            root.iconbitmap(default=icon)
        except Exception:
            pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
