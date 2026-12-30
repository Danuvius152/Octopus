"""Controlled quota-only peers. Reject model RPCs and shared-server commands."""
import json
import os
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parent
home = Path(os.environ.get("CODEX_HOME", os.environ["HOME"]))
if sys.argv[1:] != ["app-server"]:
    assert os.getcwd() == "/"
    assert not {"OPENAI_API_KEY", "AGY_SERVER", "GOOGLE_API_KEY"} & os.environ.keys()
    assert not {"ANTHROPIC_AUTH_TOKEN", "OCTOPUS_AUTH_TOKEN", "OCTOPUS_GITHUB_OAUTH_CLIENT_SECRET"} & os.environ.keys()


def reply():
    with (root / "starts").open("a") as log:
        print(home, file=log)
    while (home / "hold").exists():
        time.sleep(.01)
    if (home / "fail").exists():
        sys.exit(1)
    return json.loads((home / "reply").read_text())


if sys.argv[1:] == ["--no-server", "usage", "--json"]:
    print(json.dumps(reply()))
elif sys.argv[1:] == ["app-server"]:
    for method in ("initialize", "initialized", "model/list"):
        request = json.loads(input())
        assert request["method"] == method
        if method == "initialized":
            continue
        if method == "model/list":
            with (root / "catalogs").open("a") as log:
                print(home, file=log)
        data = {} if method == "initialize" else {"data": [{"model": "example", "isDefault": True}]}
        print(json.dumps({"id": request["id"], "result": data}), flush=True)
else:
    assert sys.argv[1] == "app-server" and 'cli_auth_credentials_store="file"' in sys.argv
    for method in ("initialize", "initialized", "account/read", "account/rateLimits/read"):
        request = json.loads(input())
        assert request["method"] == method
        if method == "initialized":
            continue
        if method == "initialize":
            data = {}
        elif method == "account/read":
            assert request["params"] == {"refreshToken": False}
            response = reply()
            data = response["account"]
        else:
            if (home / "hold-limits").exists():
                (home / "limits-requested").touch()
                while (home / "hold-limits").exists():
                    time.sleep(.01)
            notification = json.dumps({"method": "account/rateLimits/updated", "params": {
                "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 20}}}})
            print(notification, flush=True)
            if (home / "notify-only").exists():
                sys.exit(0)
            data = response["limits"]
        print(json.dumps({"id": request["id"], "result": data}), flush=True)
    print(notification, flush=True)
