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
.PHONY: help venv install install-dev uninstall update test live doctor compile clean dist \
        check-link verify test-installed

help:
	@echo "gamebuilder — targets:"
	@echo "  install       isolated install + toolchain bootstrap + 'gamebuilder' on PATH"
	@echo "  install       (SKIP_TOOLCHAIN=1 for CI/offline; TOOLCHAIN=… to choose deps)"
	@echo "  install-dev   editable install (source edits take effect immediately)"
	@echo "  update        re-install from the current checkout (after git pull)"
	@echo "  uninstall     remove the PATH entry point and both venvs"
	@echo "  verify        audit the installed tree (isolation, modules, shipped harnesses)"
	@echo "  test          run the offline test suite (no model endpoint needed)"
	@echo "  test-installed  drive the installed console script through a real shell turn"
	@echo "  live          run the endpoint tests against the real local model"
	@echo "  doctor        capability report for this machine (engine, blender, memory, model)"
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
# could only apologise: no godot, no blender, no git-lfs. The bootstrap already existed in
# `cmd_init` + DEPS — nothing called it. It now runs as part of `install`, plan-first and
# offline-safe: `SKIP_TOOLCHAIN=1` keeps the old behaviour for CI and airgapped runs, and a
# failing download never aborts the install (the audit reports it honestly instead).
# godot-templates (1.2 GiB, exports only) and unity (no official Linux arm64 Editor) stay manual.
TOOLCHAIN      ?= godot,git-lfs,xvfb,blender
SKIP_TOOLCHAIN ?= 0
ENGINE_OPTIONAL ?= $(SKIP_TOOLCHAIN)

install: $(EXE) check-link link bootstrap verify
	@echo
	@echo "now open any game folder and run:  gamebuilder"
	@echo "diagnostics:                       gamebuilder doctor"

link:
	@mkdir -p $(dir $(LINK))
	@ln -sfn $(EXE) $(LINK)
	@echo "installed: $(LINK) -> $(EXE)"
	@cd / && $(LINK) --version

bootstrap: $(EXE)
ifeq ($(SKIP_TOOLCHAIN),1)
	@echo "  toolchain   : skipped (SKIP_TOOLCHAIN=1) — later: $(EXE) init --apply --only $(TOOLCHAIN)"
else
	@echo "  toolchain   : planning $(TOOLCHAIN) (nothing downloaded yet)"
	@$(EXE) init --only $(TOOLCHAIN) || true
	@echo "  toolchain   : applying — apt steps use sudo and will prompt; re-run with SKIP_TOOLCHAIN=1 offline"
	@$(EXE) init --apply --only $(TOOLCHAIN) || true
endif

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
# missing engine to a warning in airgapped CI).
verify: $(EXE)
	@if [ "$(ENGINE_OPTIONAL)" = "1" ]; then \
	   GB_ENGINE_OPTIONAL=1 $(BIN)/python $(ROOT)/scripts/verify_install.py ; \
	 else \
	   $(BIN)/python $(ROOT)/scripts/verify_install.py ; \
	 fi

# ---------------------------------------------------------------- checks
# Uses the venv interpreter if one exists, plain python3 otherwise: the suite is stdlib-only and
# must be runnable in a bare checkout, before anything is installed.
TESTPY := $(shell test -x $(BIN)/python && echo $(BIN)/python || echo $(PY))

test:
	@cd $(ROOT) && $(TESTPY) -m unittest discover -s tests -t . -p "test_*.py" 2>&1 | tail -5

# The install is a *copy*, so the copy needs its own proof: this drives the console script that is
# on PATH through the real `gamebuilder shell` against a stub endpoint. Catches "fixed in the
# checkout, still broken in the shell" — which is exactly how the on_event crash reached an operator.
test-installed: $(EXE)
	@cd $(ROOT) && GAMEBUILDER_BIN=$(EXE) $(TESTPY) -m unittest \
	   tests.test_ui_lane.ShellEndToEndTests -v

live:
	@cd $(ROOT) && GAMERBUILDER_LIVE=1 $(TESTPY) -m unittest tests.test_live_endpoint -v

doctor:
	@cd $(ROOT) && PYTHONPATH=$(ROOT) $(PY) -m gamebuilder doctor --color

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
	@PYTHON=$(BIN)/python $(PY) -c "import glob,sys,zipfile;w=sorted(glob.glob('$(DIST)/*.whl'))[-1];n=zipfile.ZipFile(w).namelist();need=['gamebuilder/mcp/client.py','gamebuilder/tools/godot_cli.py','gamebuilder/templates/godot/gb_harness.gd','gamebuilder/templates/godot/gb_lint.gd','gamebuilder/templates/godot/gb_assert.gd','gamebuilder/templates/blender/generate_mesh.py','gamebuilder/templates/blender/generate_batch.py'];miss=[f for f in need if f not in n];print(' ',w.split('/')[-1]);print('\n'.join('  MISSING '+m for m in miss) or '  all subpackages and engine harnesses present');sys.exit(1 if miss else 0)"

clean:
	rm -rf $(DIST) build *.egg-info
	find . -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
	@echo "cleaned"
