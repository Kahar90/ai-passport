import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import config, secret, speech

CONTENT = bytes(range(256)) * 20
SMALL = speech.Model("small", "Small", "", "some/repo", "abc", "small.gguf", len(CONTENT),
                     hashlib.sha256(CONTENT).hexdigest())
OTHER = speech.Model("other", "Other", "", "some/other", "abc", "other.gguf", len(CONTENT),
                     hashlib.sha256(CONTENT).hexdigest())


class Home(unittest.TestCase):
    """A user folder of its own, with two tiny speech models on offer."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        for patch in (
            mock.patch.dict(os.environ, LOCALAPPDATA=folder.name, APPDATA=folder.name),
            mock.patch.object(Path, "home", return_value=self.home),
            mock.patch.object(speech, "MODELS", (SMALL, OTHER)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, model, content=CONTENT):
        path = speech.models_dir() / model.file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path


class ModelTests(Home):
    def test_dictation_works_with_any_model_that_is_there(self):
        self.assertIsNone(speech.load_settings())
        other = self.put(OTHER)
        speech.choose(SMALL)  # its file is gone
        self.assertEqual(speech.load_settings().model_path, str(other))
        small = self.put(SMALL)
        self.assertEqual(speech.load_settings().model_path, str(small))

    def test_a_model_that_minutes_downloaded_is_used_from_its_place(self):
        path = self.home / ".cache/huggingface/hub/models--some--repo/snapshots/xyz/small.gguf"
        path.parent.mkdir(parents=True)
        path.write_bytes(CONTENT)
        self.assertEqual(speech.find(SMALL), path)

    def test_half_a_file_is_no_model(self):
        self.put(SMALL, CONTENT[:100])
        self.assertIsNone(speech.find(SMALL))


class Answer:
    def __init__(self, data, status):
        self.data, self.status = data, status

    def read(self, size):
        part, self.data = self.data[:7], self.data[7:]
        return part

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class DownloadTests(Home):
    def get(self, content=CONTENT, ranges=True, stop=None):
        asked, seen = [], []

        def fetch(url, start):
            asked.append(start)
            return Answer(content[start:] if ranges else content, 206 if ranges and start else 200)

        try:
            return speech.download(SMALL, seen.append, stop or threading.Event(), fetch)
        finally:
            self.asked, self.seen = asked, seen

    def test_a_download_that_broke_off_goes_on_where_it_ended(self):
        with self.assertRaises(OSError):
            self.get(CONTENT[:2000])
        self.assertIsNone(speech.find(SMALL))
        self.assertEqual(self.get().read_bytes(), CONTENT)
        self.assertEqual(self.asked, [2000])
        self.assertEqual(self.seen[0], 2000)
        self.assertEqual(self.seen[-1], len(CONTENT))

    def test_a_server_that_sends_all_of_it_again(self):
        with self.assertRaises(OSError):
            self.get(CONTENT[:2000])
        self.assertEqual(self.get(ranges=False).read_bytes(), CONTENT)

    def test_a_damaged_download_is_thrown_away(self):
        with self.assertRaises(ValueError):
            self.get(bytes(len(CONTENT)))
        self.assertEqual(list(speech.models_dir().iterdir()), [])
        self.assertEqual(self.get().read_bytes(), CONTENT)

    def test_no_room_on_the_disk(self):
        with mock.patch.object(speech.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            with self.assertRaises(OSError):
                self.get()
        self.assertEqual(self.asked, [])

    def test_a_finished_download_is_the_model_in_use(self):
        self.put(OTHER)
        downloads = speech.Downloads(lambda model, progress, stop: self.put(model))
        downloads.start(SMALL)
        downloads._thread.join(5)
        self.assertEqual((speech.chosen(), downloads.error), (SMALL, ""))

    def test_the_user_stops_a_download(self):
        began = threading.Event()

        def slow(model, progress, stop):
            began.set()
            stop.wait(5)
            raise speech.Stopped

        downloads = speech.Downloads(slow)
        downloads.start(SMALL)
        began.wait(5)
        downloads.start(OTHER)  # only one at a time
        self.assertIs(downloads.model, SMALL)
        downloads.stop()
        downloads._thread.join(5)
        self.assertEqual((downloads.running, downloads.error), (False, ""))

    def test_a_failed_download_says_what_to_do(self):
        def fail(*_):
            raise OSError("no connection")

        downloads = speech.Downloads(fail)
        downloads.start(SMALL)
        downloads._thread.join(5)
        self.assertIn("internet", downloads.error)


class SettingsTests(Home):
    def test_words_are_kept_once_and_in_order(self):
        speech.save_words([" KPro ", "", "Ali", "KPro", "x" * 501, "a\x00b"])
        self.assertEqual(speech.words(), ["KPro", "Ali"])
        self.put(SMALL)
        self.assertEqual(speech.load_settings().vocabulary, ("KPro", "Ali"))

    def test_the_key_is_never_in_the_file(self):
        mine = speech.Polishing("https://ai.example", "fast", "sk-very-secret")
        speech.save_polishing(mine)
        self.assertEqual(speech.polishing(), mine)
        self.assertNotIn("sk-very-secret", config.config_path().read_text("utf-8"))

    def test_a_key_from_another_computer_counts_as_no_key(self):
        for locked in ("", None, "not base64!", secret.lock("x")[:-8] + "AAAAAAA="):
            self.assertEqual(secret.unlock(locked), "")


class MinutesTests(Home):
    def store(self, **settings):
        path = speech.minutes_store()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"settings": settings}), "utf-8")

    def test_settings_of_minutes_come_along_once(self):
        config.save(config.Config("PC"))
        self.store(
            selected_model="some/other/other.gguf", custom_words=["KPro"],
            post_process_provider_id="custom",
            post_process_providers=[{"id": "custom", "base_url": "https://ai.example"}],
            post_process_models={"custom": "fast"}, post_process_api_keys={"custom": "sk-1"},
        )
        self.put(SMALL), self.put(OTHER)
        self.assertTrue(speech.take_over_from_minutes())
        self.assertEqual(speech.chosen(), OTHER)
        self.assertEqual(speech.words(), ["KPro"])
        self.assertEqual(speech.polishing(), speech.Polishing("https://ai.example", "fast", "sk-1"))
        speech.save_words(["Mine"])
        self.assertFalse(speech.take_over_from_minutes())
        self.assertEqual(speech.words(), ["Mine"])

    def test_a_new_user_still_gets_the_setup(self):
        self.store(custom_words=["KPro"])
        self.assertFalse(speech.take_over_from_minutes())
        self.assertIsNone(config.load())

    def test_unreadable_settings_change_nothing(self):
        config.save(config.Config("PC"))
        self.assertFalse(speech.take_over_from_minutes())
        speech.minutes_store().parent.mkdir(parents=True)
        speech.minutes_store().write_text("{broken", "utf-8")
        self.assertFalse(speech.take_over_from_minutes())


if __name__ == "__main__":
    unittest.main()
