"""Desktop interface for Quark downloads and aria2 speed comparisons."""

import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from tkinter import filedialog, ttk
from urllib.parse import urlsplit

import httpx

from quark_aria2 import aria2_options, get_download_info, load_cookie


BENCHMARK_SECONDS = 15
MAX_CONNECTIONS = 16
MIB = 1024 ** 2
BACKGROUND = '#101923'
PANEL = '#172532'
FOREGROUND = '#edf4f8'
MUTED = '#a6b8c7'
ACCENT = '#52e0bc'


class Cancelled(Exception):
    pass


@contextmanager
def aria2_session():
    executable = shutil.which('aria2c')
    if executable is None:
        raise RuntimeError('aria2c is missing. Install aria2 or launch this app from a terminal with aria2 on PATH.')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    secret = secrets.token_urlsafe(24)
    command = [executable, '--no-conf=true', '--enable-rpc=true', '--rpc-listen-all=false',
               f'--rpc-listen-port={port}', f'--rpc-secret={secret}', '--follow-torrent=false',
               '--follow-metalink=false', '--enable-dht=false', '--enable-dht6=false']
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    try:
        with httpx.Client(timeout=1.5, trust_env=False) as client:
            def call(method, *params):
                response = client.post(f'http://127.0.0.1:{port}/jsonrpc', json={
                    'jsonrpc': '2.0', 'id': 'quark', 'method': f'aria2.{method}',
                    'params': [f'token:{secret}', *params],
                }).json()
                if 'result' not in response:
                    raise RuntimeError('aria2 rejected a transfer request.')
                return response['result']

            deadline = time.monotonic() + 5
            while True:
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError('Could not start the local aria2 transfer process.')
                try:
                    call('getVersion')
                except (httpx.ConnectError, httpx.TimeoutException):
                    time.sleep(0.1)
                else:
                    break
            yield call
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def transfer(file_info, directory, connections, cookie, cancel, progress, seconds=None):
    """Run one transfer, returning measured bytes per second for timed samples."""
    options = aria2_options(file_info, directory, connections, cookie)
    name = file_info['name']
    if not name or name in ('.', '..') or Path(name).name != name or '\\' in name or '\0' in name:
        raise ValueError('Quark returned an invalid filename.')
    target = directory / name
    marker = directory / f'{name}.aria2'
    if target.is_symlink() or marker.is_symlink() or (target.exists() and not marker.is_file()):
        raise FileExistsError(f'{name} already exists. Choose another output folder.')
    options.update({'auto-file-renaming': 'false', 'allow-overwrite': 'false',
                    'continue': 'true' if marker.is_file() else 'false'})
    if seconds is not None:
        options['file-allocation'] = 'none'

    with aria2_session() as call:
        if cancel.is_set():
            raise Cancelled
        start = time.monotonic()
        gid = call('addUri', [file_info['url']], options)
        keys = ['status', 'totalLength', 'completedLength', 'downloadSpeed', 'connections', 'errorCode']
        while True:
            status = call('tellStatus', gid, keys)
            elapsed = time.monotonic() - start
            completed = int(status['completedLength'])
            total = int(status['totalLength']) or file_info['size']
            progress(completed, total, int(status['downloadSpeed']), int(status['connections']))
            state = status['status']
            if cancel.is_set():
                raise Cancelled
            if state in ('error', 'removed'):
                raise RuntimeError(f'aria2 could not download {name} (code {status.get("errorCode", "unknown")}).')
            if state == 'complete' or (seconds is not None and elapsed >= seconds):
                if not completed and seconds is not None:
                    raise RuntimeError('No data arrived during the speed test.')
                return completed / max(elapsed, 0.001)
            delay = min(0.5, max(0, seconds - elapsed)) if seconds is not None else 0.5
            if cancel.wait(delay):
                raise Cancelled


def run_job(mode, link, directory, connections, allow_save, cancel, emit):
    try:
        if cancel.is_set():
            raise Cancelled
        try:
            cookie = load_cookie(cookie_env=os.environ.get('QUARK_COOKIE'))
        except (SyntaxError, ValueError, TypeError, AttributeError):
            raise RuntimeError('The saved Quark sign-in is unreadable. Run quark_login.py again.') from None
        if not cookie:
            raise RuntimeError('No Quark sign-in found. Run quark_login.py first.')

        def report(message):
            if cancel.is_set():
                raise Cancelled
            if message.startswith(('[*]', '[-]')):
                emit('message', message[4:])

        files = get_download_info(link, cookie, report=report, save_to_drive=allow_save and mode == 'download')

        def progress(done, total, rate, active):
            emit('progress', (done, total, rate, active))

        if mode == 'benchmark':
            target = max(files, key=lambda file: file['size'])
            with tempfile.TemporaryDirectory(prefix='quark-speed-') as temporary:
                rates = []
                for count in (1, connections):
                    emit('stage', f'Testing {count} connection{"s" if count != 1 else ""} · {target["name"]}')
                    sample = Path(temporary) / str(count)
                    sample.mkdir()
                    rates.append(transfer(target, sample, count, cookie, cancel, progress, BENCHMARK_SECONDS))
            emit('benchmark', tuple(rates))
            emit('done', 'Speed test complete. Temporary downloads cleared.')
        else:
            for index, file in enumerate(files, start=1):
                emit('stage', f'{index} of {len(files)} · {file["name"]}')
                transfer(file, directory, connections, cookie, cancel, progress)
            emit('done', f'Downloaded {len(files)} file(s) to {directory}.')
    except Cancelled:
        emit('done', 'Stopped.' if mode == 'benchmark' else 'Stopped. Partial downloads can resume in the same folder.')
    except SystemExit:
        emit('done', None)
    except httpx.HTTPError:
        emit('done', 'A network request failed. Check your connection and try again.')
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as error:
        emit('done', str(error))


class QuarkApp:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = self.closing = False
        self.samples = deque(maxlen=100)
        self.link = tk.StringVar()
        self.folder = tk.StringVar(value=str(Path.home() / 'Downloads'))
        self.connections = tk.StringVar(value=str(MAX_CONNECTIONS))
        self.allow_save = tk.BooleanVar()
        self.message = tk.StringVar(value='Paste a Quark share link to get started.')
        self.stage = tk.StringVar(value='Ready')
        self.progress_label = tk.StringVar(value='Waiting for a transfer')
        self.live = tk.StringVar(value='—')
        self.baseline = tk.StringVar(value='—')
        self.parallel = tk.StringVar(value='—')
        self.change = tk.StringVar(value='—')
        self.parallel_label = tk.StringVar(value='Selected connections')

        root.title('Quark Downloader')
        root.geometry('820x650')
        root.minsize(660, 590)
        root.configure(background=BACKGROUND)
        root.protocol('WM_DELETE_WINDOW', self.close)
        style = ttk.Style(root)
        style.configure('Dark.TFrame', background=BACKGROUND)
        style.configure('Card.TFrame', background=PANEL)
        style.configure('Heading.TLabel', background=BACKGROUND, foreground=FOREGROUND,
                        font=('TkDefaultFont', 25, 'bold'))
        style.configure('Text.TLabel', background=BACKGROUND, foreground=FOREGROUND)
        style.configure('Muted.TLabel', background=BACKGROUND, foreground=MUTED)
        style.configure('Metric.TLabel', background=PANEL, foreground=ACCENT,
                        font=('TkDefaultFont', 19, 'bold'))
        style.configure('MetricCaption.TLabel', background=PANEL, foreground=MUTED)

        panel = ttk.Frame(root, style='Dark.TFrame', padding=24)
        panel.pack(fill='both', expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(8, weight=1)
        ttk.Label(panel, text='Quark Downloader', style='Heading.TLabel').grid(row=0, sticky='w', pady=(0, 14))

        fields = ttk.Frame(panel, style='Dark.TFrame')
        fields.grid(row=1, sticky='ew')
        fields.columnconfigure(1, weight=1)
        ttk.Label(fields, text='Share link', style='Text.TLabel').grid(row=0, column=0, sticky='w', padx=(0, 10))
        link_entry = ttk.Entry(fields, textvariable=self.link)
        link_entry.grid(row=0, column=1, columnspan=2, sticky='ew', pady=(0, 7))
        link_entry.focus_set()
        ttk.Label(fields, text='Save to', style='Text.TLabel').grid(row=1, column=0, sticky='w')
        folder_entry = ttk.Entry(fields, textvariable=self.folder)
        folder_entry.grid(row=1, column=1, sticky='ew')
        browse = ttk.Button(fields, text='Choose…', command=self.choose_folder)
        browse.grid(row=1, column=2, sticky='e', padx=(8, 0))

        actions = ttk.Frame(panel, style='Dark.TFrame')
        actions.grid(row=2, sticky='ew', pady=(13, 4))
        ttk.Label(actions, text='Connections', style='Text.TLabel').pack(side='left', padx=(0, 6))
        spin = ttk.Spinbox(actions, from_=1, to=MAX_CONNECTIONS, textvariable=self.connections, width=4)
        spin.pack(side='left', padx=(0, 10))
        download = ttk.Button(actions, text='Download', command=lambda: self.start('download'))
        download.pack(side='left', padx=(0, 6))
        benchmark = ttk.Button(actions, text='Compare speeds', command=lambda: self.start('benchmark'))
        benchmark.pack(side='left', padx=(0, 6))
        self.stop_button = ttk.Button(actions, text='Stop', command=self.stop, state='disabled')
        self.stop_button.pack(side='left')

        settings = ttk.Frame(panel, style='Dark.TFrame')
        settings.grid(row=3, sticky='ew', pady=(0, 12))
        ttk.Label(settings, text='Speed test: up to 15 seconds per setting on the same file.',
                  style='Muted.TLabel').pack(anchor='w')
        import_option = tk.Checkbutton(settings, text='Allow saving to Quark Drive during downloads',
                                       variable=self.allow_save, bg=BACKGROUND, fg=MUTED,
                                       activebackground=BACKGROUND, activeforeground=FOREGROUND,
                                       selectcolor=BACKGROUND, highlightthickness=0, borderwidth=0)
        import_option.pack(anchor='w')
        self.controls = (link_entry, folder_entry, browse, spin, download, benchmark, import_option)

        metrics = ttk.Frame(panel, style='Dark.TFrame')
        metrics.grid(row=4, sticky='ew', pady=(0, 12))
        metrics.columnconfigure((0, 1, 2, 3), weight=1, uniform='speed')
        for column, (label, variable) in enumerate((('Live speed', self.live), ('1 connection', self.baseline),
                                                     (self.parallel_label, self.parallel), ('Speed change', self.change))):
            card = ttk.Frame(metrics, style='Card.TFrame', padding=(10, 8))
            card.grid(row=0, column=column, sticky='nsew', padx=(0, 6) if column < 3 else 0)
            caption = ttk.Label(card, style='MetricCaption.TLabel')
            if isinstance(label, tk.StringVar):
                caption.configure(textvariable=label)
            else:
                caption.configure(text=label)
            caption.pack(anchor='w')
            ttk.Label(card, textvariable=variable, style='Metric.TLabel').pack(anchor='w')

        ttk.Label(panel, textvariable=self.stage, style='Text.TLabel', wraplength=600).grid(row=5, sticky='w')
        self.bar = ttk.Progressbar(panel, maximum=1)
        self.bar.grid(row=6, sticky='ew', pady=(5, 3))
        ttk.Label(panel, textvariable=self.progress_label, style='Muted.TLabel').grid(row=7, sticky='w', pady=(0, 8))
        self.chart = tk.Canvas(panel, bg=PANEL, highlightthickness=0, height=110)
        self.chart.grid(row=8, sticky='nsew')
        self.chart.bind('<Configure>', self.draw_chart)
        ttk.Label(panel, textvariable=self.message, style='Text.TLabel', wraplength=600).grid(row=9, sticky='w', pady=(9, 0))

    def choose_folder(self):
        folder = filedialog.askdirectory(parent=self.root, initialdir=self.folder.get(), mustexist=True)
        if folder:
            self.folder.set(folder)

    def start(self, mode):
        link = self.link.get().strip()
        try:
            url = urlsplit(link)
            if url.scheme != 'https' or url.netloc != 'pan.quark.cn' or not re.fullmatch(r'/s/[\w-]+/?', url.path):
                raise ValueError('Enter a Quark share link starting with https://pan.quark.cn/s/.')
            try:
                connections = int(self.connections.get())
            except ValueError:
                connections = 0
            if not 1 <= connections <= MAX_CONNECTIONS:
                raise ValueError('Choose 1 to 16 connections.')
            if mode == 'benchmark' and connections == 1:
                raise ValueError('Choose at least 2 connections for a comparison.')
            folder = Path(self.folder.get()).expanduser().resolve()
            if mode == 'download' and (not self.folder.get().strip() or not folder.is_dir()):
                raise ValueError('Choose an existing output folder.')
        except (ValueError, OSError) as error:
            self.message.set(str(error))
            return

        self.busy = True
        self.cancel.clear()
        self.reset_progress('Opening Quark share…')
        self.message.set('Using your saved Quark sign-in.')
        if mode == 'benchmark':
            self.baseline.set('—')
            self.parallel.set('—')
            self.change.set('—')
            self.parallel_label.set(f'{connections} connections')
        for control in self.controls:
            control.configure(state='disabled')
        self.stop_button.configure(state='normal')
        threading.Thread(target=run_job, args=(mode, link, folder, connections, self.allow_save.get(),
                                                self.cancel, self.emit)).start()
        self.root.after(60, self.read_events)

    def emit(self, event, value):
        self.events.put((event, value))

    def reset_progress(self, title):
        self.stage.set(title)
        self.progress_label.set('Waiting for a transfer')
        self.live.set('—')
        self.bar['value'] = 0
        self.samples.clear()
        self.draw_chart()

    def read_events(self):
        while True:
            try:
                event, value = self.events.get_nowait()
            except queue.Empty:
                break
            if event == 'progress':
                self.update_progress(*value)
            elif event == 'stage':
                self.reset_progress(value)
            elif event == 'benchmark':
                baseline, parallel = value
                self.baseline.set(f'{baseline / MIB:.2f} MiB/s')
                self.parallel.set(f'{parallel / MIB:.2f} MiB/s')
                self.change.set(f'{(parallel / baseline - 1) * 100:+.0f}%')
            elif event == 'done':
                self.finish(value)
            else:
                self.message.set(value)
        if self.busy:
            self.root.after(60, self.read_events)

    def update_progress(self, done, total, speed, active):
        self.live.set(f'{speed / MIB:.2f} MiB/s')
        size = f'{done / MIB:,.1f} / {total / MIB:,.1f} MiB' if total else f'{done / MIB:,.1f} MiB'
        self.progress_label.set(f'{size}  ·  {active} active connection{"s" if active != 1 else ""}')
        self.bar['value'] = min(1, done / total) if total else 0
        self.samples.append(speed / MIB)
        self.draw_chart()

    def draw_chart(self, event=None):
        chart = self.chart
        chart.delete('all')
        width, height = chart.winfo_width(), chart.winfo_height()
        if width < 80 or height < 45:
            return
        margin, top, bottom = 12, 19, height - 14
        chart.create_text(margin, 10, text='SPEED OVER TIME', fill=MUTED, anchor='w')
        for y in (top, (top + bottom) / 2, bottom):
            chart.create_line(margin, y, width - margin, y, fill='#2e4355')
        if not self.samples:
            return
        ceiling = max(0.1, max(self.samples) * 1.15)
        chart.create_text(width - margin, 10, text=f'{ceiling:.2f} MiB/s', fill=MUTED, anchor='e')
        step = (width - 2 * margin) / (self.samples.maxlen - 1)
        points = [(margin + index * step, bottom - (bottom - top) * rate / ceiling)
                  for index, rate in enumerate(self.samples)]
        if len(points) > 1:
            chart.create_line(points, fill=ACCENT, width=2)

    def stop(self):
        self.cancel.set()
        self.stop_button.configure(state='disabled')
        self.message.set('Stopping…')

    def finish(self, message):
        self.busy = False
        if self.closing:
            self.root.after_idle(self.root.destroy)
            return
        for control in self.controls:
            control.configure(state='normal')
        self.stop_button.configure(state='disabled')
        self.live.set('—')
        if message is not None:
            self.message.set(message)

    def close(self):
        if self.busy:
            self.closing = True
            self.stop()
        else:
            self.root.destroy()


if __name__ == '__main__':
    window = tk.Tk()
    QuarkApp(window)
    window.mainloop()
