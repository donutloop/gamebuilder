extends SceneTree
# gamebuilder in-engine lighting/post lane — run by `godot_cli_environment`.
#
# Modes (flags after `--`):
#   --report [--scene=res://x.tscn]        read what the scene's lighting and post actually are
#   --apply  [--scene=…] [--spec=<json>]   author them from the art bible, save, then re-read
#
# Why this exists: the art bible can *say* "ACES tonemap, glow, SSAO, key:fill 4:1" all day, and
# until something writes a WorldEnvironment into the scene and reads it back, that sentence is
# decoration. So the contract here is the one the input-map lane already uses — **write, then
# re-read from the engine and report the difference**. A property the engine refuses to hold is
# reported as a mismatch, never as a success.
#
# Enum properties are resolved by name against the engine's own `hint_string`, not a hardcoded
# integer. Godot renamed and reordered tone-map mappers across 4.x, and 4.7 spells them
# Linear,Reinhard,Filmic,ACES,AgX; hardcoding "3" would be a claim about a build we did not check.
#
# Prints one `GB_RESULT {json}` line (same protocol as every other lane, routed by its keys);
# exit 0 only when the requested state is measurably in place.

const RESULT_PREFIX := "GB_RESULT"

var _mode := "report"
var _scene := ""
var _spec_raw := ""
var _deadline := 25.0
var _changes: Array[String] = []
var _mismatches: Array[String] = []
var _errors: Array[String] = []


func _init() -> void:
	_parse_args()
	if _deadline > 0.0:
		var watchdog := create_timer(_deadline)
		watchdog.timeout.connect(_on_deadline)
	if _scene == "":
		_scene = String(ProjectSettings.get_setting("application/run/main_scene", ""))
	if _scene == "":
		_emit({"ok": false, "mode": _mode, "error": "no scene to look at",
		       "hint": "pass --scene=res://main.tscn, or set a main scene in project.godot"})
		quit(1)
		return
	var path := _abs(_scene)
	if not ResourceLoader.exists(path):
		_emit({"ok": false, "mode": _mode, "scene": _scene, "error": "scene not found",
		       "hint": "godot_cli_scene can create it, or check the res:// path"})
		quit(1)
		return
	var packed := ResourceLoader.load(path, "", ResourceLoader.CACHE_MODE_REPLACE)
	if packed == null or not (packed is PackedScene):
		_emit({"ok": false, "mode": _mode, "scene": _scene, "error": "scene did not load as a PackedScene",
		       "hint": "the file exists but the engine cannot pack it; re-save it with godot_cli_scene"})
		quit(1)
		return
	var spec: Dictionary = {}
	if _spec_raw != "":
		var parsed: Variant = JSON.parse_string(_spec_raw)
		if typeof(parsed) != TYPE_DICTIONARY:
			_emit({"ok": false, "mode": _mode, "error": "the lighting spec is not a JSON object",
			       "hint": "spec keys: tonemap, exposure, ambient, glow, ssao, ssr, fog, sky, key_energy, key_to_fill, rim, shadows"})
			quit(1)
			return
		spec = parsed
	var root := (packed as PackedScene).instantiate(PackedScene.GEN_EDIT_STATE_INSTANCE)
	if root == null:
		_emit({"ok": false, "mode": _mode, "scene": _scene, "error": "scene instantiated to null",
		       "hint": "its script may error in _ready; run godot_cli_validate first"})
		quit(1)
		return
	root.process_mode = Node.PROCESS_MODE_DISABLED
	get_root().add_child(root)
	var saved := false
	if _mode == "apply":
		saved = _apply(root, spec)
	# Read what is there NOW — after the write, so the report is evidence and not intent.
	var facts := _observe(root)
	facts["mode"] = _mode
	facts["scene"] = _scene
	facts["saved"] = saved
	facts["changes"] = _changes
	facts["mismatches"] = _mismatches
	facts["errors"] = _errors
	if _mode == "apply":
		facts["asked"] = spec
		var missing := _expected_missing(spec, facts)
		for m in missing:
			_mismatches.append(String(m))
		facts["mismatches"] = _mismatches
	root.queue_free()
	var ok: bool = _errors.size() == 0 and _mismatches.size() == 0
	facts["ok"] = ok
	_emit(facts)
	quit(0 if ok else 1)


func _on_deadline() -> void:
	_emit({"ok": false, "mode": _mode, "scene": _scene, "error": "timed out in the engine",
	       "hint": "a script blocked the boot; check _ready() for an await or an infinite loop"})
	quit(1)


func _parse_args() -> void:
	for arg in OS.get_cmdline_user_args():
		var s := String(arg)
		if s == "--report":
			_mode = "report"
		elif s == "--apply":
			_mode = "apply"
		elif s.begins_with("--scene="):
			_scene = s.substr(8)
		elif s.begins_with("--spec="):
			var sp := s.substr(7)
			if not sp.begins_with("user://") and not sp.begins_with("res://"):
				sp = "res://" + sp.trim_prefix("/")
			if FileAccess.file_exists(sp):
				_spec_raw = FileAccess.get_file_as_string(sp)
			else:
				_errors.append("spec file not found: " + s.substr(7))
		elif s.begins_with("--deadline="):
			_deadline = float(s.substr(11))


func _abs(p: String) -> String:
	return p if p.begins_with("res://") else ("res://" + p.trim_prefix("/"))


# ------------------------------------------------------------------- authoring --
func _apply(root: Node, spec: Dictionary) -> bool:
	var we: WorldEnvironment = _find_type(root, "WorldEnvironment") as WorldEnvironment
	if we == null:
		we = WorldEnvironment.new()
		we.name = "WorldEnvironment"
		root.add_child(we)
		we.owner = root                      # without owner the node is dropped on save
		_changes.append("created WorldEnvironment on %s" % root.name)
	var env := we.environment
	if env == null:
		env = Environment.new()
		we.environment = env
		_changes.append("created Environment resource")
	_set_enum(env, "tonemap_mode", String(spec.get("tonemap", "ACES")))
	_set_num(env, "tonemap_exposure", float(spec.get("exposure", 1.0)))
	_set_bool(env, "glow_enabled", bool(spec.get("glow", true)))
	if bool(spec.get("glow", true)):
		_set_num(env, "glow_intensity", float(spec.get("glow_intensity", 0.6)))
		_set_num(env, "glow_bloom", float(spec.get("glow_bloom", 0.05)))
	_set_bool(env, "ssao_enabled", bool(spec.get("ssao", true)))
	if bool(spec.get("ssao", true)):
		_set_num(env, "ssao_intensity", float(spec.get("ssao_intensity", 0.7)))
		_set_num(env, "ssao_radius", float(spec.get("ssao_radius", 1.2)))
	_set_bool(env, "ssr_enabled", bool(spec.get("ssr", false)))
	_set_bool(env, "adjustment_enabled", bool(spec.get("grade", true)))
	_set_num(env, "adjustment_contrast", float(spec.get("contrast", 1.05)))
	_set_num(env, "adjustment_saturation", float(spec.get("saturation", 1.08)))
	var amb := String(spec.get("ambient", ""))
	if amb != "":
		_set_enum(env, "ambient_light_source", amb)
	_set_color(env, "ambient_light_color", String(spec.get("ambient_color", "#1b2b4a")))
	_set_num(env, "ambient_light_energy", float(spec.get("ambient_energy", 0.35)))
	if bool(spec.get("fog", false)):
		_set_bool(env, "fog_enabled", true)
		_set_num(env, "fog_density", float(spec.get("fog_density", 0.02)))
		_set_color(env, "fog_light_color", String(spec.get("fog_color", "#1b2b4a")))
	if bool(spec.get("sky", true)) and (env.get("background_mode") == 0 or env.get("sky") == null):
		_set_enum(env, "background_mode", "Sky")
		if env.get("sky") == null:
			var sky := Sky.new()
			sky.sky_material = ProceduralSkyMaterial.new()
			env.sky = sky
			_changes.append("created ProceduralSky material")

	# Three-point rig: key carries the shadows, fill exists to stop the image going flat, rim
	# separates the silhouette. The ratio is the bible's, so "AAA lighting" is a number here.
	var key_e := float(spec.get("key_energy", 1.4))
	var ratio := float(spec.get("key_to_fill", 4.0))
	if ratio < 1.0:
		ratio = 4.0
	_add_light(root, "gb_key_light", key_e, Vector3(-45.0, 35.0, -25.0),
	           bool(spec.get("shadows", true)))
	_add_light(root, "gb_fill_light", key_e / ratio, Vector3(-30.0, 18.0, 40.0), false)
	if bool(spec.get("rim", true)):
		_add_light(root, "gb_rim_light", key_e * 0.6, Vector3(-25.0, 55.0, 150.0), false)
	var target := _abs(_scene)
	var ps := PackedScene.new()
	var err := ps.pack(root)
	if err != OK:
		_errors.append("PackedScene.pack failed: " + error_string(err))
		return false
	DirAccess.make_dir_recursive_absolute(target.get_base_dir())
	err = ResourceSaver.save(ps, target)
	if err != OK:
		_errors.append("ResourceSaver.save failed: " + error_string(err))
		return false
	_changes.append("saved %s" % _scene)
	return true


func _add_light(root: Node, node_name: String, energy: float, rot: Vector3, shadows: bool) -> void:
	var existing := _find_by_name(root, node_name)
	var light: DirectionalLight3D = null
	if existing is DirectionalLight3D:
		light = existing as DirectionalLight3D
	else:
		light = DirectionalLight3D.new()
		light.name = node_name
		root.add_child(light)
		light.owner = root                    # owner or it never reaches the file
		_changes.append("added %s" % node_name)
	_set_num(light, "light_energy", energy)
	light.rotation_degrees = rot
	_set_bool(light, "light_specular", true)
	_set_bool(light, "shadow_enabled", shadows)
	if shadows:
		_set_num(light, "directional_shadow_max_distance", 60.0)


func _observe(root: Node) -> Dictionary:
	var out := {"has_world_environment": false, "environment": {}, "lights": [], "camera": {},
		    "counts": {}, "monitors": {}}
	var we: WorldEnvironment = _find_type(root, "WorldEnvironment") as WorldEnvironment
	if we != null and we.environment != null:
		out["has_world_environment"] = true
		var env := we.environment
		for p in ["tonemap_mode", "tonemap_exposure", "glow_enabled", "glow_intensity",
			  "glow_bloom", "ssao_enabled", "ssao_intensity", "ssr_enabled", "fog_enabled",
			  "fog_density", "ambient_light_source", "ambient_light_energy",
			  "adjustment_enabled", "adjustment_contrast", "adjustment_saturation",
			  "background_mode"]:
			out["environment"][p] = env.get(p)
		out["environment"]["tonemap_mode_names"] = _enum_names(env, "tonemap_mode")
		out["environment"]["has_sky"] = (env.sky != null)
	var lights: Array = []
	for n in _all_nodes(root):
		if n is Light3D:
			lights.append({"name": String(n.name), "class": n.get_class(),
				      "energy": float(n.get("light_energy")),
				      "shadow": bool(n.get("shadow_enabled")),
				      "rot": [roundi(n.rotation_degrees.x), roundi(n.rotation_degrees.y),
				  roundi(n.rotation_degrees.z)]})
	out["lights"] = lights
	var cam: Camera3D = _find_type(root, "Camera3D") as Camera3D
	if cam != null:
		out["camera"] = {"fov": float(cam.fov), "projection": int(cam.projection)}
	var nodes := 0
	for n in _all_nodes(root):
		nodes += 1
	out["counts"] = {"nodes": nodes, "lights": lights.size(),
		 "meshes": _count_type(root, "MeshInstance3D"),
		 "materials": _count_materials(root)}
	out["monitors"] = {"draw_calls": Performance.get_monitor(Performance.RENDER_TOTAL_DRAW_CALLS_IN_FRAME),
			  "primitives": Performance.get_monitor(Performance.RENDER_TOTAL_PRIMITIVES_IN_FRAME),
			  "node_count": Performance.get_monitor(Performance.OBJECT_NODE_COUNT)}
	return out


# What the operator asked for, checked against what the engine now holds. Only the lighting-critical
# fields: an `ok` here means "the shot will actually look like the bible says", not "we called set()".
func _expected_missing(spec: Dictionary, facts: Dictionary) -> Array[String]:
	var out: Array[String] = []
	var env: Dictionary = facts.get("environment", {}) as Dictionary
	if not bool(facts.get("has_world_environment", false)):
		out.append("no WorldEnvironment with an Environment in the saved scene")
		return out
	var want_tone := String(spec.get("tonemap", "ACES")).to_lower()
	var names: Array = (env.get("tonemap_mode_names", []) as Array)
	if names.size() > 0 and want_tone != "":
		var held := int(env.get("tonemap_mode", -1))
		var want_idx := -1
		for i in range(names.size()):
			if String(names[i]).to_lower() == want_tone:
				want_idx = i
		if want_idx >= 0 and held != want_idx:
			out.append("tonemap: asked %s, engine holds index %d" % [spec.get("tonemap"), held])
	if bool(spec.get("glow", true)) and not bool(env.get("glow_enabled", false)):
		out.append("glow was requested and is off in the scene")
	if bool(spec.get("ssao", true)) and not bool(env.get("ssao_enabled", false)):
		out.append("SSAO was requested and is off in the scene")
	var ratio := float(spec.get("key_to_fill", 4.0))
	var key_e := float(spec.get("key_energy", 1.4))
	var key_e_held := 0.0
	var fill_e_held := 0.0
	var shadows := false
	for l in (facts.get("lights", []) as Array):
		var d: Dictionary = l as Dictionary
		if String(d.get("name", "")) == "gb_key_light":
			key_e_held = float(d.get("energy", 0.0))
			shadows = bool(d.get("shadow", false))
		if String(d.get("name", "")) == "gb_fill_light":
			fill_e_held = float(d.get("energy", 0.0))
	if key_e_held <= 0.0:
		out.append("no key light (gb_key_light) in the saved scene")
	if fill_e_held <= 0.0:
		out.append("no fill light — the image is single-source and will read flat")
	elif ratio >= 1.0 and fill_e_held > 0.0:
		var got := key_e_held / fill_e_held
		if absf(got - ratio) > maxf(ratio * 0.2, 0.35):
			out.append("key:fill measured %0.1f:1, asked %0.1f:1" % [got, ratio])
	if bool(spec.get("shadows", true)) and not shadows:
		out.append("the key light carries no shadows")
	return out


# ------------------------------------------------------------------ helpers --
func _set_enum(obj: Object, prop: String, value: String) -> void:
	if value == "":
		return
	var names := _enum_names(obj, prop)
	var idx := -1
	for i in range(names.size()):
		if String(names[i]).to_lower() == value.to_lower():
			idx = i
	if idx < 0:
		# Refusing loudly is the point: an unknown enum name silently holds the old value, and the
		# scene then ships looking nothing like the target while every call reported success.
		_errors.append("%s: '%s' is not one of %s (this build's values, read from the engine)"
		               % [prop, value, ", ".join(names)])
		return
	if int(obj.get(prop)) != idx:
		obj.set(prop, idx)
		_changes.append("%s.%s = %s" % [obj.get_class(), prop, value])


func _enum_names(obj: Object, prop: String) -> Array[String]:
	for p in obj.get_property_list():
		if String(p["name"]) == prop:
			var hs := String(p["hint_string"])
			var out: Array[String] = []
			for piece in hs.split(","):
				var name := String(piece).split(":")[0].strip_edges()
				if name != "":
					out.append(name)
			return out
	return []


func _set_num(obj: Object, prop: String, value: float) -> void:
	if float(obj.get(prop)) != value:
		obj.set(prop, value)
		_changes.append("%s.%s = %s" % [obj.get_class(), prop, value])


func _set_bool(obj: Object, prop: String, value: bool) -> void:
	if bool(obj.get(prop)) != value:
		obj.set(prop, value)
		_changes.append("%s.%s = %s" % [obj.get_class(), prop, value])


func _set_color(obj: Object, prop: String, hex: String) -> void:
	if hex == "":
		return
	var c := Color(hex)
	var current: Color = obj.get(prop)
	if current != c:
		obj.set(prop, c)
		_changes.append("%s.%s = %s" % [obj.get_class(), prop, hex])


func _all_nodes(root: Node, acc: Array = []) -> Array:
	acc.append(root)
	for c in root.get_children():
		_all_nodes(c, acc)
	return acc


func _find_type(root: Node, klass: String) -> Node:
	for n in _all_nodes(root):
		if (n as Object).get_class() == klass:
			return n
	return null


func _find_by_name(root: Node, node_name: String) -> Node:
	for n in _all_nodes(root):
		if String(n.name) == node_name:
			return n
	return null


func _count_type(root: Node, klass: String) -> int:
	var n := 0
	for node in _all_nodes(root):
		if (node as Object).get_class() == klass:
			n += 1
	return n


func _count_materials(root: Node) -> int:
	var seen := {}
	for node in _all_nodes(root):
		if node is MeshInstance3D:
			var mi := node as MeshInstance3D
			var m := mi.get_active_material(0)
			if m != null:
				seen[m.get_instance_id()] = true
	return seen.size()


func _emit(payload: Dictionary) -> void:
	print("%s %s" % [RESULT_PREFIX, JSON.stringify(payload)])
