"""CLIP-guided diffusion: text query -> CLIP routing -> class-conditional DDPM.

Trains (in this composition, from scratch) and then connects:

  CLIPModel       — encodes text queries and digit images into a shared embedding space
  ConditionedUNet — denoises images conditioned on class label + timestep (CFG)
  NoiseScheduler  — DDPM forward/reverse process
  VAE (optional)  — runs diffusion in a compact latent space instead of pixel space

Pipeline
--------
Training (two independent phases):
  1. Train CLIP on MNIST image-text pairs  →  clip.pt
  2. Train ConditionedUNet on MNIST with CFG  →  unet.pt
  (Optional) Pre-train VAE  →  vae.pt

Inference:
  text_to_image(query):
    1. Encode query with CLIP text encoder
    2. Compare against stored per-class text embeddings → nearest class id
    3. Run CFG sampling with that class id (pixel-space or VAE latent)
    4. Decode VAE if used

The rotation trick (dual_oscillation):
  During the reverse diffusion loop, every `flip_every` steps:
    - Rotate the current latent/image 180° with torch.rot90(k=2)
    - Toggle the conditioning class between class_a and class_b
  Effect: the diffusion trajectory oscillates between two classes
  while spatial structure is preserved through the rotation symmetry.
  rotation_carousel generalises this to any class cycle and rot90 step.

What it demonstrates: a contrastive text encoder can turn free text into a
condition a generator understands, and classifier-free guidance (Ho &
Salimans, 2022) sharpens that condition at sampling time:

    eps = (1 + w) * eps(x_t, t, class) - w * eps(x_t, t, no class)

Deliberately simplified: CLIP is used only as a *router* — the query is
snapped to the nearest of 10 cached class-text embeddings and the UNet is
conditioned on that class id. True CLIP-guided diffusion (e.g. GLIDE's CLIP
guidance) instead follows grad_x of CLIP(image, text) during sampling and
can express anything the text encoder can; here the vocabulary is
"which digit". Text is character-tokenised (``ord(c) % vocab_size``), and
with ``use_vae`` the VAE is pretrained separately and frozen (no joint
LDM training).
"""
from __future__ import annotations


import torch
import torch.nn.functional as F

from mini_networks.core.config import BaseConfig
from mini_networks.core.data.registry import get_dataloader
from mini_networks.core.logging.logger import Logger
from mini_networks.models.clip.data import label_to_tokens, label_to_all_tokens
from mini_networks.models.clip.model import CLIPModel
from mini_networks.models.diffusion.model import ConditionedUNet
from mini_networks.models.diffusion.scheduler import NoiseScheduler
from mini_networks.models.diffusion.vae import VAE, vae_loss
from mini_networks.core.diffusion.sampling import sample_loop

import logging

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class CLIPGuidedDiffusionConfig(BaseConfig):
    """Knobs by stage. CLIP: ``embed_dim``, ``text_*`` sizes,
    ``clip_temperature``. Diffusion: ``timesteps`` (tier-capped through
    ``effective_timesteps`` for both training and sampling), ``drop_prob``
    (CFG label dropout), ``guide_weight`` w. Latent mode: ``use_vae`` +
    ``vae_latent_channels`` (latents are [C,7,7]). Rotation trick:
    ``flip_every`` (denoising steps between rotations/class switches)."""

    model_name: str = "clip_guided_diffusion"

    # CLIP
    embed_dim: int = 128
    vocab_size: int = 256
    text_seq_len: int = 32
    text_d_model: int = 64
    text_n_heads: int = 2
    text_n_layers: int = 2
    clip_temperature: float = 0.07

    # Conditioned diffusion
    n_classes: int = 10
    n_feat: int = 64
    timesteps: int = 400
    beta_start: float = 1e-4
    beta_end: float = 0.02
    drop_prob: float = 0.1        # CFG label-drop probability during training
    guide_weight: float = 2.0    # w in eps = (1+w)*eps_cond - w*eps_uncond

    # VAE (latent diffusion)
    use_vae: bool = False
    vae_latent_channels: int = 4
    vae_kl_weight: float = 1e-3
    vae_pretrain_epochs: int = 5

    # Rotation trick
    flip_every: int = 50          # toggle class + rotate latent every N denoising steps

    dataset: str = "mnist"


# ---------------------------------------------------------------------------
# Composition class
# ---------------------------------------------------------------------------

def turn_view(x: torch.Tensor, turn: int | str) -> torch.Tensor:
    """x as seen through `turn`: a number of quarter turns, or "mirror"."""
    return x.flip(-1) if turn == "mirror" else torch.rot90(x, k=int(turn), dims=(-2, -1))


def turn_back(x: torch.Tensor, turn: int | str) -> torch.Tensor:
    return x.flip(-1) if turn == "mirror" else torch.rot90(x, k=-int(turn), dims=(-2, -1))


class CLIPGuidedDiffusion:
    """
    Orchestrates CLIP + ConditionedUNet (+ optional VAE) into a single
    text-to-image pipeline with the rotation oscillation trick.
    """

    def __init__(self):
        """Start empty; ``train_all`` (or the per-phase trainers) fill the parts."""
        self.clip: CLIPModel | None = None
        self.unet: ConditionedUNet | None = None
        self.scheduler: NoiseScheduler | None = None
        self.vae: VAE | None = None
        # Per-class text embeddings stored after CLIP training for retrieval
        self._class_text_embeds: dict[int, torch.Tensor] = {}

    # ------------------------------------------------------------------
    # Build helpers
    # ------------------------------------------------------------------

    def _build_clip(self, config: CLIPGuidedDiffusionConfig) -> CLIPModel:
        """Image + text towers projecting into a shared ``embed_dim`` space."""
        return CLIPModel(
            embed_dim=config.embed_dim,
            vocab_size=config.vocab_size,
            text_d_model=config.text_d_model,
            text_n_heads=config.text_n_heads,
            text_n_layers=config.text_n_layers,
            text_seq_len=config.text_seq_len,
            temperature=config.clip_temperature,
        ).to(config.device)

    def _build_unet(self, config: CLIPGuidedDiffusionConfig) -> ConditionedUNet:
        """Class+time conditioned UNet; 1 input channel in pixel mode, C in latent mode."""
        in_ch = config.vae_latent_channels if config.use_vae else 1
        return ConditionedUNet(
            in_channels=in_ch,
            n_feat=config.n_feat,
            n_classes=config.n_classes,
            drop_prob=config.drop_prob,
            timesteps=config.effective_timesteps,  # time-embedding normalizer must match the chain
        ).to(config.device)

    def _build_scheduler(self, config: CLIPGuidedDiffusionConfig) -> NoiseScheduler:
        """Linear-beta DDPM schedule over the tier's ``effective_timesteps``."""
        return NoiseScheduler(
            timesteps=config.effective_timesteps,
            beta_start=config.beta_start,
            beta_end=config.beta_end,
        ).to(torch.device(config.device))

    def _build_vae(self, config: CLIPGuidedDiffusionConfig) -> VAE:
        """Conv VAE: [B,1,28,28] in [-1,1] <-> latent [B,C,7,7]."""
        return VAE(latent_channels=config.vae_latent_channels).to(config.device)

    # ------------------------------------------------------------------
    # Phase 1 — CLIP training
    # ------------------------------------------------------------------

    def train_clip(
        self,
        config: CLIPGuidedDiffusionConfig,
        logger: Logger,
    ) -> None:
        """Train CLIP on MNIST image-caption pairs, then cache class embeddings.

        Symmetric contrastive loss per batch; logs ``clip_loss`` per epoch and
        saves ``clip.pt``. Always uses MNIST regardless of ``config.dataset``.
        """
        clip = self._build_clip(config)
        opt = torch.optim.AdamW(clip.parameters(), lr=config.learning_rate)
        dl = get_dataloader(
            name="mnist",
            data_root=config.data_root,
            split="train",
            task="clip",
            batch_size=config.effective_batch_size,
            fast_demo=config.effective_fast_demo,
            sample_limit=config.dataset_sample_limit,
            seq_len=config.text_seq_len,
            vocab_size=config.vocab_size,
        )

        for epoch in range(config.effective_epochs):
            clip.train()
            total = 0.0
            for images, tokens, _ in dl:
                images, tokens = images.to(config.device), tokens.to(config.device)
                img_emb, txt_emb = clip(images, tokens)
                loss = clip.contrastive_loss(img_emb, txt_emb)
                opt.zero_grad(); loss.backward(); opt.step()
                total += loss.item()
            avg = total / max(1, len(dl))
            logger.log_metrics(epoch, {"clip_loss": avg})
            log.info(f"  [CLIP] epoch {epoch}  loss {avg:.4f}")

        self.clip = clip
        torch.save(clip.state_dict(), logger.artifact_path("clip.pt"))
        self._cache_class_embeddings(config)

    def _cache_class_embeddings(self, config: CLIPGuidedDiffusionConfig) -> None:
        """Store one text embedding per digit class by averaging over all caption templates."""
        assert self.clip is not None
        self.clip.eval()
        self._class_text_embeds = {}
        with torch.no_grad():
            for label in range(config.n_classes):
                # Encode every caption in the pool and average → richer class representation
                all_tokens = label_to_all_tokens(label, config.text_seq_len, config.vocab_size)
                all_tokens = all_tokens.to(config.device)           # [N, T]
                embs = self.clip.encode_text(all_tokens)            # [N, D] normalised
                emb = F.normalize(embs.mean(dim=0), dim=-1)         # re-normalise mean
                self._class_text_embeds[label] = emb.cpu()

    # ------------------------------------------------------------------
    # Phase 1b — Optional VAE pre-training
    # ------------------------------------------------------------------

    def train_vae(
        self,
        config: CLIPGuidedDiffusionConfig,
        logger: Logger,
    ) -> None:
        """Pre-train the VAE on reconstruction + ``vae_kl_weight`` * KL.

        Epochs are tier-scaled from ``vae_pretrain_epochs`` (M caps at 2).
        Logs ``vae_loss``; saves ``vae.pt``. Only called when ``use_vae``.
        """
        vae = self._build_vae(config)
        opt = torch.optim.Adam(vae.parameters(), lr=config.learning_rate)
        dl = get_dataloader(
            config.dataset, config.data_root, split="train",
            task="classification",
            batch_size=config.effective_batch_size,
            fast_demo=config.effective_fast_demo,
            sample_limit=config.dataset_sample_limit,
        )
        epochs = config.tier_epochs(config.vae_pretrain_epochs, medium_cap=2)
        for epoch in range(epochs):
            vae.train()
            total = 0.0
            for images, _ in dl:
                images = images.to(config.device) * 2.0 - 1.0   # [-1, 1]
                recon, mu, logvar = vae(images)
                loss = vae_loss(recon, images, mu, logvar, config.vae_kl_weight)
                opt.zero_grad(); loss.backward(); opt.step()
                total += loss.item()
            avg = total / max(1, len(dl))
            logger.log_metrics(epoch, {"vae_loss": avg})
            log.info(f"  [VAE]  epoch {epoch}  loss {avg:.4f}")
        self.vae = vae
        torch.save(vae.state_dict(), logger.artifact_path("vae.pt"))

    # ------------------------------------------------------------------
    # Phase 2 — Conditioned diffusion training
    # ------------------------------------------------------------------

    def train_diffusion(
        self,
        config: CLIPGuidedDiffusionConfig,
        logger: Logger,
    ) -> None:
        """Train the class-conditioned UNet for classifier-free guidance.

        Standard eps-prediction MSE on pixels (or on frozen-VAE latents when
        ``use_vae``), with each label dropped with probability ``drop_prob``
        so the same network also learns the unconditional eps. Logs
        ``diffusion_loss``; saves ``unet.pt``.
        """
        unet = self._build_unet(config)
        scheduler = self._build_scheduler(config)
        self.unet = unet
        self.scheduler = scheduler
        opt = torch.optim.Adam(unet.parameters(), lr=config.learning_rate)

        dl = get_dataloader(
            config.dataset, config.data_root, split="train",
            task="classification",
            batch_size=config.effective_batch_size,
            fast_demo=config.effective_fast_demo,
            sample_limit=config.dataset_sample_limit,
        )

        T = config.effective_timesteps
        # VAE frozen in eval mode: stable BatchNorm stats for latent encoding
        if self.vae is not None:
            self.vae.eval()
        for epoch in range(config.effective_epochs):
            unet.train()
            total = 0.0
            for images, labels in dl:
                images = images.to(config.device) * 2.0 - 1.0   # [-1, 1]
                labels = labels.to(config.device)
                B = images.shape[0]

                # Encode to VAE latent if using LDM
                if config.use_vae and self.vae is not None:
                    with torch.no_grad():
                        mu, logvar = self.vae.encode(images)
                        x0 = self.vae.reparameterise(mu, logvar)
                else:
                    x0 = images

                t = torch.randint(0, T, (B,), device=config.device)
                noise = torch.randn_like(x0)
                xt = scheduler.add_noise(x0, noise, t)

                # Randomly drop class labels for CFG training (mask 1 = drop:
                # the UNet then sees "no class" and learns eps_uncond too)
                context_mask = torch.bernoulli(
                    torch.full((B,), config.drop_prob, device=config.device)
                ).long()

                pred = unet(xt, t, labels, context_mask)
                loss = F.mse_loss(pred, noise)
                opt.zero_grad(); loss.backward(); opt.step()
                total += loss.item()

            avg = total / max(1, len(dl))
            logger.log_metrics(epoch, {"diffusion_loss": avg})
            log.info(f"  [Diffusion] epoch {epoch}  loss {avg:.4f}")

        torch.save(unet.state_dict(), logger.artifact_path("unet.pt"))

    # ------------------------------------------------------------------
    # Convenience: train everything
    # ------------------------------------------------------------------

    def train_all(
        self,
        config: CLIPGuidedDiffusionConfig,
        logger: Logger,
    ) -> None:
        """Run every phase: CLIP, then (if ``use_vae``) the VAE, then the UNet.

        Artifacts: ``clip.pt``, optional ``vae.pt``, ``unet.pt``; the config is
        logged first.
        """
        logger.log_config(config.model_dump())
        self.train_clip(config, logger)
        if config.use_vae:
            self.train_vae(config, logger)
        self.train_diffusion(config, logger)

    # ------------------------------------------------------------------
    # Inference helpers
    # ------------------------------------------------------------------

    def text_to_class(
        self,
        text_query: str,
        config: CLIPGuidedDiffusionConfig,
    ) -> int:
        """Return the digit class (0-9) whose text embedding best matches the query.

        The query is character-tokenised like the training captions, embedded
        by the CLIP text tower, and compared by dot product (both unit norm,
        so cosine) with the cached per-class mean embeddings.
        """
        assert self.clip is not None, "Train or load CLIP first."
        assert self._class_text_embeds, "Call _cache_class_embeddings() first."
        self.clip.eval()
        tokens = label_to_tokens(0, config.text_seq_len, config.vocab_size)
        # Encode the raw query string character-by-character
        raw = [ord(c) % config.vocab_size for c in text_query]
        raw = raw[:config.text_seq_len] + [0] * max(0, config.text_seq_len - len(raw))
        tokens = torch.tensor(raw, dtype=torch.long).unsqueeze(0).to(config.device)
        with torch.no_grad():
            query_emb = self.clip.encode_text(tokens).squeeze(0).cpu()

        best_class, best_score = 0, -float("inf")
        for cls_id, cls_emb in self._class_text_embeds.items():
            score = (query_emb * cls_emb).sum().item()
            if score > best_score:
                best_score, best_class = score, cls_id
        return best_class

    @torch.no_grad()
    def sample(
        self,
        class_id: int,
        n_samples: int,
        config: CLIPGuidedDiffusionConfig,
    ) -> torch.Tensor:
        """Classifier-free guidance sampling for one class.

            eps = (1 + w) * eps_cond  -  w * eps_uncond,   w = config.guide_weight

        w = 0 is plain conditional sampling; larger w exaggerates the class
        direction (crisper, less diverse). Two UNet passes per step.

        Returns:
            [n_samples, 1, 28, 28] images in [0, 1] (VAE-decoded in latent mode).
        """
        assert self.unet is not None and self.scheduler is not None
        unet, scheduler = self.unet, self.scheduler
        unet.eval()
        if self.vae is not None:
            self.vae.eval()
        dev = config.device

        if config.use_vae and self.vae is not None:
            shape = (n_samples, *self.vae.latent_size)
        else:
            shape = (n_samples, 1, 28, 28)

        labels = torch.full((n_samples,), class_id, dtype=torch.long, device=dev)
        uncond_mask = torch.ones(n_samples, dtype=torch.long, device=dev)   # all unconditional
        cond_mask = torch.zeros(n_samples, dtype=torch.long, device=dev)    # all conditional
        x = sample_loop(
            scheduler=scheduler,
            predict_noise=lambda x, t_batch, t, _: (
                (1 + config.guide_weight) * unet(x, t_batch, labels, cond_mask)
                - config.guide_weight * unet(x, t_batch, labels, uncond_mask)
            ),
            shape=shape,
            device=dev,
            timesteps=config.effective_timesteps,
        )

        if config.use_vae and self.vae is not None:
            x = self.vae.decode(x)

        return (x.clamp(-1, 1) + 1) / 2   # → [0, 1]

    @torch.no_grad()
    def text_to_image(
        self,
        text_query: str,
        config: CLIPGuidedDiffusionConfig,
        n_samples: int = 4,
    ) -> tuple[torch.Tensor, int]:
        """Full pipeline: text → nearest class → CFG samples. Returns (images, class_id)."""
        class_id = self.text_to_class(text_query, config)
        images = self.sample(class_id, n_samples, config)
        return images, class_id

    @torch.no_grad()
    def rotation_carousel(
        self,
        classes: list[int],
        config: CLIPGuidedDiffusionConfig,
        flip_every: int | None = None,
        rot_k: int | None = None,
        return_frames: bool = False,
    ) -> torch.Tensor | tuple[torch.Tensor, list[torch.Tensor]]:
        """Generalized rotation trick: every `flip_every` denoising steps,
        rotate the latent by rot_k·90° and advance to the NEXT class in
        `classes` (cyclic). 1 class = pure rotation-equivariance test,
        2 classes = the classic 180° duel (6↔9), 4 classes = a quarter-turn
        carousel with one class per orientation.

        Returns the final [1, 1, 28, 28] image in [0, 1] (CPU), plus ~16
        evenly spaced intermediate frames when ``return_frames``.
        """
        assert self.unet is not None and self.scheduler is not None
        assert classes, "need at least one class"
        # Default rotation: full turn distributed over the class cycle.
        k = rot_k if rot_k is not None else max(1, 4 // len(classes))
        unet, scheduler = self.unet, self.scheduler
        unet.eval()
        if self.vae is not None:
            self.vae.eval()
        dev = config.device
        every = flip_every if flip_every is not None else config.flip_every

        if config.use_vae and self.vae is not None:
            shape = (1, *self.vae.latent_size)
        else:
            shape = (1, 1, 28, 28)

        x = torch.randn(shape, device=dev)
        frames: list[torch.Tensor] = []
        uncond_mask = torch.ones(1, dtype=torch.long, device=dev)
        cond_mask = torch.zeros(1, dtype=torch.long, device=dev)
        T = config.effective_timesteps
        state = {"idx": 0}

        def predict_noise(x, t_batch, t, state):
            """CFG eps for the class currently at the head of the cycle."""
            label = torch.tensor([classes[state["idx"] % len(classes)]],
                                 dtype=torch.long, device=dev)
            eps_cond = unet(x, t_batch, label, cond_mask)
            eps_uncond = unet(x, t_batch, label, uncond_mask)
            return (1 + config.guide_weight) * eps_cond - config.guide_weight * eps_uncond

        def step_cb(x, t, step, state):
            """Every ``every`` steps rotate x and advance the class; maybe grab a frame."""
            if every > 0 and step > 0 and step % every == 0:
                x = torch.rot90(x, k=k, dims=(-2, -1))
                state["idx"] += 1
            if return_frames and (step % max(1, T // 16) == 0):
                decoded = self.vae.decode(x) if (config.use_vae and self.vae) else x
                frames.append(((decoded.clamp(-1, 1) + 1) / 2).cpu())
            return x

        x = sample_loop(
            scheduler=scheduler,
            predict_noise=predict_noise,
            shape=shape,
            device=dev,
            timesteps=T,
            step_callback=step_cb,
            state=state,
        )
        if config.use_vae and self.vae is not None:
            x = self.vae.decode(x)
        final = ((x.clamp(-1, 1) + 1) / 2).cpu()
        if return_frames:
            return final, frames
        return final

    @torch.no_grad()
    def two_faces(
        self,
        class_a: int,
        class_b: int,
        turn: int | str,
        config: CLIPGuidedDiffusionConfig,
        n_samples: int = 32,
        flip_every: int = 10,
        return_frames: bool = False,
    ) -> torch.Tensor | tuple[torch.Tensor, list[torch.Tensor]]:
        """Pictures that read as class_a as they are and as class_b through `turn`.

        Denoise one view as class_a, then every `flip_every` steps switch to the turned view and
        the other class. `turn` is a number of quarter turns or "mirror". Results come back in
        class_a's view, in [0, 1]. 10 scored as well as averaging both views at every step
        (the visual-anagram method) at half the model calls; 50 leaves the last class's detail on
        top. How well it works depends on the pair: strokes have to survive the turn in both readings.
        """
        assert self.unet is not None and self.scheduler is not None
        unet = self.unet.eval()
        dev = config.device
        cond = torch.zeros(n_samples, dtype=torch.long, device=dev)
        uncond = torch.ones(n_samples, dtype=torch.long, device=dev)
        T = config.effective_timesteps
        frames: list[torch.Tensor] = []
        state = {"turned": False}

        def predict_noise(x, t_batch, t, state):
            labels = torch.full((n_samples,), class_b if state["turned"] else class_a, dtype=torch.long, device=dev)
            return (1 + config.guide_weight) * unet(x, t_batch, labels, cond) - config.guide_weight * unet(x, t_batch, labels, uncond)

        def upright(x, state):
            return turn_back(x, turn) if state["turned"] else x

        def step_cb(x, t, step, state):
            if return_frames and step % max(1, T // 48) == 0:
                frames.append(((upright(x, state).clamp(-1, 1) + 1) / 2).cpu())
            if step > 0 and step % flip_every == 0:
                x = turn_back(x, turn) if state["turned"] else turn_view(x, turn)
                state["turned"] = not state["turned"]
            return x

        x = sample_loop(scheduler=self.scheduler, predict_noise=predict_noise, shape=(n_samples, 1, 28, 28), device=dev, timesteps=T, step_callback=step_cb, state=state)
        final = ((upright(x, state).clamp(-1, 1) + 1) / 2).cpu()
        return (final, frames) if return_frames else final

    @torch.no_grad()
    def dual_oscillation(
        self,
        class_a: int,
        class_b: int,
        config: CLIPGuidedDiffusionConfig,
        flip_every: int | None = None,
        return_frames: bool = False,
    ) -> torch.Tensor | tuple[torch.Tensor, list[torch.Tensor]]:
        """
        Rotation trick from the legacy reference:
          Every `flip_every` denoising steps:
            1. Rotate the latent 180° with torch.rot90(k=2, dims=(-2,-1))
            2. Toggle conditioning class between class_a and class_b

        This causes the generation trajectory to oscillate between two digit
        classes, producing blended or transitional images.

        Args:
            class_a, class_b: the two digit classes to oscillate between
            flip_every:       toggle interval in denoising steps (default: config.flip_every)
            return_frames:    if True, also return intermediate decoded frames

        Returns:
            final image tensor [1, 1, 28, 28] in [0, 1]
            (and list of frame tensors if return_frames=True)
        """
        assert self.unet is not None and self.scheduler is not None
        unet, scheduler = self.unet, self.scheduler
        unet.eval()
        if self.vae is not None:
            self.vae.eval()
        dev = config.device
        every = flip_every if flip_every is not None else config.flip_every

        if config.use_vae and self.vae is not None:
            shape = (1, *self.vae.latent_size)
        else:
            shape = (1, 1, 28, 28)

        x = torch.randn(shape, device=dev)
        current_class = class_a
        frames: list[torch.Tensor] = []

        uncond_mask = torch.ones(1, dtype=torch.long, device=dev)
        cond_mask = torch.zeros(1, dtype=torch.long, device=dev)

        T = config.effective_timesteps
        state = {"current_class": current_class}

        def predict_noise(x, t_batch, t, state):
            """CFG eps for whichever of class_a / class_b is current."""
            label = torch.tensor([state["current_class"]], dtype=torch.long, device=dev)
            eps_cond = unet(x, t_batch, label, cond_mask)
            eps_uncond = unet(x, t_batch, label, uncond_mask)
            return (1 + config.guide_weight) * eps_cond - config.guide_weight * eps_uncond

        def step_cb(x, t, step, state):
            """Every ``every`` steps rotate x by 180° and swap class; maybe grab a frame."""
            if every > 0 and step > 0 and step % every == 0:
                x = torch.rot90(x, k=2, dims=(-2, -1))
                state["current_class"] = class_b if state["current_class"] == class_a else class_a
            if return_frames and (step % max(1, T // 16) == 0):
                decoded = self.vae.decode(x) if (config.use_vae and self.vae) else x
                frames.append(((decoded.clamp(-1, 1) + 1) / 2).cpu())
            return x

        x = sample_loop(
            scheduler=scheduler,
            predict_noise=predict_noise,
            shape=shape,
            device=dev,
            timesteps=config.effective_timesteps,
            step_callback=step_cb,
            state=state,
        )

        if config.use_vae and self.vae is not None:
            x = self.vae.decode(x)
        final = (x.clamp(-1, 1) + 1) / 2

        if return_frames:
            return final.cpu(), frames
        return final.cpu()
