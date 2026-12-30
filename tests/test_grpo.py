"""GRPO: group-relative advantages, the anchor to the reference model, the
judge reward, and tuning a trained zoo model.

Motivated by models/grpo/{model,trainer}.py and by
models/rlhf/trainer.py::kl_to_reference, which replaced a penalty that pushed
the policy away from its reference.
"""
from __future__ import annotations

import copy
import tempfile

import pytest
import torch
import torch.nn.functional as F
import torch.optim as optim
import yaml

from mini_networks.core.logging.logger import Logger
from mini_networks.models.grpo import trainer as grpo_trainer
from mini_networks.models.grpo.config import GRPOConfig
from mini_networks.models.grpo.model import Judge
from mini_networks.models.grpo.trainer import (
    GRPOTrainer,
    clipped_surrogate,
    fit_judge,
    group_advantages,
    make_grpo_dataloader,
    prompt_bank,
    response_log_probs,
)
from mini_networks.models.rayuela.config import RayuelaConfig
from mini_networks.models.rayuela.trainer import RayuelaTrainer, make_rayuela_dataloader
from mini_networks.models.rlhf.config import RLHFConfig
from mini_networks.models.rlhf.trainer import RLHFTrainer, kl_to_reference
from mini_networks.models.transformer.model import TransformerLM

TEXT = ("the quick brown fox jumps over the lazy dog and thou art verily noble. " * 80)
PROMPT_LEN = 4


def tiny_lm(vocab: int = 12, seed: int = 0) -> TransformerLM:
    torch.manual_seed(seed)
    return TransformerLM(vocab_size=vocab, d_model=32, n_heads=2, n_layers=2, d_ff=64, seq_len=32, dropout=0.0)


def frozen(model):
    ref = copy.deepcopy(model).eval()
    for p in ref.parameters():
        p.requires_grad_(False)
    return ref


def true_kl(model, ref, tokens) -> float:
    """Exact KL(model || ref), averaged over positions."""
    model.eval()
    with torch.no_grad():
        lp, lr = F.log_softmax(model(tokens)[0], -1), F.log_softmax(ref(tokens)[0], -1)
    return (lp.exp() * (lp - lr)).sum(-1).mean().item()


class CountsToken(GRPOTrainer):
    """Reward = share of response tokens equal to TARGET (no judge, no text)."""
    TARGET = 3

    def _reward(self, tokens, prompt_len, judge=None):
        return (tokens[:, prompt_len:] == self.TARGET).float().mean(dim=1)


class MeanTokenReward(GRPOTrainer):
    """Reward = mean token id of the response, scaled to [0, 1): two samples almost never tie."""

    def _reward(self, tokens, prompt_len, judge=None):
        return tokens[:, prompt_len:].float().mean(dim=1) / self.model.token_embed.num_embeddings


class SameReward(GRPOTrainer):
    def _reward(self, tokens, prompt_len, judge=None):
        return torch.full((len(tokens),), 0.5)


def loop_config(**kw) -> GRPOConfig:
    return GRPOConfig(training_tier="L", device="cpu", **kw)


class TestPieces:
    def test_advantages_are_relative_to_the_group_not_the_batch(self):
        rewards = torch.tensor([[1.0, 2.0, 3.0], [10.0, 10.0, 40.0]])
        adv = group_advantages(rewards)
        assert torch.allclose(adv[0], torch.tensor([-1.0, 0.0, 1.0]), atol=1e-4)
        assert torch.allclose(adv[1], (rewards[1] - 20.0) / rewards[1].std(), atol=1e-4)
        assert torch.allclose(adv.mean(dim=1), torch.zeros(2), atol=1e-5)

    def test_equal_rewards_give_no_advantage(self):
        assert torch.equal(group_advantages(torch.full((2, 4), 0.7)), torch.zeros(2, 4))

    def test_log_probs_cover_the_response_and_nothing_else(self):
        model = tiny_lm().eval()
        tokens = torch.randint(0, 12, (3, 10))
        got = response_log_probs(model, tokens, PROMPT_LEN)
        assert got.shape == (3, 10 - PROMPT_LEN)
        for t in range(PROMPT_LEN, 10):
            logits, _ = model(tokens[:, :t])
            want = F.log_softmax(logits[:, -1], -1).gather(-1, tokens[:, t:t + 1]).squeeze(-1)
            assert torch.allclose(got[:, t - PROMPT_LEN], want, atol=1e-5)

    def test_kl_estimate_is_zero_only_where_the_models_agree(self):
        ref = torch.tensor([-1.0, -2.0, -0.5])
        assert kl_to_reference(ref.clone(), ref).item() == 0.0
        cur = torch.tensor([-0.5, -2.0, -1.5])
        d = ref - cur
        assert kl_to_reference(cur, ref).item() == pytest.approx((d.exp() - d - 1).mean().item())
        assert kl_to_reference(cur, ref).item() > 0

    def test_kl_gradient_pulls_each_token_back_toward_the_reference(self):
        ref = torch.tensor([-1.0, -1.0, -1.0])
        cur = torch.tensor([-0.5, -1.0, -2.0], requires_grad=True)   # above, equal, below
        kl_to_reference(cur, ref).backward()
        # descent subtracts the gradient: positive lowers the log-prob, negative raises it
        assert cur.grad[0] > 0 and cur.grad[1] == 0 and cur.grad[2] < 0

    def test_surrogate_stops_paying_once_the_ratio_passes_the_clip(self):
        old = torch.zeros(1, 4)
        adv = torch.tensor([[1.0]])
        current = torch.tensor([[0.05, 0.5, -0.05, -0.5]], requires_grad=True)   # ratios 1.05, 1.65, 0.95, 0.61
        clipped_surrogate(current, old, adv, clip=0.2).backward()
        # positive advantage: raising a ratio already above 1.2 earns nothing more;
        # one below 0.8 is still worth raising
        assert current.grad[0, 0] > 0 and current.grad[0, 1] == 0
        assert current.grad[0, 2] > 0 and current.grad[0, 3] > 0
        current = torch.tensor([[0.5, -0.5]], requires_grad=True)
        clipped_surrogate(current, old[:, :2], -adv, clip=0.2).backward()
        # negative advantage: lowering a ratio already under 0.8 earns nothing more
        assert current.grad[0, 0] < 0 and current.grad[0, 1] == 0

    def test_surrogate_equals_the_advantage_when_nothing_has_moved(self):
        logp = torch.randn(3, 5)
        adv = torch.tensor([[1.0], [-2.0], [0.5]])
        assert clipped_surrogate(logp, logp, adv, 0.2).item() == pytest.approx(adv.mean().item())


class TestRollouts:
    def test_the_last_prompts_are_held_back_for_the_report(self):
        ids = list(range(103))
        training, report = prompt_bank(ids, prompt_len=10, n_report=3)
        assert [p[0] for p in training] == [0, 10, 20, 30, 40, 50, 60]
        assert [p[0] for p in report] == [70, 80, 90]
        assert all(len(p) == 10 for p in training + report)
        # never more than half, never none
        assert [len(part) for part in prompt_bank(ids, 10, n_report=99)] == [5, 5]
        assert len(prompt_bank(ids, 10, n_report=0)[1]) == 1
        with pytest.raises(RuntimeError):
            prompt_bank(list(range(15)), 10, 1)

    def test_every_response_in_a_group_continues_the_same_prompt(self):
        model = tiny_lm()
        trainer = CountsToken()
        prompts = [[1, 2, 3, 4], [5, 6, 7, 8], [9, 10, 11, 0]]
        tokens, rewards = trainer._collect_group(model, loop_config(group_size=5), prompts, max_new=6)
        assert tokens.shape == (15, PROMPT_LEN + 6) and rewards.shape == (3, 5)
        groups = tokens.view(3, 5, -1)
        for p, prompt in enumerate(prompts):
            assert (groups[p, :, :PROMPT_LEN] == torch.tensor(prompt)).all()
        # rewards are laid out the same way: row p scores group p
        want = (groups[:, :, PROMPT_LEN:] == CountsToken.TARGET).float().mean(dim=2)
        assert torch.equal(rewards, want)


class TestAnchor:
    def test_with_no_reward_signal_nothing_pulls_on_the_policy(self):
        # Plain SGD at lr 1, so a parameter moves by exactly the gradient it gets.
        # (Adam would turn the 1e-7 of rounding noise between two copies of a
        # model into full-size steps and hide what the loss itself asks for.)
        model = tiny_lm()
        ref, before = frozen(model), copy.deepcopy(model.state_dict())
        trainer, config = SameReward(), loop_config(kl_coef=1.0)
        optimizer = optim.SGD(model.parameters(), lr=1.0)
        for _ in range(3):
            tokens, rewards = trainer._collect_group(model, config, [[1, 2, 3, 4], [5, 6, 7, 8]], max_new=8)
            assert rewards.shape == (2, 4)
            trainer._grpo_update(model, ref, optimizer, tokens, rewards, PROMPT_LEN, config)
        moved = max((value - before[key]).abs().max().item() for key, value in model.state_dict().items())
        assert moved < 1e-5      # the old penalty moved a parameter by 0.3 here

    def test_a_drifted_policy_is_pulled_back(self):
        model = tiny_lm()
        ref = frozen(tiny_lm(seed=1))                     # a different model: the policy starts far away
        probe = torch.randint(0, 12, (8, 16))
        start = true_kl(model, ref, probe)
        assert start > 0.01
        trainer, config = SameReward(), loop_config(kl_coef=1.0, ppo_epochs=1)
        optimizer = optim.AdamW(model.parameters(), lr=3e-3, weight_decay=0.0)
        for i in range(60):
            tokens, rewards = trainer._collect_group(model, config, [[i % 12, 1, 2, 3]], max_new=12)
            trainer._grpo_update(model, ref, optimizer, tokens, rewards, PROMPT_LEN, config)
        assert true_kl(model, ref, probe) < 0.5 * start

    def test_ppo_penalty_no_longer_pushes_the_policy_away(self, monkeypatch):
        # rlhf centres rewards on 0.5, so a reward of 0.5 leaves the penalty as the
        # only force; SGD in place of AdamW for the reason given above
        monkeypatch.setattr(optim, "AdamW", lambda params, lr: optim.SGD(params, lr=lr))
        model = tiny_lm()
        ref = frozen(model)
        probe = torch.randint(0, 12, (8, 16))
        config = RLHFConfig(training_tier="L", device="cpu", kl_coef=1.0, rlhf_lr=1e-2, ppo_epochs=1)
        trainer = RLHFTrainer()
        for _ in range(20):
            rollouts = [{"full_tokens": model.generate(torch.randint(0, 12, (1, 4)), max_new_tokens=12),
                         "reward": 0.5} for _ in range(4)]
            trainer._ppo_update(model, ref, rollouts, config)
        assert true_kl(model, ref, probe) < 1e-6     # the old penalty reached 1.3e-3 here


class TestLearning:
    def test_the_rewarded_token_becomes_more_likely(self):
        model = tiny_lm()
        ref = frozen(model)
        trainer, config = CountsToken(), loop_config(kl_coef=0.0, group_size=8, ppo_epochs=2)
        optimizer = optim.AdamW(model.parameters(), lr=3e-3, weight_decay=0.0)
        prompts = [[1, 2, 4, 5], [6, 7, 8, 9], [0, 1, 0, 1], [9, 8, 7, 6]]
        torch.manual_seed(0)
        first = trainer._collect_group(model, config, prompts, max_new=12)[1].mean().item()
        for _ in range(40):
            tokens, rewards = trainer._collect_group(model, config, prompts, max_new=12)
            trainer._grpo_update(model, ref, optimizer, tokens, rewards, PROMPT_LEN, config)
        last = trainer._collect_group(model, config, prompts, max_new=12)[1].mean().item()
        assert first < 0.2 and last > first + 0.3


class TestJudge:
    def _separable(self):
        real = torch.randint(0, 6, (200, 10))        # tokens 0-5
        fake = torch.randint(6, 12, (200, 10))       # tokens 6-11
        return real, fake

    def test_a_judge_learns_real_from_generated_and_scores_real_high(self):
        torch.manual_seed(0)
        real, fake = self._separable()
        tokens, labels = torch.cat([real, fake]), torch.cat([torch.ones(200), torch.zeros(200)])
        judge, accuracy = fit_judge(tokens, labels, loop_config(judge_steps=80, judge_batch=32), vocab_size=12)
        assert accuracy == 1.0
        assert not any(p.requires_grad for p in judge.parameters()) and not judge.training
        trainer = GRPOTrainer()
        trainer.judge = judge
        assert trainer._reward(real[:20], PROMPT_LEN).min() > 0.9
        assert trainer._reward(fake[:20], PROMPT_LEN).max() < 0.1

    def test_the_two_judges_never_see_the_same_example(self, monkeypatch):
        seen = []

        def record(tokens, labels, config, vocab_size):
            seen.append((tokens.clone(), labels.clone()))
            return Judge(vocab_size, tokens.shape[1]), 0.5

        monkeypatch.setattr(grpo_trainer, "fit_judge", record)
        torch.manual_seed(0)
        ref = tiny_lm(vocab=50).eval()
        ids = torch.randperm(5000).remainder(50).tolist()
        config = loop_config(judge_examples=40)
        GRPOTrainer()._train_judges(config, ref, ids, PROMPT_LEN, max_new=8, vocab_size=50)
        (reward_x, reward_y), (check_x, check_y) = seen
        assert reward_x.shape == check_x.shape == (40, PROMPT_LEN + 8)
        # each judge gets real (1) and generated (0) in equal parts
        assert reward_y.tolist() == check_y.tolist() == [1.0] * 20 + [0.0] * 20
        rows = lambda x: {tuple(r) for r in x.tolist()}
        assert not rows(reward_x) & rows(check_x)
        # a generated example keeps the real prompt it continues
        windows = {tuple(ids[s:s + PROMPT_LEN]) for s in range(len(ids) - PROMPT_LEN)}
        assert all(tuple(r[:PROMPT_LEN]) in windows for r in reward_x[20:].tolist())


class RecordsPrompts(GRPOTrainer):
    def __init__(self):
        super().__init__()
        self.prompt_batches = []

    def _collect_group(self, model, config, prompts, max_new):
        self.prompt_batches.append([tuple(p) for p in prompts])
        return super()._collect_group(model, config, prompts, max_new)


def metric_rows(logger: Logger) -> dict[str, list]:
    import json
    rows: dict[str, list] = {}
    for line in open(logger.run_dir / "metrics.jsonl"):
        entry = json.loads(line)
        rows.setdefault(entry["key"], []).append(entry["value"])
    return rows


class TestTrainerDefaultPath:
    def _config(self, tmp, **kw) -> GRPOConfig:
        path = f"{tmp}/text.txt"
        open(path, "w").write(TEXT)
        return GRPOConfig(fast_demo=True, device="cpu", text_file=path, output_dir=tmp,
                          checkpoint_root=tmp, **kw)

    def test_train_eval_infer_and_checkpoint_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            trainer, logger = RecordsPrompts(), Logger(run_name="grpo", output_dir=tmp)
            trainer.train(config, make_grpo_dataloader(config, "train"), logger)

            rows = metric_rows(logger)
            assert {"pretrain_loss", "grpo_loss", "avg_reward", "kl", "reward_before", "reward_after"} <= set(rows)
            assert trainer.report == {"reward_before": rows["reward_before"][0],
                                      "reward_after": rows["reward_after"][0]}
            # before, one training batch, after — and the report prompts are not trained on
            before, training, after = trainer.prompt_batches
            assert before == after and not set(before) & set(training)

            test_dl = make_grpo_dataloader(config, "test")
            torch.manual_seed(0)
            metrics = trainer.evaluate(config, test_dl, logger)
            fresh = GRPOTrainer()
            fresh.load_checkpoint(config, logger.artifacts_dir)
            torch.manual_seed(0)
            assert fresh.evaluate(config, test_dl, logger)["eval_loss"] == pytest.approx(metrics["eval_loss"])
            out = fresh.infer(config, {"prompt": "the quick", "max_new_tokens": 8})
            assert out["generated"].startswith("the quick") and 0.0 <= out["reward"] <= 1.0

    @pytest.mark.parametrize("accuracy, warns", [(0.5, True), (0.59, True), (0.9, False)])
    def test_a_judge_near_chance_is_called_out(self, caplog, accuracy, warns):
        class FixedAccuracy(GRPOTrainer):
            def _train_judges(self, config, ref, ids, prompt_len, max_new, vocab_size):
                judge = Judge(vocab_size, prompt_len + max_new)
                return judge, judge, {"judge_accuracy": accuracy, "check_accuracy": 0.9}

        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp, reward="judge")
            trainer, logger = FixedAccuracy(), Logger(run_name="weak", output_dir=tmp)
            with caplog.at_level("WARNING", logger="mini_networks.models.grpo.trainer"):
                trainer.train(config, make_grpo_dataloader(config, "train"), logger)
            warned = any("cannot tell real text from generated" in r.getMessage() for r in caplog.records)
            assert warned is warns

    def test_judge_reward_trains_a_judge_and_an_independent_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp, reward="judge")
            trainer, logger = GRPOTrainer(), Logger(run_name="grpo-judge", output_dir=tmp)
            trainer.train(config, make_grpo_dataloader(config, "train"), logger)
            assert set(trainer.report) == {"judge_accuracy", "check_accuracy", "reward_before", "reward_after",
                                           "check_before", "check_after"}
            assert all(0.0 <= v <= 1.0 for v in trainer.report.values())
            assert isinstance(trainer.judge, Judge)
            rows = metric_rows(logger)
            assert rows["check_after"] == [trainer.report["check_after"]]
            assert 0.0 < rows["avg_reward"][0] < 1.0


class TestTuningAZooModel:
    def _base(self, tmp):
        """A nano Rayuela checkpoint, as `main.py train --model rayuela` leaves it."""
        path = f"{tmp}/text.txt"
        open(path, "w").write(TEXT)
        config = RayuelaConfig(fast_demo=True, device="cpu", text_file=path, seq_len=32,
                               output_dir=tmp, checkpoint_root=tmp)
        trainer, logger = RayuelaTrainer(), Logger(run_name="base", output_dir=f"{tmp}/base")
        torch.manual_seed(0)
        trainer.train(config, make_rayuela_dataloader(config, "train"), logger)
        return trainer, config, path, str(logger.artifacts_dir)

    def test_grpo_tunes_a_trained_rayuela_and_reloads_without_the_original_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, base_config, path, artifacts = self._base(tmp)
            start = copy.deepcopy(base.model.state_dict())
            config = GRPOConfig(fast_demo=True, device="cpu", base_model="rayuela", init_from=artifacts,
                                rlhf_lr=1e-2, kl_coef=0.0, output_dir=tmp, checkpoint_root=tmp)
            trainer, logger = MeanTokenReward(), Logger(run_name="tuned", output_dir=f"{tmp}/tuned")
            train_dl = make_grpo_dataloader(config, "train")
            # the base model's own data pipeline: its text, its vocabulary
            assert train_dl.dataset.file_path == path
            assert train_dl.dataset.vocab_size == base.model.token_embed.num_embeddings
            torch.manual_seed(0)
            trainer.train(config, train_dl, logger)

            # started from the checkpoint (the frozen reference is it, untouched) and moved
            for key, value in trainer.ref_model.state_dict().items():
                assert torch.equal(value, start[key]), key
            tuned = trainer.model.state_dict()
            assert tuned.keys() == start.keys()
            assert any(not torch.equal(tuned[k], start[k]) for k in tuned)
            assert "pretrain_loss" not in metric_rows(logger)

            # evaluation is the base model's own: the elastic-depth curve comes with it
            test_dl = make_grpo_dataloader(config, "test")
            torch.manual_seed(0)
            metrics = trainer.evaluate(config, test_dl, logger)
            assert {"eval_loss", "eval_bpc", "eval_loss_m1", "eval_loss_no_memory"} <= set(metrics)

            # the saved config alone rebuilds the tuned model, with the original run gone
            saved = yaml.safe_load((logger.run_dir / "config.yaml").read_text())
            assert saved["base_fields"]["seq_len"] == 32 and saved["base_fields"]["model_name"] == "rayuela"
            reloaded_config = GRPOConfig(**{**saved, "init_from": f"{tmp}/deleted/artifacts"})
            fresh = GRPOTrainer()
            fresh.load_checkpoint(reloaded_config, logger.artifacts_dir)
            for key, value in fresh.model.state_dict().items():
                assert torch.equal(value, tuned[key]), key
            torch.manual_seed(0)
            again = fresh.evaluate(reloaded_config, make_grpo_dataloader(reloaded_config, "test"), logger)
            assert again["eval_loss"] == pytest.approx(metrics["eval_loss"])
            assert isinstance(fresh.infer(reloaded_config, {"prompt": "the quick", "max_new_tokens": 8})["generated"], str)

    def test_a_dataset_with_another_vocabulary_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, artifacts = self._base(tmp)
            other = f"{tmp}/other.txt"
            open(other, "w").write("0123456789 " * 400)
            config = GRPOConfig(fast_demo=True, device="cpu", base_model="rayuela", init_from=artifacts)
            trainer = GRPOTrainer()
            trainer.load_checkpoint(config, artifacts)
            wrong = make_grpo_dataloader(config.model_copy(update={"text_file": other}), "test")
            with pytest.raises(ValueError, match="tokens"):
                trainer.evaluate(config, wrong, None)

    def test_base_model_needs_a_known_name_and_a_checkpoint(self):
        with pytest.raises(ValueError, match="registry"):
            make_grpo_dataloader(GRPOConfig(base_model="nope", init_from="x"))
        with pytest.raises(ValueError, match="init_from"):
            make_grpo_dataloader(GRPOConfig(base_model="rayuela"))
