"""Run tape decoding and ALSA writes outside the touchscreen process."""

from __future__ import annotations

from dataclasses import dataclass
import multiprocessing
import time
from datetime import datetime, timezone
from collections import defaultdict
from pathlib import Path
import queue
import subprocess
from typing import Literal

from zxdeck.audio.pcm import count_pcm_samples, write_pcm
from zxdeck.tape import TapeStop, selected_event_index
from zxdeck.tape.pulses import DirectRecording, EncodedData, GeneralizedData, Pulse, PulseRun, SignalLevel, Pause, iter_tape_events


TapePhase = Literal["pilot", "data", "pause"]


@dataclass(frozen=True, slots=True)
class PlaybackEvent:
    kind: Literal["started", "progress", "finished", "stopped", "error"]
    message: str = ""
    position_seconds: float | None = None
    duration_seconds: float | None = None
    phase: TapePhase | None = None
    tape_status: str | None = None


class AudioPlayer:
    """Small controller for one disposable playback worker process."""

    def __init__(
        self,
        device: str = "default",
        sample_rate: int = 44_100,
        output_level: int = 25,
    ) -> None:
        self.device = device
        self.sample_rate = sample_rate
        self.output_level = max(0, min(100, int(output_level)))
        self._process = None
        self._cancel = None
        self._events = None
        self._level = None

    @property
    def active(self) -> bool:
        return self._process is not None and self._process.is_alive()

    def set_output_level(self, level: int) -> None:
        self.output_level = max(0, min(100, int(level)))
        if self._level is not None:
            self._level.value = self.output_level

    def play(self, path: str | Path) -> None:
        self.stop()
        tape_path = Path(path)
        start_event_index = selected_event_index(tape_path)
        context = multiprocessing.get_context("spawn")
        self._cancel = context.Event()
        self._events = context.Queue()
        self._level = context.Value("i", self.output_level, lock=False)
        self._process = context.Process(
            target=_play_worker,
            args=(
                str(tape_path),
                self.device,
                self.sample_rate,
                start_event_index,
                self._cancel,
                self._events,
                self._level,
            ),
            name="zxdeck-audio",
            daemon=True,
        )
        self._process.start()

    def stop(self) -> None:
        process = self._process
        if process is None:
            self._close_ipc()
            return
        if process.is_alive() and self._cancel is not None:
            self._cancel.set()
            process.join(timeout=1.0)
        if process.is_alive():
            process.terminate()
            process.join(timeout=1.0)
        self._close_ipc()

    def poll(self) -> PlaybackEvent | None:
        if self._events is None:
            return None
        latest = None
        while True:
            try:
                latest = self._events.get_nowait()
            except queue.Empty:
                if (
                    latest is not None
                    and latest.kind in {"finished", "stopped", "error"}
                    and self._process is not None
                ):
                    self._process.join(timeout=0.2)
                    if not self._process.is_alive():
                        self._close_ipc()
                return latest

    def close(self) -> None:
        self.stop()

    def _close_ipc(self) -> None:
        events = self._events
        if events is not None:
            events.close()
            events.join_thread()
        self._process = None
        self._cancel = None
        self._events = None
        self._level = None


def _signal_description(event) -> str:
    if isinstance(event, GeneralizedData):
        # Log definitions only, not the potentially huge symbol stream.
        pilot = sorted({(mode, pulses) for mode, pulses, _ in event.pilot})
        return (f"generalized pilot_defs={pilot!r} data_defs={event.alphabet!r} "
                f"pilot_entries={len(event.pilot)} symbols={event.symbol_count}")
    if isinstance(event, EncodedData):
        return (f"encoded bytes={len(event.data)} zero={event.zero_tstates} "
                f"one={event.one_tstates} last_bits={event.used_bits_last_byte}")
    if isinstance(event, DirectRecording):
        return f"direct bytes={len(event.data)} sample_tstates={event.tstates_per_sample} last_bits={event.used_bits_last_byte}"
    return repr(event)


def _play_worker(
    path,
    device,
    sample_rate,
    start_event_index,
    cancelled,
    events,
    output_level,
) -> None:
    command = (
        "aplay",
        "-q",
        "-D",
        device,
        "-t",
        "raw",
        "-f",
        "U8",
        "-c",
        "1",
        "-r",
        str(sample_rate),
    )
    player = None
    duration_seconds = None
    blocks = []
    # Keep only the latest two sessions on disk, independent of journald retention.
    log = None
    try:
        log_path = Path.home() / ".local/state/zxdeck/playback.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.exists():
            log_path.replace(log_path.with_suffix(".previous.log"))
        log = log_path.open("w", encoding="utf-8", buffering=1)
    except OSError:
        pass

    def trace(message: str) -> None:
        line = f"{datetime.now(timezone.utc).isoformat(timespec='milliseconds')} {message}"
        # Never let a diagnostics storage failure interrupt audio playback.
        if log is not None:
            try:
                log.write(line + "\n")
            except OSError:
                pass

    def report_block(block_id, offset, event_index):
        name = "TAP" if block_id is None else f"0x{block_id:02X}"
        blocks.append((name, offset, event_index))
        trace(f"SCAN block={len(blocks)} id={name} offset={offset} event={event_index}")

    trace(f"PLAY file={path!r} device={device!r} rate={sample_rate} level={output_level.value} start_event={start_event_index}")
    try:
        tape_events = tuple(iter_tape_events(path, on_block=report_block))
        trace("SCAN COMPLETE ids=" + ",".join(sorted({block[0] for block in blocks})))
        tape_format = "TAP" if blocks and blocks[0][0] == "TAP" else "TZX"
        has_generalized = any(block[0] == "0x19" for block in blocks)
        tape_status = tape_format + (" HAS 0x19" if has_generalized else "")
        start_event_index = min(
            len(tape_events),
            max(0, int(start_event_index)),
        )
        total_samples = count_pcm_samples(
            tape_events,
            sample_rate=sample_rate,
        )
        base_samples = count_pcm_samples(
            tape_events[:start_event_index],
            sample_rate=sample_rate,
        )
        duration_seconds = total_samples / sample_rate

        remaining = tape_events[start_event_index:]
        stop_offset = next(
            (
                index
                for index, event in enumerate(remaining)
                if isinstance(event, TapeStop)
            ),
            None,
        )
        playback_events = (
            remaining[:stop_offset]
            if stop_offset is not None
            else remaining
        )

        player = subprocess.Popen(command, stdin=subprocess.PIPE)
        if player.stdin is None:
            raise RuntimeError("cannot open ALSA input pipe")
        events.put(
            PlaybackEvent(
                "started",
                tape_status=tape_status,
                position_seconds=base_samples / sample_rate,
                duration_seconds=duration_seconds,
            )
        )

        starts = defaultdict(list)
        for block_number, (name, offset, event_index) in enumerate(blocks, 1):
            starts[event_index].append((block_number, name, offset))
        active_block = None
        last_report = 0.0

        def report_event(index: int, samples: int) -> None:
            nonlocal active_block, tape_status
            absolute_index = start_event_index + index
            boundary = starts.get(absolute_index)
            if boundary:
                # The last block at a shared event index owns the next event.
                active_block = boundary[-1]
                number, name, offset = active_block
                tape_status = f"{tape_format} {name} #{number}" if tape_format == "TZX" else f"TAP BLOCK #{number}"
                if has_generalized and name != "0x19":
                    tape_status += " [19]"
                trace(f"BLOCK number={number} id={name} offset={offset} event={absolute_index} generated_s={(base_samples + samples)/sample_rate:.3f}")
            event = playback_events[index]
            if isinstance(event, (GeneralizedData, EncodedData, DirectRecording, PulseRun, SignalLevel, Pause)):
                trace(f"SIGNAL event={absolute_index} {_signal_description(event)}")

        def report_phase_progress(samples: int, phase: str) -> None:
            nonlocal last_report
            now = time.monotonic()
            if now - last_report >= 1.0:
                last_report = now
                trace(f"PROGRESS block={active_block!r} phase={phase} generated_s={(base_samples + samples)/sample_rate:.3f} level={output_level.value}")
            events.put(
                PlaybackEvent(
                    "progress",
                    tape_status=tape_status,
                    position_seconds=min(
                        duration_seconds,
                        (base_samples + samples) / sample_rate,
                    ),
                    duration_seconds=duration_seconds,
                    phase=phase if phase in {"pilot", "data", "pause"} else None,
                )
            )

        written_samples = write_pcm(
            playback_events,
            player.stdin,
            sample_rate=sample_rate,
            cancelled=cancelled.is_set,
            chunk_size=8_192,
            level_percent=lambda: output_level.value,
            phase_progress=report_phase_progress,
            event_progress=report_event,
        )
        absolute_position = min(
            duration_seconds,
            (base_samples + written_samples) / sample_rate,
        )
        player.stdin.close()
        return_code = player.wait()
        trace(f"END generated_s={absolute_position:.3f} cancelled={cancelled.is_set()} alsa_exit={return_code}")
        if cancelled.is_set():
            events.put(
                PlaybackEvent(
                    "stopped",
                    position_seconds=absolute_position,
                    duration_seconds=duration_seconds,
                )
            )
        elif return_code:
            events.put(PlaybackEvent("error", f"ALSA EXIT {return_code}"))
        elif stop_offset is not None:
            events.put(
                PlaybackEvent(
                    "stopped",
                    message="TAPE STOP",
                    position_seconds=absolute_position,
                    duration_seconds=duration_seconds,
                )
            )
        else:
            events.put(
                PlaybackEvent(
                    "finished",
                    position_seconds=absolute_position,
                    duration_seconds=duration_seconds,
                )
            )
    except BrokenPipeError:
        trace("ERROR audio device unavailable")
        events.put(PlaybackEvent("error", "AUDIO DEVICE UNAVAILABLE"))
    except Exception as exc:
        trace(f"ERROR {exc!r}")
        events.put(PlaybackEvent("error", str(exc)))
    finally:
        if log is not None:
            try:
                log.close()
            except OSError:
                pass
        if player is not None and player.poll() is None:
            player.terminate()
            try:
                player.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                player.kill()
