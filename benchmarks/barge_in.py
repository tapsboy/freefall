"""Compare playback decisions on synthetic impacts and speech without devices."""

from pathlib import Path

import numpy as np
from voice import QUESTIONS, report

from freefall.voice import PlaybackGate, PlaybackReference, Silero, Speech, WINDOW


def impact(seed):
    """Randomize ringing frequencies, decay, and onset within a frame."""
    rng = np.random.default_rng(seed)
    t = np.arange(4096) / 16000
    noise = rng.normal(0, 1, len(t))
    ringing = sum(np.sin(2 * np.pi * rng.uniform(120, 3000) * t) for _ in range(4))
    samples = .08 * (ringing + .4 * noise) * np.exp(-t / rng.uniform(.004, .028))
    return np.pad(samples, (rng.integers(0, WINDOW) + 3 * WINDOW, WINDOW)).astype("float32")


def detect(vad, samples):
    vad.reset()
    gate = PlaybackGate()
    previous = False
    baseline = None
    for i in range(0, len(samples) - WINDOW + 1, WINDOW):
        frame = samples[i:i + WINDOW]
        score = vad.score(frame)
        end_ms = (i + WINDOW) / 16
        if previous and score >= .5 and baseline is None:
            baseline = end_ms
        previous = score >= .5
        if gate.update(frame, score, i / 16000):
            return baseline, end_ms
    return baseline, None


if __name__ == "__main__":
    vad = Silero()
    for start in (0, 500):
        trials = [detect(vad, impact(i)) for i in range(start, start + 500)]
        print(f"Impact seeds {start}–{start + 499}, triggers per 500")
        for name, times in zip(("Two frames", "Playback gate"), zip(*trials)):
            print(name, sum(t is not None for t in times))

    speech = Speech(Path.home() / ".cache/freefall/voice")
    trials = []
    for phrase in (*QUESTIONS, "Stop", "Wait", "No"):
        audio = PlaybackReference(speech.synthesize(phrase), 0.).audio
        trials.append(detect(vad, audio))
        print(phrase, *trials[-1])
    for name, times in zip(("Two frames", "Playback gate"), zip(*trials)):
        detected = [t for t in times if t is not None]
        if detected:
            report(f"{name} clip start to detection, audio time", detected)
