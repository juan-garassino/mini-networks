"""Tests for mini Engram: n-gram hashing, the context gate, the unplugged backbone, trainer."""
import os
import tempfile

import pytest
import torch

from mini_networks.core.logging.logger import Logger
from mini_networks.models.engram.config import EngramConfig
from mini_networks.models.engram.model import EngramLM, MemoryGate, NgramMemory, primes_from
from mini_networks.models.engram.trainer import (
    EngramTrainer,
    canonical_ids,
    make_engram_dataloader,
)
from mini_networks.models.transformer.model import TransformerLM
from mini_networks.models.transformer.tokenizer import CharTokenizer

DATA_ROOT = os.environ.get("MINI_TEST_DATA_ROOT", "/tmp/mini_networks_test_data")

TINY = dict(vocab_size=20, d_model=16, n_heads=2, n_layers=3, d_ff=32, seq_len=12, dropout=0.0)


def _tiny(**kw) -> EngramLM:
    torch.manual_seed(0)
    return EngramLM(**{**TINY, "hash_heads": 2, "table_sizes": (11, 23), **kw}).eval()


def _memory(**kw) -> NgramMemory:
    torch.manual_seed(0)
    return NgramMemory(**{"vocab_size": 20, "d_model": 16, "hash_heads": 2, "table_sizes": (11, 23), **kw})


class TestHashing:
    def test_primes_from(self):
        assert primes_from(509, 4) == [509, 521, 523, 541]

    def test_each_head_indexes_its_own_table(self):
        mem = _memory()
        ids = mem.hash_ids(torch.randint(0, 20, (4, 12)))
        assert ids.shape == (4, 12, 2, 2)
        sizes = [11, 13, 23, 29]                      # 2 primes from 11, then 2 from 23
        assert mem.tables.num_embeddings == sum(sizes)
        lo = 0
        for flat, size in enumerate(sizes):
            head = ids[:, :, flat // 2, flat % 2]
            assert head.min() >= lo and head.max() < lo + size
            lo += size

    def test_same_ngram_same_slot_wherever_it_occurs(self):
        mem = _memory()
        a = torch.tensor([[5, 6, 7, 1, 2, 3]])
        b = torch.tensor([[9, 9, 4, 1, 2, 3]])
        ids_a, ids_b = mem.hash_ids(a), mem.hash_ids(b)
        assert torch.equal(ids_a[0, 5], ids_b[0, 5])          # both orders end in (1,2,3)
        assert torch.equal(ids_a[0, 4, 0], ids_b[0, 4, 0])    # 2-gram (1,2)
        assert not torch.equal(ids_a[0, 4, 1], ids_b[0, 4, 1])  # 3-grams (7,1,2) vs (4,1,2)

    def test_order_of_tokens_matters(self):
        mem = _memory(table_sizes=(509, 1021))
        ids = mem.hash_ids(torch.tensor([[1, 2], [2, 1]]))
        assert not torch.equal(ids[0, 1], ids[1, 1])

    def test_an_ngram_never_includes_a_future_token(self):
        mem = _memory()
        x = torch.randint(0, 20, (2, 12))
        y = x.clone()
        y[:, 7] = (y[:, 7] + 1) % 20
        assert torch.equal(mem.hash_ids(x)[:, :7], mem.hash_ids(y)[:, :7])
        assert not torch.equal(mem.hash_ids(x)[:, 7], mem.hash_ids(y)[:, 7])

    def test_canonical_ids_fold_case_and_whitespace(self):
        tok = CharTokenizer.from_text("aAbB \n.")
        canon = canonical_ids(tok, tok.vocab_size)
        enc = lambda c: tok.encode(c)[0]
        assert canon[enc("A")] == canon[enc("a")]
        assert canon[enc("B")] == canon[enc("b")]
        assert canon[enc("\n")] == canon[enc(" ")]
        assert canon[enc("a")] != canon[enc("b")]
        assert canon[enc(".")] == enc(".")

    def test_canonical_tokens_share_their_slots(self):
        mem = _memory()
        x, y = torch.tensor([[3, 4, 5]]), torch.tensor([[3, 9, 5]])
        assert not torch.equal(mem.hash_ids(x), mem.hash_ids(y))
        mem.canon[9] = 4                                # token 9 is "the same letter" as 4
        assert torch.equal(mem.hash_ids(x), mem.hash_ids(y))


class TestGate:
    def test_gate_is_the_signed_sqrt_formula(self):
        torch.manual_seed(0)
        gate_mod = MemoryGate(16)
        h, e = torch.randn(2, 5, 16), torch.randn(2, 5, 16)
        out, gate = gate_mod(h, e)

        def unit(v):
            return v / v.pow(2).mean(-1, keepdim=True).sqrt()

        s = (unit(gate_mod.key(e)) * unit(h)).sum(-1, keepdim=True) / 4.0    # sqrt(16)
        expected = torch.sigmoid(torch.sign(s) * s.abs().sqrt())
        assert torch.allclose(gate, expected, atol=1e-4)
        assert torch.allclose(out, h + expected * gate_mod.value(e), atol=1e-4)
        assert gate.std() > 0.01                        # it depends on the context

    def test_gate_depends_on_the_hidden_state(self):
        torch.manual_seed(0)
        gate_mod = MemoryGate(16)
        e = torch.randn(1, 4, 16)
        _, g1 = gate_mod(torch.randn(1, 4, 16), e)
        _, g2 = gate_mod(torch.randn(1, 4, 16), e)
        assert not torch.allclose(g1, g2)


class TestModel:
    def test_shapes_and_no_aux_loss(self):
        model = _tiny()
        logits, aux = model(torch.randint(0, 20, (3, 12)))
        assert logits.shape == (3, 12, 20)
        assert aux.item() == 0.0
        assert 0.0 < model.last_gate_mean.item() < 1.0

    def test_memory_changes_the_output(self):
        model = _tiny()
        x = torch.randint(0, 20, (2, 12))
        on, _ = model(x)
        model.memory_enabled = False
        off, _ = model(x)
        assert not torch.allclose(on, off)

    def test_zeroed_tables_equal_unplugged_equal_plain_transformer(self):
        model = _tiny()
        x = torch.randint(0, 20, (2, 12))
        model.memory_enabled = False
        unplugged, _ = model(x)

        model.memory_enabled = True
        with torch.no_grad():
            model.memory.tables.weight.zero_()
        assert model.memory.tables.weight.abs().sum() == 0
        zeroed, _ = model(x)
        assert torch.allclose(zeroed, unplugged, atol=1e-6)

        plain = TransformerLM(**TINY).eval()
        missing = plain.load_state_dict(model.state_dict(), strict=False)
        assert not missing.missing_keys                 # the backbone is a whole TransformerLM
        assert all(k.startswith(("memory.", "gates.")) for k in missing.unexpected_keys)
        assert torch.allclose(plain(x)[0], unplugged, atol=1e-6)

    def test_only_the_listed_blocks_read_the_memory(self):
        model = _tiny(memory_layers=(1,))
        assert list(model.gates) == ["1"]
        with pytest.raises(ValueError):
            _tiny(memory_layers=(3,))

    def test_causal(self):
        model = _tiny()
        x = torch.randint(0, 20, (2, 12))
        y = x.clone()
        y[:, 8] = (y[:, 8] + 1) % 20
        a, b = model(x)[0], model(y)[0]
        assert torch.allclose(a[:, :8], b[:, :8], atol=1e-6)
        assert not torch.allclose(a[:, 8:], b[:, 8:])

    def test_tables_and_gates_get_gradients(self):
        model = _tiny().train()
        x = torch.randint(0, 20, (2, 12))
        model(x)[0].sum().backward()
        assert model.memory.tables.weight.grad.abs().sum() > 0
        for gate in model.gates.values():
            assert gate.key.weight.grad.abs().sum() > 0
            assert gate.value.weight.grad.abs().sum() > 0


class TestTrainer:
    def _config(self, tmp) -> EngramConfig:
        return EngramConfig(
            data_root=DATA_ROOT, output_dir=tmp, checkpoint_root=tmp,
            fast_demo=True, epochs=1, batch_size=8, seq_len=32, d_model=32,
            n_heads=2, n_layers=2, d_ff=64,
        )

    def test_train_eval_infer_and_checkpoint_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            trainer = EngramTrainer()
            logger = Logger(run_name="test_engram", output_dir=tmp)
            trainer.train(config, make_engram_dataloader(config, "train"), logger)

            # the trainer installed the tokenizer's case folding
            tok, canon = trainer.tokenizer, trainer.model.memory.canon
            upper, lower = tok.encode("F")[0], tok.encode("f")[0]
            assert upper != lower and canon[upper] == canon[lower]

            test_dl = make_engram_dataloader(config, "test")
            torch.manual_seed(0)
            metrics = trainer.evaluate(config, test_dl, logger)
            assert set(metrics) == {"eval_loss", "eval_bpc", "eval_loss_no_memory", "gate_mean"}
            assert metrics["eval_loss"] != metrics["eval_loss_no_memory"]
            assert 0.0 < metrics["gate_mean"] < 1.0
            assert trainer.model.memory_enabled          # evaluate plugs it back in

            out = trainer.infer(config, {"prompt": "First", "max_new_tokens": 8})
            assert out["generated"].startswith("First")

            fresh = EngramTrainer()
            fresh.load_checkpoint(config, logger.artifact_path("model.pt").parent)
            assert torch.equal(fresh.model.memory.canon, canon)   # folding survives the checkpoint
            torch.manual_seed(0)
            again = fresh.evaluate(config, test_dl, logger)
            assert again["eval_loss"] == pytest.approx(metrics["eval_loss"], abs=1e-5)
