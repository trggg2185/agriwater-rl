"""Kiểm tra SARSA bám đúng mã giả Sutton & Barto (Section 6.4, p. 130)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from agriwater.agents.q_agent import QLearningAgent
from agriwater.agents.sarsa_agent import SarsaAgent
from agriwater.training.sarsa import train_sarsa


def _state(moisture: float) -> np.ndarray:
    # crop=1, stage=0, temperature/rain/last irrigation thấp
    return np.array([1 / 3, 0.0, moisture, 0.9, 0.1, 0.1, 0.0], dtype=np.float32)


def test_update_bootstraps_with_chosen_next_action_not_max() -> None:
    agent = SarsaAgent(alpha=0.5, gamma=0.9, seed=0)
    s, s_next = _state(0.45), _state(0.55)
    agent.Q[agent.discretizer.discretize(s_next)][:] = [0.0, 10.0, 0.0, 0.0, 0.0, 0.0]

    # A' = 0 có Q = 0 → target = R + γ·0 = 1, dù max_a Q(S', a) = 10.
    td = agent.update(s, 2, 1.0, s_next, 0, terminated=False)
    assert td == pytest.approx(1.0)
    assert agent.Q[agent.discretizer.discretize(s)][2] == pytest.approx(0.5)

    # A' = 1 → target = 1 + 0.9·10 = 10; Q mới = 0.5 + 0.5·(10 − 0.5)
    agent.update(s, 2, 1.0, s_next, 1, terminated=False)
    assert agent.Q[agent.discretizer.discretize(s)][2] == pytest.approx(5.25)


def test_terminal_transition_uses_q_terminal_zero() -> None:
    agent = SarsaAgent(alpha=1.0, gamma=0.99, seed=0)
    s, s_dead = _state(0.25), _state(0.02)
    agent.Q[agent.discretizer.discretize(s_dead)][:] = 99.0
    agent.update(s, 0, -100.0, s_dead, None, terminated=True)
    assert agent.Q[agent.discretizer.discretize(s)][0] == pytest.approx(-100.0)


def test_non_terminal_update_requires_next_action() -> None:
    agent = SarsaAgent(seed=0)
    with pytest.raises(ValueError):
        agent.update(_state(0.4), 0, 0.0, _state(0.5), None, terminated=False)


def test_sarsa_differs_from_q_learning_on_same_transition() -> None:
    sarsa, qlearn = SarsaAgent(alpha=1.0, gamma=1.0), QLearningAgent(alpha=1.0, gamma=1.0)
    s, s_next = _state(0.45), _state(0.55)
    for agent in (sarsa, qlearn):
        agent.Q[agent.discretizer.discretize(s_next)][:] = [0, 4, 0, 0, 0, 0]
    sarsa.update(s, 0, 0.0, s_next, 0, terminated=False)
    qlearn.update(s, 0, 0.0, s_next, terminated=False)
    assert sarsa.Q[sarsa.discretizer.discretize(s)][0] == 0.0
    assert qlearn.Q[qlearn.discretizer.discretize(s)][0] == 4.0


def test_train_sarsa_is_reproducible_and_roundtrips(tmp_path: Path) -> None:
    kwargs = dict(scenario="dry", episodes=20, seed=7, log_out=None, plot_out=None, verbose=False)
    a1, r1 = train_sarsa(model_out=tmp_path / "a.npz", **kwargs)
    a2, r2 = train_sarsa(model_out=tmp_path / "b.npz", **kwargs)
    assert r1 == r2
    assert len(r1) == 20
    assert np.array_equal(a1.q_table, a2.q_table)
    assert np.any(a1.q_table != 0.0)

    loaded = SarsaAgent.load(tmp_path / "a.npz")
    assert isinstance(loaded, SarsaAgent)
    assert loaded.epsilon == 0.0
    assert np.array_equal(loaded.q_table, a1.q_table)


def test_train_sarsa_respects_timestep_budget() -> None:
    _, records = train_sarsa(
        scenario="random",
        total_timesteps=75,
        seed=1,
        model_out=None,
        log_out=None,
        plot_out=None,
        verbose=False,
    )
    assert sum(r["steps"] for r in records) == 75


def test_dashboard_training_config_decays_epsilon() -> None:
    """Dashboard gửi ε ban đầu = 1; nếu ε không giảm, SARSA chỉ học chính sách ngẫu nhiên."""
    from agriwater.config import load_config

    cfg = load_config("training")["sarsa"]
    assert cfg["epsilon_decay"] < 1.0
    assert cfg["epsilon_end"] < 0.5
    agent, _ = train_sarsa(
        scenario="dry",
        total_timesteps=600,
        epsilon_start=1.0,
        epsilon_end=cfg["epsilon_end"],
        epsilon_decay=cfg["epsilon_decay"],
        seed=3,
        model_out=None,
        log_out=None,
        plot_out=None,
        verbose=False,
    )
    assert agent.epsilon < 1.0
