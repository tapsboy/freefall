"""Local voice coaching and explicitly approved control. Swift owns both devices. Audio inference stays on CPU."""

import asyncio
import base64
import re
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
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
        return self.score(frame) >= .5

    def score(self, frame: np.ndarray) -> float:
        samples = np.concatenate((self.context, frame))[None, :]
        output, self.h, self.c = self.session.run(
            None, {"input": samples, "h": self.h, "c": self.c}
        )
        self.context = frame[-64:].copy()
        return output.item()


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


@dataclass(frozen=True)
class VoiceOptions:
    control: bool = False
    echo_cancel: bool = False
    metrics: bool = False
    show_transcript: bool = False


# Never infer permission from a near match. An incomplete wake phrase or a
# bare imperative can request a retry, but only both words can propose a task.
_COMMAND = re.compile(r"\bcomputer[\s,.:!?–—-]+please[\s,.:!?–—-]+(\w.*)", re.I)
_PARTIAL = re.compile(
    r"(?:(?:computers?|(?:\w+[\s,.:!?–—-]+)?please)[\s,.:!?–—-]+)?"
    r"(?:open|launch|scroll|press|type|click)\b|^computers?\b[\s,.:!?–—-]*(?:please\b|$)",
    re.I,
)


def voice_route(text: str, control: bool) -> tuple[str, str]:
    text = text.strip()
    if text.lower().rstrip(".!?") == "forget conversation":
        return "reset", ""
    if control:
        if re.search(r"\bfree\s?fall\b", text, re.I) and re.match(
            r"(how|where|what|which)\b.*\b(approve|approval|confirm|confirmation)\b", text, re.I
        ):
            return "help", ""
        match = _COMMAND.fullmatch(text)
        if match:
            task = match.group(1).strip()
            if re.fullmatch(r"(open|launch|scroll|press) .+[.!?]", task, re.I):
                task = task[:-1]
            return "control", task
        # Reading "You [control] Computer, please ..." from the terminal
        # must neither propose the embedded task nor send it to the coach.
        if _PARTIAL.match(text) or _COMMAND.search(text):
            return "repeat", ""
    return "coach", text


async def report_control_state(client):
    """Report the daemon's actual gate independently of the CLI opt-in."""
    previous = None

    def report(state):
        nonlocal previous
        if state == previous:
            return
        previous = state
        if state == "ready":
            print("Control ready. Say ‘Computer, please’ followed by a task. Review the HUD.", flush=True)
        elif state == "yielded":
            print(
                "Control paused (mouse takeover). Coaching still works. When ready, run "
                "uv run freefall safety resume in another terminal, then repeat your command.",
                flush=True,
            )
        elif state == "stopped":
            print("Control stopped. Resume manually before restarting voice.", flush=True)

    def on_event(event):
        if event.event == "safety.state_changed":
            report(event.data.get("state"))

    client.on_event(on_event)
    status = await client.safety_status()
    if previous is None:
        report(status.state)


def display_text(text: str) -> str:
    # Strip terminal control characters from untrusted model output.
    return "".join(c if c.isprintable() else " " for c in text)


class Metrics:
    """Bounded timing samples only. No recordings, prompts or model text."""

    def __init__(self):
        self.values = {}

    def record(self, name, seconds):
        if seconds < 0:
            return
        samples = self.values.setdefault(name, deque(maxlen=100))
        samples.append(seconds * 1000)
        p50, p95 = np.percentile(samples, [50, 95])
        print(f"{name} {samples[-1]:.1f} ms  p50 {p50:.1f}  p95 {p95:.1f}  n={len(samples)}")


class PlaybackGate:
    """Avoid treating Silero's lingering response to a fading impact as speech."""

    def __init__(self):
        self.count = 0
        self.power = 0.
        self.started = None

    def update(self, frame, score, captured):
        power = float(frame @ frame)
        if score < .5 or power <= 0:
            self.count = 0
            self.started = None
        else:
            # A drop of more than 6 dB in 32 ms restarts confirmation.
            # Relative power keeps this independent of microphone gain.
            if not self.count:
                self.started = captured
            if power < .25 * self.power:
                self.count = 0
            self.count += 1
        self.power = power
        return self.count >= 3 or (self.count >= 2 and score >= .75)


class PlaybackReference:
    """Remove strongly correlated copies of recent playback before Silero.

    Native voice processing handles room acoustics on compatible devices.
    Fit a few delayed copies per frame to account for early reflections.
    """

    def __init__(self, pcm: str, started: float, *, suppress=True):
        samples = np.frombuffer(base64.b64decode(pcm), dtype="<f4")
        self.duration = len(samples) / 24000
        self.audio = None
        if suppress:
            import soxr
            self.audio = soxr.resample(samples, 24000, 16000)
        self.started = started
        self.finished = None

    def expired(self, batch, now):
        elapsed = batch.get("playbackSeconds")
        if elapsed is not None:
            self.started = now - elapsed
        if batch.get("playing") is False and self.finished is None:
            self.finished = now
        # Keep a short room tail after natural completion. Older daemons
        # lack playback telemetry, so bound their reference by PCM duration.
        if self.finished is not None:
            return now - self.finished > .15
        return now - self.started > self.duration + 1

    def filter(self, frame, now):
        if self.audio is None:
            return frame
        # Search a bounded range for output delay, hardware buffering and echo.
        position = int((now - self.started) * 16000)
        window = self.audio[max(0, position - 16000):max(0, position + 1600)]
        energy = frame @ frame
        if len(window) < WINDOW or energy < 1e-7:
            return frame
        sums = np.cumsum(np.r_[0., window * window], dtype=np.float64)
        power = sums[WINDOW:] - sums[:-WINDOW]
        residual = frame
        paths = []
        # Sparse matching pursuit. Only accept the fit if the combined
        # paths explain most of the signal. Never modify the input in place.
        for _ in range(6):
            dots = np.correlate(window, residual, mode="valid")
            scores = dots ** 2 / (power + 1e-12)
            index = int(scores.argmax())
            if scores[index] < .08 * (residual @ residual) or power[index] < 1e-7:
                break
            paths.append(window[index:index + WINDOW])
            # Refit earlier gains as each reflection is added. Voiced
            # phonemes can be strongly correlated with their own echoes.
            basis = np.column_stack(paths)
            gains = np.linalg.lstsq(basis, frame, rcond=1e-5)[0]
            residual = frame - basis @ gains
            if residual @ residual < .10 * energy:
                return np.zeros_like(frame)
        return residual if residual @ residual < .45 * energy else frame



class VoiceLoop:
    def __init__(
        self, agent: FreefallAgent, speech: Speech, worker: ThreadPoolExecutor,
        options: VoiceOptions = VoiceOptions(),
    ):
        self.agent = agent
        self.client = agent.client
        self.speech = speech
        self.worker = worker
        self.options = options
        self.conversation = deque(maxlen=4)
        self.reference = None
        self.gate = PlaybackGate()
        self.metrics = Metrics()
        self.controlling = False
        self.awaiting_approval = False
        # Retain 320 ms before Silero fires to avoid clipping a quiet first word.
        self.preroll = deque(maxlen=10)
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
            # Cancellation alone cannot revoke a request already executing in Swift.
            try:
                if self.controlling:
                    await self.client.stop(reason="voice_command_interrupted")
            finally:
                await asyncio.gather(*tasks, return_exceptions=True)
        self.reply = self.context = None

    async def confirm(self, text, generation):
        if generation != self.generation or not text.isprintable() or len(text) > 320:
            return False
        print(
            "[approval] Check the top center of your main display. If the task is correct, "
            "hold left Shift, add right Shift, then release both Shift keys within 12 seconds. Speech cancels.",
            flush=True,
        )
        self.awaiting_approval = True
        try:
            accepted = await self.client.call(
                "voice.confirm", {"generation": generation, "text": text, "details": True}, timeout=14
            )
        except TimeoutError:
            accepted = False
        finally:
            self.awaiting_approval = False
        approved = (accepted is True or accepted == "approved") and generation == self.generation
        reason = "Cancelled or expired."
        if isinstance(accepted, str) and accepted != "approved":
            reason = display_text(accepted)
        print("[approval] Approved." if approved else f"[approval] {reason}", flush=True)
        return approved

    async def command(self, goal, generation):
        if (await self.client.safety_status()).state != "ready":
            return "Control is paused. Run freefall safety resume in a terminal, then repeat your command."
        if not await self.confirm(f"Run task: {goal}", generation):
            return "Task cancelled."

        async def approve_risk(action, decision):
            detail = f"type {action.text!r}" if action.kind == "type" else action.summary()
            reasons = " ".join(decision.reasons)
            return await self.confirm(f"Allow {detail}? {reasons}", generation)

        # Never put conversational history or an onset screenshot in the action plan.
        runner = FreefallAgent(
            self.client, self.agent.brain,
            replace(self.agent.config, auto_approve=False, trace_dir=None),
            on_confirm=approve_risk,
        )
        self.controlling = True
        exec_start = time.monotonic()
        try:
            result = await runner.run_voice_command(goal)
        finally:
            self.controlling = False
            if self.options.metrics:
                self.metrics.record("Command exec", time.monotonic() - exec_start)
        if result.status == "completed":
            return result.summary
        return "Task cancelled." if result.status == "declined" else "Task stopped."

    async def answer(self, samples, context, generation):
        loop = asyncio.get_running_loop()
        start = time.monotonic()
        goal = await loop.run_in_executor(self.worker, self.speech.transcribe, samples)
        if self.options.metrics:
            self.metrics.record("Whisper", time.monotonic() - start)
        if generation != self.generation:
            return
        if not goal:
            if self.options.show_transcript:
                print("Whisper returned no text.", flush=True)
            return

        route, task = voice_route(goal, self.options.control)
        if self.options.show_transcript:
            print(f"You [{route}] {display_text(goal)}", flush=True)
        if route == "reset":
            self.conversation.clear()
            answer = "Conversation cleared."
        elif route == "help":
            answer = (
                "There is no approval button. Repeat your command, then check the prompt at the "
                "top center of your main display. If correct, press and release both Shift keys together."
            )
        elif route == "repeat":
            answer = "Please repeat just the command, starting with Computer, please. Then wait silently for the prompt."
        elif route == "control":
            await context  # settle any outstanding AX request before fresh action grounding
            answer = await self.command(task, generation)
        else:
            prefetched = await context
            coach_start = time.monotonic()
            result = await self.agent.coach_prefetched(goal, prefetched, tuple(self.conversation))
            if self.options.metrics:
                self.metrics.record("Coach VLM", time.monotonic() - coach_start)
            if result.status != "completed":
                return
            answer = result.summary
        if not answer or generation != self.generation:
            return
        tts_start = time.monotonic()
        pcm = await loop.run_in_executor(self.worker, self.speech.synthesize, answer)
        if self.options.metrics:
            self.metrics.record("Kokoro", time.monotonic() - tts_start)
        accepted = await self.client.call("voice.play", {"generation": generation, "pcm": pcm})
        if accepted and generation == self.generation:
            self.reference = PlaybackReference(pcm, time.monotonic(), suppress=self.options.echo_cancel)
            self.gate = PlaybackGate()
        if self.options.show_transcript and accepted:
            print(f"Freefall {display_text(answer[:600])}", flush=True)
        if accepted and route == "coach" and generation == self.generation:
            self.conversation.append((goal[:300], answer[:300]))
        if self.options.metrics and accepted and route != "control":
            self.metrics.record("Endpoint to playback queued", time.monotonic() - start)

    async def feed(self, frame, score, captured=None):
        voiced = score >= .5
        if not self.frames:
            # Never defer revocation of pending or executing commands.
            confirming = self.reference is not None and not (self.controlling or self.awaiting_approval)
            if confirming:
                voiced = self.gate.update(frame, score, captured)
            if not voiced:
                self.preroll.append(frame)
                return
            if confirming:
                captured = self.gate.started
            self.reference = None
            if self.awaiting_approval:
                print("[approval] Speech detected. Pending approval cancelled.", flush=True)
            if self.controlling:
                await self.cancel()
                return
            # Cancel pending approval before yielding to the interrupt RPC. A
            # simultaneous approval must not start a command after speech onset.
            if self.reply is not None and not self.reply.done():
                self.reply.cancel()
            start = time.monotonic()
            if self.options.metrics:
                status = await self.client.call("voice.interrupt", {"timed": True})
                self.generation = status["generation"]
                now = time.monotonic()
                self.metrics.record("Interrupt RPC", now - start)
                if status["playing"] and captured is not None:
                    self.metrics.record("First voiced frame to interrupt ACK", now - captured)
            else:
                self.generation = await self.client.call("voice.interrupt")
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
            end = None
            if self.options.metrics or self.options.echo_cancel or self.reference is not None:
                batch = await self.client.call("voice.read", {"timed": True})
                # Pre-timing daemons can still serve basic headphone coaching.
                if isinstance(batch, str):
                    batch = {"pcm": batch, "age": None}
                encoded = batch["pcm"]
                if self.reference is not None and (
                    batch.get("generation", self.generation) != self.generation
                    or self.reference.expired(batch, time.monotonic())
                ):
                    self.reference = None
                if batch["age"] is not None:
                    end = time.monotonic() - batch["age"]
            else:
                encoded = await self.client.call("voice.read")
            if not encoded:
                await asyncio.sleep(0.01)
                continue
            chunk = np.frombuffer(base64.b64decode(encoded), dtype="<f4")
            pending = np.concatenate((pending, resampler.resample_chunk(chunk)))
            while len(pending) >= WINDOW:
                frame, pending = pending[:WINDOW], pending[WINDOW:]
                captured = None
                if end is not None:
                    captured = end - (len(pending) + WINDOW + resampler.delay()) / 16000
                if self.reference is not None:
                    frame = self.reference.filter(frame, captured if captured is not None else time.monotonic())
                await self.feed(frame, await asyncio.to_thread(vad.score, frame), captured)


async def open_audio(client, options):
    if not options.echo_cancel and not options.control and not options.metrics:
        return await client.call("voice.open")
    try:
        version = await client.call("voice.capabilities")
    except FreefallRPCError as exc:
        if exc.code != "UNKNOWN_METHOD":
            raise
        version = None
    if version != 1:
        raise FreefallError("Rebuild and restart freefall-core for the new voice options.")
    try:
        return await client.call("voice.open", {"echoCancel": options.echo_cancel})
    except FreefallRPCError as exc:
        if not options.echo_cancel or exc.code != "ECHO_UNAVAILABLE":
            raise
        print(f"Native voice processing unavailable. {exc.message} Using CPU echo suppression. Headphones recommended.")
        return await client.call("voice.open")


async def listen_with_recovery(agent, speech, worker, vad, rate, options=VoiceOptions()):
    """Reopen the native graph after a device stop, never after a safety stop."""
    client = agent.client
    delays = (0.25, 0.5, 1.0)
    attempts = 0
    while True:
        # Each device can have a different rate. Discard pending samples, VAD
        # history and old reply tasks before processing the replacement stream.
        session = VoiceLoop(agent, speech, worker, options)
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
                rate = await open_audio(client, options)
                break
            except FreefallRPCError as exc:
                if exc.code != "AUDIO" or exc.message not in (
                    "No compatible microphone.",
                    "Audio engine failed to start.",
                ):
                    raise
        print(f"Listening again at {rate:g} Hz. Please repeat your question.")


async def run_voice(agent: FreefallAgent, directory: Path, request_mic: bool, options=VoiceOptions()):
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
        rate = await open_audio(client, options)
        opened = True
        await agent.configure_capture()
        if options.control:
            await report_control_state(client)
        print("Listening for coaching questions. Double Esc or Ctrl+C to stop.")
        await listen_with_recovery(agent, speech, worker, vad, rate, options)
    finally:
        worker.shutdown(wait=False, cancel_futures=True)
        try:
            await client.call("voice.close")
        finally:
            if opened:
                await client.clear_annotations()
