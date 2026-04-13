import threading
import wave
from collections import deque
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
import sys
from tkinter import BOTH, END, LEFT, RIGHT, SINGLE, Button, Canvas, Frame, Label, Listbox, StringVar, Tk, filedialog, messagebox
from tkinter import ttk

import numpy as np
import serial
import sounddevice as sd
from serial.tools import list_ports


MAGIC = b"AUD0"
HEADER_SIZE = 8
SAMPLE_RATE = 44_100
DEFAULT_WAVEFORM_WINDOW_SECONDS = 0.05
DEFAULT_FFT_WINDOW_SECONDS = 1.0
WINDOW_OPTIONS = ("0.25", "0.5", "1.0", "2.0", "5.0")
WAVEFORM_WINDOW_OPTIONS = ("0.01", "0.02", "0.05", "0.10", "0.25", "0.50", "1.0")
MAX_BUFFER_SECONDS = 5.0
MAX_RECORDING_SECONDS = 60.0
PLOT_WIDTH = 900
PLOT_HEIGHT = 240


class AudioStreamReader:
    def __init__(self, port_name: str, baudrate: int = 2_000_000):
        self.port_name = port_name
        self.baudrate = baudrate
        self.port = None
        self.worker = None
        self.running = False
        self.packet_queue: Queue[tuple[int, np.ndarray]] = Queue()
        self.status_queue: Queue[str] = Queue()

    def start(self) -> None:
        self.port = serial.Serial(self.port_name, self.baudrate, timeout=0.1)
        self.port.reset_input_buffer()
        self.running = True
        self.worker = threading.Thread(target=self._read_loop, daemon=True)
        self.worker.start()
        self.status_queue.put(f"Connected to {self.port_name}")

    def stop(self) -> None:
        self.running = False
        if self.worker and self.worker.is_alive():
            self.worker.join(timeout=1.0)
        if self.port and self.port.is_open:
            self.port.close()
        self.status_queue.put("Disconnected")

    def _read_loop(self) -> None:
        buffer = bytearray()

        while self.running and self.port and self.port.is_open:
            try:
                chunk = self.port.read(4096)
                if not chunk:
                    continue

                buffer.extend(chunk)
                self._extract_packets(buffer)
            except serial.SerialException as exc:
                self.status_queue.put(f"Serial error: {exc}")
                self.running = False
            except Exception as exc:  # Keep the UI alive if parsing fails.
                self.status_queue.put(f"Reader stopped: {exc}")
                self.running = False

    def _extract_packets(self, buffer: bytearray) -> None:
        while True:
            start = buffer.find(MAGIC)
            if start < 0:
                if len(buffer) > 4096:
                    del buffer[:-4]
                return

            if start > 0:
                del buffer[:start]

            if len(buffer) < HEADER_SIZE:
                return

            sample_count = int.from_bytes(buffer[6:8], "little")
            if sample_count == 0 or sample_count > 2048:
                del buffer[:4]
                continue

            frame_size = HEADER_SIZE + sample_count * 2
            if len(buffer) < frame_size:
                return

            payload = bytes(buffer[HEADER_SIZE:frame_size])
            sequence = int.from_bytes(buffer[4:6], "little")
            samples = np.frombuffer(payload, dtype="<i2").astype(np.int16)
            self.packet_queue.put((sequence, samples))
            del buffer[:frame_size]


class RecorderApp:
    def __init__(self, root: Tk):
        self.log("RecorderApp init start")
        self.root = root
        self.root.title("MicChiara Recorder")
        self.root.geometry("980x760")
        self.root.deiconify()

        self.reader: AudioStreamReader | None = None
        self.status_var = StringVar(value="Choose a serial port and connect.")
        self.port_var = StringVar()
        self.record_var = StringVar(value="Idle")
        self.waveform_window_var = StringVar(value=f"{DEFAULT_WAVEFORM_WINDOW_SECONDS:.2f}")
        self.fft_window_var = StringVar(value=f"{DEFAULT_FFT_WINDOW_SECONDS:.1f}")
        self.packet_stats_var = StringVar(value="Packet stats: waiting for data")
        self.recording_progress_var = StringVar(value="Recording: 0.0 / 60.0 s")
        self.playback_progress_var = StringVar(value="Playback: idle")
        self.stream_stats_var = StringVar(value="Stream: waiting for packets")

        self.live_buffer = deque(maxlen=int(SAMPLE_RATE * MAX_BUFFER_SECONDS))
        self.recorded_chunks: list[np.ndarray] = []
        self.raw_stream_chunks: list[np.ndarray] = []
        self.recordings: list[dict[str, object]] = []
        self.recording = False
        self.playback_active = False
        self.playback_start_time = 0.0
        self.playback_duration = 0.0
        self.playback_thread: threading.Thread | None = None
        self.last_sequence: int | None = None
        self.sequence_gaps = 0
        self.port_scan_queue: Queue[tuple[list[str], Exception | None]] = Queue()

        self._build_ui()
        self.log("UI built")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(50, self.process_audio)
        self.root.after(500, self.process_status)
        self.root.after(150, self.process_port_scan_results)
        self.root.after(100, self.update_playback_progress)
        self.root.after(100, self.refresh_ports_async)
        self.root.after(200, self.present_window)
        self.root.after(1000, self.ui_heartbeat)
        self.log("RecorderApp init done")

    def log(self, message: str) -> None:
        print(f"[MicChiara] {message}", file=sys.stderr, flush=True)

    def _build_ui(self) -> None:
        controls = Frame(self.root)
        controls.pack(fill="x", padx=10, pady=10)

        Label(controls, text="Serial Port").pack(side=LEFT)
        self.port_combo = ttk.Combobox(controls, textvariable=self.port_var, width=24, state="readonly")
        self.port_combo.pack(side=LEFT, padx=6)

        Button(controls, text="Refresh", command=self.refresh_ports_async).pack(side=LEFT, padx=4)
        Button(controls, text="Connect", command=self.connect).pack(side=LEFT, padx=4)
        Button(controls, text="Disconnect", command=self.disconnect).pack(side=LEFT, padx=4)
        Button(controls, text="Record", command=self.toggle_recording).pack(side=LEFT, padx=16)
        Button(controls, text="Play", command=self.play_recording).pack(side=LEFT, padx=4)
        Button(controls, text="Save WAV", command=self.save_wav).pack(side=LEFT, padx=4)
        Button(controls, text="Save Raw WAV", command=self.save_raw_wav).pack(side=LEFT, padx=4)
        Button(controls, text="Delete", command=self.delete_selected_recording).pack(side=LEFT, padx=4)
        Label(controls, text="Wave (s)").pack(side=LEFT, padx=(16, 4))
        self.waveform_window_combo = ttk.Combobox(
            controls, textvariable=self.waveform_window_var, width=6, state="readonly"
        )
        self.waveform_window_combo["values"] = WAVEFORM_WINDOW_OPTIONS
        self.waveform_window_combo.bind("<<ComboboxSelected>>", self.on_window_change)
        self.waveform_window_combo.pack(side=LEFT)
        Label(controls, text="FFT (s)").pack(side=LEFT, padx=(10, 4))
        self.fft_window_combo = ttk.Combobox(controls, textvariable=self.fft_window_var, width=6, state="readonly")
        self.fft_window_combo["values"] = WINDOW_OPTIONS
        self.fft_window_combo.bind("<<ComboboxSelected>>", self.on_window_change)
        self.fft_window_combo.pack(side=LEFT)

        Label(controls, textvariable=self.record_var).pack(side=RIGHT)

        status = Label(self.root, textvariable=self.status_var, anchor="w")
        status.pack(fill="x", padx=10)
        Label(self.root, textvariable=self.packet_stats_var, anchor="w").pack(fill="x", padx=10, pady=(0, 6))
        Label(self.root, textvariable=self.stream_stats_var, anchor="w").pack(fill="x", padx=10)
        Label(self.root, textvariable=self.recording_progress_var, anchor="w").pack(fill="x", padx=10)
        self.recording_progress = ttk.Progressbar(self.root, maximum=MAX_RECORDING_SECONDS)
        self.recording_progress.pack(fill="x", padx=10, pady=(0, 6))
        Label(self.root, textvariable=self.playback_progress_var, anchor="w").pack(fill="x", padx=10)
        self.playback_progress = ttk.Progressbar(self.root, maximum=100.0)
        self.playback_progress.pack(fill="x", padx=10, pady=(0, 10))

        recordings_frame = Frame(self.root)
        recordings_frame.pack(fill="x", padx=10, pady=(0, 10))
        Label(recordings_frame, text="Recordings").pack(anchor="w")
        self.recordings_listbox = Listbox(recordings_frame, height=5, exportselection=False, selectmode=SINGLE)
        self.recordings_listbox.pack(fill="x")

        plots = Frame(self.root)
        plots.pack(fill=BOTH, expand=True, padx=10, pady=10)

        Label(plots, text="Waveform").pack(anchor="w")
        self.wave_canvas = Canvas(plots, width=PLOT_WIDTH, height=PLOT_HEIGHT, bg="#111827", highlightthickness=0)
        self.wave_canvas.pack(fill="x", expand=True, pady=(0, 10))

        Label(plots, text="FFT Magnitude").pack(anchor="w")
        self.fft_canvas = Canvas(plots, width=PLOT_WIDTH, height=PLOT_HEIGHT, bg="#111827", highlightthickness=0)
        self.fft_canvas.pack(fill="x", expand=True)

    def present_window(self) -> None:
        self.log("Presenting window")
        self.root.update_idletasks()
        self.root.lift()
        try:
            self.root.attributes("-topmost", True)
            self.root.after(400, lambda: self.root.attributes("-topmost", False))
        except Exception:
            pass
        try:
            self.root.focus_force()
        except Exception:
            pass

    def ui_heartbeat(self) -> None:
        self.log("UI heartbeat")

    def refresh_ports_async(self) -> None:
        self.status_var.set("Scanning serial ports...")
        self.log("Starting serial port scan")

        def worker() -> None:
            try:
                ports = [port.device for port in list_ports.comports()]
                self.port_scan_queue.put((ports, None))
            except Exception as exc:
                self.port_scan_queue.put(([], exc))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_refresh_ports(self, ports: list[str], error: Exception | None) -> None:
        if error is not None:
            self.status_var.set(f"Port scan failed: {error}")
            self.log(f"Serial port scan failed: {error}")
            return

        self.port_combo["values"] = ports
        if ports and not self.port_var.get():
            self.port_var.set(ports[0])
        self.status_var.set(f"Found {len(ports)} serial port(s).")
        self.log(f"Serial port scan finished with {len(ports)} port(s)")

    def process_port_scan_results(self) -> None:
        while True:
            try:
                ports, error = self.port_scan_queue.get_nowait()
            except Empty:
                break
            self._finish_refresh_ports(ports, error)

        self.root.after(150, self.process_port_scan_results)

    def connect(self) -> None:
        if self.reader:
            self.status_var.set("Already connected.")
            return

        port_name = self.port_var.get()
        if not port_name:
            messagebox.showwarning("No port selected", "Choose the Pico serial port first.")
            return

        try:
            self.reader = AudioStreamReader(port_name)
            self.reader.start()
            self.last_sequence = None
            self.sequence_gaps = 0
            self.raw_stream_chunks.clear()
            self.stream_stats_var.set("Stream: connected, waiting for packets")
        except Exception as exc:
            self.reader = None
            messagebox.showerror("Connection failed", str(exc))

    def on_window_change(self, _event=None) -> None:
        self.redraw_plots()

    def selected_waveform_window_seconds(self) -> float:
        try:
            seconds = float(self.waveform_window_var.get())
        except ValueError:
            seconds = DEFAULT_WAVEFORM_WINDOW_SECONDS
        return min(max(seconds, 0.01), MAX_BUFFER_SECONDS)

    def selected_fft_window_seconds(self) -> float:
        try:
            seconds = float(self.fft_window_var.get())
        except ValueError:
            seconds = DEFAULT_FFT_WINDOW_SECONDS
        return min(max(seconds, 0.1), MAX_BUFFER_SECONDS)

    def disconnect(self) -> None:
        if not self.reader:
            self.status_var.set("Already disconnected.")
            return

        self.reader.stop()
        self.reader = None

    def toggle_recording(self) -> None:
        self.recording = not self.recording
        if self.recording:
            self.recorded_chunks.clear()
            self.record_var.set("Recording")
            self.status_var.set("Recording started.")
            self.recording_progress["value"] = 0.0
            self.recording_progress_var.set(f"Recording: 0.0 / {MAX_RECORDING_SECONDS:.1f} s")
        else:
            seconds = self.recorded_sample_count / SAMPLE_RATE
            self.record_var.set("Stopped")
            self.status_var.set(f"Recording stopped. Captured {seconds:.2f} s.")
            if self.recorded_sample_count > 0:
                self.save_recording_snapshot()

    def save_recording_snapshot(self) -> None:
        recording = self.get_recording()
        if recording is None:
            return

        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        duration = recording.size / SAMPLE_RATE
        label = f"{timestamp} ({duration:.1f} s)"
        self.recordings.append({"label": label, "data": recording.copy()})
        self.recordings_listbox.insert(END, label)
        last_index = self.recordings_listbox.size() - 1
        self.recordings_listbox.selection_clear(0, END)
        self.recordings_listbox.selection_set(last_index)
        self.recordings_listbox.activate(last_index)

    def delete_selected_recording(self) -> None:
        selection = self.recordings_listbox.curselection()
        if not selection:
            self.status_var.set("No recording selected.")
            return

        index = selection[0]
        del self.recordings[index]
        self.recordings_listbox.delete(index)
        self.status_var.set("Selected recording deleted.")

    @property
    def recorded_sample_count(self) -> int:
        return sum(chunk.size for chunk in self.recorded_chunks)

    def get_recording(self) -> np.ndarray | None:
        if not self.recorded_chunks:
            return None
        return np.concatenate(self.recorded_chunks).astype(np.int16, copy=False)

    def get_selected_recording(self) -> np.ndarray | None:
        selection = self.recordings_listbox.curselection()
        if not selection:
            return None
        entry = self.recordings[selection[0]]
        return entry["data"]  # type: ignore[return-value]

    def play_recording(self) -> None:
        recording = self.get_selected_recording()
        if recording is None:
            messagebox.showinfo("Nothing to play", "Select a saved recording first.")
            return

        try:
            audio = recording.astype(np.float32) / 32768.0
            sd.stop()
            self.status_var.set(f"Playing back {recording.size / SAMPLE_RATE:.2f} s.")
            self.playback_active = True
            self.playback_start_time = self.root.tk.getdouble(self.root.tk.call("clock", "milliseconds")) / 1000.0
            self.playback_duration = recording.size / SAMPLE_RATE
            self.playback_progress["value"] = 0.0
            self.playback_thread = threading.Thread(target=self._play_audio_buffer, args=(audio,), daemon=True)
            self.playback_thread.start()
        except Exception as exc:
            messagebox.showerror("Playback failed", str(exc))

    def _play_audio_buffer(self, audio: np.ndarray) -> None:
        try:
            with sd.OutputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="float32",
                blocksize=1024,
                latency="high",
            ) as stream:
                chunk_size = 1024
                offset = 0
                while offset < audio.size:
                    chunk = audio[offset:offset + chunk_size]
                    stream.write(chunk.reshape(-1, 1))
                    offset += chunk.size
        except Exception as exc:
            self.root.after(0, lambda: messagebox.showerror("Playback failed", str(exc)))
        finally:
            self.playback_active = False

    def save_wav(self) -> None:
        recording = self.get_selected_recording()
        if recording is None:
            messagebox.showinfo("Nothing to save", "Select a saved recording first.")
            return

        target = filedialog.asksaveasfilename(
            title="Save recording",
            defaultextension=".wav",
            filetypes=[("WAV files", "*.wav")],
            initialfile="recording.wav",
        )
        if not target:
            return

        path = Path(target)
        with wave.open(str(path), "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(SAMPLE_RATE)
            wav_file.writeframes(recording.tobytes())

        self.status_var.set(f"Saved {path.name}")

    def save_raw_wav(self) -> None:
        if not self.raw_stream_chunks:
            messagebox.showinfo("Nothing to save", "Connect first and receive some live stream data.")
            return

        raw_stream = np.concatenate(self.raw_stream_chunks).astype(np.int16, copy=False)
        target = filedialog.asksaveasfilename(
            title="Save raw stream capture",
            defaultextension=".wav",
            filetypes=[("WAV files", "*.wav")],
            initialfile="raw_stream.wav",
        )
        if not target:
            return

        path = Path(target)
        with wave.open(str(path), "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(SAMPLE_RATE)
            wav_file.writeframes(raw_stream.tobytes())

        self.status_var.set(f"Saved raw stream {path.name}")

    def process_audio(self) -> None:
        updated = False

        if self.reader:
            while True:
                try:
                    sequence, chunk = self.reader.packet_queue.get_nowait()
                except Empty:
                    break

                self.live_buffer.extend(chunk.tolist())
                self.raw_stream_chunks.append(chunk.copy())
                self.update_packet_stats(sequence, chunk)
                if self.recording:
                    self.append_recording_chunk(chunk)
                updated = True

        if updated:
            self.redraw_plots()

        self.root.after(30, self.process_audio)

    def append_recording_chunk(self, chunk: np.ndarray) -> None:
        max_samples = int(MAX_RECORDING_SECONDS * SAMPLE_RATE)
        remaining = max_samples - self.recorded_sample_count
        if remaining <= 0:
            if self.recording:
                self.recording = False
                self.record_var.set("Stopped")
                self.status_var.set("Recording stopped at 60.0 s.")
                self.save_recording_snapshot()
            return

        clipped_chunk = chunk[:remaining].copy()
        self.recorded_chunks.append(clipped_chunk)
        seconds = self.recorded_sample_count / SAMPLE_RATE
        self.recording_progress["value"] = seconds
        self.recording_progress_var.set(f"Recording: {seconds:.1f} / {MAX_RECORDING_SECONDS:.1f} s")

        if clipped_chunk.size < chunk.size and self.recording:
            self.recording = False
            self.record_var.set("Stopped")
            self.status_var.set("Recording stopped at 60.0 s.")
            self.save_recording_snapshot()

    def process_status(self) -> None:
        if self.reader:
            while True:
                try:
                    self.status_var.set(self.reader.status_queue.get_nowait())
                except Empty:
                    break
        self.root.after(200, self.process_status)

    def update_playback_progress(self) -> None:
        if self.playback_active:
            now = self.root.tk.getdouble(self.root.tk.call("clock", "milliseconds")) / 1000.0
            elapsed = max(0.0, now - self.playback_start_time)
            if self.playback_duration > 0:
                percent = min(100.0, 100.0 * elapsed / self.playback_duration)
                self.playback_progress["value"] = percent
                self.playback_progress_var.set(
                    f"Playback: {min(elapsed, self.playback_duration):.1f} / {self.playback_duration:.1f} s"
                )
            if elapsed >= self.playback_duration:
                self.playback_active = False
                self.playback_progress["value"] = 100.0
        else:
            if self.playback_progress["value"] == 0:
                self.playback_progress_var.set("Playback: idle")

        self.root.after(100, self.update_playback_progress)

    def redraw_plots(self) -> None:
        if not self.live_buffer:
            return

        samples = np.array(self.live_buffer, dtype=np.int16)
        waveform_window_seconds = self.selected_waveform_window_seconds()
        waveform_sample_count = max(64, int(SAMPLE_RATE * waveform_window_seconds))
        waveform_samples = samples[-waveform_sample_count:] if samples.size >= waveform_sample_count else samples

        if waveform_samples.size < 2:
            return

        fft_window_seconds = self.selected_fft_window_seconds()
        fft_sample_count = max(128, int(SAMPLE_RATE * fft_window_seconds))
        fft_samples = samples[-fft_sample_count:] if samples.size >= fft_sample_count else samples

        self.draw_waveform(waveform_samples, waveform_window_seconds)
        self.draw_fft(fft_samples, fft_window_seconds)

    def update_packet_stats(self, sequence: int, chunk: np.ndarray) -> None:
        if chunk.size == 0:
            return

        if self.last_sequence is not None:
            expected = (self.last_sequence + 1) & 0xFFFF
            if sequence != expected:
                gap = (sequence - expected) & 0xFFFF
                self.sequence_gaps += gap if gap > 0 else 1
        self.last_sequence = sequence

        min_sample = int(chunk.min())
        max_sample = int(chunk.max())
        avg_abs = float(np.mean(np.abs(chunk.astype(np.float32))))
        self.packet_stats_var.set(
            f"Packet stats: seq={sequence} min={min_sample} max={max_sample} avg_abs={avg_abs:.1f} samples={chunk.size}"
        )
        self.stream_stats_var.set(f"Stream: packet_gaps={self.sequence_gaps}")

    def draw_waveform(self, samples: np.ndarray, window_seconds: float) -> None:
        width = max(self.wave_canvas.winfo_width(), 2)
        height = max(self.wave_canvas.winfo_height(), 2)
        self.wave_canvas.delete("all")

        if samples.size < 2:
            return

        x = np.linspace(0, width - 1, samples.size)
        normalized = (samples.astype(np.float32) / 32768.0).clip(-1.0, 1.0)
        y = (height / 2.0) - normalized * (height * 0.45)

        points = []
        for xi, yi in zip(x, y):
            points.extend((float(xi), float(yi)))

        self.wave_canvas.create_line(0, height / 2, width, height / 2, fill="#374151")
        self.wave_canvas.create_line(*points, fill="#60a5fa", width=1.5, smooth=False)
        self.wave_canvas.create_text(
            8,
            8,
            anchor="nw",
            text=f"{window_seconds:.2f} s window",
            fill="#d1d5db",
        )

    def draw_fft(self, fft_window: np.ndarray, window_seconds: float) -> None:
        width = max(self.fft_canvas.winfo_width(), 2)
        height = max(self.fft_canvas.winfo_height(), 2)
        self.fft_canvas.delete("all")
        fft_floor_db = -120.0
        fft_ceiling_db = 60.0

        window = np.hanning(fft_window.size)
        spectrum = np.fft.rfft(fft_window.astype(np.float32) * window)
        magnitude = 20.0 * np.log10(np.maximum(np.abs(spectrum) / np.sum(window), 1e-6))
        freqs = np.fft.rfftfreq(fft_window.size, d=1.0 / SAMPLE_RATE)

        if magnitude.size < 2:
            return

        magnitude = np.clip(magnitude, fft_floor_db, fft_ceiling_db)
        x = freqs / (SAMPLE_RATE / 2.0) * (width - 1)
        y = height - ((magnitude - fft_floor_db) / (fft_ceiling_db - fft_floor_db)) * (height - 1)

        points = []
        for xi, yi in zip(x, y):
            points.extend((float(xi), float(yi)))

        for hz in (0, 1000, 2000, 5000, 10000, 15000, 20000):
            if hz > SAMPLE_RATE / 2:
                continue
            x_grid = hz / (SAMPLE_RATE / 2.0) * (width - 1)
            self.fft_canvas.create_line(x_grid, 0, x_grid, height, fill="#1f2937")
            label = "0" if hz == 0 else f"{hz // 1000}k"
            anchor = "w" if hz == 0 else "center"
            x_label = 6 if hz == 0 else x_grid
            self.fft_canvas.create_text(x_label, height - 6, anchor=anchor, text=label, fill="#9ca3af")

        for db in (-90, -60, -30, 0, 30, 60):
            y_grid = height - ((db - fft_floor_db) / (fft_ceiling_db - fft_floor_db)) * (height - 1)
            self.fft_canvas.create_line(0, y_grid, width, y_grid, fill="#374151")
            self.fft_canvas.create_text(6, y_grid - 2, anchor="sw", text=f"{db} dB", fill="#9ca3af")

        peak_index = int(np.argmax(magnitude[1:])) + 1 if magnitude.size > 1 else 0
        peak_freq = freqs[peak_index]
        peak_db = magnitude[peak_index]
        peak_x = x[peak_index]
        peak_y = y[peak_index]

        self.fft_canvas.create_line(*points, fill="#34d399", width=1.5, smooth=False)
        self.fft_canvas.create_line(peak_x, peak_y, peak_x, height, fill="#f59e0b", dash=(4, 3))
        self.fft_canvas.create_oval(peak_x - 3, peak_y - 3, peak_x + 3, peak_y + 3, fill="#f59e0b", outline="")
        self.fft_canvas.create_text(
            8,
            8,
            anchor="nw",
            text=f"FFT of {window_seconds:.2f} s",
            fill="#d1d5db",
        )
        self.fft_canvas.create_text(
            width - 8,
            8,
            anchor="ne",
            text=f"Peak {peak_freq:.1f} Hz  {peak_db:.1f} dBFS",
            fill="#fbbf24",
        )

    def on_close(self) -> None:
        try:
            sd.stop()
        except Exception:
            pass

        if self.reader:
            self.reader.stop()
            self.reader = None

        self.root.destroy()


def main() -> None:
    print("[MicChiara] main start", file=sys.stderr, flush=True)
    root = Tk()
    print("[MicChiara] Tk root created", file=sys.stderr, flush=True)
    app = RecorderApp(root)
    print("[MicChiara] entering mainloop", file=sys.stderr, flush=True)
    root.mainloop()


if __name__ == "__main__":
    main()
