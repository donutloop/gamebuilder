extends SceneTree
# gamebuilder resource-lint pass — scripts *and* scenes/resources, in one engine boot.
#
# WHY THIS EXISTS (twice over, for two measured blind spots):
#
# 1. `$GODOT --headless --quit` only compiles scripts a loaded scene actually references. A
#    `.gd` nothing loads yet is never parsed, so the gate returns exit 0 while the file is
#    syntactically broken. Measured here: `scripts/bad.gd` + `--quit` = exit 0, no output.
#
# 2. The same is true of scenes, and worse. Measured on Godot 4.7.2 arm64: a `scenes/levels.tscn`
#    whose [ext_resource] points at a script that does not exist and a texture that does not
#    exist boots green with exit 0 and prints nothing — until something `load()`s it, at which
#    point the engine reports "referenced non-existent resource". An agent that never wired the
#    scene into the game ships it forever.
#
# So this pass force-loads every .gd/.tscn/.tres in the project and reports each failure against
# the file it belongs to. The Python side (`godot_project.scan_project`) additionally checks the
# resource paths textually, which is how a missing file gets a file:line before an engine runs.
#
# NOTE: do not call `Script.reload()` here — Godot refuses to reload a script with live instances
# ("Cannot reload script while instances exist"), which is a false failure that would block every
# milestone commit. Loading once is enough to force a parse.

const SKIP_DIRS: Array[String] = [".godot", ".git", ".import", "addons", ".cache", "__pycache__",
	".gamebuilder", "node_modules", "docs"]
const SKIP_FILES: Array[String] = ["gb_eval_gen.gd"]   # generated per call by godot_cli_eval
const RESOURCE_KINDS: Array[String] = [".tscn", ".tres"]

var bad := 0
var checked_scripts := 0
var checked_resources := 0
var reports: Array = []
var missing: int = 0


func _walk(p: String, depth: int) -> void:
	if depth > 14:
		return
	var d := DirAccess.open(p)
	if d == null:
		return
	d.list_dir_begin()
	var name := d.get_next()
	while name != "":
		var full := p.path_join(name)
		var rel := full.trim_prefix("res://")
		if d.current_is_dir():
			if not SKIP_DIRS.has(name) and not name.begins_with("."):
				_walk(full, depth + 1)
		elif SKIP_FILES.has(name):
			pass
		elif name.ends_with(".gd"):
			checked_scripts += 1
			var s: Script = load(full)
			if s == null or not s.can_instantiate():
				bad += 1
				reports.append({"file": rel, "line": 0,
					"message": "script failed to load (parse error or unresolvable class_name)"})
		elif RESOURCE_KINDS.any(func(k): return name.ends_with(k)):
			checked_resources += 1
			_check_resource(full, rel)
		name = d.get_next()
	d.list_dir_end()


func _check_resource(full: String, rel: String) -> void:
	# Read the file first: a missing [ext_resource] target is reported with the exact line, which
	# "load() returned null" never tells the author.
	var f := FileAccess.open(full, FileAccess.READ)
	if f == null:
		bad += 1
		reports.append({"file": rel, "line": 0, "message": "cannot open for read"})
		return
	var text := f.get_as_text()
	var rx := RegEx.create_from_string("^\\[ext_resource\\b([^\\]]*)\\]")
	var line_no := 0
	for line_v in text.split("\n"):
		line_no += 1
		var line := String(line_v)
		var m := rx.search(line)
		if m == null:
			continue
		var attrs := m.get_string(1)
		var path := _attr(attrs, "path")
		var type := _attr(attrs, "type")
		if path == "":
			bad += 1
			missing += 1
			reports.append({"file": rel, "line": line_no,
				"message": "[ext_resource] declares no path= (type %s)" % type})
		elif not _exists(path):
			bad += 1
			missing += 1
			reports.append({"file": rel, "line": line_no,
				"message": "[ext_resource] (%s) points at %s, which does not exist" % [type, path]})
	var res: Resource = load(full)
	if res == null:
		bad += 1
		reports.append({"file": rel, "line": 0,
			"message": "engine refused to load this resource (corrupt file, bad uid, or a " +
					   "parse error in a resource it references)"})


func _exists(p: String) -> bool:
	# FileAccess.file_exists answers for raw files, ResourceLoader.exists for imported ones;
	# a .png that has never been imported is loadable but not yet in the cache, so ask both.
	return FileAccess.file_exists(p) or ResourceLoader.exists(p)


func _attr(attrs: String, key: String) -> String:
	var rx := RegEx.create_from_string(key + "=\"([^\"]*)\"")
	var m := rx.search(attrs)
	return m.get_string(1) if m != null else ""


func _init() -> void:
	_walk("res://", 0)
	print("GB_RESULT " + JSON.stringify({"lint": {"checked": checked_scripts,
		"resources": checked_resources, "bad": bad, "missing": missing, "reports": reports}}))
	if bad > 0:
		print("GB_LINT: %d problem(s) across %d scripts and %d scene/resource files"
			  % [bad, checked_scripts, checked_resources])
	quit(1 if bad > 0 else 0)
