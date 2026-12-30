"""Tests for Rayuela: it is LoopFormer with two switches, one objective, three readings."""
import os
import tempfile

import pytest
import torch

from mini_networks.core.logging.logger import Logger
from mini_networks.models.loopformer.model import LoopFormerLM
from mini_networks.models.loopformer.trainer import LoopformerTrainer
from mini_networks.models.rayuela.config import RayuelaConfig
from mini_networks.models.rayuela.model import RayuelaLM, switch_rate
from mini_networks.models.rayuela.trainer import RayuelaTrainer, make_rayuela_dataloader

DATA_ROOT = os.environ.get("MINI_TEST_DATA_ROOT", "/tmp/mini_networks_test_data")

TINY = dict(vocab_size=20, d_model=16, n_heads=2, n_shared=2, max_loops=4, d_ff=32,
            seq_len=12, dropout=0.0, time_freq_dim=8)
EXTRA = dict(num_experts=4, expert_top_k=2, expert_d_ff=16, hash_heads=2, table_sizes=(11, 23))


def _tiny(**kw) -> RayuelaLM:
    torch.manual_seed(0)
    return RayuelaLM(**{**TINY, **EXTRA, **kw}).eval()


def _x() -> torch.Tensor:
    return torch.randint(0, 20, (3, 12), generator=torch.Generator().manual_seed(1))


class TestIsLoopFormer:
    def test_both_switches_off_is_exactly_loopformer(self):
        rayuela = _tiny(use_memory=False, use_experts=False)
        torch.manual_seed(0)
        loop = LoopFormerLM(**TINY).eval()
        assert list(rayuela.state_dict()) == list(loop.state_dict())
        for budget in (1, 2, 4):
            assert torch.equal(rayuela(_x(), loops=budget)[0], loop(_x(), loops=budget)[0])

    def test_each_switch_changes_the_network(self):
        base = sum(p.numel() for p in _tiny(use_memory=False, use_experts=False).parameters())
        memory = _tiny(use_experts=False)
        experts = _tiny(use_memory=False)
        assert memory.memory is not None and memory.blocks[0].experts is None
        assert experts.memory is None and experts.blocks[0].experts is not None
        assert not hasattr(experts.blocks[0], "mlp")        # experts REPLACE the MLP
        for model in (memory, experts, _tiny()):
            assert sum(p.numel() for p in model.parameters()) > base

    def test_weights_are_shared_across_passes_and_head_is_tied(self):
        model = _tiny()
        assert len(model.blocks) == 2
        assert model.lm_head.weight is model.token_embed.weight


class TestLayersAroundTheLoop:
    def test_prelude_and_coda_read_the_memory_but_are_not_counted_as_passes(self):
        model = _tiny(n_prelude=1, n_coda=1)
        reads = []
        for name, blocks in (("prelude", model.prelude), ("loop", model.blocks), ("coda", model.coda)):
            original = blocks[0].memory_gate.read
            blocks[0].memory_gate.read = lambda h, e, name=name, original=original: (reads.append(name), original(h, e))[1]
        model.route_log = []
        model(_x())
        passes = torch.stack(model.route_log)
        model.route_log = None
        assert reads == ["prelude"] + ["loop"] * 4 + ["coda"]
        assert passes.shape[0] == 4                           # routes: loop passes only

    def test_unplugged_memory_is_unplugged_everywhere(self):
        model = _tiny(n_prelude=1, n_coda=1)
        model.memory_enabled = False
        off, _ = model(_x())
        model.memory_enabled = True
        with torch.no_grad():
            model.memory.tables.weight.zero_()
        assert torch.allclose(model(_x())[0], off, atol=1e-6)


class TestOnePass:
    def test_default_forward_is_the_full_trajectory_and_budget_matters(self):
        model = _tiny()
        full, aux = model(_x())
        assert aux.item() == 0.0
        assert torch.equal(full, model(_x(), loops=4)[0])
        assert not torch.allclose(full, model(_x(), loops=2)[0])

    def test_causal(self):
        model = _tiny()
        x = _x()
        y = x.clone()
        y[:, 8] = (y[:, 8] + 1) % 20
        a, b = model(x)[0], model(y)[0]
        assert torch.allclose(a[:, :8], b[:, :8], atol=1e-6)
        assert not torch.allclose(a[:, 8:], b[:, 8:])

    def test_unplugging_the_memory_changes_the_output_and_zero_tables_equal_unplugged(self):
        model = _tiny()
        on, _ = model(_x())
        model.memory_enabled = False
        off, _ = model(_x())
        assert not torch.allclose(on, off)
        model.memory_enabled = True
        with torch.no_grad():
            model.memory.tables.weight.zero_()
        assert torch.allclose(model(_x())[0], off, atol=1e-6)

    def test_the_gate_is_re_read_with_the_current_state_on_every_pass(self):
        """Same memory vector, different hidden state per pass -> different gates."""
        model = _tiny()
        seen = []
        gate = model.blocks[0].memory_gate
        original = gate.read

        def spy(h, e):
            write, g = original(h, e)
            seen.append((e.clone(), g.clone()))
            return write, g

        gate.read = spy
        model(_x())
        assert len(seen) == 4                                 # one read per pass
        assert all(torch.equal(seen[0][0], e) for e, _ in seen)   # the memory itself is fixed
        assert not torch.allclose(seen[0][1], seen[-1][1])        # the gate is not

    def test_time_reaches_the_memory_read(self):
        model = _tiny()
        before, _ = model(_x())
        with torch.no_grad():
            for block in model.blocks:
                block.memory_modulation.weight.zero_()
                block.memory_modulation.bias.zero_()
        after, _ = model(_x())
        assert not torch.allclose(before, after)
        model.memory_enabled = False                          # zero modulation = no write at all
        assert torch.allclose(after, model(_x())[0], atol=1e-6)

    def test_the_memory_query_is_rescaled_by_time(self):
        model = _tiny()
        gate_mod, gates = model.blocks[0].memory_gate, []
        original = gate_mod.read
        gate_mod.read = lambda h, e: (gates.append(original(h, e)[1]), original(h, e))[1]
        model(_x(), loops=1)
        with torch.no_grad():
            # second half of the output = the scale. Uneven on purpose: the gate
            # normalizes its query, so a uniform rescale would cancel out.
            model.blocks[0].memory_modulation.bias[16:24] += 3.0
        model(_x(), loops=1)
        assert len(gates) == 2
        assert (gates[0] - gates[1]).abs().max() > 0.01       # same e, same h, another gate

    def test_every_part_gets_gradients(self):
        model = _tiny().train()
        model(_x())[0].sum().backward()
        block = model.blocks[0]
        for p in (model.memory.tables.weight, block.memory_gate.key.weight,
                  block.memory_gate.value.weight, block.memory_modulation.weight,
                  block.experts.router.weight, block.experts.shared[0].w_d.weight,
                  block.attn.qkv.weight, model.embed_dt.mlp[-1].weight):
            assert p.grad is not None and p.grad.abs().sum() > 0


class TestRouting:
    def test_switch_rate_compares_each_pass_to_the_one_before(self):
        passes = torch.tensor([[0], [1], [2], [2]])           # two changes in three steps
        assert switch_rate(passes) == pytest.approx(2 / 3)    # (vs the first pass: 3/3)
        assert switch_rate(torch.tensor([[4, 4], [4, 5], [4, 5]])) == pytest.approx(1 / 4)

    def test_route_switch_rate_counts_changes_between_adjacent_passes(self):
        model = _tiny()
        rate = model.route_switch_rate(_x())
        assert 0.0 <= rate <= 1.0
        assert model.route_log is None                        # recording is switched back off

        # recompute by hand from the recorded first-choice experts
        model.route_log = []
        model(_x())
        passes = torch.stack(model.route_log)
        model.route_log = None
        assert passes.shape == (4, 2, 3, 12)                  # passes, blocks, batch, tokens
        changed = sum((passes[p + 1] != passes[p]).sum().item() for p in range(3))
        assert rate == pytest.approx(changed / (3 * 2 * 3 * 12))

    def test_a_router_that_ignores_its_input_never_switches(self):
        model = _tiny()
        with torch.no_grad():
            for block in model.blocks:
                block.experts.router.weight.zero_()
                block.experts.router.bias.copy_(torch.arange(4.0))
        assert model.blocks[0].experts.router.weight.abs().sum() == 0
        assert model.route_switch_rate(_x()) == 0.0

    def test_recorded_route_is_the_expert_the_layer_actually_uses(self):
        """With top_k=1 the layer's output is (the one routed expert) + (the shared
        expert); the recorded route must name that routed expert."""
        model = _tiny(expert_top_k=1)
        block = model.blocks[0]
        seen = {}
        block.experts.register_forward_hook(lambda m, args, out: seen.update(inner=args[0], out=out[0]))
        block(torch.randn(2, 12, 16), model.embed_t(0.0) + model.embed_dt(1.0), None)
        inner, out, route = seen["inner"], seen["out"], block.last_route
        assert route.shape == (2, 12)
        assert len(route.unique()) > 1                        # not a constant
        solo = torch.stack([expert(inner) for expert in block.experts.experts])   # [E, B, T, d]
        picked = solo.gather(0, route.view(1, 2, 12, 1).expand(1, 2, 12, 16))[0]
        assert torch.allclose(out, picked + block.experts.shared[0](inner), atol=1e-5)

    def test_balancing_adds_no_loss_term(self):
        model = _tiny().train()
        out, aux = model.blocks[0].experts(torch.randn(2, 12, 16))
        assert aux.item() == 0.0


class TestTrainer:
    def _config(self, tmp, **kw) -> RayuelaConfig:
        return RayuelaConfig(
            data_root=DATA_ROOT, output_dir=tmp, checkpoint_root=tmp,
            fast_demo=True, epochs=1, batch_size=8, seq_len=32, d_model=32,
            n_heads=2, d_ff=64, max_loops=4, time_freq_dim=16, expert_d_ff=32, **kw,
        )

    def test_objective_is_loopformers(self):
        assert RayuelaTrainer._loss is LoopformerTrainer._loss

    def test_train_eval_infer_and_checkpoint_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            trainer = RayuelaTrainer()
            logger = Logger(run_name="test_rayuela", output_dir=tmp)
            trainer.train(config, make_rayuela_dataloader(config, "train"), logger)

            logged = {r["key"]: r["value"] for r in logger.read_metrics()}
            for key in ("loss", "ce_full", "ce_short", "consistency"):
                assert key in logged and logged[key] == logged[key]

            tok, canon = trainer.tokenizer, trainer.model.memory.canon
            assert canon[tok.encode("F")[0]] == canon[tok.encode("f")[0]]

            test_dl = make_rayuela_dataloader(config, "test")
            model, plugged = trainer.model, []
            measure = model.route_switch_rate
            model.route_switch_rate = lambda x: (plugged.append(model.memory_enabled), measure(x))[1]
            torch.manual_seed(0)
            metrics = trainer.evaluate(config, test_dl, logger)
            del model.route_switch_rate
            assert plugged and all(plugged)                   # routes are measured with the memory in
            assert set(metrics) == {"eval_loss", "eval_bpc", "eval_loss_m1", "eval_loss_m2", "eval_loss_m4",
                                    "eval_loss_no_memory", "gate_mean", "route_switch_rate"}
            assert metrics["eval_loss"] == metrics["eval_loss_m4"]
            assert metrics["eval_loss"] != metrics["eval_loss_no_memory"]
            assert 0.0 < metrics["gate_mean"] < 1.0
            assert 0.0 <= metrics["route_switch_rate"] <= 1.0
            assert trainer.model.memory_enabled and trainer.model.route_log is None

            out = trainer.infer(config, {"prompt": "First", "max_new_tokens": 8, "loops": 2})
            assert out["generated"].startswith("First")

            fresh = RayuelaTrainer()
            fresh.load_checkpoint(config, logger.artifact_path("model.pt").parent)
            assert torch.equal(fresh.model.memory.canon, canon)
            torch.manual_seed(0)
            again = fresh.evaluate(config, test_dl, logger)
            assert again["eval_loss"] == pytest.approx(metrics["eval_loss"], abs=1e-5)

    def test_switched_off_parts_report_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp, use_memory=False, use_experts=False)
            trainer = RayuelaTrainer()
            logger = Logger(run_name="test_rayuela_off", output_dir=tmp)
            trainer.train(config, make_rayuela_dataloader(config, "train"), logger)
            metrics = trainer.evaluate(config, make_rayuela_dataloader(config, "test"), logger)
            assert set(metrics) == {"eval_loss", "eval_bpc", "eval_loss_m1", "eval_loss_m2", "eval_loss_m4"}
