"""Huấn luyện Tabular SARSA (Sutton & Barto, Section 6.4, p. 130) không giao diện.

Chạy CLI:
    python -m agriwater.training.sarsa --scenario mixed --episodes 5000 --seed 42

Vòng lặp bên dưới bám từng dòng mã giả gốc (xem agriwater/agents/sarsa_agent.py).
"""

from __future__ import annotations

import argparse
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from agriwater.agents.sarsa_agent import SarsaAgent
from agriwater.config import load_config
from agriwater.environment.agriwater_env import AgriWaterEnv
from agriwater.environment.weather import generate_weather
from agriwater.training.q_learning import (
    MIXED_PROBS,
    MIXED_SCENARIOS,
    plot_learning_curve,
    save_training_log,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL_PATH = ROOT / "models" / "sarsa_q_table.npz"
DEFAULT_LOG_PATH = ROOT / "results" / "sarsa_training_log.csv"
DEFAULT_PLOT_PATH = ROOT / "results" / "sarsa_learning_curve.png"


def train_sarsa(
    *,
    scenario: str = "mixed",
    episodes: int = 5000,
    total_timesteps: int | None = None,
    alpha: float = 0.1,
    gamma: float = 0.99,
    epsilon_start: float = 0.1,
    epsilon_end: float = 0.05,
    epsilon_decay: float = 1.0,
    seed: int = 42,
    model_out: str | Path | None = DEFAULT_MODEL_PATH,
    log_out: str | Path | None = DEFAULT_LOG_PATH,
    plot_out: str | Path | None = DEFAULT_PLOT_PATH,
    verbose: bool = True,
    on_episode: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[SarsaAgent, list[dict[str, Any]]]:
    """Train Tabular SARSA and persist checkpoint, CSV log and learning-curve plot."""
    if scenario not in {"mixed", "dry", "stormy", "random"}:
        raise ValueError("scenario must be one of: mixed, dry, stormy, random")
    if total_timesteps is not None and total_timesteps < 1:
        raise ValueError("total_timesteps must be positive")
    episode_limit = total_timesteps if total_timesteps is not None else episodes
    if episode_limit < 1:
        raise ValueError("episodes must be positive")

    rng = np.random.default_rng(seed)

    # Algorithm parameters: step size alpha in (0, 1], small epsilon > 0
    # Initialize Q(s, a) arbitrarily except Q(terminal, .) = 0  -> Q-table = 0
    agent = SarsaAgent(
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
    timesteps = 0
    budget_reached = False
    start_time = time.perf_counter()
    try:
        # Loop for each episode:
        for ep in range(1, episode_limit + 1):
            ep_scenario = (
                str(rng.choice(MIXED_SCENARIOS, p=MIXED_PROBS)) if scenario == "mixed" else scenario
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
            # Choose A from S using policy derived from Q (epsilon-greedy)
            A = agent.select_action(S, training=True)

            ep_return = 0.0
            td_abs_sum = 0.0
            steps = 0
            current_eps = agent.epsilon

            # Loop for each step of episode:
            while True:
                # Take action A, observe R, S'
                S_prime, R, terminated, truncated, _ = env.step(A)
                timesteps += 1
                budget_reached = timesteps == total_timesteps

                # Choose A' from S' using policy derived from Q (epsilon-greedy)
                A_prime = None if terminated else agent.select_action(S_prime, training=True)

                # Q(S, A) <- Q(S, A) + alpha [R + gamma Q(S', A') - Q(S, A)]
                td_error = agent.update(S, A, R, S_prime, A_prime, terminated)

                ep_return += float(R)
                td_abs_sum += abs(td_error)
                steps += 1

                # S <- S'; A <- A'
                S, A = S_prime, A_prime

                # until S is terminal (hoặc hết max_days / hết ngân sách bước)
                if terminated or truncated or budget_reached:
                    break

            agent.decay_epsilon()
            mean_td_error = td_abs_sum / max(1, steps)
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
            if on_episode is not None:
                on_episode(records[-1])
            if verbose and (
                ep == 1 or ep % max(1, episode_limit // 10) == 0 or ep == episode_limit
            ):
                print(
                    f"[SARSA ep {ep:>6}/{episode_limit}] "
                    f"avg100_return={float(np.mean(rewards_hist[-100:])):7.2f} | "
                    f"ep_return={ep_return:7.2f} | mean_|td|={mean_td_error:6.3f} | "
                    f"eps={current_eps:.4f}",
                    flush=True,
                )
            if budget_reached:
                break
    finally:
        for env in envs.values():
            env.close()

    meta = {
        "algorithm": "sarsa",
        "reference": "Sutton & Barto 2nd ed., Section 6.4, p. 130",
        "scenario": scenario,
        "episodes": len(records),
        "timesteps": timesteps,
        "seed": seed,
        "elapsed_seconds": round(time.perf_counter() - start_time, 3),
        "coverage": agent.state_coverage(),
    }
    if model_out is not None:
        agent.save(model_out, metadata=meta)
    if log_out is not None:
        save_training_log(records, log_out)
    if plot_out is not None:
        plot_learning_curve(
            rewards_hist,
            losses_hist,
            epsilons_hist,
            plot_out,
            agent=agent,
            title_prefix="Tabular SARSA · Sutton & Barto 6.4",
        )
    if verbose:
        print(f"\nXong {len(records)} episodes, {timesteps} bước, {meta['elapsed_seconds']} giây.")
        if model_out is not None:
            print(f"Đã lưu Q-table SARSA: {model_out}")
        if log_out is not None:
            print(f"Đã lưu CSV huấn luyện: {log_out}")
        if plot_out is not None:
            print(f"Đã lưu biểu đồ: {plot_out}")
    return agent, records


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Train Tabular SARSA (Sutton & Barto 6.4) for AgriWater-RL."
    )
    parser.add_argument("--scenario", choices=["mixed", "dry", "stormy", "random"], default="mixed")
    parser.add_argument("--episodes", type=int, default=5000)
    parser.add_argument("--alpha", type=float, default=0.1)
    parser.add_argument("--gamma", type=float, default=0.99)
    parser.add_argument("--epsilon", dest="epsilon_start", type=float, default=0.1)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--model-out", type=Path, default=DEFAULT_MODEL_PATH)
    parser.add_argument("--log-out", type=Path, default=DEFAULT_LOG_PATH)
    parser.add_argument("--plot-out", type=Path, default=DEFAULT_PLOT_PATH)
    parser.add_argument(
        "--no-plot", action="store_true", help="Bỏ vẽ biểu đồ (container API không có matplotlib)"
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    train_sarsa(
        scenario=args.scenario,
        episodes=args.episodes,
        alpha=args.alpha,
        gamma=args.gamma,
        epsilon_start=args.epsilon_start,
        epsilon_end=args.epsilon_start,
        seed=args.seed,
        model_out=args.model_out,
        log_out=args.log_out,
        plot_out=None if args.no_plot else args.plot_out,
    )


if __name__ == "__main__":
    main()
