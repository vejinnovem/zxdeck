"""Convert tape signal events to unsigned 8-bit mono PCM."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import BinaryIO

from zxdeck.tape.pulses import (
    DirectRecording,
    GeneralizedData,
    SignalLevel,
    EncodedData,
    Pause,
    Pulse,
    PulseRun,
    TapeEvent,
    ZX_CLOCK_HZ,
)


LevelSource = int | Callable[[], int]
PhaseProgress = Callable[[int, str], None]


def count_pcm_samples(
    events: Iterable[TapeEvent],
    *,
    sample_rate: int = 44_100,
) -> int:
    """Return the exact PCM sample count without generating the PCM bytes."""
    if sample_rate <= 0:
        raise ValueError("sample rate must be positive")

    total = 0
    fraction = 0

    def add_tstates(tstates: int) -> None:
        nonlocal total, fraction
        scaled = tstates * sample_rate + fraction
        count, fraction = divmod(scaled, ZX_CLOCK_HZ)
        total += count

    for event in events:
        if isinstance(event, Pulse):
            add_tstates(event.tstates)
        elif isinstance(event, PulseRun):
            add_tstates(event.tstates * event.count)
        elif isinstance(event, EncodedData):
            if not 1 <= event.used_bits_last_byte <= 8:
                raise ValueError("invalid encoded-data used-bit count")
            if not event.data:
                continue
            full = event.data[:-1]
            last = event.data[-1]
            total_bits = len(full) * 8 + event.used_bits_last_byte
            ones = sum(value.bit_count() for value in full)
            mask = 0xFF & (0xFF << (8 - event.used_bits_last_byte))
            ones += (last & mask).bit_count()
            zeros = total_bits - ones
            add_tstates(
                2
                * (
                    zeros * event.zero_tstates
                    + ones * event.one_tstates
                )
            )
        elif isinstance(event, GeneralizedData):
            add_tstates(event.duration_tstates())
        elif isinstance(event, Pause):
            if event.milliseconds:
                fraction = 0
                total += round(event.milliseconds * sample_rate / 1000)
        elif isinstance(event, DirectRecording):
            if not 1 <= event.used_bits_last_byte <= 8:
                raise ValueError("invalid direct-recording used-bit count")
            if not event.data:
                continue
            total_bits = (len(event.data) - 1) * 8 + event.used_bits_last_byte
            add_tstates(total_bits * event.tstates_per_sample)

    return total


def write_pcm(
    events: Iterable[TapeEvent],
    output: BinaryIO,
    *,
    sample_rate: int = 44_100,
    cancelled: Callable[[], bool] = lambda: False,
    chunk_size: int = 32_768,
    level_percent: LevelSource = 100,
    progress: Callable[[int], None] | None = None,
    phase_progress: PhaseProgress | None = None,
    event_progress: Callable[[int, int], None] | None = None,
) -> int:
    """Write PCM incrementally and return its total sample count.

    ``phase_progress`` reports both regular flushed progress and exact logical
    signal boundaries. Pulse/pulse-run sections are ``pilot`` (including sync
    pulses), encoded/direct data are ``data`` and silence blocks are ``pause``.

    A phase transition first flushes any samples belonging to the previous
    phase, then reports the new phase at the exact sample offset where it
    begins. This keeps UI pilot/data stripes from lagging by up to one complete
    PCM chunk or attributing a mixed chunk to the wrong phase.
    """
    if sample_rate <= 0:
        raise ValueError("sample rate must be positive")
    if chunk_size <= 0:
        raise ValueError("chunk size must be positive")

    buffer = bytearray()
    level = False
    fraction = 0
    total = 0
    low_value = 32
    high_value = 224
    current_phase: str | None = None
    last_signal_level: bool | None = None
    after_pause = False

    def refresh_signal_levels() -> None:
        nonlocal low_value, high_value
        raw = level_percent() if callable(level_percent) else level_percent
        percent = max(0, min(100, int(raw)))
        amplitude = round(96 * percent / 100)
        low_value = 128 - amplitude
        high_value = 128 + amplitude

    def samples_for_tstates(tstates: int) -> int:
        nonlocal fraction
        scaled = tstates * sample_rate + fraction
        count, fraction = divmod(scaled, ZX_CLOCK_HZ)
        return count

    def flush() -> None:
        if not buffer:
            return
        output.write(buffer)
        buffer.clear()
        if progress is not None:
            progress(total)
        if phase_progress is not None and current_phase is not None:
            phase_progress(total, current_phase)
        refresh_signal_levels()

    def set_phase(phase: str) -> None:
        nonlocal current_phase
        if phase == current_phase:
            return
        # Never let a buffer span two logical phases. Otherwise the callback
        # only discovers the new phase after enough new samples arrive to fill
        # the chunk, which can delay a UI transition by one full chunk.
        if current_phase is not None:
            flush()
        current_phase = phase
        if phase_progress is not None:
            phase_progress(total, current_phase)

    def append_signal(is_high: bool, count: int) -> None:
        nonlocal total, last_signal_level
        if count:
            last_signal_level = is_high
        while count:
            room = chunk_size - len(buffer)
            take = min(count, room)
            value = high_value if is_high else low_value
            buffer.extend(bytes((value,)) * take)
            count -= take
            total += take
            if len(buffer) >= chunk_size:
                flush()

    def write_symbol(polarity: int, pulses: tuple[int, ...]) -> None:
        nonlocal level
        # The existing generator stores the level of the *next* pulse,
        # not the last emitted pulse. TZX flags refer to the latter.
        if polarity == 1:
            level = not level
        elif polarity == 2:
            level = False
        elif polarity == 3:
            level = True
        for duration in pulses:
            append_signal(level, samples_for_tstates(duration))
            level = not level

    refresh_signal_levels()

    for index, event in enumerate(events):
        if cancelled():
            break
        if event_progress is not None:
            event_progress(index, total)
        if isinstance(event, (Pulse, PulseRun)):
            after_pause = False
            set_phase("pilot")
            count = event.count if isinstance(event, PulseRun) else 1
            for pulse_index in range(count):
                if pulse_index % 256 == 0 and cancelled():
                    return total
                append_signal(level, samples_for_tstates(event.tstates))
                level = not level
        elif isinstance(event, EncodedData):
            after_pause = False
            set_phase("data")
            if not 1 <= event.used_bits_last_byte <= 8:
                raise ValueError("invalid encoded-data used-bit count")
            for byte_index, value in enumerate(event.data):
                if cancelled():
                    return total
                bit_count = (
                    event.used_bits_last_byte
                    if byte_index == len(event.data) - 1
                    else 8
                )
                for shift in range(7, 7 - bit_count, -1):
                    duration = (
                        event.one_tstates
                        if value & (1 << shift)
                        else event.zero_tstates
                    )
                    for _ in range(2):
                        append_signal(level, samples_for_tstates(duration))
                        level = not level
        elif isinstance(event, SignalLevel):
            # Explicit level applies to the next emitted sample.
            level = event.high
            after_pause = False
        elif isinstance(event, GeneralizedData):
            # A pause resets the ordinary-pulse start to low. Generalized
            # symbols instead define polarity relative to the preceding level.
            if after_pause and last_signal_level is not None:
                level = not last_signal_level
            after_pause = False
            if event.pilot:
                set_phase("pilot")
                for polarity, pulses, repetitions in event.pilot:
                    for index in range(repetitions):
                        if index % 256 == 0 and cancelled():
                            flush()
                            return total
                        write_symbol(polarity, pulses)
            if event.symbol_count:
                set_phase("data")
                for index, symbol in enumerate(event.data_symbols()):
                    if index % 256 == 0 and cancelled():
                        flush()
                        return total
                    write_symbol(*event.alphabet[symbol])
        elif isinstance(event, Pause):
            if not event.milliseconds:
                continue
            set_phase("pause")
            fraction = 0
            count = round(event.milliseconds * sample_rate / 1000)
            first = min(count, (sample_rate + 999) // 1000)
            # TZX requires an opposite-level pulse for at least 1 ms,
            # then a low signal for the remainder of the pause.
            # Direct recordings retain their last sample level, unlike
            # ordinary pulses, so use the last actual signal level.
            first_level = not last_signal_level if last_signal_level is not None else level
            append_signal(first_level, first)
            append_signal(False, count - first)
            level = False
            after_pause = True
        elif isinstance(event, DirectRecording):
            after_pause = False
            set_phase("data")
            if not 1 <= event.used_bits_last_byte <= 8:
                raise ValueError("invalid direct-recording used-bit count")
            for byte_index, value in enumerate(event.data):
                if cancelled():
                    return total
                bit_count = (
                    event.used_bits_last_byte
                    if byte_index == len(event.data) - 1
                    else 8
                )
                for shift in range(7, 7 - bit_count, -1):
                    level = bool(value & (1 << shift))
                    append_signal(
                        level,
                        samples_for_tstates(event.tstates_per_sample),
                    )
    if buffer:
        flush()
    return total
