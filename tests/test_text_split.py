"""The text datasets' held-out split is real (train = first 90%, test = last 10%)."""
from mini_networks.core.data.registry import get_dataset


class TestTextSplit:
    """The held-out split is real: no test character sits inside a train window."""

    def _file(self, tmp_path):
        path = tmp_path / "corpus.txt"
        path.write_text("".join(chr(97 + i % 26) for i in range(2000)), encoding="utf-8")
        return str(path)

    def test_train_and_test_are_disjoint_and_cover_the_file(self, tmp_path):
        path = self._file(tmp_path)
        train = get_dataset("text_file", str(tmp_path), split="train", file_path=path, seq_len=16)
        test = get_dataset("text_file", str(tmp_path), split="test", file_path=path, seq_len=16)
        full = open(path, encoding="utf-8").read()
        assert len(train.text) == 1800 and len(test.text) == 200
        assert train.text + test.text == full
        assert train.stoi == test.stoi                        # shared vocabulary

    def test_bpe_split_is_disjoint_with_one_tokenizer(self, tmp_path):
        path = self._file(tmp_path)
        kw = dict(file_path=path, seq_len=16, tokenizer_type="bpe", bpe_vocab_size=270)
        train = get_dataset("text_file", str(tmp_path), split="train", **kw)
        test = get_dataset("text_file", str(tmp_path), split="test", **kw)
        full = open(path, encoding="utf-8").read()
        assert train.text + test.text == full
        assert train.tokenizer.merges == test.tokenizer.merges


class TestCortazar:
    """The cortazar dataset joins the books in name order and keeps the same split."""

    def _books(self, tmp_path):
        books = tmp_path / "spanish" / "authors" / "cortazar"
        books.mkdir(parents=True)
        (books / "b.txt").write_text("segundo libro " * 40, encoding="utf-8")
        (books / "a.txt").write_text("primer libro " * 40, encoding="utf-8")
        return books

    def test_joins_books_in_order(self, tmp_path):
        self._books(tmp_path)
        train = get_dataset("cortazar", str(tmp_path), split="train", seq_len=16)
        test = get_dataset("cortazar", str(tmp_path), split="test", seq_len=16)
        joined = (tmp_path / "cortazar.txt").read_text(encoding="utf-8")
        assert joined.startswith("primer libro") and "\n\nsegundo libro" in joined
        assert train.text + test.text == joined

    def test_missing_books_say_where_to_put_them(self, tmp_path):
        import pytest

        with pytest.raises(FileNotFoundError, match="spanish/authors/cortazar"):
            get_dataset("cortazar", str(tmp_path), split="train", seq_len=16)
