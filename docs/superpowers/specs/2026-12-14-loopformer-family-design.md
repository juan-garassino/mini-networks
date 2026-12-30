# LoopFormer family, the one network (`rayuela`), and a Spanish corpus — design

Date: 2026-12-14
Status: approved (brainstormed in-session; four sourced research reports)

## Context

The owner wants a looped transformer in the mini_networks zoo, wants to watch it
train soon, and then wants to grow it: MoE, DeepSeek's n-gram memory, a JEPA, a
Spanish literature corpus (Cortázar, García Márquez) with several tokenizers,
pretrain then fine-tune with special tokens, and finally a nanoGPT-style
standalone that is both a language model and an application.

Decisions the owner made in this session:

- Separate **faithful** minis first, then **one coherent network** ("not a
  frankenstein").
- **One idea, one loss** per model; no stacked auxiliary tricks.
- Python side only (no playground entries this round), branched off `main`.
- Spanish track: all three kinds of special tokens, every tokenizer direction,
  every language model in the zoo, and "something new, something curious".
- Pretraining: something more interesting than plain public-domain Spanish if
  there is one, otherwise that.

Research (four sourced reports, read in this session) fixed the references:
LoopFormer arXiv 2602.11451 (ICLR 2026, official nanoGPT fork), Engram
2601.07372 (in production in DeepSeek V4.1-Flash 2609.19969), LeJEPA 2511.08544,
looped-MoE evidence from SMELT 2609.01343 / LoopMoE 2606.04438 / Inkling 2 Mini.

## My calls (correct any of these at approval)

1. **Order:** LoopFormer ships first and alone, so it can be trained and watched
   before anything else exists.
2. **The one network is called `rayuela`** (Cortázar's novel you can read at
   several lengths and whose reading order ends in a loop). It is the LoopFormer
   block with two additions and the same single objective: each pass first
   re-reads the n-gram memory with its current state, and the feed-forward is a
   routed-experts layer. With both switched off it is exactly `loopformer`.
3. **JEPA is a standalone vision mini (`lejepa`), not a term in the language
   model.** Three independent results say a JEPA term does not help a small
   LM (audit 2605.15394, "JEPA Paradox in Language" 2607.23531, a community
   test), and it would break "one loss". LoopFormer's own consistency term is
   already the latent-prediction part of the story; the docs say so.
4. **No new MoE code:** `rayuela` reuses `FineGrainedMoEFFN` from
   `models/deepseek/model.py` with `seq_balance_alpha=0`, so balancing is the
   bias rule and adds no loss term. The new lesson is measured, not built: how
   often a token changes expert between passes.
5. **The curious part:** (a) *lineage pretraining* on the public-domain
   precursors of both authors; (b) a *Spanish syllable tokenizer*; (c) *voice
   cartridges*: fine-tune only the n-gram tables per author, then swap tables to
   swap voices; (d) a *blend dial* that interpolates the two author tokens.
   Each has one number that can prove it wrong.
6. **Copyright:** Cortázar and García Márquez texts are never downloaded or
   committed. The owner drops files in `data/spanish/authors/<author>/`
   (`/data/` is already gitignored).
7. **The nanoGPT-style standalone is the last phase and gets its own short
   design** once `rayuela` has trained; only its outline is fixed here.

## Found while reading the repo (needs the owner's eye)

- **Text evaluation is on the training text.** `get_dataset` ignores `split`
  for `text_file`/`tiny_shakespeare` (`core/data/registry.py:780`), and `_Subset`
  uses one fixed seed, so every LM's `eval_loss` is scored on the exact windows
  it trained on. Read from the code, not yet reproduced by a run. Phase 1 fixes
  it for all text models (contiguous last 10% held out). The validated M bars
  of `transformer`/`moe`/`mamba`/`rnn` were set on training text; at M budget the
  models are underfit so the shift should be small, but it cannot be confirmed
  while cloud is paused. An n-gram memory scored on its own training text would
  be meaningless, so this fix is not optional for `engram`.
- `main` and the current `feat/playground-bakeoff` have diverged (6 vs 153
  commits). All work here branches off `main`.
- This machine: 8 cores, 15 GB, no GPU. Cloud stays paused; nothing below
  dispatches Cloud Run.

## Shared pattern for every new language model

Follow PR #5 (`kimi`, `deepseek`): `models/<name>/{__init__,config,model,trainer}.py`
with `Config(TransformerConfig)`, `Trainer(TransformerTrainer)`, model contract
`forward(tokens) -> (logits, aux)`, `generate()`, embedding named `token_embed`;
then `core/registry.py` (+`MODEL_NAMES`), `core/taxonomy.py`, `core/evalspec.py`
(provisional bar with a why-comment), `core/tiers.py` (M epochs 15 like the other
LMs), `colab/catalog.py`, `colab/probes.py`, `colab/showcase.py` (`TEXT_LMS`),
`tests/test_<name>.py`, `docs/06-sequence-models.md`, `docs/14` Mermaid,
`CLAUDE.md`. Model docstrings carry the paper equations and a "deliberately
simplified" list, as the existing ones do. Each phase is one branch and one PR.

---

## Phase 1 — `loopformer` (train it and watch it)

Branch `feat/loopformer` off `main`. Commit the design spec first:
`docs/superpowers/specs/2026-12-14-loopformer-family-design.md` (this plan's
design content plus the sourced research tables).

**1a. Honest text split** (own commit). `TextFileDataset` / `BPETextFileDataset`
take `split`; `get_dataset` passes it; train = first 90% of the text, test =
last 10%. Test: train and test windows share no character offsets.

**1b. One hook in the shared trainer.** `TransformerTrainer.train` computes the
loss through `self._loss(model, x, y, vocab) -> (loss, parts)`; default is
`CE(logits, y) + aux` (behaviour unchanged for transformer/moe/kimi/deepseek);
`parts` is a dict of floats logged per epoch beside `loss`.

**1c. The model**, faithful to the released code:

- `k=2` shared pre-norm blocks × `L=8` loops, d_model 128, 4 heads,
  d_ff 320 (paper ratio 2.5), parameter-free RMSNorm inside blocks, affine final
  RMSNorm, head tied to `token_embed`, learned positions, no input re-injection.
- Conditioning: two embedders for `t` and `Δt` (sinusoid → Linear-SiLU-Linear),
  summed; per block `SiLU → Linear(d, 4d)` gives two gates and two scales;
  `x += gate · f(rms(x) · (1 + scale))`.
- Objective (`LoopformerTrainer._loss`):
  `CE(full) + 0.1·CE(short) + 0.1·MSE(h_short, h_full.detach())`, short schedule
  from the paper's grid sampler, full backprop, clip 1.0.
- Inference: `forward(tokens, loops=M)` with `Δ=1/M`, any `M ≤ L`.
- Named deviations: char vocabulary, sizes, sinusoid width 64, consistency on
  the final hidden state (as the code does, the paper text says logits), gate
  init N(0, 0.02) as released (exact zero would make every loop an identity at
  step 0).

**1d. What you see when it trains.** Per epoch: `loss`, `ce_full`, `ce_short`,
`consistency`. `evaluate()` returns `eval_loss` (full depth, the gate metric)
plus `eval_loss_m1`, `_m2`, `_m4`, `_m8`: the elastic-depth curve. The showcase
writes that curve and one sample per budget.

**1e. Tests** (`tests/test_loopformer.py`): S-tier train/eval/infer/round-trip;
schedule sampler always sums to 1 on the 1/L grid; `loops=L` equals the default
forward; no gradient reaches the full trajectory through the consistency term;
causality (changing a future token leaves earlier logits unchanged). Planted
bugs to prove the tests bite: drop `.detach()`, break the sampler sum, drop the
causal mask.

**1f. Run it.** I run the S-tier gate, then time 20 steps on this machine and
report the estimate before the watch run:
`python main.py train --model loopformer --training_tier M --no-resume`
(1,500 steps; expected minutes on 8 cores, measured first). Baselines to read it
against are already in the zoo: `transformer` at 2 layers (same parameters) and
at 16 layers (same compute); the paper's own result is that the loop beats the
first from about 4 passes and never beats the second.

Bar: `_loss(2.8, 2.2, provisional=True)`. Taxonomy: derived from `transformer`,
introduces `weight-shared-depth` and `shortcut-consistency`.

## Phase 2 — `engram` (the n-gram memory, alone)

The zoo's plain `TransformerLM` plus exactly one thing, following 2601.07372 and
its reference script:

- canonical ids (lowercase, whitespace folded) → suffix 2- and 3-grams →
  `K=4` hash heads per order (multiply-XOR, prime-sized tables) → concatenated
  memory vector `e`;
- gate from the hidden state: `s = <rms(W_K e), rms(h)>/√d`,
  `s ← sign(s)·√|s|`, `h += σ(s) · W_V e`, placed before attention in blocks
  1 and 2;
- tables kept deliberately small (509 and 1021 slots) so collisions are real at
  a 65-character vocabulary, which is the regime the gate exists for.
- Named deviations: no short convolution (production dropped it), one AdamW for
  everything (paper: tables on Adam at 5× LR, no weight decay), no mHC branches.

Evidence in `evaluate()`: `eval_loss`, `eval_loss_no_memory` (tables zeroed at
inference), `gate_mean`. Tests: hash determinism and range, causality (an
n-gram never includes a future token), zeroed tables reproduce the backbone.
Taxonomy: derived from `transformer`, introduces `ngram-lookup-memory`.

## Phase 3 — `rayuela` (the one network)

`models/rayuela/model.py` imports the LoopFormer block and conditioning, the
Engram module and `FineGrainedMoEFFN`. One pass of the shared block is:
memory re-read → attention → routed experts, all modulated by `(t, Δt)`.
Same three-term LoopFormer objective, nothing added. Flags `use_memory` and
`use_experts`; a test asserts that with both off the logits equal `loopformer`'s
from the same seed.

Evidence: `eval_loss`, the `_m1.._m8` curve, `eval_loss_no_memory`,
`route_switch_rate` (share of tokens whose top expert changes between adjacent
passes; the literature reports about half). Taxonomy: derived from
`loopformer`, `engram`, `deepseek`; introduces nothing.

## Phase 4 — `lejepa` (the JEPA, standalone)

On `ContrastiveTrainer` (`core/runtime.py:175`), which already has the two-view
loader and the `_forward`/`_loss` hooks: `MiniViT` encoder → small BatchNorm
projector → `loss = (1−λ)·invariance + λ·SIGReg`, λ=0.05, 256 random slices,
17 knots on [0, 3] as in the authors' minimal example. No teacher, no EMA, no
stop-gradient. Dataset Fashion-MNIST (raw-pixel kNN on MNIST is too strong a
baseline). Named deviations: two views (paper 2 global + 8 local), tiny ViT,
kNN instead of an online linear probe.

Gate metric `knn_accuracy` on frozen encoder features, logged beside
`knn_random_init` and `knn_raw_pixels`, plus feature std and effective rank as
collapse alarms. Honest expectation, stated in the docs: it should beat the
random-init encoder and may not beat raw pixels at this budget. Taxonomy:
derived from `vit`, `simclr`; introduces `sigreg-isotropy`. Docs: chapter 09 or
wherever `dino` lives.

## Phase 5 — tokenizers and special tokens

In `models/transformer/tokenizer.py` (existing classes keep their API):

- one small protocol (encode, decode, vocab_size, save, load, special_tokens)
  and `load_tokenizer(path)` replacing the if/else copies in four trainers;
- special tokens encoded atomically in every tokenizer, with 8 reserved slots;
- new `ByteTokenizer` and `SyllableTokenizer` (rule-based Spanish
  syllabification: onset clusters, diphthong/hiatus, written accents);
- `HFTokenizer` adapter behind a new optional extra `tokenizers` (lazy import):
  loads a pretrained tokenizer or trains Unigram/WordPiece;
- datasets accept `tokenizer_path` so a tokenizer is trained once and reused
  (today each dataset refits on its own file, which makes fine-tuning
  impossible);
- `eval_bpc` (bits per character) reported by LM evaluation, the only unit
  comparable across tokenizers.

CLI: `python main.py tokenizer train|compare` (argparse). `compare` prints
vocabulary size, tokens per character and, given runs, bpc side by side.

## Phase 6 — Spanish corpus, pretrain then fine-tune, for every LM

- `src/mini_networks/core/data/spanish.py` + `python main.py corpus build`:
  downloads the public-domain manifest from Project Gutenberg (Quiroga,
  Lugones, Darío, Isaacs, Rivera, Palma, Cervantes, Galdós, Clarín and others;
  ids verified by a lookup running now, recorded in the spec; polite rate),
  strips headers and wrapping, and reads the owner's local author files.
- Writes `data/spanish/{pretrain,finetune}.{train,test}.txt` with inline tags:
  structure (`<|titulo|>`, `<|capitulo|>`, `<|dialogo|>` on lines opening with a
  raya, `<|fin|>`), author (`<|cortazar|>`, `<|garcia_marquez|>`, reserved during
  pretraining and first learned at fine-tune), and the instruction format
  (`<|instruccion|> … <|entrada|> … <|respuesta|> …`) with two generated tasks:
  continue a passage, and "who wrote this?" answered with the author token.
- `init_from` on the LM configs and a three-line `warm_start` helper called
  after `_build` in the LM trainers (transformer family, rnn, mamba,
  text_diffusion). `main.py train` gains `--text_file`, `--tokenizer_type`,
  `--tokenizer_path`, `--init_from`.
- Covered models: transformer, moe, mamba, rnn, kimi, deepseek, text_diffusion,
  loopformer, engram, rayuela. Not covered: rlhf/grpo/dpo, rag, seq2seq, token
  classifier (task-specific data).
- New evidence for fine-tuned runs: held-out loss per author, and
  `author_id_accuracy` from the "who wrote this?" task (chance 0.5).

## Phase 7 — the curious part (on `engram` and `rayuela`)

- **Voice cartridges:** fine-tune with the backbone frozen, training only the
  n-gram tables and the author token; save one table set per author. Evidence:
  held-out loss on each author with its own cartridge, the other's, none, and
  against a full fine-tune. The claim fails if the own cartridge does not beat
  the other's.
- **Blend dial:** generate with `α·e(cortazar) + (1−α)·e(garcia_marquez)`.
  Evidence: each author's held-out loss as a function of α should be monotone.

## Phase 8 — nanoGPT-style standalone (outline only)

A small readable package for `rayuela` on the Spanish corpus: one model file,
`train.py`, `sample.py`, one config, and an application layer on the
instruction format (author-voiced continuation, author guessing, the blend
dial, the loop-budget knob). Where it lives (this repo or its own `NNN-`
project) and what the application is are decided in a short design after
Phase 3 has trained.

---

## Verification (every phase)

- `uv run pytest tests/test_<new>.py -q`, then `make test`; planted-bug proof
  for each new test file, reported.
- `python main.py sweep --check --fast_demo --models <new> --skip-compositions`
  (S-tier gate: finite loss, downward trend, checkpoint round-trip, probe).
- `python main.py list` shows the model in the taxonomy tree; smoke-import
  passes; `tests/test_taxonomy.py` still locks 16 atoms.
- Phase 1 additionally: the timed local watch run and the elastic-depth curve.
- Phases 5–6: tokenizer round-trip on Spanish text with ñ, accents, ¿¡ and
  special tokens; a pretrain → `--init_from` → fine-tune chain at S tier on a
  tiny fixture corpus committed under `tests/fixtures/` (public-domain lines
  only).
- Not verifiable here: M/L bars (cloud paused; all new bars stay PROVISIONAL)
  and anything on Cortázar or García Márquez until the owner supplies files.

## Docs to update (in the same PR as the code)

- `CLAUDE.md`: architecture block (new models, `rayuela`, tokenizers,
  `core/data/spanish.py`), commands (`tokenizer`, `corpus`, new `train` flags),
  model counts, the honest text split, working state.
- `docs/06-sequence-models.md`: sections for loopformer, engram, rayuela, and
  the comparison table; `docs/14` Mermaid regenerated; lejepa in the
  self-supervised chapter; a new chapter for the Spanish corpus, tokenizers and
  pretrain/fine-tune.
- `README.md`: model count and the Spanish quick start.
- `pyproject.toml`: the `tokenizers` extra.
- Memory: update the project index after Phase 1 (zoo count, text split).

## Approaches considered

| Shape | What it is | Trade-off |
|---|---|---|
| One hybrid model | a single model with every idea behind flags | fastest, but nothing is attributable to its paper |
| Faithful LoopFormer mini only | one paper, like `kimi`/`deepseek` | clean, but no memory, no experts, no combination |
| **Family, then one network (chosen)** | faithful minis first, then `rayuela` built from them | most work; every lesson is attributable and the combination is one coherent block |

## Sources (read during the research, December 2026)

| Topic | Reference | Used for |
|---|---|---|
| LoopFormer | arXiv 2602.11451 (ICLR 2026); code github.com/armenjeddi/loopformer | `loopformer`: conditioning, modulation, three-term objective, schedule sampler |
| Looped-LM stability | Ouro 2510.25741; Closing the Loop 2610.00673; Parcae 2604.12946; Saunshi et al. 2502.17416 | final norm is required; injection matters only past trained depth; baselines |
| Halting | Adaptive Depth diagnosis 2607.20519; 2611.02333 | no learned exit gate: gate-free budgets do as well |
| Engram | arXiv 2601.07372; github.com/deepseek-ai/Engram; DeepSeek V4.1-Flash 2609.19969 | `engram`: hashing, gate (signed sqrt is in the code, not Eq. 4), placement, no conv |
| Engram at small scale | hot-tier study 2601.16531; Forking 2610.00394; Many Sites, Rich Gates 2612.13575 | keep tables crowded; watch the train/held-out gap; re-reading at several sites helps |
| MoE in a loop | MoEUT 2405.16039; LoopMoE 2606.04438; SMELT 2609.01343; Inkling 2 Mini; Equifinality 2604.14419 | `rayuela`: routing variants do not move loss at this scale, the per-pass routing diagnostics are the lesson |
| JEPA | LeJEPA 2511.08544 (MINIMAL.md); I-JEPA 2301.08243; audit 2605.15394; JEPA Paradox in Language 2607.23531 | `lejepa` standalone; no JEPA term in the LM |
| Tiny-scale evaluation | modded-nanogpt records; factorial study 2611.24540 | paired seeds, matched budgets, bits per character across tokenizers |

## Phase 6 data facts (verified 2026-12-14 against Project Gutenberg's catalog feed)

- URL pattern `https://www.gutenberg.org/cache/epub/<id>/pg<id>.txt`; 75 Spanish
  prose files checked (catalog language `es`, HTTP 200), about 35.7M characters,
  of which about 16.4M are Latin American.
- Río de la Plata precursors (Cortázar's side) are well covered: Quiroga 13507,
  Lugones 65689, Sarmiento 33267, Payró 60634/62952/62785, Fray Mocho
  75613/19543, Mansilla 63600/63767, Rodó 22899/79262, Poe in Spanish 46196.
- **The Colombian side is thin.** Isaacs (María), Rivera (La vorágine) and
  Carrasquilla are NOT on Gutenberg in Spanish; the only Colombian author is
  Samper (travel prose, 14329/15054). The Caribbean group is Cuban, Venezuelan
  and Puerto Rican (Villaverde 28281, Martí 18166/19898, Avellaneda 75126,
  Blanco-Fombona 60376). "Lineage pretraining" is therefore honest for
  Cortázar and only regional for García Márquez; say so in the docs.
- Base: Cervantes 2000/61202, Lazarillo 320, Quevedo 32315, Galdós
  17013/17340/16961/21831, Clarín 17073, Pardo Bazán 18005/55514, Darío
  52894/50365/51627, Palma 21282. Exclude the school editions 15725 and 10814
  (English apparatus).
- Cleaning: cut on the `*** START OF` / `*** END OF THE PROJECT GUTENBERG EBOOK`
  prefixes; CRLF; hard-wrapped at ~72 columns (join within paragraphs); ASCII
  `--` dialogue dashes in older files (normalise to the raya); strip
  `_italics_`, `#heading#`, `=bold=`, `[Illustration…]`, `[n]` footnote marks
  and note lines, `* * * * *`.
- Robot policy: automated access to the site is blocked; the sanctioned route is
  the harvest endpoint with a 2-second wait
  (`/robot/harvest?filetypes[]=txt&langs[]=es`), files under `/cache/` are
  rebuilt monthly, so pin checksums.
