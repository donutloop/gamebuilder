extends SceneTree
# gb_perturb.gd — one engine boot that plays the scene **twice per claim**: once untouched, once with
# a single variable deliberately moved — and prints what the game said about itself in each arm.
#
# Why this file exists (`core/counterfactual.py` has the argument in full): the paper's four
# instruments are deduction, induction, abduction and *counterfactual reasoning*, and a loop that
# only ever observes "operates within a self-referential data loop, potentially leading to epistemic
# drift" — its cure is "controlled perturbation, measurement, and recalibration". Every causal
# sentence this harness used to produce ("the score rises because eating grows the snake") was prose
# from a model, believed by a model. Here the loop intervenes and reads the number.
#
# What makes the comparison worth its GPU seat, in the harness's terms:
#   * both arms of one claim run under the **same** schedule and the **same** frozen RNG seed, so the
#     intervention is the only difference between them — a different input sequence would make the
#     whole lane a story about noise;
#   * the intervention is **read back**. `before`/`immediate`/`effective` come out of the engine, so
#     "nothing changed" can be told apart from "nothing could be changed" — and only the first of
#     those is allowed to be a refutation (`inconclusive` is the other one's verdict);
#   * a `factorial_effect` claim runs **four** arms — untouched, factor A, factor B, both — under one
#     seed, because an effect that exists only when two levers move together is invisible to a lane that
#     moves one at a time, and would be concluded away as "neither of these is a cause";
#   * the judge is not here. This file prints facts under one `GB_RESULT` line; `evaluate()` in
#     Python decides, so the chip, the quality bar and the ledger all read one opinion (AGENTS.md's
#     "two voices, one fact" rule, which this project has been bitten by three times).
#
# Exit codes are about the *run*, never about a claim: 0 = at least one claim produced two arms,
# 1 = no scene / no claims, 4 = the claims file is unusable, 6 = collected nothing, 7 = deadline.
# An action that is not mapped is a per-claim fact (`applied: false`), not an exit code: a claim whose
# gauge could not move must reach the judge as an *accusation against the gauge*, never as a green tick.

const RESULT_PREFIX := "GB_RESULT"
const RECORDER_SCRIPT := "res://tools/gb_spec.gd"

var _scene := ""
var _claims_path := ""
var _seed := 0
var _max_frames := 180
var _deadline := 90.0
var _sample_every := 1
var _exit := 0
var _warnings: Array = []
var _claims: Array = []

var _missing_seen: Dictionary = {}


func _init() -> void:
	_parse_args()
	if _deadline > 0.0:
		var watchdog := create_timer(_deadline)
		watchdog.timeout.connect(_on_deadline)

	if _claims_path == "":
		_emit({"ok": false, "kind": "perturb", "error": "no claims to test",
		       "hint": "pass claims='.gamebuilder/perturb/claims.json' (godot_cli_perturb writes it "
		               + "from the production plan)"})
		quit(1)
		return

	_scene = String(ProjectSettings.get_setting("application/run/main_scene", _scene))
	if _scene == "":
		_emit({"ok": false, "kind": "perturb", "error": "no scene to play",
		       "hint": "pass scene='res://main.tscn' or set application/run/main_scene"})
		quit(1)
		return
	var path := _scene if _scene.begins_with("res://") else ("res://" + _scene.trim_prefix("/"))
	if not ResourceLoader.exists(path):
		_emit({"ok": false, "kind": "perturb", "error": "scene not found", "scene": _scene,
		       "hint": "godot_cli_scene can create it; godot_cli_validate explains a script that errors in _ready"})
		quit(1)
		return

	_claims = _load_claims()
	if _exit == 4:
		_emit({"ok": false, "kind": "perturb", "error": "claims file unusable",
		       "claims": _claims_path, "warnings": _warnings})
		quit(4)
		return
	if _claims.is_empty():
		_emit({"ok": false, "kind": "perturb", "error": "the claims file held no claims",
		       "claims": _claims_path, "warnings": _warnings})
		quit(1)
		return

	var results: Array = []
	for i in range(_claims.size()):
		var claim: Dictionary = _claims[i] as Dictionary
		results.append(await _experiment(claim))

	var measured: int = 0
	for r in results:
		if (r as Dictionary).get("arms", {}).has("baseline") and (r as Dictionary).get("arms", {}).has("perturbed"):
			measured += 1
	if measured == 0:
		_exit = 6

	var facts := {
		"ok": _exit != 6 and _exit != 7,
		"kind": "perturb",
		"scene": _scene,
		"seed": _seed,
		"frames": maxi(1, _max_frames),
		"claims": results,
		"measured": measured,
		"instrumented": _any_reported(results),
		"warnings": _warnings,
	}
	_emit(facts)
	quit(_exit)


func _on_deadline() -> void:
	_emit({"ok": false, "kind": "perturb", "error": "the experiment timed out",
	       "claims_requested": _claims.size(),
	       "hint": "lower frames, or the scene hangs on _ready (an await that never resumes)"})
	quit(7)


func _parse_args() -> void:
	for arg in OS.get_cmdline_user_args():
		var s := String(arg)
		if s.begins_with("--scene="):
			_scene = s.substr(8)
		elif s.begins_with("--claims="):
			_claims_path = s.substr(9)
		elif s.begins_with("--seed="):
			_seed = int(s.substr(7))
		elif s.begins_with("--frames="):
			_max_frames = int(s.substr(9))
		elif s.begins_with("--sample-every="):
			_sample_every = maxi(1, int(s.substr(15)))
		elif s.begins_with("--deadline="):
			_deadline = float(s.substr(11))


func _load_claims() -> Array:
	var p := _claims_path
	if not (p.begins_with("res://") or p.begins_with("user://")):
		p = "res://" + p.trim_prefix("/")
	if not FileAccess.file_exists(p):
		_exit = 4
		_warnings.append("claims file %s does not exist" % p)
		return []
	var parsed: Variant = JSON.parse_string(FileAccess.get_file_as_string(p))
	if typeof(parsed) != TYPE_ARRAY:
		_exit = 4
		_warnings.append("claims file %s is not a JSON array of {id, kind, …}" % p)
		return []
	return parsed as Array


# ------------------------------------------------------------------ one experiment
func _experiment(claim: Dictionary) -> Dictionary:
	var cid := String(claim.get("id", "?"))
	var kind := String(claim.get("kind", ""))
	var out := {"id": cid, "kind": kind, "applied": false, "error": "",
	            "requested": null, "before": null, "immediate": null, "effective": null,
	            "target": "", "arms": {}, "attempts": {}}

	# Both arms share one schedule and one RNG seed. Drawn from the *claim's* index so claim 3 is not
	# a replay of claim 0, and identical across the two arms of this claim.
	var trial := _seed * 1000003 + _claims.find(claim)
	# The action an `input_effect` claim is *about* is excluded from the shared schedule. Pressing it in
	# the baseline too would make the two arms differ by nothing while the loop still called the second
	# arm "perturbed" — and a true claim ("pressing boost raises the score") would come back REFUTED
	# because the control group had pressed it as well. The intervention must be the only difference.
	# §3.3's factorial design: two interventions, four arms, one engine boot. The single-lever lane
	# structurally cannot see an interaction — "the score only climbs when *both* the pitch and the
	# assist are on" comes back inert from each lever alone, and the loop would conclude that neither is
	# a cause. The arms are baseline / a / b / ab, all under one seed and one schedule, so the only
	# difference between them is what the loop changed on purpose.
	var factors: Array = claim.get("factors", []) as Array
	if kind == "factorial_effect":
		# Not silently downgraded: a factorial claim that arrived with one factor would otherwise run as
		# a two-arm claim and report a verdict the design never asked for. Say it is broken instead.
		if typeof(factors) != TYPE_ARRAY or factors.size() != 2:
			out["error"] = "a factorial_effect claim needs exactly two entries in `factors`, got %d" % (
				0 if typeof(factors) != TYPE_ARRAY else factors.size())
			out["arms"]["baseline"] = await _arm(claim, _schedule(trial, ""), trial, [], "baseline")
			return out
		return await _factorial(claim, factors, trial, out)

	var schedule := _schedule(trial, String(claim.get("action", "")) if kind == "input_effect" else "")

	var baseline := await _arm(claim, schedule, trial, [], "off")
	out["arms"]["baseline"] = baseline
	var perturbed := await _arm(claim, schedule, trial, [claim], "on")
	out["arms"]["perturbed"] = perturbed
	out["attempts"] = perturbed.get("attempt", {})
	perturbed.erase("attempt")

	out["applied"] = bool(perturbed.get("applied", false))
	out["error"] = String(perturbed.get("error", ""))
	out["requested"] = perturbed.get("requested", null)
	out["before"] = perturbed.get("before", null)
	out["immediate"] = perturbed.get("immediate", null)
	out["effective"] = perturbed.get("effective", null)
	out["target"] = String(perturbed.get("target", ""))
	if not bool(out["applied"]) and String(out["error"]) == "":
		out["error"] = "the harness ran the perturbed arm but the intervention did not register"
	return out


func _factorial(claim: Dictionary, factors: Array, trial: int, out: Dictionary) -> Dictionary:
	out["factors"] = factors
	var excluded := ""
	for f in factors:
		var fd := f as Dictionary
		if String(fd.get("kind", "")) == "input_effect":
			excluded = String(fd.get("action", ""))
	# Every action a factor presses is excluded from the shared schedule: pressing it in the baseline
	# too would make the arms differ by nothing while the loop still called one of them "perturbed".
	var schedule := _schedule(trial, excluded)
	var names := ["baseline", "a", "b", "ab"]
	var combos := [[], [0], [1], [0, 1]]
	var applied_all := true
	var errors: Array = []
	for i in names.size():
		var active: Array = []
		for j in (combos[i] as Array):
			active.append(factors[int(j)])
		var arm := await _arm(claim, schedule, trial, active, names[i])
		out["arms"][names[i]] = arm
		if i > 0:
			# The baseline has nothing to apply, so "did the intervention land" is asked of the arms
			# that were supposed to change something — and it is asked of **every** factor in them.
			# A factorial whose `ab` arm only got one factor applied is not an interaction test, it is
			# a single-lever test wearing four arms.
			if not bool(arm.get("applied", false)):
				applied_all = false
				if String(arm.get("error", "")) != "":
					errors.append(String(arm.get("error", "")))
		out["attempts"][names[i]] = arm.get("attempt", {})
		arm.erase("attempt")
	var ab: Dictionary = out["arms"].get("ab", {}) as Dictionary
	out["applied"] = applied_all
	out["error"] = "; ".join(errors)
	out["requested"] = (ab.get("requested", null))
	out["before"] = (ab.get("before", null))
	out["immediate"] = (ab.get("immediate", null))
	out["effective"] = (ab.get("effective", null))
	out["target"] = String(ab.get("target", ""))
	if not bool(out["applied"]) and String(out["error"]) == "":
		out["error"] = "an arm ran but one of the two interventions did not register"
	return out


func _arm(claim: Dictionary, schedule: Array, trial: int, active: Array, tag: String) -> Dictionary:
	# A project setting has to be changed **before** the scene is built: the physics world, the audio
	# bus layout and the time scale are all read as the tree comes into being, so a setting changed
	# afterwards is a setting the arm never actually ran under — and "nothing changed" from that would
	# be a false accusation against the game. Node properties are the opposite case: they are applied
	# after one processed frame, because a node built inside `_ready()` does not exist before it.
	# `active` is the list of interventions this arm runs — empty for a baseline, one for an ordinary
	# claim, two for a factorial arm — so every one of those rules is applied per factor, not per claim.
	# Two timings, decided **per factor** rather than per claim: a project setting must change before the
	# scene is built (the physics world and the time scale are read as the tree comes into being), while a
	# node property can only be set after it exists — a node built inside `_ready()` is not there yet. A
	# factorial arm mixes both kinds, so each factor keeps its own slot in `parts` and is applied at its
	# own moment; applying a property to a `null` game "because the arm is early" is a crash wearing an
	# optimisation, which is what one `early` flag for the whole arm would have done.
	var early_idx: Array = []
	var late_idx: Array = []
	for ai in active.size():
		if String((active[ai] as Dictionary).get("kind", "")) == "setting_effect":
			early_idx.append(ai)
		else:
			late_idx.append(ai)
	var parts: Array = []
	for ai in active.size():
		parts.append(null)
	var attempt := {"applied": active.size() == 0, "error": "", "requested": null, "before": null,
	                "immediate": null, "effective": null, "target": "", "restore": null,
	                "parts": parts}
	var packed: PackedScene
	if not early_idx.is_empty():
		parts = _apply_subset(active, early_idx, null, parts)
		attempt["parts"] = parts
		packed = ResourceLoader.load(_scene if _scene.begins_with("res://")
		                             else ("res://" + _scene.trim_prefix("/")), "",
		                             ResourceLoader.CACHE_MODE_REPLACE) as PackedScene
	else:
		packed = ResourceLoader.load(_scene if _scene.begins_with("res://")
		                             else ("res://" + _scene.trim_prefix("/")), "",
		                             ResourceLoader.CACHE_MODE_REUSE) as PackedScene
	if packed == null:
		return {"loaded": false, "frames": 0, "reported": false,
		        "values": {}, "lists": {}, "states": {}, "events": [], "applied": false,
		        "error": "scene did not load in this arm", "requested": null, "before": null,
		        "immediate": null, "effective": null, "target": "", "attempt": attempt}

	# The same seed for both arms: the game's own randomness is frozen identically, so the only
	# difference between the arms is the thing the loop changed on purpose.
	seed(trial)

	var recorder := _make_recorder()
	get_root().add_child(recorder)
	if recorder.has_method("reset_for_trial"):
		recorder.reset_for_trial()

	var game: Node = packed.instantiate(PackedScene.GEN_EDIT_STATE_INSTANCE)
	game.name = "GBPerturb_%s_%s" % [String(claim.get("id", "c")).replace("/", "-"), tag]
	get_root().add_child(game)
	await process_frame                                    # let _ready/_enter_tree run

	if not late_idx.is_empty():
		parts = _apply_subset(active, late_idx, game, parts)
		attempt["parts"] = parts
		attempt = _roll_up(active, parts, attempt)

	var held := int(claim.get("hold_frames", 6))
	var pressed: Array = []
	var press_frame := int(claim.get("frame", 4))
	for f in range(maxi(1, _max_frames)):
		for s in schedule:
			var step: Dictionary = s as Dictionary
			if int(step.get("frame", -1)) == f:
				var action := String(step.get("action", ""))
				if bool(step.get("press", true)):
					_press(action, f, pressed)
				else:
					_release(action)
		if f == press_frame:
			# Each factor's own action is pressed in the arms that carry it and never in a baseline
			# that does not. `applied` above is the InputMap's answer, not this function's hope.
			for pi in range(active.size()):
				var pf := active[pi] as Dictionary
				if String(pf.get("kind", "")) != "input_effect":
					continue
				var parts_a: Array = attempt.get("parts", []) as Array
				if pi < parts_a.size() and bool((parts_a[pi] as Dictionary).get("applied", false)):
					_press(String(pf.get("action", "")), f, pressed)
					attempt["pressed"] = true
		if held > 0 and f == press_frame + held:
			for pf2 in active:
				if String((pf2 as Dictionary).get("kind", "")) == "input_effect":
					_release(String((pf2 as Dictionary).get("action", "")))
		await process_frame
		if recorder.has_method("snapshot") and f % _sample_every == 0:
			recorder.snapshot(f)
			# The harness reads the live node tree itself. Why both samplers exist: `snapshot` records
			# what the game chose to say, and a game that mirrors a lever into an observable satisfies a
			# claim with theatre. A value read off the node was not authored by a reporting call, so the
			# judge can prefer it — and can refuse to believe either when the two disagree.
			if recorder.has_method("sample_tree"):
				recorder.sample_tree(game)

	if active.size() > 0:
		# Read every factor back from the running game — not from what `_apply` hoped. The per-factor
		# `parts` are what let the judge name *which* lever would not move when one of two failed to
		# land, instead of blaming the game for an experiment the harness never completed.
		var parts2: Array = attempt.get("parts", []) as Array
		var all_applied := true
		for fi in range(active.size()):
			var fac := active[fi] as Dictionary
			var fk := String(fac.get("kind", ""))
			if fi >= parts2.size() or parts2[fi] == null:
				all_applied = false
				attempt["error"] = String(attempt["error"]) + ("; " if String(attempt["error"]) != "" else "") \
				                  + "%s: never applied" % String(fac.get("kind", "?"))
				continue
			var part: Dictionary = parts2[fi] as Dictionary
			if fk == "property_effect":
				part["effective"] = _read_back(fac, game)
			elif fk == "setting_effect":
				part["effective"] = ProjectSettings.get_setting(String(fac.get("setting", "")), null)
				if part.get("restore") != null:
					ProjectSettings.set_setting(String(fac.get("setting", "")), part["restore"])
					part["restored"] = true
			elif fk == "input_effect" and bool(part.get("applied")):
				part["effective"] = true
			if not bool(part.get("applied", false)):
				all_applied = false
				if String(part.get("error", "")) != "":
					attempt["error"] = String(attempt["error"]) + ("; " if String(attempt["error"]) != "" else "") \
					                  + "%s: %s" % [String(fac.get("target", fac.get("action", fac.get("setting", "?")))),
					                                 String(part.get("error", ""))]
		attempt["applied"] = all_applied and parts2.size() == active.size()
		if parts2.size() == 1 and parts2[0] != null:
			# One factor: the roll-up fields are the single factor's own, exactly as a plain claim
			# reported them before the factorial existed.
			attempt["requested"] = (parts2[0] as Dictionary).get("requested", null)
			attempt["before"] = (parts2[0] as Dictionary).get("before", null)
			attempt["immediate"] = (parts2[0] as Dictionary).get("immediate", null)
			attempt["effective"] = (parts2[0] as Dictionary).get("effective", null)
			attempt["target"] = String((parts2[0] as Dictionary).get("target", ""))

	var data: Dictionary = {}
	if recorder.has_method("dump"):
		data = recorder.dump()
	var reported: bool = bool(data.get("reported", false))

	for action in pressed:
		Input.action_release(String(action))
	get_root().remove_child(game)
	game.free()
	get_root().remove_child(recorder)
	recorder.free()

	return {
		"loaded": true,
		"frames": maxi(1, _max_frames),
		"reported": reported,
		"values": data.get("values", {}),
		"lists": data.get("lists", {}),
		"states": data.get("states", {}),
		"events": data.get("events", []),
		# What the harness read off the live tree, kept in a *separate* bag from the game's own reports
		# on purpose: merging them would let a reporting call overwrite an instrument reading, which is
		# the exact confusion this exists to detect. `observed_capped` travels with it so a truncated
		# inventory can never be read as "there is nothing else in the scene".
		"observed": data.get("observed", {}),
		"observed_capped": bool(data.get("observed_capped", false)),
		"schedule": schedule,
		"applied": attempt["applied"],
		"error": attempt["error"],
		"requested": attempt["requested"],
		"before": attempt["before"],
		"immediate": attempt["immediate"],
		"effective": attempt["effective"],
		"target": attempt["target"],
		"attempt": attempt,
	}


# ------------------------------------------------------------------- interventions
func _apply_subset(active: Array, idx: Array, game: Node, parts: Array) -> Array:
	# Apply the factors named by `idx` into the slots they own in `parts`, so the read-back loop can still
	# address a factor by index after two different moments in one arm's life.
	for k in idx:
		var i := int(k)
		var fac := active[i] as Dictionary
		var part := _apply(fac, game)
		if game == null and part.get("restore") == null and String(fac.get("kind", "")) == "setting_effect":
			part["restore"] = ProjectSettings.get_setting(String(fac.get("setting", "")), null)
		parts[i] = part
	return parts


func _roll_up(active: Array, parts: Array, attempt: Dictionary) -> Dictionary:
	# `applied` is an AND over the factors this arm carries: a factorial arm where only one of the two
	# interventions landed is not an interaction test, it is a single-lever test in four arms.
	var errs: Array = []
	var applied_all := active.size() > 0
	for i in range(active.size()):
		var part: Dictionary = parts[i] if i < parts.size() and parts[i] != null else {}
		if part.is_empty() or not bool(part.get("applied", false)):
			applied_all = false
			var msg := String(part.get("error", ""))
			errs.append("%s: %s" % [String(part.get("target", (active[i] as Dictionary).get("kind", "?"))),
			                        msg if msg != "" else "never applied"])
	attempt["applied"] = applied_all
	attempt["error"] = "; ".join(errs)
	if parts.size() == 1 and parts[0] != null:
		# One factor: the roll-up fields are that factor's own, byte for byte what a plain claim reported
		# before the four-arm design existed.
		var only := parts[0] as Dictionary
		attempt["requested"] = only.get("requested", null)
		attempt["before"] = only.get("before", null)
		attempt["immediate"] = only.get("immediate", null)
		attempt["effective"] = only.get("effective", null)
		attempt["target"] = String(only.get("target", ""))
		attempt["restore"] = only.get("restore", null)
	return attempt


func _apply(claim: Dictionary, game: Node) -> Dictionary:
	var kind := String(claim.get("kind", ""))
	var attempt := {"applied": false, "error": "", "requested": null, "before": null,
	                "immediate": null, "effective": null, "target": "", "restore": null}
	if kind == "property_effect":
		var node := _resolve(claim, game)
		if node == null:
			attempt["error"] = "no node %s in the live tree (the harness instantiates %s as the game root)" % [String(claim.get("node", "")), _scene]
			return attempt
		var prop := String(claim.get("property", ""))
		if not _has_property(node, prop):
			attempt["error"] = "%s (%s) has no property %s" % [String(node.name), node.get_class(), prop]
			return attempt
		attempt["target"] = String(node.get_path())
		attempt["requested"] = claim.get("value", null)
		attempt["before"] = node.get(prop)
		node.set(prop, claim.get("value", null))
		attempt["immediate"] = node.get(prop)
		attempt["applied"] = _same(attempt["immediate"], claim.get("value", null))
		if not bool(attempt["applied"]):
			attempt["error"] = "%s.%s asked for %s and holds %s (a read-only property, or the wrong type)" % [String(node.name), prop, str(claim.get("value", null)), str(attempt["immediate"])]
		return attempt

	if kind == "setting_effect":
		var key := String(claim.get("setting", ""))
		attempt["target"] = "project setting " + key
		attempt["requested"] = claim.get("value", null)
		attempt["before"] = ProjectSettings.get_setting(key, null)
		attempt["restore"] = attempt["before"]
		ProjectSettings.set_setting(key, claim.get("value", null))
		attempt["immediate"] = ProjectSettings.get_setting(key, null)
		attempt["applied"] = _same(attempt["immediate"], claim.get("value", null))
		if not bool(attempt["applied"]):
			attempt["error"] = "the engine will not hold %s = %s (it reads back %s)" % [key, str(claim.get("value", null)), str(attempt["immediate"])]
		return attempt

	if kind == "input_effect":
		var action := String(claim.get("action", ""))
		attempt["target"] = "action " + action
		attempt["requested"] = action
		attempt["before"] = false
		attempt["applied"] = InputMap.has_action(action)
		if not bool(attempt["applied"]):
			attempt["error"] = "project.godot does not map %s, so no arm can press it" % action
		return attempt

	attempt["error"] = "unknown claim kind %s (this harness knows property_effect, setting_effect, input_effect)" % kind
	return attempt


func _read_back(claim: Dictionary, game: Node) -> Variant:
	var node := _resolve(claim, game)
	if node == null:
		return null
	return node.get(String(claim.get("property", "")))


func _resolve(claim: Dictionary, game: Node) -> Node:
	# Named, not guessed: the judge is allowed to say "the gauge could not move", and it can only do
	# that if this either found the node or says it did not. A path may be relative to the game root,
	# absolute from /root (an autoload), or a bare node name built in `_ready()` — the shape that
	# fooled a whole boot test in the spec lane, so the fallback is a real search, not a hope.
	var wanted := String(claim.get("node", ""))
	if wanted == "":
		return null
	var direct := game.get_node_or_null(NodePath(wanted))
	if direct != null:
		return direct
	var rooted := get_root().get_node_or_null(NodePath(wanted))
	if rooted != null:
		return rooted
	# The bare node name: the last path component. (`String` has no `get_string_from_file()` — that was
	# the first thing the real 4.7.2 binary caught in this file, and a bare name is the shape a game
	# built inside `_ready()` actually presents.)
	var last := wanted.get_slice("/", wanted.get_slice_count("/") - 1)
	var by_name := game.find_child(last, true, false)
	if by_name != null:
		return by_name
	return get_root().find_child(last, true, false)


func _has_property(node: Node, prop: String) -> bool:
	if prop == "" or not _is_identifier(prop):
		return false
	for p in node.get_property_list():
		if String(p.get("name", "")) == prop:
			return true
	return false


func _is_identifier(text: String) -> bool:
	for i in range(text.length()):
		var c := text[i]
		if c == "_" or (c >= "a" and c <= "z") or (c >= "A" and c <= "Z"):
			continue
		if i > 0 and c >= "0" and c <= "9":
			continue
		return false
	return text.length() > 0


func _same(a: Variant, b: Variant) -> bool:
	if a == null or b == null:
		return a == b
	if typeof(a) == typeof(b):
		return a == b
	# The claims file is JSON, so `3` arrives as a float where the property is an int and `true` is a
	# bool. Comparing types here would call a working gauge broken.
	if (typeof(a) == TYPE_INT or typeof(a) == TYPE_FLOAT) and (typeof(b) == TYPE_INT or typeof(b) == TYPE_FLOAT):
		return abs(float(a) - float(b)) < 0.000001
	if typeof(a) == TYPE_BOOL or typeof(b) == TYPE_BOOL:
		return bool(a) == bool(b)
	return String(a) == String(b)


# ------------------------------------------------------------------ shared plumbing
func _schedule(trial: int, exclude: String = "") -> Array:
	# Deterministic per (seed, claim), and drawn from the project's own mapped actions — the same rule
	# `gb_specrun.gd` follows. `ui_*`/`builtin_*` are filtered because those keys are the editor's, and
	# a harness that can quit the run it is measuring is not measuring anything. `exclude` is the action
	# this claim intervenes with, so the control arm never presses it by accident.
	var rng := RandomNumberGenerator.new()
	rng.seed = trial
	var pool: Array = []
	for a in InputMap.get_actions():
		var name := String(a)
		if name.begins_with("ui_") or name.begins_with("builtin_"):
			continue
		if exclude != "" and name == exclude:
			continue
		pool.append(name)
	pool.sort()
	var out: Array = []
	if pool.is_empty():
		return out
	var taps: int = clampi(int(_max_frames / 12), 3, 14)
	var f := rng.randi_range(2, 6)
	for i in range(taps):
		var action := String(pool[rng.randi_range(0, pool.size() - 1)])
		out.append({"action": action, "frame": f, "press": true, "tap": i})
		out.append({"action": action, "frame": f + rng.randi_range(1, 3), "press": false, "tap": i})
		f += rng.randi_range(4, 10)
		if f >= _max_frames - 2:
			break
	return out


func _press(action: String, frame: int, pressed: Array) -> void:
	if action == "":
		return
	if not InputMap.has_action(action):
		if not _missing_seen.has(action):
			_missing_seen[action] = true
			_warnings.append("the schedule pressed %s, which project.godot does not map" % action)
		return
	Input.action_press(action)
	pressed.append(action)


func _release(action: String) -> void:
	if action != "" and InputMap.has_action(action):
		Input.action_release(action)


func _make_recorder() -> Node:
	# A project that ships GBSpec as an autoload wins; otherwise the harness makes one, so a game that
	# never adopted the contract still gets sampled — and its unreported facts come back `unevidenced`.
	var existing := get_root().get_node_or_null("GBSpec")
	if existing != null and existing.has_method("report"):
		return existing
	var node := Node.new()
	node.name = "GBSpec"
	var src: GDScript = ResourceLoader.load(RECORDER_SCRIPT, "", ResourceLoader.CACHE_MODE_REUSE) as GDScript
	if src == null:
		_warnings.append("recorder %s is not available; the lane still runs and reports the gap" % RECORDER_SCRIPT)
		return node
	node.set_script(src)
	return node


func _any_reported(results: Array) -> bool:
	for r in results:
		var arms: Dictionary = (r as Dictionary).get("arms", {}) as Dictionary
		for key in arms.keys():
			if bool((arms[key] as Dictionary).get("reported", false)):
				return true
	return false


func _emit(payload: Dictionary) -> void:
	print("%s %s" % [RESULT_PREFIX, JSON.stringify(payload)])
