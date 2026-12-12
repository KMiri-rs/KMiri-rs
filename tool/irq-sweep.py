#!/usr/bin/env python3
"""Sweep a function with one directed interrupt per run.

    tool/irq-sweep.py [options] OUT_DIR

KMiri delivers an interrupt between two statements. `[[irq.inject]]` in the
KMiri config puts one at a chosen point: before statement S of block B of a
function (kmiri/src/mirch/irq_points.rs). This tool tries every such point of
one function, each in a run of its own:

1. One run with `list_points` lists the points the function passes through.
2. For each point where an interrupt can be delivered, one run injects (or,
   with --hold, holds back until then) one interrupt at that point.
3. OUT_DIR/results.tsv has one line per point: block, statement, source
   location, how often the injection fired, the outcome (`ok`, `ub`, `panic`,
   `unsupported`, `timeout`) and the first line of the report.

That covers every way a single interrupt can fall into the function on the
path this program takes. It says nothing about other paths or about two
interrupts.

Options:
  --dir DIR         the test to run (required). Every worker runs in a copy
                    of it, made next to it (DIR.sweep-N) so that relative
                    paths in it still hold, and removed at the end.
  --toml FILE       the KMiri config to start from (required). It should not
                    inject interrupts by itself.
  --function NAME   a substring of the function's path (required), as
                    `list_points` prints it
  --occurrence N    inject when the point is reached for the Nth time
                    (default 1)
  --vector V        the interrupt vector (default: the timer's)
  --hold            hold the machine's own interrupts of that vector back
                    until the point is reached (`mode = "hold"`)
  --max-hold-steps N   with --hold: give up holding after N steps
  --points FILE     skip step 1: FILE has a `BLOCK STATEMENT` pair per line
  --flags FLAGS     more MIRIFLAGS (default: -Zmiri-tree-borrows)
  --cmd CMD         the shell command a run is, in the copy of DIR, with
                    $KMIRI_TOML the config of the run and $KMIRI_FLAGS the
                    flags (default: an Asterinas test, `cargo osdk miri test`)
  -j N              runs at a time (default 4)
  --timeout SECS    for one run (default 1200)
"""
import argparse, os, re, shutil, subprocess, sys, threading
from collections import Counter

ASTERINAS_CMD = ('OSDK_LOCAL_DEV=1 MIRIFLAGS="-Zkmiri-toml=$KMIRI_TOML '
                 '-Zmiri-permissive-provenance $KMIRI_FLAGS" cargo osdk miri test')
POINT = re.compile(r"KMiri IRQ point: fn=(.+?) block=(\d+) statement=(\d+) kind=(\S+) "
                   r"eligible=(\S+) span=(\S+?):(\d+):(\d+): ")


def with_irq(toml, lines):
    """`toml` with `lines` added to its `[irq]` table (which it gets if it has none)."""
    if re.search(r"(?m)^\[irq\]\s*$", toml):
        return re.sub(r"(?m)^\[irq\]\s*$", "[irq]\n" + lines, toml, count=1)
    return toml + "\n[irq]\nenabled = true\n" + lines + "\n"


def run(args, workdir, toml_path, log_path):
    env = dict(os.environ, KMIRI_TOML=toml_path, KMIRI_FLAGS=args.flags)
    with open(log_path, "wb") as log:
        try:
            return subprocess.run(args.cmd, shell=True, cwd=workdir, env=env, stdout=log,
                                  stderr=subprocess.STDOUT, timeout=args.timeout).returncode
        except subprocess.TimeoutExpired:
            return None


def outcome(rc, log_path):
    text = open(log_path, errors="replace").read()
    injected = len(re.findall(r"KMiri IRQ: .*action=injected", text))
    m = re.search(r"(?m)^error: (Undefined Behavior: .*)$", text)
    if m:
        return injected, "ub", m.group(1)
    m = re.search(r"(?m)^error: (unsupported operation: .*)$", text)
    if m:
        return injected, "unsupported", m.group(1)
    if rc is None:
        return injected, "timeout", ""
    if rc != 0:
        m = re.search(r"(?m)^.*(panicked at .*|abnormal termination.*)$", text)
        return injected, "panic", m.group(1) if m else f"exit status {rc}"
    return injected, "ok", ""


def main():
    ap = argparse.ArgumentParser(usage=__doc__, add_help=False)
    ap.add_argument("out")
    for name in ("--dir", "--toml", "--function"):
        ap.add_argument(name, required=True)
    ap.add_argument("--occurrence", type=int, default=1)
    ap.add_argument("--vector", type=int)
    ap.add_argument("--hold", action="store_true")
    ap.add_argument("--max-hold-steps", type=int)
    ap.add_argument("--points")
    ap.add_argument("--flags", default="-Zmiri-tree-borrows")
    ap.add_argument("--cmd", default=ASTERINAS_CMD)
    ap.add_argument("-j", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=1200)
    args = ap.parse_args()
    out = os.path.abspath(args.out)
    os.makedirs(out + "/runs")
    base = open(args.toml).read()

    source = os.path.abspath(args.dir)
    copies = []

    def copy(name):
        dst = f"{source}.sweep-{name}"
        copies.append(dst)
        shutil.copytree(source, dst, symlinks=True,
                        ignore=shutil.ignore_patterns("target", "miri_debugger.log"))
        # Miri writes this log into its working directory, gigabytes per run.
        os.symlink("/dev/null", dst + "/miri_debugger.log")
        return dst

    span = {}
    if args.points:
        points = [tuple(map(int, l.split()[:2])) for l in open(args.points) if l.strip()]
    else:
        toml_path = out + "/list.toml"
        open(toml_path, "w").write(with_irq(base, f'list_points = ["{args.function}"]\n'))
        list_dir = copy("list")
        rc = run(args, list_dir, toml_path, out + "/list.log")
        shutil.rmtree(list_dir)
        copies.remove(list_dir)
        seen = {}
        for m in POINT.finditer(open(out + "/list.log", errors="replace").read()):
            fn, block, stmt, _kind, eligible, path, line, _col = m.groups()
            seen.setdefault((int(block), int(stmt)), (eligible == "true", f"{os.path.basename(path)}:{line}", fn))
        if not seen:
            sys.exit(f"no point of a function matching `{args.function}` was reached "
                     f"(exit status {rc}, see {out}/list.log)")
        fns = sorted({fn for _, _, fn in seen.values()})
        if len(fns) > 1:
            sys.exit(f"`{args.function}` matches several functions: {', '.join(fns)}")
        points = sorted(p for p, (eligible, _, _) in seen.items() if eligible)
        span = {p: s for p, (_, s, _) in seen.items()}
        print(f"{fns[0]}: {len(seen)} points, an interrupt can be delivered at {len(points)}", flush=True)

    inject = "".join(f"{k} = {v}\n" for k, v in (
        ("occurrence", args.occurrence), ("vector", args.vector),
        ("mode", '"hold"' if args.hold else None), ("max_hold_steps", args.max_hold_steps),
    ) if v is not None)
    results, lock, todo = {}, threading.Lock(), list(points)

    def worker(index):
        workdir = copy(f"w{index}")
        while True:
            with lock:
                if not todo:
                    return
                block, stmt = todo.pop(0)
            name = f"b{block}-s{stmt}"
            toml_path = f"{out}/runs/{name}.toml"
            open(toml_path, "w").write(
                base + f'\n[[irq.inject]]\nfunction = "{args.function}"\nblock = {block}\n'
                       f"statement = {stmt}\n" + inject)
            rc = run(args, workdir, toml_path, f"{out}/runs/{name}.log")
            with lock:
                results[(block, stmt)] = outcome(rc, f"{out}/runs/{name}.log")
                print(f"{name}: {results[(block, stmt)][1]}", flush=True)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(min(args.j, len(points)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for dst in copies:
        shutil.rmtree(dst)

    with open(out + "/results.tsv", "w") as f:
        f.write("block\tstatement\tsource\tinjected\toutcome\treport\n")
        for p in points:
            injected, kind, report = results[p]
            f.write(f"{p[0]}\t{p[1]}\t{span.get(p, '')}\t{injected}\t{kind}\t{report}\n")
    # The blocks, with consecutive blocks of the same outcomes on one line.
    rows, blocks = [], sorted({b for b, _ in points})
    for b in blocks:
        c = Counter(results[p][1] if results[p][0] else "not reached" for p in points if p[0] == b)
        kinds = tuple(sorted(c))
        if rows and rows[-1][2] == kinds and rows[-1][1] == b - 1:
            rows[-1] = (rows[-1][0], b, kinds, rows[-1][3] + c)
        else:
            rows.append((b, b, kinds, c))
    print(f"\n{len(points)} points:", ", ".join(f"{n} {k}" for k, n in sorted(Counter(
        results[p][1] if results[p][0] else "not reached" for p in points).items())))
    for first, last, _, c in rows:
        name = f"block {first}" if first == last else f"blocks {first}-{last}"
        print(f"  {name}: " + ", ".join(f"{n} {k}" for k, n in sorted(c.items())))


if __name__ == "__main__":
    main()
