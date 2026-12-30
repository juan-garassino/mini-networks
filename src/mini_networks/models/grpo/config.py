"""Config for GRPO: the rlhf config (LM, corpus, PPO clip/KL knobs) plus `group_size`."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from mini_networks.models.rlhf.config import RLHFConfig


class GRPOConfig(RLHFConfig):
    """RLHFConfig + the group size; PPO's value-network knobs go unused.

    Reused fields: pretrain_epochs (stage 1), n_ppo_iters (= GRPO
    iterations, one prompt group each), rollout_max_new, rollout_temperature,
    ppo_clip, kl_coef, rlhf_lr.
    """

    model_name: str = "grpo"
    # Responses sampled PER PROMPT — the group whose mean reward is the
    # baseline. The paper uses 64; at mini scale 4-8 already shows the effect.
    group_size: int = 4
    prompts_per_iter: int = 1     # prompts per iteration, each with its own group

    # Tune a trained language model from the zoo instead of pretraining the
    # built-in small transformer: its registry name and its artifacts folder.
    base_model: str = ""          # e.g. "rayuela"; "" = stage 1 pretrains the built-in LM
    init_from: str = ""           # e.g. "runs/rayuela/<run>/artifacts" (required with base_model)
    # Filled in by training: the base model's own config, so a tuned checkpoint
    # can be rebuilt after the run it started from is gone.
    base_fields: dict = Field(default_factory=dict)

    # "heuristic": the archaic-word score. "judge": a small classifier trained
    # to tell real text from the reference model's own continuations; the
    # reward is the probability it gives to "real".
    reward: Literal["heuristic", "judge"] = "heuristic"
    judge_examples: int = 2048    # real and generated examples each, split between two judges
    judge_steps: int = 300
    judge_batch: int = 64
    judge_lr: float = 1e-3
    judge_d_model: int = 64
    judge_layers: int = 2
    report_prompts: int = 64      # held-back prompts for the before/after report
