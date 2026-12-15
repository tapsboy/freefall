"""Local speech comparison with synthetic audio. No microphone or screen access."""

import argparse
import base64
import re
import time
from pathlib import Path

import numpy as np
import soxr
from faster_whisper import WhisperModel

from freefall.voice import WINDOW, Silero, Speech

QUESTIONS = (
    "Where is the option to open a new note?",
    "How do I save it?",
    "Computer, please open Notes.",
    "Computer, please scroll down.",
    "Computer, please press enter.",
    "What is on my screen?",
    "Forget conversation.",
    "How do I switch to the next tab?",
    "Where is the File menu?",
    "Computer, please open Safari.",
)


def normalized(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def report(name, values):
    p50, p95 = np.percentile(values, [50, 95])
    print(f"{name} (n={len(values)})  p50 {p50:.1f} ms  p95 {p95:.1f} ms")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, default=Path.home() / ".cache/freefall/voice")
    parser.add_argument("--compare", type=Path, help="Second local CTranslate2 Whisper directory")
    parser.add_argument("--short-prefix", action="store_true", help="Compare without the word please")
    args = parser.parse_args()
    questions = [q.replace("Computer, please ", "Computer, ") if args.short_prefix else q for q in QUESTIONS]
    speech, vad = Speech(args.models), Silero()
    samples, synthesis, detection = [], [], []
    speech.synthesize("Warming up.")
    for question in questions:
        start = time.monotonic()
        pcm = base64.b64decode(speech.synthesize(question))
        synthesis.append(1000 * (time.monotonic() - start))
        audio = soxr.resample(np.frombuffer(pcm, dtype="<f4"), 24000, 16000)
        samples.append(audio)
        vad.reset()
        for i in range(0, len(audio) - WINDOW + 1, WINDOW):
            if vad(audio[i:i + WINDOW]):
                detection.append((i + WINDOW) / 16)
                break
    report("Kokoro", synthesis)
    if detection:
        report("Clip start to first Silero positive window end (audio time)", detection)
    for directory in [args.models / "whisper", args.compare]:
        if directory is None:
            continue
        if directory == args.compare:
            speech.whisper = WhisperModel(str(directory), device="cpu", compute_type="int8",
                                          local_files_only=True)
        speech.transcribe(samples[0])
        durations, correct, commands, false_triggers = [], 0, 0, 0
        for question, audio in zip(questions, samples):
            start = time.monotonic()
            transcript = speech.transcribe(audio)
            durations.append(1000 * (time.monotonic() - start))
            match = normalized(question) == normalized(transcript)
            correct += match
            if question.startswith("Computer"):
                commands += match
            elif normalized(transcript)[:1] == ["computer"]:
                false_triggers += 1
        report(directory.name, durations)
        print(f"Exact normalized matches {correct}/10, commands {commands}/4, false prefixes {false_triggers}/6")


if __name__ == "__main__":
    main()
