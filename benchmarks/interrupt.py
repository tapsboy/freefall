"""Measure the voice path using synthetic questions and real device callback timing.

Only the packet size and timestamp of microphone input are used. No microphone
content is decoded, transcribed or saved. Output is digital silence.
"""

import asyncio
import base64
import time
from pathlib import Path

import numpy as np
import soxr
from voice import QUESTIONS, report

from freefall.client import FreefallClient
from freefall.voice import WINDOW, PlaybackGate, Silero, Speech, VoiceOptions, open_audio


async def measure(client, rate, clips, vad):
    timings = []
    silence = base64.b64encode(bytes(24000 * 4 * 2)).decode()
    for clip in clips:
        audio = soxr.resample(clip, 24000, rate)
        resampler = soxr.ResampleStream(rate, 16000, 1, quality="LQ")
        vad.reset()
        gate = PlaybackGate()
        pending = np.empty(0, dtype=np.float32)
        generation = await client.call("voice.interrupt")
        if not await client.call("voice.play", {"generation": generation, "pcm": silence}):
            raise RuntimeError("Playback interrupted before measurement. Check the audio route.")
        await client.call("voice.read")
        offset = 0
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and offset < len(audio):
            packet = await client.call("voice.read", {"timed": True})
            encoded = packet["pcm"]
            if not encoded:
                await asyncio.sleep(.01)
                continue
            count = (len(encoded) // 4 * 3 - encoded.count("=")) // 4
            if not offset:
                onset = time.monotonic() - packet["age"] - count / rate
            pending = np.concatenate((pending, resampler.resample_chunk(audio[offset:offset + count])))
            offset += count
            while len(pending) >= WINDOW:
                frame, pending = pending[:WINDOW], pending[WINDOW:]
                if gate.update(frame, await asyncio.to_thread(vad.score, frame), None):
                    result = await client.call("voice.interrupt", {"timed": True})
                    if result["playing"]:
                        timings.append((time.monotonic() - onset) * 1000)
                    break
            else:
                continue
            break
    print(f"Interruptions during playback {len(timings)}/{len(clips)}")
    if timings:
        report("Synthetic clip start to interrupt ACK", timings)


async def main():
    speech = Speech(Path.home() / ".cache/freefall/voice")
    clips = [np.frombuffer(base64.b64decode(speech.synthesize(q)), dtype="<f4") for q in QUESTIONS]
    vad = Silero()
    async with FreefallClient(auto_start=False) as client:
        if await client.call("voice.permission") != "authorized":
            raise SystemExit("Check microphone permission before benchmarking.")
        rate = await open_audio(client, VoiceOptions(metrics=True))
        try:
            print(f"Device rate {rate:g} Hz")
            await asyncio.sleep(.6)
            await client.call("voice.read")
            await measure(client, rate, clips, vad)
        finally:
            await client.call("voice.close")


if __name__ == "__main__":
    asyncio.run(main())
