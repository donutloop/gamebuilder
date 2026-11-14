extends Node
# GBFeel — the feel contract's instrumented side (autoload name: `GBFeel`).
#
# The art bible promises `hit_stop_ms`, a screenshake budget and one SFX per player action. Camera
# shake and time-freezes are observable from outside a headless run; **sound is only half observable**
# — the headless run uses the Dummy audio driver, so `AudioStreamPlayer.playing` flips true for a
# stream's length without a single sample being mixed (measured on 4.7.2 arm64: 9 of 30 frames true for
# a 50 ms clip). A play edge therefore cannot say which action made which sound, or whether the clip
# had anything in it. Counting the game's own calls is what makes "the impact has a sound" checkable.
#
# `godot_cli_playtest` creates this node before the scene instantiates, so calling it is safe even in
# a project that never adopted it. Keep the method names and `pending` if you ship it as an autoload —
# the lane then reads your instance instead of making one.
#
# Sample call sites:
#   GBFeel.sfx("jump")                  next to the jump's AudioStreamPlayer.play()
#   GBFeel.hit_stop(60.0)               where the impact freeze is applied
#   GBFeel.shake(0.4, 120.0)            where the shake is requested
#   GBFeel.event("coyote_granted")      when a forgiveness window actually ate an input

var pending: Array = []
var counts: Dictionary = {}


func event(name: String, payload: Dictionary = {}) -> void:
	var e := payload.duplicate()
	e["name"] = name
	e["frame"] = int(Engine.get_process_frames())
	e["at_ms"] = int(Time.get_ticks_msec())      # not `ms`: that key belongs to the payload
	counts[name] = int(counts.get(name, 0)) + 1
	pending.append(e)


func sfx(kind: String) -> void:
	event("sfx", {"kind": kind})


func hit_stop(ms: float) -> void:
	event("hit_stop", {"ms": ms})


func shake(amplitude: float, ms: float) -> void:
	event("shake", {"amplitude": amplitude, "ms": ms})


func drain() -> Array:
	var out := pending.duplicate()
	pending.clear()
	return out
