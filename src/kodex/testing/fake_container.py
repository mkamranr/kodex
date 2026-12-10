"""A stand-in for ``docker``/``podman`` in tests: understands ``run`` and ``kill`` well enough to check what
Kodex asks for, then runs the command natively in the mapped host directory.

Every invocation is appended (as JSON) to the file named by ``FAKE_CONTAINER_LOG`` when that is set.
"""

import json
import os
import subprocess
import sys


def log(entry: dict) -> None:
    path = os.environ.get("FAKE_CONTAINER_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def main(argv: list[str]) -> int:
    if argv[:1] == ["kill"]:
        log({"cmd": "kill", "name": argv[1]})
        return 0
    assert argv[:1] == ["run"], argv
    opts: dict[str, list[str]] = {}
    i = 1
    while argv[i].startswith("-"):
        flag = argv[i]
        if flag == "--rm":
            opts.setdefault(flag, []).append("")
            i += 1
            continue
        opts.setdefault(flag, []).append(argv[i + 1])
        i += 2
    image, rest = argv[i], argv[i + 1:]
    assert rest[:2] == ["sh", "-c"], rest
    command = rest[2]
    mounts = opts.get("-v", [])
    host, _, target = mounts[0].rpartition(":")
    workdir = opts["-w"][0]
    sub = workdir[len(target):].lstrip("/")
    cwd = os.path.join(host, *sub.split("/")) if sub else host
    env_names = opts.get("-e", [])
    log({"cmd": "run", "image": image, "network": opts["--network"][0], "name": opts["--name"][0], "mounts": mounts,
         "workdir": workdir, "env": env_names, "user": opts.get("--user", [None])[0], "command": command,
         "env_values_visible": any("=" in e for e in env_names)})
    print(f"fake-container: image={image} network={opts['--network'][0]}", flush=True)
    return subprocess.call(command, shell=True, cwd=cwd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
