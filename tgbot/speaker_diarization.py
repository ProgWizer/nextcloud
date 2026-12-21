"""Apply local Community-1 speaker turns to time-coded transcript segments."""
import json
import logging
import math
import os
from pathlib import Path
import subprocess
import sys


def labels_for_segments(segments, turns):
    names = {}
    results = []
    turns = sorted(turns, key=lambda turn: turn[0])
    index = 0
    for segment in segments:
        while index < len(turns) and turns[index][1] <= segment.start:
            index += 1
        overlap = {}
        for turn_index in range(index, len(turns)):
            start, end, speaker = turns[turn_index]
            if start >= segment.end:
                break
            seconds = max(0, min(end, segment.end) - max(start, segment.start))
            if seconds:
                overlap[speaker] = overlap.get(speaker, 0) + seconds
        if not overlap:
            results.append("Спикер не определён")
        else:
            ordered = sorted(overlap, key=overlap.get, reverse=True)
            for speaker in overlap:
                names.setdefault(speaker, len(names) + 1)
            if len(ordered) > 1 and overlap[ordered[1]] >= overlap[ordered[0]] / 3:
                results.append("Несколько спикеров")
            else:
                results.append(f"Спикер {names[ordered[0]]}")
    return results


def model_path():
    return Path(os.getenv("BITRIX_DIARIZATION_MODEL", "/opt/meetingbot-diarization"))


def model_available():
    model = model_path()
    return (model / "config.yaml").is_file() or all(
        (model / name).is_file() for name in ("segmentation.onnx", "embedding.onnx"))


def clustering_settings():
    """Zero is automatic; a known count must describe voices, not attendees."""
    count = int(os.getenv('DIARIZATION_SPEAKERS', '0'))
    threshold = float(os.getenv('DIARIZATION_THRESHOLD', '0.5'))
    if not 0 <= count <= 32 or not math.isfinite(threshold) or not 0 < threshold < 2:
        raise ValueError('Invalid diarization clustering settings')
    return count, threshold


def processing_budget(duration, maximum=7200):
    """Allow long recordings proportional time, with an explicit finite ceiling."""
    if not math.isfinite(duration) or duration <= 0 or maximum <= 0:
        raise ValueError('Invalid diarization time budget')
    return min(maximum, max(300, math.ceil(duration * 1.25 + 120)))


def cpu_threads():
    threads = int(os.getenv('DIARIZATION_CPU_THREADS', '2'))
    if not 1 <= threads <= 2:
        raise ValueError('DIARIZATION_CPU_THREADS must be 1 or 2')
    return threads


def run(wav, duration):
    model = model_path()
    if not model_available():
        raise RuntimeError("Local diarization model is unavailable")
    interpreter = os.getenv("BITRIX_DIARIZATION_PYTHON", sys.executable)
    result = subprocess.run(
        [interpreter, str(Path(__file__).resolve()), str(model.resolve()), str(wav)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
        env=os.environ | {"HF_HUB_OFFLINE": "1", "PYANNOTE_METRICS_ENABLED": "0"},
        timeout=processing_budget(duration)+30,
    )
    turns = json.loads(result.stdout)
    if not turns or any(not (math.isfinite(start) and math.isfinite(end)
                            and 0 <= start < end <= duration + 1 and str(speaker))
                        for start, end, speaker in turns):
        raise RuntimeError("Local diarization returned invalid speaker turns")
    count = len({speaker for _, _, speaker in turns})
    if count > 20:
        logging.warning('Diarization quality warning: detected_speakers=%d', count)
    return turns


def main(model, wav):
    from contextlib import redirect_stdout

    with redirect_stdout(sys.stderr):
        if (Path(model) / "segmentation.onnx").is_file():
            turns = onnx_turns(Path(model), wav)
        else:
            from pyannote.audio import Pipeline
            exclusive = Pipeline.from_pretrained(model)(wav).exclusive_speaker_diarization
            turns = [(turn.start, turn.end, speaker)
                     for turn, _, speaker in exclusive.itertracks(yield_label=True)]
    print(json.dumps(turns))


def onnx_turns(model, wav):
    import wave

    import numpy as np
    import sherpa_onnx as sherpa

    speakers, threshold = clustering_settings()
    threads = cpu_threads()
    config = sherpa.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(model / "segmentation.onnx")), num_threads=threads),
        embedding=sherpa.SpeakerEmbeddingExtractorConfig(
            model=str(model / "embedding.onnx"), num_threads=threads),
        clustering=sherpa.FastClusteringConfig(num_clusters=speakers or -1, threshold=threshold),
        min_duration_on=0.3, min_duration_off=0.5,
    )
    diarizer = sherpa.OfflineSpeakerDiarization(config)
    with wave.open(wav, "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, diarizer.sample_rate):
            raise ValueError("Expected mono PCM16 audio at the diarizer sample rate")
        samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").astype(np.float32)
    samples /= 32768
    return [(turn.start, turn.end, turn.speaker) for turn in diarizer.process(samples).sort_by_start_time()]


if __name__ == "__main__":
    main(*sys.argv[1:])
