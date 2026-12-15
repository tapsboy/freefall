"""Deterministic mock Brain backend for fast offline unit and IPC testing."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from freefall.brain.base import CoordSpace, Observation, PlanTurn, parse_plan_turn


class MockBrain:
    """Replays scripted `PlanTurn`, dict, or JSON string responses without loading MLX."""

    def __init__(
        self,
        responses: Sequence[PlanTurn | dict[str, Any] | str],
        *,
        model_id: str = "mock-vlm",
        coord_space: CoordSpace = "norm1000",
    ) -> None:
        self.model_id = model_id
        self.coord_space = coord_space
        self._responses = list(responses)
        self._cursor = 0
        self.observations: list[Observation] = []

    async def plan(self, obs: Observation) -> PlanTurn:
        self.observations.append(obs)
        if self._cursor >= len(self._responses):
            return PlanTurn(explanation="Mock script complete.", done=True, summary="Done.")

        item = self._responses[self._cursor]
        self._cursor += 1

        if isinstance(item, PlanTurn):
            if obs.mode == "coach" and item.actions:
                return PlanTurn(
                    explanation=item.explanation,
                    actions=(),
                    annotations=item.annotations,
                    done=item.done,
                    summary=item.summary,
                    risk=item.risk,
                    raw_text=item.raw_text,
                    latency_ms=item.latency_ms,
                    tokens_per_sec=item.tokens_per_sec,
                )
            return item

        raw_text = json.dumps(item) if isinstance(item, dict) else str(item)
        return parse_plan_turn(
            raw_text,
            geometry=obs.frame.geometry,
            ax_snapshot=obs.ax_snapshot,
            mode=obs.mode,
            voice=obs.voice,
            coord_space=self.coord_space,
        )

    async def close(self) -> None:
        return None
