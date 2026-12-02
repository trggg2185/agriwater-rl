"""Tabular Q-Learning (Off-Policy TD Control) for AgriWater-RL.

Implements Sutton & Barto (Section 6.5, p. 131) cleanly while preserving
the AgriWater-RL BaseAgent, API, and checkpoint contracts:

    Algorithm parameters: step size alpha in (0, 1], small epsilon > 0
    Initialize Q(s, a), for all s in S+, a in A(s), arbitrarily except Q(terminal, .) = 0
    Loop for each episode:
        Initialize S
        Loop for each step of episode:
            Choose A from S using policy derived from Q (e.g., epsilon-greedy)
            Take action A, observe R, S'
            Q(S, A) <- Q(S, A) + alpha * [R + gamma * max_a Q(S', a) - Q(S, A)]
            S <- S'
        until S is terminal

State discretization (7D normalized observation -> 3,888 discrete states):
    0 CROP_TYPE         -> 4 bins {0, 1, 2, 3}
    1 GROWTH_STAGE      -> 2 bins ({0, 1, 3} -> 0, {2} -> 1)
    2 SOIL_MOISTURE     -> 9 bins aligned with stress/ideal/waste/drainage bounds
    3 TEMPERATURE       -> 3 bins (15-25, 25-35, 35-45 C)
    4 RAIN_PROBABILITY  -> 3 bins (<0.35, 0.35-0.70, >=0.70)
    5 RAIN_FORECAST_MM  -> 3 bins (<15, 15-30, >=30 mm)
    6 LAST_IRRIGATION   -> 2 bins (<12.5 L, >=12.5 L)
    Total: 4 * 2 * 9 * 3 * 3 * 3 * 2 = 3,888 states x 6 actions = 23,328 Q entries.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from agriwater.agents.base_agent import BaseAgent
from agriwater.environment.observation import (
    CROP_TYPE,
    GROWTH_STAGE,
    LAST_IRRIGATION,
    OBSERVATION_SIZE,
    RAIN_FORECAST_MM,
    RAIN_PROBABILITY,
    SOIL_MOISTURE,
    TEMPERATURE,
    decode_code,
)

DEFAULT_MOISTURE_EDGES: tuple[float, ...] = (0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.75, 0.85)
DEFAULT_TEMPERATURE_EDGES: tuple[float, ...] = (1.0 / 3.0, 2.0 / 3.0)
DEFAULT_RAIN_PROB_EDGES: tuple[float, ...] = (0.35, 0.70)
DEFAULT_RAIN_MM_EDGES: tuple[float, ...] = (0.30, 0.60)
DEFAULT_LAST_IRRIGATION_EDGES: tuple[float, ...] = (0.50,)

# Representative operational slice for inspection/heatmap:
# crop=1, stage in {0,1,3} (bin 0), hot/dry T in [35,45]C (bin 2),
# low rain prob <0.35 (bin 0), low rain <15mm (bin 0), last_irr <12.5L (bin 0).
DEFAULT_ACTIVE_SLICE_KEY: tuple[int, int, int, int, int, int] = (1, 0, 2, 0, 0, 0)


@dataclass(frozen=True)
class StateDiscretizer:
    """Discretizes normalized 7D AgriWater observations into a 7-tuple Q-table index."""

    moisture_edges: tuple[float, ...] = DEFAULT_MOISTURE_EDGES
    temperature_edges: tuple[float, ...] = DEFAULT_TEMPERATURE_EDGES
    rain_prob_edges: tuple[float, ...] = DEFAULT_RAIN_PROB_EDGES
    rain_mm_edges: tuple[float, ...] = DEFAULT_RAIN_MM_EDGES
    last_irrigation_edges: tuple[float, ...] = DEFAULT_LAST_IRRIGATION_EDGES
    crop_bins: int = 4
    stage_bins: int = 2

    def __post_init__(self) -> None:
        # Pre-convert bin edges to float32 once to avoid per-step allocations
        # and match reward.py / agriwater_env.py float32 threshold semantics.
        object.__setattr__(self, "_moisture_f32", np.asarray(self.moisture_edges, dtype=np.float32))
        object.__setattr__(
            self, "_temperature_f32", np.asarray(self.temperature_edges, dtype=np.float32)
        )
        object.__setattr__(
            self, "_rain_prob_f32", np.asarray(self.rain_prob_edges, dtype=np.float32)
        )
        object.__setattr__(self, "_rain_mm_f32", np.asarray(self.rain_mm_edges, dtype=np.float32))
        object.__setattr__(
            self, "_last_irr_f32", np.asarray(self.last_irrigation_edges, dtype=np.float32)
        )

    @property
    def shape(self) -> tuple[int, ...]:
        """Grid dimensions for the Q-table state axes."""
        return (
            self.crop_bins,
            self.stage_bins,
            len(self.moisture_edges) + 1,
            len(self.temperature_edges) + 1,
            len(self.rain_prob_edges) + 1,
            len(self.rain_mm_edges) + 1,
            len(self.last_irrigation_edges) + 1,
        )

    @property
    def num_states(self) -> int:
        """Total number of discrete states (3,888 by default)."""
        return int(np.prod(self.shape))

    def discretize(self, state: np.ndarray) -> tuple[int, int, int, int, int, int, int]:
        """Clip state to [0, 1] and map each of the 7 dimensions to its bin index."""
        arr = np.asarray(state, dtype=np.float32).reshape(-1)
        if arr.size != OBSERVATION_SIZE:
            raise ValueError(f"Expected {OBSERVATION_SIZE}-D state, got shape {np.shape(state)}")

        # Always clip continuous/normalized values to [0.0, 1.0] before binning.
        s = np.clip(arr, 0.0, 1.0)

        crop_bin = int(np.clip(decode_code(float(s[CROP_TYPE])), 0, self.crop_bins - 1))
        stage_code = int(np.clip(decode_code(float(s[GROWTH_STAGE])), 0, 3))
        stage_bin = 1 if stage_code == 2 else 0

        moisture_bin = int(np.searchsorted(self._moisture_f32, s[SOIL_MOISTURE], side="right"))
        temp_bin = int(np.searchsorted(self._temperature_f32, s[TEMPERATURE], side="right"))
        rain_prob_bin = int(np.searchsorted(self._rain_prob_f32, s[RAIN_PROBABILITY], side="right"))
        rain_mm_bin = int(np.searchsorted(self._rain_mm_f32, s[RAIN_FORECAST_MM], side="right"))
        last_irr_bin = int(np.searchsorted(self._last_irr_f32, s[LAST_IRRIGATION], side="right"))

        return (
            crop_bin,
            stage_bin,
            moisture_bin,
            temp_bin,
            rain_prob_bin,
            rain_mm_bin,
            last_irr_bin,
        )

    def flat_index(self, state: np.ndarray) -> int:
        """Return a flat integer state index in [0, num_states - 1]."""
        return int(np.ravel_multi_index(self.discretize(state), self.shape))

    def to_dict(self) -> dict[str, Any]:
        """Serialize bin configuration to JSON-compatible dictionary."""
        return {
            "moisture_edges": list(self.moisture_edges),
            "temperature_edges": list(self.temperature_edges),
            "rain_prob_edges": list(self.rain_prob_edges),
            "rain_mm_edges": list(self.rain_mm_edges),
            "last_irrigation_edges": list(self.last_irrigation_edges),
            "crop_bins": self.crop_bins,
            "stage_bins": self.stage_bins,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StateDiscretizer:
        """Reconstruct a StateDiscretizer from serialized configuration."""
        return cls(
            moisture_edges=tuple(float(x) for x in data["moisture_edges"]),
            temperature_edges=tuple(float(x) for x in data["temperature_edges"]),
            rain_prob_edges=tuple(float(x) for x in data["rain_prob_edges"]),
            rain_mm_edges=tuple(float(x) for x in data["rain_mm_edges"]),
            last_irrigation_edges=tuple(float(x) for x in data["last_irrigation_edges"]),
            crop_bins=int(data.get("crop_bins", 4)),
            stage_bins=int(data.get("stage_bins", 2)),
        )


class QLearningAgent(BaseAgent):
    """Off-policy TD(0) Tabular Q-learning agent (Sutton & Barto, Section 6.5).

    Defaults to fixed small epsilon = 0.1 (epsilon_decay = 1.0) matching
    Sutton & Barto pseudocode verbatim, while supporting optional exponential
    epsilon decay for backward compatibility.
    """

    def __init__(
        self,
        n_actions: int = 6,
        alpha: float = 0.1,
        gamma: float = 0.99,
        epsilon_start: float = 0.1,
        epsilon_end: float = 0.05,
        epsilon_decay: float = 1.0,
        discretizer: StateDiscretizer | None = None,
        seed: int | None = None,
    ) -> None:
        if n_actions < 1:
            raise ValueError("n_actions must be >= 1")
        if not 0.0 < alpha <= 1.0:
            raise ValueError("alpha must be in (0, 1]")
        if not 0.0 <= gamma <= 1.0:
            raise ValueError("gamma must be in [0, 1]")
        if not 0.0 <= epsilon_start <= 1.0 or not 0.0 <= epsilon_end <= 1.0:
            raise ValueError("epsilon bounds must lie in [0, 1]")
        if epsilon_decay < 1.0 and epsilon_end > epsilon_start:
            raise ValueError("epsilon_end must be <= epsilon_start when decaying")
        if not 0.0 < epsilon_decay <= 1.0:
            raise ValueError("epsilon_decay must be in (0, 1]")

        self.n_actions = int(n_actions)
        self.alpha = float(alpha)
        self.gamma = float(gamma)
        self.epsilon_start = float(epsilon_start)
        self.epsilon_end = (
            float(min(epsilon_start, epsilon_end)) if epsilon_decay == 1.0 else float(epsilon_end)
        )
        self.epsilon_decay = float(epsilon_decay)
        self.epsilon = float(epsilon_start)
        self.discretizer = discretizer if discretizer is not None else StateDiscretizer()
        self.rng = np.random.default_rng(seed)

        # Initialize Q(s, a) = 0 for all s in S+, a in A(s); Q(terminal, .) = 0.
        self.q_table = np.zeros((*self.discretizer.shape, self.n_actions), dtype=np.float64)
        self.visit_counts = np.zeros((*self.discretizer.shape, self.n_actions), dtype=np.int64)

    @property
    def Q(self) -> np.ndarray:  # noqa: N802 - matches Sutton & Barto notation
        """Alias for q_table matching Sutton & Barto pseudocode symbol `Q`."""
        return self.q_table

    def select_action(self, state: np.ndarray, training: bool = False) -> int:
        """Choose A from S using epsilon-greedy with random tie-breaking.

        When training=False, acts strictly greedily (epsilon = 0).
        """
        if training and self.rng.random() < self.epsilon:
            return int(self.rng.integers(0, self.n_actions))

        S = self.discretizer.discretize(state)
        q_values = self.Q[S]
        max_q = float(np.max(q_values))
        best_actions = np.flatnonzero(np.isclose(q_values, max_q, rtol=0.0, atol=1e-12))
        if best_actions.size == 1:
            return int(best_actions[0])
        return int(self.rng.choice(best_actions))

    def act(self, state: np.ndarray, training: bool = False) -> int:
        """Alias of select_action() preserving convenient policy invocation."""
        return self.select_action(state, training=training)

    def update(
        self,
        state: np.ndarray,
        action: int,
        reward: float,
        next_state: np.ndarray,
        terminated: bool,
        truncated: bool = False,
    ) -> float:
        """Off-policy TD(0) update (Sutton & Barto, Section 6.5):

            Q(S, A) <- Q(S, A) + alpha * [R + gamma * max_a Q(S', a) - Q(S, A)]

        - terminated=True  (biological death): Q(terminal, .) = 0 -> target = R.
        - terminated=False (normal step OR time-limit truncated=True): bootstrap max_a Q(S', a).
        """
        _ = truncated  # Time-limit truncation does NOT zero out future value.
        S = self.discretizer.discretize(state)
        A = int(action)
        R = float(reward)

        if terminated:
            td_target = R
        else:
            S_prime = self.discretizer.discretize(next_state)
            td_target = R + self.gamma * float(np.max(self.Q[S_prime]))

        td_error = td_target - float(self.Q[S][A])
        self.Q[S][A] = float(self.Q[S][A]) + self.alpha * td_error
        self.visit_counts[S][A] += 1
        return float(td_error)

    def decay_epsilon(self) -> float:
        """Decay epsilon at episode end (no-op when epsilon_decay == 1.0)."""
        if self.epsilon_decay < 1.0:
            self.epsilon = max(self.epsilon_end, self.epsilon * self.epsilon_decay)
        return self.epsilon

    def get_active_slice(
        self,
        slice_key: tuple[int, int, int, int, int, int] = DEFAULT_ACTIVE_SLICE_KEY,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Extract a 2D (9 moisture bins x 6 actions) Q-value & visit slice."""
        crop_b, stage_b, temp_b, rp_b, rm_b, li_b = slice_key
        q_slice = self.Q[crop_b, stage_b, :, temp_b, rp_b, rm_b, li_b, :]
        v_slice = self.visit_counts[crop_b, stage_b, :, temp_b, rp_b, rm_b, li_b, :]
        return q_slice, v_slice

    def state_coverage(
        self,
        slice_key: tuple[int, int, int, int, int, int] = DEFAULT_ACTIVE_SLICE_KEY,
    ) -> dict[str, Any]:
        """Compute coverage statistics across all 3,888 states and the active slice."""
        total_states = self.discretizer.num_states
        total_cells = int(self.Q.size)

        has_visits = bool(np.any(self.visit_counts > 0))
        cell_visited_mask = (self.visit_counts > 0) if has_visits else (self.Q != 0.0)
        state_visited_mask = np.any(cell_visited_mask, axis=-1)

        visited_states = int(np.sum(state_visited_mask))
        visited_cells = int(np.sum(cell_visited_mask))
        nonzero_cells = int(np.sum(self.Q != 0.0))

        active_state_cells_total = visited_states * self.n_actions
        active_state_cell_pct = (
            100.0 * visited_cells / active_state_cells_total if active_state_cells_total > 0 else 0.0
        )

        q_slice, v_slice = self.get_active_slice(slice_key)
        slice_mask = (v_slice > 0) if has_visits else (q_slice != 0.0)

        return {
            "total_states": total_states,
            "total_cells": total_cells,
            "visited_states": visited_states,
            "visited_states_pct": round(100.0 * visited_states / total_states, 2),
            "visited_cells": visited_cells,
            "visited_cells_pct": round(100.0 * visited_cells / total_cells, 2),
            "nonzero_cells": nonzero_cells,
            "nonzero_cells_pct": round(100.0 * nonzero_cells / total_cells, 2),
            "active_states_cell_coverage_pct": round(active_state_cell_pct, 2),
            "active_slice_key": list(slice_key),
            "active_slice_visited_pct": round(100.0 * float(np.mean(slice_mask)), 2),
            "active_slice_nonzero_pct": round(100.0 * float(np.mean(q_slice != 0.0)), 2),
        }

    def save(self, path: str | Path, metadata: dict[str, Any] | None = None) -> Path:
        """Persist Q-table, visit counts, discretizer edges, and hyperparameters to .npz."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "n_actions": self.n_actions,
            "alpha": self.alpha,
            "gamma": self.gamma,
            "epsilon_start": self.epsilon_start,
            "epsilon_end": self.epsilon_end,
            "epsilon_decay": self.epsilon_decay,
            "epsilon": self.epsilon,
            "discretizer": self.discretizer.to_dict(),
            "metadata": metadata or {},
        }
        np.savez_compressed(
            target,
            q_table=self.q_table,
            visit_counts=self.visit_counts,
            config_json=np.array(json.dumps(payload), dtype=np.str_),
        )
        return target

    @classmethod
    def load(cls, path: str | Path, seed: int | None = None) -> QLearningAgent:
        """Load a saved Q-table from .npz with epsilon set to 0.0 for greedy inference."""
        source = Path(path)
        if not source.exists():
            raise FileNotFoundError(f"Q-table checkpoint not found: {source}")
        with np.load(source, allow_pickle=False) as data:
            q_table = np.array(data["q_table"], dtype=np.float64)
            visit_counts = (
                np.array(data["visit_counts"], dtype=np.int64)
                if "visit_counts" in data
                else np.zeros_like(q_table, dtype=np.int64)
            )
            config = json.loads(str(data["config_json"].item()))

        discretizer = StateDiscretizer.from_dict(config["discretizer"])
        expected_shape = (*discretizer.shape, int(config["n_actions"]))
        if q_table.shape != expected_shape:
            raise ValueError(
                f"Q-table shape mismatch: got {q_table.shape}, expected {expected_shape}"
            )

        agent = cls(
            n_actions=int(config["n_actions"]),
            alpha=float(config["alpha"]),
            gamma=float(config["gamma"]),
            epsilon_start=float(config["epsilon_start"]),
            epsilon_end=float(config["epsilon_end"]),
            epsilon_decay=float(config["epsilon_decay"]),
            discretizer=discretizer,
            seed=seed,
        )
        agent.q_table = q_table
        agent.visit_counts = visit_counts
        agent.epsilon = 0.0
        return agent
