from __future__ import annotations

from io import BytesIO
from pathlib import Path
import tempfile
import unittest

from zxdeck.audio.pcm import count_pcm_samples, write_pcm
from zxdeck.tape import inspect_tape_timeline
from zxdeck.tape.pulses import (
    DirectRecording,
    GeneralizedData,
    SignalLevel,
    ZX_CLOCK_HZ,
    EncodedData,
    Pause,
    Pulse,
    PulseRun,
    TapeDecodeError,
    TapeStop,
    iter_tape_events,
)


class TapePulseTests(unittest.TestCase):
    def test_tap_header_uses_standard_pilot_and_pause(self) -> None:
        block = bytes((0x00, 0x00))
        image = len(block).to_bytes(2, "little") + block
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "header.tap"
            path.write_bytes(image)
            events = list(iter_tape_events(path))

        self.assertEqual(PulseRun(2168, 8063), events[0])
        self.assertEqual(Pulse(667), events[1])
        self.assertEqual(Pulse(735), events[2])
        self.assertEqual(EncodedData(block, 855, 1710), events[3])
        self.assertEqual(Pause(1000), events[-1])
        self.assertEqual(5, len(events))

    def test_tzx_turbo_and_direct_recording_are_decoded(self) -> None:
        turbo_header = (
            (100).to_bytes(2, "little")
            + (101).to_bytes(2, "little")
            + (102).to_bytes(2, "little")
            + (103).to_bytes(2, "little")
            + (104).to_bytes(2, "little")
            + (2).to_bytes(2, "little")
            + bytes((1,))
            + (20).to_bytes(2, "little")
            + (1).to_bytes(3, "little")
        )
        direct_header = (
            (79).to_bytes(2, "little")
            + (10).to_bytes(2, "little")
            + bytes((2,))
            + (1).to_bytes(3, "little")
        )
        image = (
            b"ZXTape!\x1a\x01\x14"
            + b"\x11"
            + turbo_header
            + b"\x80"
            + b"\x15"
            + direct_header
            + b"\x80"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "turbo.tzx"
            path.write_bytes(image)
            events = list(iter_tape_events(path))

        self.assertEqual(PulseRun(100, 2), events[0])
        self.assertEqual(Pulse(101), events[1])
        self.assertEqual(Pulse(102), events[2])
        self.assertEqual(EncodedData(b"\x80", 103, 104, 1), events[3])
        self.assertEqual(Pause(20), events[4])
        self.assertEqual(DirectRecording(79, b"\x80", 2), events[5])
        self.assertEqual(Pause(10), events[6])

    def test_truncated_generalized_tzx_fails_explicitly(self) -> None:
        image = b"ZXTape!\x1a\x01\x14\x19\x00\x00\x00\x00"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "generalized.tzx"
            path.write_bytes(image)
            with self.assertRaisesRegex(TapeDecodeError, "0x19"):
                list(iter_tape_events(path))

    def test_generalized_symbols_and_pcm(self) -> None:
        import struct
        # Pilot: two repetitions of a forced-low, two-pulse symbol.
        # Data: three symbols from a non-power-of-two alphabet (MSB first).
        body = (
            struct.pack("<HIBBIBB", 1, 1, 2, 1, 3, 2, 3)
            + struct.pack("<BHH", 2, 2, 1)
            + struct.pack("<BH", 0, 2)
            + struct.pack("<BHH", 0, 1, 0)
            + struct.pack("<BHH", 1, 2, 0)
            + struct.pack("<BHH", 3, 3, 0)
            + b"\x18"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "generalized.tzx"
            path.write_bytes(b"ZXTape!\x1a\x01\x14\x19" + struct.pack("<I", len(body)) + body)
            events = list(iter_tape_events(path))
            timeline = inspect_tape_timeline(path)
        self.assertIsInstance(events[0], GeneralizedData)
        self.assertEqual([0, 1, 2], list(events[0].data_symbols()))
        self.assertEqual(12, events[0].duration_tstates())
        self.assertAlmostEqual(0.001 + 12 / ZX_CLOCK_HZ, timeline.duration_seconds)
        self.assertEqual("GENERALIZED BLOCK 1", timeline.segments[0].label)
        output = BytesIO()
        count = write_pcm(events, output, sample_rate=ZX_CLOCK_HZ)
        expected = bytes([32, 32, 224, 32, 32, 224, 32, 32, 32, 224, 224, 224])
        # Flag 1 keeps the previous emitted level (low after symbol 0).
        self.assertEqual(expected, output.getvalue()[:12])
        self.assertEqual(3512, count)
        self.assertEqual(count, count_pcm_samples(events, sample_rate=ZX_CLOCK_HZ))

    def test_generalized_single_symbol_and_signal_level(self) -> None:
        import struct
        body = struct.pack("<HIBBIBB", 0, 0, 0, 0, 3, 1, 1) + struct.pack("<BH", 0, 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "single.tzx"
            path.write_bytes(
                b"ZXTape!\x1a\x01\x14\x2b\x01\x00\x00\x00\x01\x19"
                + struct.pack("<I", len(body)) + body
            )
            events = list(iter_tape_events(path))
        self.assertEqual(SignalLevel(True), events[0])
        output = BytesIO()
        self.assertEqual(3, write_pcm(events, output, sample_rate=ZX_CLOCK_HZ))
        self.assertEqual(bytes([224, 32, 224]), output.getvalue())

    def test_diagnostics_reports_block_offsets_without_changing_events(self) -> None:
        image = b"ZXTape!\x1a\x01\x14\x30\x01A\x12\x64\x00\x02\x00\x20\x0a\x00"
        reports = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.tzx"
            path.write_bytes(image)
            events = list(iter_tape_events(path, on_block=lambda *args: reports.append(args)))
            self.assertEqual(list(iter_tape_events(path)), events)
        self.assertEqual([(0x30, 10, 0), (0x12, 13, 0), (0x20, 18, 1)], reports)
        output = BytesIO()
        positions = []
        write_pcm(events, output, sample_rate=ZX_CLOCK_HZ,
                  event_progress=lambda *args: positions.append(args))
        self.assertEqual([(0, 0), (1, 200)], positions)

    def test_zero_data_pause_means_no_pause_but_zero_pause_block_stops(self) -> None:
        standard = b"\x10\x00\x00\x01\x00\xff"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "no-pause.tzx"
            path.write_bytes(b"ZXTape!\x1a\x01\x14" + standard)
            self.assertNotIsInstance(list(iter_tape_events(path))[-1], Pause)

            path.write_bytes(b"ZXTape!\x1a\x01\x14\x20\x00\x00")
            self.assertEqual([TapeStop()], list(iter_tape_events(path)))

    def test_pcm_preserves_fractional_timing_and_pause(self) -> None:
        output = BytesIO()
        count = write_pcm(
            [Pulse(1750000), Pulse(1750000), Pause(100)],
            output,
            sample_rate=100,
        )
        self.assertEqual(110, count)
        self.assertEqual(bytes((32,)) * 50, output.getvalue()[:50])
        self.assertEqual(bytes((224,)) * 50, output.getvalue()[50:100])
        self.assertEqual(bytes((128,)) * 10, output.getvalue()[100:])

    def test_phase_progress_reports_exact_boundary_before_new_phase_chunk_fills(self) -> None:
        output = BytesIO()
        reported: list[tuple[int, str]] = []
        count = write_pcm(
            [
                Pulse(1_750_000),
                EncodedData(b"\x00", 175_000, 175_000),
            ],
            output,
            sample_rate=100,
            chunk_size=10_000,
            phase_progress=lambda samples, phase: reported.append((samples, phase)),
        )

        self.assertEqual(130, count)
        data_reports = [samples for samples, phase in reported if phase == "data"]
        self.assertTrue(data_reports)
        self.assertEqual(50, data_reports[0])
        self.assertIn((50, "pilot"), reported)

    def test_pcm_generation_can_be_cancelled_inside_a_long_run(self) -> None:
        output = BytesIO()
        checks = 0

        def cancelled() -> bool:
            nonlocal checks
            checks += 1
            return checks > 1

        count = write_pcm(
            [PulseRun(2168, 8063)],
            output,
            cancelled=cancelled,
        )
        self.assertLess(count, 8063 * 28)


if __name__ == "__main__":
    unittest.main()
