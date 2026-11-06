from __future__ import annotations
from mini_networks.core.config import BaseConfig


class ReinforceConfig(BaseConfig):
    model_name: str = "reinforce"

    # Maze
    maze_width: int = 8
    maze_height: int = 8
    maze_density: float = 0.2
    max_steps: int = 200

    # Policy network
    hidden_dim: int = 64

    # REINFORCE
    gamma: float = 0.99

    # Training
    # 2000, not 500 (2026-11-06, 5 seeds): greedy success 0.40 vs 0.00. At 500 the sampled policy
    # already reaches the goal, but its argmax still loops. 5000 adds nothing.
    n_episodes: int = 2000
    eval_episodes: int = 20
