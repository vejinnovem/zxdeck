from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from zxdeck.core.state import TransportState
from zxdeck.frontends.touch import Screen, TouchUIController
from zxdeck.tape import inspect_tape_segments, selected_event_index


class SegmentNavigationUITests(unittest.TestCase):
    def test_random_opens_tape_from_entire_library_without_playing(self) -> None:
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            paths = tuple(Path(directory) / name for name in ("A.tap", "Z.tzx"))
            paths[0].write_bytes(b"\x02\x00\x00\x00")
            paths[1].write_bytes(b"ZXTape!\x1a\x01\x14\x10\xe8\x03\x02\x00\x00\x00")
            controller = TouchUIController(tuple(p.name for p in paths), file_paths=paths)
            controller.search_query = "A.tap"
            controller.screen = Screen.LETTERS
            with patch("zxdeck.frontends.touch.controller.random.randrange", return_value=1) as choose:
                controller.handle_action("random")
            choose.assert_called_once_with(2)
            self.assertEqual(Screen.HOME, controller.screen)
            self.assertEqual(paths[1], controller.selected_tape_path)
            self.assertEqual("Z.tzx", controller.state.tape_name)
            self.assertEqual("", controller.search_query)
            self.assertEqual(0.0, controller.state.position_seconds)
            self.assertEqual(TransportState.STOPPED, controller.state.transport)
            self.assertEqual(1, controller.state.segment_count)

    def test_random_with_empty_library_is_safe(self) -> None:
        controller = TouchUIController(())
        controller.screen = Screen.LETTERS
        controller.handle_action("random")
        self.assertEqual(Screen.LETTERS, controller.screen)

    def test_rewind_inside_first_segment_resets_position(self) -> None:
        for suffix, image in (
            (".tap", b"\x02\x00\x00\x00"),
            (".tzx", b"ZXTape!\x1a\x01\x14\x10\xe8\x03\x02\x00\x00\x00"),
        ):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / ("game" + suffix)
                path.write_bytes(image)
                controller = TouchUIController((path.name,), file_paths=(path,))
                controller.handle_action("files")
                controller.handle_action("open:0")
                controller.state = controller.state.next_revision(
                    position_seconds=3.0, transport=TransportState.PLAYING
                )
                controller.handle_action("rewind")
                self.assertEqual(0.0, controller.state.position_seconds)
                self.assertEqual(TransportState.STOPPED, controller.state.transport)
                self.assertEqual(0, selected_event_index(path))
                controller.handle_action("play")
                self.assertEqual(0.0, controller.state.position_seconds)

    def test_forward_rewind_and_play_select_tape_blocks(self) -> None:
        header = (
            b"\x00\x00"
            + b"RING      "
            + (2).to_bytes(2, "little")
            + (10).to_bytes(2, "little")
            + (0).to_bytes(2, "little")
            + b"\x00"
        )
        data = b"\xff\x00"
        image = (
            len(header).to_bytes(2, "little")
            + header
            + len(data).to_bytes(2, "little")
            + data
        )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ring.tap"
            path.write_bytes(image)
            segments = inspect_tape_segments(path)
            controller = TouchUIController(
                (path.name,),
                file_paths=(path,),
            )

            controller.handle_action("files")
            controller.handle_action("open:0")
            self.assertEqual(Screen.HOME, controller.screen)
            self.assertEqual(1, controller.state.segment_index)
            self.assertEqual(2, controller.state.segment_count)
            self.assertEqual("PROGRAM RING", controller.state.segment_label)
            self.assertEqual(
                tuple(segment.start_seconds for segment in segments),
                controller.state.segment_starts,
            )
            self.assertIsNotNone(controller.state.duration_seconds)
            self.assertGreater(
                controller.state.duration_seconds,
                segments[-1].start_seconds,
            )

            controller.handle_action("forward")
            self.assertEqual(2, controller.state.segment_index)
            self.assertEqual("DATA RING", controller.state.segment_label)
            self.assertAlmostEqual(
                segments[1].start_seconds,
                controller.state.position_seconds,
            )

            controller.handle_action("play")
            self.assertEqual(TransportState.PLAYING, controller.state.transport)
            self.assertEqual(
                segments[1].event_index,
                selected_event_index(path),
            )

            controller.handle_action("rewind")
            self.assertEqual(TransportState.STOPPED, controller.state.transport)
            self.assertEqual(1, controller.state.segment_index)
            self.assertEqual(
                segments[0].event_index,
                selected_event_index(path),
            )


if __name__ == "__main__":
    unittest.main()
