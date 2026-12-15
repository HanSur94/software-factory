"""Setting how many runners a project has on this machine (factory/runners.py), without GitHub or launchd."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from factory import runners

REPO = "owner/netloom"


def make_runner(home: Path, folder: str, name: str, repo: str = REPO) -> Path:
    d = home / folder
    (d / "bin").mkdir(parents=True)
    (d / "bin" / "Runner.Listener").write_text("x")
    (d / "_work").mkdir()
    (d / "_work" / "big").write_text("checkout")
    (d / ".credentials").write_text("secret")
    for extra in (".runner_migrated", ".runner.old", ".credentials_migrated", ".credentials_rsaparams.old", ".service.old"):
        (d / extra).write_text("registration")   # what newer runners and their self-updates leave next to .runner
    (d / ".env").write_text("LANG=en_US.UTF-8\n")
    (d / ".path").write_text("/usr/bin:/Users/me/.local/bin\n")
    (d / ".runner").write_text(json.dumps({"agentName": name, "gitHubUrl": f"https://github.com/{repo}"}), encoding="utf-8-sig")
    return d


class Fake:
    """Stands in for gh, cp, config.sh and svc.sh; config.sh writes .runner as the real one does."""

    def __init__(self, busy=()):
        self.busy, self.calls, self.registered = set(busy), [], {}

    def __call__(self, args, cwd=None, timeout=0):
        self.calls.append((list(args), cwd))
        ok = lambda out="": subprocess.CompletedProcess(args, 0, out, "")
        if args[0] == "gh":
            if "registration-token" in args[-1] or "remove-token" in args[-1]:
                return ok(json.dumps({"token": "T"}))
            repo = args[-1].split("/actions/")[0].removeprefix("repos/")
            infos = [json.loads((p / ".runner").read_text(encoding="utf-8-sig")) for p in self.home.glob("actions-runner*")
                     if (p / ".runner").exists()]
            names = sorted(i["agentName"] for i in infos if i["gitHubUrl"].endswith("/" + repo))
            return ok(json.dumps({"runners": [{"name": n, "status": "online", "busy": n in self.busy,
                                                "labels": [{"name": "self-hosted", "type": "read-only"},
                                                           {"name": "netloom", "type": "custom"}]} for n in names]}))
        if args[0] == "cp":
            src, dst = Path(args[2]), Path(args[3])
            shutil.copytree(src, dst) if src.is_dir() else shutil.copy(src, dst)
            return ok()
        if args[0] == "./config.sh" and args[1] == "--unattended":
            if any((Path(cwd) / f).exists() for f in (".runner", ".runner_migrated", ".credentials", ".credentials_migrated")):
                return subprocess.CompletedProcess(args, 1, "Cannot configure the runner because it is already configured.", "")
            name = args[args.index("--name") + 1]
            (Path(cwd) / ".runner").write_text(json.dumps({"agentName": name, "gitHubUrl": args[args.index("--url") + 1]}),
                                               encoding="utf-8-sig")
            (Path(cwd) / ".path").write_text("/opt/homebrew/bin:/usr/bin:/bin\n")   # the real one writes the PATH it runs in
            (Path(cwd) / ".env").write_text("LANG=C\n")
        return ok()


@pytest.fixture
def home(tmp_path):
    make_runner(tmp_path, "actions-runner-netloom-1", "MacMini-netloom-1")
    make_runner(tmp_path, "actions-runner-netloom-2", "MacMini-netloom-2")
    make_runner(tmp_path, "actions-runner-factory-1", "MacMini-factory-1", repo="owner/ck3")
    return tmp_path


def fake_for(home, **kw):
    f = Fake(**kw)
    f.home = home
    return f


def test_only_the_projects_own_runners_are_counted(home):
    assert [r["name"] for r in runners.local(REPO, home)] == ["MacMini-netloom-1", "MacMini-netloom-2"]
    assert [r["name"] for r in runners.local("owner/ck3", home)] == ["MacMini-factory-1"]


def test_adding_copies_program_files_registers_with_the_labels_and_starts_the_service(home, monkeypatch):
    monkeypatch.setattr(runners, "MACOS", False)   # the Spotlight marker has tests of its own, below
    fake = fake_for(home)
    result = runners.scale(REPO, 4, home, fake)
    assert result["added"] == ["MacMini-netloom-3", "MacMini-netloom-4"]
    new = home / "actions-runner-netloom-4"
    assert (new / "bin" / "Runner.Listener").exists()
    assert not (new / ".credentials").exists() and not (new / "_work").exists()   # neither the registration nor the work
    left = {p.name for p in new.iterdir() if p.name.startswith(".")} - {".runner"}   # .runner is the new registration
    assert left == {".env", ".path"}   # config.sh refuses a folder with an old registration file; the PATH comes along
    config = next(a for a, cwd in fake.calls if a[0] == "./config.sh" and cwd == new)
    assert config[config.index("--labels") + 1] == "netloom"
    assert [a for a, cwd in fake.calls if cwd == new and a[0] == "./svc.sh"] == [["./svc.sh", "install"], ["./svc.sh", "start"]]
    assert "4 Runner" in result["message"]


def test_a_new_runner_keeps_the_path_of_the_runner_it_was_copied_from(home):
    """Runners added from the board could not find claude: config.sh had written the board service's bare PATH."""
    runners.scale(REPO, 3, home, fake_for(home))
    new = home / "actions-runner-netloom-3"
    assert (new / ".path").read_text() == "/usr/bin:/Users/me/.local/bin\n"
    assert (new / ".env").read_text() == "LANG=en_US.UTF-8\n"


def test_removing_takes_idle_runners_from_the_top_and_leaves_busy_ones(home):
    fake = fake_for(home, busy={"MacMini-netloom-2"})
    result = runners.scale(REPO, 0, home, fake)
    assert result["removed"] == ["MacMini-netloom-1"]
    assert (home / "actions-runner-netloom-2").exists() and not (home / "actions-runner-netloom-1").exists()
    assert "1 weitere laufen gerade" in result["message"]
    assert (["./config.sh", "remove", "--token", "T"], home / "actions-runner-netloom-1") in fake.calls


def test_without_a_runner_to_copy_from_nothing_is_set_up(tmp_path):
    with pytest.raises(RuntimeError, match="von Hand"):
        runners.add(REPO, tmp_path, fake_for(tmp_path))


def test_a_failed_registration_leaves_no_half_folder(home):
    fake = fake_for(home)
    real = fake.__call__

    def failing(args, cwd=None, timeout=0):
        if args[0] == "./config.sh":
            return subprocess.CompletedProcess(args, 1, "", "token expired")
        return real(args, cwd, timeout)
    with pytest.raises(RuntimeError, match="token expired"):
        runners.add(REPO, home, failing)
    assert not (home / "actions-runner-netloom-3").exists()


def test_out_of_range_counts_are_refused(home):
    with pytest.raises(ValueError):
        runners.scale(REPO, runners.MAX_RUNNERS + 1, home, fake_for(home))
    assert "error" in runners.Scaler(home, fake_for(home)).start(REPO, -1)


def test_state_lists_runners_here_and_elsewhere(home):
    fake = fake_for(home)
    real = fake.__call__

    def with_other(args, cwd=None, timeout=0):
        out = real(args, cwd, timeout)
        if args[0] == "gh" and "runners?" in args[-1]:
            data = json.loads(out.stdout)
            data["runners"].append({"name": "MacBookPro-netloom-1", "status": "offline", "busy": False, "labels": []})
            out = subprocess.CompletedProcess(args, 0, json.dumps(data), "")
        return out
    s = runners.state(REPO, home, with_other)
    assert s["count"] == 2 and [r["status"] for r in s["runners"]] == ["online", "online"]
    assert s["elsewhere"] == [{"name": "MacBookPro-netloom-1", "status": "offline", "busy": False}]


# ---- Spotlight -------------------------------------------------------------------------------------------------
# A Mac with 15 runners: Spotlight's indexer (mds_stores) took about 28% CPU indexing checkouts and build output.

def test_a_new_runner_keeps_spotlight_out_of_its_work_folder(home, monkeypatch):
    monkeypatch.setattr(runners, "MACOS", True)
    runners.scale(REPO, 3, home, fake_for(home))
    work = home / "actions-runner-netloom-3" / "_work"
    assert sorted(p.name for p in work.iterdir()) == [runners.NEVER_INDEX]   # the marker only, not the old checkout


def test_every_registered_runner_here_gets_the_marker_once(home, monkeypatch):
    monkeypatch.setattr(runners, "MACOS", True)
    (home / "actions-runner-netloom-2" / "_work").rename(home / "gone")   # a runner that never ran a job yet
    (home / "actions-runner-unregistered").mkdir()                        # no .runner: not a runner of anyone
    assert runners.spotlight_off_everywhere(home) == ["actions-runner-factory-1", "actions-runner-netloom-1",
                                                      "actions-runner-netloom-2"]
    for folder in ("actions-runner-factory-1", "actions-runner-netloom-1", "actions-runner-netloom-2"):
        assert (home / folder / "_work" / runners.NEVER_INDEX).is_file()
    assert (home / "actions-runner-netloom-1" / "_work" / "big").read_text() == "checkout"   # the work stays
    assert not (home / "actions-runner-unregistered" / "_work").exists()
    assert runners.spotlight_off_everywhere(home) == []                   # a second time changes nothing


def test_spotlight_is_left_alone_off_macos(home, monkeypatch):
    monkeypatch.setattr(runners, "MACOS", False)
    assert runners.spotlight_off_everywhere(home) == []
    runners.scale(REPO, 3, home, fake_for(home))
    assert not list(home.glob(f"actions-runner*/_work/{runners.NEVER_INDEX}"))


def test_the_board_service_setup_keeps_spotlight_out_on_macos_only():
    script = (Path(__file__).resolve().parent.parent / "setup" / "install-board-service.sh").read_text()
    step = script[script.index('if [ "$(uname)" = "Darwin" ]'):script.index('launchctl bootstrap')]
    assert "runners.spotlight_off_everywhere()" in step and "|| true" in step
