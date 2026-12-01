"""Tabular Q-Learning (Off-Policy TD Control) for AgriWater-RL.

Faithfully implements Sutton & Barto (Section 6.5, p. 131) in a single
self-contained module while preserving the AgriWater-RL BaseAgent, API, and
checkpoint contracts:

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

import argparse
import csv
import json
import time
from collections.abc import Callable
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

# --------------------------------------------------------------------------- #
# Paths & Domain-Aligned Discretization Edges
# --------------------------------------------------------------------------- #
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL_PATH = ROOT / "models" / "q_table.npz"
DEFAULT_LOG_PATH = ROOT / "results" / "q_learning_training_log.csv"
DEFAULT_PLOT_PATH = ROOT / "results" / "q_learning_learning_curve.png"

MIXED_SCENARIOS: tuple[str, ...] = ("random", "dry", "stormy")
MIXED_PROBS: tuple[float, ...] = (0.50, 0.25, 0.25)

DEFAULT_MOISTURE_EDGES: tuple[float, ...] = (0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.75, 0.85)
DEFAULT_TEMPERATURE_EDGES: tuple[float, ...] = (1.0 / 3.0, 2.0 / 3.0)
DEFAULT_RAIN_PROB_EDGES: tuple[float, ...] = (0.35, 0.70)
DEFAULT_RAIN_MM_EDGES: tuple[float, ...] = (0.30, 0.60)
DEFAULT_LAST_IRRIGATION_EDGES: tuple[float, ...] = (0.50,)

MOISTURE_BIN_LABELS: tuple[str, ...] = (
    "<0.20 (Stress)",
    "0.20-0.30",
    "0.30-0.40",
    "0.40-0.50",
    "0.50-0.60 (Ideal)",
    "0.60-0.70 (Waste)",
    "0.70-0.75",
    "0.75-0.85",
    ">=0.85 (Stress)",
)
ACTION_LABELS: tuple[str, ...] = ("0 L", "5 L", "10 L", "15 L", "20 L", "25 L")

# Representative operational slice for Q-table heatmap:
# crop=1, stage in {0,1,3} (bin 0), hot/dry T in [35,45]C (bin 2),
# low rain prob <0.35 (bin 0), low rain <15mm (bin 0), last_irr <12.5L (bin 0).
DEFAULT_ACTIVE_SLICE_KEY: tuple[int, int, int, int, int, int] = (1, 0, 2, 0, 0, 0)


# --------------------------------------------------------------------------- #
# 1. State Discretizer (7D Continuous/Discrete -> 3,888 Discrete States)
# --------------------------------------------------------------------------- #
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

        # Compare in float32 to match reward.py / agriwater_env.py threshold semantics.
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


# --------------------------------------------------------------------------- #
# 2. Tabular Q-Learning Agent (Sutton & Barto, Section 6.5, p. 131)
# --------------------------------------------------------------------------- #
class QLearningAgent(BaseAgent):
    """Off-policy TD(0) Tabular Q-learning agent.

    Defaults to fixed small epsilon = 0.1 (epsilon_decay = 1.0) matching
    Sutton & Barto Section 6.5 verbatim, while still supporting optional
    exponential epsilon decay for backward compatibility with API/tests.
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
        self.epsilon_end = float(min(epsilon_start, epsilon_end)) if epsilon_decay == 1.0 else float(epsilon_end)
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

        Distinguishes Gymnasium termination semantics:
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
        """Extract a 2D (9 moisture bins x 6 actions) Q-value & visit slice for inspection."""
        crop_b, stage_b, temp_b, rp_b, rm_b, li_b = slice_key
        q_slice = self.Q[crop_b, stage_b, :, temp_b, rp_b, rm_b, li_b, :]
        v_slice = self.visit_counts[crop_b, stage_b, :, temp_b, rp_b, rm_b, li_b, :]
        return q_slice, v_slice

    def state_coverage(
        self,
        slice_key: tuple[int, int, int, int, int, int] = DEFAULT_ACTIVE_SLICE_KEY,
    ) -> dict[str, Any]:
        """Compute coverage statistics across all 3,888 states and the active operational slice."""
        total_states = self.discretizer.num_states
        total_cells = int(self.Q.size)

        has_visits = bool(np.any(self.visit_counts > 0))
        cell_visited_mask = (self.visit_counts > 0) if has_visits else (self.Q != 0.0)
        state_visited_mask = np.any(cell_visited_mask, axis=-1)

        visited_states = int(np.sum(state_visited_mask))
        visited_cells = int(np.sum(cell_visited_mask))
        nonzero_cells = int(np.sum(self.Q != 0.0))

        # Active operational states: states actually visited at least once during interaction.
        active_state_cells_total = visited_states * self.n_actions
        active_state_cells_visited = visited_cells
        active_state_cell_pct = (
            100.0 * active_state_cells_visited / active_state_cells_total
            if active_state_cells_total > 0
            else 0.0
        )

        # Representative 9x6 heatmap slice coverage.
        q_slice, v_slice = self.get_active_slice(slice_key)
        slice_mask = (v_slice > 0) if has_visits else (q_slice != 0.0)
        slice_visited_pct = 100.0 * float(np.mean(slice_mask))
        slice_nonzero_pct = 100.0 * float(np.mean(q_slice != 0.0))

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
            "active_slice_visited_pct": round(slice_visited_pct, 2),
            "active_slice_nonzero_pct": round(slice_nonzero_pct, 2),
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


# --------------------------------------------------------------------------- #
# 3. Training Loop, Logging & 3-Panel Visualization (Lazy matplotlib import)
# --------------------------------------------------------------------------- #
def _moving_average(values: np.ndarray, window: int = 100) -> np.ndarray:
    if values.size == 0:
        return values
    effective = min(window, values.size)
    cumsum = np.cumsum(np.insert(values, 0, 0.0))
    ma = (cumsum[effective:] - cumsum[:-effective]) / float(effective)
    prefix = np.array(
        [float(np.mean(values[: i + 1])) for i in range(effective - 1)], dtype=np.float64
    )
    return np.concatenate([prefix, ma])


def plot_learning_curve(
    rewards: list[float],
    losses: list[float],
    epsilons: list[float],
    output_path: str | Path,
    window: int = 100,
    agent: QLearningAgent | None = None,
) -> Path:
    """Save a headless 3-panel training diagnostic figure (lazy matplotlib Agg import):

    1. Learning Curve: Episode Return + Moving Average (window=100)
    2. TD Error Convergence: Mean |TD Error| + Moving Average (window=100)
    3. Q-Table Heatmap (Active Slice): 9 moisture bins x 6 actions with coverage stats
    """
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    _ = epsilons  # Kept in signature for backward compatibility.
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    episodes = np.arange(1, len(rewards) + 1)
    reward_arr = np.asarray(rewards, dtype=np.float64)
    loss_arr = np.asarray(losses, dtype=np.float64)
    ma_reward = _moving_average(reward_arr, window=window)
    ma_loss = _moving_average(loss_arr, window=window)

    has_heatmap = agent is not None
    if has_heatmap:
        fig, (ax1, ax2, ax3) = plt.subplots(
            3, 1, figsize=(11, 12.5), gridspec_kw={"height_ratios": [1.3, 1.0, 1.6]}
        )
    else:
        fig, (ax1, ax2) = plt.subplots(
            2, 1, figsize=(10, 7), sharex=True, gridspec_kw={"height_ratios": [1.5, 1.0]}
        )

    # Panel 1: Learning Curve (Episode Return + MA 100)
    ax1.plot(
        episodes, reward_arr, color="#9ecae1", alpha=0.35, linewidth=0.8, label="Episode Return"
    )
    ax1.plot(
        episodes, ma_reward, color="#08519c", linewidth=2.0, label=f"Moving Average ({window} ep)"
    )
    ax1.set_ylabel("Episode Return")
    ax1.set_xlabel("Episode")
    ax1.set_title("1. Learning Curve — Episode Return (Tabular Q-Learning · Sutton & Barto 6.5)")
    ax1.grid(True, linestyle="--", alpha=0.4)
    ax1.legend(loc="lower right")

    # Panel 2: TD Error Convergence (Mean |TD Error| + MA 100)
    ax2.plot(
        episodes, loss_arr, color="#fdae6b", alpha=0.35, linewidth=0.8, label="Mean |TD Error|"
    )
    ax2.plot(
        episodes, ma_loss, color="#d94801", linewidth=2.0, label=f"Moving Average ({window} ep)"
    )
    ax2.set_xlabel("Episode")
    ax2.set_ylabel("Mean |TD Error|")
    ax2.set_title("2. TD Error Convergence — Bellman Residual")
    ax2.grid(True, linestyle="--", alpha=0.4)
    ax2.legend(loc="upper right")

    # Panel 3: Q-Table Heatmap (Active Operational Slice: 9 moisture bins x 6 actions)
    if has_heatmap and agent is not None:
        cov = agent.state_coverage()
        q_slice, _ = agent.get_active_slice()
        im = ax3.imshow(q_slice, cmap="RdYlGn", aspect="auto")
        cbar = fig.colorbar(im, ax=ax3, pad=0.02)
        cbar.set_label("Q(S, A)")

        ax3.set_xticks(np.arange(len(ACTION_LABELS)))
        ax3.set_xticklabels(ACTION_LABELS)
        ax3.set_yticks(np.arange(len(MOISTURE_BIN_LABELS)))
        ax3.set_yticklabels(MOISTURE_BIN_LABELS)
        ax3.set_xlabel("Action A (Irrigation Volume)")
        ax3.set_ylabel("Soil Moisture Bin")
        ax3.set_title(
            "3. Q-Table Heatmap (Active Slice: crop=1, stage≠2, T∈[35,45]°C, dry, last_irr<12.5L)\n"
            f"Global Non-Zero: {cov['nonzero_cells_pct']:.1f}% ({cov['nonzero_cells']}/{cov['total_cells']}) | "
            f"Visited States: {cov['visited_states_pct']:.1f}% ({cov['visited_states']}/{cov['total_states']}) | "
            f"Active-States Cell Coverage: {cov['active_states_cell_coverage_pct']:.1f}% | "
            f"Slice Non-Zero: {cov['active_slice_nonzero_pct']:.1f}%"
        )

        # Annotate Q-values in each cell for clear inspection.
        vmin, vmax = float(np.min(q_slice)), float(np.max(q_slice))
        mid = 0.5 * (vmin + vmax)
        for r in range(q_slice.shape[0]):
            for c in range(q_slice.shape[1]):
                val = float(q_slice[r, c])
                txt_color = "black" if abs(val - mid) < 0.35 * max(1e-6, vmax - vmin) else "black"
                ax3.text(c, r, f"{val:.1f}", ha="center", va="center", fontsize=8, color=txt_color)

    fig.tight_layout()
    fig.savefig(target, dpi=150)
    plt.close(fig)
    return target


def save_training_log(records: list[dict[str, Any]], output_path: str | Path) -> Path:
    """Write training log CSV compatible with Web UI ResearchWorkspace trainingLog()."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["episode", "reward", "loss", "epsilon", "steps", "scenario", "crop_type"]
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(records)
    return target


def train_q_learning(
    *,
    scenario: str = "mixed",
    episodes: int = 15000,
    total_timesteps: int | None = None,
    alpha: float = 0.1,
    gamma: float = 0.99,
    epsilon_start: float = 0.1,
    epsilon_end: float = 0.05,
    epsilon_decay: float = 1.0,
    seed: int = 42,
    model_out: str | Path = DEFAULT_MODEL_PATH,
    best_model_out: str | Path | None = None,
    log_out: str | Path | None = DEFAULT_LOG_PATH,
    plot_out: str | Path | None = DEFAULT_PLOT_PATH,
    verbose: bool = True,
    on_episode: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[QLearningAgent, list[dict[str, Any]]]:
    """Train Tabular Q-learning headless (Sutton & Barto Section 6.5) and persist outputs."""
    from agriwater.config import load_config
    from agriwater.environment.agriwater_env import AgriWaterEnv
    from agriwater.environment.weather import generate_weather

    if scenario not in {"mixed", "dry", "stormy", "random"}:
        raise ValueError("scenario must be one of: mixed, dry, stormy, random")
    if total_timesteps is not None and total_timesteps < 1:
        raise ValueError("total_timesteps must be positive")
    episode_limit = total_timesteps if total_timesteps is not None else episodes

    rng = np.random.default_rng(seed)
    agent = QLearningAgent(
        n_actions=6,
        alpha=alpha,
        gamma=gamma,
        epsilon_start=epsilon_start,
        epsilon_end=epsilon_end,
        epsilon_decay=epsilon_decay,
        seed=seed,
    )

    env_config = load_config("environment")
    scenarios_config = load_config("scenarios")
    max_days = int(env_config["max_days"])

    scenario_list = MIXED_SCENARIOS if scenario == "mixed" else (scenario,)
    envs = {
        sc: AgriWaterEnv(scenario=sc, max_days=max_days, render_mode=None, config=env_config)
        for sc in scenario_list
    }

    records: list[dict[str, Any]] = []
    rewards_hist: list[float] = []
    losses_hist: list[float] = []
    epsilons_hist: list[float] = []

    best_ma_reward = float("-inf")
    best_episode = 0
    best_q_table: np.ndarray | None = None
    best_visit_counts: np.ndarray | None = None

    start_time = time.perf_counter()
    timesteps = 0
    try:
        # Loop for each episode:
        for ep in range(1, episode_limit + 1):
            ep_scenario = (
                str(rng.choice(MIXED_SCENARIOS, p=MIXED_PROBS))
                if scenario == "mixed"
                else scenario
            )
            env = envs[ep_scenario]

            ep_seed = int(rng.integers(0, 2**31 - 1))
            weather_seed = int(rng.integers(0, 2**31 - 1))
            crop_type = int(rng.integers(0, 4))
            weather = generate_weather(
                ep_scenario, max_days + 1, seed=weather_seed, ranges=scenarios_config[ep_scenario]
            )

            # Initialize S
            S, _ = env.reset(seed=ep_seed, options={"crop_type": crop_type, "weather": weather})

            ep_return = 0.0
            td_abs_sum = 0.0
            steps = 0

            # Loop for each step of episode:
            while True:
                # Choose A from S using policy derived from Q (epsilon-greedy)
                A = agent.select_action(S, training=True)
                # Take action A, observe R, S'
                S_prime, R, terminated, truncated, _ = env.step(A)
                timesteps += 1
                budget_reached = timesteps == total_timesteps

                # Q(S, A) <- Q(S, A) + alpha * [R + gamma * max_a Q(S', a) - Q(S, A)]
                td_error = agent.update(S, A, R, S_prime, terminated, truncated or budget_reached)

                ep_return += float(R)
                td_abs_sum += abs(td_error)
                steps += 1
                # S <- S'
                S = S_prime

                # until S is terminal (or episode time limit reached)
                if terminated or truncated or budget_reached:
                    break

            mean_td_error = td_abs_sum / max(1, steps)
            current_eps = agent.epsilon
            agent.decay_epsilon()

            rewards_hist.append(ep_return)
            losses_hist.append(mean_td_error)
            epsilons_hist.append(current_eps)
            records.append(
                {
                    "episode": ep,
                    "reward": round(ep_return, 4),
                    "loss": round(mean_td_error, 6),
                    "epsilon": round(current_eps, 6),
                    "steps": steps,
                    "scenario": ep_scenario,
                    "crop_type": crop_type,
                }
            )

            # Track best Q-table by 100-episode moving average return.
            if ep >= min(100, episode_limit):
                ma100 = float(np.mean(rewards_hist[-100:]))
                if ma100 > best_ma_reward:
                    best_ma_reward = ma100
                    best_episode = ep
                    best_q_table = agent.q_table.copy()
                    best_visit_counts = agent.visit_counts.copy()

            if on_episode is not None:
                on_episode(records[-1])

            if verbose and (
                ep == 1 or ep % max(1, episode_limit // 10) == 0 or ep == episode_limit
            ):
                recent_avg = float(np.mean(rewards_hist[-100:]))
                print(
                    f"[Ep {ep:>6}/{episode_limit}] avg100_return={recent_avg:7.2f} | "
                    f"ep_return={ep_return:7.2f} | mean_|td|={mean_td_error:6.3f} | eps={current_eps:.4f}",
                    flush=True,
                )

            if budget_reached:
                break
    finally:
        for env in envs.values():
            env.close()

    elapsed = time.perf_counter() - start_time
    coverage = agent.state_coverage()

    meta = {
        "scenario": scenario,
        "episodes": len(records),
        "timesteps": timesteps,
        "seed": seed,
        "elapsed_seconds": round(elapsed, 3),
        "best_episode": best_episode,
        "best_ma100_return": round(best_ma_reward, 4) if best_episode > 0 else None,
        "coverage": coverage,
    }
    agent.save(model_out, metadata=meta)

    if best_model_out is not None and best_q_table is not None:
        best_agent = QLearningAgent(
            n_actions=agent.n_actions,
            alpha=agent.alpha,
            gamma=agent.gamma,
            epsilon_start=agent.epsilon_start,
            epsilon_end=agent.epsilon_end,
            epsilon_decay=agent.epsilon_decay,
            discretizer=agent.discretizer,
            seed=seed,
        )
        best_agent.q_table = best_q_table
        if best_visit_counts is not None:
            best_agent.visit_counts = best_visit_counts
        best_agent.save(best_model_out, metadata={**meta, "checkpoint_kind": "best_ma100"})

    if log_out is not None:
        save_training_log(records, log_out)
    if plot_out is not None:
        plot_learning_curve(rewards_hist, losses_hist, epsilons_hist, plot_out, agent=agent)

    if verbose:
        print(
            f"\nDone in {elapsed:.2f}s | Episodes={len(records)} | Timesteps={timesteps}\n"
            f"Global Coverage (3,888 states / 23,328 cells): "
            f"visited_states={coverage['visited_states_pct']:.1f}% ({coverage['visited_states']}/{coverage['total_states']}), "
            f"visited_cells={coverage['visited_cells_pct']:.1f}% ({coverage['visited_cells']}/{coverage['total_cells']}), "
            f"non_zero={coverage['nonzero_cells_pct']:.1f}%\n"
            f"Active Coverage: "
            f"visited_states_cells={coverage['active_states_cell_coverage_pct']:.1f}%, "
            f"heatmap_slice_visited={coverage['active_slice_visited_pct']:.1f}%, "
            f"heatmap_slice_nonzero={coverage['active_slice_nonzero_pct']:.1f}%"
        )
        print(f"Saved final Q-table:  {model_out}")
        if best_model_out is not None and best_q_table is not None:
            print(f"Saved best Q-table:   {best_model_out} (ep {best_episode}, MA100={best_ma_reward:.2f})")
        if log_out is not None:
            print(f"Saved training CSV:   {log_out}")
        if plot_out is not None:
            print(f"Saved 3-panel plot:   {plot_out}")

    return agent, records


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Train Tabular Q-learning (Sutton & Barto 6.5) for AgriWater-RL."
    )
    parser.add_argument("--scenario", choices=["mixed", "dry", "stormy", "random"], default="mixed")
    parser.add_argument("--episodes", type=int, default=15000)
    parser.add_argument("--alpha", type=float, default=0.1)
    parser.add_argument("--gamma", type=float, default=0.99)
    parser.add_argument("--epsilon", "--epsilon-start", dest="epsilon_start", type=float, default=0.1)
    parser.add_argument("--epsilon-end", type=float, default=0.05)
    parser.add_argument("--epsilon-decay", type=float, default=1.0)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--model-out", type=Path, default=DEFAULT_MODEL_PATH)
    parser.add_argument(
        "--best-model-out",
        type=Path,
        default=ROOT / "models" / "q_table_best.npz",
    )
    parser.add_argument("--log-out", type=Path, default=DEFAULT_LOG_PATH)
    parser.add_argument("--plot-out", type=Path, default=DEFAULT_PLOT_PATH)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    train_q_learning(
        scenario=args.scenario,
        episodes=args.episodes,
        alpha=args.alpha,
        gamma=args.gamma,
        epsilon_start=args.epsilon_start,
        epsilon_end=args.epsilon_end,
        epsilon_decay=args.epsilon_decay,
        seed=args.seed,
        model_out=args.model_out,
        best_model_out=args.best_model_out,
        log_out=args.log_out,
        plot_out=args.plot_out,
    )


if __name__ == "__main__":
    main()
