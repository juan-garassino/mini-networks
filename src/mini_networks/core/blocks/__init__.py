"""Shared building blocks — the few pieces of code models genuinely share.

The zoo's convention is SELF-CONTAINED model files (copy-paste over
abstraction, so each model.py reads as one lesson); a block graduates here
only when it is an exact duplicate or an awkward cross-model import.

Inventory (consumers per block):
  cnn.py        ConvBNReLU            classifier, vision_embed, mobilenet, convnext
                DepthwiseSeparable    mobilenet
  mlp.py        MLP                   tabular_classifier
  norm.py       RMSNorm               delta_attention, compressed_attention
  ema.py        EMA                   diffusion, gan
  attention.py  causal_mask           transformer, delta_attention, compressed_attention, text_seq2seq
                EncoderLayer          vit, audio, tabular, clip, grokking, text_diffusion, text_token_classifier, multimodal, vlm
                TransformerEncoderBlock   (no consumers — deletion candidate,
                                          kept pending an owner decision)

Same-mechanism, deliberately NOT unified (variants differ): dice_loss
(segmentation vs sam reductions), InfoNCE (simclr vs clip), Fourier
features (sam random-gaussian vs nerf geometric), SiTU-GLU (delta_attention-only).
The conceptual sharing is recorded in core/taxonomy.py instead.
"""
