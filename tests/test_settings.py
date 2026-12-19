"""The settings layer: settings.yaml on top of factory.yaml, and a project's overrides block."""
import pytest
import yaml

from factory import config, settings


@pytest.fixture
def overlay(tmp_path, monkeypatch):
    path = tmp_path / "settings.yaml"
    monkeypatch.setenv("FACTORY_SETTINGS", str(path))
    return path


def test_defaults_pass_their_own_check():
    assert config.problems(config.load_defaults()) == []


def test_save_writes_only_what_differs_and_load_applies_it(overlay):
    defaults = config.load_defaults()
    result = settings.save_global({"pipeline": {"modes": {"review": "gate"}, "max_plan_rounds": defaults["pipeline"]["max_plan_rounds"]},
                                   "delivery": {"auto_merge": True}})
    assert result["ok"]
    assert yaml.safe_load(overlay.read_text()) == {"pipeline": {"modes": {"review": "gate"}}, "delivery": {"auto_merge": True}}
    cfg = config.load_config()
    assert cfg["pipeline"]["modes"] == {"plan_check": "advisory", "review": "gate", "judge": "advisory",
                                        "design": "off", "design_check": "off", "tester": "off"}
    assert cfg["delivery"]["auto_merge"] is True

    # back to the default: the setting disappears from the file again
    assert settings.save_global({"pipeline": {"modes": {"review": "advisory"}}, "delivery": {"auto_merge": False}})["ok"]
    assert yaml.safe_load(overlay.read_text()) is None


def test_a_wrong_value_is_refused_and_nothing_is_written(overlay):
    result = settings.save_global({"limits": {"budget_usd_per_ticket": 0}, "roles": {"planner": {"effort": "extreme"}}})
    assert not result["ok"]
    assert any(line.startswith("limits.budget_usd_per_ticket") for line in result["problems"])
    assert any(line.startswith("roles.planner.effort") for line in result["problems"])
    assert not overlay.exists()


def test_a_job_must_name_a_known_capability(overlay):
    result = settings.save_global({"runtime": {"jobs": {"work": "mainframe"}}})
    assert not result["ok"] and "runtime.jobs.work" in result["problems"][0]


def test_raw_text_is_checked_too(overlay):
    assert settings.save_global(raw="verify:\n  satisfaction_threshold: 0.8  # strenger wäre 1.0\n")["ok"]
    assert "# strenger" in overlay.read_text()   # the person's own comments survive
    assert config.load_config()["verify"]["satisfaction_threshold"] == 0.8
    with pytest.raises(settings.SettingsError):
        settings.save_global(raw="verify: [unclosed")
    assert not settings.save_global(raw="verify:\n  satisfaction_threshold: 2\n")["ok"]


def test_a_broken_settings_file_stops_a_run_with_a_message(overlay):
    overlay.write_text("pipeline:\n  modes:\n    judge: sometimes\n")
    with pytest.raises(SystemExit) as stop:
        config.load_config()
    assert "pipeline.modes.judge" in str(stop.value)


def test_settings_can_be_switched_off(overlay, monkeypatch):
    overlay.write_text("delivery:\n  auto_merge: true\n")
    monkeypatch.setenv("FACTORY_SETTINGS", "off")
    assert config.load_config()["delivery"]["auto_merge"] is False


PROFILE = """# Profil
schema: profile/1
name: tiny
checks:
  - name: readme
    run: "test -f README.md"

# Dark, weil es ein Testprojekt ist.
overrides:
  pipeline:
    modes: { plan_check: gate }

# Danach kommt noch etwas.
env:
  A: "1"
"""


def test_overrides_block_is_replaced_and_the_rest_stays():
    new = settings.set_overrides(PROFILE, {"delivery": {"auto_merge": True}})
    assert yaml.safe_load(new)["overrides"] == {"delivery": {"auto_merge": True}}
    assert yaml.safe_load(new)["env"] == {"A": "1"}
    for comment in ("# Profil", "# Dark, weil es ein Testprojekt ist.", "# Danach kommt noch etwas."):
        assert comment in new
    assert new.replace("overrides:\n  delivery:\n    auto_merge: true\n", "X") != new


def test_overrides_block_is_added_and_removed():
    bare = "schema: profile/1\nname: tiny\nchecks:\n  - name: a\n    run: 'true'\n"
    added = settings.set_overrides(bare, {"limits": {"budget_usd_per_ticket": 5}})
    assert added.startswith(bare) and yaml.safe_load(added)["overrides"] == {"limits": {"budget_usd_per_ticket": 5}}
    assert settings.set_overrides(added, {}) == bare
    removed = settings.set_overrides(PROFILE, {})
    assert "overrides" not in yaml.safe_load(removed) and yaml.safe_load(removed)["env"] == {"A": "1"}


def test_a_wrong_project_override_stops_the_run(product):
    from factory import cli
    profile = product.repo / ".factory" / "profile.yaml"
    profile.write_text(profile.read_text() + "overrides:\n  pipeline:\n    modes: { review: maybe }\n")
    import subprocess
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "override"],
                   cwd=product.repo, check=True)
    with pytest.raises(SystemExit) as stop:
        cli.main(product.args)
    assert "pipeline.modes.review" in str(stop.value)


def test_a_prompt_changed_on_the_page_is_what_the_station_gets(overlay):
    from factory import stations
    defaults = settings.state([])["defaults"]
    original = defaults["prompts"]["stations/intake.md"]
    assert original == (config.ROOT / "stations/intake.md").read_text()
    changed = original + "\nAlways answer in short sentences.\n"
    assert settings.save_global({"prompts": {"stations/intake.md": changed}})["ok"]
    saved = yaml.safe_load(overlay.read_text())
    assert list(saved["prompts"]) == ["stations/intake.md"]          # only the changed prompt is written
    cfg = config.load_config()
    assert stations.prompt_text("stations/intake.md", cfg.get("prompts")) == changed
    assert stations.prompt_text("stations/planner.md", cfg.get("prompts")) == (config.ROOT / "stations/planner.md").read_text()
    # set back to the file's text: no override left
    assert settings.save_global({"prompts": {"stations/intake.md": original}})["ok"]
    assert yaml.safe_load(overlay.read_text()) is None


def test_a_prompt_may_only_use_the_placeholders_of_its_file(overlay):
    result = settings.save_global({"prompts": {"stations/intake.md": "Read {{no_such_value}} and stop."}})
    assert not result["ok"] and "no_such_value" in " ".join(result["problems"]) and not overlay.exists()


def test_the_board_project_list_stays_on_this_machine(overlay):
    """A published factory must not carry its owner's projects: board.repos, board.local and machine go to
    settings.local.yaml, which git ignores; the rest stays in settings.yaml that GitHub runs read."""
    local = overlay.with_name("settings.local.yaml")
    assert settings.save_global({"board": {"repos": ["me/a", "me/b"], "show_cost": True},
                                 "machine": {"orphan_minutes": 7}, "delivery": {"auto_merge": True}})["ok"]
    assert yaml.safe_load(overlay.read_text()) == {"board": {"show_cost": True}, "delivery": {"auto_merge": True}}
    assert yaml.safe_load(local.read_text()) == {"board": {"repos": ["me/a", "me/b"]}, "machine": {"orphan_minutes": 7}}
    cfg = config.load_config()
    assert cfg["board"]["repos"] == ["me/a", "me/b"] and cfg["board"]["show_cost"] is True

    # the text editor shows settings.yaml only; saving it keeps this machine's settings
    assert settings.save_global(raw="delivery:\n  auto_merge: false\n")["ok"]
    assert config.load_config()["board"]["repos"] == ["me/a", "me/b"]
    # a list written into the text moves out of it again, without losing the other local values
    assert settings.save_global(raw="board:\n  repos: [me/c]\n")["ok"]
    assert "repos" not in overlay.read_text()
    assert yaml.safe_load(local.read_text()) == {"board": {"repos": ["me/c"]}, "machine": {"orphan_minutes": 7}}


def test_an_old_settings_yaml_with_the_project_list_still_works(overlay):
    overlay.write_text("board:\n  repos: [me/old]\n")
    assert config.load_config()["board"]["repos"] == ["me/old"]


# ---- dark mode: one switch for every value that would hand work back to the owner ----------------

def _with(cfg, values):
    for path, value in values:
        node = cfg
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
    return cfg


def test_the_defaults_are_not_dark_and_every_dark_value_is_a_valid_one():
    defaults = config.load_defaults()
    state = settings.dark_state(defaults)
    assert state["state"] == "off" and len(state["differs"]) == len(settings.DARK)
    dark = _with(config.load_defaults(), settings.DARK)
    assert config.problems(dark) == []                                     # also "no limit" (null) twice
    assert settings.dark_state(dark) == {"state": "on", "differs": []}


def test_some_dark_values_are_partial_and_the_rest_is_named():
    some = _with(config.load_defaults(), settings.DARK[:5])
    state = settings.dark_state(some)
    assert state["state"] == "partial" and len(state["differs"]) == len(settings.DARK) - 5
    assert "pr_agent.fix" in state["differs"] and "pipeline.modes.review" not in state["differs"]


def test_the_dark_list_covers_what_would_wait_for_the_owner_and_leaves_the_real_stops_alone():
    paths = {".".join(path): on for path, on in settings.DARK}
    assert paths["pipeline.questions"] == "assume" and paths["delivery.auto_merge"] is True
    assert paths["delivery.auto_merge_rules.allow_assumptions"] is True and paths["delivery.auto_merge_rules.require_judge"] is False
    assert paths["delivery.auto_merge_rules.max_changed_lines"] is None and paths["pr_agent.merge.max_changed_lines"] is None
    assert (paths["pr_agent.mode"], paths["pr_agent.fix"], paths["pr_agent.needs_human"]) == ("merge", "all", "assume")
    for stays in ("allow_sensitive", "allow_without_ci", "never_paths", "budget", "max_fix_rounds", "hold_label"):
        assert not any(stays in path for path in paths)


def test_off_goes_back_to_the_defaults_of_factory_yaml(overlay):
    rows = settings.state([])["dark"]
    defaults = config.load_defaults()
    assert [tuple(r["path"]) for r in rows] == [path for path, _ in settings.DARK]
    for row in rows:
        assert row["off"] == settings._at(defaults, row["path"]) and row["off"] != row["on"]
    by = {".".join(r["path"]): r["off"] for r in rows}
    assert by["delivery.auto_merge_rules.max_changed_lines"] == 200 and by["pr_agent.merge.max_changed_lines"] == 800
    assert by["pr_agent.mode"] == "off" and by["pipeline.questions"] == "ask"


def test_dark_for_all_projects_is_saved_and_read_back_with_no_limit(overlay):
    values = _with({}, settings.DARK)
    assert settings.save_global(values=values)["ok"]
    saved = yaml.safe_load(overlay.read_text())
    assert saved["delivery"]["auto_merge_rules"]["max_changed_lines"] is None and saved["pr_agent"]["needs_human"] == "assume"
    assert settings.dark_state(config.load_config())["state"] == "on"
    back = _with({}, [(r["path"], r["off"]) for r in settings.state([])["dark"]])
    assert settings.save_global(values=back)["ok"]
    assert yaml.safe_load(overlay.read_text()) is None                     # every value is the default again
    assert settings.dark_state(config.load_config())["state"] == "off"


def test_the_page_has_a_field_for_every_dark_value_and_says_what_stays_with_the_owner():
    page = (config.ROOT / "factory" / "settings.html").read_text()
    for path, _ in settings.DARK:
        assert "path: [" + ", ".join(f'"{key}"' for key in path) + "]" in page, path
    assert "G.dark" in page and "DARK-MODUS: TEILWEISE" in page and "Noch nicht auf Dark" in page
    assert "Bleibt auch im Dark-Modus bei dir" in page and 'none: "keine Grenze"' in page


def test_a_project_without_scenarios_can_go_dark_because_dark_does_not_require_the_judge(overlay, monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "base_branch", lambda repo: "main")
    monkeypatch.setattr(settings, "_profile", lambda repo, branch: (PROFILE, "sha1"))
    monkeypatch.setattr(settings, "_gh", lambda *args: sent.append(args) or '{"commit": {"html_url": "https://x/commit/1"}}')
    gate_only = {"pipeline": {"modes": {"judge": "gate"}}}
    refused = settings.save_project("me/tiny", gate_only, "sha1")
    assert not refused["ok"] and "Szenarien-Repo" in refused["problems"][0] and not sent
    dark = _with({}, settings.DARK)
    saved = settings.save_project("me/tiny", dark, "sha1")
    assert saved["ok"] and len(sent) == 1
