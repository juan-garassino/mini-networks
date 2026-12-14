"""Mini DiT on Game Boy screens: pixel diffusion where one patch is one tile.

Diffusion Transformer (Peebles & Xie, arXiv 2212.09748), DiT-S/8 sizes: the
noisy image is cut into 8x8 patches, each patch becomes a token, a plain
transformer denoises the tokens, and every block is conditioned on the noise
level and the class through adaLN-Zero (LayerNorm whose shift, scale and
residual gate come from the condition, initialised so each block starts as
the identity).

What the Game Boy changes:
  - an 8x8 patch is exactly one hardware tile, so the 360 tokens are the
    screen's 20x18 tiles: attention is between tiles, and the head paints each
    tile's 64 pixels at once. It still paints pixels, so it can invent tiles;
  - the class is the tileset (overworld, cavern, ...);
  - two more input channels carry known pixels and where they are (as in
    Stable Diffusion's inpainting model). Trained with random known regions,
    one network draws from nothing, repairs holes and extends a screen
    sideways, which is what growing a world needs.

The diffusion itself is the textbook one: epsilon prediction, cosine noise
schedule (Nichol & Dhariwal), DDIM sampling with classifier-free guidance.
"""
from __future__ import annotations

import math

import torch
import torch.nn as nn
import torch.nn.functional as F

PATCH = 8


def sincos_2d(dim: int, rows: int, cols: int) -> torch.Tensor:
    """Fixed 2-D sine-cosine position embedding [rows * cols, dim] (as in DiT)."""
    assert dim % 4 == 0
    quarter = dim // 4
    freq = 1.0 / (10000 ** (torch.arange(quarter, dtype=torch.float32) / quarter))
    r, c = torch.meshgrid(torch.arange(rows, dtype=torch.float32), torch.arange(cols, dtype=torch.float32),
                          indexing="ij")
    out = []
    for pos in (r.flatten(), c.flatten()):
        angles = pos[:, None] * freq[None]
        out += [angles.sin(), angles.cos()]
    return torch.cat(out, dim=1)


def timestep_embedding(t: torch.Tensor, dim: int = 256) -> torch.Tensor:
    half = dim // 2
    freq = torch.exp(-math.log(10000) * torch.arange(half, dtype=torch.float32, device=t.device) / half)
    angles = t.float()[:, None] * freq[None]
    return torch.cat([angles.cos(), angles.sin()], dim=1)


def modulate(x: torch.Tensor, shift: torch.Tensor, scale: torch.Tensor) -> torch.Tensor:
    return x * (1 + scale[:, None]) + shift[:, None]


class Attention(nn.Module):
    def __init__(self, dim: int, heads: int):
        super().__init__()
        self.heads = heads
        self.qkv = nn.Linear(dim, 3 * dim)
        self.proj = nn.Linear(dim, dim)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        B, N, D = x.shape
        q, k, v = self.qkv(x).view(B, N, 3, self.heads, D // self.heads).permute(2, 0, 3, 1, 4)
        out = F.scaled_dot_product_attention(q, k, v)
        return self.proj(out.transpose(1, 2).reshape(B, N, D))


class DiTBlock(nn.Module):
    """Attention + MLP, each behind an adaLN-Zero modulated LayerNorm and a gate."""

    def __init__(self, dim: int, heads: int, mlp_ratio: float):
        super().__init__()
        self.norm1 = nn.LayerNorm(dim, elementwise_affine=False, eps=1e-6)
        self.attn = Attention(dim, heads)
        self.norm2 = nn.LayerNorm(dim, elementwise_affine=False, eps=1e-6)
        hidden = int(dim * mlp_ratio)
        self.mlp = nn.Sequential(nn.Linear(dim, hidden), nn.GELU(approximate="tanh"), nn.Linear(hidden, dim))
        self.ada = nn.Sequential(nn.SiLU(), nn.Linear(dim, 6 * dim))

    def forward(self, x: torch.Tensor, c: torch.Tensor) -> torch.Tensor:
        shift1, scale1, gate1, shift2, scale2, gate2 = self.ada(c).chunk(6, dim=-1)
        x = x + gate1[:, None] * self.attn(modulate(self.norm1(x), shift1, scale1))
        return x + gate2[:, None] * self.mlp(modulate(self.norm2(x), shift2, scale2))


class DiT(nn.Module):
    def __init__(self, n_classes: int, d_model: int = 384, n_heads: int = 6, n_layers: int = 12,
                 mlp_ratio: float = 4.0, height: int = 144, width: int = 160):
        super().__init__()
        self.n_classes, self.height, self.width = n_classes, height, width
        self.rows, self.cols = height // PATCH, width // PATCH
        self.patch_embed = nn.Conv2d(3, d_model, PATCH, stride=PATCH)     # noisy, known, known-mask
        self.register_buffer("pos", sincos_2d(d_model, self.rows, self.cols)[None], persistent=False)
        self.t_mlp = nn.Sequential(nn.Linear(256, d_model), nn.SiLU(), nn.Linear(d_model, d_model))
        self.y_embed = nn.Embedding(n_classes + 1, d_model)              # the last id is "no tileset"
        self.blocks = nn.ModuleList(DiTBlock(d_model, n_heads, mlp_ratio) for _ in range(n_layers))
        self.final_norm = nn.LayerNorm(d_model, elementwise_affine=False, eps=1e-6)
        self.final_ada = nn.Sequential(nn.SiLU(), nn.Linear(d_model, 2 * d_model))
        self.head = nn.Linear(d_model, PATCH * PATCH)
        for block in self.blocks:                                         # adaLN-Zero: blocks start as identity
            nn.init.zeros_(block.ada[-1].weight)
            nn.init.zeros_(block.ada[-1].bias)
        for layer in (self.final_ada[-1], self.head):
            nn.init.zeros_(layer.weight)
            nn.init.zeros_(layer.bias)

    def forward(self, x_t: torch.Tensor, t: torch.Tensor, y: torch.Tensor, known: torch.Tensor,
                mask: torch.Tensor) -> torch.Tensor:
        """x_t, known, mask [B, 1, H, W] (mask 1 where known); t [B] noise level
        on a 0..1000 scale; y [B] tileset (n_classes = none). Returns epsilon."""
        h = self.patch_embed(torch.cat([x_t, known * mask, mask], dim=1)).flatten(2).transpose(1, 2) + self.pos
        c = self.t_mlp(timestep_embedding(t)) + self.y_embed(y)
        for block in self.blocks:
            h = block(h, c)
        shift, scale = self.final_ada(c).chunk(2, dim=-1)
        patches = self.head(modulate(self.final_norm(h), shift, scale))  # [B, tiles, 64]
        B = patches.shape[0]
        return (patches.view(B, self.rows, self.cols, PATCH, PATCH).permute(0, 1, 3, 2, 4)
                .reshape(B, 1, self.height, self.width))


class CosineDiffusion:
    """Gaussian diffusion with the cosine schedule over `steps` noise levels,
    shifted toward noise: every level's signal-to-noise ratio is divided by
    shift**2 (Hoogeboom et al. 2023, "simple diffusion"; SD3's timestep
    shift). The cosine schedule was made for small images. An 8x8 patch
    averages 64 pixels, so a tile keeps its identity under noise that buries
    single pixels, and without the shift almost no training happens at the
    noise levels where the layout is still undecided."""

    def __init__(self, steps: int, device: str | torch.device = "cpu", shift: float = 1.0):
        self.steps = steps
        s = 0.008
        x = torch.linspace(0, steps, steps + 1, dtype=torch.float64)
        f = torch.cos(((x / steps) + s) / (1 + s) * math.pi / 2) ** 2
        betas = (1 - f[1:] / f[:-1]).clamp(max=0.999)
        abar = torch.cumprod(1 - betas, dim=0)
        snr = abar / (1 - abar) / shift ** 2
        self.abar = (snr / (1 + snr)).float().to(device)                 # [steps], abar[t] after step t

    def level(self, t: torch.Tensor) -> torch.Tensor:
        """Noise level on DiT's 0..1000 scale, whatever the chain length."""
        return t.float() * (1000.0 / self.steps)

    def noise(self, x0: torch.Tensor, t: torch.Tensor, eps: torch.Tensor) -> torch.Tensor:
        a = self.abar[t].view(-1, 1, 1, 1)
        return a.sqrt() * x0 + (1 - a).sqrt() * eps


def masked_eps_loss(model: DiT, diffusion: CosineDiffusion, x0: torch.Tensor, y: torch.Tensor,
                    mask: torch.Tensor, t: torch.Tensor | None = None, eps: torch.Tensor | None = None
                    ) -> torch.Tensor:
    """Epsilon MSE over the pixels the model has to draw (mask 0), averaged
    per screen. x0, mask [B, 1, H, W]."""
    t = torch.randint(0, diffusion.steps, (x0.shape[0],), device=x0.device) if t is None else t
    eps = torch.randn_like(x0) if eps is None else eps
    pred = model(diffusion.noise(x0, t, eps), diffusion.level(t), y, x0, mask)
    todo = 1 - mask
    per = ((pred.float() - eps) ** 2 * todo).flatten(1).sum(1) / todo.flatten(1).sum(1).clamp(min=1)
    return per.mean()


@torch.no_grad()
def ddim_sample(model: DiT, diffusion: CosineDiffusion, y: torch.Tensor, known: torch.Tensor,
                mask: torch.Tensor, steps: int, guidance: float = 1.0, eta: float = 0.0) -> torch.Tensor:
    """Draw [B, 1, H, W] in [-1, 1]. Known pixels (mask 1) are given to the
    model and re-noised to the current level each step, as in training, and
    returned unchanged. guidance > 1 mixes in the tileset-free prediction."""
    B = y.shape[0]
    x = torch.randn_like(known)
    ts = torch.linspace(diffusion.steps - 1, 0, min(steps, diffusion.steps), device=known.device).round().long()
    none = torch.full_like(y, model.n_classes)
    x0 = x
    for i, t in enumerate(ts):
        tb = t.expand(B)
        x = torch.where(mask > 0, diffusion.noise(known, tb, torch.randn_like(known)), x)
        level = diffusion.level(tb)
        eps = model(x, level, y, known, mask).float()
        if guidance != 1.0:
            free = model(x, level, none, known, mask).float()
            eps = free + guidance * (eps - free)
        a = diffusion.abar[t]
        x0 = ((x - (1 - a).sqrt() * eps) / a.sqrt()).clamp(-1, 1)
        if i == len(ts) - 1:
            break
        a_next = diffusion.abar[ts[i + 1]]
        eps = (x - a.sqrt() * x0) / (1 - a).sqrt()
        sigma = eta * ((1 - a_next) / (1 - a) * (1 - a / a_next)).clamp(min=0).sqrt()
        x = a_next.sqrt() * x0 + (1 - a_next - sigma ** 2).clamp(min=0).sqrt() * eps + sigma * torch.randn_like(x)
    return torch.where(mask > 0, known, x0)


def to_signal(shades: torch.Tensor) -> torch.Tensor:
    """Game Boy shades 0 (white) .. 3 (black) -> [-1, 1] floats, white = 1."""
    return 1.0 - shades.float() * (2.0 / 3.0)


def to_shades(x: torch.Tensor) -> torch.Tensor:
    """[-1, 1] floats -> the nearest of the 4 shades, uint8."""
    return ((1.0 - x) * 1.5).round().clamp(0, 3).to(torch.uint8)
