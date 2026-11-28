"""The board answers only Host names it knows: this machine, plus board.hosts (factory/board.py)."""
import json
from pathlib import Path

import jsonschema
import pytest

from factory import board

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "contracts" / "config.schema.json").read_text())


def test_without_hosts_only_this_machine_is_answered():
    assert board.allowed_hosts(8787) == {"127.0.0.1:8787", "localhost:8787"}
    assert board.allowed_hosts(8787, []) == {"127.0.0.1:8787", "localhost:8787"}


def test_listed_names_are_added_as_the_browser_sends_them():
    hosts = board.allowed_hosts(8787, [" Mac-Mini.tail1234.ts.net ", "box.lan:8443", ""])
    assert "mac-mini.tail1234.ts.net" in hosts and "box.lan:8443" in hosts
    assert "" not in hosts and "evil.example" not in hosts
    assert {"127.0.0.1:8787", "localhost:8787"} <= hosts


@pytest.mark.parametrize("hosts, ok", [
    (["mac-mini.tail1234.ts.net"], True),
    (["box.lan:8443"], True),
    (["http://box.lan"], False),
    (["box.lan/path"], False),
])
def test_the_schema_takes_host_names_only(hosts, ok):
    validator = jsonschema.Draft202012Validator(SCHEMA["properties"]["board"])
    assert validator.is_valid({"hosts": hosts}) is ok
