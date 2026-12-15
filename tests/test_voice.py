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
from freefall.voice import (END_SILENCE, WINDOW, PlaybackGate, PlaybackReference, VoiceLoop, VoiceOptions,
                            listen_with_recovery, open_audio, run_voice)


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
        await session.feed(np.full(WINDOW, .01 if voiced else 0., dtype=np.float32), voiced)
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


async def utterance(session, text):
    session.speech.transcribe.return_value = text
    await frames(session, 10)
    await frames(session, END_SILENCE, False)
    await session.reply


async def test_followups_are_bounded_and_can_be_forgotten(session):
    session.client.call.side_effect = None
    session.client.call.return_value = True
    for i in range(6):
        await utterance(session, f"Question {i}")
    last = session.agent.brain.observations[-1]
    assert [q for q, _ in last.conversation] == [f"Question {i}" for i in range(1, 5)]
    await utterance(session, "Forget conversation.")
    assert not session.conversation
    assert len(session.agent.brain.observations) == 6


async def test_control_opt_in_and_explicit_prefix_required(session):
    session.client.safety_status.return_value.state = "ready"
    session.client.call.side_effect = [1, True, 2, True]
    await utterance(session, "Computer, please open Notes.")
    session.options = VoiceOptions(control=True)
    await utterance(session, "Computer open Notes.")
    assert len(session.agent.brain.observations) == 1
    assert "repeat" in session.speech.synthesize.call_args.args[0]
    session.client.open_app.assert_not_awaited()


@pytest.mark.parametrize("state,approved", [("ready", True), ("ready", False), ("yielded", False)])
async def test_voice_command_uses_safety_and_physical_confirmation(session, state, approved):
    session.options = VoiceOptions(control=True)
    session.client.safety_status.return_value.state = state
    session.client.call.side_effect = [1, approved, True] if state == "ready" else [1, True]
    await utterance(session, "Computer, please open Notes.")
    if approved:
        session.client.open_app.assert_awaited_once_with("Notes")
    else:
        session.client.open_app.assert_not_awaited()
    if state == "ready":
        session.client.call.assert_any_await(
            "voice.confirm", {"generation": 1, "text": "Run task: open Notes", "details": True}, timeout=14
        )
    session.client.resume.assert_not_awaited()
    assert not session.conversation


async def test_voice_risky_action_requires_separate_approval(session):
    session.options = VoiceOptions(control=True)
    session.client.safety_status.return_value.state = "ready"
    session.client.ax_snapshot.return_value = SimpleNamespace(
        app_name="iTerm2", bundle_id="com.googlecode.iterm2", elements=()
    )
    session.client.call.side_effect = [1, True, False, True]
    await utterance(session, "Computer, please type sudo example")
    confirmations = [c.args[1]["text"] for c in session.client.call.await_args_list
                     if c.args[0] == "voice.confirm"]
    assert len(confirmations) == 2 and "privilege escalation" in confirmations[1]
    session.client.type_text.assert_not_awaited()
    session.client.resume.assert_not_awaited()


async def test_barge_in_stops_active_execution(session):
    session.options = VoiceOptions(control=True)
    session.client.safety_status.return_value.state = "ready"
    session.client.call.side_effect = [1, True]
    entered = asyncio.Event()

    async def pending(_):
        entered.set()
        await asyncio.Event().wait()

    session.client.open_app.side_effect = pending
    session.speech.transcribe.return_value = "Computer, please open Notes."
    await frames(session, 10)
    await frames(session, END_SILENCE, False)
    await asyncio.wait_for(entered.wait(), 1)
    await frames(session, 1)
    session.client.stop.assert_awaited_once_with(reason="voice_command_interrupted")
    session.client.resume.assert_not_awaited()
    assert session.reply is None


async def test_timing_counts_only_actual_interruptions(session):
    import time

    session.options = VoiceOptions(metrics=True)
    session.client.call.side_effect = [{"generation": 2, "playing": True}]
    await session.feed(np.zeros(WINDOW), True, time.monotonic() - .06)
    assert session.metrics.values["First voiced frame to interrupt ACK"][0] >= 60
    assert session.generation == 2


async def test_native_echo_fallback_only_for_unsupported_device(session):
    session.client.call.side_effect = [1, FreefallRPCError("ECHO_UNAVAILABLE", "unsupported"), 16000]
    assert await open_audio(session.client, VoiceOptions(echo_cancel=True)) == 16000
    session.client.call.side_effect = [1, FreefallRPCError("STOPPED", "stop")]
    with pytest.raises(FreefallRPCError, match="STOPPED"):
        await open_audio(session.client, VoiceOptions(echo_cancel=True))


def test_echo_suppresses_delayed_copy_and_keeps_unrelated_audio():
    import base64

    soxr = pytest.importorskip("soxr")
    rng = np.random.default_rng(3)
    samples = rng.normal(0, .1, 24000).astype("float32")
    ref = PlaybackReference(base64.b64encode(samples).decode(), 0.)
    echo = soxr.resample(samples, 24000, 16000)[3000:3000 + WINDOW] * .3
    other = rng.normal(0, .1, WINDOW).astype("float32")
    assert np.max(np.abs(ref.filter(echo, .39))) < 1e-5
    np.testing.assert_array_equal(ref.filter(other, .39), other)


async def test_barge_in_during_approval_never_starts_the_task(session):
    session.options = VoiceOptions(control=True)
    session.client.safety_status.return_value.state = "ready"
    waiting = asyncio.Event()

    async def respond(method, *args, **kwargs):
        if method == "voice.confirm":
            waiting.set()
            await asyncio.Event().wait()
        return 1

    session.client.call.side_effect = respond
    session.speech.transcribe.return_value = "Computer, please open Notes."
    await frames(session, 10)
    await frames(session, END_SILENCE, False)
    await asyncio.wait_for(waiting.wait(), 1)
    await frames(session, 1)
    session.client.open_app.assert_not_awaited()
    session.client.resume.assert_not_awaited()
    session.client.stop.assert_not_awaited()


async def test_generation_mismatch_cannot_seed_history(session):
    session.client.call.side_effect = [1, False]
    await utterance(session, "Which menu?")
    assert not session.conversation


async def test_model_command_uses_fresh_observation_and_separate_guardrail(session):
    from freefall.brain import Action

    session.options = VoiceOptions(control=True)
    session.client.safety_status.return_value.state = "ready"
    session.client.call.side_effect = [1, True, False, True]
    session.conversation.append(("Old question", "Old suggestion"))
    session.agent.brain = MockBrain([PlanTurn(
        explanation="Needs review", risk="confirm", actions=(Action(kind="key", key="return"),)
    )])
    await utterance(session, "Computer, please finish this task.")
    obs, = session.agent.brain.observations
    assert obs.mode == "run" and not obs.voice and not obs.conversation
    assert session.client.snapshot.await_count == 2
    assert [c.args[0] for c in session.client.call.await_args_list].count("voice.confirm") == 2
    session.client.press_key.assert_not_awaited()
    session.client.resume.assert_not_awaited()


async def test_expired_confirmation_fails_closed(session):
    session.options = VoiceOptions(control=True)
    session.client.safety_status.return_value.state = "ready"
    session.client.call.side_effect = [1, TimeoutError(), True]
    await utterance(session, "Computer, please open Notes.")
    session.client.open_app.assert_not_awaited()
    session.client.resume.assert_not_awaited()
    session.speech.synthesize.assert_called_once_with("Task cancelled.")


@pytest.mark.parametrize("text", [
    "Computer, please open Safari.",
    "Computer — please, open Safari!",
    "computer please open Safari",
])
async def test_safari_voice_route_requires_hud_approval(session, text, capsys):
    session.options = VoiceOptions(control=True, show_transcript=True)
    session.client.safety_status.return_value.state = "ready"
    session.client.call.side_effect = [1, False, True]
    await utterance(session, text)
    session.client.call.assert_any_await(
        "voice.confirm", {"generation": 1, "text": "Run task: open Safari", "details": True}, timeout=14
    )
    session.client.open_app.assert_not_awaited()
    assert not session.agent.brain.observations
    output = capsys.readouterr().out
    assert f"You [control] {text}" in output and "Freefall Task cancelled." in output


@pytest.mark.parametrize("text", [
    "Please open Safari.", "Computer.", "Computer, please.", "Open Safari.", "Computers open Safari.",
    "completed please open Safari"
])
async def test_incomplete_safari_command_requests_retry_without_acting(session, text, capsys):
    session.options = VoiceOptions(control=True)
    session.client.safety_status.return_value.state = "ready"
    await utterance(session, text)
    assert "repeat" in session.speech.synthesize.call_args.args[0]
    assert not session.agent.brain.observations
    assert not session.conversation
    session.client.open_app.assert_not_awaited()
    assert capsys.readouterr().out == ""


async def test_transcript_is_opt_in_and_terminal_safe(session, capsys):
    session.options = VoiceOptions(control=True, show_transcript=True)
    await utterance(session, "How do I open Safari?\x1b[2J")
    output = capsys.readouterr().out
    assert "You [coach] How do I open Safari?" in output and "\x1b" not in output
    assert "Freefall Use the menu" in output


async def test_control_reports_yield_on_startup_and_state_changes(session, capsys):
    from freefall.voice import report_control_state

    await report_control_state(session.client)
    initial = capsys.readouterr().out
    assert "Control paused" in initial and "uv run freefall safety resume" in initial
    callback = session.client.on_event.call_args.args[0]
    callback(SimpleNamespace(event="safety.state_changed", data={"state": "ready"}))
    assert "Control ready" in capsys.readouterr().out
    callback(SimpleNamespace(event="safety.state_changed", data={"state": "yielded"}))
    assert "Control paused" in capsys.readouterr().out
    session.client.resume.assert_not_awaited()


async def test_paused_safari_command_is_discarded_on_resume(session):
    session.options = VoiceOptions(control=True)
    session.client.call.side_effect = [1, True, 2, True, True]
    await utterance(session, "computer please open safari")
    assert "safety resume" in session.speech.synthesize.call_args.args[0]
    session.client.safety_status.return_value.state = "ready"
    session.client.open_app.assert_not_awaited()
    await utterance(session, "computer please open safari")
    session.client.open_app.assert_awaited_once_with("safari")
    session.client.resume.assert_not_awaited()


async def test_reading_transcript_cancels_pending_approval_and_skips_coach(session, capsys):
    session.options = VoiceOptions(control=True, show_transcript=True)
    session.client.safety_status.return_value.state = "ready"
    waiting = asyncio.Event()

    async def respond(method, *args, **kwargs):
        if method == "voice.confirm":
            waiting.set()
            await asyncio.Event().wait()
        return 1

    session.client.call.side_effect = respond
    session.speech.transcribe.return_value = "Computer, please open safari."
    await frames(session, 10)
    await frames(session, END_SILENCE, False)
    await asyncio.wait_for(waiting.wait(), 1)
    assert "both Shift keys" in capsys.readouterr().out
    await utterance(session, "You control computer, please open Safari.")
    output = capsys.readouterr().out
    assert "Pending approval cancelled" in output and "You [repeat]" in output
    assert not session.agent.brain.observations
    assert not session.conversation
    session.client.open_app.assert_not_awaited()
    assert [c.args[0] for c in session.client.call.await_args_list].count("voice.confirm") == 1


async def test_freefall_approval_help_does_not_depend_on_hud_capture(session):
    session.options = VoiceOptions(control=True)
    await utterance(session, "How do I approve the Freefall command?")
    answer = session.speech.synthesize.call_args.args[0]
    assert "both Shift keys" in answer and "no approval button" in answer
    assert not session.agent.brain.observations
    session.client.open_app.assert_not_awaited()


@pytest.mark.parametrize("result,success", [("approved", True), ("Only left Shift detected.", False)])
def test_approval_check_is_standalone(monkeypatch, result, success):
    from typer.testing import CliRunner
    from freefall import cli

    client = AsyncMock()
    client.__aenter__.return_value = client
    client.call.return_value = result
    monkeypatch.setattr(cli, "FreefallClient", lambda **kwargs: client)
    run = CliRunner().invoke(cli.app, ["voice", "--check-approval"])
    assert run.exit_code == (0 if success else 1), run.output
    assert ("No task ran." if success else result) in run.output
    client.call.assert_awaited_once_with("voice.check_approval", timeout=14)
    client.resume.assert_not_awaited()


@pytest.mark.parametrize("result", ["approved", "Only left Shift detected.", 1])
async def test_detailed_confirmation(session, result, capsys):
    session.options = VoiceOptions(control=True)
    session.client.safety_status.return_value.state = "ready"
    session.client.call.side_effect = [1, result, True]
    await utterance(session, "Computer, please open Safari.")
    if result == "approved":
        session.client.open_app.assert_awaited_once_with("Safari")
    else:
        session.client.open_app.assert_not_awaited()
        if isinstance(result, str):
            assert result in capsys.readouterr().out


async def test_recovery_retries_engine_start_failure_but_raises_busy(session, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    failure = FreefallRPCError("AUDIO", "Audio device stopped.")
    monkeypatch.setattr(VoiceLoop, "listen", AsyncMock(side_effect=[failure, None]))
    session.client.call.side_effect = [True, FreefallRPCError("AUDIO", "Audio engine failed to start."), 48000]
    await listen_with_recovery(session.agent, session.speech, session.worker, Mock(), 48000)

    monkeypatch.setattr(VoiceLoop, "listen", AsyncMock(side_effect=failure))
    session.client.call.side_effect = [True, FreefallRPCError("AUDIO", "Microphone unavailable or busy.")]
    with pytest.raises(FreefallRPCError, match="Microphone unavailable or busy"):
        await listen_with_recovery(session.agent, session.speech, session.worker, Mock(), 48000)


async def test_metrics_separate_approval_wait_from_stage_timings(session):
    session.options = VoiceOptions(control=True, metrics=True)
    session.client.safety_status.return_value.state = "ready"
    session.client.call.side_effect = [{"generation": 1, "playing": False}, True]
    await utterance(session, "What app is open?")
    for key in ("Whisper", "Coach VLM", "Kokoro", "Endpoint to playback queued"):
        assert len(session.metrics.values[key]) == 1

    session.client.call.side_effect = [{"generation": 2, "playing": False}, "approved", True]
    await utterance(session, "Computer, please open Safari.")
    assert len(session.metrics.values["Whisper"]) == 2
    assert len(session.metrics.values["Kokoro"]) == 2
    assert len(session.metrics.values["Command exec"]) == 1
    assert len(session.metrics.values["Endpoint to playback queued"]) == 1


def test_voice_prompt_grounds_frontmost_app_and_scrollback():
    from freefall.brain.prompts import _VOICE_SYSTEM_PROMPT

    assert "Frontmost App" in _VOICE_SYSTEM_PROMPT
    assert "scrollback" in _VOICE_SYSTEM_PROMPT


def test_reflections_and_simultaneous_speech():
    import base64
    pytest.importorskip("soxr")
    rng = np.random.default_rng(41)
    samples = rng.normal(0, .1, 24000).astype("float32")
    ref = PlaybackReference(base64.b64encode(samples).decode(), 0.)
    echo = sum(.2 * ref.audio[i:i + WINDOW] for i in (3000, 2930, 2880))
    assert np.linalg.norm(ref.filter(echo, .22)) < .1 * np.linalg.norm(echo)
    user = rng.normal(0, .018, WINDOW).astype("float32")
    residual = ref.filter(user + echo, .22)
    assert np.linalg.norm(residual - user) < .25 * np.linalg.norm(user)


async def test_playback_requires_sustained_speech_and_clears_reference(session):
    session.reference = Mock()
    await frames(session, 1)
    await frames(session, 1, False)
    await frames(session, 1)
    session.client.call.assert_not_awaited()
    await frames(session, 1)
    session.client.call.assert_awaited_once_with("voice.interrupt")
    assert session.reference is None
    assert len(session.preroll) == 3


async def test_playback_gate_never_delays_approval_cancellation(session):
    session.reference = Mock()
    session.awaiting_approval = True
    await frames(session, 1)
    session.client.call.assert_awaited_once_with("voice.interrupt")


def test_render_clock_alignment_and_bounded_tail():
    pytest.importorskip("soxr")
    ref = PlaybackReference("AAAAAA==", 0.)
    assert not ref.expired({"playing": True, "playbackSeconds": .25}, 2.)
    assert ref.started == 1.75
    assert not ref.expired({"playing": False}, 2.1)
    assert ref.expired({"playing": False}, 2.26)


def test_kokoro_reflections_and_second_speaker():
    import os
    from pathlib import Path
    from freefall.voice import Silero, Speech

    directory = os.environ.get("FREEFALL_VOICE_MODELS")
    if not directory:
        pytest.skip("Set FREEFALL_VOICE_MODELS for the acoustic simulation")
    speech = Speech(Path(directory))
    ref = PlaybackReference(speech.synthesize(
        "Open the toolbar and select the button near the top right of the window."
    ), 0.)
    other = PlaybackReference(speech.synthesize("Wait, which button?"), 0.).audio
    echo = np.zeros_like(ref.audio)
    for delay, gain in [(800, .4), (914, .3), (990, .25), (1500, .13)]:
        echo[delay:] += gain * ref.audio[:-delay]

    def interrupts(samples):
        vad = Silero()
        gate = PlaybackGate()
        for i in range(0, len(samples) - WINDOW, WINDOW):
            frame = ref.filter(samples[i:i + WINDOW], i / 16000)
            if gate.update(frame, vad.score(frame), i / 16000):
                return True
        return False

    assert not interrupts(echo)
    echo[16000:16000 + len(other)] += other
    assert interrupts(echo)


async def test_confirmation_time_included_in_interrupt_metric(session):
    import time

    session.options = VoiceOptions(echo_cancel=True, metrics=True)
    session.client.call.side_effect = [{"generation": 2, "playing": True}]
    session.reference = Mock()
    start = time.monotonic() - .08
    await session.feed(np.ones(WINDOW), True, start)
    await session.feed(np.ones(WINDOW), True, start + .032)
    assert session.metrics.values["First voiced frame to interrupt ACK"][0] >= 80


async def test_decaying_impact_does_not_interrupt_playback(session):
    session.reference = Mock()
    for amplitude, score in [(1., .75), (.18, .91), (.03, .77), (.005, .23)]:
        await session.feed(np.full(WINDOW, amplitude, dtype=np.float32), score)
    session.client.call.assert_not_awaited()
    assert not session.frames


async def test_weak_but_sustained_voice_can_interrupt(session):
    session.reference = Mock()
    frame = np.full(WINDOW, .001, dtype=np.float32)
    for score in (.55, .6):
        await session.feed(frame, score)
    session.client.call.assert_not_awaited()
    await session.feed(frame, .62)
    session.client.call.assert_awaited_once_with("voice.interrupt")
