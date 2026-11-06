"""Tests for mini Engram: the hash, the gate, causality, the ablation, the trainer contract."""
import os
import tempfile

import torch

from mini_networks.core.logging.logger import Logger
from mini_networks.models.engram.config import EngramConfig
from mini_networks.models.engram.model import EngramLM, EngramMemory
from mini_networks.models.engram.trainer import EngramTrainer, make_engram_dataloader
from mini_networks.models.transformer.model import TransformerLM

DATA_ROOT = os.environ.get("MINI_TEST_DATA_ROOT", "/tmp/mini_networks_test_data")


def _memory() -> EngramMemory:
    return EngramMemory(d_model=32, orders=[2, 3], tables=[101, 211], heads=2, dim=4)


class TestHash:
    def test_indices_are_in_range_for_every_table(self):
        mem = _memory()
        for ix, size in zip(mem.indices(torch.randint(0, 65, (3, 40))), mem.sizes):
            assert ix.min() >= 0 and ix.max() < size

    def test_same_ngram_same_row_wherever_it_appears(self):
        mem = _memory()
        tokens = torch.tensor([[5, 7, 9, 1, 5, 7, 9]])
        for ix in mem.indices(tokens):
            assert ix[0, 2] == ix[0, 6]  # the suffix ...5 7 9 at both positions

    def test_order_changes_the_row(self):
        mem = _memory()
        a = mem.indices(torch.tensor([[1, 2]]))[0][0, 1]
        b = mem.indices(torch.tensor([[2, 1]]))[0][0, 1]
        assert a != b

    def test_heads_disagree(self):
        mem = _memory()
        first, second = mem.indices(torch.randint(0, 65, (1, 64)))[:2]
        assert (first != second).any()

    def test_a_single_token_prompt_still_indexes(self):
        for ix in _memory().indices(torch.tensor([[3]])):
            assert ix.shape == (1, 1)


class TestMemory:
    def test_output_shape_and_gate_range(self):
        mem = _memory()
        out = mem(torch.randint(0, 65, (2, 16)), torch.randn(2, 16, 32))
        assert out.shape == (2, 16, 32)
        assert 0.0 < mem.last_gate < 1.0

    def test_conv_starts_silent(self):
        mem = _memory()
        assert mem.conv.weight.abs().sum() == 0

    def test_only_the_rows_it_used_get_gradient(self):
        mem = _memory()
        tokens = torch.randint(0, 65, (1, 8))
        mem(tokens, torch.randn(1, 8, 32)).mean().backward()
        grad = mem.rows[0].weight.grad
        used = mem.indices(tokens)[0].unique()
        assert grad[used].abs().sum() > 0
        mask = torch.ones(grad.shape[0], dtype=torch.bool)
        mask[used] = False
        assert grad[mask].abs().sum() == 0

    def test_causal(self):
        mem = _memory().eval()
        a = torch.randint(0, 65, (1, 12))
        b = a.clone()
        b[:, 8:] = (b[:, 8:] + 1) % 65
        h = torch.randn(1, 12, 32)
        h2 = h.clone()
        with torch.no_grad():
            assert torch.allclose(mem(a, h)[:, :8], mem(b, h2)[:, :8])


class TestEngramLM:
    def _kwargs(self):
        return dict(vocab_size=65, d_model=32, n_heads=2, n_layers=3, d_ff=64, seq_len=16, dropout=0.0)

    def test_forward_is_causal(self):
        model = EngramLM(**self._kwargs(), engram_tables=[101, 211], engram_dim=4).eval()
        a = torch.randint(0, 65, (1, 12))
        b = a.clone()
        b[:, 8:] = (b[:, 8:] + 1) % 65
        with torch.no_grad():
            la, lb = model(a)[0], model(b)[0]
        assert torch.allclose(la[:, :8], lb[:, :8], atol=1e-5)

    def test_ablation_is_a_plain_transformer(self):
        torch.manual_seed(0)
        plain = TransformerLM(**self._kwargs())
        off = EngramLM(**self._kwargs(), use_engram=False)
        assert off.engram is None
        assert sum(p.numel() for p in plain.parameters()) == sum(p.numel() for p in off.parameters())

    def test_generate_from_a_single_token(self):
        model = EngramLM(**self._kwargs(), engram_tables=[101, 211], engram_dim=4)
        assert model.generate(torch.zeros(1, 1, dtype=torch.long), max_new_tokens=5).shape == (1, 6)


class TestEngramTrainer:
    def _config(self, **kwargs):
        defaults = dict(
            vocab_size=128, d_model=32, n_heads=2, n_layers=2, d_ff=64, seq_len=16,
            engram_tables=[101, 211], engram_dim=4, fast_demo=True, data_root=DATA_ROOT, epochs=1,
        )
        defaults.update(kwargs)
        return EngramConfig(**defaults)

    def test_rows_learn_faster_with_no_weight_decay(self):
        config = self._config(vocab_size=65)
        trainer = EngramTrainer()
        groups = trainer._optimizer(trainer._build(config), config).param_groups
        assert groups[1]["lr"] == config.learning_rate * config.engram_lr_scale
        assert groups[1]["weight_decay"] == 0.0
        assert groups[0]["lr"] == config.learning_rate

    def test_train_evaluate_infer_roundtrip(self):
        config = self._config()
        trainer = EngramTrainer()
        with tempfile.TemporaryDirectory() as tmpdir:
            logger = Logger(output_dir=tmpdir, run_name="test_engram")
            dl = make_engram_dataloader(config, split="train")
            trainer.train(config, dl, logger)
            result = trainer.evaluate(config, dl, logger)
            assert "eval_loss" in result and 0.0 < result["gate_open"] < 1.0
            assert isinstance(trainer.infer(config, {"prompt": "KING", "max_new_tokens": 8})["generated"], str)
            fresh = EngramTrainer()
            fresh.load_checkpoint(config, logger.artifact_path("model.pt").parent)
            assert torch.equal(fresh.model.engram.multipliers, trainer.model.engram.multipliers)
            assert "eval_loss" in fresh.evaluate(config, dl, logger)
