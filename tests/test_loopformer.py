"""Tests for mini LoopFormer: schedules, conditioning, the three-term objective, trainer."""
import os
import tempfile

import pytest
import torch

from mini_networks.core.logging.logger import Logger
from mini_networks.models.loopformer.config import LoopformerConfig
from mini_networks.models.loopformer.model import (
    LoopFormerLM,
    sample_short_schedule,
    uniform_schedule,
)
from mini_networks.models.loopformer.trainer import (
    LoopformerTrainer,
    make_loopformer_dataloader,
)

DATA_ROOT = os.environ.get("MINI_TEST_DATA_ROOT", "/tmp/mini_networks_test_data")


def _tiny(**kw) -> LoopFormerLM:
    torch.manual_seed(0)
    args = dict(vocab_size=20, d_model=16, n_heads=2, n_shared=2, max_loops=4,
                d_ff=32, seq_len=12, dropout=0.0, time_freq_dim=8)
    args.update(kw)
    return LoopFormerLM(**args)


class TestSchedules:
    def test_uniform_covers_unit_interval(self):
        for loops in (1, 3, 8):
            steps = uniform_schedule(loops)
            assert len(steps) == loops
            assert sum(steps) == pytest.approx(1.0)

    def test_short_schedule_is_shorter_on_grid_and_sums_to_one(self):
        g = torch.Generator().manual_seed(0)
        L = 8
        lengths = set()
        for _ in range(300):
            steps = sample_short_schedule(L, g)
            lengths.add(len(steps))
            assert 1 <= len(steps) <= L - 1
            assert sum(steps) == pytest.approx(1.0)
            for dt in steps:
                units = dt * L
                assert units == pytest.approx(round(units))   # a multiple of 1/L
                assert round(units) >= 1
        assert lengths == set(range(1, L))                    # every length is reachable

    def test_single_loop_model_has_only_the_full_step(self):
        assert sample_short_schedule(1) == [1.0]


class TestModel:
    def test_shapes_and_zero_aux(self):
        model = _tiny()
        logits, aux = model(torch.randint(0, 20, (3, 12)))
        assert logits.shape == (3, 12, 20)
        assert aux.item() == 0.0

    def test_default_forward_is_the_full_uniform_trajectory(self):
        model = _tiny().eval()
        x = torch.randint(0, 20, (2, 12))
        default, _ = model(x)
        explicit, _ = model(x, loops=model.max_loops)
        via_run, _ = model.run(x, uniform_schedule(model.max_loops))
        assert torch.equal(default, explicit)
        assert torch.equal(default, via_run)

    def test_budget_changes_the_output(self):
        model = _tiny().eval()
        x = torch.randint(0, 20, (2, 12))
        full, _ = model(x)
        short, _ = model(x, loops=1)
        assert not torch.allclose(full, short)

    def test_blocks_are_shared_across_passes(self):
        """Depth costs no parameters: 2 loops and 8 loops are the same size."""
        n2 = sum(p.numel() for p in _tiny(max_loops=2).parameters())
        n8 = sum(p.numel() for p in _tiny(max_loops=8).parameters())
        assert n2 == n8

    def test_head_is_tied_to_the_embedding(self):
        model = _tiny()
        assert model.lm_head.weight is model.token_embed.weight

    def test_causal(self):
        """Changing a future token must not change any earlier logit."""
        model = _tiny().eval()
        a = torch.randint(0, 20, (1, 12))
        b = a.clone()
        b[0, 8] = (b[0, 8] + 1) % 20
        la, _ = model(a)
        lb, _ = model(b)
        assert not torch.equal(a, b)
        assert torch.allclose(la[:, :8], lb[:, :8], atol=1e-6)
        assert not torch.allclose(la[:, 8:], lb[:, 8:], atol=1e-6)

    def test_conditioning_reaches_the_block(self):
        """Same number of passes, different step sizes -> different output."""
        model = _tiny().eval()
        x = torch.randint(0, 20, (2, 12))
        coarse_then_fine, _ = model.run(x, [0.75, 0.25])
        fine_then_coarse, _ = model.run(x, [0.25, 0.75])
        assert not torch.allclose(coarse_then_fine, fine_then_coarse)

    @pytest.mark.parametrize("embedder", ["embed_t", "embed_dt"])
    def test_time_and_step_size_each_reach_the_block(self, embedder):
        """Silencing ONE embedder (time, or step size) must change the output."""
        model = _tiny().eval()
        x = torch.randint(0, 20, (2, 12))
        before, _ = model.run(x, [0.5, 0.5])
        last = getattr(model, embedder).mlp[-1]
        with torch.no_grad():
            last.weight.zero_()
            last.bias.zero_()
        after, _ = model.run(x, [0.5, 0.5])
        assert not torch.allclose(before, after)

    def test_prelude_and_coda_are_unshared_layers_run_once(self):
        plain = _tiny()
        model = _tiny(n_prelude=1, n_coda=2)
        assert (len(model.prelude), len(model.blocks), len(model.coda)) == (1, 2, 2)
        assert list(plain.state_dict()) == [k for k in model.state_dict()
                                            if not k.startswith(("prelude.", "coda."))]
        per_block = sum(p.numel() for p in plain.blocks[0].parameters())
        count = lambda m: sum(p.numel() for p in m.parameters())
        assert count(model) == count(plain) + 3 * per_block

        calls = {"prelude": 0, "loop": 0, "coda": 0}
        for name, blocks in (("prelude", model.prelude), ("loop", model.blocks), ("coda", model.coda)):
            for b in blocks:
                b.register_forward_hook(lambda m, a, o, name=name: calls.__setitem__(name, calls[name] + 1))
        x = torch.randint(0, 20, (2, 12))
        model.eval()
        full, _ = model(x)
        assert calls == {"prelude": 1, "loop": 2 * 4, "coda": 2}     # only the loop repeats
        assert not torch.allclose(full, model(x, loops=2)[0])        # depth is still elastic

    @pytest.mark.parametrize("part", ["prelude", "coda"])
    def test_prelude_and_coda_change_the_output_and_stay_causal(self, part):
        model = _tiny(n_prelude=1, n_coda=1).eval()
        x = torch.randint(0, 20, (2, 12))
        y = x.clone()
        y[:, 8] = (y[:, 8] + 1) % 20
        before = model(x)[0]
        assert torch.allclose(before[:, :8], model(y)[0][:, :8], atol=1e-6)
        with torch.no_grad():
            getattr(model, part)[0].modulation.weight.mul_(3.0)
            getattr(model, part)[0].modulation.bias.add_(0.5)
        assert not torch.allclose(before, model(x)[0])

    def test_generate_honors_inference_budget(self):
        model = _tiny()
        prompt = torch.zeros(1, 1, dtype=torch.long)
        out = model.generate(prompt, max_new_tokens=5)
        assert out.shape == (1, 6)
        model.inference_loops = 1
        assert model.generate(prompt, max_new_tokens=5).shape == (1, 6)


class TestObjective:
    def _trainer(self, **cfg):
        trainer = LoopformerTrainer()
        config = LoopformerConfig(
            vocab_size=20, d_model=16, n_heads=2, n_layers=2, max_loops=4, d_ff=32,
            seq_len=12, dropout=0.0, time_freq_dim=8, **cfg,
        )
        torch.manual_seed(0)
        model = trainer._build(config)
        return trainer, model

    def test_loss_is_the_three_weighted_terms(self):
        trainer, model = self._trainer(short_ce_weight=0.1, consistency_weight=0.1)
        x = torch.randint(0, 20, (2, 12))
        y = torch.randint(0, 20, (2, 12))
        loss, parts = trainer._loss(model, x, y, 20)
        assert set(parts) == {"ce_full", "ce_short", "consistency"}
        expected = parts["ce_full"] + 0.1 * parts["ce_short"] + 0.1 * parts["consistency"]
        assert loss.item() == pytest.approx(expected, rel=1e-5)
        assert parts["consistency"] > 0                       # the two trajectories differ

    def test_consistency_term_does_not_train_the_full_trajectory(self):
        """With only the consistency term on, the gradient must be exactly the
        one that flows through the SHORT trajectory (the full one is a fixed
        target)."""
        trainer, model = self._trainer(short_ce_weight=0.0, consistency_weight=1.0)
        x = torch.randint(0, 20, (2, 12))
        y = torch.randint(0, 20, (2, 12))

        torch.manual_seed(7)
        loss, parts = trainer._loss(model, x, y, 20)
        ce_full = torch.nn.functional.cross_entropy(model(x)[0].view(-1, 20), y.view(-1))
        got = torch.autograd.grad(loss - ce_full, list(model.parameters()), allow_unused=True)

        torch.manual_seed(7)                                  # same short schedule
        steps = sample_short_schedule(model.max_loops)
        _, h_full = model.run(x, uniform_schedule(model.max_loops))
        _, h_short = model.run(x, steps)
        target = h_full.detach()
        want = torch.autograd.grad(
            torch.nn.functional.mse_loss(h_short, target), list(model.parameters()), allow_unused=True
        )
        assert parts["consistency"] > 0
        for g, w in zip(got, want):
            if w is None:
                assert g is None or torch.allclose(g, torch.zeros_like(g), atol=1e-7)
            else:
                assert torch.allclose(g, w, atol=1e-5)


class TestTrainer:
    def _config(self, tmp) -> LoopformerConfig:
        return LoopformerConfig(
            data_root=DATA_ROOT, output_dir=tmp, checkpoint_root=tmp,
            fast_demo=True, epochs=1, batch_size=8, seq_len=32, d_model=32,
            n_heads=2, d_ff=64, max_loops=4, time_freq_dim=16,
        )

    def test_train_logs_parts_eval_reports_curve_and_checkpoint_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            trainer = LoopformerTrainer()
            logger = Logger(run_name="test_loopformer", output_dir=tmp)
            trainer.train(config, make_loopformer_dataloader(config, "train"), logger)

            logged = {r["key"]: r["value"] for r in logger.read_metrics()}
            for key in ("loss", "ce_full", "ce_short", "consistency"):
                assert key in logged and logged[key] == logged[key]   # present and not NaN

            test_dl = make_loopformer_dataloader(config, "test")
            metrics = trainer.evaluate(config, test_dl, logger)
            assert set(metrics) == {"eval_loss", "eval_bpc", "eval_loss_m1", "eval_loss_m2", "eval_loss_m4"}
            assert metrics["eval_loss"] == metrics["eval_loss_m4"]   # full depth = max_loops

            out = trainer.infer(config, {"prompt": "To be", "max_new_tokens": 8, "loops": 2})
            assert isinstance(out["generated"], str)
            assert trainer.model.inference_loops is None      # budget reset after infer

            fresh = LoopformerTrainer()
            fresh.load_checkpoint(config, logger.artifacts_dir)
            again = fresh.evaluate(config, test_dl, logger)
            assert again["eval_loss"] == pytest.approx(metrics["eval_loss"], rel=1e-5)
