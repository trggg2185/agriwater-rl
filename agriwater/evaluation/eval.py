"""Evaluate trained Tabular Q-learning (epsilon=0) against Baseline and Random policies.

All policies are evaluated on identical pre-generated weather sequences and initial
conditions per episode across dry, stormy, and random scenarios.
"""

from __future__ import annotations

import argparse
import csv
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from agriwater.agents.q_agent import QLearningAgent
from agriwater.api import runtime
from agriwater.environment.agriwater_env import AgriWaterEnv
from agriwater.environment.weather import generate_weather

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL_PATH = ROOT / "models" / "q_table.npz"
DEFAULT_CSV_OUT = ROOT / "results" / "q_learning_eval_comparison.csv"
DEFAULT_PLOT_OUT = ROOT / "results" / "q_learning_eval_comparison.png"
SCENARIOS: tuple[str, ...] = ("dry", "stormy", "random")


def _run_episode(
    env: AgriWaterEnv,
    policy_fn: Callable[[np.ndarray], int],
    *,
    seed: int,
    crop_type: int,
    weather: list[dict[str, float]],
) -> dict[str, Any]:
    state, _ = env.reset(seed=seed, options={"crop_type": crop_type, "weather": weather})
    total_reward = 0.0
    total_water = 0.0
    ideal_days = 0
    stress_days = 0
    steps = 0
    survived = True

    while True:
        action = int(policy_fn(state))
        next_state, reward, terminated, truncated, info = env.step(action)
        total_reward += float(reward)
        total_water += float(info["water_used_liters"])
        ideal_days += int(bool(info["is_ideal"]))
        stress_days += int(bool(info["is_stressed"]))
        steps += 1
        state = next_state
        if terminated or truncated:
            survived = not bool(terminated)
            break

    return {
        "reward": total_reward,
        "water_liters": total_water,
        "ideal_ratio": ideal_days / max(1, steps),
        "stress_days": stress_days,
        "steps": steps,
        "survived": survived,
    }


def evaluate_policies(
    *,
    model_path: str | Path = DEFAULT_MODEL_PATH,
    model_label: str = "Q-Learning",
    extra_models: list[tuple[str, str | Path]] | None = None,
    episodes: int = 100,
    seed: int = 1000,
    csv_out: str | Path = DEFAULT_CSV_OUT,
    plot_out: str | Path = DEFAULT_PLOT_OUT,
    verbose: bool = True,
) -> list[dict[str, Any]]:
    """Run paired evaluation of Q-Learning (eps=0), Baseline, and Random across all 3 scenarios."""
    q_agent = QLearningAgent.load(model_path, seed=seed)
    q_agent.epsilon = 0.0  # Explicitly enforce greedy evaluation (epsilon = 0).
    coverage = q_agent.state_coverage()

    loaded_extras: list[tuple[str, QLearningAgent]] = []
    for label, extra_path in extra_models or []:
        extra_agent = QLearningAgent.load(extra_path, seed=seed)
        extra_agent.epsilon = 0.0
        loaded_extras.append((label, extra_agent))

    summary_rows: list[dict[str, Any]] = []

    for scenario in SCENARIOS:
        env = AgriWaterEnv(scenario=scenario, render_mode=None)
        max_days = env.max_days
        random_rng = np.random.default_rng(seed + sum(ord(c) for c in scenario))

        policies: dict[str, Callable[[np.ndarray], int]] = {
            model_label: lambda obs, ag=q_agent: ag.select_action(obs, training=False),
        }
        for label, extra_agent in loaded_extras:
            policies[label] = lambda obs, ag=extra_agent: ag.select_action(obs, training=False)
        policies["Baseline"] = runtime.baseline_action
        policies["Random"] = lambda _obs: int(random_rng.integers(0, 6))

        per_policy_runs: dict[str, list[dict[str, Any]]] = {name: [] for name in policies}

        try:
            for idx in range(episodes):
                ep_seed = seed + idx
                crop_type = idx % 4
                weather = generate_weather(scenario, max_days + 1, seed=ep_seed + 100_000)
                for name, fn in policies.items():
                    res = _run_episode(env, fn, seed=ep_seed, crop_type=crop_type, weather=weather)
                    per_policy_runs[name].append(res)
        finally:
            env.close()

        scenario_rows: list[dict[str, Any]] = []
        for name, runs in per_policy_runs.items():
            rewards = np.array([r["reward"] for r in runs], dtype=np.float64)
            waters = np.array([r["water_liters"] for r in runs], dtype=np.float64)
            ideals = np.array([r["ideal_ratio"] * 100.0 for r in runs], dtype=np.float64)
            stresses = np.array([r["stress_days"] for r in runs], dtype=np.float64)
            survivals = np.array([100.0 if r["survived"] else 0.0 for r in runs], dtype=np.float64)
            scenario_rows.append(
                {
                    "scenario": scenario,
                    "policy": name,
                    "episodes": episodes,
                    "mean_reward": round(float(np.mean(rewards)), 2),
                    "std_reward": round(float(np.std(rewards)), 2),
                    "survival_rate_pct": round(float(np.mean(survivals)), 1),
                    "ideal_moisture_pct": round(float(np.mean(ideals)), 1),
                    "mean_stress_days": round(float(np.mean(stresses)), 2),
                    "mean_water_liters": round(float(np.mean(waters)), 1),
                }
            )

        base_row = next(r for r in scenario_rows if r["policy"] == "Baseline")
        for row in scenario_rows:
            row["delta_reward_vs_baseline"] = round(
                row["mean_reward"] - base_row["mean_reward"], 2
            )
            row["delta_ideal_vs_baseline"] = round(
                row["ideal_moisture_pct"] - base_row["ideal_moisture_pct"], 1
            )
        summary_rows.extend(scenario_rows)

    _save_csv(summary_rows, csv_out)
    _plot_comparison(summary_rows, plot_out)

    if verbose:
        print(
            f"\nCheckpoint: {model_path}\n"
            f"State Coverage: visited_states={coverage['visited_states_pct']:.1f}% "
            f"({coverage['visited_states']}/{coverage['total_states']}), "
            f"non_zero_cells={coverage['nonzero_cells_pct']:.1f}% "
            f"({coverage['nonzero_cells']}/{coverage['total_cells']}), "
            f"active_states_cells={coverage['active_states_cell_coverage_pct']:.1f}%"
        )
        _print_table(summary_rows)
        print(f"\nSaved evaluation CSV:  {csv_out}")
        print(f"Saved comparison plot: {plot_out}")

    return summary_rows


def _save_csv(rows: list[dict[str, Any]], output_path: str | Path) -> Path:
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "scenario",
        "policy",
        "episodes",
        "mean_reward",
        "std_reward",
        "delta_reward_vs_baseline",
        "survival_rate_pct",
        "ideal_moisture_pct",
        "delta_ideal_vs_baseline",
        "mean_stress_days",
        "mean_water_liters",
    ]
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return target


def _plot_comparison(rows: list[dict[str, Any]], output_path: str | Path) -> Path:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    policy_order: list[str] = []
    for row in rows:
        if row["policy"] not in policy_order:
            policy_order.append(row["policy"])
    palette = ["#1b7837", "#762a83", "#2166ac", "#b2182b"]
    colors = {p: palette[i % len(palette)] for i, p in enumerate(policy_order)}
    x = np.arange(len(SCENARIOS))
    width = 0.78 / max(1, len(policy_order))

    fig, axes = plt.subplots(1, 3, figsize=(15, 5.0))
    metrics = [
        ("mean_reward", "Mean Episode Reward", None),
        ("survival_rate_pct", "Survival Rate (%)", (0, 108)),
        ("ideal_moisture_pct", "Ideal Moisture Days (%)", (0, 108)),
    ]

    for ax, (key, title, ylim) in zip(axes, metrics):
        center = (len(policy_order) - 1) / 2.0
        for offset_idx, policy in enumerate(policy_order):
            vals = [
                next(r[key] for r in rows if r["scenario"] == sc and r["policy"] == policy)
                for sc in SCENARIOS
            ]
            bars = ax.bar(
                x + (offset_idx - center) * width, vals, width, label=policy, color=colors[policy]
            )
            for bar, v in zip(bars, vals):
                va = "bottom" if v >= 0 else "top"
                ax.text(
                    bar.get_x() + bar.get_width() / 2.0,
                    v,
                    f"{v:.0f}",
                    ha="center",
                    va=va,
                    fontsize=8,
                )
        ax.set_xticks(x)
        ax.set_xticklabels([sc.capitalize() for sc in SCENARIOS])
        ax.set_title(title)
        ax.grid(True, axis="y", linestyle="--", alpha=0.4)
        if ylim is not None:
            ax.set_ylim(*ylim)

    axes[0].legend(loc="lower right")
    fig.suptitle("Policy Evaluation Comparison · AgriWater-RL (ε = 0)", fontsize=12)
    fig.tight_layout()
    fig.savefig(target, dpi=150)
    plt.close(fig)
    return target


def _print_table(rows: list[dict[str, Any]]) -> None:
    policy_w = max(10, max(len(r["policy"]) for r in rows))
    header = (
        f"{'Scenario':<8} | {'Policy':<{policy_w}} | {'Reward (Mean ± Std)':>21} | "
        f"{'ΔBase':>8} | {'Surv%':>6} | {'Ideal%':>6} | {'Stress':>6} | {'Water(L)':>8}"
    )
    print("\n" + header)
    print("-" * len(header))
    for r in rows:
        rew = f"{r['mean_reward']:8.2f} ± {r['std_reward']:6.2f}"
        delta = f"{r['delta_reward_vs_baseline']:+8.2f}"
        print(
            f"{r['scenario']:<8} | {r['policy']:<{policy_w}} | {rew:>21} | "
            f"{delta:>8} | {r['survival_rate_pct']:5.1f}% | {r['ideal_moisture_pct']:5.1f}% | "
            f"{r['mean_stress_days']:6.2f} | {r['mean_water_liters']:8.1f}"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare trained Q-Learning (ε=0) vs Baseline and Random policies."
    )
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL_PATH)
    parser.add_argument("--model-label", type=str, default="Q-Learning")
    parser.add_argument(
        "--extra-model",
        nargs=2,
        action="append",
        metavar=("LABEL", "PATH"),
        default=[],
        help="Optional additional Q-table checkpoint to compare side by side.",
    )
    parser.add_argument("--episodes", type=int, default=100)
    parser.add_argument("--seed", type=int, default=1000)
    parser.add_argument("--csv-out", type=Path, default=DEFAULT_CSV_OUT)
    parser.add_argument("--plot-out", type=Path, default=DEFAULT_PLOT_OUT)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    evaluate_policies(
        model_path=args.model,
        model_label=args.model_label,
        extra_models=args.extra_model,
        episodes=args.episodes,
        seed=args.seed,
        csv_out=args.csv_out,
        plot_out=args.plot_out,
    )


if __name__ == "__main__":
    main()
