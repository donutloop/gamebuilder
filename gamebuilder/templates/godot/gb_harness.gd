extends SceneTree
# gamebuilder in-engine harness — run by `godot_cli_test|profile|screenshot`.
#
# Modes (flag passed after `--`):
#   (default)     run res://tests/test_*.gd   -> prints `GB_RESULT {json}` tally, exit 1 on failure
#   --profile     sample Performance monitors -> prints `GB_RESULT {monitors}`
#   --screenshot  boot a scene, save a PNG    -> for the multimodal art-review pass
#
# Pass/fail has two independent sources, deliberately: (1) GB.expect_* assertions
# recorded on the reporter node below, and (2) any SCRIPT ERROR / USER ERROR the engine
# itself emits during the pass. A test that quietly does nothing cannot pass, because
# total==0 exits 3 and the CLI treats "no tally" as a failure.

const TEST_DIRS: Array[String] = ["res://tests", "res://test"]
const RESULT_PREFIX := "GB_RESULT"

var _mode: String = "test"
var _suite: String = ""
var _only: String = ""
var _out_path: String = ""
var _scene: String = ""
var _frames: int = 30
var _seconds: float = 2.0
var _res := Vector2i(1280, 720)
var _exit_code: int = 0
var _reporter: Node = null
var _deadline: float = 0.0
var _finished := false


func _init() -> void:
	_parse_args()
	# A GDScript runtime error aborts `_init` and a SceneTree script that never reaches quit()
	# runs forever — holding the GPU seat until the wall-clock kill. The deadline turns that
	# (minutes of a wedged box) into a named failure in seconds.
	if _deadline > 0.0:
		var watchdog := create_timer(_deadline)
		watchdog.timeout.connect(_on_deadline)
	match _mode:
		"profile":
			await _run_profile()
		"screenshot":
			await _run_screenshot()
		_:
			await _run_tests()
	_finished = true
	quit(_exit_code)


func _on_deadline() -> void:
	if _finished:
		return
	printerr("GB_HARNESS: the %s pass never finished within %.0fs — a test looped forever, " % [_mode, _deadline] +
			 "awaited something that never arrives, or the engine wedged. No GB_RESULT was " +
			 "produced, so this is a failure, not a pass.")
	quit(4)


func _parse_args() -> void:
	var args: PackedStringArray = OS.get_cmdline_user_args()
	for a_v in args:
		var a := String(a_v)
		match a:
			"--profile":
				_mode = "profile"
			"--screenshot":
				_mode = "screenshot"
			"--test":
				_mode = "test"
		if a.begins_with("--suite="):
			_suite = a.trim_prefix("--suite=")
		elif a.begins_with("--only="):
			_only = a.trim_prefix("--only=")
		elif a.begins_with("--out="):
			_out_path = a.trim_prefix("--out=")
		elif a.begins_with("--scene="):
			_scene = a.trim_prefix("--scene=")
		elif a.begins_with("--frames="):
			_frames = int(a.trim_prefix("--frames="))
		elif a.begins_with("--seconds="):
			_seconds = float(a.trim_prefix("--seconds="))
		elif a.begins_with("--deadline="):
			_deadline = float(a.trim_prefix("--deadline="))
		elif a.begins_with("--resolution="):
			var parts: PackedStringArray = a.trim_prefix("--resolution=").split("x")
			if parts.size() == 2:
				_res = Vector2i(int(parts[0]), int(parts[1]))


func _attach_reporter() -> void:
	_reporter = Node.new()
	_reporter.name = "GBReporter"
	_reporter.set_meta("failures", [])
	root.add_child(_reporter)
	# `record_failure` is called by gb_assert.gd through the SceneTree root.
	_reporter.set_script(_reporter_script())


func _reporter_script() -> Script:
	var src := GDScript.new()
	src.source_code = """extends Node
var failures: Array = []
func record_failure(msg: String) -> void:
\tfailures.append(msg)
func failure_count() -> int:
\treturn failures.size()
"""
	src.reload()
	return src


func _failure_count() -> int:
	if _reporter == null:
		return 0
	return int(_reporter.call("failure_count"))


# --------------------------------------------------------------------------- tests
func _discover_tests() -> Array[String]:
	var found: Array[String] = []
	for dir_path in TEST_DIRS:
		var dir := DirAccess.open(dir_path)
		if dir == null:
			continue
		dir.list_dir_begin()
		var name := dir.get_next()
		while name != "":
			if not dir.current_is_dir() and name.begins_with("test_") and name.ends_with(".gd"):
				found.append(dir_path.path_join(name))
			name = dir.get_next()
		dir.list_dir_end()
	found.sort()
	return found


func _run_tests() -> void:
	_attach_reporter()
	var files := _discover_tests()
	var total := 0
	var failed := 0
	var failures: Array = []

	for path in files:
		if _suite != "" and not path.contains(_suite):
			continue
		var scr: Script = load(path)
		if scr == null:
			failed += 1
			total += 1
			failures.append({"name": path, "message": "script failed to load (fix the parse error)"})
			continue
		var inst = scr.new()
		if inst == null:
			failed += 1
			total += 1
			failures.append({"name": path,
							 "message": "must extend RefCounted or Node so it can be instantiated"})
			continue
		if inst.has_method("before_all"):
			inst.call("before_all")
		await process_frame

		var methods: Array[String] = []
		for m in inst.get_method_list():
			var n: String = String(m["name"])
			if n.begins_with("test_") and not methods.has(n):
				methods.append(n)
		methods.sort()

		for m in methods:
			if _only != "" and not (path.contains(_only) or m.contains(_only)):
				continue
			total += 1
			var before := _failure_count()
			if inst.has_method("before_each"):
				inst.call("before_each")
			if not inst.has_method(m):
				failed += 1
				continue
			inst.call(m)
			await process_frame
			await process_frame
			if _failure_count() > before:
				failed += 1
				var new_msgs: Array = []
				for f in _reporter.failures.slice(before, _reporter.failures.size()):
					new_msgs.append(String(f))
				failures.append({"name": "%s::%s" % [_rel(path), m],
								"message": " | ".join(new_msgs)})
			if inst.has_method("after_each"):
				inst.call("after_each")

		if inst.has_method("after_all"):
			inst.call("after_all")
		if inst is Node and is_instance_valid(inst) and not inst.is_queued_for_deletion():
			inst.free()

	var payload := {"tests": {"total": total, "passed": total - failed, "failed": failed,
							"failures": failures}}
	print("%s %s" % [RESULT_PREFIX, JSON.stringify(payload)])
	if total == 0:
		print("GB_HARNESS: found no tests under %s — a green run with zero tests is not a pass"
			  % [TEST_DIRS])
		_exit_code = 3
	elif failed > 0:
		_exit_code = 1


func _rel(p: String) -> String:
	return p.trim_prefix("res://")


# ----------------------------------------------------------------------- profile
func _run_profile() -> void:
	if _scene != "":
		var res = load(_scene)
		if res != null:
			root.add_child(res.instantiate())
	var samples := 0
	# Per-frame samples, not just an average: an average frame time hides the hitch, and a
	# hitch every 20 frames is exactly what a player calls "the game feels bad". The CLI's perf
	# budgets are asserted against p95/max as well as the mean for that reason.
	var frames_ms: Array[float] = []
	var last := Time.get_ticks_usec()
	var t0 := Time.get_ticks_msec()
	while Time.get_ticks_msec() - t0 < int(_seconds * 1000.0):
		await process_frame
		var now := Time.get_ticks_usec()
		frames_ms.append((now - last) / 1000.0)
		last = now
		samples += 1

	var stats := {}
	if not frames_ms.is_empty():
		var sorted_frames := frames_ms.duplicate()
		sorted_frames.sort()
		var total := 0.0
		for f in frames_ms:
			total += f
		stats = {"count": frames_ms.size(),
			"avg": total / frames_ms.size(),
			"p50": sorted_frames[int(sorted_frames.size() * 0.50)],
			"p95": sorted_frames[mini(sorted_frames.size() - 1, int(sorted_frames.size() * 0.95))],
			"p99": sorted_frames[mini(sorted_frames.size() - 1, int(sorted_frames.size() * 0.99))],
			"max": sorted_frames[sorted_frames.size() - 1]}

	var monitors := {}
	var wanted := ["TIME_FPS", "TIME_PROCESS", "TIME_PHYSICAL_PROCESS", "OBJECT_COUNT",
		"RENDER_TOTAL_PRIMITIVES", "RENDER_TOTAL_DRAW_CALLS_IN_FRAME",
		"RENDER_TOTAL_SETUP_CALLS_IN_FRAME", "MEMORY_STATIC", "MEMORY_DYNAMIC",
		"SCRIPT_MEMORY_STATIC", "NODE_COUNT"]
	for cname_v in wanted:
		var cname := String(cname_v)
		if not ClassDB.class_has_integer_constant("Performance", cname):
			continue
		var id: int = ClassDB.class_get_integer_constant("Performance", cname)
		var val: float = Performance.get_monitor(id)
		if val >= 0.0:
			monitors[cname] = val
			# Stable aliases the CLI's perf budgets are written against.
			match cname:
				"TIME_FPS":
					monitors["Fps"] = val
					if val > 0.0:
						monitors["FrameTime"] = 1000.0 / val
				"RENDER_TOTAL_PRIMITIVES":
					monitors["DrawCallsPrimitives"] = val
				"RENDER_TOTAL_DRAW_CALLS_IN_FRAME":
					monitors["DrawCalls"] = val
				"OBJECT_COUNT":
					monitors["ObjectCount"] = val
				"MEMORY_STATIC":
					monitors["StaticMemory"] = val
	if stats.has("p95"):
		# The budget names a p95 in milliseconds; headless has no vsync, so these are only
		# comparable with the `gl=true` (xvfb) run — the CLI says so when they are not.
		monitors["FrameTimeP95"] = float(stats["p95"])
		monitors["FrameTimeMax"] = float(stats["max"])
	var where := " (xvfb/GL run)" if DisplayServer.get_name() != "headless" else ""
	var note := "samples=%d over %.1fs%s (headless: GPU counters may read 0 without a renderer, " % [samples, _seconds, where]
	note += "and frame times are uncapped without a display)"
	print("%s %s" % [RESULT_PREFIX, JSON.stringify({"monitors": monitors, "frame_ms": stats,
		"note": note})])


# -------------------------------------------------------------------- screenshot
func _run_screenshot() -> void:
	if _out_path == "":
		printerr("GB_HARNESS: --screenshot requires --out=<path>.png")
		_exit_code = 2
		return
	var target_scene := _scene
	if target_scene == "":
		target_scene = String(ProjectSettings.get_setting("application/run/main_scene", ""))
	if target_scene == "":
		printerr("GB_HARNESS: nothing to capture (no --scene, and application/run/main_scene is empty)")
		_exit_code = 2
		return
	var res = load(target_scene)
	if res == null:
		printerr("GB_HARNESS: cannot load scene %s" % target_scene)
		_exit_code = 2
		return
	root.add_child(res.instantiate())
	for i in maxi(1, _frames):
		await process_frame
	await RenderingServer.frame_post_draw
	var img: Image = root.get_texture().get_image()
	if img == null or img.get_width() <= 0:
		printerr("GB_HARNESS: root viewport produced no image — no GL context available")
		_exit_code = 4
		return
	DirAccess.make_dir_recursive_absolute(_out_path.get_base_dir())
	var err := img.save_png(_out_path)
	if err != OK:
		printerr("GB_HARNESS: save_png failed: %s" % error_string(err))
		_exit_code = 4
		return
	print("%s %s" % [RESULT_PREFIX, JSON.stringify({"png": _out_path,
		"width": img.get_width(), "height": img.get_height(), "scene": target_scene})])
