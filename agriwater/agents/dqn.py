"""Cài đặt thuật toán Deep Q-Network (DQN) theo đúng 23 bước mã giả cho AgriWater-RL.

Bài toán hệ thống (`AgriWaterEnv`):
- Trạng thái s ∈ [0, 1]^7 (7 đặc trưng liên tục đã chuẩn hóa):
  (crop_type, growth_stage, soil_moisture, temperature,
   rain_probability, rain_forecast_mm, last_irrigation).
- Hành động a ∈ {0, 1, 2, 3, 4, 5}: tương ứng 6 mức tưới [0, 5, 10, 15, 20, 25] lít.
- Mỗi tập (episode) kéo dài tối đa 30 ngày (`truncated=True`), hoặc kết thúc sớm khi cây
  chết sinh học (`terminated=True` khi độ ẩm ≤ 0.05 hoặc ≥ 0.95).

Trình tự cài đặt bám sát Mã giả Deep Q-learning với Experience Replay và Target Network:
- Require (Q, α, ε, γ, N, B, C): `QNetwork` và kiểm tra cấu hình trong `DQNAgent.__init__`.
- Bước 1–3: khởi tạo `D ← ∅`, mạng chính `θ` (`_online_net`), target `θ⁻ ← θ` (`_target_net`).
- Bước 4–6: vòng lặp `for episode` → `s ← env.reset()` → `while chưa kết thúc` (`train_episodes`
  và pipeline `agriwater/training/train.py`).
- Bước 7: chọn hành động ε-greedy (`select_action`).
- Bước 8: thực hiện hành động a trên môi trường `env.step(a)` nhận `(s', r, terminated, truncated)`.
- Bước 9–12: lưu `(s, a, r, s', d)` vào `D`; nếu `|D| > N` xóa mẫu cũ nhất (`_store_transition`).
- Bước 13: lấy mẫu ngẫu nhiên mini-batch B transitions từ `D` (`_sample_minibatch`).
- Bước 14–16: tính mục tiêu Bellman `Y_i` cho từng transition `i = 1..B` (`_compute_targets`).
- Bước 17: thực hiện bước gradient descent cập nhật `θ` (`_gradient_descent_step`).
- Bước 18: chuyển sang trạng thái kế tiếp `s ← s'`.
- Bước 19–21: nếu bước `t` là bội số của `C` thì đồng bộ `θ⁻ ← θ` (`_maybe_update_target_network`).
- Bước 22–23: kết thúc `while`, giảm `ε` cuối tập (`end_episode`) và chuyển sang tập kế tiếp.
"""

from collections import deque
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import nn

from agriwater.agents.base_agent import BaseAgent
from agriwater.config import load_config

# Thông số không gian bài toán AgriWater-RL và ngưỡng cắt chuẩn L2 gradient.
_STATE_DIM = 7
_ACTION_DIM = 6
_MAX_GRAD_NORM = 10.0


# =============================================================================
# REQUIRE: HÀM KHẢ VI Q(s, a; θ): S × A → ℝ (MẠNG NƠ-RON ĐA TẦNG MLP)
# =============================================================================


class QNetwork(nn.Module):
    """Hàm khả vi Q(s, a; θ) xấp xỉ giá trị hành động cho không gian trạng thái 7 chiều.

    Đầu vào: tensor trạng thái s có kích thước (batch_size, 7).
    Đầu ra: vector 6 giá trị Q(s, a; θ) tương ứng 6 mức nước tưới [0..25] lít.
    """

    def __init__(
        self,
        state_dim: int = _STATE_DIM,
        action_dim: int = _ACTION_DIM,
        hidden_sizes: Sequence[int] = (64, 64),
    ) -> None:
        super().__init__()
        in_dim = _positive_int(state_dim, "state_dim")
        out_dim = _positive_int(action_dim, "action_dim")
        if not isinstance(hidden_sizes, Sequence) or isinstance(hidden_sizes, (str, bytes)):
            raise ValueError("hidden_sizes must be a non-empty sequence of positive integers")
        dims = [_positive_int(h, "hidden_sizes") for h in hidden_sizes]
        if not dims:
            raise ValueError("hidden_sizes must not be empty")

        # Xây dựng mạng MLP: 7 → 64 → ReLU → 64 → ReLU → 6 (theo configs/training.yaml).
        layers: list[nn.Module] = []
        prev = in_dim
        for width in dims:
            layers.append(nn.Linear(prev, width))
            layers.append(nn.ReLU())
            prev = width
        # Lớp đầu ra tuyến tính (không dùng ReLU/Sigmoid) vì giá trị Q nhận mọi số thực ∈ ℝ.
        layers.append(nn.Linear(prev, out_dim))
        self.net = nn.Sequential(*layers)

    def forward(self, states: torch.Tensor) -> torch.Tensor:
        """Lan truyền xuôi: tính Q(s, a; θ) cho toàn bộ hành động a."""
        return self.net(states)


# =============================================================================
# BƯỚC 1 & BƯỚC 9–13: BỘ NHỚ ĐỆM PHÁT LẠI KINH NGHIỆM D (REPLAY BUFFER)
# =============================================================================


class ReplayBuffer:
    """Bộ đệm kinh nghiệm D lưu các transition (s, a, r, s', d) với dung lượng tối đa N.

    - Bước 1: khởi tạo bộ nhớ đệm rỗng D ← ∅.
    - Bước 9–12: thêm transition mới vào D; nếu |D| > N thì loại bỏ transition cũ nhất (FIFO).
    - Bước 13: lấy mẫu ngẫu nhiên không hoàn lại mini-batch gồm B transitions từ D.
    """

    def __init__(self, capacity: int, state_dim: int = _STATE_DIM) -> None:
        # N: dung lượng tối đa của bộ nhớ đệm D.
        self._capacity = _positive_int(capacity, "replay_buffer_size")
        self._state_dim = _positive_int(state_dim, "state_dim")
        # Bước 1: Khởi tạo replay buffer D ← ∅.
        self._memory: deque[tuple[np.ndarray, int, float, np.ndarray, float]] = deque()

    def push(
        self,
        state: np.ndarray,
        action: int,
        reward: float,
        next_state: np.ndarray,
        terminated: bool,
    ) -> None:
        """Bước 9–12: Lưu transition (s, a, r, s', d) vào D và loại mẫu cũ nhất nếu |D| > N."""
        # Sao chép mảng trạng thái sang float32 để tránh bị ghi đè ngoài ý muốn sau khi lưu.
        state_copy = np.array(state, dtype=np.float32, copy=True)
        next_state_copy = np.array(next_state, dtype=np.float32, copy=True)
        if state_copy.shape != (self._state_dim,) or next_state_copy.shape != (self._state_dim,):
            raise ValueError(f"state and next_state must have shape ({self._state_dim},)")
        # Tín hiệu kết thúc sinh học d: 1.0 nếu terminated=True, 0.0 nếu False.
        done_flag = 1.0 if terminated else 0.0

        # Bước 9: Lưu trữ (Store) transition (s, a, r, s', d) vào replay buffer D.
        self._memory.append((state_copy, int(action), float(reward), next_state_copy, done_flag))

        # Bước 10–12: if kích thước của D > N then loại bỏ (Remove) transition cũ nhất khỏi D.
        if len(self._memory) > self._capacity:
            self._memory.popleft()

    def sample(
        self, batch_size: int, rng: np.random.Generator
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Bước 13: Lấy mẫu ngẫu nhiên mini-batch B transitions {(s_i, a_i, r_i, s'_i, d_i)}."""
        size = _positive_int(batch_size, "batch_size")
        if size > len(self._memory):
            raise ValueError("Not enough transitions in replay buffer to sample batch")

        # Lấy B chỉ số ngẫu nhiên không trùng lặp (có seed) để phá vỡ tương quan chuỗi thời gian.
        indices = rng.choice(len(self._memory), size=size, replace=False)
        batch = [self._memory[int(i)] for i in indices]

        states = np.stack([item[0] for item in batch], axis=0)
        actions = np.asarray([item[1] for item in batch], dtype=np.int64)
        rewards = np.asarray([item[2] for item in batch], dtype=np.float32)
        next_states = np.stack([item[3] for item in batch], axis=0)
        terminateds = np.asarray([item[4] for item in batch], dtype=np.float32)
        return states, actions, rewards, next_states, terminateds

    def __len__(self) -> int:
        """Trả về số lượng transition hiện có |D|."""
        return len(self._memory)


# =============================================================================
# BƯỚC 1 → BƯỚC 23: TÁC TỬ DQN KẾT NỐI ĐẦY ĐỦ VỚI HỆ THỐNG AGRIWATER-RL
# =============================================================================


class DQNAgent(BaseAgent):
    """Tác tử Deep Q-Network cài đặt đúng từng bước mã giả và chuẩn `BaseAgent`.

    Kết nối trực tiếp với toàn bộ hệ thống `agriwater-rl`:
    - Vòng lặp huấn luyện chung & API: `agriwater/training/train.py`, `agriwater/api/app.py`.
    - Đánh giá & trực quan hóa: `evaluate.py`, `api/runtime.py`, `dashboard/api.py`, `dashboard`.
    - Huấn luyện trực tiếp trọn vẹn Bước 4 → Bước 23: `agent.train_episodes(env, episodes)`.
    """

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        seed: int | None = None,
        state_dim: int = _STATE_DIM,
        action_dim: int = _ACTION_DIM,
    ) -> None:
        # ---------------------------------------------------------------------
        # REQUIRE (Yêu cầu): Nạp và kiểm tra các tham số Q, α, ε, γ, N, B, C
        # ---------------------------------------------------------------------
        defaults = load_config("training") if config is None or seed is None else {}
        raw_cfg = deepcopy(defaults["dqn"] if config is None else config)
        if not isinstance(raw_cfg, dict):
            raise ValueError("DQN config must be a mapping")
        if seed is None:
            seed = defaults.get("seed", 42)
        if isinstance(seed, (bool, np.bool_)) or not isinstance(seed, (int, np.integer)):
            raise ValueError("seed must be an integer")

        self._seed = int(seed)
        self._state_dim = _positive_int(state_dim, "state_dim")
        self._action_dim = _positive_int(action_dim, "action_dim")

        # α (step size / learning_rate): kích thước bước cập nhật gradient descent (Bước 17).
        self._learning_rate = _finite_float(
            raw_cfg.get("learning_rate"), "learning_rate", 0.0, low_inclusive=False
        )
        # ε (epsilon): xác suất chọn hành động ngẫu nhiên (Bước 7) và lịch trình suy giảm.
        self._epsilon_start = _finite_float(raw_cfg.get("epsilon_start"), "epsilon_start", 0.0, 1.0)
        self._epsilon_end = _finite_float(
            raw_cfg.get("epsilon_end"), "epsilon_end", 0.0, self._epsilon_start
        )
        self._epsilon_decay = _finite_float(
            raw_cfg.get("epsilon_decay"), "epsilon_decay", 0.0, 1.0, low_inclusive=False
        )
        # γ (discount factor): hệ số chiết khấu phần thưởng tương lai trong [0, 1) (Bước 15).
        self._gamma = _finite_float(raw_cfg.get("gamma"), "gamma", 0.0, 1.0, high_inclusive=False)
        # N (replay_buffer_size): dung lượng bộ nhớ đệm D (Bước 10–12).
        self._replay_buffer_size = _positive_int(
            raw_cfg.get("replay_buffer_size"), "replay_buffer_size"
        )
        # B (batch_size): kích thước lô nhỏ mini-batch lấy từ D (Bước 13–17).
        self._batch_size = _positive_int(raw_cfg.get("batch_size"), "batch_size")
        if self._replay_buffer_size < self._batch_size:
            raise ValueError("replay_buffer_size must be at least batch_size")
        # C (target_update_steps): tần suất cập nhật mạng mục tiêu θ⁻ ← θ (Bước 19–21).
        self._target_update_steps = _positive_int(
            raw_cfg.get("target_update_steps"), "target_update_steps"
        )

        # Kiến trúc tầng ẩn của mạng Q và thiết bị chạy PyTorch (mặc định CPU).
        hidden = raw_cfg.get("hidden_sizes")
        if not isinstance(hidden, Sequence) or isinstance(hidden, (str, bytes)) or not hidden:
            raise ValueError("hidden_sizes must be a non-empty sequence of positive integers")
        self._hidden_sizes = [_positive_int(h, "hidden_sizes") for h in hidden]

        device_name = raw_cfg.get("device", "cpu")
        if not isinstance(device_name, str) or not device_name:
            raise ValueError("device must be a non-empty string")
        self._device = torch.device(device_name)

        # Tùy chọn hàm mất mát ('mse' chuẩn theo mã giả, hoặc 'huber') và Double DQN.
        loss_name = raw_cfg.get("loss", "mse")
        if loss_name not in {"mse", "huber"}:
            raise ValueError("loss must be 'mse' or 'huber'")
        self._loss_name = loss_name
        self._double_dqn = bool(raw_cfg.get("double_dqn", False))

        # Lưu cấu hình chuẩn hóa phục vụ ghi log và khôi phục từ checkpoint.
        self._config: dict[str, Any] = {
            "gamma": self._gamma,
            "learning_rate": self._learning_rate,
            "epsilon_start": self._epsilon_start,
            "epsilon_end": self._epsilon_end,
            "epsilon_decay": self._epsilon_decay,
            "batch_size": self._batch_size,
            "replay_buffer_size": self._replay_buffer_size,
            "target_update_steps": self._target_update_steps,
            "hidden_sizes": list(self._hidden_sizes),
            "device": str(self._device),
            "loss": self._loss_name,
            "double_dqn": self._double_dqn,
        }

        # Cố định seed cho NumPy (ε-greedy, lấy mẫu batch) và PyTorch (khởi tạo trọng số θ).
        self._rng = np.random.default_rng(self._seed)
        torch.manual_seed(self._seed)

        # ---------------------------------------------------------------------
        # BƯỚC 1: Khởi tạo (Initialize) replay buffer D ← ∅
        # ---------------------------------------------------------------------
        self._buffer = ReplayBuffer(self._replay_buffer_size, state_dim=self._state_dim)

        # ---------------------------------------------------------------------
        # BƯỚC 2: Khởi tạo ngẫu nhiên (Randomly initialize) các tham số θ ∈ ℝ^d của Q
        # ---------------------------------------------------------------------
        self._online_net = QNetwork(self._state_dim, self._action_dim, self._hidden_sizes).to(
            self._device
        )

        # ---------------------------------------------------------------------
        # BƯỚC 3: Khởi tạo (Initialize) các tham số target network θ⁻ ← θ
        # ---------------------------------------------------------------------
        self._target_net = QNetwork(self._state_dim, self._action_dim, self._hidden_sizes).to(
            self._device
        )
        self._target_net.load_state_dict(self._online_net.state_dict())
        # Target network chỉ dùng suy luận tính Y_i, không tính gradient trực tiếp.
        self._target_net.eval()

        # Bộ tối ưu hóa Adam (tốc độ học α) và hàm mất mát cho bước gradient descent (Bước 17).
        self._optimizer = torch.optim.Adam(self._online_net.parameters(), lr=self._learning_rate)
        self._loss_fn: nn.Module = nn.SmoothL1Loss() if self._loss_name == "huber" else nn.MSELoss()

        # Khởi tạo xác suất khám phá ε ban đầu và bộ đếm bước cập nhật t = 0.
        self._epsilon = self._epsilon_start
        self._update_steps = 0

    @property
    def epsilon(self) -> float:
        """Trả về xác suất khám phá ε hiện tại."""
        return self._epsilon

    @property
    def update_steps(self) -> int:
        """Trả về tổng số bước cập nhật t đã thực hiện (kiểm tra bội số của C)."""
        return self._update_steps

    @property
    def buffer_size(self) -> int:
        """Trả về số lượng transition hiện lưu |D| trong replay buffer."""
        return len(self._buffer)

    @property
    def config(self) -> dict[str, Any]:
        """Trả về bản sao cấu hình siêu tham số của tác tử."""
        return deepcopy(self._config)

    # -------------------------------------------------------------------------
    # BƯỚC 7: Chọn hành động a theo chính sách ε-greedy (khám phá / khai thác)
    # -------------------------------------------------------------------------

    def select_action(self, state: np.ndarray, training: bool = False) -> int:
        """Bước 7: Với xác suất ε chọn ngẫu nhiên a; ngược lại chọn a = argmax_a Q(s, a; θ)."""
        obs = _validate_state(state, self._state_dim)

        # Nhánh khám phá (xác suất ε khi đang huấn luyện): chọn ngẫu nhiên 1 trong 6 mức tưới.
        if training and float(self._rng.random()) < self._epsilon:
            return int(self._rng.integers(0, self._action_dim))

        # Nhánh khai thác (otherwise): chọn hành động tốt nhất a = argmax_a Q(s, a; θ).
        state_t = torch.from_numpy(obs.copy()).unsqueeze(0).to(self._device)
        was_training = self._online_net.training
        self._online_net.eval()
        with torch.no_grad():
            q_values = self._online_net(state_t)
        if was_training:
            self._online_net.train()
        return int(torch.argmax(q_values, dim=1).item())

    # -------------------------------------------------------------------------
    # CÁC BƯỚC HỌC BÊN TRONG VÒNG WHILE: BƯỚC 9–12, 13, 14–16, 17, 19–21
    # -------------------------------------------------------------------------

    def _store_transition(
        self,
        state: np.ndarray,
        action: int,
        reward: float,
        next_state: np.ndarray,
        terminated: bool,
    ) -> None:
        """Bước 9–12: Lưu transition (s, a, r, s', d) vào D; nếu |D| > N loại bỏ mẫu cũ nhất."""
        obs = _validate_state(state, self._state_dim, "state")
        nxt = _validate_state(next_state, self._state_dim, "next_state")
        act = _validate_action(action, self._action_dim)
        rew = _finite_float(reward, "reward")
        self._buffer.push(obs, act, rew, nxt, bool(terminated))

    def _sample_minibatch(
        self,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """Bước 13: Lấy mẫu ngẫu nhiên mini-batch B transitions {(s_i, a_i, r_i, s'_i, d_i)}."""
        states, actions, rewards, next_states, terminateds = self._buffer.sample(
            self._batch_size, self._rng
        )
        return (
            torch.from_numpy(states).to(self._device),
            torch.from_numpy(actions).to(self._device),
            torch.from_numpy(rewards).to(self._device),
            torch.from_numpy(next_states).to(self._device),
            torch.from_numpy(terminateds).to(self._device),
        )

    def _compute_targets(
        self,
        rewards_t: torch.Tensor,
        next_states_t: torch.Tensor,
        dones_t: torch.Tensor,
    ) -> torch.Tensor:
        """Bước 14–16: Tính mục tiêu Y_i cho mỗi transition i = 1..B trong mini-batch.

        Công thức Bellman (Dòng 15):
            Y_i = r_i + γ * max_{a'} Q(s'_i, a'; θ⁻)   nếu d_i = False
            Y_i = r_i                                   nếu d_i = True
        """
        with torch.no_grad():
            if self._double_dqn:
                # Double DQN (khi bật trong config): online_net chọn a*, target_net định giá.
                best_next = self._online_net(next_states_t).argmax(dim=1, keepdim=True)
                next_q = self._target_net(next_states_t).gather(1, best_next).squeeze(1)
            else:
                # DQN chuẩn theo Dòng 15: lấy trực tiếp max_{a'} Q(s'_i, a'; θ⁻) từ target_net.
                next_q = self._target_net(next_states_t).max(dim=1).values
            is_terminal = dones_t > 0.5
            return torch.where(is_terminal, rewards_t, rewards_t + self._gamma * next_q)

    def _gradient_descent_step(
        self,
        states_t: torch.Tensor,
        actions_t: torch.Tensor,
        targets: torch.Tensor,
    ) -> float:
        """Bước 17: Thực hiện bước gradient descent cập nhật tham số θ của mạng chính.

        Tối thiểu hóa MSE L(θ) = (1/B) ∑_{i=1}^B (Y_i − Q(s_i, a_i; θ))² cho đúng hướng
        cập nhật của mã giả: θ ← θ + (α/B) ∑ [Y_i − Q(s_i, a_i; θ)] ∇_θ Q(s_i, a_i; θ).
        Sử dụng Adam (bước học α) kết hợp cắt chuẩn L2 gradient để hội tụ ổn định.
        """
        self._online_net.train()
        # Lấy giá trị Q(s_i, a_i; θ) ứng với đúng hành động a_i đã thực hiện ở mỗi mẫu i.
        q_pred = self._online_net(states_t).gather(1, actions_t.unsqueeze(1)).squeeze(1)
        loss = self._loss_fn(q_pred, targets)

        self._optimizer.zero_grad()
        loss.backward()
        nn.utils.clip_grad_norm_(self._online_net.parameters(), max_norm=_MAX_GRAD_NORM)
        self._optimizer.step()
        return float(loss.item())

    def _maybe_update_target_network(self) -> None:
        """Bước 19–21: Tăng bước t; nếu t là bội số của C thì cập nhật target network θ⁻ ← θ."""
        self._update_steps += 1
        if self._update_steps % self._target_update_steps == 0:
            self._target_net.load_state_dict(self._online_net.state_dict())

    def learn(
        self,
        state: np.ndarray,
        action: int,
        reward: float,
        next_state: np.ndarray,
        terminated: bool,
        truncated: bool = False,
    ) -> float | None:
        """Thực hiện một bước học DQN (Bước 9–17 và Bước 19–21) cho pipeline `train.py`.

        Trong `AgriWaterEnv`:
        - `terminated=True`: cây chết sinh học (độ ẩm ≤ 0.05 hoặc ≥ 0.95) → đặt d = True.
        - `truncated=True`: hết 30 ngày của vụ mô phỏng (chỉ cắt ngắn thời gian, không phải
          trạng thái kết thúc hấp thụ) → giữ d = False để bootstrap đúng giá trị tương lai.
        """
        _ = truncated
        # Bước 9–12: Lưu transition (s, a, r, s', d) vào D; nếu |D| > N loại bỏ mẫu cũ nhất.
        self._store_transition(state, action, reward, next_state, terminated)

        # Cần đủ ít nhất B transitions trong D trước khi lấy mẫu mini-batch ở Bước 13.
        if len(self._buffer) < self._batch_size:
            return None

        # Bước 13: Lấy mẫu ngẫu nhiên mini-batch B transitions từ D.
        states_t, actions_t, rewards_t, next_states_t, dones_t = self._sample_minibatch()
        # Bước 14–16: Tính giá trị mục tiêu Bellman Y_i cho từng transition i = 1..B.
        targets = self._compute_targets(rewards_t, next_states_t, dones_t)
        # Bước 17: Thực hiện bước gradient descent cập nhật tham số θ.
        loss = self._gradient_descent_step(states_t, actions_t, targets)
        # Bước 19–21: Nếu bước cập nhật t là bội số của C thì đồng bộ θ⁻ ← θ.
        self._maybe_update_target_network()
        return loss

    def end_episode(self) -> None:
        """Giảm dần xác suất khám phá ε sau mỗi tập hoàn tất (không thấp hơn ε_end)."""
        self._epsilon = max(self._epsilon_end, self._epsilon * self._epsilon_decay)

    # -------------------------------------------------------------------------
    # BƯỚC 4 → BƯỚC 23: VÒNG LẶP HUẤN LUYỆN TRỌN VẸN TRÊN MÔI TRƯỜNG AGRIWATER
    # -------------------------------------------------------------------------

    def train_episodes(
        self,
        env: Any,
        episodes: int,
        *,
        seed: int | None = None,
    ) -> list[dict[str, float | int | bool]]:
        """Chạy trọn vẹn vòng lặp Bước 4 → Bước 23 của mã giả DQN trên `AgriWaterEnv`.

        Hàm này thực thi đúng thứ tự từng dòng của mã giả (4 → 23) và dùng chung các bước
        cốt lõi với `agriwater/training/train.py`.
        """
        num_episodes = _positive_int(episodes, "episodes")
        base_seed = self._seed if seed is None else int(seed)
        history: list[dict[str, float | int | bool]] = []

        # Bước 4: for mỗi episode trong episodes do
        for episode in range(1, num_episodes + 1):
            # Bước 5: Khởi tạo (Initialize) trạng thái ban đầu s từ môi trường.
            state, _ = env.reset(seed=base_seed + episode - 1)
            terminated = False
            truncated = False
            ep_reward = 0.0
            ep_steps = 0
            ep_losses: list[float] = []

            # Bước 6: while s chưa kết thúc (terminated) và chưa vượt số bước tối đa (truncated) do
            while not (terminated or truncated):
                # Bước 7: Với xác suất ε chọn ngẫu nhiên a, ngược lại chọn argmax_a Q(s, a; θ).
                action = self.select_action(state, training=True)

                # Bước 8: Thực hiện a, quan sát phần thưởng r, trạng thái s' và tín hiệu kết thúc d.
                next_state, reward, terminated, truncated, _ = env.step(action)
                ep_reward += float(reward)
                ep_steps += 1

                # Bước 9–12: Lưu (s, a, r, s', d) vào D; nếu |D| > N loại bỏ mẫu cũ nhất.
                self._store_transition(state, action, float(reward), next_state, bool(terminated))

                updated = False
                if len(self._buffer) >= self._batch_size:
                    # Bước 13: Lấy mẫu ngẫu nhiên mini-batch B transitions từ D.
                    states_t, actions_t, rewards_t, next_states_t, dones_t = (
                        self._sample_minibatch()
                    )
                    # Bước 14–16: Tính mục tiêu Y_i cho mỗi transition i = 1..B.
                    targets = self._compute_targets(rewards_t, next_states_t, dones_t)
                    # Bước 17: Thực hiện bước gradient descent cập nhật tham số θ.
                    loss = self._gradient_descent_step(states_t, actions_t, targets)
                    ep_losses.append(loss)
                    updated = True

                # Bước 18: Chuyển sang trạng thái kế tiếp s ← s'.
                state = next_state

                # Bước 19–21: Nếu bước cập nhật t là bội số của C thì cập nhật θ⁻ ← θ.
                if updated:
                    self._maybe_update_target_network()

            # Bước 22–23: Kết thúc vòng while của tập, giảm ε và lưu thống kê tập.
            self.end_episode()
            history.append(
                {
                    "episode": episode,
                    "steps": ep_steps,
                    "total_reward": ep_reward,
                    "mean_loss": float(np.mean(ep_losses)) if ep_losses else 0.0,
                    "epsilon": float(self._epsilon),
                    "terminated": bool(terminated),
                    "truncated": bool(truncated),
                }
            )
        return history

    # =========================================================================
    # LƯU TRỮ & NẠP CHECKPOINT (.pt) KẾT NỐI ĐÁNH GIÁ, API VÀ DASHBOARD
    # =========================================================================

    def save(self, path: str | Path) -> Path:
        """Lưu checkpoint gồm kiến trúc, cấu hình, trọng số θ, θ⁻, optimizer và biến đếm."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "state_dim": self._state_dim,
            "action_dim": self._action_dim,
            "hidden_sizes": list(self._hidden_sizes),
            "config": deepcopy(self._config),
            "epsilon": float(self._epsilon),
            "update_steps": int(self._update_steps),
            "online_state_dict": self._online_net.state_dict(),
            "target_state_dict": self._target_net.state_dict(),
            "optimizer_state_dict": self._optimizer.state_dict(),
        }
        with target.open("wb") as handle:
            torch.save(payload, handle)
        return target

    def load(self, path: str | Path) -> None:
        """Khôi phục trọng số θ, θ⁻ và trạng thái huấn luyện từ checkpoint khớp kiến trúc."""
        source = Path(path)
        payload = torch.load(source, map_location=self._device, weights_only=True)
        if not isinstance(payload, dict) or "online_state_dict" not in payload:
            raise ValueError(f"Invalid DQN checkpoint: {source}")
        if (
            payload.get("state_dim") != self._state_dim
            or payload.get("action_dim") != self._action_dim
            or payload.get("hidden_sizes") != self._hidden_sizes
        ):
            raise ValueError("DQN checkpoint architecture does not match this agent")

        self._online_net.load_state_dict(payload["online_state_dict"])
        target_state = payload.get("target_state_dict", payload["online_state_dict"])
        self._target_net.load_state_dict(target_state)
        self._target_net.eval()
        if "optimizer_state_dict" in payload:
            self._optimizer.load_state_dict(payload["optimizer_state_dict"])
        if "epsilon" in payload:
            self._epsilon = float(payload["epsilon"])
        if "update_steps" in payload:
            self._update_steps = int(payload["update_steps"])

    @classmethod
    def from_checkpoint(
        cls, path: str | Path, *, device: str | None = None, seed: int = 42
    ) -> "DQNAgent":
        """Dựng lại DQNAgent khớp kiến trúc trong checkpoint và nạp trọng số đã huấn luyện."""
        source = Path(path)
        map_loc = "cpu" if device is None else device
        payload = torch.load(source, map_location=map_loc, weights_only=True)
        if not isinstance(payload, dict) or "online_state_dict" not in payload:
            raise ValueError(f"Invalid DQN checkpoint: {source}")

        config = deepcopy(payload.get("config") or load_config("training")["dqn"])
        if "hidden_sizes" in payload:
            config["hidden_sizes"] = list(payload["hidden_sizes"])
        if device is not None:
            config["device"] = device

        agent = cls(
            config,
            seed=seed,
            state_dim=int(payload.get("state_dim", _STATE_DIM)),
            action_dim=int(payload.get("action_dim", _ACTION_DIM)),
        )
        agent.load(source)
        return agent


# =============================================================================
# HÀM PHỤ TRỢ KIỂM TRA HỢP LỆ DỮ LIỆU ĐẦU VÀO VÀ SIÊU THAM SỐ
# =============================================================================


def _positive_int(value: Any, label: str) -> int:
    """Kiểm tra giá trị là số nguyên dương (>= 1), loại trừ kiểu bool."""
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{label} must be a positive integer")
    number = int(value)
    if number < 1:
        raise ValueError(f"{label} must be a positive integer")
    return number


def _finite_float(
    value: Any,
    label: str,
    low: float | None = None,
    high: float | None = None,
    *,
    low_inclusive: bool = True,
    high_inclusive: bool = True,
) -> float:
    """Kiểm tra số thực hữu hạn (loại bool/NaN/inf) nằm trong miền giá trị cho phép."""
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, float, np.number)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if not np.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    if low is not None and (number < low if low_inclusive else number <= low):
        raise ValueError(f"{label} out of range")
    if high is not None and (number > high if high_inclusive else number >= high):
        raise ValueError(f"{label} out of range")
    return number


def _validate_state(state: Any, state_dim: int, label: str = "state") -> np.ndarray:
    """Kiểm tra vector trạng thái s (hoặc s') là ndarray đúng 7 chiều, hữu hạn, dạng float32."""
    if not isinstance(state, np.ndarray):
        raise TypeError(f"{label} must be a numpy.ndarray")
    if state.shape != (state_dim,):
        raise ValueError(f"{label} must have shape ({state_dim},), got {state.shape}")
    if not np.all(np.isfinite(state)):
        raise ValueError(f"{label} must contain only finite values")
    return np.asarray(state, dtype=np.float32)


def _validate_action(action: Any, action_dim: int) -> int:
    """Kiểm tra chỉ số hành động a là số nguyên hợp lệ trong {0, ..., action_dim - 1}."""
    if isinstance(action, (bool, np.bool_)) or not isinstance(action, (int, np.integer)):
        raise TypeError(f"action must be an integer in 0..{action_dim - 1}")
    index = int(action)
    if not 0 <= index < action_dim:
        raise ValueError(f"action must be an integer in 0..{action_dim - 1}")
    return index
