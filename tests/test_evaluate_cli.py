"""`main.py evaluate` rebuilds the config a checkpoint was trained with."""
import yaml

from main import _eval_config
from mini_networks.models.loopformer.config import LoopformerConfig
from mini_networks.models.transformer.config import TransformerConfig


def _run(tmp_path, config) -> str:
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "config.yaml").write_text(yaml.dump(config.model_dump()))
    return str(tmp_path / "artifacts")


def test_uses_the_trained_tier_and_architecture(tmp_path):
    trained = LoopformerConfig(training_tier="M", max_loops=6, seq_len=64, device="cuda",
                               data_root="/elsewhere/data", output_dir="/elsewhere/runs")
    config = _eval_config(LoopformerConfig, _run(tmp_path, trained))
    assert config.training_tier == "M" and not config.fast_demo
    assert (config.max_loops, config.seq_len, config.eval_budgets) == (6, 64, [1, 2, 4, 8])
    # the training machine's device and paths are not carried over
    defaults = LoopformerConfig()
    assert config.device == defaults.device
    assert config.data_root == defaults.data_root
    assert config.output_dir == defaults.output_dir


def test_device_flag_wins(tmp_path):
    config = _eval_config(TransformerConfig, _run(tmp_path, TransformerConfig(device="cuda")), "cuda:7")
    assert config.device == "cuda:7"


def test_falls_back_to_nano_without_a_saved_config(tmp_path):
    (tmp_path / "artifacts").mkdir()
    config = _eval_config(TransformerConfig, str(tmp_path / "artifacts"))
    assert config.fast_demo
