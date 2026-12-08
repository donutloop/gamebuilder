extends SceneTree
# gamebuilder eval lane — runs a GDScript snippet inside the real project and prints the value.
#
# WHY THIS EXISTS. Before this lane, the only way to ask a question of the running game was to
# write a `tests/test_*.gd` file, run the whole suite, and read a tally. "What does
# Score.new().double() return when value is 3?", "is InputMap.has_action('jump')?", "how many
# children does the main scene actually get after 30 frames?" are one-line questions, and paying a
# full test cycle for each is why agents guess instead of checking — a guessed fact about runtime
# behaviour is exactly the fiction this harness is built to prevent.
#
# This file is a *template*: `godot_cli_eval` copies it to `tools/gb_eval_gen.gd`, substitutes the
# constants and the snippet, and runs it headless. The snippet is written to disk rather than
# `eval`ed from a string so that a runtime error names `res://tools/gb_eval_gen.gd:<line>` — and
# the CLI maps that back to the agent's own line number with GB_SOURCE_OFFSET below.
#
# The timer matters: GDScript cannot catch a runtime error, and a SceneTree script whose `_init`
# aborts before `quit()` runs forever. Without this the pass would sit on the GPU seat until the
# wall-clock kill; with it, a broken snippet costs seconds and says so.

const GB_SOURCE_OFFSET := 0
const GB_SCENE := ""
const GB_FRAMES := 0
const GB_TIMEOUT := 20.0
const RESULT_PREFIX := "GB_RESULT"

var _done := false


func _init() -> void:
	var watchdog := create_timer(GB_TIMEOUT)
	watchdog.timeout.connect(_on_timeout)
	if GB_SCENE != "":
		var res: PackedScene = load(GB_SCENE)
		if res == null:
			printerr("GB_EVAL: cannot load scene " + GB_SCENE + " — fix it or drop --scene")
			quit(2)
			return
		root.add_child(res.instantiate())
	for i in maxi(0, GB_FRAMES):
		await process_frame
	# The snippet is awaited, not merely called: the commonest thing a model writes to observe the
	# game is `await tree.process_frame` to pump frames, and calling an async function without
	# `await` is a script error in Godot 4 — it aborts `_init` before `quit()`, so the watchdog then
	# spends the whole GB_TIMEOUT on the one GPU seat and reports "the snippet never returned" for a
	# snippet that was fine. Measured on 4.7.2 arm64: `SCRIPT ERROR: Trying to call an async function
	# without "await"` at the `_gb_call()` line, then a 30 s seat hold.
	var value: Variant = await _gb_call()
	_done = true
	print("%s %s" % [RESULT_PREFIX, JSON.stringify({"eval": {"value": str(value),
		"type": type_string(typeof(value)), "scene": GB_SCENE, "frames": GB_FRAMES}})])
	quit(0)


func _on_timeout() -> void:
	if _done:
		return
	printerr("GB_EVAL: the snippet never returned (possible infinite loop, or it awaited " +
			 "something that never happens). GB_TIMEOUT is %.1f s; the snippet's own source is " %
			 GB_TIMEOUT + "tools/gb_eval_gen.gd")
	quit(3)


func _gb_call() -> Variant:
	# The snippet may or may not define _gb_user(); calling it directly would be a parse-time
	# "function not found in base self" error, so it is looked up instead. The lookup result is
	# awaited: when the snippet contains `await` it is a coroutine, and `call()` on a coroutine
	# without `await` is the "Trying to call an async function without await" script error above.
	# `await call(...)` resumes the coroutine and is a no-op for a synchronous snippet.
	if has_method("_gb_user"):
		return await call("_gb_user")
	return null


func _gb_user() -> Variant:
	# __GB_USER_CODE__
	return null



func get_tree() -> SceneTree:
	# The snippet is written by a model that is used to Node scripts, where `get_tree()` is *the* idiom
	# for the tree. This file extends SceneTree, so the tree is `self` and the idiom does not exist —
	# a fact AGENTS.md already records and which still cost five role sessions on one live run: every
	# `var root := get_tree().root` failed with "Invalid call. Nonexistent function 'get_tree'", twice
	# in a row halted the session, and the operator killed a 26-hour build with nothing shipped.
	# Serving the idiom is cheaper than teaching it one model at a time (and the hint in
	# `GodotCLI._eval_hint` remains for the errors this cannot absorb). Appended after the snippet, so
	# the line numbers the CLI maps back to the agent's own source are untouched.
	return self
