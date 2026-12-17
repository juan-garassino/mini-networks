"""GRPO trainer: group-relative advantages, no value net.

Tunes rlhf's built-in small LM (the default) or any trained language model
in the zoo (config.base_model + config.init_from). See model.py.
"""
from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any

import torch
import torch.nn.functional as F
import torch.optim as optim
from torch.utils.data import DataLoader

from mini_networks.core.checkpoints import config_from_yaml, portable_config
from mini_networks.core.config import BaseConfig
from mini_networks.core.logging.logger import Logger
from mini_networks.models.grpo.config import GRPOConfig
from mini_networks.models.grpo.model import Judge
from mini_networks.models.rlhf.model import shakespearean_score
from mini_networks.models.rlhf.trainer import (
    RLHFTrainer,
    kl_to_reference,
    make_rlhf_dataloader,
)

log = logging.getLogger(__name__)

# A judge under this held-out accuracy is close to a coin flip. On 2026-12-14 a
# judge at 0.47 was maximised to reward 1.00 in 200 iterations while the policy
# collapsed into capital-letter gibberish (held-out 1.95 -> 2.58 bits/char).
WEAK_JUDGE = 0.6


def response_log_probs(model, tokens: torch.Tensor, prompt_len: int) -> torch.Tensor:
    """log p(token | everything before it) for the response tokens only:
    tokens [N, T] -> [N, T - prompt_len]. The prompt was given, not chosen."""
    logits, _ = model(tokens[:, :-1])
    log_probs = F.log_softmax(logits, dim=-1).gather(-1, tokens[:, 1:].unsqueeze(-1)).squeeze(-1)
    return log_probs[:, prompt_len - 1:]


def group_advantages(rewards: torch.Tensor) -> torch.Tensor:
    """rewards [P, G] -> A_i = (r_i - group mean) / (group std + eps): each
    response against its siblings for the same prompt."""
    centred = rewards - rewards.mean(dim=1, keepdim=True)
    return centred / (rewards.std(dim=1, keepdim=True) + 1e-6)


def clipped_surrogate(current: torch.Tensor, old: torch.Tensor, advantages: torch.Tensor,
                      clip: float) -> torch.Tensor:
    """mean over tokens of min(rho A, clip(rho, 1-clip, 1+clip) A), rho = pi / pi_old.
    Once a token's ratio has moved past the clip in the direction its advantage
    rewards, it stops contributing gradient."""
    ratio = (current - old).exp()
    return torch.min(ratio * advantages, ratio.clamp(1 - clip, 1 + clip) * advantages).mean()


def prompt_bank(ids: list[int], prompt_len: int, n_report: int) -> tuple[list[list[int]], list[list[int]]]:
    """Cut the corpus into back-to-back prompts and hold the last ones back:
    (training prompts, report prompts). The report never trains on its own."""
    prompts = [ids[i: i + prompt_len] for i in range(0, len(ids) - prompt_len + 1, prompt_len)]
    if len(prompts) < 2:
        raise RuntimeError("GRPO needs a text long enough for at least two prompts.")
    n_report = max(1, min(n_report, len(prompts) // 2))
    return prompts[:-n_report], prompts[-n_report:]


def fit_judge(tokens: torch.Tensor, labels: torch.Tensor, config: GRPOConfig,
              vocab_size: int) -> tuple[Judge, float]:
    """Train one Judge on (tokens [N, T], labels [N]: 1 real, 0 generated).
    Returns it frozen, with its accuracy on a tenth it never trained on."""
    order = torch.randperm(len(tokens), device=tokens.device)
    tokens, labels = tokens[order], labels[order]
    held = max(2, len(tokens) // 10)
    judge = Judge(vocab_size, tokens.shape[1], config.judge_d_model, config.judge_layers).to(tokens.device)
    optimizer = optim.AdamW(judge.parameters(), lr=config.judge_lr)
    train_tokens, train_labels = tokens[held:], labels[held:]
    judge.train()
    for _ in range(config.limit_steps(config.judge_steps, s_cap=2, m_cap=50)):
        pick = torch.randint(0, len(train_tokens), (config.judge_batch,), device=tokens.device)
        loss = F.binary_cross_entropy_with_logits(judge(train_tokens[pick]), train_labels[pick])
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()
    judge.eval()
    for p in judge.parameters():
        p.requires_grad_(False)
    with torch.no_grad():
        accuracy = ((judge(tokens[:held]) > 0).float() == labels[:held]).float().mean().item()
    return judge, accuracy


def base_parts(config: GRPOConfig) -> tuple:
    """(ConfigClass, TrainerClass, dataloader_fn) of the zoo model being tuned."""
    from mini_networks.core.registry import get_model_registry

    registry = get_model_registry()
    if config.base_model not in registry:
        raise ValueError(f"base_model {config.base_model!r} is not in the model registry")
    return registry[config.base_model]


def base_config(config: GRPOConfig):
    """The base model's own config: read from the run it was trained in, or,
    for a tuned checkpoint, from the copy training stored in base_fields. Its
    tier is kept, so the text and vocabulary are the ones the model knows."""
    ConfigClass = base_parts(config)[0]
    if config.base_fields:
        base = portable_config(ConfigClass, config.base_fields, config.device)
    elif config.init_from:
        base = config_from_yaml(ConfigClass, Path(config.init_from).resolve().parent / "config.yaml", config.device)
    else:
        raise ValueError("base_model needs init_from: the artifacts folder of the trained model")
    update: dict[str, Any] = {"data_root": config.data_root, "resume": False}
    if config.text_file:
        update["text_file"] = config.text_file
    return base.model_copy(update=update)


class GRPOTrainer(RLHFTrainer):
    """Two-stage trainer: next-token pretraining (or a trained zoo model), then
    group-relative policy updates.

    Stage 1 fits the rlhf TransformerLM, or loads `config.base_model`'s
    checkpoint; a frozen deep copy becomes the reference. With a judge
    reward, two small classifiers learn real text against the reference's
    continuations (one is the reward, the other checks it). Stage 2, per
    iteration: sample G responses for each of P prompts, z-normalise the
    rewards within each group, and take clipped-ratio steps anchored to the
    reference by a KL term.
    """

    def __init__(self):
        super().__init__()
        self.base: tuple | None = None    # (trainer, config) of the zoo model being tuned
        self.judge: Judge | None = None
        self.report: dict[str, float] = {}

    def _open_base(self, config: GRPOConfig) -> tuple:
        self.base = (base_parts(config)[1](), base_config(config))
        return self.base

    # ------------------------------------------------------------------
    # Reward
    # ------------------------------------------------------------------

    def _reward(self, tokens: torch.Tensor, prompt_len: int, judge: Judge | None = None) -> torch.Tensor:
        """One reward in [0, 1] per sequence, tokens [N, T] -> [N]: the judge's
        probability that prompt + response is real text, or, without a judge,
        the heuristic score of the response's text."""
        judge = judge or self.judge
        if judge is not None:
            with torch.no_grad():
                return torch.sigmoid(judge(tokens))
        texts = [self.tokenizer.decode(row[prompt_len:].tolist()) if self.tokenizer else "" for row in tokens]
        return torch.tensor([shakespearean_score(t) for t in texts], dtype=torch.float32, device=tokens.device)

    def _train_judges(self, config: GRPOConfig, ref, ids: list[int], prompt_len: int, max_new: int,
                      vocab_size: int) -> tuple[Judge, Judge, dict[str, float]]:
        """Real windows of the corpus against the same prompts continued by the
        reference model. The examples are dealt alternately to two judges: one
        becomes the reward, the other only checks it."""
        n = max(8, config.limit_steps(config.judge_examples, s_cap=8, m_cap=128))
        length = prompt_len + max_new
        starts = torch.randint(0, max(1, len(ids) - length), (n,)).tolist()
        real = torch.tensor([ids[s: s + length] for s in starts], dtype=torch.long, device=config.device)
        with torch.no_grad():
            fake = torch.cat([
                ref.generate(chunk[:, :prompt_len], max_new_tokens=max_new, temperature=config.rollout_temperature)
                for chunk in real.split(256)
            ])
        judges, accuracy = [], {}
        for name, half in (("judge", slice(0, None, 2)), ("check", slice(1, None, 2))):
            tokens = torch.cat([real[half], fake[half]])
            labels = torch.cat([torch.ones(len(real[half])), torch.zeros(len(fake[half]))]).to(config.device)
            judge, accuracy[f"{name}_accuracy"] = fit_judge(tokens, labels, config, vocab_size)
            judges.append(judge)
        return judges[0], judges[1], accuracy

    # ------------------------------------------------------------------
    # One iteration
    # ------------------------------------------------------------------

    def _collect_group(self, model, config: GRPOConfig, prompts: list[list[int]],
                       max_new: int) -> tuple[torch.Tensor, torch.Tensor]:
        """G sampled responses for each of P prompts — the group is the baseline.
        Returns tokens [P*G, prompt_len + max_new] and rewards [P, G]."""
        g = max(2, config.limit_steps(config.group_size, s_cap=2, m_cap=4))
        prompt = torch.tensor(prompts, dtype=torch.long, device=config.device).repeat_interleave(g, dim=0)
        with torch.no_grad():
            tokens = model.generate(prompt, max_new_tokens=max_new, temperature=config.rollout_temperature)
        return tokens, self._reward(tokens, len(prompts[0])).view(len(prompts), g)

    def _grpo_update(self, model, ref_model, optimizer, tokens: torch.Tensor, rewards: torch.Tensor,
                     prompt_len: int, config: GRPOConfig) -> tuple[float, float]:
        """Clipped-ratio steps on one batch of groups, anchored to the reference.
        Returns the last step's (loss, KL estimate)."""
        advantages = group_advantages(rewards).reshape(-1, 1)   # one per response, broadcast over its tokens
        model.eval()   # dropout off, so the ratio to the policy that sampled starts at exactly 1
        with torch.no_grad():
            old = response_log_probs(model, tokens, prompt_len)
            reference = response_log_probs(ref_model, tokens, prompt_len)
        for _ in range(config.limit_steps(config.ppo_epochs, s_cap=1, m_cap=2)):
            current = response_log_probs(model, tokens, prompt_len)
            kl = kl_to_reference(current, reference)
            loss = -clipped_surrogate(current, old, advantages, config.ppo_clip) + config.kl_coef * kl
            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
        return loss.item(), kl.item()

    # ------------------------------------------------------------------
    # BaseTrainer contract
    # ------------------------------------------------------------------

    def train(self, config: BaseConfig, dataloader: DataLoader, logger: Logger) -> None:
        """Pretrain, freeze a reference copy, then run the GRPO iterations.

        Prompts are consecutive min(16, seq_len // 4)-token slices of the
        corpus; iteration i uses prompt i (mod the prompt count).
        """
        assert isinstance(config, GRPOConfig)
        ds = dataloader.dataset
        corpus = getattr(ds, "text", "")
        if not corpus:
            raise RuntimeError("GRPO dataset did not expose raw text for prompts.")

        if config.base_model:
            log.info("  [GRPO] tuning %s from %s", config.base_model, config.init_from)
            base_trainer, base_cfg = self._open_base(config)
            base_trainer.load_checkpoint(base_cfg, config.init_from)
            model, self.tokenizer = base_trainer.model, base_trainer.tokenizer
            vocab_size, seq_len, offset = model.token_embed.num_embeddings, base_cfg.seq_len, 0
            effective = config.model_copy(update={"vocab_size": vocab_size, "base_fields": base_cfg.model_dump()})
            logger.log_config(effective.model_dump())
        else:
            if hasattr(ds, "tokenizer"):
                self.tokenizer = ds.tokenizer
                vocab_size = ds.vocab_size
            else:
                vocab_size = config.vocab_size
            effective = config.model_copy(update={"vocab_size": vocab_size})
            logger.log_config(effective.model_dump())
            log.info("  [GRPO] Stage 1: pretraining LM")
            model = self._pretrain(effective, dataloader, logger, vocab_size)
            seq_len, offset = config.seq_len, config.tier_epochs(config.pretrain_epochs, medium_cap=2)
        self.model = model
        ref = copy.deepcopy(model)
        ref.eval()
        for p in ref.parameters():
            p.requires_grad_(False)
        self.ref_model = ref

        ids = self.tokenizer.encode(corpus) if self.tokenizer else [ord(c) % vocab_size for c in corpus]
        prompt_len = min(16, seq_len // 4)
        max_new = min(config.limit_steps(config.rollout_max_new, s_cap=8, m_cap=16), seq_len - prompt_len)
        prompts, report_prompts = prompt_bank(
            ids, prompt_len, config.limit_steps(config.report_prompts, s_cap=2, m_cap=8))

        check, self.report = None, {}
        if config.reward == "judge":
            log.info("  [GRPO] training the judge and its check")
            self.judge, check, self.report = self._train_judges(effective, ref, ids, prompt_len, max_new, vocab_size)
            log.info("  [GRPO] held-out accuracy: judge %.3f, check %.3f",
                     self.report["judge_accuracy"], self.report["check_accuracy"])
            if self.report["judge_accuracy"] < WEAK_JUDGE:
                log.warning("  [GRPO] the judge cannot tell real text from generated (accuracy %.3f): "
                            "its reward is noise and the policy will learn that noise. "
                            "Raise judge_examples / judge_steps.", self.report["judge_accuracy"])
        self.report.update(self._score("before", ref, effective, report_prompts, max_new, check))

        # no weight decay: the reference is the only thing pulling the policy back
        optimizer = optim.AdamW(model.parameters(), lr=config.rlhf_lr, weight_decay=0.0)
        n_iters = config.limit_steps(config.n_ppo_iters, s_cap=1, m_cap=2)
        per_iter = max(1, config.limit_steps(config.prompts_per_iter, s_cap=1, m_cap=2))
        log.info("  [GRPO] Stage 2: group-relative fine-tuning")
        for it in range(n_iters):
            batch = [prompts[(it * per_iter + j) % len(prompts)] for j in range(per_iter)]
            tokens, rewards = self._collect_group(model, effective, batch, max_new)
            loss, kl = self._grpo_update(model, ref, optimizer, tokens, rewards, prompt_len, effective)
            avg_reward = rewards.mean().item()
            logger.log_metrics(offset + it, {"grpo_loss": loss, "avg_reward": avg_reward, "kl": kl})
            log.info(f"    GRPO iter {it}  loss {loss:.4f}  reward {avg_reward:.4f}  kl {kl:.5f}")

        self.report.update(self._score("after", model, effective, report_prompts, max_new, check))
        logger.log_metrics(offset + n_iters, self.report)
        torch.save(model.state_dict(), logger.artifact_path("model.pt"))
        if self.tokenizer:
            self.tokenizer.save(str(logger.artifact_path("tokenizer.json")))

    def _score(self, when: str, model, config: GRPOConfig, prompts: list[list[int]], max_new: int,
               check: Judge | None) -> dict[str, float]:
        """Mean reward of fresh samples on the held-back prompts, and the same
        samples scored by the check judge when there is one."""
        tokens, rewards = self._collect_group(model, config, prompts, max_new)
        scores = {f"reward_{when}": rewards.mean().item()}
        if check is not None:
            scores[f"check_{when}"] = self._reward(tokens, len(prompts[0]), judge=check).mean().item()
        return scores

    def evaluate(self, config: BaseConfig, dataloader: DataLoader, logger: Logger) -> dict:
        assert isinstance(config, GRPOConfig)
        if not config.base_model:
            return super().evaluate(config, dataloader, logger)
        if self.base is None or self.model is None:
            raise RuntimeError("Model not loaded.")
        trainer, base_cfg = self.base
        ds_vocab = getattr(dataloader.dataset, "vocab_size", None)
        model_vocab = self.model.token_embed.num_embeddings
        if ds_vocab is not None and ds_vocab != model_vocab:
            raise ValueError(f"the dataset has {ds_vocab} tokens and the checkpoint {model_vocab}: "
                             "evaluate on the text file the base model was trained on")
        return trainer.evaluate(base_cfg, dataloader, logger)

    def infer(self, config: BaseConfig, inputs: Any) -> Any:
        assert isinstance(config, GRPOConfig)
        if not config.base_model:
            return super().infer(config, inputs)
        if self.base is None:
            raise RuntimeError("Model not loaded.")
        trainer, base_cfg = self.base
        return trainer.infer(base_cfg, inputs)

    def load_checkpoint(self, config: BaseConfig, artifacts_dir) -> None:
        assert isinstance(config, GRPOConfig)
        if not config.base_model:
            return super().load_checkpoint(config, artifacts_dir)
        trainer, base_cfg = self._open_base(config)
        trainer.load_checkpoint(base_cfg, artifacts_dir)
        self.model, self.tokenizer = trainer.model, trainer.tokenizer


def make_grpo_dataloader(config: GRPOConfig, split: str = "train") -> DataLoader:
    """rlhf's loader, or, when a zoo model is tuned, that model's own loader
    (same text, tokenizer and tier as it was trained with)."""
    if not config.base_model:
        return make_rlhf_dataloader(config, split=split)
    return base_parts(config)[2](base_config(config), split)
