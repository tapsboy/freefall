"""Local, coach-only voice. Swift owns both devices. Audio inference stays on CPU."""

import asyncio
import base64
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from freefall.agent import FreefallAgent
from freefall.protocol import FreefallError, FreefallRPCError

# Silero v6 operates on 32 ms windows at 16 kHz.
WINDOW = 512
PREFETCH = 7  # 224 ms
END_SILENCE = 14
MAX_WINDOWS = 625  # 20 seconds


class Silero:
    """Carry the bundled faster-whisper Silero network state across chunks."""

    def __init__(self):
        from faster_whisper.vad import get_vad_model

        self.session = get_vad_model().session
        self.reset()

    def reset(self):
        """Forget speech from the previous device without reloading weights."""
        self.h = np.zeros((1, 1, 128), dtype=np.float32)
        self.c = np.zeros_like(self.h)
        self.context = np.zeros(64, dtype=np.float32)

    def __call__(self, frame: np.ndarray) -> bool:
        samples = np.concatenate((self.context, frame))[None, :]
        output, self.h, self.c = self.session.run(
            None, {"input": samples, "h": self.h, "c": self.c}
        )
        self.context = frame[-64:].copy()
        return output.item() >= 0.5


class Speech:
    def __init__(self, directory: Path):
        import onnxruntime as ort
        from faster_whisper import WhisperModel
        from kokoro_onnx import Kokoro

        self.whisper = WhisperModel(str(directory / "whisper"), device="cpu",
                                    compute_type="int8", local_files_only=True)
        session = ort.InferenceSession(str(directory / "kokoro-v1.0.onnx"),
                                       providers=["CPUExecutionProvider"])
        self.kokoro = Kokoro.from_session(session, str(directory / "voices-v1.0.bin"))

    def transcribe(self, samples: np.ndarray) -> str:
        segments, _ = self.whisper.transcribe(samples, language="en", beam_size=1)
        return " ".join(segment.text.strip() for segment in segments).strip()

    def synthesize(self, text: str) -> str:
        samples, rate = self.kokoro.create(text[:600], voice="af_heart")
        if rate != 24000 or samples.nbytes > 5_000_000:
            raise FreefallError("Unexpected Kokoro sample rate or reply too long.")
        return base64.b64encode(samples.astype("<f4").tobytes()).decode("ascii")


class VoiceLoop:
    def __init__(self, agent: FreefallAgent, speech: Speech, worker: ThreadPoolExecutor):
        self.agent = agent
        self.client = agent.client
        self.speech = speech
        self.worker = worker
        self.preroll = deque(maxlen=5)
        self.frames = []
        self.silence = 0
        self.context = None
        self.reply = None
        self.generation = 0

    async def cancel(self):
        tasks = [task for task in (self.reply, self.context) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.reply = self.context = None

    async def answer(self, samples, context, generation):
        loop = asyncio.get_running_loop()
        goal = await loop.run_in_executor(self.worker, self.speech.transcribe, samples)
        if not goal:
            return
        result = await self.agent.coach_prefetched(goal, await context)
        if result.status == "completed" and result.summary and generation == self.generation:
            pcm = await loop.run_in_executor(self.worker, self.speech.synthesize, result.summary)
            await self.client.call("voice.play", {"generation": generation, "pcm": pcm})

    async def feed(self, frame, voiced):
        if not self.frames:
            if not voiced:
                self.preroll.append(frame)
                return
            start = time.monotonic()
            self.generation = await self.client.call("voice.interrupt")
            print(f"VAD to interrupt acknowledgement: {(time.monotonic() - start)*1000:.1f} ms")
            await self.cancel()
            self.silence = 0

        self.frames.append(frame)
        self.silence = 0 if voiced else self.silence + 1
        if len(self.frames) >= PREFETCH and self.context is None and self.silence < 4:
            self.context = asyncio.create_task(self.agent.capture_context())
        if self.silence >= END_SILENCE or len(self.frames) >= MAX_WINDOWS:
            if self.context is not None:
                samples = np.concatenate([*self.preroll, *self.frames])
                self.reply = asyncio.create_task(self.answer(samples, self.context, self.generation))
            self.frames.clear()
            self.preroll.clear()

    async def listen(self, rate, vad):
        import soxr

        resampler = soxr.ResampleStream(rate, 16000, 1, quality="LQ")
        pending = np.empty(0, dtype=np.float32)
        while True:
            for task in (self.reply, self.context):
                if task and task.done():
                    task.result()
            encoded = await self.client.call("voice.read")
            if not encoded:
                await asyncio.sleep(0.01)
                continue
            chunk = np.frombuffer(base64.b64decode(encoded), dtype="<f4")
            pending = np.concatenate((pending, resampler.resample_chunk(chunk)))
            while len(pending) >= WINDOW:
                frame, pending = pending[:WINDOW], pending[WINDOW:]
                await self.feed(frame, await asyncio.to_thread(vad, frame))


async def listen_with_recovery(agent, speech, worker, vad, rate):
    """Reopen the native graph after a device stop, never after a safety stop."""
    client = agent.client
    delays = (0.25, 0.5, 1.0)
    attempts = 0
    while True:
        # Each device can have a different rate. Discard pending samples, VAD
        # history and old reply tasks before processing the replacement stream.
        session = VoiceLoop(agent, speech, worker)
        started = time.monotonic()
        try:
            await session.listen(rate, vad)
            return
        except FreefallRPCError as exc:
            # The original Phase 3 daemon also uses AUDIO for ownership errors.
            if exc.code != "AUDIO" or exc.message != "Audio device stopped.":
                raise
            if time.monotonic() - started >= 10:
                attempts = 0
        finally:
            await session.cancel()

        await client.call("voice.close")
        await client.clear_annotations()
        vad.reset()
        while True:
            if attempts == len(delays):
                raise FreefallError(
                    "Audio did not stabilize. Check Sound input and output in System Settings, "
                    "then retry freefall voice."
                )
            print(f"Audio device stopped. Reconnecting ({attempts + 1}/{len(delays)})...")
            await asyncio.sleep(delays[attempts])
            attempts += 1
            try:
                # Swift checks ownership, microphone permission and hard Stop.
                rate = await client.call("voice.open")
                break
            except FreefallRPCError as exc:
                if exc.code != "AUDIO" or exc.message != "No compatible microphone.":
                    raise
        print(f"Listening again at {rate:g} Hz. Please repeat your question.")


async def run_voice(agent: FreefallAgent, directory: Path, request_mic: bool):
    client = agent.client
    permission = await client.call("voice.permission")
    if permission == "undetermined" and request_mic:
        if await client.call("voice.request_permission", timeout=60):
            permission = "authorized"
    if permission != "authorized":
        raise FreefallError(f"Microphone {permission}. Use --request-mic or check System Settings.")
    health = await client.health()
    if not health.permissions.screen_recording or not health.permissions.accessibility:
        raise FreefallError("Check Screen Recording and Accessibility with freefall doctor.")
    if not health.event_tap_active:
        raise FreefallError("Enable Accessibility and restart the daemon for double-Esc Stop.")
    for name in ("whisper/model.bin", "kokoro-v1.0.onnx", "voices-v1.0.bin"):
        if not (directory / name).is_file():
            raise FreefallError(f"Missing {directory / name}. See README voice setup.")
    try:
        vad = Silero()
        speech = Speech(directory)
    except ImportError as exc:
        raise FreefallError("Install voice dependencies with uv run --extra voice freefall voice") from exc
    # Cancellation cannot preempt native inference. Serialize ASR/TTS separately
    # so a stale job cannot block the next VAD decision or overlap another job.
    worker = ThreadPoolExecutor(max_workers=1)
    opened = False
    try:
        rate = await client.call("voice.open")
        opened = True
        await agent.configure_capture()
        print("Listening for coaching questions. Double Esc or Ctrl+C to stop.")
        await listen_with_recovery(agent, speech, worker, vad, rate)
    finally:
        worker.shutdown(wait=False, cancel_futures=True)
        try:
            await client.call("voice.close")
        finally:
            if opened:
                await client.clear_annotations()
