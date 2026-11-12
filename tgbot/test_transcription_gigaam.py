import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bot
from asr_models import check_models
from transcription import TranscriptionSettings, load_transcription_model, transcribe_file


class TranscriptionTests(unittest.TestCase):
    def setUp(self):
        ffmpeg = shutil.which('ffmpeg')
        path = str(Path(ffmpeg).parent) if ffmpeg else os.defpath
        self.env = patch.dict(os.environ, {'PATH': path}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "synthetic.wav"
        with wave.open(str(self.source), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b"\0\0" * 16000)
        self.segment = SimpleNamespace(start=0.1, end=0.8, text=" Синтетическая фраза. ")
        self.model = Mock()
        self.model.recognize.return_value = iter([self.segment])

    def test_supported_media_is_converted_and_timestamps_preserved(self):
        for extension, codec in [(".wav", "pcm_s16le"), (".ogg", "libopus"),
                                  (".mp3", "libmp3lame"), (".mp4", "aac")]:
            with self.subTest(extension=extension):
                source = self.root / ("synthetic" + extension)
                if extension != ".wav":
                    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                                    "-i", str(self.source), "-c:a", codec, str(source)], check=True)
                self.model.recognize.return_value = iter([self.segment])
                with self.assertLogs(level="INFO") as logs:
                    segments, info = transcribe_file(self.model, source)
                self.assertAlmostEqual(info.duration, 1.0, delta=0.1)
                self.assertIsNone(info.language_probability)
                self.assertEqual((segments[0].start, segments[0].end), (0.1, 0.8))
                self.assertEqual(segments[0].text, self.segment.text.strip())
                self.assertNotIn(self.segment.text.strip(), " ".join(logs.output))
                self.assertFalse(Path(self.model.recognize.call_args.args[0]).exists())

    def test_invalid_media_fails_without_inference_or_private_error_output(self):
        self.source.write_bytes(b"not-a-recording")
        with self.assertRaisesRegex(RuntimeError, "^Audio conversion failed$"):
            transcribe_file(self.model, self.source)
        self.model.recognize.assert_not_called()

    def test_inference_error_removes_decoded_audio(self):
        def fail(path):
            self.decoded = Path(path)
            raise RuntimeError("synthetic failure")
        self.model.recognize.side_effect = fail
        with self.assertRaises(RuntimeError):
            transcribe_file(self.model, self.source)
        self.assertFalse(self.decoded.exists())

    def test_silence_returns_no_segments(self):
        self.model.recognize.return_value = iter([])
        segments, info = transcribe_file(self.model, self.source)
        self.assertEqual(segments, [])
        self.assertEqual(info.duration, 1.0)

    def test_invalid_or_unordered_timestamps_are_rejected(self):
        for start, end in [(-1, 0.5), (0.8, 0.1), (float("nan"), 0.8), (0, 2)]:
            with self.subTest(start=start, end=end):
                self.model.recognize.return_value = iter([SimpleNamespace(start=start, end=end, text="тест")])
                with self.assertRaisesRegex(RuntimeError, "invalid timestamps"):
                    transcribe_file(self.model, self.source)
        self.model.recognize.return_value = iter([self.segment, SimpleNamespace(start=0, end=0.4, text="тест")])
        with self.assertRaises(RuntimeError):
            transcribe_file(self.model, self.source)

    def test_invalid_resource_settings_fail_before_inference(self):
        for name, value in [("ASR_CPU_THREADS", "0"), ("ASR_MAX_SPEECH_SECONDS", "26"),
                            ("ASR_MODEL", "whisper"), ("ASR_MODEL", "nemo-parakeet-tdt-0.6b-v3"),
                            ("ASR_VAD_MIN_SILENCE_MS", "-1")]:
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                with self.assertRaises(ValueError):
                    transcribe_file(self.model, self.source)
        self.model.recognize.assert_not_called()

    def test_loader_uses_offline_cpu_int8_and_bounded_speech_chunks(self):
        os.environ['ASR_MODEL_DIR'] = str(self.root)
        with patch('transcription.check_models'), patch('transcription.onnx_asr.loader.Manager') as factory:
            manager = factory.return_value
            recognizer = load_transcription_model(TranscriptionSettings.from_env())
        self.assertIsNotNone(recognizer)
        manager.create_asr.assert_called_once_with('gigaam-v3-e2e-rnnt', self.root/'gigaam',
                                                   quantization='int8', offline=True)
        manager.create_vad.assert_called_once_with('silero', self.root/'vad', offline=True)
        options = factory.call_args.kwargs
        self.assertEqual(options['providers'], ['CPUExecutionProvider'])
        self.assertEqual(options['sess_options'].intra_op_num_threads, 1)
        vad_options = manager.create_asr.return_value.with_vad.call_args.kwargs
        self.assertEqual(vad_options['max_speech_duration_s'], 25)
        self.assertEqual(vad_options['batch_size'], 1)

    def test_model_checks_reject_missing_or_modified_weights(self):
        expected = hashlib.sha256(b'abc').hexdigest()
        with patch('asr_models.MODEL_FILES', {'test.onnx': (3, expected)}):
            with self.assertRaises(RuntimeError):
                check_models(self.root)
            (self.root/'test.onnx').write_bytes(b'abc')
            check_models(self.root, verify_hashes=True)
            (self.root/'test.onnx').write_bytes(b'bad')
            with self.assertRaisesRegex(RuntimeError, 'checksum'):
                check_models(self.root, verify_hashes=True)

    def test_transcript_omits_internal_model_metadata(self):
        output = self.root/'transcript.md'
        bot.write_transcript('synthetic.wav', [self.segment], None, output)
        text = output.read_text(encoding='utf-8')
        self.assertNotIn('GigaAM', text)
        self.assertNotIn('Модель:', text)
        self.assertIn('00:00:00.100–00:00:00.800', text)
        self.assertNotIn('Уверенность определения языка', text)
        self.assertNotIn('принудительно', text)


if __name__ == '__main__':
    unittest.main()
