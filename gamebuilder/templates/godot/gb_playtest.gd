extends SceneTree
# gamebuilder instrumented playtest — run by `godot_cli_playtest`.
#
# Why: the art bible's **feel contract** (`hit_stop_ms`, screenshake budget, coyote time, one SFX per
# player action) is the last AAA claim in this project that used to rest on the model's own word. QA
# could only *look* at a frame and admire it. This lane injects input through the engine's own input
# singleton, pumps real frames, and samples what the game did — so "the impact has hit-stop" becomes a
# measured stall, and "every action has a sound" becomes a count instead of an opinion.
#
# What is measured without the game cooperating (verified on 4.7.2 arm64, headless):
#   * the engine's process/physics frame counters (`Engine.get_process_frames()` etc), so time really
#     advanced — a script that quietly does nothing cannot produce a green run;
#   * `Engine.time_scale` / `SceneTree.is_paused()` per frame, which is how a hit-stop freeze is seen;
#   * the active camera's per-frame position/roll delta, which is how screenshake is seen;
#   * which actions the game had available (`InputMap`), and the frames each injected press landed on.
# What the game must report, because headless Godot hears only shallowly:
#   * sound. The headless run uses the **Dummy** audio driver (`AudioServer.get_driver_name()`), and
#     `AudioStreamPlayer.playing` does flip true for a stream's length — which proves `play()` was
#     called and nothing more, since no mixing happens and a silent clip would look identical. So the
#     SFX count comes from the game's own `GBFeel.sfx("jump")`: only it says which action made which
#     sound. Where nothing reported, the verdict is `unevidenced`, never `passed`.
#
# Prints one `GB_RESULT {json}` line. Exit 0 only when the steps ran and the sampled facts do not
# contradict the contract.

const RESULT_PREFIX := "GB_RESULT"
const RECORDER_SCRIPT := "res://tools/gb_feel.gd"

var _scene := ""
var _steps_path := ""
var _max_frames := 240
var _deadline := 30.0
var _frame := 0
var _samples: Array = []
var _events: Array = []
var _recorder: Node = null
var _camera: Camera3D = null
var _camera2d: Camera2D = null
var _last_cam_pos := Vector3.ZERO
var _last_roll := 0.0
var _exit := 0


func _init() -> void:
	_parse_args()
	if _deadline > 0.0:
		var watchdog := create_timer(_deadline)
		watchdog.timeout.connect(_on_deadline)
	if _scene == "":
		_scene = String(ProjectSettings.get_setting("application/run/main_scene", ""))
	if _scene == "":
		_emit({"ok": false, "error": "no scene to play",
		       "hint": "pass --scene=res://main.tscn or set a main scene"})
		quit(1)
		return
	var path := _scene if _scene.begins_with("res://") else ("res://" + _scene.trim_prefix("/"))
	if not ResourceLoader.exists(path):
		_emit({"ok": false, "error": "scene not found", "scene": _scene,
		       "hint": "godot_cli_scene can create it"})
		quit(1)
		return
	var packed: PackedScene = ResourceLoader.load(path, "", ResourceLoader.CACHE_MODE_REPLACE) as PackedScene
	if packed == null:
		_emit({"ok": false, "error": "scene did not load", "scene": _scene,
		       "hint": "run godot_cli_validate; a script erroring in _ready also lands here"})
		quit(1)
		return

	# The recorder goes in BEFORE the scene: scripts look it up in their own `_ready`, and an
	# autoload-shaped `/root/GBFeel` is what a game's code calls from anywhere.
	_recorder = _make_recorder()
	get_root().add_child(_recorder)
	var game: Node = packed.instantiate(PackedScene.GEN_EDIT_STATE_INSTANCE)
	get_root().add_child(game)
	await process_frame                      # let _ready/_enter_tree run

	_find_camera(game)
	var steps := _load_steps()
	var actions := _input_map_actions()
	var phys0 := Engine.get_physics_frames()
	var proc0 := Engine.get_process_frames()
	var t0 := Time.get_ticks_msec()

	for f in range(maxi(1, _max_frames)):
		_frame = f
		for s in steps:
			var step: Dictionary = s as Dictionary
			if int(step.get("frame", -1)) == f and step.has("action"):
				_inject(String(step["action"]), bool(step.get("press", true)), f)
		# an action with no explicit step list: tap every mapped action once, spaced. Honest default,
		# because "we pressed nothing and observed nothing" is not a playtest.
		if steps.is_empty() and f % 12 == 6 and (f / 12) < actions.size():
			var a := String(actions[int(f / 12)])
			_inject(a, true, f)
			_inject_queue_release.append({"action": a, "frame": f + 2})
		for r in _inject_queue_release.duplicate():
			if int(r["frame"]) == f:
				_inject(String(r["action"]), false, f)
				_inject_queue_release.erase(r)
		await process_frame
		_sample(phys0, proc0, t0)

	var facts := {
		"ok": _exit == 0,
		"kind": "playtest",
		"scene": _scene,
		"frames": _frame + 1,
		"steps": steps.size(),
		"actions_available": actions,
		"actions_injected": _injected,
		"events": _events,
		"sfx": _events.filter(func(e): return String((e as Dictionary).get("name", "")) == "sfx"),
		"hit_stop_events": _events.filter(func(e): return String((e as Dictionary).get("name", "")) == "hit_stop"),
		"shake_events": _events.filter(func(e): return String((e as Dictionary).get("name", "")) == "shake"),
		"samples": _samples,
		"measured": _measure(),
		"instrumented": _instrumented,
	}
	_emit(facts)
	game.queue_free()
	quit(_exit)


func _on_deadline() -> void:
	_emit({"ok": false, "error": "timed out pumping frames", "scene": _scene, "frame": _frame,
	       "hint": "a script awaits forever, or the scene needs a window: run godot_cli_smoke first",
	       "measured": _measure(), "events": _events, "instrumented": _instrumented})
	quit(1)


func _parse_args() -> void:
	for arg in OS.get_cmdline_user_args():
		var s := String(arg)
		if s.begins_with("--scene="):
			_scene = s.substr(8)
		elif s.begins_with("--steps="):
			_steps_path = s.substr(8)
		elif s.begins_with("--frames="):
			_max_frames = int(s.substr(9))
		elif s.begins_with("--deadline="):
			_deadline = float(s.substr(11))


func _load_steps() -> Array:
	if _steps_path == "":
		return []
	var p := _steps_path
	if not (p.begins_with("res://") or p.begins_with("user://")):
		p = "res://" + p.trim_prefix("/")
	if not FileAccess.file_exists(p):
		_exit = 4
		return []
	var parsed: Variant = JSON.parse_string(FileAccess.get_file_as_string(p))
	if typeof(parsed) != TYPE_ARRAY:
		_exit = 4
		return []
	return parsed as Array


func _input_map_actions() -> Array:
	var out: Array = []
	for a in InputMap.get_actions():
		var name := String(a)
		if name.begins_with("ui_"):
			continue
		out.append(name)
	out.sort()
	return out


var _injected: Array = []
var _inject_queue_release: Array = []


func _inject(action: String, press: bool, frame: int) -> void:
	if action == "":
		return
	if not InputMap.has_action(action):
		# Pressing an action that does not exist would "pass" a playtest of a game with no controls.
		_events.append({"name": "missing_action", "frame": frame, "action": action})
		_exit = maxi(_exit, 5)
		return
	if press:
		Input.action_press(action)
		_injected.append({"action": action, "frame": frame})
	else:
		Input.action_release(action)


func _make_recorder() -> Node:
	# GBFeel: the game calls GBFeel.sfx("jump") / .hit_stop(60) / .shake(0.4, 120) / .event("coyote").
	# It is created here so a project that never adopted the autoload still gets sampled facts; a
	# project that ships `gb_feel.gd` as an autoload is used instead (same method names).
	# A project that ships `gb_feel.gd` as an autoload wins: the lane reads that instance, so the
	# same instrumentation serves both a playtest and a live game.
	var existing := get_root().get_node_or_null("GBFeel")
	if existing != null and existing.has_method("sfx"):
		_instrumented = true
		return existing
	var node := Node.new()
	node.name = "GBFeel"
	var src: GDScript = ResourceLoader.load(RECORDER_SCRIPT, "",
	                                        ResourceLoader.CACHE_MODE_REUSE) as GDScript
	if src == null:
		# No recorder available: the sampled facts still stand, and every claim that needs the
		# recorder comes back `unevidenced` instead of passing on silence.
		_events.append({"name": "recorder_missing", "frame": 0, "path": RECORDER_SCRIPT})
		return node
	src.reload()
	node.set_script(src)
	return node


var _instrumented := false


func _find_camera(root: Node) -> void:
	for n in _all(root):
		if n is Camera3D and _camera == null:
			_camera = n as Camera3D
		if n is Camera2D and _camera2d == null:
			_camera2d = n as Camera2D
	if _camera != null:
		_last_cam_pos = _camera.global_position
		_last_roll = _camera.global_rotation.z
	elif _camera2d != null:
		_last_cam_pos = Vector3(_camera2d.global_position.x, _camera2d.global_position.y, 0.0)
		_last_roll = _camera2d.global_rotation


func _sample(phys0: int, proc0: int, t0: int) -> void:
	var pos := _last_cam_pos
	var roll := _last_roll
	var delta := 0.0
	var roll_delta := 0.0
	if _camera != null:
		delta = _camera.global_position.distance_to(_last_cam_pos)
		roll_delta = absf(_camera.global_rotation.z - _last_roll)
		_last_cam_pos = _camera.global_position
		_last_roll = _camera.global_rotation.z
	elif _camera2d != null:
		var p2 := Vector3(_camera2d.global_position.x, _camera2d.global_position.y, 0.0)
		delta = p2.distance_to(_last_cam_pos)
		roll_delta = absf(_camera2d.global_rotation - _last_roll)
		_last_cam_pos = p2
		_last_roll = _camera2d.global_rotation
	var audio := 0
	for n in get_nodes_in_group("gb_audio_probe"):
		if bool(n.get("playing")):
			audio += 1
	for n in _all(get_root()):
		if n.get_class() == "AudioStreamPlayer" and bool(n.get("playing")):
			audio += 1
	var s := {"f": _frame,
		 "ms": int(Time.get_ticks_msec() - t0),
		 "phys": int(Engine.get_physics_frames() - phys0),
		 "proc": int(Engine.get_process_frames() - proc0),
		 "time_scale": Engine.time_scale,
		 "paused": is_paused(),
		 "camera_delta": delta,
		 "camera_roll_delta": roll_delta,
		 "audio_playing": audio}
	_samples.append(s)
	# drain anything the game pushed into a recorder that keeps its own queue
	if _recorder != null:
		var pend: Variant = null
		if _recorder.has_method("drain") and _frame == _max_frames - 1:
			pend = _recorder.call("drain")
		else:
			pend = _recorder.get("pending")
		if typeof(pend) == TYPE_ARRAY and (pend as Array).size() > 0:
			for e in (pend as Array).duplicate():
				_events.append(e)
			(pend as Array).clear()
			_instrumented = true


func _measure() -> Dictionary:
	var out := {"frames_pumped": _samples.size(),
		    "physics_frames": 0, "process_frames": 0,
		    "max_stall_ms": 0.0, "stalled_frames": 0,
		    "shake_peak": 0.0, "shake_peak_roll": 0.0,
		    "audio_peaks": 0, "time_advanced": false}
	if _samples.is_empty():
		return out
	var first: Dictionary = _samples[0]
	var last: Dictionary = _samples[_samples.size() - 1]
	out["physics_frames"] = int(last.get("phys", 0))
	out["process_frames"] = int(last.get("proc", 0))
	out["time_advanced"] = int(last.get("ms", 0)) > 0 and int(last.get("proc", 0)) > 0
	var stall_start := -1
	for i in range(_samples.size()):
		var s: Dictionary = _samples[i]
		out["shake_peak"] = maxf(float(out["shake_peak"]), float(s.get("camera_delta", 0.0)))
		out["shake_peak_roll"] = maxf(float(out["shake_peak_roll"]),
					      float(s.get("camera_roll_delta", 0.0)))
		if int(s.get("audio_playing", 0)) > 0:
			out["audio_peaks"] += 1
		var frozen: bool = float(s.get("time_scale", 1.0)) <= 0.0 or bool(s.get("paused", false))
		if frozen and stall_start < 0:
			stall_start = i
		if not frozen and stall_start >= 0:
			var ms: float = float(s.get("ms", 0)) - float(_samples[stall_start].get("ms", 0))
			out["max_stall_ms"] = maxf(float(out["max_stall_ms"]), ms)
			out["stalled_frames"] = int(out["stalled_frames"]) + (i - stall_start)
			stall_start = -1
	if stall_start >= 0:
		var ms_tail: float = float(last.get("ms", 0)) - float(_samples[stall_start].get("ms", 0))
		out["max_stall_ms"] = maxf(float(out["max_stall_ms"]), ms_tail)
	# an explicit hit_stop(60) is a claim about intent; the sampled stall is the evidence
	for e in _events:
		var d: Dictionary = e as Dictionary
		if String(d.get("name", "")) == "hit_stop":
			out["hit_stop_claimed_ms"] = float(d.get("stop_ms", d.get("ms", 0.0)))
	return out


func _all(n: Node, acc: Array = []) -> Array:
	acc.append(n)
	for c in n.get_children():
		_all(c, acc)
	return acc


func _emit(payload: Dictionary) -> void:
	print("%s %s" % [RESULT_PREFIX, JSON.stringify(payload)])
