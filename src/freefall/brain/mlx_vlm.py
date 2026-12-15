"""Local Apple Silicon MLX VLM backend powered by `mlx-vlm`."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from freefall.brain.base import Observation, PlanTurn, parse_plan_turn
from freefall.brain.prompts import build_messages


class MLXVLMBrain:
    """Runs `mlx-vlm` inference on a single dedicated worker thread to keep Metal GPU calls serialized."""

    def __init__(
        self,
        model_id: str,
        *,
        max_tokens: int = 512,
        temperature: float = 0.0,
        verbose: bool = False,
    ) -> None:
        self.model_id = model_id
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.verbose = verbose

        # Single-worker executor enforces AGENTS.md §2F: never run concurrent MLX GPU inference across threads.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="freefall-mlx")
        self._model: Any = None
        self._processor: Any = None
        self._config: Any = None
        self._mlx_vlm: Any = None
        self._apply_chat_template: Any = None

    def _ensure_loaded_sync(self) -> None:
        if self._model is not None:
            return

        import mlx_vlm
        from mlx_vlm.prompt_utils import apply_chat_template
        from mlx_vlm.utils import load_config

        model, processor = mlx_vlm.load(self.model_id)
        config = getattr(model, "config", None)
        if config is None:
            config = load_config(self.model_id)

        self._mlx_vlm = mlx_vlm
        self._apply_chat_template = apply_chat_template
        self._model = model
        self._processor = processor
        self._config = config

    def _format_prompt_sync(self, system_prompt: str, user_prompt: str) -> Any:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        try:
            return self._apply_chat_template(
                self._processor,
                self._config,
                messages,
                num_images=1,
                enable_thinking=False,
            )
        except TypeError:
            return self._apply_chat_template(
                self._processor,
                self._config,
                messages,
                num_images=1,
            )

    def _generate_sync(self, obs: Observation) -> PlanTurn:
        t0 = time.perf_counter()
        self._ensure_loaded_sync()

        system_prompt, user_prompt = build_messages(obs)
        formatted_prompt = self._format_prompt_sync(system_prompt, user_prompt)

        fd, tmp_path = tempfile.mkstemp(prefix="freefall-frame-", suffix=".jpg")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(obs.frame.jpeg_bytes())

            try:
                result = self._mlx_vlm.generate(
                    self._model,
                    self._processor,
                    formatted_prompt,
                    image=[tmp_path],
                    max_tokens=self.max_tokens,
                    temperature=self.temperature,
                    enable_thinking=False,
                    verbose=self.verbose,
                )
            except TypeError:
                result = self._mlx_vlm.generate(
                    self._model,
                    self._processor,
                    formatted_prompt,
                    image=[tmp_path],
                    max_tokens=self.max_tokens,
                    temperature=self.temperature,
                    verbose=self.verbose,
                )
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        raw_text = result.text if hasattr(result, "text") else str(result)
        tps = getattr(result, "generation_tps", None)

        parsed = parse_plan_turn(
            raw_text,
            geometry=obs.frame.geometry,
            ax_snapshot=obs.ax_snapshot,
            mode=obs.mode,
            voice=obs.voice,
            coord_space="norm1000",
        )
        return PlanTurn(
            explanation=parsed.explanation,
            actions=parsed.actions,
            annotations=parsed.annotations,
            done=parsed.done,
            parse_error=parsed.parse_error,
            summary=parsed.summary,
            risk=parsed.risk,
            raw_text=raw_text,
            latency_ms=elapsed_ms,
            tokens_per_sec=float(tps) if tps is not None else None,
        )

    async def plan(self, obs: Observation) -> PlanTurn:
        """Runs model loading and generation off the asyncio event loop on the dedicated MLX thread."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._generate_sync, obs)

    async def close(self) -> None:
        self._executor.shutdown(wait=False)
        self._model = None
        self._processor = None
        self._config = None
