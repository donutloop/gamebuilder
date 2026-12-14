# gamebuilder — install / test / diagnostics
#
# `make install` is the whole setup story: it builds a self-contained venv, installs the package
# into it, and puts a `gamebuilder` entry point on PATH (~/.local/bin) so the command works from
# any directory. It does not touch system Python (Ubuntu 24.04 marks that externally-managed
# anyway) and it will not overwrite a `gamebuilder` binary it did not create — that check exists
# so installing this tool can never shadow another command on the box by surprise.
#
# Usage:
#   make install        isolated install + `gamebuilder` on PATH   (what you want first)
#   make install-dev    editable install: edit the source, no reinstall needed
#   make uninstall      remove the PATH link and both venvs

SHELL := /bin/sh
PY    ?= python3
ROOT  := $(shell pwd)

# Isolated by design: the interpreter lives outside the checkout, in its own prefix, with no
# system site-packages and no shared dependencies. Upgrading a system wheel cannot break the
# installed command, deleting the repo cannot break it either, and nothing lands in dist-packages.
VENV  ?= $(HOME)/.local/share/gamebuilder/venv
BIN   := $(VENV)/bin
EXE   := $(BIN)/gamebuilder
LINK  := $(HOME)/.local/bin/gamebuilder
# `install-dev` deliberately uses a checkout-local venv instead: an editable install is only
# meaningful if the environment is understood to be the working tree itself.
DEV_VENV ?= $(ROOT)/.venv
DIST  := $(ROOT)/dist
UV    := $(shell command -v uv 2>/dev/null)
PIP_WHEEL :=

.DEFAULT_GOAL := help
.PHONY: help venv install install-dev uninstall update test test-serial calibrate live doctor compile clean dist \
        check-link verify test-installed bootstrap toolchain

help:
	@echo "gamebuilder — targets:"
	@echo "  install       isolated install + toolchain bootstrap + 'gamebuilder' on PATH"
	@echo "  install       (SKIP_TOOLCHAIN=1 offline/CI; TOOLCHAIN=… to choose deps;"
	@echo "                 RETRIES=n per step; TOOLCHAIN_STRICT=1 to fail on a missing lane)"
	@echo "  toolchain     (re-)run just the toolchain bootstrap — resume after a network outage"
	@echo "  install-dev   editable install (source edits take effect immediately)"
	@echo "  update        re-install from the current checkout (after git pull)"
	@echo "  uninstall     remove the PATH entry point and both venvs"
	@echo "  verify        audit the installed tree (isolation, modules, shipped harnesses)"
	@echo "  test          run the offline suite concurrently (fast lane, no model endpoint)"
	@echo "  test-serial   the authoritative one-at-a-time pass (what 'green' means)"
	@echo "  calibrate     re-measure tests/lanes.json (which modules may run in parallel)"
	@echo "  test-installed  drive the installed console script through a real shell turn"
	@echo "  live          run the endpoint tests against the real local model"
	@echo "  doctor        capability report for this machine (each lane is run, not stat'd)"
	@echo "  compile       byte-compile every module (fast syntax gate)"
	@echo "  dist          build a wheel + sdist into ./dist and audit its contents"
	@echo "  clean         remove build artefacts and caches"

# ---------------------------------------------------------------- install
venv: $(EXE)

$(EXE): pyproject.toml $(wildcard gamebuilder/*.py gamebuilder/*/*.py)
	@test -x $(BIN)/python || $(PY) -m venv $(VENV)
ifdef UV
	$(UV) pip install --python $(BIN)/python --upgrade pip >/dev/null 2>&1 || true
	$(UV) pip install --python $(BIN)/python $(PIP_WHEEL) .
else
	$(BIN)/python -m pip install --upgrade pip >/dev/null 2>&1 || true
	$(BIN)/python -m pip install $(PIP_WHEEL) .
endif

# --------------------------------------------------------------------------- #
# toolchain bootstrap
#
# `make install` used to stop at "the wheel is on PATH", which left a fresh box with a shell that
# could only apologise: no godot, no sculta, no git-lfs. The bootstrap already existed (in
# `cmd_init` + the manifest) but nothing called it; a later draft called it through a verb the
# one-command cutover had deleted, and printed `no such command: 'init'` three times while
# installing nothing. It runs as part of `install`, via `python -m gamebuilder.install`,
# plan-first and offline-safe: `SKIP_TOOLCHAIN=1` keeps the old behaviour for CI and airgapped runs, and a failing
# download never aborts the install (the audit reports it honestly instead).
#
# The mirrors are probed *before* the sudo prompt and every step is retried: on this box a short
# DHCP lease change once took systemd-resolved's uplink with it, and one `make install` silently
# lost both git-lfs and the asset lane with nothing but `Temporary failure resolving 'esm.ubuntu.com'` to
# show for it. Completed downloads are cached under ~/.cache/gamebuilder, so re-running after an
# outage resumes instead of re-pulling. godot-templates (1.2 GiB, exports only) is opt-in:
# TOOLCHAIN=godot,git-lfs,xvfb,sculta,godot-templates. A lane with no supported install path on
# this host is said once and never planned — see toolchain.UNSUPPORTED.
#
# `asset-library` is the one lane with nothing to install: the open asset toolbox (50k+ CC0/CC-BY
# models, sprites, materials, HDRI, audio) is a documented REST API, so the step *measures* it —
# /health and /assets/count — and warms the licence-text cache for the project's allowlist. That
# cache is the point: an offline run can still state a CC-BY asset's duties from disk instead of
# guessing them. Offline the step prints FAILED and the install carries on; it is optional by design.
#
# `inference` is the model server — the brain the agent thinks with (Qwen4-35B-FP8 on TensorFold, a
# Docker service on :8888). It is a service, not a binary, so the step *measures* the endpoint and
# boots the container when it is down; a box that was never set up is cloned, built and downloaded
# here (~35 GiB — announced step by step, resumable from the HF cache). Recommended, never
# required: a box with no DGX Spark / no docker can never run it, and a required lane would fail
# `make install` on every machine that is not this one. GB_MODEL_AUTOSTART=0 stops a gamebuilder
# boot from ever trying; the endpoint and model name come from GB_LLM_BASE_URL / GB_LLM_MODEL.
TOOLCHAIN         ?= godot,git-lfs,xvfb,sculta,asset-library,inference
SKIP_TOOLCHAIN    ?= 0
ENGINE_OPTIONAL   ?= $(SKIP_TOOLCHAIN)
RETRIES           ?= 3
# 0 = a missing recommended lane (git-lfs / xvfb / sculta / inference) is a `note`; 1 = it fails the install.
TOOLCHAIN_STRICT  ?= 0

# The bootstrap is a module entry point, not a product verb: `gamebuilder` ships exactly one
# subcommand (asserted in tests/test_cli_surface.py), and the installer is the Makefile's business.
# It used to be `$(EXE) init …`, a verb the one-command cutover deleted — every bootstrap line then
# printed `no such command: 'init'` and a fresh box got a wheel with no engine on it.
INSTALL     := $(BIN)/python -m gamebuilder.install
INIT_PLAN  := $(INSTALL) --only $(TOOLCHAIN)
INIT_NET   := $(INSTALL) --net-check --only $(TOOLCHAIN)
INIT_APPLY := $(INSTALL) --apply --retries $(RETRIES) --dir $(ROOT) --only $(TOOLCHAIN)

install: $(EXE) check-link link bootstrap verify
	@echo
	@echo "now open any game folder and run:  gamebuilder"
	@echo "diagnostics:                       make doctor   (engine, sculta, model, memory)"

link:
	@mkdir -p $(dir $(LINK))
	@ln -sfn $(EXE) $(LINK)
	@echo "installed: $(LINK) -> $(EXE)"
	@cd / && $(LINK) --version

bootstrap: $(EXE)
ifeq ($(SKIP_TOOLCHAIN),1)
	@echo "  toolchain   : skipped (SKIP_TOOLCHAIN=1) — later: make toolchain TOOLCHAIN=$(TOOLCHAIN)"
else
	@echo "  toolchain   : planning $(TOOLCHAIN) (nothing downloaded yet)"
	@$(INIT_PLAN) || true
	@echo "  toolchain   : probing the mirrors this plan needs, before any sudo prompt"
	@$(INIT_NET) || true
	@echo "  toolchain   : applying — apt steps use sudo and will prompt; re-run with SKIP_TOOLCHAIN=1 offline"
	@$(INIT_APPLY) || true
	@echo "  toolchain   : a FAILED line above is resumable — 'make toolchain' retries it from the download cache"
endif

# Just the bootstrap, and this one does not swallow the exit code: it is how a run interrupted by
# an outage is finished, and non-zero means something asked for is still not runnable.
toolchain: $(EXE)
	@$(INIT_NET) || true
	@$(INIT_APPLY)

# Editable: the console script points at this checkout, so iterating on the agent does not need
# a reinstall every time.
install-dev:
	@test -x $(DEV_VENV)/bin/python || $(PY) -m venv $(DEV_VENV)
ifdef UV
	$(UV) pip install --python $(DEV_VENV)/bin/python -e .
else
	$(DEV_VENV)/bin/python -m pip install -e .
endif
	@mkdir -p $(dir $(LINK))
	@ln -sfn $(DEV_VENV)/bin/gamebuilder $(LINK)
	@cd / && $(LINK) --version && echo "editable install active; edit $(ROOT)/gamebuilder freely"

update:
	$(MAKE) --no-print-directory install
	@echo "reinstalled from $(ROOT) — restart any open shell to pick it up"

# Refuses to clobber someone else's `gamebuilder`. Silent shadowing of a PATH command is the
# kind of damage that is blamed on the new tool for months.
check-link:
	@if [ -e $(LINK) ] && [ ! -L $(LINK) ]; then \
	  echo "refusing to overwrite $(LINK) — it is a real file, not a link we created."; \
	  echo "move it aside (or pass LINK=/somewhere/else) and re-run make install"; \
	  exit 1; \
	fi
	@if [ -L $(LINK) ] && [ "$(shell readlink $(LINK))" != "$(EXE)" ] && [ "$(shell readlink $(LINK))" != "$(DEV_VENV)/bin/gamebuilder" ]; then \
	  echo "refusing to repoint $(LINK): it currently targets $(shell readlink $(LINK))"; \
	  echo "that is not ours to change. Pass LINK=/another/path/gamebuilder if you meant to."; \
	  exit 1; \
	fi

uninstall:
	@if [ -L $(LINK) ] && [ "$(shell readlink $(LINK))" = "$(EXE)" ]; then rm -f $(LINK); echo "removed $(LINK)"; \
	 elif [ -L $(LINK) ] && [ "$(shell readlink $(LINK))" = "$(DEV_VENV)/bin/gamebuilder" ]; then rm -f $(LINK); echo "removed $(LINK)"; \
	 elif [ -L $(LINK) ]; then echo "left $(LINK) alone (not ours)"; \
	 else echo "no PATH entry to remove at $(LINK)"; fi
	@rm -rf $(VENV) && echo "removed $(VENV)"
	@rm -rf $(DEV_VENV) && echo "removed $(DEV_VENV)"

# Prove isolation rather than asserting it — see scripts/verify_install.py for what it checks and
# why each of those checks has bitten us before. The engine audit is part of it: an install that
# cannot build a game is not green (`ENGINE_OPTIONAL=1`, or SKIP_TOOLCHAIN=1, to downgrade a
# missing engine to a warning in airgapped CI). `TOOLCHAIN_STRICT=1` raises the bar to the
# recommended lanes too — that is what "every needed package is installed" is measured against.
verify: $(EXE)
	@env $(if $(filter 1,$(ENGINE_OPTIONAL)),GB_ENGINE_OPTIONAL=1) \
	      $(if $(filter 1,$(TOOLCHAIN_STRICT)),GB_TOOLCHAIN_STRICT=1) \
	      $(BIN)/python $(ROOT)/scripts/verify_install.py

# ---------------------------------------------------------------- checks
# Uses the venv interpreter if one exists, plain python3 otherwise: the suite is stdlib-only and
# must be runnable in a bare checkout, before anything is installed.
TESTPY := $(shell test -x $(BIN)/python && echo $(BIN)/python || echo $(PY))

test:
	@cd $(ROOT) && $(TESTPY) scripts/parallel_tests.py

# The authoritative pass, one module at a time. `make test` is the fast lane, and it has to bill
# the same number of tests this one does: the runner checks its own total against the serial
# loader, and tests/test_parallel_runner.py is the net under that claim.
test-serial:
	@cd $(ROOT) && $(TESTPY) -m unittest discover -s tests -t . -p "test_*.py" 2>&1 | tail -5

calibrate:
	@cd $(ROOT) && $(TESTPY) scripts/parallel_tests.py --calibrate

# The install is a *copy*, so the copy needs its own proof: this drives the console script that is
# on PATH through the real `gamebuilder shell` against a stub endpoint. Catches "fixed in the
# checkout, still broken in the shell" — which is exactly how the on_event crash reached an operator.
test-installed: $(EXE)
	@cd $(ROOT) && GAMEBUILDER_BIN=$(EXE) $(TESTPY) -m unittest \
	   tests.test_ui_lane.ShellEndToEndTests -v

live:
	@cd $(ROOT) && GAMERBUILDER_LIVE=1 $(TESTPY) -m unittest tests.test_live_endpoint -v

# A capability report, measured: each lane is asked for its version by running it, so an "ok" row
# is a binary answering rather than a file existing. (The old target called `-m gamebuilder doctor`,
# a verb that no longer exists, and printed the usage error in colour.)
doctor:
	@cd $(ROOT) && $(BIN)/python -m gamebuilder.install --only $(TOOLCHAIN)

compile:
	@$(PY) -m compileall -q gamebuilder tests scripts && echo "syntax ok"

dist:
	@rm -rf $(DIST)
ifdef UV
	$(UV) build --out-dir $(DIST) . >/dev/null
else
	$(BIN)/python -m pip install build >/dev/null 2>&1; $(BIN)/python -m build --outdir $(DIST) .
endif
	@echo "wheel contents (the failure mode this catches: works in a checkout, dead when installed)"
	@PYTHON=$(BIN)/python $(PY) -c "import glob,sys,zipfile;w=sorted(glob.glob('$(DIST)/*.whl'))[-1];n=zipfile.ZipFile(w).namelist();need=['gamebuilder/mcp/client.py','gamebuilder/tools/godot_cli.py','gamebuilder/tools/sculta_cli.py','gamebuilder/core/glb_textures.py','gamebuilder/templates/godot/gb_harness.gd','gamebuilder/templates/godot/gb_lint.gd','gamebuilder/templates/godot/gb_assert.gd'];miss=[f for f in need if f not in n];print(' ',w.split('/')[-1]);print('\n'.join('  MISSING '+m for m in miss) or '  all subpackages and engine harnesses present');sys.exit(1 if miss else 0)"

clean:
	rm -rf $(DIST) build *.egg-info
	find . -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
	@echo "cleaned"
