from __future__ import annotations

from io import BytesIO
import unittest

from zxdeck.audio.pcm import count_pcm_samples, write_pcm
from zxdeck.tape.pulses import DirectRecording, EncodedData, GeneralizedData, Pause, Pulse, PulseRun, SignalLevel, ZX_CLOCK_HZ


class PcmTests(unittest.TestCase):
    def test_count_pcm_samples_matches_simple_timing(self) -> None:
        events = (PulseRun(3500, 2), Pause(1000))
        self.assertEqual(1002, count_pcm_samples(events, sample_rate=1000))

    def test_pause_follows_low_pulse_with_high_then_low(self) -> None:
        output = BytesIO()
        events = (Pulse(3500), Pause(3), Pulse(3500))
        count = write_pcm(events, output, sample_rate=1000)
        self.assertEqual(bytes([32, 224, 32, 32, 32]), output.getvalue())
        self.assertEqual(count_pcm_samples(events, sample_rate=1000), count)

    def test_pause_follows_high_pulse_with_low(self) -> None:
        output = BytesIO()
        write_pcm((PulseRun(3500, 2), Pause(3)), output, sample_rate=1000)
        self.assertEqual(bytes([32, 224, 32, 32, 32]), output.getvalue())

    def test_pause_after_direct_recording_uses_opposite_level(self) -> None:
        output = BytesIO()
        write_pcm((DirectRecording(3500, b"\x00", 1), Pause(2)), output,
                  sample_rate=1000)
        self.assertEqual(bytes([32, 224, 32]), output.getvalue())

    def test_pause_at_44100_preserves_total_and_level_scaling(self) -> None:
        output = BytesIO()
        events = (Pulse(3500), Pause(2190))
        count = write_pcm(events, output, sample_rate=44100, level_percent=25)
        self.assertEqual(count_pcm_samples(events, sample_rate=44100), count)
        self.assertEqual(bytes([152]) * 45, output.getvalue()[44:89])
        self.assertEqual(bytes([104]) * (count - 89), output.getvalue()[89:])

    def test_zero_pause_preserves_level_and_fraction(self) -> None:
        events = (Pulse(1800), Pause(0), Pulse(1800), Pulse(3500))
        output = BytesIO()
        reference = BytesIO()
        write_pcm(events, output, sample_rate=1000)
        write_pcm((events[0], *events[2:]), reference, sample_rate=1000)
        self.assertEqual(reference.getvalue(), output.getvalue())
        self.assertEqual(2, count_pcm_samples(events, sample_rate=1000))

    def test_generalized_polarity_after_pause(self) -> None:
        for pause_ms, prior_level in ((3, 32), (1, 224)):
            for mode in range(4):
                for pilot in (False, True):
                    with self.subTest(pause=pause_ms, mode=mode, pilot=pilot):
                        symbol = (mode, (3500, 3500))
                        generalized = (
                            GeneralizedData(((mode, symbol[1], 1),), (), b"", 0)
                            if pilot else GeneralizedData((), (symbol,), b"", 1)
                        )
                        events = (Pulse(3500), Pause(pause_ms), generalized)
                        output = BytesIO()
                        count = write_pcm(events, output, sample_rate=1000)
                        first = (256 - prior_level, prior_level, 32, 224)[mode]
                        self.assertEqual(bytes([prior_level, first, 256 - first]),
                                         output.getvalue()[-3:])
                        self.assertEqual(count_pcm_samples(events, sample_rate=1000), count)

    def test_generalized_after_pause_respects_explicit_signal_level(self) -> None:
        output = BytesIO()
        events = (Pulse(3500), Pause(3), SignalLevel(False),
                  GeneralizedData((), ((0, (3500,)),), b"", 1))
        write_pcm(events, output, sample_rate=1000)
        self.assertEqual(bytes([32, 224, 32, 32, 32]), output.getvalue())

    def test_output_level_scales_signal_around_u8_silence(self) -> None:
        full = BytesIO()
        quiet = BytesIO()
        events = (Pulse(1), Pulse(1))
        write_pcm(events, full, sample_rate=ZX_CLOCK_HZ, chunk_size=1, level_percent=100)
        write_pcm(events, quiet, sample_rate=ZX_CLOCK_HZ, chunk_size=1, level_percent=25)

        self.assertEqual(bytes((32, 224)), full.getvalue())
        self.assertEqual(bytes((104, 152)), quiet.getvalue())

    def test_progress_reports_written_samples(self) -> None:
        output = BytesIO()
        progress = []
        total = write_pcm(
            (PulseRun(1, 3),),
            output,
            sample_rate=ZX_CLOCK_HZ,
            chunk_size=2,
            progress=progress.append,
        )
        self.assertEqual(3, total)
        self.assertEqual([2, 3], progress)

    def test_phase_progress_distinguishes_pilot_data_and_pause(self) -> None:
        output = BytesIO()
        phases = []
        write_pcm(
            (
                Pulse(3500),
                EncodedData(b"\x00", zero_tstates=3500, one_tstates=3500),
                Pause(1),
            ),
            output,
            sample_rate=1000,
            chunk_size=1,
            phase_progress=lambda _samples, phase: phases.append(phase),
        )

        self.assertEqual("pilot", phases[0])
        self.assertIn("data", phases)
        self.assertEqual("pause", phases[-1])


if __name__ == "__main__":
    unittest.main()
