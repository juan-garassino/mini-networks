"""`main.py train --set KEY=VALUE` reaches any config field."""
import pytest

from main import _config_overrides
from mini_networks.models.grpo.config import GRPOConfig
from mini_networks.models.rayuela.config import RayuelaConfig


def test_values_are_typed_like_yaml():
    got = _config_overrides(
        ["tokenizer_type=bpe", "bpe_vocab_size=1024", "use_memory=false", "eval_budgets=[1, 2]",
         "text_file=data/spanish/cortazar.txt", "dropout=0.2"], RayuelaConfig)
    assert got == {"tokenizer_type": "bpe", "bpe_vocab_size": 1024, "use_memory": False,
                   "eval_budgets": [1, 2], "text_file": "data/spanish/cortazar.txt", "dropout": 0.2}
    config = RayuelaConfig(**got)
    assert config.bpe_vocab_size == 1024 and config.use_memory is False


def test_a_value_may_contain_an_equals_sign():
    assert _config_overrides(["init_from=runs/a=b/artifacts"], GRPOConfig) == {"init_from": "runs/a=b/artifacts"}


@pytest.mark.parametrize("pair", ["bpe_vocab=1024", "tokenizer_type", "=bpe"])
def test_an_unknown_key_or_a_missing_value_is_an_error(pair):
    with pytest.raises(SystemExit, match="KEY=VALUE"):
        _config_overrides([pair], RayuelaConfig)
