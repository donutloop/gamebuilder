extends SceneTree
# Why this file exists: the engineer used to guess this build's API from memory — arg counts invented,
# enums numbered by taste, methods borrowed from another class — and the hint that told it not to
# (`godot_cli_inspect reports what this build really has`) was a rumour: that tool reads the *project*.
# This is the engine answering for itself, out of `ClassDB`, on the exact binary the project runs on.
#
# It is a SceneTree script (it IS the tree: no get_tree()), it prints one `GB_RESULT {json}` line and it
# also writes the same bytes to `res://tools/gb_api_out.json`, because the harness reads the *file* —
# a verdict parsed out of a log that also contains engine C++ chatter is how a capability gets invented.
#
# Deliberately uncensored: no curated whitelist of "approved" classes lives here. The whole ClassDB
# surface for the classes asked about is returned, inherited included, because a wrapper that quietly
# limits what the coder may ask makes it dumber, and this tool exists to make it smarter.

const RESULT := "GB_RESULT"
const REQ := "res://tools/gb_api_req.json"
const OUT := "res://tools/gb_api_out.json"
const MAX_METHODS := 400
const MAX_PROPS := 300

var _type_names := {
	0: "nil", 1: "bool", 2: "int", 3: "float", 4: "String", 6: "Vector2", 7: "Vector2i",
	8: "Rect2", 9: "Rect2i", 10: "Vector3", 11: "Vector3i", 15: "Transform2D",
	16: "Transform3D", 19: "Color", 20: "NodePath", 21: "RID", 22: "Object", 23: "Callable",
	24: "Signal", 25: "Dictionary", 26: "Array", 27: "ByteArray", 28: "StringArray",
	29: "IntArray", 30: "FloatArray", 31: "Vector2Array", 32: "Vector3Array", 33: "ColorArray",
	34: "StringName", 35: "Plane", 36: "Quaternion", 37: "AABB", 38: "Basis", 39: "Transform",
}


func _init() -> void:
	var payload := {"ok": false, "error": "not run", "classes": {}}
	var f := FileAccess.open(REQ, FileAccess.READ)
	if f == null:
		payload["error"] = "no request file at " + REQ
	else:
		var parsed = JSON.parse_string(f.get_as_text())
		f.close()
		if typeof(parsed) != TYPE_DICTIONARY:
			payload["error"] = "request file is not a JSON object"
		else:
			var wanted: Array = parsed.get("classes", [])
			var deep: bool = bool(parsed.get("deep", true))
			var got := {}
			for w in wanted:
				var cname := String(w).strip_edges()
				if cname == "":
					continue
				got[cname] = _dump(cname, deep)
			payload["ok"] = true
			payload["error"] = ""
			payload["classes"] = got
			payload["engine"] = Engine.get_version_info()
	var text := JSON.stringify(payload)
	var w := FileAccess.open(OUT, FileAccess.WRITE)
	if w != null:
		w.store_string(text)
		w.close()
	print("%s %s" % [RESULT, text])
	quit(0)


func _dump(cname: String, deep: bool) -> Dictionary:
	var d := {"exists": false}
	if not ClassDB.class_exists(cname):
		d["suggestions"] = _near(cname)
		return d
	d["exists"] = true
	d["inherits"] = ClassDB.get_parent_class(cname)
	d["instantiable"] = ClassDB.can_instantiate(cname)
	d["is_refcounted"] = ClassDB.is_parent_class(cname, "RefCounted")
	d["methods"] = {}
	d["properties"] = {}
	d["signals"] = {}
	d["constants"] = []
	# no_inheritance = false: inherited members ARE the answer half the time (a coder that knows
	# `add_child` lives on Node writes less wrong GDScript than one that only sees what .tscn declares).
	for m in ClassDB.class_get_method_list(cname, not deep):
		var mn := String(m.get("name", ""))
		if d["methods"].size() >= MAX_METHODS:
			d["methods_truncated"] = true
			break
		var args := []
		for a in m.get("args", []):
			args.append({"name": String(a.get("name", "")), "type": _t(int(a.get("type", 0)))})
		d["methods"][mn] = {
			"args": args,
			"n_args": args.size(),
			"returns": _t(int(m.get("return", {}).get("type", 0))),
			"static": bool(m.get("is_static", false)),
			"vararg": bool(m.get("is_vararg", false)),
			# The defaults are the whole point: `create_timer(t, process_always, process_in_physics,
			# ignore_time_scale)` is only answerable if the arity AND the count of defaulted trailing
			# args come from the build. 4.7 spells this key `default_args` (`default_arguments` was the
			# 4.x-early name) — read both, or every method looks like it takes all its args required,
			# which is a *worse* answer than not reporting it: the coder would pass four arguments to
			# something it should call with one.
			"n_defaults": _defaults(m).size(),
			"defaults": _defaults(m),
		}
	for p in ClassDB.class_get_property_list(cname, not deep):
		var pn := String(p.get("name", ""))
		if d["properties"].size() >= MAX_PROPS:
			d["props_truncated"] = true
			break
		var hs := String(p.get("hint_string", ""))
		var entry := {
			"type": _t(int(p.get("type", 0))),
			"hint": int(p.get("hint", 0)),
			"usage": int(p.get("usage", 0)),
		}
		# hint_string is where an enum's real names live, and the enum's *index* is then arithmetic on
		# the build's own table — never a constant hardcoded in this repo (the lighting lane's lesson:
		# "ACES is index 3 because 4.7 says so"). Kept raw so the reader can check it.
		if hs != "":
			entry["hint_string"] = hs
		d["properties"][pn] = entry
	for s in ClassDB.class_get_signal_list(cname, not deep):
		var sn := String(s.get("name", ""))
		if sn == "":
			continue
		var sargs := []
		for a in s.get("args", []):
			sargs.append({"name": String(a.get("name", "")), "type": _t(int(a.get("type", 0)))})
		d["signals"][sn] = {"args": sargs, "n_args": sargs.size()}
	for c in ClassDB.class_get_integer_constant_list(cname, not deep):
		if d["constants"].size() >= 200:
			break
		d["constants"].append(String(c))
	return d


func _defaults(m: Dictionary) -> Array:
	var d = m.get("default_args", null)
	if typeof(d) != TYPE_ARRAY:
		d = m.get("default_arguments", null)
	return d if typeof(d) == TYPE_ARRAY else []


func _t(v: int) -> String:
	return String(_type_names.get(v, "enum:" + str(v) if v >= 80 else "type" + str(v)))


func _near(cname: String) -> Array:
	# A class the model invented must come back as "not in this build" *with* the names closest to it.
	# Returning nothing invites a retry of the same hallucination; returning a guess makes it permanent.
	var out := []
	var low := cname.to_lower()
	for c in ClassDB.get_class_list():
		var cs := String(c)
		if cs.to_lower().find(low) >= 0 or low.find(cs.to_lower()) >= 0:
			out.append(cs)
		if out.size() >= 12:
			break
	return out
