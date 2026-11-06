"""Tests for the mini looped transformer: weight tying, stage loss, causality, the trainer contract."""
import os
import tempfile

import torch

from mini_networks.core.logging.logger import Logger
from mini_networks.models.looped_transformer.config import LoopedTransformerConfig
from mini_networks.models.looped_transformer.model import LoopedLM
from mini_networks.models.looped_transformer.trainer import (
    LoopedTransformerTrainer,
    make_looped_transformer_dataloader,
)
from mini_networks.models.transformer.model import TransformerLM

DATA_ROOT = os.environ.get("MINI_TEST_DATA_ROOT", "/tmp/mini_networks_test_data")


def _kwargs(**over):
    return {**dict(vocab_size=65, d_model=32, n_heads=2, n_layers=2, d_ff=64, seq_len=16, dropout=0.0), **over}


class TestLoopedLM:
    def test_one_logits_per_pass(self):
        model = LoopedLM(**_kwargs(), n_loops=3)
        passes = model.passes(torch.randint(0, 65, (2, 12)))
        assert len(passes) == 3 and all(p.shape == (2, 12, 65) for p in passes)

    def test_more_passes_add_no_parameters(self):
        count = lambda m: sum(p.numel() for p in m.parameters())
        assert count(LoopedLM(**_kwargs(), n_loops=2)) == count(LoopedLM(**_kwargs(), n_loops=16))

    def test_passes_differ(self):
        model = LoopedLM(**_kwargs(), n_loops=2).eval()
        with torch.no_grad():
            first, last = model.passes(torch.randint(0, 65, (1, 8)))
        assert not torch.allclose(first, last)

    def test_half_the_blocks_of_the_transformer_it_is_compared_with(self):
        count = lambda m: sum(p.numel() for p in m.parameters())
        assert count(LoopedLM(**_kwargs(n_layers=2))) < count(TransformerLM(**_kwargs(n_layers=4)))

    def test_stage_loss_only_in_training_and_reaches_every_pass(self):
        model = LoopedLM(**_kwargs(), n_loops=3, loop_loss_weight=0.5)
        tokens = torch.randint(0, 65, (2, 8))
        model.eval()
        assert model(tokens)[1].item() == 0.0
        model.train()
        _, aux = model(tokens)
        assert aux.item() > 0.0
        aux.backward()
        assert model.inject.weight.grad.abs().sum() > 0

    def test_weight_zero_turns_the_stage_loss_off(self):
        model = LoopedLM(**_kwargs(), n_loops=3, loop_loss_weight=0.0).train()
        assert model(torch.randint(0, 65, (2, 8)))[1].item() == 0.0

    def test_causal(self):
        model = LoopedLM(**_kwargs(), n_loops=3).eval()
        a = torch.randint(0, 65, (1, 12))
        b = a.clone()
        b[:, 8:] = (b[:, 8:] + 1) % 65
        with torch.no_grad():
            la, lb = model(a)[0], model(b)[0]
        assert torch.allclose(la[:, :8], lb[:, :8], atol=1e-5)

    def test_generate_from_a_single_token(self):
        model = LoopedLM(**_kwargs(), n_loops=2)
        assert model.generate(torch.zeros(1, 1, dtype=torch.long), max_new_tokens=5).shape == (1, 6)


class TestLoopedTrainer:
    def _config(self, **kwargs):
        defaults = dict(
            vocab_size=128, d_model=32, n_heads=2, n_layers=1, d_ff=64, seq_len=16, n_loops=3,
            fast_demo=True, data_root=DATA_ROOT, epochs=1,
        )
        defaults.update(kwargs)
        return LoopedTransformerConfig(**defaults)

    def test_train_evaluate_infer_roundtrip(self):
        config = self._config()
        trainer = LoopedTransformerTrainer()
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = Logger(output_dir=tmpdir, run_name="test_looped")
            dl = make_looped_transformer_dataloader(config, split="train")
            trainer.train(config, dl, logger)
            result = trainer.evaluate(config, dl, logger)
            assert result["eval_loss"] == result["eval_loss_loop_3"]
            assert {"eval_loss_loop_1", "eval_loss_loop_2"} <= set(result)
            assert isinstance(trainer.infer(config, {"prompt": "KING", "max_new_tokens": 8})["generated"], str)
            fresh = LoopedTransformerTrainer()
            fresh.load_checkpoint(config, logger.artifact_path("model.pt").parent)
            assert abs(fresh.evaluate(config, dl, logger)["eval_loss"] - result["eval_loss"]) < 1e-5
