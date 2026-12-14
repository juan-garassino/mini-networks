"""Word-bounded BPE and bits per character.

Motivated by models/transformer/tokenizer.py (merges inside words only),
core/data/registry.py::BPETextFileDataset (chars_per_token) and
models/transformer/trainer.py::with_bpc (eval_bpc).
"""
from __future__ import annotations

import json
import math

import pytest

from mini_networks.core.logging.logger import Logger
from mini_networks.models.engram.trainer import canonical_ids
from mini_networks.models.transformer.config import TransformerConfig
from mini_networks.models.transformer.tokenizer import BPETokenizer, _merge
from mini_networks.models.transformer.trainer import (
    TransformerTrainer,
    make_transformer_dataloader,
)

SPANISH = (
    "—¿Te das cuenta? —dijo Oliveira—. La Maga no sabía que el niño tenía un año.\n"
    "¡Qué pingüino más raro! La maga miraba la lluvia, la lluvia miraba a la Maga.\n"
) * 30


def trained(text: str = SPANISH, vocab_size: int = 400) -> BPETokenizer:
    tok = BPETokenizer()
    tok.train(text, vocab_size=vocab_size)
    return tok


def in_order(tok: BPETokenizer, piece: str) -> list[int]:
    """Reference encoder: every merge, in the order learned, over one piece."""
    ids = list(piece.encode("utf-8"))
    for (a, b), merged in tok.merges:
        ids = _merge(ids, a, b, merged)
    return ids


class TestMerges:
    def test_the_most_frequent_pair_is_merged_first_counting_repeated_words(self):
        tok = BPETokenizer()
        tok.train("ab ab ab cd", vocab_size=300)
        # pieces: "ab" once, " ab" twice, " cd" once -> (a,b) 3 times, (space,ab) twice,
        # every other pair once, which is under min_frequency
        assert tok.merges == [((97, 98), 256), ((32, 256), 257)]
        assert tok.vocab[257] == b" ab"

    def test_a_repeated_word_outweighs_a_pair_spread_over_rare_words(self):
        tok = BPETokenizer()
        tok.train("zz zz zz zz zz qua que qui", vocab_size=257)
        # (z,z) is in two distinct pieces but five words; (q,u) is in three pieces, three words
        assert tok.merges == [((122, 122), 256)]

    def test_a_merge_never_joins_two_words(self):
        tok = trained()
        assert len(tok.merges) > 50
        for (_, _), merged in tok.merges:
            token = tok.vocab[merged].decode("utf-8", errors="replace")
            assert " " not in token[1:], token
            # punctuation and line breaks are pieces of their own
            if any(c in token for c in "\n—¿?¡!.,"):
                assert len(token) == 1, token
        # "la lluvia" is the commonest two-word run and still two pieces
        assert len(tok.encode(" la lluvia")) >= 2

    def test_training_stops_at_the_target_size(self):
        assert trained(vocab_size=300).vocab_size == 300

    def test_training_stops_when_no_pair_repeats(self):
        tok = BPETokenizer()
        tok.train("abc", vocab_size=300)
        assert tok.merges == []

    def test_training_is_deterministic(self):
        assert trained().merges == trained().merges


class TestEncode:
    @pytest.mark.parametrize("text", [
        "La Maga —dijo— ¿qué?", "snake_case_word y 1984\ttab\n\nfin", "pingüino desconocidísimo 🙂",
        "", " ", "  dos  espacios  ",
    ])
    def test_round_trip(self, text):
        tok = trained()
        assert tok.decode(tok.encode(text)) == text

    def test_encoding_shortens_known_text(self):
        tok = trained()
        assert len(tok.encode(SPANISH)) < len(SPANISH.encode("utf-8")) / 2

    def test_encode_equals_applying_every_merge_in_order_per_word(self):
        tok = trained()
        text = "la Maga miraba la lluvia rara"
        expected = in_order(tok, "la") + in_order(tok, " Maga") + in_order(tok, " miraba") \
            + in_order(tok, " la") + in_order(tok, " lluvia") + in_order(tok, " rara")
        assert tok.encode(text) == expected

    def test_a_word_is_encoded_the_same_wherever_it_stands(self):
        tok = trained()
        alone = tok.encode(" lluvia")
        ids = tok.encode("x lluvia y")
        assert ids[1:1 + len(alone)] == alone


class TestSaveLoad:
    def test_round_trip_keeps_the_encoding(self, tmp_path):
        tok = trained()
        tok.save(str(tmp_path / "t.json"))
        loaded = BPETokenizer.load(str(tmp_path / "t.json"))
        assert loaded.word_bounded is True
        assert loaded.encode(SPANISH[:200]) == tok.encode(SPANISH[:200])

    def test_a_file_saved_before_word_bounds_still_merges_across_words(self, tmp_path):
        path = tmp_path / "old.json"
        path.write_text(json.dumps({"merges": [[[97, 32], 256]]}))  # "a" + space
        old = BPETokenizer.load(str(path))
        assert old.word_bounded is False
        assert old.encode("a h") == [256, 104]
        # the same merge table, word-bounded, cannot use it
        new = BPETokenizer()
        new.merges, new.vocab[256] = old.merges, b"a "
        assert new.encode("a h") == [97, 32, 104]


class TestCharDecode:
    def test_the_character_numbered_zero_is_not_dropped(self, tmp_path):
        from mini_networks.core.data.registry import TextFileDataset
        from mini_networks.models.transformer.tokenizer import CharTokenizer

        path = tmp_path / "t.txt"
        path.write_text("uno\ndos tres\n" * 40, encoding="utf-8")
        tok = TextFileDataset(str(path), seq_len=8).tokenizer
        assert tok.stoi["\n"] == 0
        assert tok.decode(tok.encode("uno\ndos")) == "uno\ndos"
        tok.save(str(tmp_path / "tok.json"))
        assert CharTokenizer.load(str(tmp_path / "tok.json")).decode(tok.encode("tres\nuno")) == "tres\nuno"

    def test_padding_is_still_skipped_when_no_character_owns_zero(self):
        from mini_networks.models.transformer.tokenizer import CharTokenizer

        tok = CharTokenizer.from_text("abc")
        assert 0 not in tok.stoi.values()
        assert tok.decode([0] + tok.encode("cab") + [0]) == "cab"


class TestCanonicalIds:
    def test_case_folds_and_half_characters_stay_apart(self):
        tok = trained()
        canon = canonical_ids(tok, tok.vocab_size).tolist()
        upper, lower = tok.encode(" La"), tok.encode(" la")
        assert len(upper) == len(lower) == 1 and upper != lower
        assert canon[upper[0]] == canon[lower[0]]
        # 0xC3 and 0xA9 are the two bytes of "é": neither is text on its own
        assert canon[0xC3] == 0xC3 and canon[0xA9] == 0xA9
        assert canon[ord("A")] == canon[ord("a")] == ord("A")


class TestBitsPerCharacter:
    def _evaluate(self, tmp_path, tokenizer_type):
        path = tmp_path / "es.txt"
        path.write_text(SPANISH * 4, encoding="utf-8")
        config = TransformerConfig(
            fast_demo=True, device="cpu", text_file=str(path), seq_len=16,
            tokenizer_type=tokenizer_type, bpe_vocab_size=300,
            output_dir=str(tmp_path), checkpoint_root=str(tmp_path),
        )
        trainer = TransformerTrainer()
        logger = Logger(output_dir=str(tmp_path), run_name=tokenizer_type)
        trainer.train(config, make_transformer_dataloader(config, "train"), logger)
        loader = make_transformer_dataloader(config, "test")
        return trainer.evaluate(config, loader, logger), loader.dataset

    def test_characters_are_one_token_each(self, tmp_path):
        metrics, dataset = self._evaluate(tmp_path, "char")
        assert dataset.chars_per_token == 1.0
        assert metrics["eval_bpc"] == pytest.approx(metrics["eval_loss"] / math.log(2))

    def test_subword_loss_is_spread_over_the_characters_it_covers(self, tmp_path):
        metrics, dataset = self._evaluate(tmp_path, "bpe")
        assert dataset.chars_per_token == pytest.approx(len(dataset.text) / len(dataset._data))
        assert dataset.chars_per_token > 1.3
        assert metrics["eval_bpc"] == pytest.approx(
            metrics["eval_loss"] / (math.log(2) * dataset.chars_per_token))
