# Thuật toán SARSA (Vũ Tuấn Khanh)

## 1. Nguồn mã giả gốc

- Sách: Richard S. Sutton, Andrew G. Barto, *Reinforcement Learning: An Introduction*,
  2nd edition, MIT Press, 2018 (bản PDF 2020 do tác giả công bố miễn phí).
- Mục **6.4 "Sarsa: On-policy TD Control"**, hộp mã giả
  **"Sarsa (on-policy TD control) for estimating Q ≈ q\*"**, **trang 130** (số trang in
  trong sách).
- Link PDF chính thức: http://incompleteideas.net/book/RLbook2020.pdf
  (trang giới thiệu sách: http://incompleteideas.net/book/the-book-2nd.html).
  Trong trình đọc PDF, số trang của file lệch so với số trang in vì có phần mở đầu;
  cách nhanh nhất là Ctrl+F tìm `Sarsa (on-policy TD control)`.
- Mã giả Q-learning mà nhóm đang dùng nằm ngay trang sau (mục 6.5, trang 131), nên
  có thể chụp hai hộp mã giả cạnh nhau để so sánh.

## 2. Mã giả gốc

```text
Sarsa (on-policy TD control) for estimating Q ≈ q*

Algorithm parameters: step size α ∈ (0, 1], small ε > 0
Initialize Q(s, a), for all s ∈ S+, a ∈ A(s), arbitrarily except that Q(terminal, ·) = 0

Loop for each episode:
    Initialize S
    Choose A from S using policy derived from Q (e.g., ε-greedy)
    Loop for each step of episode:
        Take action A, observe R, S'
        Choose A' from S' using policy derived from Q (e.g., ε-greedy)
        Q(S, A) ← Q(S, A) + α[R + γQ(S', A') − Q(S, A)]
        S ← S'; A ← A';
    until S is terminal
```

## 3. Đối chiếu từng dòng với code

| Dòng mã giả | Code |
|---|---|
| α ∈ (0,1], ε nhỏ | `SarsaAgent(alpha=0.1, epsilon_start=0.1)` trong `agriwater/training/sarsa.py` |
| Khởi tạo Q = 0, Q(terminal,·) = 0 | Q-table `np.zeros` 3.888 trạng thái × 6 action (kế thừa `QLearningAgent`) |
| Initialize S | `S, _ = env.reset(...)` |
| Choose A from S (ε-greedy) | `A = agent.select_action(S, training=True)` |
| Take action A, observe R, S' | `S_prime, R, terminated, truncated, _ = env.step(A)` |
| Choose A' from S' (ε-greedy) | `A_prime = agent.select_action(S_prime, training=True)` |
| Q(S,A) ← Q(S,A) + α[R + γQ(S',A') − Q(S,A)] | `SarsaAgent.update()` trong `agriwater/agents/sarsa_agent.py` |
| S ← S'; A ← A' | `S, A = S_prime, A_prime` |
| until S is terminal | `if terminated or truncated: break` |

Hai quy ước riêng của môi trường AgriWater:

- Cây chết (`terminated=True`) là trạng thái kết thúc, nên target = R vì Q(terminal,·) = 0.
- Hết 30 ngày (`truncated=True`) chỉ là giới hạn thời gian, không phải trạng thái kết
  thúc thật, nên vẫn bootstrap bằng Q(S', A'), giống cách Q-learning của nhóm đang làm.

## 4. SARSA khác Q-learning ở đâu

| | Q-learning (6.5) | SARSA (6.4) |
|---|---|---|
| Loại | Off-policy | On-policy |
| Target | R + γ·max_a Q(S', a) | R + γ·Q(S', A') |
| A' | Hành động tốt nhất theo Q, có thể không được thực hiện | Hành động thật sự sẽ làm ở bước sau (ε-greedy) |
| Tính chất | Học chính sách tham lam, mạnh tay hơn | Tính cả rủi ro do khám phá, thận trọng hơn |

Test `tests/test_sarsa.py::test_sarsa_differs_from_q_learning_on_same_transition` minh
họa điểm khác này trên cùng một transition.

## 5. Chạy demo bằng Docker

Cần Docker Desktop đang chạy. Tại thư mục gốc repo:

```powershell
docker compose up -d --build
```

Mở http://127.0.0.1:5173/ rồi:

1. Vào màn hình **Huấn luyện**, chọn thuật toán **SARSA**, kịch bản `dry`, Total
   Timesteps `30000`, Learning Rate `0.1`, rồi bấm bắt đầu. Biểu đồ reward theo episode
   cập nhật trực tiếp. Xong sẽ có `models/sarsa_q_table.npz`.
2. Vào **Thử nghiệm**, chọn SARSA, chạy cả vụ.
3. Vào **So sánh và báo cáo** để so SARSA với Baseline, Q-Learning, DQN trên cùng
   kịch bản và seed.

Huấn luyện bằng dòng lệnh trong container (checkpoint ghi vào `models/` trên máy):

```powershell
docker compose exec api python -m agriwater.training.sarsa --scenario mixed --episodes 5000 --no-plot
```

Không dùng Docker (cần `.venv` như README), có thêm biểu đồ học:

```powershell
.venv/Scripts/python.exe -m agriwater.training.sarsa --scenario mixed --episodes 5000
.venv/Scripts/python.exe -m pytest tests/test_sarsa.py -v
```

Kết quả nằm ở `results/sarsa_learning_curve.png` và `results/sarsa_training_log.csv`.

Tắt demo: `docker compose down`.
