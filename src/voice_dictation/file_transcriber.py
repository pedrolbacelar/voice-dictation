"""Transcribe a recorded audio file (a meeting, a voice note) into a text file.

The dictation app only records from the microphone. This command sends an
existing audio file through the same API and key:

    voice-dictation-file "C:/path/meeting.m4a"
    python -m voice_dictation.file_transcriber "C:/path/meeting.m4a" --vocabulary "SSW, CTRC"

Long audio is never sent whole: the transcription models repeat passages and
silently drop the end of long recordings. The audio is decoded with ffmpeg,
cut into parts of about CHUNK_SECONDS at the quietest instant near each
boundary (so no word is cut in half), and every part is transcribed on its
own. A part whose text is much shorter than its duration predicts, or that
repeats itself, is cut in half and transcribed again.
"""

from __future__ import annotations

import argparse
import io
import re
import statistics
import subprocess
import sys
import time
import wave
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import config
from .transcriber import transcribe

# Target length of each part: short parts keep the model from dropping or
# repeating passages; cutting at a pause keeps the words whole.
CHUNK_SECONDS = 120
# How far from the target boundary the cut may move to find a pause.
BOUNDARY_SEARCH_SECONDS = 15
# Audio up to this length goes in one part.
SINGLE_PART_MAX_SECONDS = 150
# Parts sent to the API at the same time.
PARALLEL_REQUESTS = 4
REQUEST_ATTEMPTS = 3

# A part is suspect when its characters per second fall outside this band
# around the median of the file, or when a sentence repeats.
SPARSE_TEXT_RATIO = 0.4
DENSE_TEXT_RATIO = 1.8
# Below this loudness (RMS of int16 samples) a part is silence, and little text is expected.
SILENT_PART_RMS = 60.0
REPEATED_SENTENCE_MIN_CHARS = 30
REPEATED_SENTENCE_COUNT = 3

_ENERGY_FRAME_SECONDS = 0.1


@dataclass
class Part:
    start_s: float
    end_s: float
    text: str = ""
    suspect: str = ""  # empty when the part looks right; otherwise the reason

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s


def decode_audio(path: Path) -> np.ndarray:
    """Decode any audio file ffmpeg reads into 16 kHz mono int16 samples."""
    command = [
        "ffmpeg", "-v", "error", "-i", str(path),
        "-f", "s16le", "-ac", str(config.CHANNELS), "-ar", str(config.SAMPLE_RATE), "-",
    ]
    try:
        result = subprocess.run(command, capture_output=True, check=True)
    except FileNotFoundError:
        raise SystemExit("ffmpeg not found on PATH; install it (winget install Gyan.FFmpeg).")
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"ffmpeg could not read {path}: {error.stderr.decode(errors='replace').strip()}")
    return np.frombuffer(result.stdout, dtype=np.int16)


def _frame_energy(samples: np.ndarray) -> np.ndarray:
    """RMS loudness of each 100 ms frame."""
    frame = int(config.SAMPLE_RATE * _ENERGY_FRAME_SECONDS)
    usable = len(samples) - len(samples) % frame
    if usable == 0:
        return np.zeros(0)
    frames = samples[:usable].astype(np.float32).reshape(-1, frame)
    return np.sqrt((frames ** 2).mean(axis=1))


def find_cut_points(samples: np.ndarray, chunk_seconds: float) -> list[int]:
    """Sample indexes where the audio is cut: the quietest instant near each boundary."""
    total_seconds = len(samples) / config.SAMPLE_RATE
    if total_seconds <= max(chunk_seconds * 1.25, SINGLE_PART_MAX_SECONDS):
        return []
    return _cut_points(samples, chunk_seconds)


def _cut_points(samples: np.ndarray, chunk_seconds: float) -> list[int]:
    total_seconds = len(samples) / config.SAMPLE_RATE
    energy = _frame_energy(samples)
    # Smooth over 3 frames so a single quiet frame inside a word does not win.
    smoothed = np.convolve(energy, np.ones(3) / 3, mode="same")
    frames_per_second = 1 / _ENERGY_FRAME_SECONDS
    search = min(BOUNDARY_SEARCH_SECONDS, chunk_seconds / 4)

    cuts: list[int] = []
    boundary = chunk_seconds
    # The last part may run up to 1.5 parts long instead of leaving a short tail.
    while total_seconds - boundary > chunk_seconds / 2:
        low = max(int((boundary - search) * frames_per_second), 0)
        high = min(int((boundary + search) * frames_per_second), len(smoothed))
        if high <= low:
            break
        quietest = low + int(np.argmin(smoothed[low:high]))
        cut_seconds = (quietest + 0.5) * _ENERGY_FRAME_SECONDS
        cuts.append(int(cut_seconds * config.SAMPLE_RATE))
        boundary = cut_seconds + chunk_seconds
    return cuts


def _to_wav(samples: np.ndarray) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(config.CHANNELS)
        wav.setsampwidth(2)
        wav.setframerate(config.SAMPLE_RATE)
        wav.writeframes(samples.tobytes())
    return buffer.getvalue()


def _transcribe_samples(samples: np.ndarray, language: str, model: str, prompt: str | None) -> str:
    wav_bytes = _to_wav(samples)
    for attempt in range(1, REQUEST_ATTEMPTS + 1):
        try:
            return transcribe(wav_bytes, language, model, prompt=prompt).text.strip()
        except Exception as error:  # network or API error: retry, then give up loudly
            if attempt == REQUEST_ATTEMPTS:
                raise
            print(f"  retry {attempt}/{REQUEST_ATTEMPTS - 1} after error: {error}", file=sys.stderr)
            time.sleep(2 * attempt)
    raise AssertionError("unreachable")


def _repeated_sentence(text: str) -> str:
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text)]
    counts = Counter(s for s in sentences if len(s) >= REPEATED_SENTENCE_MIN_CHARS)
    for sentence, count in counts.items():
        if count >= REPEATED_SENTENCE_COUNT:
            return sentence
    return ""


def _suspicion(part: Part, samples: np.ndarray, median_density: float, prompt: str | None = None) -> str:
    """Why a part looks wrong, or an empty string."""
    # The model sometimes answers with the vocabulary hint instead of the speech.
    if prompt and prompt[:40] in part.text:
        return "the model returned the vocabulary hint instead of the speech"
    repeated = _repeated_sentence(part.text)
    if repeated:
        return f"repeats a sentence: {repeated[:60]!r}"
    if median_density <= 0 or part.duration_s <= 0:
        return ""
    density = len(part.text) / part.duration_s
    if density > median_density * DENSE_TEXT_RATIO:
        return f"too much text ({density:.1f} chars/s, median {median_density:.1f})"
    if density < median_density * SPARSE_TEXT_RATIO:
        loudness = float(np.sqrt((samples.astype(np.float32) ** 2).mean())) if len(samples) else 0.0
        if loudness >= SILENT_PART_RMS:
            return f"too little text ({density:.1f} chars/s, median {median_density:.1f})"
    return ""


def transcribe_file(
    path: Path,
    language: str,
    model: str,
    prompt: str | None = None,
    chunk_seconds: float = CHUNK_SECONDS,
) -> list[Part]:
    samples = decode_audio(path)
    rate = config.SAMPLE_RATE
    edges = [0, *find_cut_points(samples, chunk_seconds), len(samples)]
    parts = [Part(start_s=a / rate, end_s=b / rate) for a, b in zip(edges, edges[1:])]
    print(f"{path.name}: {format_time(len(samples) / rate)} of audio in {len(parts)} part(s), model {model}")

    def slice_of(part: Part) -> np.ndarray:
        return samples[int(part.start_s * rate): int(part.end_s * rate)]

    done = 0

    def run(part: Part) -> None:
        nonlocal done
        part.text = _transcribe_samples(slice_of(part), language, model, prompt)
        done += 1
        print(f"  {done}/{len(parts)} parts", end="\r", flush=True)

    with ThreadPoolExecutor(max_workers=PARALLEL_REQUESTS) as pool:
        list(pool.map(run, parts))
    print()

    densities = [len(p.text) / p.duration_s for p in parts if p.duration_s > 0 and p.text]
    median_density = statistics.median(densities) if densities else 0.0

    checked: list[Part] = []
    for part in parts:
        reason = _suspicion(part, slice_of(part), median_density, prompt)
        if not reason:
            checked.append(part)
            continue
        # Second chance: cut the part in half at a pause and transcribe each half.
        print(f"  part at {format_time(part.start_s)} {reason}; transcribing it again in halves")
        part_samples = slice_of(part)
        cuts = _cut_points(part_samples, part.duration_s / 2)[:1] or [len(part_samples) // 2]
        inner = [0, cuts[0], len(part_samples)]
        for a, b in zip(inner, inner[1:]):
            half = Part(start_s=part.start_s + a / rate, end_s=part.start_s + b / rate)
            half.text = _transcribe_samples(part_samples[a:b], language, model, prompt)
            half.suspect = _suspicion(half, part_samples[a:b], median_density, prompt)
            checked.append(half)
    return checked


def format_time(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 3600:02d}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def render(parts: list[Part], source: Path, model: str, language: str) -> str:
    total = parts[-1].end_s if parts else 0.0
    lines = [
        f"# Transcript: {source.stem}",
        "",
        f"- **Source:** {source.name}",
        f"- **Duration:** {format_time(total)}",
        f"- **Model:** {model} ({language}), {len(parts)} part(s)",
        "",
    ]
    for part in parts:
        mark = f" (check: {part.suspect})" if part.suspect else ""
        lines += [f"**[{format_time(part.start_s)}]**{mark}", "", part.text, ""]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Transcribe an audio file into a text file; long audio is cut into parts at pauses."
    )
    parser.add_argument("audio", type=Path, help="audio file (anything ffmpeg reads: m4a, ogg, mp3, wav)")
    parser.add_argument("--out", type=Path, help="output file (default: <audio>.transcript.md beside the audio)")
    parser.add_argument("--model", default=config.MODELS[0], choices=config.MODELS)
    parser.add_argument("--language", default=config.LANGUAGES[0])
    parser.add_argument(
        "--vocabulary",
        help="names and terms the audio uses, comma separated; improves the spelling of proper nouns",
    )
    parser.add_argument("--chunk-seconds", type=float, default=CHUNK_SECONDS)
    args = parser.parse_args()

    if not args.audio.is_file():
        raise SystemExit(f"audio file not found: {args.audio}")
    if not config.OPENAI_API_KEY:
        raise SystemExit("OPENAI_API_KEY is missing from the .env of the voice-dictation repo.")

    started = time.perf_counter()
    parts = transcribe_file(args.audio, args.language, args.model, args.vocabulary, args.chunk_seconds)
    out = args.out or args.audio.with_suffix(".transcript.md")
    out.write_text(render(parts, args.audio, args.model, args.language), encoding="utf-8")

    suspects = [p for p in parts if p.suspect]
    characters = sum(len(p.text) for p in parts)
    print(f"{characters} characters in {time.perf_counter() - started:.0f} s -> {out}")
    if suspects:
        print(f"{len(suspects)} part(s) to check by ear:")
        for part in suspects:
            print(f"  {format_time(part.start_s)}: {part.suspect}")


if __name__ == "__main__":
    main()
