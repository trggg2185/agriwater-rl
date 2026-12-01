"""Thin CLI & API entry point delegating to `agriwater.agents.q_agent`.

Preserves backward compatibility for `agriwater.api.training` and CLI calls:
    python -m agriwater.training.q_learning
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import yaml

from agriwater.agents.base_agent import BaseAgent
from agriwater.agents.q_agent import (
    DEFAULT_LOG_PATH,
    DEFAULT_MODEL_PATH,
    DEFAULT_PLOT_PATH,
    MIXED_PROBS,
    MIXED_SCENARIOS,
    QLearningAgent,
    build_parser,
    main,
    plot_learning_curve,
    save_training_log,
    train_q_learning,
)
from agriwater.environment.agriwater_env import AgriWaterEnv

__all__ = [
    "DEFAULT_LOG_PATH",
    "DEFAULT_MODEL_PATH",
    "DEFAULT_PLOT_PATH",
    "MIXED_PROBS",
    "MIXED_SCENARIOS",
    "build_parser",
    "main",
    "plot_learning_curve",
    "save_training_log",
    "train",
    "train_q_learning",
]


def train(agent: BaseAgent, env: AgriWaterEnv, config_path: Path | None) -> None:
    """Train a QLearningAgent on a provided env using hyperparameters from a YAML config."""
    if not isinstance(agent, QLearningAgent):
        raise TypeError("Only QLearningAgent is supported by tabular train()")
    if config_path is None:
        from agriwater.config import load_config

        cfg = load_config("training")
    else:
        cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    q_cfg = cfg.get("q_learning", {})
    episodes = int(q_cfg.get("episodes", 1000))
    seed = int(cfg.get("seed", 42))
    rng = np.random.default_rng(seed)

    for _ in range(episodes):
        ep_seed = int(rng.integers(0, 2**31 - 1))
        crop_type = int(rng.integers(0, 4))
        S, _ = env.reset(seed=ep_seed, options={"crop_type": crop_type})
        while True:
            A = agent.select_action(S, training=True)
            S_prime, R, terminated, truncated, _ = env.step(A)
            agent.update(S, A, R, S_prime, terminated, truncated)
            S = S_prime
            if terminated or truncated:
                break
        agent.decay_epsilon()


if __name__ == "__main__":
    main()
