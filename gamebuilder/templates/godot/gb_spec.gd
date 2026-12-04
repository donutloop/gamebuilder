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
# Sample call sites (all optional; each unlocks the rules that need it).
#
# HOW TO REACH THIS NODE — read this before you write a reporting call. The recorder is a Node at
# the project root, and the ONLY spelling that compiles in every pass is the node path:
#
#	var _spec: Node = null
#
#	func _ready() -> void:
#		_spec = get_node_or_null("/root/GBSpec")     # harness-injected, or the autoload below
#
#	func _report() -> void:
#		if _spec:
#			_spec.call("report", "score", _score)
#			_spec.call("report_list", "cells", cells_as_strings)
#			_spec.call("report_state", "phase", "dead")
#			_spec.call("event", "died", {"reason": "wall"})
#
# Why not `GBSpec.report("score", _score)`? Measured on Godot 4.7.2 arm64: a script whose only
# reporting line is the bare `GBSpec.` form dies with
# `Compile Error: Identifier not found: GBSpec` in every `--script` pass — the lint pass, the test
# lane, `godot_cli_spec` and `godot_cli_perturb` — because autoload singletons are not registered
# for GDScript compilation when the engine runs a script instead of booting the game. It compiles
# in a plain game boot, so the failure looks like a heisenbug: green when you play it, red when the
# box measures it. Fetching the node in `_ready()` (not as a field initialiser — `get_node()` with an
# absolute path outside the tree is an error) and calling it with `.call(...)` is the form that works
# in both worlds, and a null `_spec` simply means nobody is listening, which is the run's problem,
# not your script's.
#
# `godot_cli_new_project` ships this file and registers it as the `GBSpec` autoload, so the live game
# has a recorder too; the invariant and counterfactual harnesses make one themselves when the project
# has none, so a game that never adopted the contract still gets sampled (and its unreported rules
# come back `unevidenced`, never passed).
#
# Keep the method names and `dump()` if you ship it as an autoload — the lane reads your instance
# instead of making one, exactly like `GBFeel`.

# Properties that are node plumbing rather than game state: sampling them every frame would fill the
# harness-read inventory with wallpaper and hide the facts.
var SKIP_PROPS: Array = ["name", "parent", "owner", "process_mode", "process_thread_mode",
                         "physics_interpolation_mode", "auto_translate_mode", "script"]

var latest: Dictionary = {}          # name -> last reported scalar
var latest_lists: Dictionary = {}    # name -> last reported Array
var latest_states: Dictionary = {}   # name -> last reported state String

var series: Dictionary = {}          # name -> [per sampled frame]
var series_lists: Dictionary = {}    # name -> [[per sampled frame]]
var series_states: Dictionary = {}   # name -> [per sampled frame]

var events: Array = []               # {name, frame, at_ms, ...payload}
var reported_any := false

# ---- what the HARNESS read off the live node tree (not what the game chose to say) ------------------
#
# Every other number in this file is a sentence the game authored: `report("score", 999)` is as good a
# fact as the recorder can tell, and a game that mirrors a lever into an observable satisfies a causal
# claim with theatre. `observed` is different in kind — the sampler walks the live tree and reads the
# node's own property, so the value was not produced by a reporting call. Two things that buys:
#
#   * a claim can be measured in a game that never adopted the recorder contract at all (the lane still
#     gets a series, and `via` says where it came from);
#   * when the game's reported copy and the node's own value disagree, neither is believed: the judge
#     calls the observable untrustworthy and names both numbers. A lie is caught by comparing two
#     instruments, not by trusting the polite one.
#
# The key set is discovered on the first sampled frame and refreshed every `REFRESH_EVERY` frames (so a
# node spawned mid-run still gets in), bounded by MAX_OBSERVED_KEYS: an unbounded inventory of a big
# scene sampled every frame is a memory hazard on a box with no usable OOM-killer, and the cap is said
# in `dump()` rather than silently truncating.
var observed: Dictionary = {}        # "Arena/Snake.score" -> [per sampled frame], harness-read
var observed_capped := false

const MAX_OBSERVED_KEYS := 400
const REFRESH_EVERY := 30

var _probes: Array = []              # [[node, property_name, key], …] — cached so a frame is reads only
var _sample_count := 0


func sample_tree(root: Node) -> void:
	if root == null:
		return
	_sample_count += 1
	if _probes.is_empty() or _sample_count % REFRESH_EVERY == 1:
		_discover(root)
	for probe in _probes:
		var node: Object = probe[0]
		if not is_instance_valid(node):
			continue
		var key := String(probe[2])
		if not observed.has(key):
			observed[key] = []
		(observed[key] as Array).append(node.get(String(probe[1])))


func _discover(root: Node) -> void:
	var seen: Dictionary = {}
	for probe in _probes:
		seen[String(probe[2])] = true
	var stack: Array = [root]
	while stack.size() > 0:
		var node: Node = stack.pop_back()
		for child in node.get_children():
			stack.append(child)
		for info in node.get_property_list():
			var pname := String(info.get("name", ""))
			if pname == "" or pname.begins_with("_") or pname in SKIP_PROPS:
				continue
			var usage := int(info.get("usage", 0))
			if usage & (PROPERTY_USAGE_STORAGE | PROPERTY_USAGE_EDITOR) == 0:
				continue
			var value = node.get(pname)
			var t := typeof(value)
			if t != TYPE_INT and t != TYPE_FLOAT and t != TYPE_BOOL and t != TYPE_STRING:
				continue
			if t == TYPE_STRING and (String(value).length() > 48
			                          or String(value).begins_with("res://")):
				continue
			var key := _rel_path(root, node) + "." + pname
			if seen.has(key):
				continue
			if _probes.size() >= MAX_OBSERVED_KEYS:
				observed_capped = true                      # said in dump(): the inventory stopped early
				return
			seen[key] = true
			_probes.append([node, pname, key])
			if not observed.has(key):
				observed[key] = []


func _rel_path(root: Node, node: Node) -> String:
	var out := String(node.name)
	var parent: Node = node.get_parent()
	while parent != null and parent != root:
		out = String(parent.name) + "/" + out
		parent = parent.get_parent()
	return out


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
	        "events": events, "reported": reported_any,
	        # The harness-read inventory. `observed_capped` travels with it: an inventory that stopped
	        # covering nodes halfway through must never be able to answer "nothing else exists".
	        "observed": observed, "observed_capped": observed_capped}


# Convenience for a project that prefers one call per frame over per-write calls.
func reset_for_trial() -> void:
	latest.clear(); latest_lists.clear(); latest_states.clear()
	series.clear(); series_lists.clear(); series_states.clear()
	events.clear(); reported_any = false
	observed.clear(); _probes.clear(); observed_capped = false; _sample_count = 0
