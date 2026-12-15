"""Swappable VLM Brain backends and planning primitives for `freefall`."""

from freefall.brain.base import (
    MAX_ACTIONS_PER_TURN,
    MAX_ANNOTATIONS_PER_TURN,
    MODEL_PROFILES,
    Action,
    AnnotationSpec,
    Brain,
    BrainMode,
    CoordSpace,
    Observation,
    PlanTurn,
    RiskLevel,
    StepRecord,
    logical_to_norm1000,
    norm1000_to_logical,
    parse_plan_turn,
    resolve_model_id,
    snap_annotation_to_ax,
)
from freefall.brain.mlx_vlm import MLXVLMBrain
from freefall.brain.mock import MockBrain
from freefall.brain.prompts import build_messages, format_ax_elements

__all__ = [
    "Action",
    "AnnotationSpec",
    "Brain",
    "BrainMode",
    "CoordSpace",
    "MAX_ACTIONS_PER_TURN",
    "MAX_ANNOTATIONS_PER_TURN",
    "MLXVLMBrain",
    "MODEL_PROFILES",
    "MockBrain",
    "Observation",
    "PlanTurn",
    "RiskLevel",
    "StepRecord",
    "build_messages",
    "format_ax_elements",
    "logical_to_norm1000",
    "norm1000_to_logical",
    "parse_plan_turn",
    "resolve_model_id",
    "snap_annotation_to_ax",
]
