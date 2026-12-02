"""Headless Tabular Q-learning training, logging, and 3-panel visualization.

Run CLI:
    python -m agriwater.training.q_learning --scenario mixed --episodes 15000 --seed 42
"""

from __future__ import annotations

import argparse
import csv
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from agriwater.agents.base_agent import BaseAgent
from agriwater.agents.q_agent import QLearningAgent
from agriwater.config import load_config
from agriwater.environment.agriwater_env import AgriWaterEnv
from agriwater.environment.weather import generate_weather

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL_PATH = ROOT / "models" / "q_table.npz"
DEFAULT_BEST_MODEL_PATH = ROOT / "models" / "q_table_best.npz"
DEFAULT_LOG_PATH = ROOT / "results" / "q_learning_training_log.csv"
DEFAULT_PLOT_PATH = ROOT / "results" / "q_learning_learning_curve.png"

MIXED_SCENARIOS: tuple[str, ...] = ("random", "dry", "stormy")
MIXED_PROBS: tuple[float, ...] = (0.50, 0.25, 0.25)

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
    title_prefix: str = "Tabular Q-Learning · Sutton & Barto 6.5",
) -> Path:
    """Save a headless 3-panel training diagnostic figure (lazy matplotlib Agg import):

    1. Learning Curve: Episode Return + Moving Average (window=100)
    2. TD Error Convergence: Mean |TD Error| + Moving Average (window=100)
    3. Q-Table Heatmap (Active Slice): 9 moisture bins x 6 actions with coverage stats
    """
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    _ = epsilons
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

    ax1.plot(
        episodes, reward_arr, color="#9ecae1", alpha=0.35, linewidth=0.8, label="Episode Return"
    )
    ax1.plot(
        episodes, ma_reward, color="#08519c", linewidth=2.0, label=f"Moving Average ({window} ep)"
    )
    ax1.set_ylabel("Episode Return")
    ax1.set_xlabel("Episode")
    ax1.set_title(f"1. Learning Curve — Episode Return ({title_prefix})")
    ax1.grid(True, linestyle="--", alpha=0.4)
    ax1.legend(loc="lower right")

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
            "3. Q-Table Heatmap (Active Slice: crop=1, stage!=2, T in [35,45]C, dry, last_irr<12.5L)\n"
            f"Global Non-Zero: {cov['nonzero_cells_pct']:.1f}% ({cov['nonzero_cells']}/{cov['total_cells']}) | "
            f"Visited States: {cov['visited_states_pct']:.1f}% ({cov['visited_states']}/{cov['total_states']}) | "
            f"Active-States Cell Coverage: {cov['active_states_cell_coverage_pct']:.1f}% | "
            f"Slice Non-Zero: {cov['active_slice_nonzero_pct']:.1f}%"
        )

        for r in range(q_slice.shape[0]):
            for c in range(q_slice.shape[1]):
                ax3.text(
                    c, r, f"{float(q_slice[r, c]):.1f}", ha="center", va="center", fontsize=8, color="black"
                )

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
    epsilon_schedule: str = "fixed",
    linear_decay_episodes: int | None = None,
    seed: int = 42,
    model_out: str | Path = DEFAULT_MODEL_PATH,
    best_model_out: str | Path | None = None,
    log_out: str | Path | None = DEFAULT_LOG_PATH,
    plot_out: str | Path | None = DEFAULT_PLOT_PATH,
    plot_title: str | None = None,
    verbose: bool = True,
    on_episode: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[QLearningAgent, list[dict[str, Any]]]:
    """Train Tabular Q-learning headless (Sutton & Barto Section 6.5) and persist outputs."""
    if scenario not in {"mixed", "dry", "stormy", "random"}:
        raise ValueError("scenario must be one of: mixed, dry, stormy, random")
    if epsilon_schedule not in {"fixed", "exponential", "linear"}:
        raise ValueError("epsilon_schedule must be one of: fixed, exponential, linear")
    if total_timesteps is not None and total_timesteps < 1:
        raise ValueError("total_timesteps must be positive")
    episode_limit = total_timesteps if total_timesteps is not None else episodes

    decay_steps = (
        linear_decay_episodes
        if linear_decay_episodes is not None
        else max(1, episode_limit // 2)
    )
    if epsilon_schedule == "linear" and decay_steps < 1:
        raise ValueError("linear_decay_episodes must be >= 1")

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

            S, _ = env.reset(seed=ep_seed, options={"crop_type": crop_type, "weather": weather})

            ep_return = 0.0
            td_abs_sum = 0.0
            steps = 0

            while True:
                A = agent.select_action(S, training=True)
                S_prime, R, terminated, truncated, _ = env.step(A)
                timesteps += 1
                budget_reached = timesteps == total_timesteps

                td_error = agent.update(S, A, R, S_prime, terminated, truncated or budget_reached)

                ep_return += float(R)
                td_abs_sum += abs(td_error)
                steps += 1
                S = S_prime

                if terminated or truncated or budget_reached:
                    break

            mean_td_error = td_abs_sum / max(1, steps)
            current_eps = agent.epsilon
            if epsilon_schedule == "linear":
                progress = min(1.0, ep / float(decay_steps))
                agent.epsilon = max(
                    epsilon_end,
                    epsilon_start - (epsilon_start - epsilon_end) * progress,
                )
            else:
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
        resolved_title = (
            plot_title
            if plot_title is not None
            else (
                f"Tabular Q-Learning with Linear ε-Decay: {epsilon_start} → {epsilon_end}"
                if epsilon_schedule == "linear"
                else "Tabular Q-Learning · Sutton & Barto 6.5"
            )
        )
        plot_learning_curve(
            rewards_hist,
            losses_hist,
            epsilons_hist,
            plot_out,
            agent=agent,
            title_prefix=resolved_title,
        )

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
            print(
                f"Saved best Q-table:   {best_model_out} (ep {best_episode}, MA100={best_ma_reward:.2f})"
            )
        if log_out is not None:
            print(f"Saved training CSV:   {log_out}")
        if plot_out is not None:
            print(f"Saved 3-panel plot:   {plot_out}")

    return agent, records


def train(agent: BaseAgent, env: AgriWaterEnv, config_path: Path | None) -> None:
    """Train a QLearningAgent on a provided env using hyperparameters from a YAML config."""
    if not isinstance(agent, QLearningAgent):
        raise TypeError("Only QLearningAgent is supported by tabular train()")
    cfg = load_config("training") if config_path is None else yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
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
    parser.add_argument(
        "--epsilon-schedule",
        choices=["fixed", "exponential", "linear"],
        default="fixed",
    )
    parser.add_argument("--linear-decay-episodes", type=int, default=None)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--model-out", type=Path, default=DEFAULT_MODEL_PATH)
    parser.add_argument("--best-model-out", type=Path, default=DEFAULT_BEST_MODEL_PATH)
    parser.add_argument("--log-out", type=Path, default=DEFAULT_LOG_PATH)
    parser.add_argument("--plot-out", type=Path, default=DEFAULT_PLOT_PATH)
    parser.add_argument("--plot-title", type=str, default=None)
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
        epsilon_schedule=args.epsilon_schedule,
        linear_decay_episodes=args.linear_decay_episodes,
        seed=args.seed,
        model_out=args.model_out,
        best_model_out=args.best_model_out,
        log_out=args.log_out,
        plot_out=args.plot_out,
        plot_title=args.plot_title,
    )


if __name__ == "__main__":
    main()
