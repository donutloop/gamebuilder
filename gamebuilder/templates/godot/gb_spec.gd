extends Node
# GBSpec — the game's side of the invariant contract (autoload name: `GBSpec`).
#
# The loop has always been able to report "the tests pass" and "the frame looks right" while the
# *logic* was wrong, because every statement about logic was prose judged by a model. This recorder
# is what turns a rule into an instrument: the game states the facts it owns, and
# `gamebuilder/core/invariants.py` decides whether a promised rule survived a randomised playtest.
#
# The honesty rule is GBFeel's: **a fact nobody reported is `unevidenced`, never a pass**. A game
# that never calls into this recorder gets no green tick for the rules it kept silently — it gets a
# named missing measurement and the call to add.
#
# Semantics that make the checks meaningful:
#   * `report(name, value)` records the *latest* value; the harness samples every frame, so a value
#     that only changes on impact still yields a full per-frame series (that is what makes
#     `monotonic` about a score mean "never fell", not "was mentioned once").
#   * `report_list(name, values)` is the same for a collection — snake cells, entity ids — which is
#     how self-overlap becomes a falsifiable rule instead of a bug someone notices at 2 a.m.
#   * `report_state(name, state)` is how a `guarded_transition` gets a precondition to read.
#   * `event(name)` is discrete and frame-stamped, so "died without colliding" or "won without
#     eating" is a claim about an ordering, not a vibe about a screenshot.
#
# Sample call sites (all optional; each unlocks the rules that need it):
#   GBSpec.report("score", _score)                    where the score changes
#   GBSpec.report("segments", _snake.size())          where growth happens
#   GBSpec.report_list("cells", cells_as_strings)     each move, cells as "x,y"
#   GBSpec.report_state("phase", "dead")              where the game changes phase
#   GBSpec.event("died", {"reason": "wall"})          the moment it actually happens
#
# Keep the method names and `dump()` if you ship it as an autoload — the lane reads your instance
# instead of making one, exactly like `GBFeel`.

var latest: Dictionary = {}          # name -> last reported scalar
var latest_lists: Dictionary = {}    # name -> last reported Array
var latest_states: Dictionary = {}   # name -> last reported state String

var series: Dictionary = {}          # name -> [per sampled frame]
var series_lists: Dictionary = {}    # name -> [[per sampled frame]]
var series_states: Dictionary = {}   # name -> [per sampled frame]

var events: Array = []               # {name, frame, at_ms, ...payload}
var reported_any := false


func report(name: String, value) -> void:
	latest[name] = value
	reported_any = true


func report_list(name: String, values) -> void:
	var out: Array = []
	if values is Array:
		out = (values as Array).duplicate()
	else:
		out = [values]
	latest_lists[name] = out
	reported_any = true


func report_state(name: String, state: String) -> void:
	latest_states[name] = state
	reported_any = true


func event(name: String, payload: Dictionary = {}) -> void:
	var e := payload.duplicate()
	e["name"] = name
	e["frame"] = int(Engine.get_process_frames())
	e["at_ms"] = int(Time.get_ticks_msec())      # not `ms`: that key belongs to the payload
	events.append(e)
	reported_any = true


# Called by the harness once per pumped frame. "Latest value wins" is deliberate: an invariant about
# a counter that is only touched on a hit still sees the counter at every frame, which is the only
# way `monotonic` can honestly say it never fell.
func snapshot(frame: int) -> void:
	for k in latest.keys():
		if not series.has(k):
			series[k] = []
		series[k].append(latest[k])
	for k in latest_lists.keys():
		if not series_lists.has(k):
			series_lists[k] = []
		series_lists[k].append((latest_lists[k] as Array).duplicate())
	for k in latest_states.keys():
		if not series_states.has(k):
			series_states[k] = []
		series_states[k].append(latest_states[k])


func dump() -> Dictionary:
	return {"values": series, "lists": series_lists, "states": series_states,
	        "events": events, "reported": reported_any}


# Convenience for a project that prefers one call per frame over per-write calls.
func reset_for_trial() -> void:
	latest.clear(); latest_lists.clear(); latest_states.clear()
	series.clear(); series_lists.clear(); series_states.clear()
	events.clear(); reported_any = false
