class_name GB
extends RefCounted
# gamebuilder assertion helper — the pass/fail source of truth for `godot_cli_test`.
#
# GDScript cannot catch a runtime error, so a test that merely "did not crash" proves
# nothing. Tests must assert through GB: each failed expectation is recorded on a
# reporter node that the harness owns, and the harness's exit code reflects it.
#
# Usage in res://tests/test_something.gd:
#
#   extends RefCounted
#   func test_score_increases() -> void:
#       GB.expect_eq(2 + 2, 4, "score maths")
#       GB.expect_true(is_instance_valid(node), "node attached")

static func _reporter() -> Node:
	var ml = Engine.get_main_loop()
	if ml is SceneTree:
		return (ml as SceneTree).root.get_node_or_null("GBReporter")
	return null


static func _fail(msg: String) -> void:
	var r := _reporter()
	if r != null:
		r.call("record_failure", msg)
		printerr("GB_ASSERT: " + msg)
	else:
		# No harness attached — say so loudly rather than silently passing.
		printerr("GB_ASSERT (no harness): " + msg)


static func expect(cond: bool, msg: String = "condition") -> bool:
	if not cond:
		_fail("expected true: " + msg)
	return cond


static func expect_true(value: bool, msg: String = "condition") -> bool:
	return expect(value, msg)


static func expect_false(value: bool, msg: String = "condition") -> bool:
	if value:
		_fail("expected false: " + msg)
	return not value


static func expect_eq(actual: Variant, expected: Variant, msg: String = "equality") -> bool:
	if actual != expected:
		_fail("%s: expected %s, got %s" % [msg, str(expected), str(actual)])
		return false
	return true


static func expect_ne(actual: Variant, other: Variant, msg: String = "inequality") -> bool:
	if actual == other:
		_fail("%s: expected value to differ from %s" % [msg, str(other)])
		return false
	return true


static func expect_near(actual: float, expected: float, epsilon: float = 0.0001,
                        msg: String = "approx equality") -> bool:
	if absf(actual - expected) > epsilon:
		_fail("%s: expected %f +/- %f, got %f" % [msg, expected, epsilon, actual])
		return false
	return true


static func expect_lt(actual: float, bound: float, msg: String = "less than") -> bool:
	if not (actual < bound):
		_fail("%s: expected %f < %f" % [msg, actual, bound])
		return false
	return true


static func expect_gt(actual: float, bound: float, msg: String = "greater than") -> bool:
	if not (actual > bound):
		_fail("%s: expected %f > %f" % [msg, actual, bound])
		return false
	return true


static func expect_has(container: Variant, item: Variant, msg: String = "membership") -> bool:
	if container is Array and not (container as Array).has(item):
		_fail("%s: array does not contain %s" % [msg, str(item)])
		return false
	if container is Dictionary and not (container as Dictionary).has(item):
		_fail("%s: dictionary has no key %s" % [msg, str(item)])
		return false
	if container is String and not (container as String).contains(String(item)):
		_fail("%s: string does not contain %s" % [msg, str(item)])
		return false
	return true


static func expect_valid(obj: Variant, msg: String = "instance validity") -> bool:
	if not is_instance_valid(obj):
		_fail("%s: instance is null or freed" % msg)
		return false
	return true


static func expect_eq_approx_dict(actual: Dictionary, expected: Dictionary,
                                 epsilon: float = 0.0001, msg: String = "dict") -> bool:
	for k in expected.keys():
		if not actual.has(k):
			_fail("%s: missing key %s" % [msg, str(k)])
			return false
		if absf(float(actual[k]) - float(expected[k])) > epsilon:
			_fail("%s[%s]: expected %f got %f" % [msg, str(k), float(expected[k]), float(actual[k])])
			return false
	return true
