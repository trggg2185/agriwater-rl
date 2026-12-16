"""Tabular SARSA (On-Policy TD Control) for AgriWater-RL.

Mã giả gốc: Sutton & Barto, *Reinforcement Learning: An Introduction*, 2nd ed.
(2018/2020), Section 6.4 "Sarsa: On-policy TD Control", hộp mã giả trang 130:

    Sarsa (on-policy TD control) for estimating Q ≈ q*

    Algorithm parameters: step size alpha in (0, 1], small epsilon > 0
    Initialize Q(s, a), for all s in S+, a in A(s), arbitrarily except that Q(terminal, .) = 0
    Loop for each episode:
        Initialize S
        Choose A from S using policy derived from Q (e.g., epsilon-greedy)
        Loop for each step of episode:
            Take action A, observe R, S'
            Choose A' from S' using policy derived from Q (e.g., epsilon-greedy)
            Q(S, A) <- Q(S, A) + alpha * [R + gamma * Q(S', A') - Q(S, A)]
            S <- S'; A <- A'
        until S is terminal

Khác biệt duy nhất so với Q-learning (Section 6.5): giá trị bootstrap là
Q(S', A') với A' là hành động *thực sự sẽ được thực hiện* theo chính sách
epsilon-greedy hiện tại (on-policy), thay vì max_a Q(S', a) (off-policy).

Agent dùng lại bộ rời rạc hóa trạng thái 7 chiều (3.888 trạng thái) và định
dạng checkpoint .npz của QLearningAgent để API, dashboard và test dùng chung.
"""

from __future__ import annotations

import numpy as np

from agriwater.agents.q_agent import QLearningAgent


class SarsaAgent(QLearningAgent):
    """On-policy TD(0) control agent (Sutton & Barto, Section 6.4, p. 130).

    Kế thừa từ QLearningAgent các phần không thuộc thuật toán: Q-table khởi tạo 0,
    chọn hành động epsilon-greedy, rời rạc hóa trạng thái, lưu/nạp checkpoint.
    Chỉ luật cập nhật được viết lại theo đúng mã giả SARSA.
    """

    def update(  # type: ignore[override]
        self,
        state: np.ndarray,
        action: int,
        reward: float,
        next_state: np.ndarray,
        next_action: int | None,
        terminated: bool,
    ) -> float:
        """Q(S, A) <- Q(S, A) + alpha * [R + gamma * Q(S', A') - Q(S, A)].

        - terminated=True (cây chết, S' là trạng thái kết thúc): Q(terminal, .) = 0
          nên target = R; khi đó không cần A'.
        - Ngược lại (kể cả bị cắt vì hết max_days): bootstrap bằng Q(S', A').
        Trả về TD error để theo dõi hội tụ.
        """
        S = self.discretizer.discretize(state)
        A = int(action)
        R = float(reward)

        if terminated:
            td_target = R
        else:
            if next_action is None:
                raise ValueError("SARSA cần A' khi S' không phải trạng thái kết thúc")
            S_prime = self.discretizer.discretize(next_state)
            A_prime = int(next_action)
            td_target = R + self.gamma * float(self.Q[S_prime][A_prime])

        td_error = td_target - float(self.Q[S][A])
        self.Q[S][A] = float(self.Q[S][A]) + self.alpha * td_error
        self.visit_counts[S][A] += 1
        return float(td_error)
