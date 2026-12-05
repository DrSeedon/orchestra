"""Offline Linux probe. Exact command registry, private immutable skill root during invocation."""
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[3]
TASK = Path(__file__).resolve().parent
CAP = 1024
WORK = ["wc -c AGENTS.md", "head -n 2 STATE.md", "rg --max-count 2 ^## TODO.md"]
COMMANDS = {cmd: cmd.split() for cmd in WORK + ["false", "cat STATE.md", "sleep 1"]}
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
DIRECTIVE = re.compile(r"!`([^`\n]+)`")


def execute(command):
    bare = command.removesuffix(" || true")
    if bare not in COMMANDS:
        raise PermissionError("command outside registry")
    # All registered producers have bounded input/output and spawn no descendants.
    # Enforce the capture bound even for a larger future STATE.md.
    import selectors
    deadline = time.monotonic() + 0.25
    with subprocess.Popen(COMMANDS[bare], cwd=ROOT, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc, selectors.DefaultSelector() as sel:
        data = bytearray()
        try:
            sel.register(proc.stdout, selectors.EVENT_READ)
            while len(data) <= CAP:
                if not sel.select(max(0, deadline - time.monotonic())):
                    raise TimeoutError("deadline")
                chunk = os.read(proc.stdout.fileno(), CAP + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) > CAP:
                return data[:CAP - 3].decode(errors="ignore") + "..."
            if proc.wait(timeout=max(0, deadline - time.monotonic())) and bare == command:
                raise ValueError("nonzero exit")
            return data.decode().rstrip("\n")
        finally:
            if proc.poll() is None:
                proc.kill()


def load(root, path):
    # Exactly one direct child, opened relative to the already trusted directory.
    if path != root / "SKILL.md":
        raise PermissionError("untrusted skill")
    directory = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open("SKILL.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd) as skill:
            return skill.read(8193)
    finally:
        os.close(directory)


def render(doc):
    if len(doc) > 8192:
        raise ValueError("oversize skill")
    fence = None
    lines = []
    commands = 0
    for line in doc.splitlines(keepends=True):
        match = FENCE.fullmatch(line.rstrip("\n"))
        if match:
            run, tail = match.groups()
            if fence is None:
                fence = run
            elif run.startswith(fence) and not tail.strip():
                fence = None
        elif fence is None:
            # Reject unsupported nested/quoted fence syntax before any execution.
            if "```" in line or "~~~" in line:
                raise ValueError("unsupported fence")
            if DIRECTIVE.fullmatch(line.rstrip("\n")):
                commands += 1
                lines.append((DIRECTIVE.fullmatch(line.rstrip("\n"))[1], line.endswith("\n")))
                continue
        lines.append(line)
    if commands > 2:
        raise ValueError("too many commands")
    return "".join(execute(x[0]) + ("\n" if x[1] else "") if isinstance(x, tuple) else x for x in lines)


def edges(root, path):
    def rejects(error, fn):
        try:
            fn()
        except error:
            return
        raise AssertionError(error)
    rejects(ValueError, lambda: render("!`false`"))
    assert render("!`false || true`") == ""
    for delim in ["````", "~~~"]:
        doc = f"{delim}bash\n!`false`\n```\n!`false`\n{delim}"
        assert render(doc) == doc
    rejects(PermissionError, lambda: load(root, root.parent / "SKILL.md"))
    path.symlink_to(ROOT / "STATE.md")
    rejects(OSError, lambda: load(root, path))
    path.unlink()
    rejects(TimeoutError, lambda: render("!`sleep 1 || true`"))
    out = render("!`cat STATE.md`")
    assert len(out.encode()) <= CAP and out.endswith("...")
    rejects(PermissionError, lambda: render("!`printenv || true`"))


def bench():
    with tempfile.TemporaryDirectory(dir=TASK) as directory:
        root = Path(directory)
        path = root / "SKILL.md"
        edges(root, path)
        print("edge cases PASS")
        print("command | preload ms | split ms (local only) | output B | rendered B | tokens ~ | raw skill B")
        for cmd in WORK:
            path.write_text(f"Inspect this project snapshot.\n!`{cmd}`\n")
            samples = [[], []]
            for i in range(31):
                for mode in [i % 2, 1 - i % 2]:
                    start = time.perf_counter_ns()
                    doc = load(root, path)
                    if mode == 0:
                        rendered = render(doc)
                    else:
                        output = execute(cmd)
                    samples[mode].append((time.perf_counter_ns() - start) / 1e6)
            assert rendered == doc.replace(f"!`{cmd}`", output)
            size = len(rendered.encode())
            print(cmd, *(round(statistics.median(s), 3) for s in samples), len(output.encode()),
                  size, math.ceil(size / 4), len(doc.encode()), sep=" | ")


def test_offline(tmp_path):
    edges(tmp_path, tmp_path / "SKILL.md")


if __name__ == "__main__":
    bench()
