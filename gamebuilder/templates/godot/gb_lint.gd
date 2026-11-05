extends SceneTree
# gamebuilder script-lint pass.
#
# WHY THIS EXISTS: `$GODOT --headless --quit` (the gate in the project AGENTS.md) only
# compiles scripts that a loaded scene actually references. A `.gd` file that nothing
# loads yet — a new system, a test, a file mid-refactor — is never parsed, so the gate
# returns exit 0 while the file is syntactically broken. Here that broken file was
# `scripts/bad.gd`, and `--quit` reported nothing at all.
#
# This pass force-loads every `.gd` in the project, which is what makes "compiles clean"
# mean what it says.

const SKIP_DIRS: Array[String] = [".godot", ".git", ".import", "addons"]
const ROOTS: Array[String] = ["res://"]

var bad := 0
var checked := 0
var reports: Array = []


func _walk(p: String, depth: int) -> void:
	if depth > 12:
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
		elif name.ends_with(".gd"):
			checked += 1
			var s: Script = load(full)
			# NOTE: do not call s.reload() here — Godot refuses to reload a script while
			# instances of it exist and reports "Cannot reload script while instances
			# exist", which is a false failure that would block every milestone commit.
			if s == null or not s.can_instantiate():
				bad += 1
				reports.append({"file": rel, "message": "script failed to load (parse error)"})
		name = d.get_next()
	d.list_dir_end()


func _init() -> void:
	for r in ROOTS:
		_walk(r, 0)
	print("GB_RESULT " + JSON.stringify({"lint": {"checked": checked, "bad": bad,
												 "reports": reports}}))
	if bad > 0:
		print("GB_LINT: %d/%d scripts failed to load" % [bad, checked])
	quit(1 if bad > 0 else 0)
