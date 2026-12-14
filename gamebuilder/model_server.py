"""The local model server: measure it, boot it, install it.

gamebuilder's brain is a co-tenant inference server — ``Qwen4-35B-FP8`` served by the
`MiaAI-Lab/Qwen4-35B-FP8-DGX-Spark <https://github.com/MiaAI-Lab/Qwen4-35B-FP8-DGX-Spark>`_
recipe (TensorFold ``flashnext`` in a Docker container on port 8888). It is a **service**, not a
binary on PATH, so ``make install`` never managed it and a fresh boot found nothing at the
endpoint and exited 3 with "the local model is at …" — the one dependency the agent literally
cannot think without was the one thing the installer never touched.

This module is the Python door for its whole lifecycle, and it keeps the installer's own
discipline: success is measured by the endpoint answering with the model — the same HTTP GET the
agent's client makes — never by a container existing or an exit code. Three states, in the order
a box meets them:

* **running** — the endpoint answers with the model. Nothing to do; this is the common case.
* **installed but down** — the recipe, the image and the weights are on disk; the container is
  not. Booting is the recipe's own ``start.sh``, which is idempotent (it exits 0 when the
  container is already up) and waits for the endpoint itself.
* **never set up** — clone the recipe, build the image, pull the weights, then boot. This is the
  expensive path (a ~35 GiB checkpoint and a CUDA build), so it is opt-in at the call site:
  ``make install`` allows it, a gamebuilder boot only boots what is already installed and says
  so — naming that door — when it is not.

Every external command is measured, not assumed: docker is asked for its own state, the weights
are looked for exactly where ``start.sh`` looks for them, and the whole thing ends with the same
probe the agent's client runs. A refusal names the fix, because a hint is an instruction.

Configuration is environment-driven (this is a deployment fact, not a per-project one):
``GB_MODEL_REPO``, ``GB_MODEL_REPO_URL``, ``GB_MODEL_CONTAINER``, ``GB_MODEL_IMAGE``,
``GB_MODEL_ID``, ``GB_MODEL_DRAFTER_ID``, ``GB_MODEL_BOOT_TIMEOUT_S``, ``GB_MODEL_AUTOSTART``.
The endpoint it must serve is *not* configured here — it is read from ``cfg.llm`` so the server
and the client can never disagree about what "ready" means.
"""

from __future__ import annotations

import json
import os
import shutil
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .util.procs import run_simple

# --------------------------------------------------------------------------- #
# the recipe's own defaults — read out of Qwen4-35B-FP8-DGX-Spark's scripts/config.sh
# --------------------------------------------------------------------------- #
DEFAULT_REPO_URL = "https://github.com/MiaAI-Lab/Qwen4-35B-FP8-DGX-Spark"
DEFAULT_REPO = "~/Workspace/Qwen4-35B-FP8-DGX-Spark"
DEFAULT_CONTAINER = "qwen4-35b-a3b-fp8"
DEFAULT_IMAGE = "tensorfold:source"
DEFAULT_MODEL_ID = "Qwen/Qwen4-35B-A3B-FP8"
DEFAULT_DRAFTER_ID = "RadixArk/Qwen4-35B-A3B-Dflash2"
#: start.sh's own WAIT_TIMEOUT default; the model load is the long pole on a cold boot.
DEFAULT_BOOT_TIMEOUT_S = 600.0


def _env(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip() or default


@dataclass
class ModelServerConfig:
    """Where the recipe lives and what it is called. Deployment facts, env-overridable."""

    repo: Path
    repo_url: str
    container: str
    image: str
    model_id: str
    drafter_id: str
    boot_timeout_s: float

    @classmethod
    def from_env(cls) -> "ModelServerConfig":
        return cls(
            repo=Path(_env("GB_MODEL_REPO", DEFAULT_REPO)).expanduser(),
            repo_url=_env("GB_MODEL_REPO_URL", DEFAULT_REPO_URL),
            container=_env("GB_MODEL_CONTAINER", DEFAULT_CONTAINER),
            image=_env("GB_MODEL_IMAGE", DEFAULT_IMAGE),
            model_id=_env("GB_MODEL_ID", DEFAULT_MODEL_ID),
            drafter_id=_env("GB_MODEL_DRAFTER_ID", DEFAULT_DRAFTER_ID),
            boot_timeout_s=float(_env("GB_MODEL_BOOT_TIMEOUT_S", str(DEFAULT_BOOT_TIMEOUT_S))),
        )


def autostart_enabled() -> bool:
    """Whether a gamebuilder boot may try to bring the server up. On by default; ``GB_MODEL_AUTOSTART=0`` is the off switch."""
    return (_env("GB_MODEL_AUTOSTART", "1")).lower() not in ("0", "false", "no", "off")


# --------------------------------------------------------------------------- #
# results — every one carries the sentence a person reads at 04:00
# --------------------------------------------------------------------------- #
@dataclass
class ProbeResult:
    up: bool
    ids: list[str] = field(default_factory=list)
    detail: str = ""


@dataclass
class StepResult:
    ok: bool
    detail: str = ""
    state: str = ""


# --------------------------------------------------------------------------- #
# the probe — the one measurement everything else defers to
# --------------------------------------------------------------------------- #
def probe(base_url: str, model: str, *, timeout_s: float = 4.0,
          opener: Callable = urllib.request.urlopen) -> ProbeResult:
    """Is ``model`` serving at ``base_url``? The same GET the agent's client makes.

    ``base_url`` already carries ``/v1`` on this box (``http://127.0.0.1:8888/v1``), so the models
    list is ``base_url + /models`` — assembling a second ``/v1`` here is the ``…/v1/v1/models``
    bug the boot announcer once printed.
    """
    url = base_url.rstrip("/") + "/models"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "gamebuilder",
                                                   "Accept": "application/json"})
        with opener(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except Exception as exc:                                    # noqa: BLE001 - a dead endpoint is a fact, not a crash
        return ProbeResult(False, detail=f"{url} not answering: {type(exc).__name__}")
    ids = [str(m.get("id")) for m in (data.get("data") or []) if isinstance(m, dict)]
    if model in ids:
        return ProbeResult(True, ids, f"{model} ready at {url}")
    if ids:
        return ProbeResult(False, ids, f"{url} is up but serving {ids}, not '{model}'")
    return ProbeResult(False, [], f"{url} answered with an empty model list")


# --------------------------------------------------------------------------- #
# the box's state — measured from docker and the disk, never assumed
# --------------------------------------------------------------------------- #
def docker_available(runner: Callable = run_simple) -> bool:
    if shutil.which("docker") is None:
        return False
    return runner(["docker", "info"], timeout_s=20).ok


def image_present(ms: ModelServerConfig, runner: Callable = run_simple) -> bool:
    return runner(["docker", "image", "inspect", ms.image], timeout_s=20).ok


def container_state(ms: ModelServerConfig, runner: Callable = run_simple) -> str:
    """``running`` / ``stopped`` / ``absent`` — docker's own bookkeeping, not our memory."""
    res = runner(["docker", "inspect", "-f", "{{.State.Running}}", ms.container], timeout_s=20)
    if res.ok and "true" in (res.stdout or "").lower():
        return "running"
    listing = runner(["docker", "ps", "-a", "--format", "{{.Names}}"], timeout_s=20)
    if listing.ok and ms.container in (listing.stdout or "").split():
        return "stopped"
    return "absent"


def weights_present(ms: ModelServerConfig) -> bool:
    """The checkpoint is where ``start.sh`` looks for it: the HF hub cache, or ``~/models/hf``.

    A snapshot directory with a ``config.json`` is the same evidence start.sh accepts before it
    will mount the model — an empty or half-downloaded cache is not "installed".
    """
    hf_cache = Path(_env("HF_CACHE", "~/.cache/huggingface")).expanduser()
    hub = hf_cache / "hub" / f"models--{ms.model_id.replace('/', '--')}" / "snapshots"
    if hub.is_dir():
        for snap in hub.iterdir():
            if (snap / "config.json").is_file():
                return True
    alt = Path.home() / "models" / "hf" / ms.model_id.split("/")[-1]
    return (alt / "config.json").is_file()


def recipe_present(ms: ModelServerConfig) -> bool:
    return (ms.repo / "start.sh").is_file()


# --------------------------------------------------------------------------- #
# boot — the recipe's own start.sh, which is idempotent and waits for the endpoint
# --------------------------------------------------------------------------- #
def boot(ms: ModelServerConfig, base_url: str, model: str, *,
         timeout_s: float | None = None, say: Callable[[str], None] | None = None,
         runner: Callable = run_simple,
         opener: Callable = urllib.request.urlopen) -> StepResult:
    """Bring the container up and wait for the endpoint, then measure it again.

    ``start.sh`` already does the waiting (its own ``WAIT_TIMEOUT``) and exits 0 when the
    container is already running, so this is deliberately thin: run it, bound it, and verify the
    one thing that matters — the endpoint answers with the model.
    """
    if not recipe_present(ms):
        return StepResult(False, f"the recipe is not at {ms.repo} (no start.sh) — "
                                 f"`make install` clones it", state="not-installed")
    timeout_s = float(timeout_s if timeout_s is not None else ms.boot_timeout_s)
    if say:
        say(f"booting the model server: {ms.repo / 'start.sh'} (waiting up to {timeout_s:.0f}s "
            f"for {base_url} to answer)")
    res = runner([str(ms.repo / "start.sh")], cwd=ms.repo, timeout_s=timeout_s + 30)
    if not res.ok:
        tail = (res.tail(4) if hasattr(res, "tail") else "") or (res.stderr or "")[:300]
        return StepResult(False, f"start.sh exited {res.exit_code}: {tail.strip()[:240]}",
                          state="boot-failed")
    p = probe(base_url, model, opener=opener)
    if not p.up:
        return StepResult(False, f"start.sh exited 0 but {p.detail}", state="boot-failed")
    return StepResult(True, p.detail, state="running")


# --------------------------------------------------------------------------- #
# install — the expensive, opt-in path for a box that was never set up
# --------------------------------------------------------------------------- #
def install(ms: ModelServerConfig, *, say: Callable[[str], None] | None = None,
            runner: Callable = run_simple) -> StepResult:
    """Clone the recipe, build the image, pull the weights. Each step is skipped if present.

    This is the path ``make install`` takes on a fresh box and a gamebuilder boot never takes: a
    ~35 GiB checkpoint and a CUDA build are not something an interactive run should discover it
    needs mid-session. Every step measures before it acts, so a re-run after an outage resumes
    instead of re-pulling.
    """
    if not recipe_present(ms):
        if ms.repo.exists() and any(ms.repo.iterdir()):
            return StepResult(False, f"{ms.repo} exists but is not the recipe (no start.sh) — "
                                     f"move it aside or set GB_MODEL_REPO", state="install-failed")
        if say:
            say(f"cloning {ms.repo_url} → {ms.repo}")
        ms.repo.parent.mkdir(parents=True, exist_ok=True)
        res = runner(["git", "clone", "--depth", "1", ms.repo_url, str(ms.repo)],
                     timeout_s=600)
        if not res.ok:
            return StepResult(False, f"git clone failed ({res.exit_code}): "
                                     f"{(res.stderr or res.stdout or '')[:240]}",
                              state="install-failed")
    if not image_present(ms, runner):
        if say:
            say(f"building the {ms.image} image (scripts/rebuild.sh — this is the long one)")
        res = runner(["./scripts/rebuild.sh"], cwd=ms.repo, timeout_s=7200)
        if not res.ok:
            return StepResult(False, f"rebuild.sh failed ({res.exit_code}): "
                                     f"{(res.stderr or res.stdout or '')[:240]}",
                              state="install-failed")
    if not weights_present(ms):
        env = {**os.environ, "HF_HUB_DISABLE_XET": "1"}
        for mid in (ms.model_id, ms.drafter_id):
            if not mid:
                continue
            if say:
                say(f"downloading {mid} into the HF cache (hf download)")
            res = runner(["hf", "download", mid, "--max-workers", "4"],
                         timeout_s=14400, env=env)
            if not res.ok:
                return StepResult(False, f"hf download {mid} failed ({res.exit_code}): "
                                         f"{(res.stderr or res.stdout or '')[:240]}",
                                  state="install-failed")
    return StepResult(True, "the recipe, the image and the weights are on disk", state="installed")


# --------------------------------------------------------------------------- #
# the one door
# --------------------------------------------------------------------------- #
def ensure(cfg: Any, *, allow_install: bool = True, timeout_s: float | None = None,
           say: Callable[[str], None] | None = None, runner: Callable = run_simple,
           opener: Callable = urllib.request.urlopen,
           ms: ModelServerConfig | None = None) -> StepResult:
    """Make the endpoint answer with ``cfg.llm.model``, or say exactly why it cannot.

    The order is the box's own: measure first (the common case is "already running", which costs
    one HTTP GET), boot second, and install only when the box was never set up *and* the caller
    allowed it. ``allow_install=False`` is what a gamebuilder boot passes — it may bring up a
    server that is already installed, never discover a 35 GiB download mid-session; when the
    server is not installed it says so and names ``make install``.
    """
    base = str(getattr(cfg.llm, "base_url", "") or "").rstrip("/")
    model = str(getattr(cfg.llm, "model", "") or "")
    ms = ms or ModelServerConfig.from_env()

    p = probe(base, model, opener=opener)
    if p.up:
        return StepResult(True, p.detail, state="running")

    if not docker_available(runner):
        return StepResult(False, "docker is not installed or not answering — the model server is "
                                 "a container; install docker (and the NVIDIA container toolkit) "
                                 "first", state="no-docker")

    missing = [n for n, ok in (("recipe", recipe_present(ms)),
                               ("image", image_present(ms, runner)),
                               ("weights", weights_present(ms))) if not ok]
    if missing:
        # Something the server needs is missing. A boot may not discover a download mid-session.
        if not allow_install:
            return StepResult(False, f"the model server is not set up on this box (missing: "
                                     f"{', '.join(missing)}) — run `make install` (or "
                                     f"`python -m gamebuilder.install --only inference --apply`) "
                                     f"to set it up", state="not-installed")
        if say:
            say("the model server is not set up on this box — installing it now "
                "(clone → build → download; this is the expensive path)")
        inst = install(ms, say=say, runner=runner)
        if not inst.ok:
            return StepResult(False, inst.detail, state=inst.state or "install-failed")

    return boot(ms, base, model, timeout_s=timeout_s, say=say, runner=runner, opener=opener)