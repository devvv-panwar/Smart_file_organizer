import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path
import shutil, os, json
from datetime import datetime
import threading, queue
import hashlib
import time
import sys

# optional charting
try:
    import matplotlib
    matplotlib.use('Agg')  # safe backend for non-GUI environments
    import matplotlib.pyplot as plt
    MATPLOTLIB_AVAILABLE = True
except Exception:
    MATPLOTLIB_AVAILABLE = False

LOG_FILENAME = "organizer_log.json"
CHUNK_SIZE = 1024 * 512  # 512 KB

# ---------------- helpers ----------------
ICON_MAP = {
    'Images': '📷',
    'Documents': '📄',
    'Audio': '🎵',
    'Videos': '🎬',
    'Archives': '🗜️',
    'Code': '💻',
    'NO_EXT': '📁'
}

EXT_TO_FOLDER = {
    'jpg':'Images','jpeg':'Images','png':'Images','gif':'Images','bmp':'Images','svg':'Images',
    'pdf':'Documents','docx':'Documents','doc':'Documents','txt':'Documents','md':'Documents',
    'ppt':'Presentations','pptx':'Presentations',
    'xlsx':'Spreadsheets','xls':'Spreadsheets','csv':'Spreadsheets',
    'mp3':'Audio','wav':'Audio','flac':'Audio',
    'mp4':'Videos','mkv':'Videos','mov':'Videos','avi':'Videos',
    'zip':'Archives','rar':'Archives','7z':'Archives','tar':'Archives','gz':'Archives',
    'py':'Code','js':'Code','html':'Code','css':'Code','java':'Code','c':'Code','cpp':'Code',
}
def ext_folder_name(ext: str):
    if not ext:
        return "NO_EXT"
    return EXT_TO_FOLDER.get(ext.lower(), ext.upper())


def md5_of_file(p: Path, chunk=1024*1024):
    h = hashlib.md5()
    try:
        with p.open('rb') as f:
            while True:
                data = f.read(chunk)
                if not data:
                    break
                h.update(data)
    except Exception:
        return None
    return h.hexdigest()


def get_mod_monthfolder(path: Path):
    ts = path.stat().st_mtime
    dt = datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m")


def get_mod_dayfolder(path: Path):
    ts = path.stat().st_mtime
    dt = datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m-%d")


def build_file_list(target: Path, recursive: bool=True, ignore_dirs=None):
    ignore_dirs = set(p.resolve() for p in (ignore_dirs or []))
    files = []
    if recursive:
        for p in target.rglob('*'):
            if p.is_file():
                if any(str(p.resolve()).startswith(str(d)) for d in ignore_dirs):
                    continue
                files.append(p)
    else:
        for p in target.iterdir():
            if p.is_file():
                files.append(p)
    return files


def make_log_entry(moves, mode, timestamp=None):
    if timestamp is None:
        timestamp = datetime.now().isoformat()
    return {"timestamp": timestamp, "mode": mode, "moves": [{"src": str(src), "dst": str(dst)} for src, dst in moves]}


def read_log(log_path: Path):
    if not log_path.exists():
        return []
    try:
        with log_path.open('r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return []


def write_log_entry(log_path: Path, entry):
    data = read_log(log_path)
    data.append(entry)
    with log_path.open('w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)


def safe_ensure_parent(p: Path):
    p.parent.mkdir(parents=True, exist_ok=True)

# buffered copy with progress
def safe_copy_stream(src: Path, dst: Path, cancel_event, progress_fn=None):
    dst_parent = dst.parent
    dst_parent.mkdir(parents=True, exist_ok=True)
    base = dst.stem
    suffix = dst.suffix
    candidate = dst
    i = 1
    while candidate.exists():
        candidate = dst_parent / f"{base} ({i}){suffix}"
        i += 1

    total = src.stat().st_size
    copied = 0
    temp = candidate.with_suffix(candidate.suffix + ".part")
    try:
        with src.open('rb') as rf, temp.open('wb') as wf:
            while True:
                if cancel_event.is_set():
                    try:
                        wf.close()
                    except Exception:
                        pass
                    try:
                        temp.unlink(missing_ok=True)
                    except Exception:
                        pass
                    return None
                buf = rf.read(CHUNK_SIZE)
                if not buf:
                    break
                wf.write(buf)
                copied += len(buf)
                if progress_fn:
                    progress_fn(copied, total, str(src), str(candidate))
        temp.replace(candidate)
        return candidate
    except Exception:
        try:
            temp.unlink(missing_ok=True)
        except Exception:
            pass
        raise

# ---------------- Organizer core (supports sub-organize + duplicates + preview selection)

def compute_plan(target_dir: Path, method: str, filters, recursive: bool, dest_base: Path, sub_by_date: bool, date_granularity: str):
    """Return list of planned moves as tuples (src_path, dst_path)"""
    filters = set(x.lower().strip() for x in (filters or []))
    target_dir = target_dir.resolve()
    dest_base = dest_base.resolve() if dest_base else target_dir
    ignore_dirs = [dest_base]
    files = build_file_list(target_dir, recursive=recursive, ignore_dirs=ignore_dirs)
    plan = []
    for f in files:
        if f.name == LOG_FILENAME:
            continue
        ext = f.suffix[1:].lower()
        if filters and ext not in filters:
            continue
        if method == 'extension':
            base_folder = ext_folder_name(ext)
            if sub_by_date:
                date_sub = get_mod_dayfolder(f) if date_granularity == 'YYYY-MM-DD' else get_mod_monthfolder(f)
                dst = dest_base / base_folder / date_sub / f.name
            else:
                dst = dest_base / base_folder / f.name
        elif method == 'date':
            date_folder = get_mod_dayfolder(f) if date_granularity == 'YYYY-MM-DD' else get_mod_monthfolder(f)
            if sub_by_date:
                dst = dest_base / date_folder / ext_folder_name(ext) / f.name
            else:
                dst = dest_base / date_folder / f.name
        else:
            dst = dest_base / f.name
        plan.append((f, dst))
    return plan
# duplicate detection
def find_duplicates(files):
    """Return dict hash -> [Path,...] for duplicates (hash present >1)"""
    hashes = {}
    for p in files:
        h = md5_of_file(p)
        if not h:
            continue
        hashes.setdefault(h, []).append(p)
    dups = {h: lst for h, lst in hashes.items() if len(lst) > 1}
    return dups

# organizer run
def organizer_run(target_dir: Path, method: str, move: bool, dry_run: bool, filters, recursive: bool, dest_base: Path, sub_by_date: bool, date_granularity: str, dup_action: str, cancel_event, progress_fn, output_fn):
    start_time = time.time()
    plan = compute_plan(target_dir, method, filters, recursive, dest_base, sub_by_date, date_granularity)
    # find duplicates among planned source files
    src_files = [s for s, d in plan]
    duplicates = find_duplicates(src_files) if dup_action != 'none' else {}

    moves = []
    stats = {'total_files':0, 'by_folder':{}, 'total_bytes':0}

    for src, dst in plan:
        if cancel_event.is_set():
            output_fn('Operation canceled by user.')
            break
        # handle duplicate decision
        if duplicates:
            # if src is in any duplicate list and action is 'move_to_dups', move all duplicates to duplicates folder
            found_dup = False
            for h, lst in duplicates.items():
                if src in lst:
                    found_dup = True
                    if dup_action == 'skip':
                        output_fn(f"Duplicate skip: {src}")
                        break
                    elif dup_action == 'move_to_dups':
                        dups_folder = (dest_base / 'Duplicates')
                        safe_ensure_parent(dups_folder / src.name)
                        if not dry_run:
                            # copy to duplicates folder
                            result = safe_copy_stream(src, dups_folder / src.name, cancel_event, progress_fn)
                            if result is None:
                                output_fn(f"Copy canceled during duplicate file {src}")
                                cancel_event.set()
                                break
                            output_fn(f"DUPLICATE MOVED: {src} -> {result}")
                            if move:
                                try:
                                    src.unlink()
                                except Exception as e:
                                    output_fn(f"Warning remove original failed: {e}")
                        moves.append((str(src), str(dups_folder / src.name)))
                        stats['total_files'] += 1
                        stats['total_bytes'] += src.stat().st_size
                        stats['by_folder'].setdefault(ext_folder_name(src.suffix[1:].lower()), 0)
                        stats['by_folder'][ext_folder_name(src.suffix[1:].lower())] += 1
                        break
            if found_dup and dup_action == 'skip':
                continue
            if cancel_event.is_set():
                break
            if found_dup and dup_action != 'move_to_dups':
                # handled or skipped above
                continue

        if dry_run:
            output_fn(f"[DRY] {src} -> {dst}")
            moves.append((str(src), str(dst)))
            stats['total_files'] += 1
            try:
                stats['total_bytes'] += src.stat().st_size
            except Exception:
                pass
            stats['by_folder'].setdefault(ext_folder_name(src.suffix[1:].lower()), 0)
            stats['by_folder'][ext_folder_name(src.suffix[1:].lower())] += 1
            continue

        # do buffered copy (for both copy and move so we have progress)
        try:
            def progress_cb(copied, total, s, d):
                progress_fn(copied, total, s, d)
            result = safe_copy_stream(src, dst, cancel_event, progress_fn=progress_cb)
            if result is None:
                output_fn(f"Copy canceled during file {src}")
                break
            output_fn(f"COPIED: {src} -> {result}")
            moves.append((str(src), str(result)))
            stats['total_files'] += 1
            try:
                stats['total_bytes'] += src.stat().st_size
            except Exception:
                pass
            folder_key = ext_folder_name(src.suffix[1:].lower())
            stats['by_folder'].setdefault(folder_key, 0)
            stats['by_folder'][folder_key] += 1
            if move:
                try:
                    src.unlink()
                    output_fn(f"REMOVED SOURCE (move): {src}")
                except Exception as e:
                    output_fn(f"Warning: could not remove source {src}: {e}")
        except Exception as e:
            output_fn(f"Error handling {src} -> {dst}: {e}")

    # write log
    if not dry_run and moves and not cancel_event.is_set():
        write_log_entry(dest_base / LOG_FILENAME, make_log_entry(moves, 'move' if move else 'copy'))
        output_fn(f"Logged {len(moves)} operations to {dest_base / LOG_FILENAME}")

    elapsed = time.time() - start_time
    output_fn('--- Done ---')
    # return stats for dashboard
    return stats

# ---------------- GUI ----------------
class PreviewDialog(tk.Toplevel):
    """Modal dialog to preview planned moves and allow selecting which to run"""
    def __init__(self, parent, plan):
        super().__init__(parent)
        self.title('Preview planned operations')
        self.geometry('800x400')
        self.plan = plan  # list of (src Path, dst Path)
        self.var_map = {}
        self._build()
        self.transient(parent)
        self.grab_set()
        self.wait_window(self)

    def _build(self):
        frm = ttk.Frame(self)
        frm.pack(fill='both', expand=True, padx=8, pady=8)
        lbl = ttk.Label(frm, text='Uncheck items you do not want to include:')
        lbl.pack(anchor='w')
        canvas = tk.Canvas(frm)
        canvas.pack(side='left', fill='both', expand=True)
        scroll = ttk.Scrollbar(frm, orient='vertical', command=canvas.yview)
        scroll.pack(side='right', fill='y')
        inner = ttk.Frame(canvas)
        inner_id = canvas.create_window((0,0), window=inner, anchor='nw')

        def on_config(e):
            canvas.configure(scrollregion=canvas.bbox('all'))
        inner.bind('<Configure>', on_config)
        canvas.configure(yscrollcommand=scroll.set)

        for src, dst in self.plan:
            var = tk.BooleanVar(value=True)
            f = ttk.Checkbutton(inner, text=f"{src}  →  {dst}", variable=var)
            f.pack(anchor='w', fill='x', pady=2)
            self.var_map[str(src)] = var

        btn = ttk.Button(self, text='OK', command=self.destroy)
        btn.pack(pady=6)

    def selected_plan(self):
        # return filtered plan where checkbox True
        return [(Path(s), Path(d)) for s,d in self.plan if self.var_map.get(str(s), tk.BooleanVar()).get()]

class FileOrganizerGUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('File Organizer — Level 1')
        self.geometry('1020x820')

        # state
        self.target_dir = tk.StringVar()
        self.dest_dir = tk.StringVar()
        self.method = tk.StringVar(value='extension')
        self.move_mode = tk.BooleanVar(value=True)
        self.dry_run = tk.BooleanVar(value=False)
        self.ext_filters = tk.StringVar()
        self.recursive = tk.BooleanVar(value=True)
        self.sub_by_date = tk.BooleanVar(value=False)
        self.date_granularity = tk.StringVar(value='YYYY-MM')
        # dup options: none, skip, move_to_dups
        self.dup_action = tk.StringVar(value='none')
        # theme
        self.dark_theme = tk.BooleanVar(value=False)

        # threading queue
        self.queue = queue.Queue()
        self.worker = None
        self.cancel_event = threading.Event()
        self.current_plan = []

        self._build()
        self._periodic_check()

    def _build(self):
        frm = ttk.Frame(self)
        frm.pack(fill='x', padx=10, pady=10)

        ttk.Label(frm, text='Target folder:').grid(row=0, column=0, sticky='w')
        ttk.Entry(frm, textvariable=self.target_dir, width=80).grid(row=0, column=1, sticky='ew')
        ttk.Button(frm, text='Browse', command=self.browse_target).grid(row=0, column=2, padx=6)

        ttk.Label(frm, text='Destination (optional):').grid(row=1, column=0, sticky='w')
        ttk.Entry(frm, textvariable=self.dest_dir, width=80).grid(row=1, column=1, sticky='ew')
        ttk.Button(frm, text='Browse', command=self.browse_dest).grid(row=1, column=2, padx=6)

        mfrm = ttk.LabelFrame(frm, text='Organize by')
        mfrm.grid(row=2, column=0, columnspan=3, pady=8, sticky='ew')
        ttk.Radiobutton(mfrm, text='Extension', variable=self.method, value='extension').grid(row=0, column=0)
        ttk.Radiobutton(mfrm, text='Modification Month (or Day)', variable=self.method, value='date').grid(row=0, column=1)

        ttk.Checkbutton(frm, text='Move files (uncheck to copy)', variable=self.move_mode).grid(row=3, column=0, sticky='w')
        ttk.Checkbutton(frm, text='Dry-run (preview)', variable=self.dry_run).grid(row=3, column=1, sticky='w')
        ttk.Checkbutton(frm, text='Recursive scan', variable=self.recursive).grid(row=3, column=2, sticky='w')

        ttk.Label(frm, text='Extensions to include (space/comma separated, blank = all):').grid(row=4, column=0, columnspan=3, sticky='w')
        ttk.Entry(frm, textvariable=self.ext_filters, width=80).grid(row=5, column=0, columnspan=3, sticky='ew')

        # new options
        optfrm = ttk.Frame(frm)
        optfrm.grid(row=6, column=0, columnspan=3, sticky='ew', pady=6)
        ttk.Checkbutton(optfrm, text='Sub-organize by date inside primary folders', variable=self.sub_by_date).grid(row=0, column=0, sticky='w')
        ttk.Label(optfrm, text='Date granularity:').grid(row=0, column=1, sticky='e')
        gran = ttk.Combobox(optfrm, values=['YYYY-MM','YYYY-MM-DD'], state='readonly', width=12, textvariable=self.date_granularity)
        gran.grid(row=0, column=2, sticky='w', padx=8)

        # duplicates
        dupfrm = ttk.Frame(frm)
        dupfrm.grid(row=7, column=0, columnspan=3, sticky='ew')
        ttk.Label(dupfrm, text='Duplicate handling:').grid(row=0, column=0, sticky='w')
        ttk.Radiobutton(dupfrm, text='None', variable=self.dup_action, value='none').grid(row=0, column=1)
        ttk.Radiobutton(dupfrm, text='Skip duplicates', variable=self.dup_action, value='skip').grid(row=0, column=2)
        ttk.Radiobutton(dupfrm, text='Move duplicates to Duplicates/', variable=self.dup_action, value='move_to_dups').grid(row=0, column=3)

        # theme toggle
        themefrm = ttk.Frame(frm)
        themefrm.grid(row=8, column=0, columnspan=3, pady=6, sticky='ew')
        ttk.Checkbutton(themefrm, text='Dark theme', variable=self.dark_theme, command=self.apply_theme).grid(row=0, column=0, sticky='w')
       arow = ttk.Frame(frm)
        arow.grid(row=9, column=0, columnspan=3, pady=10, sticky='ew')
        arow.columnconfigure((0,1,2,3,4,5), weight=1)
        ttk.Button(arow, text='Preview', command=self.on_preview).grid(row=0, column=0, sticky='ew', padx=3)
        ttk.Button(arow, text='Run', command=self.on_run).grid(row=0, column=1, sticky='ew', padx=3)
        ttk.Button(arow, text='Dry-Run', command=self.on_dryrun).grid(row=0, column=2, sticky='ew', padx=3)
        ttk.Button(arow, text='Cancel', command=self.on_cancel).grid(row=0, column=3, sticky='ew', padx=3)
        ttk.Button(arow, text='Undo Last', command=self.on_undo).grid(row=0, column=4, sticky='ew', padx=3)
        ttk.Button(arow, text='Save Log As...', command=self.save_log).grid(row=0, column=5, sticky='ew', padx=3)

        # progress area
        progfrm = ttk.Frame(self)
        progfrm.pack(fill='x', padx=10, pady=(0,6))
        progfrm.columnconfigure(1, weight=1)
        ttk.Label(progfrm, text='Current file:').grid(row=0, column=0, sticky='w')
        self.current_file_label = ttk.Label(progfrm, text='(idle)')
        self.current_file_label.grid(row=0, column=1, sticky='w')
        self.progress_bar = ttk.Progressbar(progfrm, orient='horizontal', mode='determinate')
        self.progress_bar.grid(row=1, column=0, columnspan=2, sticky='ew', pady=4)
        self.progress_percent_label = ttk.Label(progfrm, text='')
        self.progress_percent_label.grid(row=2, column=0, columnspan=2, sticky='e')

        outfrm = ttk.LabelFrame(self, text='Output / Progress')
        outfrm.pack(fill='both', expand=True, padx=10, pady=(0,10))
        outfrm.rowconfigure(0, weight=1)
        outfrm.columnconfigure(0, weight=1)

        self.output_text = tk.Text(outfrm, wrap='none', height=18)
        self.output_text.grid(row=0, column=0, sticky='nsew')
        yscroll = ttk.Scrollbar(outfrm, orient='vertical', command=self.output_text.yview)
        self.output_text.configure(yscrollcommand=yscroll.set)
        yscroll.grid(row=0, column=1, sticky='ns')
        xscroll = ttk.Scrollbar(outfrm, orient='horizontal', command=self.output_text.xview)
        self.output_text.configure(xscrollcommand=xscroll.set)
        xscroll.grid(row=1, column=0, sticky='ew', columnspan=2)

    # ---------------- UI helpers ----------------
    def apply_theme(self):
        if self.dark_theme.get():
            self.configure(bg='#2e2e2e')
            style = ttk.Style(self)
            try:
                style.theme_use('clam')
            except Exception:
                pass
            self.output_text.configure(bg='#1e1e1e', fg='#dcdcdc')
        else:
            self.configure(bg=None)
            style = ttk.Style(self)
            try:
                style.theme_use('default')
            except Exception:
                pass
            self.output_text.configure(bg='white', fg='black')

    def browse_target(self):
        d = filedialog.askdirectory()
        if d:
            self.target_dir.set(d)

    def browse_dest(self):
        d = filedialog.askdirectory()
        if d:
            self.dest_dir.set(d)

    def _append_output(self, text):
        # decorate with icons where possible
        try:
            # check if it's a COPIED or MOVED line
            if text.startswith('COPIED:') or text.startswith('DUPLICATE MOVED:'):
                # parse src and guess folder
                parts = text.split()
                if len(parts) >= 2:
                    # attempt to show icon based on file extension
                    fname = parts[1]
                    ext = Path(fname).suffix[1:]
                    folder = ext_folder_name(ext)
                    icon = ICON_MAP.get(folder, ICON_MAP.get('NO_EXT'))
                    text = f"{icon} {text}"
        except Exception:
            pass
        self.queue.put({'type':'text','text':text})

    def _update_progress(self, copied, total, src, dst):
        self.queue.put({'type':'progress','copied':copied,'total':total,'src':src,'dst':dst})

    def _periodic_check(self):
        try:
            while True:
                item = self.queue.get_nowait()
                if isinstance(item, dict) and item.get('type') == 'progress':
                    copied = item['copied']
                    total = item['total']
                    src = item['src']
                    percent = int((copied / total) * 100) if total > 0 else 0
                    self.progress_bar['maximum'] = total
                    self.progress_bar['value'] = copied
                    fname = Path(src).name
                    self.current_file_label.config(text=fname)
                    self.progress_percent_label.config(text=f"{percent}% ({copied}/{total} bytes)")
                else:
                    txt = item.get('text') if isinstance(item, dict) else str(item)
                    self.output_text.insert('end', txt + '')
                    self.output_text.see('end')
                    if isinstance(item, dict) and item.get('text'):
                        t = item['text']
                        if t.startswith('COPIED:') or t.startswith('REMOVED SOURCE') or t.startswith('DUPLICATE MOVED') or t.startswith('Error') or t.startswith('--- Done ---'):
                            self.progress_bar['value'] = 0
                            self.progress_bar['maximum'] = 100
                            self.current_file_label.config(text='(idle)')
                            self.progress_percent_label.config(text='')
        except queue.Empty:
            pass
        self.after(120, self._periodic_check)

    # ---------------- Actions ----------------
    def on_preview(self):
        target = self.target_dir.get().strip()
        if not target:
            messagebox.showerror('No target', 'Please choose a target folder.')
            return
        filters = self._parse_filters(self.ext_filters.get())
        plan = compute_plan(Path(target), self.method.get(), filters, self.recursive.get(), Path(self.dest_dir.get()) if self.dest_dir.get().strip() else None, self.sub_by_date.get(), self.date_granularity.get())
        if not plan:
            messagebox.showinfo('Preview', 'No files found to organize with the current filters.')
            return
        dlg = PreviewDialog(self, plan)
        # save selected plan for next run
        self.current_plan = dlg.selected_plan()
        self._append_output(f'Preview selected {len(self.current_plan)} items.')

    def _start_worker(self, plan, move_mode, dry_run, dup_action):
        if self.worker and self.worker.is_alive():
            messagebox.showwarning('Worker running', 'An operation is already running. Please cancel or wait.')
            return
        self.output_text.delete('1.0', 'end')
        self.cancel_event.clear()
        # run organizer in thread using provided plan
        def worker_func():
            # convert plan to temporary small target/dest grouping by calling organizer_run but only for these files
            # we'll reuse organizer_run by creating a temp compute loop here (similar logic)
            start = time.time()
            moves = []
            stats = {'total_files':0,'by_folder':{},'total_bytes':0}
            for src, dst in plan:
                if self.cancel_event.is_set():
                    self._append_output('Operation canceled by user.')
                    break
                srcp = Path(src)
                dstp = Path(dst)
                # duplicate handling is only meaningful across whole set; we do a quick per-file md5 check
                do_copy = True
                if dup_action != 'none':
                    # compute hash and find duplicates among plan
                    # for speed: we compute hash once per file and keep a small map
                    pass
                if dry_run:
                    self._append_output(f'[DRY] {srcp} -> {dstp}')
                    moves.append((str(srcp), str(dstp)))
                    stats['total_files'] += 1
                    try:
                        stats['total_bytes'] += srcp.stat().st_size
                    except Exception:
                        pass
                    stats['by_folder'].setdefault(ext_folder_name(srcp.suffix[1:].lower()),0)
                    stats['by_folder'][ext_folder_name(srcp.suffix[1:].lower())] += 1
                    continue
                # do actual copy (buffered)
                try:
                    def progress_cb(copied, total, s, d):
                        self._update_progress(copied, total, s, d)
                    result = safe_copy_stream(srcp, dstp, self.cancel_event, progress_fn=progress_cb)
                    if result is None:
                        self._append_output(f'Copy canceled during file {srcp}')
                        break
                    self._append_output(f'COPIED: {srcp} -> {result}')
                    moves.append((str(srcp), str(result)))
                    stats['total_files'] += 1
                    try:
                        stats['total_bytes'] += srcp.stat().st_size
                    except Exception:
                        pass
                    key = ext_folder_name(srcp.suffix[1:].lower())
                    stats['by_folder'].setdefault(key, 0)
                    stats['by_folder'][key] += 1
                    if move_mode:
                        try:
                            srcp.unlink()
                            self._append_output(f'REMOVED SOURCE (move): {srcp}')
                        except Exception as e:
                            self._append_output(f'Warning: could not remove source {srcp}: {e}')
                except Exception as e:
                    self._append_output(f'Error handling {srcp} -> {dstp}: {e}')
            # write log
            if moves and not dry_run and not self.cancel_event.is_set():
                write_log_entry(Path(self.dest_dir.get()) if self.dest_dir.get().strip() else Path(self.target_dir.get()) / LOG_FILENAME, make_log_entry(moves, 'move' if move_mode else 'copy'))
            elapsed = time.time() - start
            self._append_output('--- Done ---')
            # show dashboard
            self._show_dashboard(stats, elapsed)
        self.worker = threading.Thread(target=worker_func, daemon=True)
        self.worker.start()

    def on_run(self):
        # if preview was used and current_plan set, use it; otherwise compute plan now
        plan = self.current_plan if self.current_plan else compute_plan(Path(self.target_dir.get()), self.method.get(), self._parse_filters(self.ext_filters.get()), self.recursive.get(), Path(self.dest_dir.get()) if self.dest_dir.get().strip() else None, self.sub_by_date.get(), self.date_granularity.get())
        if not plan:
            messagebox.showinfo('Run', 'No files to process.')
            return
        # convert plan to list of (src string, dst string)
        plan_list = [(str(s), str(d)) for s,d in plan]
        self._start_worker(plan_list, self.move_mode.get(), False, self.dup_action.get())

    def on_dryrun(self):
        plan = compute_plan(Path(self.target_dir.get()), self.method.get(), self._parse_filters(self.ext_filters.get()), self.recursive.get(), Path(self.dest_dir.get()) if self.dest_dir.get().strip() else None, self.sub_by_date.get(), self.date_granularity.get())
        if not plan:
            messagebox.showinfo('Dry run', 'No files to process.')
            return
        plan_list = [(str(s), str(d)) for s,d in plan]
        self._start_worker(plan_list, self.move_mode.get(), True, self.dup_action.get())

    def on_cancel(self):
        if self.worker and self.worker.is_alive():
            self.cancel_event.set()
            self._append_output('Cancellation requested. Please wait a moment for current file to abort.')
        else:
            self._append_output('No running task to cancel.')

    def on_undo(self):
        dest = Path(self.dest_dir.get()) if self.dest_dir.get().strip() else Path(self.target_dir.get())
        log_path = dest / LOG_FILENAME
        if not log_path.exists():
            messagebox.showinfo('No log', f'No log found at {log_path}')
            return
        def _undo_thread():
            count = 0
            try:
                count = undo_last(log_path, output_fn=lambda s: self.queue.put({'type':'text','text':s}))
            finally:
                self.queue.put({'type':'text','text':f'Undo finished. Restored {count} files.'})
        threading.Thread(target=_undo_thread, daemon=True).start()

    def _start_worker(self, plan, move_mode, dry_run, dup_action):
        # wrapper left for compatibility (now called by on_run/on_dryrun)
        self._start_worker_original(plan, move_mode, dry_run, dup_action)

    def _start_worker_original(self, plan, move_mode, dry_run, dup_action):
        # kept for naming stability
        if self.worker and self.worker.is_alive():
            messagebox.showwarning('Worker running', 'An operation is already running. Please cancel or wait.')
            return
        self.output_text.delete('1.0', 'end')
        self.cancel_event.clear()
        # actual worker uses plan passed in on_run/on_dryrun
        def worker_func():
            start = time.time()
            moves = []
            stats = {'total_files':0,'by_folder':{},'total_bytes':0}
            for src, dst in plan:
                if self.cancel_event.is_set():
                    self._append_output('Operation canceled by user.')
                    break
                srcp = Path(src)
                dstp = Path(dst)
                if dry_run:
                    self._append_output(f'[DRY] {srcp} -> {dstp}')
                    moves.append((str(srcp), str(dstp)))
                    stats['total_files'] += 1
                    try:
                        stats['total_bytes'] += srcp.stat().st_size
                    except Exception:
                        pass
                    stats['by_folder'].setdefault(ext_folder_name(srcp.suffix[1:].lower()),0)
                    stats['by_folder'][ext_folder_name(srcp.suffix[1:].lower())] += 1
                    continue
                try:
                    def progress_cb(copied, total, s, d):
                        self._update_progress(copied, total, s, d)
                    result = safe_copy_stream(srcp, dstp, self.cancel_event, progress_fn=progress_cb)
                    if result is None:
                        self._append_output(f'Copy canceled during file {srcp}')
                        break
                    self._append_output(f'COPIED: {srcp} -> {result}')
                    moves.append((str(srcp), str(result)))
                    stats['total_files'] += 1
                    try:
                        stats['total_bytes'] += srcp.stat().st_size
                    except Exception:
                        pass
                    key = ext_folder_name(srcp.suffix[1:].lower())
                    stats['by_folder'].setdefault(key, 0)
                    stats['by_folder'][key] += 1
                    if move_mode:
                        try:
                            srcp.unlink()
                            self._append_output(f'REMOVED SOURCE (move): {srcp}')
                        except Exception as e:
                            self._append_output(f'Warning: could not remove source {srcp}: {e}')
                except Exception as e:
                    self._append_output(f'Error handling {srcp} -> {dstp}: {e}')
            # write log
            if moves and not dry_run and not self.cancel_event.is_set():
                dest = Path(self.dest_dir.get()) if self.dest_dir.get().strip() else Path(self.target_dir.get())
                write_log_entry(dest / LOG_FILENAME, make_log_entry(moves, 'move' if move_mode else 'copy'))
            elapsed = time.time() - start
            self._append_output('--- Done ---')
            self._show_dashboard(stats, elapsed)
        self.worker = threading.Thread(target=worker_func, daemon=True)
        self.worker.start()

    def _parse_filters(self, s: str):
        if not s.strip():
            return []
        parts = [p.strip().lstrip('.') for p in s.replace(',', ' ').split() if p.strip()]
        return parts

    def _show_dashboard(self, stats, elapsed):
        # show a small summary window with table and optional chart
        win = tk.Toplevel(self)
        win.title('Run Summary')
        win.geometry('600x400')
        frm = ttk.Frame(win)
        frm.pack(fill='both', expand=True, padx=8, pady=8)
        ttk.Label(frm, text=f"Total files processed: {stats.get('total_files',0)}").pack(anchor='w')
        total_bytes = stats.get('total_bytes',0)
        ttk.Label(frm, text=f"Total bytes: {total_bytes} bytes").pack(anchor='w')
        ttk.Label(frm, text=f"Time taken: {elapsed:.2f} seconds").pack(anchor='w')
        ttk.Separator(frm).pack(fill='x', pady=6)
        # Treeview of counts by folder
        tr = ttk.Treeview(frm, columns=('count','bytes'), show='headings')
        tr.heading('count', text='Count')
        tr.heading('bytes', text='Bytes (approx)')
        tr.pack(fill='both', expand=True)
        for k,v in stats.get('by_folder', {}).items():
            tr.insert('', 'end', values=(k, v))
        # optional chart
        if MATPLOTLIB_AVAILABLE and stats.get('by_folder'):
            labels = list(stats['by_folder'].keys())
            values = list(stats['by_folder'].values())
            fig, ax = plt.subplots(figsize=(4,2.5))
            ax.bar(labels, values)
            ax.set_title('Files per category')
            ax.set_ylabel('Count')
            fig.tight_layout()
            # save to temp image and show
            tmp = Path.cwd() / 'tmp_chart.png'
            fig.savefig(tmp)
            try:
                img = tk.PhotoImage(file=str(tmp))
                lbl = ttk.Label(frm, image=img)
                lbl.image = img
                lbl.pack()
            except Exception:
                pass
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    def save_log(self):
        dest = filedialog.asksaveasfilename(defaultextension='.txt', filetypes=[('Text files','*.txt'),('All files','*.*')])
        if not dest:
            return
        try:
            with open(dest, 'w', encoding='utf-8') as f:
                f.write(self.output_text.get('1.0', 'end'))
            messagebox.showinfo('Saved', f'Log saved to {dest}')
        except Exception as e:
            messagebox.showerror('Error', f'Failed to save log: {e}')

# ---------------- undo helper ----------------
def undo_last(log_path: Path, output_fn=print):
    data = read_log(log_path)
    if not data:
        output_fn('No log entries to undo.')
        return 0
    last = data.pop()
    moves = last.get('moves', [])
    undone = 0
    for m in reversed(moves):
        src = Path(m['src'])
        dst = Path(m['dst'])
        if dst.exists():
            try:
                dst_parent = src.parent
                dst_parent.mkdir(parents=True, exist_ok=True)
                candidate = src
                i = 1
                while candidate.exists():
                    candidate = src.parent / f"{src.stem} (restored {i}){src.suffix}"
                    i += 1
                shutil.move(str(dst), str(candidate))
                undone += 1
                output_fn(f'Restored: {dst} -> {candidate}')
            except Exception as e:
                output_fn(f'Failed to restore {dst} -> {src}: {e}')
        else:
            output_fn(f'Warning: {dst} not found during undo; skipping.')
    with log_path.open('w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)
    output_fn(f'Undo completed. Restored {undone} files.')
    return undone

# ---------------- main ----------------
if __name__ == '__main__':
    app = FileOrganizerGUI()
    app.mainloop()
