.PHONY: help install install-dev test test-ci clean list validate-s validate-m validate-l validate-models-s validate-compositions-s train train-pictures train-pictures-nano train-nano train-calibrate playground playground-dev playground-ports playground-install lab-shoot lab-board train-cond-diffusion rotation-draw prints mlflow mlflow-down mlflow-logs mlflow-pull

UV_RUN = uv run
PYTHON ?= $(UV_RUN) python
CHECKPOINT_ROOT ?= runs
DATA_ROOT ?= data
DEVICE ?= cpu
BATCH_SIZE ?= 32
EPOCHS ?= 2

help:
	@echo "Available targets:"
	@echo "  install               Install runtime dependencies with uv"
	@echo "  install-dev           Install runtime + dev dependencies with uv"
	@echo "  test                  Run fast test suite (slow tests deselected)"
	@echo "  test-ci               Run tests for CI"
	@echo "  clean                 Remove caches and stray run output"
	@echo "  train-nano            Look at the training logs and cards, about a minute"
	@echo "  train                 Train the 35 picked models on this Mac, pictures first (about 4.6 h)"
	@echo "  train-pictures        Train only the models whose output is a picture"
	@echo "  train-pictures-nano   See how that looks in the terminal, about a minute"
	@echo "  train-cond-diffusion  Train the class-conditioned diffusion model, then draw (DATASET=mnist|fashion_mnist|kmnist|tri_mnist, TIER=M)"
	@echo "  rotation-draw         New combinations from the saved weights (COMBOS=36 SEED=7)"
	@echo "  prints                Redraw the designed sheets of a session (SESSION=<folder>, the newest by default)"
	@echo "  mlflow                Start the run archive at http://127.0.0.1:5001"
	@echo "  list                  List available models and compositions"
	@echo "  validate-s            Run full sweep at tier S"
	@echo "  validate-m            Run full sweep at tier M"
	@echo "  validate-l            Run full sweep at tier L"
	@echo "  validate-models-s     Run models-only sweep at tier S"
	@echo "  validate-compositions-s Run compositions-only sweep at tier S"
	@echo ""
	@echo "Variables:"
	@echo "  CHECKPOINT_ROOT=$(CHECKPOINT_ROOT)"
	@echo "  DATA_ROOT=$(DATA_ROOT)"
	@echo "  DEVICE=$(DEVICE)"
	@echo "  BATCH_SIZE=$(BATCH_SIZE)"
	@echo "  EPOCHS=$(EPOCHS)"

install:
	uv sync

install-dev:
	uv sync --dev

test:
	$(UV_RUN) pytest -q

test-ci:
	$(UV_RUN) pytest -q

clean:
	rm -rf .pytest_cache .ruff_cache
	find . -name "__pycache__" -not -path "./legacy/*" -not -path "./.venv/*" -type d -prune -exec rm -rf {} +

list:
	$(PYTHON) main.py list

# --- playground (Next.js static export served by FastAPI at /) ---
playground-install:
	cd playground && npm install

playground:
	cd playground && npm run build   # → playground/out, served by `python main.py serve`

COMPOSE := infra/compose/docker-compose.yml
# what the writing models learn from: cortazar (data/spanish/authors/cortazar) or shakespeare
CORPUS ?= cortazar
AWAKE := $(shell command -v caffeinate >/dev/null && echo caffeinate -ims)  # macOS: don't sleep mid-train (the lid still has to stay open)

train:
	@$(MAKE) --no-print-directory mlflow || echo "No MLflow archive this session (is colima running?). Training goes on."
	$(AWAKE) $(UV_RUN) python scripts/train_loop.py --steps 2000 --corpus $(CORPUS)  # the picked models, pictures first, then quickest first; text models capped at 2,000 batches a round

train-pictures:
	@$(MAKE) --no-print-directory mlflow || echo "No MLflow archive this session (is colima running?). Training goes on."
	$(AWAKE) $(UV_RUN) python scripts/train_loop.py --models pictures --steps 2000  # only the models whose output is a picture, each with a strip of how it improves round by round

train-pictures-nano:
	$(UV_RUN) python scripts/train_loop.py --nano --models pictures --rounds 5 --steps 40  # how the picture models will look in the terminal, about a minute; the pictures themselves stay rough

train-nano:
	$(UV_RUN) python scripts/train_loop.py --nano --corpus $(CORPUS)  # the picked models' logs and outputs, in a few minutes

train-calibrate:
	$(AWAKE) $(UV_RUN) python scripts/train_loop.py --calibrate --corpus $(CORPUS)  # time every model on GPU and CPU, estimate the full train

TIER ?= L
DATASET ?= mnist
COMBOS ?= 18
SEED ?= 42
train-cond-diffusion:
	@$(MAKE) --no-print-directory mlflow || echo "No MLflow archive this run (is colima running?). Training goes on."
	$(AWAKE) $(UV_RUN) python scripts/rotation_demo.py train --dataset $(DATASET) --tier $(TIER) --combos $(COMBOS) --seed $(SEED)  # train, then draw two-faced pictures; DATASET=mnist|fashion_mnist|kmnist|tri_mnist, TIER=M for a quick look

rotation-draw:
	$(AWAKE) $(UV_RUN) python scripts/rotation_demo.py draw --dataset $(DATASET) --combos $(COMBOS) --seed $(SEED)  # new combinations from the saved weights, no training; SEED= for a different draw

SESSION ?= runs/training/latest
prints:
	$(UV_RUN) python scripts/training_prints.py $(SESSION)  # redraw a session's sheets without training; also takes a rotation draw folder

mlflow:
	@mkdir -p runs/mlflow
	docker compose -f $(COMPOSE) up -d --wait mlflow
	@echo "The run archive is at http://127.0.0.1:5001"

mlflow-down:
	docker compose -f $(COMPOSE) stop mlflow  # the history stays in runs/mlflow

mlflow-logs:
	docker compose -f $(COMPOSE) logs -f mlflow

mlflow-pull:
	$(UV_RUN) python scripts/mlflow_pull.py  # copy the old cloud runs into the archive; read-only on the tracker

playground-dev:
	# :3000, hot reload; bound to the LAN so the owner's phone can open it too
	cd playground && NEXT_PUBLIC_API_BASE=http://$$(ipconfig getifaddr en0 2>/dev/null || echo localhost):8000 npm run dev -- -H 0.0.0.0

playground-ports:
	cd playground && node scripts/ports.mjs  # one port per UI (3001..3010) over the :3000 dev server

# --- lab bake-off (headless-Chrome shots of /lab/<skin> → playground/.lab-shots) ---
lab-shoot:
	@if [ -z "$(SKIN)" ]; then echo "Usage: make lab-shoot SKIN=paper ROUND=1"; exit 1; fi
	cd playground && node scripts/shoot.mjs --skin $(SKIN) --round $(ROUND)

lab-board:
	cd playground && node scripts/board.mjs   # → playground/.lab-shots/board.html

validate-s:
	$(PYTHON) main.py sweep --check --training_tier S --batch_size $(BATCH_SIZE) --epochs $(EPOCHS) --device $(DEVICE) --data_root $(DATA_ROOT) --checkpoint_root $(CHECKPOINT_ROOT)

validate-m:
	$(PYTHON) main.py sweep --check --training_tier M --batch_size $(BATCH_SIZE) --epochs $(EPOCHS) --device $(DEVICE) --data_root $(DATA_ROOT) --checkpoint_root $(CHECKPOINT_ROOT)

validate-l:
	$(PYTHON) main.py sweep --check --training_tier L --batch_size $(BATCH_SIZE) --epochs $(EPOCHS) --device $(DEVICE) --data_root $(DATA_ROOT) --checkpoint_root $(CHECKPOINT_ROOT)

validate-models-s:
	$(PYTHON) main.py sweep --check --training_tier S --skip-compositions --batch_size $(BATCH_SIZE) --epochs $(EPOCHS) --device $(DEVICE) --data_root $(DATA_ROOT) --checkpoint_root $(CHECKPOINT_ROOT)

validate-compositions-s:
	$(PYTHON) main.py sweep --check --training_tier S --skip-models --batch_size $(BATCH_SIZE) --epochs $(EPOCHS) --device $(DEVICE) --data_root $(DATA_ROOT) --checkpoint_root $(CHECKPOINT_ROOT)
