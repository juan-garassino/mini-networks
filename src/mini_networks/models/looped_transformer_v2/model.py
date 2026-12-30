"""Mini looped transformer v2: Inkling 2 Mini's loop, with H-Net's dynamic chunking.

Key ideas:
  * Prelude / loop / coda (Inkling 2 Mini, Thinking Machines, 2026-11): the first
    and last layers run once, translating between tokens and the inner
    representation; only the middle is reused, `n_loops` times.
  * Depth-wise attention (Inkling's attention residuals, after Kimi's AttnRes):
    each sublayer does not read one running sum; a learned query per sublayer
    attends over the stack of earlier block outputs (and the block's partial sum)
    at the same position and takes its own mix.
  * Cross-loop attention (Inkling's message): every pass after the first restarts
    from the prelude's output, and each loop layer reads the PREVIOUS pass through
    four learned queries (one each for its Q, K, V and feed-forward inputs). The
    message enters through a gate that starts shut, so at step 0 every pass is the
    first pass and looping is grown into, stably.
  * Dynamic chunking (H-Net, Hwang, Wang & Gu 2025, arXiv 2507.07955): a small
    encoder reads the raw units (bytes or characters), a router marks where a new
    chunk starts, the loop runs on the chunks only, and a decoder spreads the
    chunk outputs back over the units. The tokenizer is learned with the model.

Key equations:
  Depth read     x = sum_i a_i rms(s_i),  a = softmax_i(w . rms(s_i) / sqrt(d)),
                 s = [finished blocks..., current partial],  w starts at 0 (= mean)
  Message        m_j = DepthRead_j(states of the previous pass),  j in {q, k, v, ffn}
  Gate           h -> (1 - tanh(F z)) h + tanh(M z) m,   z = D [rms(h); rms(m)],  F = M = 0 at init
  Router         p_t = (1 - cos(W_q x_t, W_k x_{t-1})) / 2,  p_0 = 1,  chunk starts where p_t >= 1/2
  Dechunk        zbar_c = P_c z_c + (1 - P_c) zbar_{c-1};  unit t gets zbar of its chunk,
                 times STE(confidence) (forward value 1, gradient into the router)
  Ratio loss     N/(N-1) [(N-1) F G + (1-F)(1-G)],  F = share of chunk starts, G = mean p, N = 1/target
  Objective      CE(last pass) + w * mean CE(earlier passes) + alpha * ratio loss

Deliberately simplified vs Inkling: dense feed-forward (no MoE), plain causal
attention (no sliding window, GQA, relative-position bias, L2 clipping, sinks or
short convolutions), and the depth read uses Inkling's normed values (Kimi's
AttnRes in models/delta_attention averages the raw ones). With the message off,
the passes carry their state forward with v1's input injection instead of
restarting (a restarted pass with no message would repeat the first). Vs H-Net:
one chunking stage, transformer (not Mamba) encoder and decoder, the main network
as wide as the encoder.
"""
from __future__ import annotations

import math

import torch
import torch.nn as nn
import torch.nn.functional as F

from mini_networks.core.blocks.norm import RMSNorm


def rms(x: torch.Tensor, eps: float = 1e-6) -> torch.Tensor:
    """RMS norm without a gain (Inkling's UnweightedRMSNorm)."""
    return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + eps)


class DepthAttention(nn.Module):
    """Learned queries that read a stack of states at each position (Inkling's attention residual)."""

    def __init__(self, d_model: int, n_queries: int = 1):
        super().__init__()
        self.query = nn.Parameter(torch.zeros(n_queries, d_model))
        self.last_entropy: float | None = None

    def forward(self, states: torch.Tensor) -> torch.Tensor:
        """states [B, T, S, d] -> [B, T, n_queries, d]."""
        normed = rms(states)
        logits = torch.einsum("btsd,qd->btqs", normed, self.query) / math.sqrt(states.shape[-1])
        weights = F.softmax(logits, dim=-1)
        if not self.training and states.shape[2] > 1:
            entropy = -(weights * weights.clamp_min(1e-9).log()).sum(-1) / math.log(states.shape[2])
            self.last_entropy = entropy.mean().item()
        return torch.einsum("btqs,btsd->btqd", weights, normed)


class MessageGate(nn.Module):
    """(1 - forget) h + open * message, both gates read [rms h; rms message] through a narrow z."""

    def __init__(self, d_model: int, rank: int):
        super().__init__()
        self.down = nn.Linear(2 * d_model, rank, bias=False)
        self.forget = nn.Linear(rank, d_model, bias=False)
        self.open = nn.Linear(rank, d_model, bias=False)
        self.last_open: float | None = None

    def shut(self) -> None:
        """Zero both gates: nothing forgotten, nothing let in (the state at initialisation)."""
        nn.init.zeros_(self.forget.weight)
        nn.init.zeros_(self.open.weight)

    def forward(self, h: torch.Tensor, message: torch.Tensor) -> torch.Tensor:
        z = self.down(torch.cat([rms(h), rms(message)], dim=-1))
        forget, opened = torch.tanh(self.forget(z)), torch.tanh(self.open(z))
        if not self.training:
            self.last_open = opened.abs().mean().item()
        return (1 - forget) * h + opened * message


class Attention(nn.Module):
    """Causal multi-head attention whose queries, keys and values may read different inputs."""

    def __init__(self, d_model: int, n_heads: int, dropout: float):
        super().__init__()
        assert d_model % n_heads == 0
        self.n_heads = n_heads
        self.q = nn.Linear(d_model, d_model)
        self.k = nn.Linear(d_model, d_model)
        self.v = nn.Linear(d_model, d_model)
        self.out = nn.Linear(d_model, d_model)
        self.dropout = dropout

    def forward(self, q_in: torch.Tensor, k_in: torch.Tensor, v_in: torch.Tensor) -> torch.Tensor:
        B, T, C = q_in.shape
        heads = lambda x: x.view(B, T, self.n_heads, C // self.n_heads).transpose(1, 2)
        y = F.scaled_dot_product_attention(
            heads(self.q(q_in)), heads(self.k(k_in)), heads(self.v(v_in)),
            is_causal=True, dropout_p=self.dropout if self.training else 0.0,
        )
        return self.out(y.transpose(1, 2).reshape(B, T, C))


class LoopLayer(nn.Module):
    """Pre-norm attention + feed-forward, optionally with depth reads and message gates.

    Without depth attention `h` is the residual stream. With it, `h` is the current
    block's partial sum and `blocks` the finished block outputs; a boundary layer
    closes the block it was given and starts a new one.
    """

    def __init__(self, d_model: int, n_heads: int, d_ff: int, dropout: float,
                 depth_attn: bool = False, boundary: bool = False,
                 cross_loop: bool = False, gate_rank: int = 16):
        super().__init__()
        self.ln1, self.ln2 = RMSNorm(d_model), RMSNorm(d_model)
        self.attn = Attention(d_model, n_heads, dropout)
        self.ffn = nn.Sequential(nn.Linear(d_model, d_ff), nn.GELU(), nn.Linear(d_ff, d_model))
        self.drop = nn.Dropout(dropout)
        self.depth_attn, self.boundary = depth_attn, boundary
        if depth_attn:
            self.attn_input, self.mlp_input = DepthAttention(d_model), DepthAttention(d_model)
        self.gates = nn.ModuleDict({w: MessageGate(d_model, gate_rank) for w in "qkvf"}) if cross_loop else None

    @staticmethod
    def _read(mix: DepthAttention, blocks: list[torch.Tensor], partial: torch.Tensor) -> torch.Tensor:
        if not blocks:                      # nothing finished yet: the input is the embedding itself
            return partial
        return mix(torch.stack(blocks + [partial], dim=2))[:, :, 0]

    def forward(self, h: torch.Tensor, blocks: list[torch.Tensor],
                messages: tuple[torch.Tensor, ...] | None = None) -> tuple[torch.Tensor, list[torch.Tensor]]:
        x = self._read(self.attn_input, blocks, h) if self.depth_attn else h
        if messages is not None:
            assert self.gates is not None
            q_m, k_m, v_m, f_m = messages
            q_in, k_in, v_in = (self.ln1(self.gates[w](x, m)) for w, m in zip("qkv", (q_m, k_m, v_m)))
        else:
            q_in = k_in = v_in = self.ln1(x)
        a = self.drop(self.attn(q_in, k_in, v_in))
        if self.depth_attn and self.boundary:
            blocks, h = blocks + [h], a
        else:
            h = h + a
        x = self._read(self.mlp_input, blocks, h) if self.depth_attn else h
        if messages is not None:
            x = self.gates["f"](x, f_m)
        return h + self.drop(self.ffn(self.ln2(x))), blocks


class LoopCore(nn.Module):
    """Prelude (once) -> shared loop (n_loops passes) -> coda (once), on a sequence of vectors."""

    def __init__(self, d_model: int, n_heads: int, d_ff: int, dropout: float,
                 n_prelude: int, n_shared: int, n_coda: int, n_loops: int,
                 depth_attn: bool, layers_per_block: int, cross_loop: bool, gate_rank: int):
        super().__init__()
        self.n_loops, self.depth_attn, self.cross_loop = n_loops, depth_attn, cross_loop

        def make(i: int, in_loop: bool) -> LoopLayer:
            return LoopLayer(d_model, n_heads, d_ff, dropout, depth_attn=depth_attn,
                             boundary=depth_attn and i % layers_per_block == 0,
                             cross_loop=cross_loop and in_loop, gate_rank=gate_rank)

        self.prelude = nn.ModuleList([make(i, False) for i in range(n_prelude)])
        self.loop = nn.ModuleList([make(n_prelude + i, True) for i in range(n_shared)])
        self.coda = nn.ModuleList([make(n_prelude + n_shared + i, False) for i in range(n_coda)])
        if cross_loop:
            self.message = nn.ModuleList([DepthAttention(d_model, n_queries=4) for _ in range(n_shared)])
        else:
            self.inject = nn.Linear(2 * d_model, d_model)
        if depth_attn:
            self.final_input = DepthAttention(d_model)

    def _readout(self, h: torch.Tensor, blocks: list[torch.Tensor]) -> torch.Tensor:
        for layer in self.coda:
            h, blocks = layer(h, blocks)
        return self.final_input(torch.stack(blocks + [h], dim=2))[:, :, 0] if self.depth_attn else h

    def forward(self, x: torch.Tensor, loops: int | None = None) -> list[torch.Tensor]:
        """The output after each pass (each read out through the coda), first to last."""
        h, blocks = x, []
        for layer in self.prelude:
            h, blocks = layer(h, blocks)
        pre_h, pre_blocks = h, blocks
        outs: list[torch.Tensor] = []
        previous: torch.Tensor | None = None
        for _ in range(loops or self.n_loops):
            if self.cross_loop:
                h, blocks = pre_h, pre_blocks           # every pass restarts from the prelude
                left = []
                for j, layer in enumerate(self.loop):
                    messages = self.message[j](previous).unbind(2) if previous is not None else None
                    h, blocks = layer(h, blocks, messages)
                    left.append(h)
                if self.depth_attn:
                    # the blocks this pass finished, minus the prelude output its first layer closed
                    new = blocks[len(pre_blocks):]
                    left = (new[1:] if self.loop[0].boundary else new) + [h]
                previous = torch.stack(left, dim=2)
            else:
                h = self.inject(torch.cat([h, pre_h], dim=-1))
                for layer in self.loop:
                    h, blocks = layer(h, blocks)
            outs.append(self._readout(h, blocks))
        return outs


class ChunkRouter(nn.Module):
    """H-Net's routing module: a chunk starts where a unit looks unlike the one before it."""

    def __init__(self, d_model: int):
        super().__init__()
        self.q = nn.Linear(d_model, d_model, bias=False)
        self.k = nn.Linear(d_model, d_model, bias=False)

    def reset(self) -> None:
        """H-Net starts both projections at the identity."""
        nn.init.eye_(self.q.weight)
        nn.init.eye_(self.k.weight)

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """x [B, T, d] -> (p [B, T] boundary probability, b [B, T] bool chunk starts; b[:, 0] is True)."""
        cos = F.cosine_similarity(self.q(x[:, 1:]), self.k(x[:, :-1]), dim=-1)
        p = torch.cat([x.new_ones(x.shape[0], 1), ((1 - cos) / 2).clamp(0, 1)], dim=1)
        return p, p >= 0.5


def chunk(x: torch.Tensor, b: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    """Keep the units where b is True, in order, padded at the end: ([B, C, ...], order [B, C])."""
    C = int(b.sum(1).max().item())
    order = torch.sort((~b).to(torch.int8), dim=1, stable=True).indices[:, :C]
    picked = torch.gather(x, 1, order.view(*order.shape, *([1] * (x.dim() - 2))).expand(-1, -1, *x.shape[2:]))
    return picked, order


def dechunk(z: torch.Tensor, p_chunks: torch.Tensor, b: torch.Tensor, p: torch.Tensor) -> torch.Tensor:
    """Smooth chunk outputs with their boundary probabilities, then give each unit its chunk's."""
    smoothed, prev = [], torch.zeros_like(z[:, 0])
    for c in range(z.shape[1]):
        P = p_chunks[:, c, None]
        prev = P * z[:, c] + (1 - P) * prev
        smoothed.append(prev)
    zbar = torch.stack(smoothed, dim=1)
    which = (b.long().cumsum(1) - 1).clamp_min(0)                   # the chunk each unit belongs to
    up = torch.gather(zbar, 1, which.unsqueeze(-1).expand(-1, -1, z.shape[-1]))
    confidence = torch.where(b, p, 1 - p)
    return up * (confidence + (1 - confidence).detach()).unsqueeze(-1)   # value 1, gradient into p


def ratio_loss(p: torch.Tensor, b: torch.Tensor, target_ratio: float) -> torch.Tensor:
    """H-Net's ratio loss: smallest (1) when the share of chunk starts matches target_ratio."""
    N = 1.0 / target_ratio
    Fr, G = b.float().mean(), p.mean()
    return N / (N - 1) * ((N - 1) * Fr * G + (1 - Fr) * (1 - G))


class LoopedLMv2(nn.Module):
    """Token (or byte) LM: [H-Net encoder + router] -> LoopCore -> [dechunk + decoder] -> logits."""

    def __init__(
        self,
        vocab_size: int,
        d_model: int = 128,
        n_heads: int = 4,
        n_layers: int = 2,
        d_ff: int = 256,
        seq_len: int = 128,
        dropout: float = 0.1,
        n_loops: int = 3,
        loop_loss_weight: float = 0.5,
        n_prelude: int = 1,
        n_coda: int = 1,
        depth_attn: bool = True,
        layers_per_block: int = 1,
        cross_loop: bool = True,
        gate_rank: int = 16,
        hnet: bool = False,
        hnet_encoder_layers: int = 1,
        hnet_decoder_layers: int = 1,
        hnet_target_ratio: float = 0.25,
        hnet_ratio_weight: float = 0.03,
    ):
        super().__init__()
        self.seq_len, self.n_loops, self.loop_loss_weight = seq_len, n_loops, loop_loss_weight
        self.hnet, self.hnet_target_ratio, self.hnet_ratio_weight = hnet, hnet_target_ratio, hnet_ratio_weight
        self.inference_loops: int | None = None
        self.last_parts: dict[str, float] = {}
        self.last_chunk_ratio: float | None = None
        self.token_embed = nn.Embedding(vocab_size, d_model)
        self.pos_embed = nn.Embedding(seq_len, d_model)
        self.core = LoopCore(d_model, n_heads, d_ff, dropout, n_prelude, n_layers, n_coda, n_loops,
                             depth_attn, layers_per_block, cross_loop, gate_rank)
        if hnet:
            plain = lambda: LoopLayer(d_model, n_heads, d_ff, dropout)
            self.encoder = nn.ModuleList([plain() for _ in range(hnet_encoder_layers)])
            self.router = ChunkRouter(d_model)
            self.residual = nn.Linear(d_model, d_model)
            self.decoder = nn.ModuleList([plain() for _ in range(hnet_decoder_layers)])
        self.norm = RMSNorm(d_model)
        self.lm_head = nn.Linear(d_model, vocab_size, bias=False)
        self.apply(self._init_weights)
        for module in self.modules():               # after the blanket init, which would undo these
            if isinstance(module, MessageGate):
                module.shut()
            elif isinstance(module, ChunkRouter):
                module.reset()

    @staticmethod
    def _init_weights(module: nn.Module) -> None:
        if isinstance(module, (nn.Linear, nn.Embedding)):
            nn.init.normal_(module.weight, mean=0.0, std=0.02)
            if isinstance(module, nn.Linear) and module.bias is not None:
                nn.init.zeros_(module.bias)

    def _passes_hidden(self, tokens: torch.Tensor, loops: int | None) -> tuple[list[torch.Tensor], torch.Tensor]:
        positions = torch.arange(tokens.shape[1], device=tokens.device)
        x = self.token_embed(tokens) + self.pos_embed(positions)
        aux = x.new_tensor(0.0)
        if not self.hnet:
            return self.core(x, loops), aux
        for layer in self.encoder:
            x, _ = layer(x, [])
        p, b = self.router(x)
        self.last_chunk_ratio = b.float().mean().item()
        if self.training and self.hnet_ratio_weight > 0:
            aux = self.hnet_ratio_weight * ratio_loss(p, b, self.hnet_target_ratio)
        chunks, order = chunk(x, b)
        p_chunks = torch.gather(p, 1, order)
        outs = []
        for z in self.core(chunks, loops):
            h = self.residual(x) + dechunk(z, p_chunks, b, p)
            for layer in self.decoder:
                h, _ = layer(h, [])
            outs.append(h)
        return outs, aux

    def passes(self, tokens: torch.Tensor, loops: int | None = None) -> list[torch.Tensor]:
        """Logits after each pass, first to last."""
        hidden, _ = self._passes_hidden(tokens, loops)
        return [self.lm_head(self.norm(h)) for h in hidden]

    def forward(self, tokens: torch.Tensor, loops: int | None = None) -> tuple[torch.Tensor, torch.Tensor]:
        """Returns (last pass's logits [B, T, V], aux loss: earlier passes' CE + the chunk ratio loss)."""
        hidden, ratio = self._passes_hidden(tokens, loops)
        passes = [self.lm_head(self.norm(h)) for h in hidden]
        stage = ratio.new_tensor(0.0)
        if self.training and self.loop_loss_weight > 0 and len(passes) > 1 and tokens.shape[1] > 1:
            earlier = [F.cross_entropy(lg[:, :-1].reshape(-1, lg.shape[-1]), tokens[:, 1:].reshape(-1)) for lg in passes[:-1]]
            stage = self.loop_loss_weight * torch.stack(earlier).mean()
        self.last_parts = {"stage_loss": stage.item(), "ratio_loss": ratio.item()}
        return passes[-1], stage + ratio

    def diagnostics(self) -> dict[str, float]:
        """What the last eval-mode forward did: how open the message gates are, how spread the depth reads, how often a chunk starts."""
        out: dict[str, float] = {}
        opens = [m.last_open for m in self.core.modules() if isinstance(m, MessageGate) and m.last_open is not None]
        if opens:
            out["gate_open"] = sum(opens) / len(opens)
        message = set(map(id, self.core.message.modules())) if hasattr(self.core, "message") else set()
        for key, mine in (("depth_entropy", False), ("message_entropy", True)):
            ents = [m.last_entropy for m in self.core.modules()
                    if isinstance(m, DepthAttention) and (id(m) in message) == mine and m.last_entropy is not None]
            if ents:
                out[key] = sum(ents) / len(ents)
        if self.hnet and self.last_chunk_ratio is not None:
            out["chunk_ratio"] = self.last_chunk_ratio
        return out

    @torch.no_grad()
    def generate(self, prompt: torch.Tensor, max_new_tokens: int = 64, temperature: float = 1.0) -> torch.Tensor:
        self.eval()
        x = prompt
        for _ in range(max_new_tokens):
            logits, _ = self(x[:, -self.seq_len:], loops=self.inference_loops)
            probs = F.softmax(logits[:, -1, :] / temperature, dim=-1)
            x = torch.cat([x, torch.multinomial(probs, num_samples=1)], dim=1)
        return x
