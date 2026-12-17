"""GRPO: Group Relative Policy Optimization (DeepSeekMath, Shao et al. 2024,
arXiv 2402.03300).

The idea in one line: PPO needs a learned VALUE network to estimate the
baseline that turns rewards into advantages; GRPO deletes it. Instead, sample
a GROUP of G responses for the SAME prompt and use the group's own statistics
as the baseline:

    A_i = (r_i - mean(r_1..r_G)) / (std(r_1..r_G) + eps)

Every response is judged relative to its siblings — "better than the other
answers to this question" — which is exactly the signal a preference-style
reward provides, with zero extra parameters and no value-loss tuning.

One iteration (trainer.py):
    sample G responses for each of P prompts with the current policy
    A = group-normalised rewards                       [P, G]
    rho_t = pi(o_t) / pi_old(o_t)                      response tokens only
    loss = -mean(min(rho_t A, clip(rho_t, 1-eps, 1+eps) A)) + beta * KL(pi || pi_ref)
with pi_old the policy that sampled the group and pi_ref the frozen model the
tuning started from. KL uses the paper's estimator r - log r - 1, r = pi_ref/pi.

Two ways to use it:
  * default — the rlhf pipeline: pretrain the built-in small TransformerLM on
    Shakespeare, then tune it with the dense archaic-word reward. Contrast it
    with `rlhf` (PPO) on the same data.
  * `base_model` + `init_from` — tune ANY trained language model in the zoo
    (transformer, loopformer, engram, rayuela, ...). Nothing in the update
    looks inside the model: it needs forward(tokens) -> (logits, aux) and
    generate(), the contract every zoo LM already has.

Reward "judge" (the Judge class below) needs no hand-written rule and no
human: a small classifier is trained to tell real continuations of a prompt
from the reference model's own, and the reward is the probability it gives to
"real". A policy can learn the judge's blind spots instead of writing better
text, so a SECOND judge, trained on other examples and never used as a
reward, scores the same samples (check_before / check_after): if the reward
rises and the check does not, the policy fooled its judge.

Deliberately simplified: the response's scalar advantage is broadcast to
every token (no per-token credit), the judge is trained once and frozen
(no adversarial updates as in SeqGAN), and real human preferences are not
collected — RewardModel.bradley_terry_loss in models/rlhf is where they
would enter.
"""
from __future__ import annotations

import torch
import torch.nn as nn

from mini_networks.models.rlhf.model import RewardModel, shakespearean_score  # noqa: F401
from mini_networks.models.transformer.model import TransformerLM


class Judge(nn.Module):
    """tokens [B, T] -> one logit [B]: positive means "reads like real text".

    A small transformer of its own (it shares nothing with the policy), mean-
    pooled over positions.
    """

    def __init__(self, vocab_size: int, seq_len: int, d_model: int = 64, n_layers: int = 2):
        super().__init__()
        self.body = TransformerLM(vocab_size=vocab_size, d_model=d_model, n_heads=2, n_layers=n_layers,
                                  d_ff=2 * d_model, seq_len=seq_len, dropout=0.1)
        self.head = nn.Linear(d_model, 1)

    def forward(self, tokens: torch.Tensor) -> torch.Tensor:
        body = self.body
        positions = torch.arange(tokens.shape[1], device=tokens.device).unsqueeze(0)
        x = body.token_embed(tokens) + body.pos_embed(positions)
        for block in body.blocks:
            x, _ = block(x)
        return self.head(body.norm(x).mean(dim=1)).squeeze(-1)
