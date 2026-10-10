import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec, patch

from faster_whisper import BatchedInferencePipeline, WhisperModel
from transcription import TranscriptionSettings, transcribe_file


class TranscriptionTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.segment = SimpleNamespace(start=12.5, end=15.25, text="Синтетическая тестовая фраза.")
        self.info = SimpleNamespace(duration=30.0, language_probability=1.0)

    def test_batched_backend_accepts_options_and_consumes_lazy_segments(self):
        model = create_autospec(WhisperModel, instance=True)
        pipeline = create_autospec(BatchedInferencePipeline, instance=True)
        pipeline.transcribe.return_value = (iter([self.segment]), self.info)
        with patch("transcription.BatchedInferencePipeline", return_value=pipeline), self.assertLogs(level="INFO") as logs:
            segments, info = transcribe_file(model, Path("synthetic.wav"))
        self.assertEqual(segments, [self.segment])
        self.assertIs(info, self.info)
        options = pipeline.transcribe.call_args.kwargs
        self.assertEqual(options["language"], "ru")
        self.assertTrue(options["vad_filter"])
        self.assertEqual(options["batch_size"], 4)
        self.assertEqual(options["beam_size"], 1)
        self.assertFalse(options["condition_on_previous_text"])
        self.assertFalse(options["without_timestamps"])
        self.assertEqual(segments[0].start, 12.5)
        self.assertNotIn(self.segment.text, " ".join(logs.output))
        model.transcribe.assert_not_called()

    def test_single_batch_preserves_explicit_quality_settings(self):
        os.environ.update(WHISPER_MODEL="large-v3", WHISPER_BEAM_SIZE="5", WHISPER_BATCH_SIZE="1")
        model = create_autospec(WhisperModel, instance=True)
        model.transcribe.return_value = (iter([self.segment]), self.info)
        with patch("transcription.BatchedInferencePipeline") as factory:
            segments, _ = transcribe_file(model, Path("synthetic.wav"))
        factory.assert_not_called()
        self.assertEqual(model.transcribe.call_args.kwargs["beam_size"], 5)
        self.assertEqual(TranscriptionSettings.from_env().model_name, "large-v3")
        self.assertEqual(segments, [self.segment])

    def test_invalid_batch_fails_before_starting_inference(self):
        os.environ["WHISPER_BATCH_SIZE"] = "0"
        model = Mock()
        with self.assertRaises(ValueError):
            transcribe_file(model, Path("synthetic.wav"))
        model.transcribe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
