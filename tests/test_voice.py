"""No audio devices, downloaded weights, screen access or GPU required."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from freefall.agent import AgentConfig, FreefallAgent
from freefall.brain import MockBrain, PlanTurn
from freefall.client import FreefallClient
from freefall.protocol import FreefallError, FreefallRPCError
from freefall.voice import END_SILENCE, WINDOW, VoiceLoop, listen_with_recovery, run_voice


@pytest.fixture
def session():
    client = AsyncMock(spec=FreefallClient)
    client.snapshot.return_value = SimpleNamespace(dhash="0")
    client.safety_status.return_value = SimpleNamespace(state="yielded")
    client.call.side_effect = [1, 2, 3]
    brain = MockBrain([PlanTurn(explanation="Use the menu", done=True)])
    agent = FreefallAgent(client, brain, AgentConfig(excluded_bundle_ids=("private.app",)))
    speech = Mock()
    speech.transcribe.return_value = "Which menu?"
    speech.synthesize.return_value = "AAAAAA=="
    with ThreadPoolExecutor(max_workers=1) as worker:
        yield VoiceLoop(agent, speech, worker)


async def frames(session, count, voiced=True):
    for _ in range(count):
        await session.feed(np.zeros(WINDOW, dtype=np.float32), voiced)
    await asyncio.sleep(0)


async def test_prefetch_and_coach_once_without_rearming_yield(session):
    await session.agent.configure_capture()
    client = session.client
    assert client.configure_capture.await_args.kwargs["excluded_bundle_ids"] == ["private.app"]
    await frames(session, 6)
    client.snapshot.assert_not_awaited()
    await frames(session, 1)
    client.snapshot.assert_awaited_once()
    client.ax_snapshot.assert_awaited_once()
    session.speech.transcribe.assert_not_called()
    await frames(session, END_SILENCE, False)
    await session.reply
    obs, = session.agent.brain.observations
    assert obs.goal == "Which menu?" and obs.mode == "coach" and obs.voice
    assert obs.frame is client.snapshot.return_value
    assert obs.ax_snapshot is client.ax_snapshot.return_value
    client.snapshot.assert_awaited_once()
    client.resume.assert_not_awaited()
    session.speech.synthesize.assert_called_once_with("Use the menu")
    client.call.assert_awaited_with("voice.play", {"generation": 1, "pcm": "AAAAAA=="})
    await frames(session, 1)
    client.call.assert_awaited_with("voice.interrupt")


async def test_barge_in_cancels_pending_plan(session):
    planning = asyncio.Event()

    async def blocked(_):
        planning.set()
        await asyncio.Event().wait()

    session.agent.brain.plan = blocked
    await frames(session, 10)
    await frames(session, END_SILENCE, False)
    await asyncio.wait_for(planning.wait(), timeout=2)
    reply = session.reply
    await frames(session, 1)
    assert reply.cancelled()
    assert session.generation == 2
    session.speech.synthesize.assert_not_called()


async def test_stopped_before_plan(session):
    session.client.safety_status.return_value.state = "stopped"
    await frames(session, 10)
    await frames(session, END_SILENCE, False)
    await session.reply
    session.client.resume.assert_not_awaited()
    assert not session.agent.brain.observations
    session.speech.synthesize.assert_not_called()


async def test_noise_does_not_capture(session):
    await frames(session, 1)
    await frames(session, END_SILENCE, False)
    session.client.snapshot.assert_not_awaited()
    assert session.reply is None


async def test_permission_precedes_devices_and_models(session, tmp_path):
    session.client.call.side_effect = ["undetermined"]
    with pytest.raises(FreefallError, match="Microphone"):
        await run_voice(session.agent, tmp_path, False)
    session.client.call.assert_awaited_once_with("voice.permission")


async def test_synthetic_speech_round_trip(session):
    """Opt in with FREEFALL_VOICE_MODELS. No microphone, display or MLX needed."""
    import base64
    import os
    from pathlib import Path

    directory = os.environ.get("FREEFALL_VOICE_MODELS")
    if not directory:
        pytest.skip("Set FREEFALL_VOICE_MODELS for the local speech smoke test")

    import soxr

    from freefall.voice import Silero, Speech

    session.speech = Speech(Path(directory))
    vad = Silero()
    encoded = session.speech.synthesize("Where is the file menu?")
    pcm = np.frombuffer(base64.b64decode(encoded), dtype="<f4")
    samples = np.pad(soxr.resample(pcm, 24000, 16000), (0, 16000))
    for offset in range(0, len(samples) - WINDOW, WINDOW):
        frame = samples[offset:offset + WINDOW]
        await session.feed(frame, vad(frame))
    await session.reply
    obs, = session.agent.brain.observations
    assert "file menu" in obs.goal.lower()
    method, params = session.client.call.await_args.args
    assert method == "voice.play"
    assert len(base64.b64decode(params["pcm"])) > 2400


async def test_recovery_replaces_stream_and_cancels_pending_work(session, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    streams = []
    pending = asyncio.create_task(asyncio.Event().wait())

    async def listen(loop, rate, vad):
        streams.append((loop, rate))
        if len(streams) == 1:
            loop.reply = pending
            loop.frames.append("stale")
            raise FreefallRPCError("AUDIO", "Audio device stopped.")
        assert pending.cancelled()
        assert not loop.frames

    monkeypatch.setattr(VoiceLoop, "listen", listen)
    session.client.call.side_effect = [
        True, FreefallRPCError("AUDIO", "No compatible microphone."), 16000
    ]
    vad = Mock()
    await listen_with_recovery(session.agent, session.speech, session.worker, vad, 48000)
    assert [rate for _, rate in streams] == [48000, 16000]
    vad.reset.assert_called_once()
    assert [call.args[0] for call in session.client.call.await_args_list] == [
        "voice.close", "voice.open", "voice.open"
    ]
    session.client.resume.assert_not_awaited()


@pytest.mark.parametrize("code", ["STOPPED", "AUDIO"])
async def test_no_recovery_for_safety_or_ownership_errors(session, monkeypatch, code):
    failure = FreefallRPCError(code, "Voice stopped." if code == "STOPPED" else "No active session.")
    monkeypatch.setattr(VoiceLoop, "listen", AsyncMock(side_effect=failure))
    with pytest.raises(FreefallRPCError) as error:
        await listen_with_recovery(session.agent, session.speech, session.worker, Mock(), 48000)
    assert error.value is failure
    session.client.call.assert_not_awaited()


async def test_recovery_bounded_when_engine_keeps_stopping(session, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    failure = FreefallRPCError("AUDIO", "Audio device stopped.")
    monkeypatch.setattr(VoiceLoop, "listen", AsyncMock(side_effect=failure))
    session.client.call.side_effect = [True, 48000] * 3 + [True]
    with pytest.raises(FreefallError, match="did not stabilize"):
        await listen_with_recovery(session.agent, session.speech, session.worker, Mock(), 48000)
    assert session.client.call.await_count == 7
