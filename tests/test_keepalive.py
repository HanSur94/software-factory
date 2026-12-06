"""The board starts the orchestrator when GitHub drops its schedule (factory/keepalive.py)."""
from factory import keepalive

NOW = 1_795_000_000.0


def _tick(state, last_run_minutes_ago, answer="ok"):
    started = []
    found = keepalive.tick(["o/game"], state, NOW, 40, last=lambda repo: NOW - last_run_minutes_ago * 60,
                           start=lambda repo: started.append(repo) or answer)
    return found, started


def test_a_recent_scheduled_run_needs_no_help():
    assert _tick({}, 10) == ([], [])


def test_a_dropped_schedule_is_replaced_once():
    state = {}
    assert _tick(state, 300) == (["o/game"], ["o/game"])
    assert _tick(state, 300) == ([], [])          # started here a moment ago


def test_a_workflow_without_the_input_is_left_alone():
    state = {}
    assert _tick(state, 300, answer="unsupported") == ([], ["o/game"])
    assert _tick(state, 300) == ([], [])          # not asked again


# ---- the map after a merge -------------------------------------------------------------------------------------

def _map_tick(state, status, answer="ok"):
    started = []
    found = keepalive.map_tick(["o/game"], state, NOW, lambda repo: status, start=lambda repo: started.append(repo) or answer)
    return found, started


def test_a_merge_past_the_map_starts_the_orchestrator_once():
    state = {}
    moved = {"enabled": True, "head": "a" * 40, "tried": "a" * 40, "base_head": "b" * 40}
    assert _map_tick(state, moved) == (["o/game"], ["o/game"])
    assert state["o/game"]["kicked"] == NOW          # counts as a run for the schedule's stand-in too
    assert _map_tick(state, moved) == ([], [])       # the same commit is not asked for twice
    assert _map_tick(state, {**moved, "base_head": "c" * 40}) == (["o/game"], ["o/game"])   # the next merge is


def test_a_project_without_a_map_yet_gets_its_first_one():
    assert _map_tick({}, {"enabled": True, "head": "", "tried": "", "base_head": "b" * 40}) == (["o/game"], ["o/game"])


def test_a_current_map_a_failed_try_and_a_switched_off_map_start_nothing():
    head = "b" * 40
    assert _map_tick({}, {"enabled": True, "head": head, "base_head": head}) == ([], [])
    assert _map_tick({}, {"enabled": True, "head": "a" * 40, "tried": head, "base_head": head}) == ([], [])   # the sweep retries itself
    assert _map_tick({}, {"enabled": False, "head": "a" * 40, "base_head": head}) == ([], [])
    assert _map_tick({}, {"enabled": True, "head": "a" * 40, "base_head": ""}) == ([], [])   # GitHub did not answer
    assert _map_tick({"o/game": {"kicked": 0.0, "paused": True}}, {"enabled": True, "head": "", "base_head": head}) == ([], [])
