extends SceneTree
# gamebuilder scene-authoring lane — writes .tscn files through the engine, not by hand.
#
# WHY THIS EXISTS. A `.tscn` is text, so an agent will try to write one with `fs_write` and get
# `load_steps` wrong, invent an `[ext_resource]` id that no node uses, address a node whose parent
# is declared below it, or forget that a child of an instanced scene needs `parent="UI"`. Those
# errors are invisible to `--quit` (nothing loads an unreferenced scene) and surface as a runtime
# "referenced non-existent resource" much later. This lane does what the editor does —
# instantiate → mutate → `PackedScene.pack()` → `ResourceSaver.save()` — so the bytes on disk are
# the engine's own serialisation and cannot be malformed.
#
# Two Godot behaviours this lane exists to get right (both measured on 4.7.2 arm64 here):
#   * a node is only saved if it has an `owner`, and `owner` may only be set AFTER `add_child`
#     ("Invalid owner. Owner must be an ancestor in the tree") — get this wrong and the child
#     silently vanishes from the saved file;
#   * a signal connection is only saved with `CONNECT_PERSIST`; a plain `connect()` is not
#     written into the scene at all, so an agent would swear it had wired the button up.
#
# Modes (flags after `--`): --op=list|create|add|set|attach|connect|remove
#   --scene=res://scenes/main.tscn   the scene to open (or create)
#   --parent=UI                      node path to add under ("." = root); intermediates are created
#   --name=Score                     node name for op=add  (slashes are refused: not legal in a name)
#   --type=Label                     node class for op=add / op=create
#   --inst=res://scenes/enemy.tscn   instantiate this scene instead of a bare class
#   --node=UI/Score                  target node for set/attach/connect/remove
#   --props=text:Hello;modulate:1,0,0,1     property assignments (also --prop/--value)
#   --script=res://scripts/main.gd   for op=attach
#   --signal=pressed --to=. --method=on_pressed   for op=connect
#   --save-as=res://scenes/other.tscn       write elsewhere instead of over --scene

const MAX_DEPTH := 12
const RESULT_PREFIX := "GB_RESULT"

var _op := "list"
var _scene := ""
var _parent := "."
var _name := ""
var _type := ""
var _inst := ""
var _node := ""
var _props := ""
var _prop := ""
var _value := ""
var _script := ""
var _signal := ""
var _to := "."
var _method := ""
var _save_as := ""
var _exit := 0


func _init() -> void:
	_parse_args()
	if _scene == "":
		printerr("GB_SCENE: --scene=res://… is required")
		quit(2)
		return
	var target := _save_as if _save_as != "" else _scene
	match _op:
		"create":
			_run(_op_create(), target)
		"add", "set", "attach", "connect", "remove", "list":
			_run_edit(target)
		_:
			printerr("GB_SCENE: unknown --op " + _op)
			_exit = 2
	quit(_exit)


func _run(work: Variant, target: String) -> void:
	if work == null:
		_exit = 2
		return
	_save(work, target)


func _parse_args() -> void:
	for a_v in OS.get_cmdline_user_args():
		var a := String(a_v)
		if a.begins_with("--op="):
			_op = a.trim_prefix("--op=")
		elif a.begins_with("--scene="):
			_scene = a.trim_prefix("--scene=")
		elif a.begins_with("--parent="):
			_parent = a.trim_prefix("--parent=")
		elif a.begins_with("--name="):
			_name = a.trim_prefix("--name=")
		elif a.begins_with("--type="):
			_type = a.trim_prefix("--type=")
		elif a.begins_with("--inst="):
			_inst = a.trim_prefix("--inst=")
		elif a.begins_with("--node="):
			_node = a.trim_prefix("--node=")
		elif a.begins_with("--props="):
			_props = a.trim_prefix("--props=")
		elif a.begins_with("--prop="):
			_prop = a.trim_prefix("--prop=")
		elif a.begins_with("--value="):
			_value = a.trim_prefix("--value=")
		elif a.begins_with("--script="):
			_script = a.trim_prefix("--script=")
		elif a.begins_with("--signal="):
			_signal = a.trim_prefix("--signal=")
		elif a.begins_with("--to="):
			_to = a.trim_prefix("--to=")
		elif a.begins_with("--method="):
			_method = a.trim_prefix("--method=")
		elif a.begins_with("--save-as="):
			_save_as = a.trim_prefix("--save-as=")


func _open() -> Node:
	var ps: PackedScene = load(_scene)
	if ps == null:
		printerr("GB_SCENE: cannot load " + _scene + " (does it exist? op=create makes one)")
		return null
	var node: Node = ps.instantiate()
	if node == null:
		printerr("GB_SCENE: instantiate() returned null for " + _scene)
		return null
	return node


func _resolve(root: Node, path: String) -> Node:
	if path == "" or path == "." or path == root.name:
		return root
	var cleaned := path.trim_prefix(root.name + "/")
	var got = root.get_node_or_null(cleaned)
	return got if got is Node else null


func _run_edit(target: String) -> void:
	var root := _open()
	if root == null:
		_exit = 2
		return
	var ok := true
	match _op:
		"add":
			ok = _do_add(root)
		"set":
			ok = _do_on_node(root, _apply_props)
		"attach":
			ok = _do_on_node(root, _apply_script)
		"connect":
			ok = _do_connect(root)
		"remove":
			ok = _do_remove(root)
		"list":
			pass
	if ok:
		if _op == "list":
			_report(root, _scene, false)
		else:
			_save(root, target)
	_exit = 0 if ok else 2


func _op_create() -> Node:
	if _type == "":
		printerr("GB_SCENE: op=create needs --type=Node2D (or any ClassDB class)")
		return null
	# An unnamed root is a broken .tscn: ClassDB.instantiate() gives the root no name, and Godot
	# serialises `[node name="" …]`, which the scanner and the engine both reject. Refuse it here too,
	# so the instrument cannot write the broken file even if called directly (the Python lane refuses
	# it before the boot; this is the second door).
	if _name == "":
		printerr("GB_SCENE: op=create needs --name=Main (the root node's name) — an unnamed root is a broken scene")
		return null
	if not ClassDB.class_exists(_type) or not ClassDB.is_parent_class(_type, "Node"):
		printerr("GB_SCENE: " + _type + " is not a Node class, so no such node can be created")
		return null
	var root: Node = ClassDB.instantiate(_type)
	if root == null:
		printerr("GB_SCENE: could not instantiate " + _type)
		return null
	if _name != "":
		root.name = _name
	if _props != "" or _prop != "":
		_apply_props(root)
	return root


func _do_add(root: Node) -> bool:
	if _name == "":
		printerr("GB_SCENE: op=add needs --name=Score (a node name)")
		return false
	if "/" in _name:
		printerr("GB_SCENE: node names may not contain '/' (use --parent=UI/Deep and --name=Leaf)")
		return false
	var parent := _resolve(root, _parent)
	if parent == null:
		printerr("GB_SCENE: no node at " + _parent + " in " + _scene +
				 " — op=add creates missing intermediates, so this path is probably a typo")
		return false
	var child: Node = null
	if _inst != "":
		var ps: PackedScene = load(_inst)
		if ps == null:
			printerr("GB_SCENE: cannot instantiate " + _inst)
			return false
		child = ps.instantiate()
	else:
		var cls := _type if _type != "" else "Node"
		if not ClassDB.class_exists(cls) or not ClassDB.is_parent_class(cls, "Node"):
			printerr("GB_SCENE: " + cls + " is not a Node class, so nothing can be added")
			return false
		child = ClassDB.instantiate(cls)
	if child == null:
		printerr("GB_SCENE: could not create the node")
		return false
	child.name = _name
	parent.add_child(child)
	# owner AFTER add_child, or Godot refuses it and the node is silently not saved
	child.owner = root
	_apply_props(child)
	return true


func _do_on_node(root: Node, fn: Callable) -> bool:
	var node := _resolve(root, _node)
	if node == null:
		printerr("GB_SCENE: no node at " + _node + " in " + _scene)
		return false
	return fn.call(node)


func _apply_props(node: Node) -> bool:
	var pairs: Array[String] = []
	if _props != "":
		for p_v in _props.split(";"):
			var p := String(p_v).strip_edges()
			if p != "":
				pairs.append(p)
	if _prop != "":
		pairs.append(_prop + ":" + _value)
	if pairs.is_empty():
		return true
	var wanted := {}
	for p in node.get_property_list():
		wanted[String(p["name"])] = true
	for pair_v in pairs:
		var pair := String(pair_v)
		var idx := pair.find(":")
		if idx <= 0:
			printerr("GB_SCENE: property must be written name:value, got " + pair)
			return false
		var key := pair.substr(0, idx).strip_edges()
		var raw := pair.substr(idx + 1)
		if not wanted.has(key):
			var names: Array[String] = []
			for p2 in node.get_property_list():
				var n2 := String(p2["name"])
				if n2.begins_with(key.substr(0, mini(3, key.length()))):
					names.append(n2)
			printerr("GB_SCENE: %s (%s) has no property '%s'. Closest: %s" %
					 [node.name, node.get_class(), key, ", ".join(names.slice(0, 6))])
			return false
		node.set(key, _coerce(raw))
	return true


func _apply_script(node: Node) -> bool:
	if _script == "":
		printerr("GB_SCENE: op=attach needs --script=res://scripts/main.gd")
		return false
	var scr: Script = load(_script)
	if scr == null:
		printerr("GB_SCENE: cannot load script " + _script +
				 " — fix its parse errors first (godot_cli_lint names the line)")
		return false
	node.set_script(scr)
	return true


func _do_connect(root: Node) -> bool:
	var src := _resolve(root, _node)
	if src == null:
		printerr("GB_SCENE: no node at " + _node)
		return false
	if _signal == "":
		printerr("GB_SCENE: op=connect needs --signal=pressed")
		return false
	# ClassDB, not get_signal_list(): the instance only reports the signals its own script
	# declares plus Node's core ones, so `pressed` on a Button looked absent while it is real.
	if not ClassDB.class_has_signal(src.get_class(), _signal):
		var known: Array[String] = []
		var all := ClassDB.class_get_signal_list(src.get_class())
		all.reverse()   # most-derived first: Button's own signals sit behind 30 inherited ones
		for s in all:
			var n := String(s["name"])
			if not n.begins_with("_") and not known.has(n):
				known.append(n)
		printerr("GB_SCENE: %s has no signal '%s'. It emits: %s" %
				 [src.name, _signal, ", ".join(known.slice(0, 14))])
		return false
	var dst := _resolve(root, _to)
	if dst == null:
		printerr("GB_SCENE: no target node at " + _to)
		return false
	if _method == "":
		printerr("GB_SCENE: op=connect needs --method=on_pressed")
		return false
	if not dst.has_method(_method):
		printerr("GB_SCENE: %s has no method '%s' — write the handler first, then connect" %
				 [dst.name, _method])
		return false
	var err := src.connect(_signal, Callable(dst, _method), CONNECT_PERSIST)
	if err != OK:
		printerr("GB_SCENE: connect() failed: " + error_string(err))
		return false
	return true


func _do_remove(root: Node) -> bool:
	var node := _resolve(root, _node)
	if node == null or node == root:
		printerr("GB_SCENE: nothing to remove at " + _node)
		return false
	node.owner = null
	root.remove_child(node)
	node.free()
	return true


func _coerce(text: String) -> Variant:
	var t := text.strip_edges()
	if t == "true":
		return true
	if t == "false":
		return false
	if t.contains(","):
		var parts := t.split(",")
		var nums: Array[float] = []
		for p in parts:
			var s := String(p).strip_edges()
			if not s.is_valid_float():
				return t
			nums.append(float(s))
		match nums.size():
			2:
				return Vector2(nums[0], nums[1])
			3:
				return Vector3(nums[0], nums[1], nums[2])
			4:
				return Color(nums[0], nums[1], nums[2], nums[3])
			_:
				return t
	var parsed = JSON.parse_string(t)
	if parsed != null:
		return parsed
	if t.is_valid_int():
		return int(t)
	if t.is_valid_float():
		return float(t)
	return t


func _save(root: Node, target: String) -> void:
	var ps := PackedScene.new()
	var err := ps.pack(root)
	if err != OK:
		printerr("GB_SCENE: pack() failed: " + error_string(err))
		_exit = 3
		return
	DirAccess.make_dir_recursive_absolute(target.get_base_dir())
	err = ResourceSaver.save(ps, target)
	if err != OK:
		printerr("GB_SCENE: could not write " + target + ": " + error_string(err))
		_exit = 3
		return
	_report(root, target, true)


func _report(root: Node, target: String, saved: bool) -> void:
	var nodes: Array = []
	_collect(root, "", nodes)
	print("%s %s" % [RESULT_PREFIX, JSON.stringify({"scene": {"path": target, "saved": saved,
		"op": _op, "nodes": nodes}})])


func _collect(node: Node, prefix: String, out: Array) -> void:
	var path: String = node.name if prefix == "" else prefix + "/" + node.name
	var scr: Script = node.get_script()
	out.append({"path": path, "type": node.get_class(),
				"script": String(scr.resource_path) if scr != null else ""})
	if out.size() > 4000:
		return
	for c in node.get_children():
		_collect(c, path, out)
