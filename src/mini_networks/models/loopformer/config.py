"""Config for the mini LoopFormer language model."""
from __future__ import annotations

from pydantic import Field

from mini_networks.models.transformer.config import TransformerConfig


class LoopformerConfig(TransformerConfig):
    """Mini LoopFormer (arXiv 2602.11451) as a first-class zoo entry.

    Same char-level corpus, tokenizer, and trainer contract as `transformer`,
    so eval_loss is a direct comparison: `transformer` at n_layers=2 has the
    same parameters, at n_layers=16 the same compute.
    """

    model_name: str = "loopformer"

    n_layers: int = 2            # k: distinct blocks, reused on every pass
    max_loops: int = 8           # L: passes at full depth (compute = k * L block calls)
    d_ff: int = 320              # 2.5 x d_model, the paper's ratio
    n_prelude: int = 0           # ordinary (unshared) layers run once BEFORE the loop
    n_coda: int = 0              # ordinary (unshared) layers run once AFTER the loop
    time_freq_dim: int = 64      # sinusoid width of the t / dt embedders (paper: 256)

    # --- shortcut-consistency objective (paper values) ---
    short_ce_weight: float = 0.1      # CE on the random short trajectory
    consistency_weight: float = 0.1   # MSE(short final state, stop-grad full final state)

    # eval_loss_m<M> is reported for each M <= max_loops (a list, not a tuple:
    # yaml.dump writes a tuple into config.yaml as a !!python/tuple tag, which
    # safe loaders refuse to read back)
    eval_budgets: list[int] = Field(default_factory=lambda: [1, 2, 4, 8])
