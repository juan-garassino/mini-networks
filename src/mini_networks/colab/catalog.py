"""Catalog of runnable items: names, descriptions, display categories."""
from __future__ import annotations

from mini_networks.core.registry import MODEL_NAMES as MODELS  # noqa: F401
from mini_networks.core.taxonomy import (  # noqa: F401 — re-exported
    COMPOSITION_TAXONOMY,
    MODEL_TAXONOMY,
)

COMPOSITIONS = [
    "clip_guided_diffusion",
    "transformer_clip_diffusion",
    "gan_diffusion_comparison",
    "clip_guided_gan",
    "classifier_guided_diffusion",
    "rag_guided_generation",
    "lora_lm",
    "segment_then_detect",
    "multitask_vision",
    "diffusion_distillation",
    "audio_text_contrastive",
    "tabular_text_cross_attention",
    "audio_text_dual_encoder",
    "tabular_text_dual_encoder",
    "classifier_guided_gan",
    "rag_conditioned_diffusion",
    "image_captioning",
    "multimodal_fusion_baseline",
    "latent_diffusion",
    "mode_connect",
    "double_descent",
    "vlm",
    "gan_ada",
]

DESCRIPTIONS = {
    "clip":                          "Contrastive image–text matching on MNIST",
    "diffusion":                     "DDPM denoising with EMA + curriculum learning",
    "segmentation":                  "UNet binary / multiclass segmentation on MNIST",
    "detection":                     "YOLO-style digit localisation on 56×56 canvas",
    "classifier":                    "Small CNN classifier baseline on MNIST/Fashion",
    "resnet":                        "Mini ResNet baseline on MNIST/Fashion",
    "vit":                           "Mini ViT baseline on MNIST/Fashion",
    "vae":                           "Conv VAE reconstruction on MNIST/Fashion",
    "unet_ae":                       "UNet autoencoder reconstruction",
    "simclr":                        "SimCLR-lite contrastive vision pretraining",
    "dino":                          "DINO self-distillation ViT (EMA teacher, no labels)",
    "transformer":                   "Character-level TransformerLM on Shakespeare",
    "moe":                           "Mixture-of-Experts LM: router + top-1 experts + balance loss",
    "mamba":                         "NanoMamba state-space sequence model",
    "delta_attention":               "Delta attention: linear-time delta-rule hybrid + attention residuals + latent MoE",
    "compressed_attention":          "Compressed attention: CSA/HCA + hyper-connections + fine-grained MoE + t+2 head",
    "engram":                        "Engram: learned n-gram memory behind a hash, gated before attention",
    "looped_transformer":            "Looped transformer: one weight-tied block, many passes, a loss at each",
    "looped_transformer_v2":         "Looped transformer v2: Inkling 2 Mini's loop (depth + cross-loop attention), optional H-Net chunking",
    "engram":                        "Mini Engram: hashed n-gram lookup memory behind a context gate",
    "rayuela":                       "Rayuela: looped block that re-reads an n-gram memory and routes to experts each pass",
    "loopformer":                    "Mini LoopFormer: one block looped, time/step conditioning, elastic depth",
    "grokking":                      "Grokking study: delayed generalization on modular division (a/b mod 97)",
    "text_diffusion":                "LLaDA-mini: masked-diffusion char-LM, generation by iterative unmasking",
    "rpp_classifier":                "Residual Pathway Priors: conv + free pathways, equivariance as a soft prior",
    "gnn":                           "Graph convolutional network: transductive node classification on an SBM",
    "sam":                           "Mini SAM: promptable segmentation — clicks choose which digit to mask",
    "nerf":                          "Mini NeRF: a voxel-digit scene as a continuous field, novel-view PSNR",
    "alphazero":                     "Mini AlphaZero: MCTS self-play on tic-tac-toe distilled into a policy net",
    "gan":                           "Generator + Discriminator trained on MNIST",
    "rnn":                           "RNN / LSTM / GRU recurrent language model",
    "lora":                          "Low-rank fine-tuning: MNIST → FashionMNIST",
    "rag":                           "TF-IDF retrieval + TransformerLM generation",
    "rl_maze":                       "Q / DQN / PPO agents on a procedural maze",
    "rlhf":                          "PPO fine-tuning with Shakespearean reward",
    "grpo":                          "GRPO: group-relative advantages, no value net",
    "dpo":                           "DPO: preference pairs, no RL — implicit KL via reference",
    "reinforce":                     "REINFORCE policy gradient on a procedural maze",
    "audio_classifier":              "1D CNN classifier on speech digits",
    "audio_spectrogram":             "2D CNN on audio spectrograms",
    "audio_transformer":             "Transformer over spectrogram frames",
    "audio_melspectrogram":          "2D CNN on mel-spectrograms",
    "tabular_classifier":            "MLP classifier on Iris (tabular)",
    "tabular_diffusion":             "Diffusion for tabular data synthesis",
    "mobilenet":                     "Tiny MobileNet-like CNN baseline",
    "convnext":                      "Tiny ConvNeXt-like CNN baseline",
    "vision_embed":                  "Vision embedding encoder (contrastive)",
    "text_seq2seq":                  "Transformer encoder-decoder (seq2seq)",
    "text_token_classifier":         "Token classifier (vowel vs other)",
    "pixelcnn":                      "PixelCNN-lite autoregressive model",
    "wgan":                          "WGAN: Wasserstein critic + weight clipping fixes GAN mode collapse",
    "vqvae":                         "VQ-VAE: discrete codebook latent + straight-through estimator on MNIST",
    "cyclegan":                      "CycleGAN: unpaired MNIST↔Fashion translation via cycle-consistency + PatchGAN + image pool",
    "swin":                          "Swin Transformer: windowed + shifted-window attention hierarchy on MNIST",
    "convlstm":                      "ConvLSTM: spatio-temporal next-frame prediction on Moving-MNIST",
    "dcrnn":                         "DCRNN: graph diffusion convolution + GRU for sensor-graph time-series forecasting",
    "tile_diffusion":                "Tile diffusion: Game Boy screens drawn tile by tile by masked diffusion (synthetic world, or Pokémon Red locally)",
    "dit":                           "Mini DiT: Game Boy screens painted pixel by pixel, one patch per tile; grows connected worlds",
    "clip_guided_diffusion":         "CLIP + Diffusion — text-guided image generation",
    "transformer_clip_diffusion":    "Transformer + CLIP + Diffusion — LM steers generation",
    "gan_diffusion_comparison":      "GAN vs Diffusion — side-by-side educational comparison",
    "clip_guided_gan":               "GAN guided by CLIP similarity",
    "classifier_guided_diffusion":   "Classifier-guided diffusion sampling",
    "rag_guided_generation":         "Retrieve context then generate (RAG-guided)",
    "lora_lm":                        "LoRA adapter fine-tuning for TransformerLM",
    "segment_then_detect":           "Segmentation then bbox detection",
    "multitask_vision":              "Shared encoder with cls + seg + det heads",
    "diffusion_distillation":        "Distill diffusion teacher into small denoiser",
    "audio_text_contrastive":        "Audio-text contrastive alignment (speech digits)",
    "tabular_text_cross_attention":  "Tabular-text cross-attention alignment (Iris)",
    "audio_text_dual_encoder":       "Audio-text dual-encoder contrastive",
    "tabular_text_dual_encoder":     "Tabular-text dual-encoder contrastive",
    "classifier_guided_gan":         "Classifier-guided GAN",
    "rag_conditioned_diffusion":     "RAG-conditioned diffusion",
    "image_captioning":              "Image captioning (MNIST)",
    "multimodal_fusion_baseline":    "Image+text fusion classifier",
    "latent_diffusion":              "Latent diffusion (VAE + UNet)",
    "mode_connect":                  "Loss-surface simplex between two classifiers + cheap simplex ensemble",
    "double_descent":                "Width sweep on label-noised MNIST: test error falls, rises, falls again",
    "vlm":                           "Mini VLM: vision patch prefix + causal LM — templated MNIST QA in words",
    "gan_ada":                        "GAN + Adaptive Discriminator Augmentation: non-leaking aug at an adaptively tuned p (StyleGAN2-ADA)",
}

CATEGORY = {name: "Vision / Multimodal" for name in [
    "clip", "diffusion", "segmentation", "detection", "gan",
    "classifier", "resnet", "vit", "vae", "unet_ae", "simclr", "dino",
]}
CATEGORY.update({name: "Language" for name in ["transformer", "moe", "mamba", "delta_attention", "compressed_attention", "engram", "looped_transformer", "looped_transformer_v2", "loopformer", "rayuela", "grokking", "text_diffusion", "rnn", "lora", "rag", "rlhf", "grpo", "dpo"]})
CATEGORY["rl_maze"] = "Reinforcement Learning"
CATEGORY["reinforce"] = "Reinforcement Learning"
CATEGORY["audio_classifier"] = "Audio"
CATEGORY["audio_spectrogram"] = "Audio"
CATEGORY["audio_transformer"] = "Audio"
CATEGORY["audio_melspectrogram"] = "Audio"
CATEGORY["tabular_classifier"] = "Tabular"
CATEGORY["tabular_diffusion"] = "Tabular"
CATEGORY["mobilenet"] = "Vision / Multimodal"
CATEGORY["convnext"] = "Vision / Multimodal"
CATEGORY["rpp_classifier"] = "Vision / Multimodal"
CATEGORY["gnn"] = "Graphs"
CATEGORY["sam"] = "Vision / Multimodal"
CATEGORY["nerf"] = "Vision / Multimodal"
CATEGORY["wgan"] = "Vision / Multimodal"
CATEGORY["vqvae"] = "Vision / Multimodal"
CATEGORY["cyclegan"] = "Vision / Multimodal"
CATEGORY["swin"] = "Vision / Multimodal"
CATEGORY["convlstm"] = "Vision / Multimodal"
CATEGORY["dcrnn"] = "Graphs"
CATEGORY["tile_diffusion"] = "Vision / Multimodal"
CATEGORY["dit"] = "Vision / Multimodal"
CATEGORY["alphazero"] = "RL / Alignment"
CATEGORY["vision_embed"] = "Vision / Multimodal"
CATEGORY["text_seq2seq"] = "Language"
CATEGORY["text_token_classifier"] = "Language"
CATEGORY["pixelcnn"] = "Vision / Multimodal"
CATEGORY["clip_guided_diffusion"] = "Composition"
CATEGORY["transformer_clip_diffusion"] = "Composition"
CATEGORY["gan_diffusion_comparison"] = "Composition"
CATEGORY["clip_guided_gan"] = "Composition"
CATEGORY["classifier_guided_diffusion"] = "Composition"
CATEGORY["rag_guided_generation"] = "Composition"
CATEGORY["lora_lm"] = "Composition"
CATEGORY["segment_then_detect"] = "Composition"
CATEGORY["multitask_vision"] = "Composition"
CATEGORY["diffusion_distillation"] = "Composition"
CATEGORY["audio_text_contrastive"] = "Composition"
CATEGORY["tabular_text_cross_attention"] = "Composition"
CATEGORY["audio_text_dual_encoder"] = "Composition"
CATEGORY["tabular_text_dual_encoder"] = "Composition"
CATEGORY["classifier_guided_gan"] = "Composition"
CATEGORY["rag_conditioned_diffusion"] = "Composition"
CATEGORY["image_captioning"] = "Composition"
CATEGORY["multimodal_fusion_baseline"] = "Composition"
CATEGORY["latent_diffusion"] = "Composition"
CATEGORY["gan_ada"] = "Composition"
