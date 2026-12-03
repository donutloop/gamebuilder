"""Composition root: config → jail → watchdog → tools → agent, from a bare directory.

This is what makes `gamebuilder` usable with no configuration step. Point it at a folder
and it decides: which engine lives there, which toolchains exist, which tools to advertise,
what the memory floor is, where docs and logs go — then hands you a running agent.

Deliberately the only place that knows about all the parts. The REPL, the batch runner and
the tests all construct the same object, so "works in the shell" and "works in CI" are the
same statement.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .caps import Caps
from .config import AppConfig, load_config
from .core.agent import Agent
from .core.circuit import CircuitBreaker, Policy
from .core.evidence import LEDGER_FILE, EvidenceLedger
from .core.context import ContextManager
from .core.journal import Journal
from .core.session import Session
from .core.roadmap import Roadmap
from .core.session import Session
from .detect import DetectedWorkspace, detect
from .llm.client import LLMClient
from .llm.tokens import TokenEstimator
from .mcp.client import MCPManager, load_server_specs
from .safety.guard import Guard, Tier
from .safety.gpu import GATE as GPU_GATE
from .safety.sandbox import WorkspaceJail
from .safety.watchdog import MemoryWatchdog
from .tools import blender_cli, docs as docs_tools, fs, git_manager, godot_cli, roadmap as roadmap_tools, shell, vision as vision_tools
from .tools.base import ToolRegistry
from .util.term import Theme, make_theme

log = logging.getLogger("gamebuilder.harness")


@dataclass
class Harness:
    cfg: AppConfig
    jail: WorkspaceJail
    wd: MemoryWatchdog
    caps: Caps
    guard: Guard
    journal: Journal
    registry: ToolRegistry
    session: Session
    client: LLMClient
    est: TokenEstimator
    ctx: ContextManager
    breaker: CircuitBreaker
    agent: Agent
    detected: DetectedWorkspace
    mcp: MCPManager | None = None
    engine: str = "auto"
    theme: Theme = field(default_factory=Theme)
    # Held for the supervisor: the autopilot pushes verified commits through this lane and never
    # through a tool call the model can make.
    git: git_manager.GitManager | None = None
    roadmap: Roadmap | None = None

    # ------------------------------------------------------------- factories
    @classmethod
    def build(cls, workspace: str | Path | None = None, brief: str = "",
              config_file: str | Path | None = None, resume: str | None = None,
              yes: bool = False, engine: str = "auto", mcp_enabled: bool = True,
              approve: Callable[[str, dict, Tier], bool] | None = None,
              on_event: Callable | None = None, theme: Theme | None = None,
              roadmap: Roadmap | None = None, read_only: bool = False) -> "Harness":
        """`read_only=True` is the operator-screen build: no directories created, no documents
        seeded, no engine booted to read a version, no session header written. A screen that
        manufactures its own subject is the failure AGENTS.md rule 8 names, and a screen that
        refreshes every two seconds must not be a stealth engine pass either — both are defaults
        here rather than caller discipline, because the caller that forgets is the operator."""
        ws = Path(workspace or os.getcwd()).expanduser().resolve()
        cfg = load_config(workspace=ws, config_file=config_file)
        if not read_only:
            cfg.ensure_dirs()
        if yes:
            cfg.safety.auto_approve = True

        detected = detect(ws)
        theme = theme or make_theme()

        jail = WorkspaceJail(ws, cfg.safety.deny_write_globs)
        guard = Guard(extra_deny=tuple(cfg.safety.extra_deny),
                      allow_shell=cfg.safety.allow_shell,
                      allow_push=cfg.safety.allow_push,
                      require_approval_for_heavy=cfg.safety.require_approval_for_heavy)

        def _on_critical(sample) -> None:
            log.warning("memory CRITICAL (%.1f GiB) — pausing heavy work, requesting compaction",
                        sample.available_gib)

        wd = MemoryWatchdog.from_cfg(cfg.host, on_critical=_on_critical)
        wd.start()

        caps = Caps(cfg, ws).refresh(spawn=not read_only)
        journal = Journal(cfg, jail, create=not read_only)
        est = TokenEstimator(cfg.ctx.chars_per_token)
        client = LLMClient(cfg.llm, est, gate=wd)

        registry = ToolRegistry()
        engine = cls._resolve_engine(engine, detected, caps)

        ft = fs.FileTools(jail, cfg, journal)
        registry.extend(fs.specs(ft))
        dt = docs_tools.DocTools(journal, wd, caps, cfg)
        mt = docs_tools.MemoryTools(wd, cfg)
        registry.extend(docs_tools.specs(dt, mt))
        st = shell.ShellTools(cfg, caps, jail, wd, guard)
        registry.extend(shell.specs(st))

        gm = git_manager.GitManager(cfg, caps, jail, guard, journal)
        registry.extend(git_manager.specs(gm))

        # The feature ledger: shared object, so a session's `roadmap_add` is immediately visible
        # to the supervisor that picked the session's feature in the first place.
        ledger = roadmap or Roadmap(cfg.paths.artifacts_dir / "roadmap.json",
                                   cfg.paths.docs_dir / "ROADMAP.md",
                                   max_attempts=cfg.autopilot.max_feature_attempts,
                                   repair_on_corrupt=not read_only)
        registry.extend(roadmap_tools.specs(roadmap_tools.RoadmapTools(ledger, engine)))

        mcp: MCPManager | None = None
        if mcp_enabled:
            try:
                specs = load_server_specs(ws, trusted=bool(os.environ.get("GAMERBUILDER_TRUST_PROJECT")))
                mcp = MCPManager(specs) if specs else None
            except Exception:                                     # noqa: BLE001
                log.exception("mcp config load failed; continuing on the batch lanes")

        if engine in ("godot", "auto") and (caps.have("godot") or detected.has("godot")):
            gc = godot_cli.GodotCLI(cfg, caps, jail, wd, guard, journal)
            registry.extend(godot_cli.specs(gc))
        bl = blender_cli.BlenderCLI(cfg, caps, jail, wd, guard, journal, mcp=mcp)
        registry.extend(blender_cli.specs(bl))

        # Registered unconditionally, refusing at call time: the tool catalogue the model sees must
        # not change between turns just because the endpoint flickered.
        vt = vision_tools.VisionTools(cfg, caps, jail, wd, guard, journal)
        registry.extend(vision_tools.specs(vt))

        # The AAA lane: the look target and the asset budget. Registered unconditionally so the
        # designer can author a target before a single asset exists, and so `assets_audit` costs
        # nothing (no engine, no GPU seat) — an agent that can ask cheap, asks.
        from .tools import art as art_tools
        at = art_tools.ArtTools(cfg, jail, wd)
        registry.extend(art_tools.specs(at))

        # The architecture lane: the module contract, its four-gate review, and the drift between
        # the document and the bytes. Registered unconditionally like the art lane — it is an
        # offline read over `.gamebuilder/architecture.json` plus `godot_project.scan_project`, so
        # it costs no engine, no GPU seat and no completion, which is exactly why a role will use it.
        from .tools import arch as arch_tools
        arch_lane = arch_tools.ArchTools(cfg, jail, wd)
        registry.extend(arch_tools.specs(arch_lane))

        # The decision register: one accepted ADR before the code it decides about. Registered with
        # the contract it belongs to — `adr_status` is an offline read of a folder of small JSON, and
        # `adr_write` is the engineer's own door. The *gate* is not a tool: it is enforced by the
        # agent before the write is dispatched, so nobody can author their way past it.
        from .tools import adr as adr_tools
        adr_lane = adr_tools.AdrTools(cfg, jail, wd, workspace=workspace)
        registry.extend(adr_tools.specs(adr_lane))

        # The open asset toolbox (50k+ open-licence models/sprites/materials/audio). Registered
        # unconditionally like the vision lane: reachability is not a toolchain install, so a DNS blip
        # must reach the model as a classified fault with the fix in the hint, not as
        # `[unavailable] run the installer` — installing nothing fixes a network.
        from .tools import library as library_tools
        lib = library_tools.AssetLibraryTools(cfg, jail, journal)
        registry.extend(library_tools.specs(lib))

        session = cls._open_session(cfg, resume, brief, engine, create=not read_only)
        ctx = ContextManager(cfg, est, journal=journal, client=client)
        breaker = CircuitBreaker(journal=journal,
                                 policy=Policy(max_turns=int(os.environ.get("GB_MAX_TURNS", "0") or 0)))
        agent = Agent(cfg, client, registry, caps, jail, guard, wd, journal, session, est, ctx,
                      breaker, engine=engine, detected=detected, mcp=mcp,
                      approve=approve, on_event=on_event)
        agent.auto_approve = cfg.safety.auto_approve
        # The agent writes its own receipts: the ledger is appended by the lane that ran the pass,
        # never by whoever later wants the commit (core/evidence.py).
        agent.ledger = EvidenceLedger(cfg.paths.artifacts_dir / LEDGER_FILE)
        if not read_only:                                 # a reader does not prepare a workspace
            agent.prepare(brief)
            if not session.entries:
                session.header(brief[:80] or "gamebuilder session", cfg.llm.model, brief, engine)

        return cls(cfg=cfg, jail=jail, wd=wd, caps=caps, guard=guard, journal=journal,
                   registry=registry, session=session, client=client, est=est, ctx=ctx,
                   breaker=breaker, agent=agent, detected=detected, mcp=mcp, engine=engine,
                   theme=theme, git=gm, roadmap=ledger)

    # ------------------------------------------------------------------ impl
    @staticmethod
    def _resolve_engine(engine: str, detected: DetectedWorkspace, caps: Caps) -> str:
        """Zero-config engine choice: the tree decides unless the operator overrode it."""
        if engine not in ("auto", ""):
            return engine
        if detected.engines:
            p = detected.primary()
            if p is not None:
                return p.engine
        return "godot" if caps.have("godot") else "auto"

    @staticmethod
    def _open_session(cfg: AppConfig, resume: str | None, brief: str, engine: str,
                      *, create: bool = True) -> Session:
        d = cfg.paths.sessions_dir
        if create:
            d.mkdir(parents=True, exist_ok=True)
        if resume:
            cand = Path(resume) if str(resume).endswith(".jsonl") else d / f"{resume}.jsonl"
            if cand.is_file():
                return Session(cand, create=create)
            if resume == "last":
                files = sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
                if files:
                    return Session(files[0], create=create)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        slug = "".join(c if c.isalnum() else "-" for c in (brief or "session")[:28]).strip("-")
        return Session(d / f"{stamp}-{slug or 'session'}-{uuid.uuid4().hex[:4]}.jsonl",
                       create=create)

    # ------------------------------------------------------------------ ops
    def connect_mcp(self) -> dict[str, str]:
        return self.mcp.connect_all() if self.mcp else {}

    def shutdown(self) -> None:
        try:
            if self.mcp:
                self.mcp.shutdown()
        except Exception:                                   # noqa: BLE001
            pass
        try:
            self.wd.stop()
        except Exception:                                   # noqa: BLE001
            pass
        try:
            self.client.close()
        except Exception:                                   # noqa: BLE001
            pass

    def utilisation(self) -> tuple[float, int, str]:
        msgs = self.agent.messages_for_request()
        return self.ctx.utilisation(msgs, self.registry.schemas(),
                                    self.client.est.last_prompt_tokens or None)

    def status_snapshot(self) -> dict[str, Any]:
        s = self.wd.sample(force=True)
        gpu, gpu_note = self.wd.gpu()
        pct, tokens, src = self.utilisation()
        return {"engine": self.engine, "workspace": str(self.cfg.paths.workspace),
                "model": self.cfg.llm.model, "endpoint": self.cfg.llm.base_url,
                "available_gib": s.available_gib, "total_gib": s.total_gib,
                "level": s.level.label(), "paused": self.wd.paused,
                # the two thresholds that *produced* that level, and separately the low-water mark
                # observed this session — one word for two numbers read as "WARN at 10.6" when the
                # policy says 10.0
                "low_water_gib": self.wd.low_water_gib,
                "warn_gib": self.wd.warn_gib, "critical_gib": self.wd.critical_gib,
                "gpu_util": gpu, "gpu_note": gpu_note,
                # "is it stuck, or is it waiting for the device?" has to be answerable from one screen
                "gpu_holder": GPU_GATE.holder(), "gpu_waits": GPU_GATE.snapshot()["waits"],
                "ctx_pct": pct, "ctx_tokens": tokens, "ctx_source": src,
                "context_limit": self.cfg.llm.context_tokens,
                "tools": len(self.registry.names()),
                "milestones": len(self.session.milestones()),
                "turns": self.session.stats()["active"],
                "compactions": len(self.session.compactions()),
                "assets": self.journal.asset_count(),
                "gdd": self.journal.gdd.is_file(),
                "halted": self.breaker.halt.halted,
                "session": self.session.id,
                "caps": {c.name: c.present for c in self.caps.all()}}

    def describe_tools(self) -> list[dict[str, Any]]:
        rows = []
        for name in self.registry.names():
            s = self.registry.get(name)
            if s is None:
                continue
            blocked = [c for c in s.requires if not self.caps.have(c)]
            rows.append({"name": s.name, "tier": s.tier.name, "category": s.category,
                         "available": not blocked, "needs": blocked,
                         "description": s.description.strip()})
        return rows
