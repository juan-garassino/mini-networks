"""Tests for looped_transformer_v2: Inkling's depth reads and message, H-Net chunking, the trainer contract."""
import itertools
import os
import tempfile

import pytest
import torch

from mini_networks.core.logging.logger import Logger
from mini_networks.models.looped_transformer_v2.config import LoopedTransformerV2Config
from mini_networks.models.looped_transformer_v2.model import (
    ChunkRouter,
    DepthAttention,
    LoopedLMv2,
    MessageGate,
    chunk,
    dechunk,
    ratio_loss,
)
from mini_networks.models.looped_transformer_v2.trainer import (
    LoopedTransformerV2Trainer,
    make_looped_transformer_v2_dataloader,
)

DATA_ROOT = os.environ.get("MINI_TEST_DATA_ROOT", "/tmp/mini_networks_test_data")
SWITCHES = list(itertools.product([False, True], repeat=3))       # depth_attn, cross_loop, hnet


def _model(**over) -> LoopedLMv2:
    torch.manual_seed(0)
    return LoopedLMv2(**{**dict(vocab_size=40, d_model=32, n_heads=2, n_layers=2, d_ff=64, seq_len=24, dropout=0.0), **over})


def _open_gates(model: LoopedLMv2) -> None:
    """Give every message gate and message query a non-zero value, as training would."""
    torch.manual_seed(1)
    for m in model.modules():
        if isinstance(m, MessageGate):
            torch.nn.init.normal_(m.open.weight, std=0.5)
            torch.nn.init.normal_(m.forget.weight, std=0.5)
        elif isinstance(m, DepthAttention):
            torch.nn.init.normal_(m.query, std=1.0)


class TestShapesAndSwitches:
    @pytest.mark.parametrize("depth_attn,cross_loop,hnet", SWITCHES)
    def test_every_combination_trains_one_step(self, depth_attn, cross_loop, hnet):
        model = _model(depth_attn=depth_attn, cross_loop=cross_loop, hnet=hnet).train()
        x = torch.randint(0, 40, (3, 24))
        logits, aux = model(x)
        assert logits.shape == (3, 24, 40) and torch.isfinite(logits).all() and aux.item() > 0
        (logits.logsumexp(-1).mean() + aux).backward()
        assert model.token_embed.weight.grad.abs().sum() > 0

    @pytest.mark.parametrize("depth_attn,cross_loop,hnet", SWITCHES)
    def test_causal(self, depth_attn, cross_loop, hnet):
        model = _model(depth_attn=depth_attn, cross_loop=cross_loop, hnet=hnet).eval()
        _open_gates(model)
        a = torch.randint(0, 40, (2, 24))
        b = a.clone()
        b[:, 15:] = (b[:, 15:] + 7) % 40
        with torch.no_grad():
            la, lb = model.passes(a), model.passes(b)
        for pa, pb in zip(la, lb):
            assert torch.allclose(pa[:, :15], pb[:, :15], atol=1e-5)
            assert not torch.allclose(pa[:, 15:], pb[:, 15:], atol=1e-5)

    def test_more_passes_add_no_parameters(self):
        count = lambda m: sum(p.numel() for p in m.parameters())
        assert count(_model(n_loops=2)) == count(_model(n_loops=9))

    def test_switches_add_their_parts_only(self):
        names = lambda m: {n.split(".")[-2] if n.endswith("weight") or n.endswith("query") else n for n, _ in m.named_parameters()}
        plain = _model(depth_attn=False, cross_loop=False)
        assert not any(isinstance(m, (DepthAttention, MessageGate)) for m in plain.modules())
        assert any(isinstance(m, DepthAttention) for m in _model(depth_attn=True, cross_loop=False).modules())
        assert any(isinstance(m, MessageGate) for m in _model(depth_attn=False, cross_loop=True).modules())
        assert not any(isinstance(m, ChunkRouter) for m in plain.modules())
        assert "inject" in {n.split(".")[1] for n, _ in plain.named_parameters() if n.startswith("core.")}
        assert names(plain)

    def test_extra_loops_beyond_training_run(self):
        model = _model(n_loops=3).eval()
        with torch.no_grad():
            assert len(model.passes(torch.randint(0, 40, (1, 8)), loops=6)) == 6


class TestCrossLoopMessage:
    def test_gate_is_shut_at_init_so_every_pass_is_the_first(self):
        model = _model(cross_loop=True).eval()
        gates = [m for m in model.modules() if isinstance(m, MessageGate)]
        assert gates and all(g.open.weight.abs().sum() == 0 and g.forget.weight.abs().sum() == 0 for g in gates)
        with torch.no_grad():
            passes = model.passes(torch.randint(0, 40, (2, 12)))
        assert len(passes) == 3 and all(torch.equal(passes[0], p) for p in passes[1:])

    def test_open_gate_lets_the_previous_pass_in(self):
        model = _model(cross_loop=True).eval()
        _open_gates(model)
        with torch.no_grad():
            first, second, _ = model.passes(torch.randint(0, 40, (2, 12)))
        assert not torch.allclose(first, second)

    def test_shut_gate_still_gets_gradient(self):
        model = _model(cross_loop=True).train()
        logits, aux = model(torch.randint(0, 40, (2, 12)))
        (logits.logsumexp(-1).mean() + aux).backward()
        gate = next(m for m in model.modules() if isinstance(m, MessageGate))
        assert gate.open.weight.grad.abs().sum() > 0

    def test_passes_restart_from_the_prelude(self):
        """With the message cut off after it was computed, a later pass is exactly the first."""
        model = _model(cross_loop=True).eval()
        _open_gates(model)
        for g in (m for m in model.modules() if isinstance(m, MessageGate)):
            g.shut()
        with torch.no_grad():
            passes = model.passes(torch.randint(0, 40, (2, 12)))
        assert all(torch.equal(passes[0], p) for p in passes[1:])

    def test_without_message_the_passes_carry_forward(self):
        model = _model(cross_loop=False).eval()
        with torch.no_grad():
            first, second, _ = model.passes(torch.randint(0, 40, (2, 12)))
        assert not torch.allclose(first, second)


class TestDepthAttention:
    def test_zero_query_is_the_mean_of_the_normed_states(self):
        mix = DepthAttention(8).eval()
        states = torch.randn(2, 3, 4, 8)
        normed = states * torch.rsqrt(states.pow(2).mean(-1, keepdim=True) + 1e-6)
        assert torch.allclose(mix(states)[:, :, 0], normed.mean(2), atol=1e-6)

    def test_query_can_pick_one_state(self):
        mix = DepthAttention(8)
        states = torch.randn(1, 1, 3, 8)
        normed = states * torch.rsqrt(states.pow(2).mean(-1, keepdim=True) + 1e-6)
        with torch.no_grad():
            mix.query.copy_(normed[0, 0, 2] * 100)
        assert torch.allclose(mix(states)[0, 0, 0], normed[0, 0, 2], atol=1e-3)

    def test_entropy_reported_and_one_at_init(self):
        model = _model(depth_attn=True, cross_loop=False).eval()
        with torch.no_grad():
            model.passes(torch.randint(0, 40, (1, 8)))
        assert model.diagnostics()["depth_entropy"] == pytest.approx(1.0, abs=1e-5)


class TestChunking:
    def test_router_starts_every_sequence_and_marks_a_change(self):
        router = ChunkRouter(4)
        router.reset()
        x = torch.tensor([[[1.0, 0, 0, 0], [1.0, 0, 0, 0], [0, 1.0, 0, 0], [0, 1.0, 0, 0]]])
        with torch.no_grad():
            p, b = router(x)
        assert b.tolist() == [[True, False, True, False]]
        assert p[0, 0].item() == 1 and p[0, 1].item() == pytest.approx(0.0) and p[0, 2].item() == pytest.approx(0.5)

    def test_chunk_keeps_starts_in_order_and_pads_at_the_end(self):
        x = torch.arange(10.0).view(2, 5, 1)
        b = torch.tensor([[1, 0, 1, 1, 0], [1, 0, 0, 0, 1]], dtype=torch.bool)
        picked, order = chunk(x, b)
        assert picked.shape == (2, 3, 1)
        assert picked[0, :, 0].tolist() == [0.0, 2.0, 3.0]
        assert picked[1, :2, 0].tolist() == [5.0, 9.0]
        assert order[0].tolist() == [0, 2, 3]

    def test_dechunk_gives_each_unit_its_chunk_and_has_value_one_confidence(self):
        z = torch.tensor([[[1.0], [2.0]]])
        b = torch.tensor([[True, False, True]])
        p = torch.tensor([[1.0, 0.2, 1.0]])
        out = dechunk(z, torch.tensor([[1.0, 1.0]]), b, p)
        assert out[0, :, 0].tolist() == [1.0, 1.0, 2.0]

    def test_dechunk_smooths_with_the_boundary_probability(self):
        z = torch.tensor([[[1.0], [3.0]]])
        b = torch.tensor([[True, True]])
        p = torch.tensor([[1.0, 0.5]])
        out = dechunk(z, p, b, p)
        assert out[0, :, 0].tolist() == [1.0, 2.0]          # 0.5 * 3 + 0.5 * 1

    def test_ratio_loss_is_lowest_at_the_target(self):
        def at(share: float) -> float:
            b = torch.zeros(1, 100, dtype=torch.bool)
            b[0, : int(share * 100)] = True
            return ratio_loss(b.float(), b, 0.25).item()
        assert at(0.25) == pytest.approx(1.0)
        assert at(0.25) < at(0.1) and at(0.25) < at(0.6)

    def test_router_learns_from_the_loss(self):
        model = _model(hnet=True).train()
        logits, aux = model(torch.randint(0, 40, (2, 24)))
        (logits.logsumexp(-1).mean() + aux).backward()
        assert model.router.q.weight.grad.abs().sum() > 0
        model.eval()
        with torch.no_grad():
            model.passes(torch.randint(0, 40, (2, 24)))
        assert 0 < model.diagnostics()["chunk_ratio"] <= 1


class TestTrainer:
    @pytest.mark.parametrize("hnet,tokenizer", [(False, "char"), (True, "byte")])
    def test_train_evaluate_checkpoint_round_trip(self, hnet, tokenizer):
        config = LoopedTransformerV2Config(
            fast_demo=True, data_root=DATA_ROOT, device="cpu", d_model=32, n_heads=2, d_ff=64, seq_len=24,
            hnet=hnet, tokenizer_type=tokenizer, eval_extra_loops=[5],
        )
        with tempfile.TemporaryDirectory() as tmp:
            trainer = LoopedTransformerV2Trainer()
            logger = Logger(run_name="test_looped_v2", output_dir=tmp)
            trainer.train(config, make_looped_transformer_v2_dataloader(config, "train"), logger)
            test_dl = make_looped_transformer_v2_dataloader(config, "test")
            metrics = trainer.evaluate(config, test_dl, logger)
            assert {"eval_loss", "eval_loss_loop_1", "eval_loss_loop_3", "eval_loss_loop_5", "eval_bpc", "gate_open", "depth_entropy"} <= set(metrics)
            assert metrics["eval_loss"] == metrics["eval_loss_loop_3"]
            assert ("chunk_ratio" in metrics) == hnet
            fresh = LoopedTransformerV2Trainer()
            fresh.load_checkpoint(config, logger.artifact_path("model.pt").parent)
            assert fresh.evaluate(config, test_dl, logger)["eval_loss"] == pytest.approx(metrics["eval_loss"], rel=1e-5)
            out = fresh.infer(config, {"prompt": "the", "max_new_tokens": 5, "loops": 2})
            assert out["generated"].startswith("the")
