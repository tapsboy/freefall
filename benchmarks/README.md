# Phase 3 voice measurements

One local Apple Silicon run on a 16 kHz audio route. These are development measurements, not release guarantees. See the [README](../README.md#measuring-the-voice-loop) for commands.

## Speech models

Kokoro generated the same ten English clips for each CPU int8 Whisper model. The set included four commands and six questions or conversation controls. Each model ran one warm-up before timing. Matching ignores punctuation and case.

| Model | Exact matches | Commands matched | Median transcription | p95 transcription |
| --- | ---: | ---: | ---: | ---: |
| tiny.en | 10/10 | 4/4 | 94 ms | 100 ms |
| base.en | 10/10 | 4/4 | 200 ms | 211 ms |

With “Computer” alone, tiny.en matched 1/4 commands and base.en matched 2/4. “Computer, please” improved recognition on these clips. Keep tiny.en as the default for now. This small, single-voice sample does not measure real-room accuracy or the false activation rate. Kokoro's median generation time was 259 ms for these short clips.

## Interruptions

The device benchmark substituted synthetic questions for microphone samples at the real callback cadence and interrupted silent playback. Each run counted ten successful interruptions. Clip timing includes leading silence and starts at a packet boundary.

| Capture path | Median clip start to ACK | p95 |
| --- | ---: | ---: |
| Buffered input tap | 211 ms | 216 ms |
| Device-sized audio packets | 152 ms | 189 ms |

Native voice processing failed to initialize on the tested route. CPU fallback opened successfully and completed 12 silent playback interruptions. A separate test checks subtraction of a delayed scaled copy and preservation of unrelated samples. Neither test establishes acoustic echo performance. Recheck with speakers and headphones, real overlapping speech and an independent acoustic timing reference.

## Omni feasibility

The installed mlx-vlm Qwen3 Omni implementation exposes a generator that emits text tokens and then audio chunks. The existing Brain returns a validated plan. Playing the model's raw speech stream would skip the point where Freefall checks the proposed action and obtains physical approval. Keep speech synthesis downstream of those checks. A future comparison should first measure coach-only response quality, memory, time to first audio and cancellation against the same prompts. No Omni weights were loaded or timed.

### Playback noise regression, December 15, 2026

Run `uv run --extra voice python benchmarks/barge_in.py` after voice setup. The test generates brief ringing impacts with randomized frequencies, decay and onset. It compares the previous two-frame rule with the current playback decision on identical Silero scores.

| Input | Previous triggers | Current triggers |
| --- | ---: | ---: |
| 500 development impacts | 15 | 0 |
| 500 additional impacts | 14 | 0 |
| 13 Kokoro phrases including “stop”, “wait” and “no” | 13 | 13 |

In two runs both rules triggered at the same frame for each of the 13 phrases. Synthesized timing varied between runs. Median clip start to detection was 160 ms and p95 was 237–250 ms, including leading silence. “Stop” took 256–288 ms. This measures audio frames before RPC or output delay. The historical device timings above used the first positive frame. The device benchmark now includes playback confirmation.

Synthetic impacts cover one class of sounds. Repeat the speaker and headphone tests with real background activity and human interruption before drawing conclusions about acoustic performance.
