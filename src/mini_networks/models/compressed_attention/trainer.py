"""Compressed attention trainer — TransformerTrainer with a CompressedAttentionLM build."""
from __future__ import annotations

from mini_networks.models.compressed_attention.config import CompressedAttentionConfig
from mini_networks.models.compressed_attention.model import CompressedAttentionLM
from mini_networks.models.transformer.trainer import (
    TransformerTrainer,
    make_transformer_dataloader,
)

# Same char/BPE text loader as transformer: (x [B, seq_len], y = x shifted by one).
make_compressed_attention_dataloader = make_transformer_dataloader


class CompressedAttentionTrainer(TransformerTrainer):
    """Inherits train/evaluate/infer/load_checkpoint — only the model differs.

    Loss = next-token CE + CompressedAttentionLM's aux (MoE balance + weighted MTP CE).
    Checkpoint: `model.pt` + `tokenizer.json`. evaluate() -> {"eval_loss"}
    (pure next-token CE, aux excluded); infer({"prompt", "max_new_tokens",
    "temperature"}) -> {"generated": text} ({"tokens"} if no tokenizer).
    """

    def _build(self, config: CompressedAttentionConfig) -> CompressedAttentionLM:  # type: ignore[override]
        return CompressedAttentionLM(
            vocab_size=config.vocab_size,
            d_model=config.d_model,
            n_heads=config.n_heads,
            n_layers=config.n_layers,
            d_ff=config.d_ff,
            seq_len=config.seq_len,
            dropout=config.dropout,
            csa_m=config.csa_m,
            csa_top_k=config.csa_top_k,
            hca_m=config.hca_m,
            hca_every=config.hca_every,
            kv_dim=config.kv_dim,
            n_win=config.n_win,
            rope_dims=config.rope_dims,
            use_mhc=config.use_mhc,
            n_hc=config.n_hc,
            sinkhorn_iters=config.sinkhorn_iters,
            fine_num_experts=config.fine_num_experts,
            fine_top_k=config.fine_top_k,
            fine_num_shared=config.fine_num_shared,
            balance_gamma=config.balance_gamma,
            mtp_weight=config.mtp_weight,
        ).to(config.device)
