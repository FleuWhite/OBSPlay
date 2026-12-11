import os
import tempfile
import unittest

from core import track_names


class _FakeWs:
    """Answers the handful of requests read_routing makes."""

    connected = True

    def __init__(self, routing: dict, mask: int, capture_audio: bool = False) -> None:
        self.routing = routing          # input name -> set of tracks
        self.mask = mask
        self.capture_audio = capture_audio

    def request(self, kind, data=None, **_):
        data = data or {}
        if kind == "GetInputList":
            inputs = [{"inputName": n, "unversionedInputKind": "wasapi_output_capture"}
                      for n in self.routing]
            inputs.append({"inputName": "Game Capture", "unversionedInputKind": "game_capture"})
            inputs.append({"inputName": "Webcam", "unversionedInputKind": "dshow_input"})
            return {"inputs": inputs}
        if kind == "GetSpecialInputs":
            return {}
        if kind == "GetInputSettings":
            return {"inputSettings": {"capture_audio": self.capture_audio}}
        if kind == "GetInputAudioTracks":
            name = data["inputName"]
            if name == "Webcam":
                return None             # no audio
            tracks = self.routing.get(name, {1, 2, 3, 4, 5})
            return {"inputAudioTracks": {str(t): t in tracks for t in range(1, 7)}}
        if kind == "GetProfileParameter":
            return {"parameterValue": str(self.mask)}
        return None


class TrackNamesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        track_names.set_store_path_for_tests(os.path.join(self._tmp.name, "tn.json"))
        self.ws = _FakeWs({"Desktop": {1, 4}, "Mic": {1, 2}, "Discord": {3}}, mask=0b1111)

    def tearDown(self):
        self._tmp.cleanup()

    def test_routing_follows_rec_tracks_and_skips_silent_capture(self):
        routing = track_names.read_routing(self.ws)
        self.assertEqual(routing["tracks"], [1, 2, 3, 4])
        self.assertEqual(routing["labels"], ["Desktop + Mic", "Mic", "Discord", "Desktop"])

        self.ws.capture_audio = True
        self.assertIn("Game Capture", track_names.read_routing(self.ws)["labels"][0])

    def test_disabled_track_shifts_streams(self):
        self.ws.mask = 0b0101            # tracks 1 and 3 only
        self.assertEqual(track_names.read_routing(self.ws)["labels"],
                         ["Desktop + Mic", "Discord"])

    def test_snapshot_survives_rerouting_and_exports_inherit(self):
        track_names.snapshot(self.ws, r"D:\clips\Replay 2000-01-01 12-00-00.mp4")
        self.ws.routing["Discord"] = {4}
        track_names.refresh(self.ws)

        # moved by Smart Folders: same name, other folder
        self.assertEqual(track_names.labels_for(r"E:\Game\Replay 2000-01-01 12-00-00.mp4")[2],
                         "Discord")
        # a trim of it, second copy
        self.assertEqual(
            track_names.labels_for(r"E:\trimmed\Replay 2000-01-01 12-00-00_trimmed_1.mp4")[2],
            "Discord")
        # a clip with no snapshot uses the current routing
        self.assertEqual(track_names.labels_for(r"D:\old.mp4")[3], "Desktop + Discord")

    def test_derive_labels_subset_and_mix(self):
        src = r"D:\clips\Replay 1.mp4"
        track_names.snapshot(self.ws, src)
        track_names.derive(r"D:\t\Replay 1_trimmed.mp4", src, [[2]])
        self.assertEqual(track_names.labels_for(r"D:\t\Replay 1_trimmed.mp4"), ["Discord"])
        track_names.derive(r"D:\t\Replay 1_trimmed_1.mp4", src, [[1, 2]])
        self.assertEqual(track_names.labels_for(r"D:\t\Replay 1_trimmed_1.mp4"),
                         ["Mix: Mic + Discord"])

    def test_persists(self):
        track_names.snapshot(self.ws, r"D:\a.mp4")
        track_names.set_store_path_for_tests(os.path.join(self._tmp.name, "tn.json"))
        self.assertEqual(track_names.labels_for(r"D:\a.mp4")[1], "Mic")


if __name__ == "__main__":
    unittest.main()
