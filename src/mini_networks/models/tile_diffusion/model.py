"""Tile diffusion: masked diffusion over a Game Boy screen's grid of tiles.

A Game Boy background is 20x18 tiles, each one of the at most 96 pictures
of the tileset in use. So a screen is 360 picture ids, and drawing one is
choosing ids, the same problem `text_diffusion` solves for characters.

Recipe (LLaDA, arXiv 2502.09992, as in `text_diffusion`): hide each tile
with probability t ~ U(t_min, 1), train a bidirectional transformer to name
the hidden tiles, loss = (1/t) * mean cross-entropy over the hidden tiles.
To draw, start from an all-hidden screen and reveal the most confident
tiles over K rounds. One idea, one loss.

What is different from `text_diffusion`, all of it about the grid:
  - the sequence is [tileset token] + the 360 tiles, row by row; the tileset
    token is never hidden;
  - positions are a row embedding (18) plus a column embedding (20), so
    "same column, next row" is something the model can see;
  - when drawing, every tile is limited to the pictures of the chosen
    tileset, so every output is a screen the hardware could show;
  - known tiles can be pinned: that is inpainting, and shifting a screen
    sideways and drawing only the new columns is scrolling.

Deliberately simplified: uniform-random hiding (no block-aware schedule),
no time embedding (the share of hidden tiles tells the model how far along
it is, as in LLaDA), sprites and text boxes left out (backgrounds only).
"""
from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F


class TileDiffusionModel(nn.Module):
    def __init__(self, n_pictures: int, n_tilesets: int, d_model: int = 256, n_heads: int = 8,
                 n_layers: int = 6, d_ff: int = 1024, dropout: float = 0.1, height: int = 18, width: int = 20):
        super().__init__()
        self.n_pictures, self.n_tilesets = n_pictures, n_tilesets
        self.height, self.width = height, width
        self.mask_id = n_pictures + n_tilesets
        self.token_embed = nn.Embedding(n_pictures + n_tilesets + 1, d_model)
        self.row_embed = nn.Embedding(height, d_model)
        self.col_embed = nn.Embedding(width, d_model)
        self.tileset_slot = nn.Parameter(torch.zeros(d_model))  # position of the tileset token
        layer = nn.TransformerEncoderLayer(d_model, n_heads, dim_feedforward=d_ff, dropout=dropout,
                                           batch_first=True, activation="gelu")
        self.blocks = nn.TransformerEncoder(layer, num_layers=n_layers)
        self.norm = nn.LayerNorm(d_model)
        self.head = nn.Linear(d_model, n_pictures)  # names a picture, never a tileset or MASK

    def sequence(self, screens: torch.Tensor, tileset: torch.Tensor) -> torch.Tensor:
        """screens [B, H, W] picture ids + tileset [B] -> tokens [B, 1 + H*W]."""
        return torch.cat([(self.n_pictures + tileset).unsqueeze(1), screens.flatten(1)], dim=1)

    def forward(self, tokens: torch.Tensor) -> torch.Tensor:
        """tokens [B, 1 + H*W] (may hold mask_id) -> logits [B, 1 + H*W, n_pictures]."""
        rows = torch.arange(self.height, device=tokens.device)
        cols = torch.arange(self.width, device=tokens.device)
        grid = (self.row_embed(rows)[:, None, :] + self.col_embed(cols)[None, :, :]).flatten(0, 1)
        pos = torch.cat([self.tileset_slot[None], grid])
        x = self.blocks(self.token_embed(tokens) + pos)
        return self.head(self.norm(x))

    def masked_loss(self, tokens: torch.Tensor, t_min: float = 0.05) -> tuple[torch.Tensor, torch.Tensor]:
        """The LLaDA bound on a batch of sequences: (loss, hidden [B, 1 + H*W])."""
        B, T = tokens.shape
        t = torch.rand(B, 1, device=tokens.device) * (1.0 - t_min) + t_min
        hidden = torch.rand(B, T, device=tokens.device) < t
        hidden[torch.arange(B), torch.randint(1, T, (B,), device=tokens.device)] = True
        hidden[:, 0] = False                                  # the tileset is always given
        logits = self(torch.where(hidden, torch.full_like(tokens, self.mask_id), tokens))
        ce = F.cross_entropy(logits[:, 1:].reshape(-1, self.n_pictures), tokens[:, 1:].reshape(-1),
                             reduction="none").view(B, T - 1)
        per_screen = (ce * hidden[:, 1:]).sum(1) / hidden[:, 1:].sum(1).clamp(min=1)
        return (per_screen / t.squeeze(1)).mean(), hidden

    @torch.no_grad()
    def generate(self, tileset: torch.Tensor, allowed: torch.Tensor, known: torch.Tensor | None = None,
                 steps: int = 32, temperature: float = 1.0, order_noise: float = 1.0) -> torch.Tensor:
        """Draw screens [B, H, W].

        tileset [B] ids; allowed [n_tilesets, n_pictures] bool; known [B, H, W]
        with -1 where the tile is to be drawn (None: draw everything). Each
        round samples every hidden tile from the tileset's pictures and keeps
        share whose confidence is highest after adding Gumbel noise scaled by
        order_noise, annealed to 0 by the last round. Without the noise the
        surest tile wins every round and the screen fills with copies of it.
        Known tiles never change."""
        self.eval()
        B, HW = tileset.shape[0], self.height * self.width
        screens = torch.full((B, HW), self.mask_id, dtype=torch.long, device=tileset.device)
        if known is not None:
            k = known.flatten(1).long()
            screens = torch.where(k >= 0, k, screens)
        x = torch.cat([(self.n_pictures + tileset).unsqueeze(1), screens], dim=1)
        legal = allowed[tileset].unsqueeze(1)                 # [B, 1, P]
        for step in range(steps):
            hidden = x[:, 1:] == self.mask_id
            if not hidden.any():
                break
            logits = self(x)[:, 1:] / max(temperature, 1e-6)
            probs = F.softmax(logits.masked_fill(~legal, float("-inf")), dim=-1)
            sampled = torch.multinomial(probs.view(-1, self.n_pictures), 1).view(B, HW)
            conf = probs.gather(-1, sampled.unsqueeze(-1)).squeeze(-1).clamp_min(1e-12).log()
            if order_noise > 0:
                gumbel = -torch.log(-torch.log(torch.rand_like(conf).clamp(1e-9, 1 - 1e-9)))
                conf = conf + order_noise * (1 - step / steps) * gumbel
            conf = conf.masked_fill(~hidden, float("-inf"))
            rounds_left = steps - step
            for b in range(B):
                n_hidden = int(hidden[b].sum())
                if n_hidden == 0:
                    continue
                take = n_hidden if rounds_left == 1 else max(1, n_hidden // rounds_left)
                top = torch.topk(conf[b], take).indices
                x[b, 1 + top] = sampled[b, top]
        return x[:, 1:].view(B, self.height, self.width)
