extends SceneTree
# gb_specrun.gd — one engine boot that plays the scene many times, on seeded random input, and
# records what the game said about itself. The *judgement* is not here.
#
# Why the verdicts live in Python (`gamebuilder/core/invariants.py`) and the sampling lives here:
# the judgement has to be unit-testable offline and identical for the chip the model reads, the
# quality bar that refuses a commit, and the ledger that binds a sha. Duplicating the evaluator in
# GDScript would give the box two judges with two opinions — the failure this project calls
# "two voices, one fact" and refuses.
#
# So this file does exactly three things:
#   1. plays the scene N times on **seeded** schedules drawn from the project's own mapped actions
#      (`InputMap`, never a hand-written list — a game with no controls must not pass a playtest);
#   2. freezes the game's own RNG per trial (`seed()`), because a counterexample that does not
#      reproduce is an anecdote, not evidence;
#   3. samples `GBSpec` per frame and prints one `GB_RESULT` line with the raw per-trial data.
#
# Exit codes are about the *run*, never about a rule: 0 = trials were collected (a violated rule is
# still a successful measurement — the verdict is Python's to make), 1 = no scene, 4 = bad args,
# 5 = a schedule named an action the engine does not know, 6 = collected nothing, 7 = deadline.

const RESULT_PREFIX := "GB_RESULT"
const RECORDER_SCRIPT := "res://tools/gb_spec.gd"

var _scene := ""
var _spec_path := ""
var _steps_path := ""
var _actions_arg := ""
var _trials := 4
var _seed := 0
var _max_frames := 180
var _deadline := 60.0
var _sample_every := 1
var _exit := 0
var _warnings: Array = []
var _actions: Array = []


func _init() -> void:
	_parse_args()
	if _deadline > 0.0:
		var watchdog := create_timer(_deadline)
		watchdog.timeout.connect(_on_deadline)

	_scene = String(ProjectSettings.get_setting("application/run/main_scene", _scene))
	if _scene == "":
		_emit({"ok": false, "kind": "spec", "error": "no scene to play",
		       "hint": "pass scene='res://main.tscn' or set application/run/main_scene"})
		quit(1)
		return
	var path := _scene if _scene.begins_with("res://") else ("res://" + _scene.trim_prefix("/"))
	if not ResourceLoader.exists(path):
		var hint := "godot_cli_scene can create it; godot_cli_validate explains a script that errors in _ready"
		_emit({"ok": false, "kind": "spec", "error": "scene not found", "scene": _scene,
		       "hint": hint})
		quit(1)
		return

	_actions = _pick_actions()
	if _actions.is_empty():
		_warnings.append("the project maps no input actions at all: every input-dependent rule is unmeasurable until [input] exists")

	var fixed := _load_steps()
	var trials: Array = []
	var recorder_present := false
	for t in range(maxi(1, _trials)):
		var schedule := fixed if (t == 0 and not fixed.is_empty()) else _random_schedule(t)
		var one: Dictionary = await _play_trial(t, schedule)
		if bool(one.get("recorder", false)):
			recorder_present = true
		trials.append(one)
		if _exit == 7:
			break

	var facts := {
		"ok": _exit != 6 and _exit != 7,
		"kind": "spec",
		"scene": _scene,
		"spec": _spec_path,
		"seed": _seed,
		"trials_requested": maxi(1, _trials),
		"trials": trials,
		"actions": _actions,
		"instrumented": recorder_present,
		"warnings": _warnings,
	}
	_emit(facts)
	quit(_exit)


func _on_deadline() -> void:
	_emit({"ok": false, "kind": "spec", "error": "spec run timed out", "trials_requested": _trials,
	       "hint": "lower frames/trials, or the scene hangs on _ready (an await that never resumes)"})
	quit(7)


func _parse_args() -> void:
	for arg in OS.get_cmdline_user_args():
		var s := String(arg)
		if s.begins_with("--scene="):
			_scene = s.substr(8)
		elif s.begins_with("--spec="):
			_spec_path = s.substr(7)
		elif s.begins_with("--steps="):
			_steps_path = s.substr(8)
		elif s.begins_with("--actions="):
			_actions_arg = s.substr(10)
		elif s.begins_with("--trials="):
			_trials = int(s.substr(9))
		elif s.begins_with("--seed="):
			_seed = int(s.substr(7))
		elif s.begins_with("--frames="):
			_max_frames = int(s.substr(9))
		elif s.begins_with("--sample-every="):
			_sample_every = maxi(1, int(s.substr(15)))
		elif s.begins_with("--deadline="):
			_deadline = float(s.substr(11))


func _pick_actions() -> Array:
	# The engine's own InputMap is the only honest source: a hard-coded pool would test a game the
	# author imagined instead of the one on disk. `ui_*` is filtered because arrow/Enter are the
	# editor's, not the game's.
	var pool: Array = []
	if _actions_arg != "":
		for a in _actions_arg.split(","):
			var name := String(a).strip_edges()
			if name != "" and InputMap.has_action(name):
				pool.append(name)
	if pool.is_empty():
		for a in InputMap.get_actions():
			var name := String(a)
			if name.begins_with("ui_") or name.begins_with("builtin_"):
				continue
			pool.append(name)
	pool.sort()
	return pool


func _load_steps() -> Array:
	if _steps_path == "":
		return []
	var p := _steps_path
	if not (p.begins_with("res://") or p.begins_with("user://")):
		p = "res://" + p.trim_prefix("/")
	if not FileAccess.file_exists(p):
		_exit = 4
		_warnings.append("steps file %s does not exist" % p)
		return []
	var parsed: Variant = JSON.parse_string(FileAccess.get_file_as_string(p))
	if typeof(parsed) != TYPE_ARRAY:
		_exit = 4
		_warnings.append("steps file %s is not a JSON array of {action, frame, press}" % p)
		return []
	return parsed as Array


# A seeded schedule of taps: press, hold a couple of frames, release. Deterministic per
# (seed, trial) so a falsification names an input sequence someone can replay.
func _random_schedule(trial: int) -> Array:
	var rng := RandomNumberGenerator.new()
	rng.seed = _seed * 1000003 + trial
	var out: Array = []
	if _actions.is_empty():
		return out
	var taps: int = clampi(int(_max_frames / 12.0), 3, 14)
	var f := rng.randi_range(2, 6)
	for i in range(taps):
		var action := String(_actions[rng.randi_range(0, _actions.size() - 1)])
		out.append({"action": action, "frame": f, "press": true, "tap": i})
		out.append({"action": action, "frame": f + rng.randi_range(1, 3), "press": false, "tap": i})
		f += rng.randi_range(4, 10)
		if f >= _max_frames - 2:
			break
	return out


func _play_trial(trial: int, schedule: Array) -> Dictionary:
	# The game's own randomness is frozen per trial: `seed()` sets the global RNG, so a counterexample
	# reproduces instead of evaporating under the first rerun.
	seed(_seed * 1000003 + trial)
	var packed: PackedScene = ResourceLoader.load(_scene if _scene.begins_with("res://")
	                                              else ("res://" + _scene.trim_prefix("/")), "",
	                                              ResourceLoader.CACHE_MODE_REUSE) as PackedScene
	if packed == null:
		_warnings.append("scene %s did not load in trial %d" % [_scene, trial])
		return {"trial": trial, "loaded": false, "schedule": schedule, "samples": {}}

	var recorder := _make_recorder()
	get_root().add_child(recorder)
	if recorder.has_method("reset_for_trial"):
		recorder.reset_for_trial()

	var game: Node = packed.instantiate(PackedScene.GEN_EDIT_STATE_INSTANCE)
	game.name = "GBSpecTrial%d" % trial
	get_root().add_child(game)
	await process_frame                                    # let _ready/_enter_tree run

	var pressed: Array = []
	for f in range(maxi(1, _max_frames)):
		for s in schedule:
			var step: Dictionary = s as Dictionary
			if int(step.get("frame", -1)) == f:
				var action := String(step.get("action", ""))
				if bool(step.get("press", true)):
					_press(action, f, pressed)
				else:
					_release(action)
		await process_frame
		if recorder.has_method("snapshot") and f % _sample_every == 0:
			recorder.snapshot(f)
			# The harness reads the live node tree itself. Why both samplers exist: `snapshot` records
			# what the game chose to say, and a game that mirrors a lever into an observable satisfies a
			# claim with theatre. A value read off the node was not authored by a reporting call, so the
			# judge can prefer it — and can refuse to believe either when the two disagree.
			if recorder.has_method("sample_tree"):
				recorder.sample_tree(game)

	var data: Dictionary = {}
	if recorder.has_method("dump"):
		data = recorder.dump()
	var reported: bool = bool(data.get("reported", false))
	if not reported:
		_warnings.append("trial %d: the game reported nothing to GBSpec, so every rule about its state is unevidenced, not passed" % trial)

	# The node names are read out of the **running** tree, not out of the .tscn. That distinction is
	# the whole reason: a game that builds its Arena/Snake/HUD in `_ready()` has those nodes and a
	# static scan cannot see them, which is how a boot test came to fail on a game that worked.
	var node_names: Array = []
	var stack: Array = [game]
	while not stack.is_empty():
		var n: Node = stack.pop_back()
		if n != null:
			node_names.append(String(n.name))
			for c in n.get_children():
				stack.append(c)

	# Global input state and global node state leak across trials otherwise: an action left pressed
	# would make trial 2 a game of ping-pong with trial 1's keystrokes.
	for action in pressed:
		Input.action_release(String(action))
	get_root().remove_child(game)
	game.free()
	get_root().remove_child(recorder)
	recorder.free()

	return {
		"trial": trial,
		"loaded": true,
		"schedule": schedule,
		"frames": maxi(1, _max_frames),
		"recorder": reported,
		"nodes": node_names,
		"values": data.get("values", {}),
		"lists": data.get("lists", {}),
		"states": data.get("states", {}),
		"events": data.get("events", []),
		# Separate from `values` for the same reason the perturb lane keeps them apart: one bag is the
		# game's account of itself, the other is the harness reading the node. Merged, a reporting call
		# could overwrite an instrument, and the disagreement is the thing worth detecting.
		"observed": data.get("observed", {}),
		"observed_capped": bool(data.get("observed_capped", false)),
	}


var _missing_seen: Dictionary = {}


func _press(action: String, frame: int, pressed: Array) -> void:
	if action == "":
		return
	if not InputMap.has_action(action):
		# An unmapped action in a schedule means the rule was written against controls the game does
		# not have — which would otherwise "pass" by never firing.
		if not _missing_seen.has(action):
			_missing_seen[action] = true
			_warnings.append("schedule pressed %s, which project.godot does not map" % action)
		_exit = maxi(_exit, 5)
		return
	Input.action_press(action)
	pressed.append(action)


func _release(action: String) -> void:
	if action != "" and InputMap.has_action(action):
		Input.action_release(action)


func _make_recorder() -> Node:
	# A project that ships GBSpec as an autoload wins — the same instrumentation then serves the
	# live game and this run, exactly like GBFeel. Otherwise the harness makes one, so a project that
	# never adopted the contract still gets sampled (and its unreported rules come back unevidenced).
	var existing := get_root().get_node_or_null("GBSpec")
	if existing != null and existing.has_method("report"):
		return existing
	var node := Node.new()
	node.name = "GBSpec"
	var src: GDScript = ResourceLoader.load(RECORDER_SCRIPT, "", ResourceLoader.CACHE_MODE_REUSE) as GDScript
	if src == null:
		_warnings.append("recorder %s is not available; the lane still runs and reports the gap"
		                 % RECORDER_SCRIPT)
		return node
	node.set_script(src)
	return node


func _emit(payload: Dictionary) -> void:
	print("%s %s" % [RESULT_PREFIX, JSON.stringify(payload)])
