# Chapter 06 — Sequence Models: Recurrence, Attention, State Spaces

## Theory recap

Three philosophies for modeling token sequences:

1. **Recurrence** (RNN/LSTM/GRU): process one token at a time, compressing all history
   into a fixed-size hidden state. O(1) memory per step at inference, but training is
   sequential and long-range information must survive the bottleneck.
2. **Attention** (Transformer): process all positions in parallel; every token can look
   directly at every earlier token. Training parallelizes beautifully, but attention is
   O(T²) and generation re-processes the context window each step.
3. **State spaces** (Mamba): like an RNN, keep a running state with a learned decay —
   but make the recurrence linear so it can (in principle) be computed as a parallel
   scan. Linear in T, no attention, no quadratic blow-up.

All three model the same objective here: next-token prediction with cross-entropy on
character (or BPE) text.

## In this repo

All three families expose the **same interface** so trainers are drop-in compatible:
`logits, aux = model(tokens)` and `model.generate(prompt, max_new_tokens, temperature)`.

### RNN / LSTM / GRU — `src/mini_networks/models/rnn/` (registry: `rnn`)

- `RNNLanguageModel` (`models/rnn/model.py`): `token_embed → nn.RNN|LSTM|GRU → lm_head`.
  The cell is selected by `RNNConfig.cell_type` (`"rnn" | "lstm" | "gru"`, default
  `"lstm"`) via a `_CELL_MAP` lookup — three architectures, one class.
- `forward()` returns `(logits [B, T, V], aux_loss=0.0)` to match the others.
- `generate()` **carries the hidden state between steps**: it warms the state up on the
  prompt once, then feeds back one token at a time, advancing the state — each new token
  costs a single cell step instead of reprocessing the whole context. This is the RNN's
  structural advantage at inference time.

### TransformerLM — `src/mini_networks/models/transformer/` (registry: `transformer`)

- `TransformerLM` (`models/transformer/model.py`): decoder-only, learned token + position
  embeddings, N `TransformerBlock`s (causal `nn.MultiheadAttention` + FFN), LayerNorm,
  LM head. **`forward()` returns `(logits, aux_loss)`** — the trainer adds `aux` to the
  cross-entropy loss (`models/transformer/trainer.py`).
- **Tokenizers** (`models/transformer/tokenizer.py`): character-level `CharTokenizer` or
  byte-level `BPETokenizer` (ids 0–255 are raw bytes; merged tokens start at 256),
  selected by `TransformerConfig.tokenizer_type` (`"char" | "bpe"`). The trainer saves
  `tokenizer.json` with the checkpoint and `load_checkpoint()` auto-detects which kind
  it is, inferring `vocab_size` from the embedding matrix in the state dict.
  - **BPE merges stay inside words.** The text is cut into pieces (a word with the
    space before it, a run of digits, or any other single character) and a merge never
    joins two pieces, so tokens look like ` de`, ` que`, `ción`. Training counts pairs
    over the distinct pieces and their frequencies, so it takes seconds, not hours.
  - **A small corpus wants a small vocabulary.** On 2.1M characters of Spanish, 1,024
    tokens leaves the typical token a few hundred uses; at 4,096 three quarters of the
    vocabulary is used under 100 times. 1,024 gives 2.6 characters per token, so the same
    128-position window reads 2.6 times more text.
  - **`eval_bpc`** (bits per character) is reported beside `eval_loss` by the
    transformer-family trainers. `eval_loss` is nats per *token* and cannot be compared
    across tokenizers; `eval_bpc = eval_loss / (ln 2 × characters per token)` can.
- **Pluggable FFN** via `TransformerConfig.block_type` (`"standard" | "moe" | "mamba"`),
  built by `_make_ffn()` — every FFN returns `(output, aux_loss)`:
  - **StandardFFN**: Linear → GELU → Linear → Dropout; aux = 0.
  - **MoEFFN**: a Gumbel-softmax `_TopKRouter` picks the top-k of N experts per token;
    an always-on shared path (scaled by a learnable `shared_scale`) is added to the
    routed expert sum. The aux loss is a **balance loss** — KL(mean routing probs ‖
    uniform) minus an entropy bonus — which punishes the router for dumping every token
    on one expert. Knobs: `moe_num_experts`, `moe_top_k`, `moe_balance_loss_weight`,
    `moe_entropy_bonus`, `moe_router_temp`, `moe_add_gumbel`, `moe_shared_scale`.
  - **MambaFFN**: depthwise `Conv1d` for local mixing plus a **gated exponential decay
    scan** `s_t = a·s_{t-1} + b·u_t` with learned per-channel `a` (squashed to (0,1) via
    `exp(-softplus(a))`) and `b`, sigmoid-gated output, internal residual. Knobs:
    `mamba_d_state`, `mamba_d_conv`.

### NanoMamba — `src/mini_networks/models/mamba/` (registry: `mamba`)

- `NanoMamba` (`models/mamba/model.py`): a language model built **entirely** from
  `MambaBlock`s — **no attention anywhere**. Each block: LayerNorm → project to 2×d_model
  → causal depthwise conv → split into (signal, gate) → SiLU/sigmoid → the same gated
  exponential-decay SSM scan → gate, project, dropout, residual. The block plays the
  role attention plays in a Transformer: mixing information across positions.
- Same `(logits, aux_loss=0.0)` contract; `generate()` re-processes the trailing
  `seq_len` window each step, like `TransformerLM.generate()` (the educational fast-path
  of carrying state lives in the RNN chapter above).

### Mini looped transformer — `src/mini_networks/models/looped_transformer/` (registry: `looped_transformer`)

One weight-tied block run for several passes, re-injecting the input each time
(after Ouro/LoopLM, arXiv 2510.25741): half the blocks of `transformer`, twice its
effective depth. A loss on every pass makes an early pass a real answer, and
`eval_loss_loop_k` shows what each extra pass through the same weights adds. No
learned exit gate and no prelude or coda stacks.

### Mini looped transformer v2 — `src/mini_networks/models/looped_transformer_v2/` (registry: `looped_transformer_v2`)

v1 rebuilt the way Inkling 2 Mini loops (Thinking Machines, 2026-11; public code
`transformers/models/inkling2_loop`), plus H-Net's learned chunking (arXiv 2507.07955).
Each idea has its own switch, so a run with one turned off shows what it adds.

- **Prelude / loop / coda**: 1 layer runs once, 2 shared layers run 3 times, 1 layer
  runs once. That is 8 layer calls, like v1. Inkling found looping the middle beat
  looping the end on 27 of 28 evaluations.
- **Depth-wise attention** (`depth_attn`, Inkling's attention residuals): a learned
  query per sublayer reads a softmax mix of the earlier blocks' outputs at the same
  position, instead of one running sum. The query starts at zero, which is the plain
  mean. Kimi's AttnRes in `delta_attention` is the same idea with raw values; this
  model uses Inkling's normed ones.
- **Cross-loop attention** (`cross_loop`, Inkling's message): every pass after the
  first restarts from the prelude's output. Each loop layer reads the previous pass
  through four learned queries (Q, K, V, feed-forward), and each reading enters
  through a gate `(1 - tanh(F z)) h + tanh(M z) m` with F = M = 0. At step 0 every
  pass equals the first, and looping is grown into. With the switch off, passes carry
  forward with v1's input injection.
- **H-Net chunking** (`hnet`, off by default; pair it with `tokenizer_type=byte`): a
  1-layer encoder reads bytes. A router starts a chunk where a byte looks unlike the one
  before it, measured by the cosine of two projections. The loop runs on the chunks.
  The chunk outputs are smoothed by their boundary probability, spread back over their
  bytes, and decoded. A ratio loss keeps about 1 chunk start in 4. Compare it with char
  runs by `eval_bpc` only.

`evaluate` reports `eval_loss_loop_k` for every pass (and for `eval_extra_loops` past
training), `gate_open`, `depth_entropy` (1 = uniform mean) and, with H-Net,
`chunk_ratio`. The arms against `transformer` and v1 on one budget:
`scripts/loop_v2_arms.py`.

First run (RunPod RTX 4090, 2026-12-30, `scripts/loop_v2_arms.py --steps 1000
--epochs 10`: Cortázar, batch 128, AdamW 1e-3, 200 held-out batches, seed 42,
one run per arm). Bits per character compare every row. The byte arm's loss is
per byte, so read its bpc only.

| arm | params | bpc | loss after pass 1 / 2 / 3 | seconds | what it shows |
|---|---|---|---|---|---|
| transformer | 580k | 1.849 | – | 124 | the yardstick |
| v1 (2 shared x 4) | 348k | 1.871 | 1.49 / 1.34 / 1.30 (pass 4 1.297) | 216 | |
| v2, both off | 612k | 1.786 | 1.264 / 1.239 / 1.238 | 300 | prelude + coda alone beat transformer at the same size |
| v2, depth only | 613k | 1.799 | 1.264 / 1.249 / 1.247 | 622 | depth reads stay near the mean (entropy 0.93) and add nothing |
| v2, cross-loop only | 645k | **1.757** | 1.280 / 1.227 / 1.218 | 508 | best: the gate opens to 0.51, each pass helps |
| v2, both on | 646k | 1.765 | 1.287 / 1.230 / 1.223 | 709 | Inkling's recipe; within noise of cross-loop only |
| v2 + H-Net (bytes) | 992k | 1.797 | – | 1272 | chunks of ~2.8 bytes (ratio 0.36 vs target 0.25); no vocabulary, behind char v2 |

At this size, the message between passes is what pays. The depth reads alone
do not, and add little next to the message. One seed per arm, so gaps under about
0.01 bpc are not a result. Runs are kept in `runs/loop-v2/` (gitignored).

### Mini delta attention — `src/mini_networks/models/delta_attention/` (registry: `delta_attention`)

A miniature of a frontier architecture (after the Kimi K3 technical report, arXiv 2607.24653) on the same
char-level corpus, so its `eval_loss` lands in the same column as `transformer`
/ `moe` / `mamba`. Four ideas, each ablatable from `DeltaAttentionConfig`:

- **delta (delta attention)**: linear-time delta-rule recurrence
  `S_t = (I − β k kᵀ) Diag(α) S_{t−1} + β k vᵀ` with a **bounded** per-channel
  decay `α = exp(g_min · σ(e^A z))` — the paper's fix for the overflow that unbounded
  decays cause in chunked kernels. Hybridized **3 delta : 1 gated full attention**
  per block, plus a final always-global layer. Fully **NoPE**: no positional
  embeddings anywhere; the delta short-convs + decay carry position.
- **Block Attention Residuals**: instead of one accumulated residual stream,
  each layer softmax-attends (per-layer learnable pseudo-query) over
  [embedding, previous block sums, running partial sum] — attention over
  *depth*, mirroring what attention did for *time*.
- **Stable LatentMoE**: routed experts live in a small latent space
  (`W_down → experts → RMSNorm → W_up`), 2 full-width shared experts, and
  **SiTU-GLU** — SwiGLU with both factors softcapped (`β₁=4`, `β₂=25`), so
  coincident large activations can't blow up. Aux-loss-free balancing: a
  non-learned per-expert bias nudged by a sign rule (the paper's Quantile Balancing
  is the distributed-scale version of this idea). First layer's FFN is dense
  (paper Table 1: 1 dense layer). One **MTP** layer predicts token t+2 through
  the aux-loss channel.

### Mini compressed attention — `src/mini_networks/models/compressed_attention/` (registry: `compressed_attention`)

The contrasting answer (after the DeepSeek V4 technical report, arXiv 2606.19348):
where delta attention makes attention *linear*, this keeps attention but **compresses the KV cache along the sequence**:

- **CSA (Compressed Sparse Attention)**: pool every `m=4` tokens into one KV
  entry (softmax-weighted with learned position biases), score entries with a
  ReLU **lightning indexer**, keep top-k, then shared-KV MQA where each entry
  is both key and value. **HCA (Heavily Compressed Attention)**: same pooling
  at `m'=16`, dense attention, no indexer. Interleaved 3 CSA : 1 HCA. Both add
  a **sliding-window branch** (raw KV for the last `n_win` tokens — also covers
  the query's own block, preserving causality) and a learnable **attention
  sink** per head. No absolute positions: **partial RoPE** on the last dims of
  queries/entries, inverse RoPE on outputs so only relative position survives.
- **mHC (Manifold-Constrained Hyper-Connections)**: the residual stream is
  widened to `n_hc×d` and mixed per **sublayer** by dynamic A/B/C maps where B
  is projected **doubly stochastic** via Sinkhorn — non-expansive mixing, so
  deep stacks stay stable (`X_{l+1} = B X_l + C F(A X_l)`).
- **fine-grained MoE**: fine-grained routed + shared experts, `sqrt(softplus)`
  affinity, aux-loss-free bias balancing plus a slight sequence-wise balance
  loss; the **first block's FFN is hash-routed** by token id. One **MTP** layer
  predicts t+2, like the paper.

The pair is the curriculum payload: two frontier labs, three shared problems
(attention cost, residual bottleneck, sparse FFN), two different answers each.

### Mini LoopFormer — `src/mini_networks/models/loopformer/` (registry: `loopformer`)

Every model above stacks *different* layers. LoopFormer (ICLR 2026, arXiv
2602.11451) applies the **same** `k=2` blocks `L=8` times: 16 block calls of
compute for the parameters of a 2-layer model. Plain looped models only work at
the depth they were trained at; LoopFormer makes depth **elastic**:

- **A pass knows where it is.** The loop is a trajectory through time
  `t ∈ [0, 1]`. Each pass gets `t` (how far along) and `Δt` (how big a step it
  takes), embedded and turned into a gate and a scale on both sublayers:
  `x += gate · f(rms(x) · (1 + scale))`.
- **Short trajectories must land where the full one lands.** Every step runs
  the full trajectory (8 steps of 1/8) and one random shorter one (say
  `[3/8, 1/8, 4/8]`) on the same batch:
  `CE(full) + 0.1·CE(short) + 0.1·MSE(h_short, stopgrad(h_full))`.
  That is the whole objective, and it is why the model still works when you ask
  for 2 or 4 passes at inference (`{"loops": M}` in `infer`).
- **What to look at.** Training logs `ce_full`, `ce_short` and `consistency`
  per epoch; evaluation reports `eval_loss` at full depth plus `eval_loss_m1`,
  `_m2`, `_m4`, `_m8`, the loss at each budget. The paper's own honest result:
  the loop beats a same-parameter stack only from about 4 passes, and never the
  same-compute stack. Compare against `transformer` at `n_layers=2` and `16`.

The consistency term is a latent-prediction objective (predict a target
representation, stop-gradient on the target), which is as close to a JEPA as
this language lineage gets; the standalone JEPA lives with the self-supervised
vision models.

### Text Diffusion (LLaDA-mini) — `src/mini_networks/models/text_diffusion/` (registry: `text_diffusion`)

The anti-autoregressive counterpoint (LLaDA, arXiv 2502.09992): the SAME nano
transformer shape as `transformer`, with the causal mask **removed**. Training
masks each token with probability `t ~ U(0.05, 1)` and predicts the masked
positions (CE weighted 1/t — a likelihood bound); generation starts from
all-MASK and iteratively unmasks the highest-confidence positions over K
tier-capped rounds (`effective_timesteps`, like image diffusion), refining the
whole sequence in parallel instead of committing left-to-right. One architecture,
two generation orders — and its `eval_loss` (masked CE at t=0.5) is deliberately
its own band, not comparable to AR cross-entropy.

## Comparing the three

| | RNN/LSTM/GRU | TransformerLM | NanoMamba |
|---|---|---|---|
| Position mixing | recurrent hidden state | causal self-attention | depthwise conv + decay scan |
| Train-time parallelism | none (sequential) | full (all positions) | conv parallel, scan sequential here |
| Cost per generated token | O(1) (state carry) | O(T) re-process window | O(T) re-process window |
| Long-range memory | squeezed through state | direct lookup | exponential decay |

The quality gate (`core/evalspec.py`) holds all three to a cross-entropy `eval_loss`
threshold on char-level text: transformer ≤ 2.6 (M) / 2.0 (L); rnn and mamba ≤ 2.8 (M)
/ 2.2 (L) — attention earns its keep with a tighter bar.

Optional **layers around the loop**: `n_prelude` and `n_coda` add ordinary
layers with their own weights that run once, before and after the loop (the
prelude reads the tokens in, the coda writes the answer out, only the middle is
reused). Both default to 0, which is the paper's model.

### Mini Engram — `src/mini_networks/models/engram/` (registry: `engram`)

Attention has to *compute* that "th" is usually followed by "e". Engram
(arXiv 2601.07372; it ships inside DeepSeek V4.1-Flash) just **looks it up**:
the `transformer` above, plus one thing.

- **Hashed n-gram tables.** At each position, the 2-gram and the 3-gram that
  *end* there are hashed (4 hash functions each, multiply-XOR, prime-sized
  tables) into small embedding tables. The eight retrieved vectors are
  concatenated into one memory vector `e`. Token ids are first folded to
  canonical ids (lowercase, any whitespace = space), so "The" and "the" read
  the same slots. An n-gram never contains a future token.
- **A gate the context controls.** Hash tables collide, so a slot holds a
  blend of every n-gram that landed in it. The lookup knows nothing about the
  sentence; the hidden state does. So the write is gated by their agreement:
  `s = <rms(W_K e), rms(h)>/sqrt(d)`, `s <- sign(s)*sqrt(|s|)`,
  `h <- h + sigmoid(s) * W_V e`, applied before attention in the first two
  blocks.
- **One loss.** Plain next-token cross-entropy, nothing added.

`evaluate` reports the evidence: `eval_loss`, `eval_loss_no_memory` (the same
weights with the memory unplugged — how much the model leans on it) and
`gate_mean` (how open the gate is on average).

Simplified on purpose: character vocabulary, where a 2-gram is a weak key, so
the tables are kept small (from 509 and 1021 slots) to make collisions real;
no short convolution after the gate (production dropped it); one AdamW for
everything (the paper trains the tables at 5x learning rate without weight
decay). Our choice, not the paper's: the two insertion points share the
tables and each has its own `W_K`, `W_V`.

### Rayuela — `src/mini_networks/models/rayuela/` (registry: `rayuela`)

The one network. Named after Cortázar's novel, which can be read at several
lengths and whose reading order ends in a loop. It introduces **no new
mechanism**: it is `loopformer`, `engram` and `compressed_attention`'s routed experts in
ONE shared block, trained with LoopFormer's objective and nothing else. One
pass, with `c = emb(t) + emb(dt)`:

```
memory   x += g_e(c) * sigmoid(s) * W_V e
attend   x += g_a(c) * Attention(rms(x) * (1 + a_a(c)))
experts  x += g_m(c) * Experts(rms(x) * (1 + a_m(c)))
```

What only the combination can show:

- The memory vector depends on the tokens alone, so it is looked up once, but
  the **gate is recomputed on every pass** against the current hidden state:
  the same memory, re-read with a better-informed question each time.
- One expert pool serves every pass, so a token can go to different experts
  as it is refined. `route_switch_rate` is the share of tokens whose
  first-choice expert changes between adjacent passes.

Two switches, `use_memory` and `use_experts`; with both off it builds exactly
`loopformer` (same modules, same initialization, same logits — a test asserts
it), so the four on/off combinations are a clean ablation. `evaluate` reports
LoopFormer's `eval_loss_m<M>` curve plus `eval_loss_no_memory`, `gate_mean`
and `route_switch_rate`. Experts are balanced by the bias rule only, so no
loss term is added.

`eval_loss` is measured on the **last 10% of the text, which no model trains
on** (since 2026-12-14; before that the text datasets ignored `split` and every
LM was scored on its own training windows).

## Memory and loops, head to head on Cortázar

Two machines built a memory and a loop independently: an Engram each, and two
looped transformers from different papers. They were raced on the same data
(Cortázar's eight books, character level, the last 10% held out), the same budget
(4,000 batches of 128 random windows of 128 characters, one AdamW at 1e-3) and
the same Apple GPU, twice (seeds 42 and 7). Held-out loss, nats per character:

| | seed 42 | seed 7 | mean | memory off | params |
|---|---|---|---|---|---|
| transformer (4 layers) | 1.386 | 1.393 | 1.390 | | 580k |
| engram, kept | 1.342 | 1.336 | 1.339 | 2.63 | 745k |
| engram, the other build | 1.349 | 1.339 | 1.344 | 2.65 | 761k |

| | 1 pass | 2 passes | 4 passes | 8 passes (mean) | params | minutes |
|---|---|---|---|---|---|---|
| loopformer (2 shared blocks) | 1.76 | 1.57 | 1.41 | 1.364 (1.349 / 1.380) | 512k | 11–14 |
| looped_transformer (2 shared blocks) | 1.75 | 1.53 | 1.40 | 1.382 (1.382 / 1.382) | 381k | 7–9 |

- Both Engrams beat the plain transformer by about 0.05 and lean hard on the
  lookup: with it unplugged the loss almost doubles. The gap between them is
  smaller than the gap between seeds, so the one `rayuela` is built on stays.
- The loops tie at full depth: loopformer's lead is smaller than its own swing
  between seeds. Stopped early, the looped transformer, which scores every pass
  in training, is as good or better, with fewer weights and in less time.
  loopformer's case is that one model serves every budget it was asked for. Both
  stay: they teach different ideas.
- Two shared blocks run 8 times match a 4-layer transformer with fewer weights.

## Try it

```bash
uv run python main.py train --model transformer --fast_demo
uv run python main.py train --model rnn --fast_demo
uv run python main.py train --model mamba --fast_demo
uv run python main.py train --model delta_attention --fast_demo
uv run python main.py train --model engram --fast_demo
uv run python main.py train --model looped_transformer --fast_demo
uv run python main.py train --model compressed_attention --fast_demo
uv run python main.py train --model loopformer --fast_demo
uv run python main.py train --model rayuela --fast_demo
uv run python main.py train --model text_diffusion --fast_demo
```

## Latest results

<!-- results:start items=rnn,transformer,mamba,engram,looped_transformer,loopformer,rayuela,delta_attention,compressed_attention,text_diffusion -->

_Latest sweep: tier S on cpu_

| Item | Status | Metric | Value | Threshold |
|---|---|---|---|---|
| rnn | pass | eval_loss | 3.8465 | n/a |
| transformer | pass | eval_loss | 3.2333 | n/a |
| mamba | pass | eval_loss | 3.9955 | n/a |

<!-- results:end -->
