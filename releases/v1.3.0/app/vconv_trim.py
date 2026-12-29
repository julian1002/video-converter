"""Tkinter 影片裁切編輯器。FFmpeg 解碼，不需額外套件。"""
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox
import vconv_core as core


class PlaybackSession:
    """保留音訊/影像子程序，暫停或關閉即停止。"""
    def __init__(self):
        self.lock = threading.Lock()
        self.stopped = False
        self.processes = []
        self.audio = None

    def launch(self, cmd, pipe=False):
        with self.lock:
            if self.stopped:
                return None
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE if pipe else subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, creationflags=core._NO_WINDOW)
            self.processes.append(p)
            if not pipe:
                self.audio = p
            return p

    def stop(self):
        with self.lock:
            self.stopped = True
            for p in self.processes:
                if p.poll() is None:
                    try:
                        p.kill()
                    except OSError:
                        pass

    def reap(self):
        for p in self.processes:
            try:
                p.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if p.stdout:
                p.stdout.close()

    def wait_audio(self, timeout):
        if self.audio:
            try:
                self.audio.wait(timeout=timeout)
            except (OSError, subprocess.TimeoutExpired):
                pass


class TrimEditor:
    W, H, TW, TH, N, RATE = 640, 320, 78, 54, 10, 12

    def __init__(self, app):
        self.app, self.src, self.ffmpeg = app, app.src, app.ffmpeg
        self.duration = self.src.duration
        self.view = core.TimelineView(self.duration)
        self.ffplay = core.find_ffplay(self.ffmpeg)
        self.play_session = None
        self.thumb_generation = 0
        self.thumb_timer = None
        self.thumb_busy = False
        self.thumb_pending = None
        self.thumb_stop = threading.Event()
        self.a, self.b = core.trim_bounds(self.src)
        self.pos = self.a
        self.closed = False
        self.playing = False
        self.generation = 0
        self.play_stop = threading.Event()
        self.seek_pending = None
        self.seek_busy = False
        self.events = queue.Queue()
        self.thumbs = {}
        self.drag = None
        self.preview_img = None
        self.win = w = tk.Toplevel(app.root)
        w.title("影片剪輯｜頭尾裁切")
        w.geometry("940x760")
        w.minsize(850, 700)
        w.transient(app.root)
        w.protocol("WM_DELETE_WINDOW", self.close)
        w.grab_set()
        pane = ttk.Frame(w, padding=12)
        pane.pack(fill="both", expand=True)
        ttk.Label(pane, text="影片剪輯", style="H.TLabel").pack(anchor="w")
        ttk.Label(pane, text=f"{self.src.width} × {self.src.height}    {self.src.fps:g} fps    原始長度 {core.timestamp(self.duration)}").pack(anchor="w")
        self.preview = tk.Label(pane, text="讀取預覽…", bg="#151b23", fg="white")
        self.preview.pack(fill="both", expand=True, pady=6)
        row = ttk.Frame(pane)
        row.pack(fill="x")
        self.play_button = ttk.Button(row, text="▶ 播放", command=self.toggle)
        self.play_button.pack(side="left")
        ttk.Button(row, text="◀ 上一格", command=lambda: self.step(-1)).pack(side="left", padx=4)
        ttk.Button(row, text="下一格 ▶", command=lambda: self.step(1)).pack(side="left")
        self.clock = tk.StringVar()
        ttk.Label(row, textvariable=self.clock).pack(side="left", padx=10)
        self.audio_enabled = tk.BooleanVar(value=bool(self.ffplay and self.src.has_audio))
        audio = ttk.Checkbutton(row, text="聲音", variable=self.audio_enabled, command=self.pause)
        audio.pack(side="right", padx=4)
        if not self.ffplay or not self.src.has_audio:
            audio.config(state="disabled")
        self.audio_status = tk.StringVar(value="有聲預覽" if self.audio_enabled.get() else
                                        ("來源無音軌" if not self.src.has_audio else "未找到 ffplay"))
        ttk.Label(row, textvariable=self.audio_status).pack(side="right")
        if self.ffplay:
            ttk.Button(row, text="同步影音預覽", command=self.full_preview).pack(side="right", padx=4)

        zoom = ttk.Frame(pane)
        zoom.pack(fill="x", pady=(6, 0))
        ttk.Button(zoom, text="−", width=4, command=lambda: self.zoom(0.5)).pack(side="left")
        ttk.Button(zoom, text="+", width=4, command=lambda: self.zoom(2)).pack(side="left", padx=4)
        ttk.Button(zoom, text="全片", command=self.fit).pack(side="left")
        ttk.Button(zoom, text="定位 IN", command=lambda: self.focus_cut("a")).pack(side="left", padx=4)
        ttk.Button(zoom, text="定位 OUT", command=lambda: self.focus_cut("b")).pack(side="left")
        self.zoom_info = tk.StringVar()
        ttk.Label(zoom, textvariable=self.zoom_info).pack(side="right")
        self.overview = tk.Canvas(pane, height=28, bg="#1d2634", highlightthickness=0)
        self.overview.pack(fill="x", pady=(5, 0))
        self.overview.bind("<Configure>", lambda e: self.draw_overview())
        self.overview.bind("<Button-1>", self.overview_move)
        self.overview.bind("<B1-Motion>", self.overview_move)

        self.canvas = tk.Canvas(pane, height=92, bg="#202732", highlightthickness=0)
        self.canvas.pack(fill="x", pady=(3, 0))
        self.canvas.bind("<Configure>", lambda e: self.draw())
        self.canvas.bind("<Button-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.motion)
        self.canvas.bind("<ButtonRelease-1>", self.release)
        self.canvas.bind("<MouseWheel>", lambda e: self.wheel(e, 2 if e.delta > 0 else .5))
        self.canvas.bind("<Button-4>", lambda e: self.wheel(e, 2))
        self.canvas.bind("<Button-5>", lambda e: self.wheel(e, .5))
        self.slider = ttk.Scrollbar(pane, orient="horizontal", command=self.scroll)
        self.slider.pack(fill="x", pady=(0, 7))
        controls = ttk.Frame(pane)
        controls.pack(fill="x")
        self.in_var, self.out_var = tk.StringVar(), tk.StringVar()
        for label, var in (("IN 起點", self.in_var), ("OUT 終點", self.out_var)):
            ttk.Label(controls, text=label).pack(side="left", padx=(0, 4))
            ent = ttk.Entry(controls, textvariable=var, width=16)
            ent.pack(side="left", padx=(0, 10))
            ent.bind("<Return>", lambda e: self.apply_fields())
        ttk.Button(controls, text="設定時間", command=self.apply_fields).pack(side="left")
        ttk.Button(controls, text="重設", command=self.reset).pack(side="right")
        cuts = ttk.Frame(pane)
        cuts.pack(fill="x", pady=(5, 0))
        ttk.Button(cuts, text="目前位置設為 IN", command=lambda: self.set_cut("a")).pack(side="left")
        ttk.Button(cuts, text="目前位置設為 OUT", command=lambda: self.set_cut("b")).pack(side="left", padx=5)
        self.summary = tk.StringVar()
        ttk.Label(pane, textvariable=self.summary, style="B.TLabel").pack(anchor="w", pady=8)
        ttk.Label(pane, text="滾輪／＋−縮放，拖動上方總覽或底部滑條平移；黃色把手裁切，白線為播放頭。").pack(anchor="w")
        bottom = ttk.Frame(pane)
        bottom.pack(fill="x", pady=(10, 0))
        ttk.Button(bottom, text="取消", command=self.close).pack(side="left")
        ttk.Button(bottom, text="快速裁切輸出（原編碼）", command=lambda: self.apply(True)).pack(side="right")
        ttk.Button(bottom, text="套用精確裁切 → 轉檔設定", command=lambda: self.apply(False), style="Big.TButton").pack(side="right", padx=8)
        self.sync()
        self.request_frame(self.pos)
        self.refresh_thumbs()
        w.after(30, self.poll)

    def limits(self):
        return 14, max(15, self.canvas.winfo_width()-14)

    def x(self, t):
        l, r = self.limits()
        return l + (r-l)*self.view.fraction(t)

    def t(self, x):
        l, r = self.limits()
        return self.view.seconds((x-l)/(r-l))

    def zoom(self, factor, anchor=None):
        self.pause()
        if anchor is None:
            anchor = self.pos if self.view.start <= self.pos <= self.view.end else (self.view.start+self.view.end)/2
        self.view.zoom(factor, anchor)
        self.view_changed()

    def wheel(self, event, factor):
        self.zoom(factor, self.t(event.x))
        return "break"

    def fit(self):
        self.pause()
        self.view.fit()
        self.view_changed()

    def scroll(self, action, value, unit=None):
        self.pause()
        if action == "moveto":
            self.view.scroll(float(value))
        elif action == "scroll":
            self.view.set_view(self.view.start+int(value)*self.view.span*(.8 if unit == "pages" else .1), self.view.span)
        self.view_changed()

    def overview_move(self, event):
        self.pause()
        self.view.center(max(0, min(1, event.x/max(1, self.overview.winfo_width())))*self.duration)
        self.view_changed()

    def focus_cut(self, side):
        self.pause()
        self.pos = self.a if side == "a" else self.b
        self.view.center(self.pos)
        self.view_changed()
        self.update_clock()
        self.request_frame(self.pos)

    def set_cut(self, side):
        self.pause()
        gap = min(self.duration, max(.001, 1/self.src.fps))
        if side == "a":
            self.a = max(0, min(self.pos, self.b-gap))
            self.pos = self.a
        else:
            self.b = min(self.duration, max(self.pos, self.a+gap))
            self.pos = self.b
        self.sync()
        self.request_frame(self.pos)

    def view_changed(self):
        self.thumbs.clear()
        self.thumb_generation += 1
        self.thumb_stop.set()
        self.thumb_pending = None
        self.draw()
        if self.thumb_timer:
            self.win.after_cancel(self.thumb_timer)
        self.thumb_timer = self.win.after(200, self.refresh_thumbs)

    def ensure_visible(self):
        if not self.view.start <= self.pos <= self.view.end:
            self.view.center(self.pos)
            self.view_changed()

    def draw_overview(self):
        if not hasattr(self, "overview"):
            return
        c = self.overview
        c.delete("all")
        w = max(1,c.winfo_width())
        x = lambda t: w*t/self.duration
        c.create_rectangle(x(self.a), 5, x(self.b), 23, fill="#9b7d27", outline="")
        c.create_rectangle(x(self.view.start), 1, x(self.view.end), 27, outline="#6ac9ff", width=2)
        c.create_line(x(self.pos), 1, x(self.pos), 27, fill="white", width=2)

    def draw(self):
        c = self.canvas
        c.delete("all")
        l, r = self.limits()
        for i in range(self.N):
            x = l+(r-l)*i/self.N
            right = l+(r-l)*(i+1)/self.N
            c.create_rectangle(x, 10, right, 64, fill="#394452", outline="#202732")
            if i in self.thumbs:
                c.create_image((x+right)/2, 37, image=self.thumbs[i])
        a, b = self.x(self.a), self.x(self.b)
        clamp = lambda x: max(l,min(r,x))
        c.create_rectangle(l, 10, clamp(a), 64, fill="#10151e", stipple="gray50", outline="")
        c.create_rectangle(clamp(b), 10, r, 64, fill="#10151e", stipple="gray50", outline="")
        if a < r and b > l:
            c.create_rectangle(clamp(a), 9, clamp(b), 65, outline="#fbd339", width=3)
        for x in (a, b):
            if l-.01 <= x <= r+.01:
                c.create_rectangle(x-6, 5, x+6, 69, fill="#fbd339", outline="")
                c.create_line(x-2, 29, x-2, 45, fill="#705900", width=2)
                c.create_line(x+2, 29, x+2, 45, fill="#705900", width=2)
        if self.view.start <= self.pos <= self.view.end:
            c.create_line(self.x(self.pos), 3, self.x(self.pos), 73, fill="white", width=2)
        for frac in (0, .25, .5, .75, 1):
            x = l+(r-l)*frac
            c.create_text(x, 82, text=core.timestamp(self.view.seconds(frac)),
                          anchor="w" if frac == 0 else "e" if frac == 1 else "center", fill="#cbd5e1", font=("TkDefaultFont", 9))
        self.draw_overview()
        if hasattr(self, "slider"):
            self.slider.set(self.view.start/self.duration,self.view.end/self.duration)
        self.zoom_info.set(f"{self.duration/self.view.span:.1f}×  ｜  可視 {core.timestamp(self.view.span)}")

    def sync(self):
        # 顯示至毫秒；末端取整可能略超出來源，apply_fields 會容許顯示誤差。
        self.in_var.set(core.timestamp(self.a))
        self.out_var.set(core.timestamp(self.b))
        self.summary.set(f"保留 {core.timestamp(self.b-self.a)}   ｜   裁掉片頭 {core.timestamp(self.a)}   ·   片尾 {core.timestamp(self.duration-self.b)}")
        self.update_clock()
        self.draw()

    def update_clock(self):
        self.clock.set(f"{core.timestamp(self.pos)} / {core.timestamp(self.duration)}")

    def press(self, event):
        self.pause()
        da = abs(event.x-self.x(self.a)) if self.view.start <= self.a <= self.view.end else float("inf")
        db = abs(event.x-self.x(self.b)) if self.view.start <= self.b <= self.view.end else float("inf")
        if min(da, db) <= 10:
            self.drag = "a" if da <= db else "b"
        else:
            self.drag = "pos"
        self.motion(event)

    def motion(self, event):
        t = self.t(event.x)
        gap = min(self.duration, max(.001, 1/self.src.fps))
        if self.drag == "a":
            self.a = max(0, min(t, self.b-gap))
            self.pos = self.a
        elif self.drag == "b":
            self.b = min(self.duration, max(t, self.a+gap))
            self.pos = self.b
        else:
            self.pos = t
        self.sync()
        self.request_frame(self.pos)

    def release(self, event):
        self.drag = None

    def apply_fields(self):
        try:
            a, b = core.parse_timestamp(self.in_var.get()), core.parse_timestamp(self.out_var.get())
            if abs(b-self.duration) <= .00051:
                b = self.duration
            if not 0 <= a < b <= self.duration:
                raise ValueError("需符合 0 ≤ IN < OUT ≤ 原始長度")
            if b-a + .001 < min(self.duration, 1/self.src.fps):
                raise ValueError("保留區間至少需約一格影像")
        except ValueError as e:
            messagebox.showerror("時間無效", str(e), parent=self.win)
            return False
        self.pause()
        self.a, self.b, self.pos = a, b, a
        self.ensure_visible()
        self.sync()
        self.request_frame(a)
        return True

    def reset(self):
        self.pause()
        self.a, self.b, self.pos = 0, self.duration, 0
        self.view.fit()
        self.view_changed()
        self.sync()
        self.request_frame(0)

    def step(self, direction):
        self.pause()
        self.pos = min(self.duration, max(0, self.pos+direction/self.src.fps))
        self.ensure_visible()
        self.update_clock()
        self.draw()
        self.request_frame(self.pos)

    def frame(self, t, w, h):
        # 不 seek 到影片結束點之外。
        t = min(t, max(0, self.duration-1/self.src.fps))
        result = subprocess.run(core.preview_command(self.ffmpeg, self.src.path, t, w, h),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                creationflags=core._NO_WINDOW, timeout=15)
        return result.stdout if len(result.stdout) == w*h*3 else None

    def refresh_thumbs(self):
        self.thumb_timer = None
        self.thumb_pending = (self.thumb_generation, self.view.start, self.view.span)
        if not self.thumb_busy:
            self.launch_thumbs()

    def launch_thumbs(self):
        if self.closed or not self.thumb_pending:
            return
        token, start, span = self.thumb_pending
        self.thumb_pending = None
        self.thumb_stop = stop = threading.Event()
        self.thumb_busy = True
        def work():
            try:
                for i in range(self.N):
                    if self.closed or stop.is_set():
                        break
                    try:
                        frame = self.frame(start+span*(i+.5)/self.N, self.TW, self.TH)
                        if frame and not stop.is_set():
                            self.events.put(("thumb", token, (i, frame)))
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            finally:
                self.events.put(("thumb_done", token, None))
        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def photo(frame, w, h):
        return tk.PhotoImage(data=f"P6\n{w} {h}\n255\n".encode()+frame, format="PPM")

    def request_frame(self, t):
        self.generation += 1
        self.seek_pending = (self.generation, t)
        if not self.seek_busy:
            self.launch_seek()

    def launch_seek(self):
        if self.closed or not self.seek_pending:
            return
        token, t = self.seek_pending
        self.seek_pending = None
        self.seek_busy = True
        def work():
            try:
                frame = self.frame(t, self.W, self.H)
            except (OSError, subprocess.TimeoutExpired):
                frame = None
            self.events.put(("seek", token, frame))
        threading.Thread(target=work, daemon=True).start()

    def pause(self):
        self.play_stop.set()
        if self.play_session:
            self.play_session.stop()
            self.play_session = None
        self.playing = False
        self.generation += 1
        self.play_button.config(text="▶ 播放")
        self.audio_status.set("有聲預覽" if self.audio_enabled.get() else
                              ("未找到 ffplay" if self.src.has_audio and not self.ffplay else "靜音"))

    def full_preview(self):
        self.pause()
        start = self.pos if self.a <= self.pos < self.b else self.a
        try:
            self.play_session = session = PlaybackSession()
            process = session.launch(core.audio_preview_command(self.ffplay, self.src.path, start, self.b, full=True))
            if process is None:
                return
            self.audio_status.set("同步影音視窗")
            token = self.generation
            def wait():
                process.wait()
                session.reap()
                self.events.put(("full_ended", token, process.returncode))
            threading.Thread(target=wait, daemon=True).start()
        except OSError as e:
            messagebox.showerror("無法播放", str(e), parent=self.win)

    def toggle(self):
        if self.playing:
            self.pause()
            return
        self.pause()  # 先關閉任何已開啟的同步影音視窗
        self.pos = self.pos if self.a <= self.pos < self.b else self.a
        self.ensure_visible()
        self.update_clock()
        self.draw()
        token, start, end = self.generation, self.pos, self.b
        audio = self.audio_enabled.get() and self.ffplay and self.src.has_audio
        self.seek_pending = None
        self.play_stop = stop = threading.Event()
        self.play_session = session = PlaybackSession()
        self.playing = True
        self.play_button.config(text="Ⅱ 暫停")
        def work():
            try:
                proc = session.launch(core.preview_command(self.ffmpeg, self.src.path, start, self.W, self.H,
                                      playback=end-start, fps=self.RATE), pipe=True)
                if proc is None:
                    return
                i, deadline, player = 0, None, None
                while not stop.is_set():
                    frame = proc.stdout.read(self.W*self.H*3)
                    if len(frame) != self.W*self.H*3:
                        break
                    if deadline is None:
                        if audio:
                            try:
                                player = session.launch(core.audio_preview_command(self.ffplay, self.src.path, start, end))
                                if player:
                                    self.events.put(("audio", token, "播放聲音 · 約略同步"))
                            except OSError:
                                self.events.put(("audio", token, "FFplay 啟動失敗，靜音"))
                        deadline = time.monotonic()
                    if player and player.poll() not in (None, 0):
                        self.events.put(("audio", token, "音訊播放失敗，請檢查音效裝置"))
                        player = None
                    target = deadline+i/self.RATE
                    if stop.wait(max(0, target-time.monotonic())):
                        break
                    # 解碼慢時略過已逾時的顯示幀，避免累積時間差。
                    if time.monotonic()-target < .4 or i == 0:
                        self.events.put(("play", token, (min(end, start+i/self.RATE), frame)))
                    i += 1
            except (OSError, ValueError):
                self.events.put(("audio", token, "預覽啟動失敗"))
            finally:
                if not stop.is_set() and audio:
                    # 讓聲音播完最後一小段，但不要無限等待音訊裝置。
                    session.wait_audio(timeout=1.0)
                session.stop()
                session.reap()
                self.events.put(("ended", token, None))
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        if self.closed:
            return
        try:
            while True:
                kind, token, value = self.events.get_nowait()
                if kind == "thumb":
                    if token == self.thumb_generation:
                        i, frame = value
                        self.thumbs[i] = self.photo(frame, self.TW, self.TH)
                        self.draw()
                elif kind == "thumb_done":
                    self.thumb_busy = False
                    self.launch_thumbs()
                elif kind == "seek":
                    self.seek_busy = False
                    if token == self.generation:
                        self.show_frame(value)
                    self.launch_seek()
                elif token == self.generation:
                    if kind == "play":
                        self.pos, frame = value
                        self.ensure_visible()
                        self.show_frame(frame)
                        self.update_clock()
                        self.draw()
                    elif kind == "audio":
                        self.audio_status.set(value)
                    elif kind == "full_ended":
                        self.play_session = None
                        self.audio_status.set("同步預覽結束" if value == 0 else "影音預覽失敗")
                    elif kind == "ended":
                        self.pause()
        except queue.Empty:
            pass
        self.win.after(30, self.poll)

    def show_frame(self, frame):
        if frame:
            self.preview_img = self.photo(frame, self.W, self.H)
            self.preview.config(image=self.preview_img, text="")
        else:
            self.preview.config(image="", text="無法取得預覽影格")

    def apply(self, quick):
        # 不忽略尚未按 Enter 的手動輸入。
        if not self.apply_fields():
            return
        self.src.trim_start, self.src.trim_end = self.a, self.b
        if self.a == 0 and self.b == self.duration:
            self.src.trim_end = None
        self.close()
        self.app._after_load()
        if quick:
            self.app.start_quick()
        else:
            self.app.goto_page2()

    def close(self):
        self.closed = True
        self.thumb_stop.set()
        self.play_stop.set()
        if self.play_session:
            self.play_session.stop()
        self.win.destroy()
