#!/usr/bin/env python3
"""Sweep the `#[ktest]`s of several crates at once, splitting big crates into shards.

    ktest-par.py [--prev PREV_OUT_DIR] OUT_DIR JOBS CRATE_DIR[:SHARDS] ...

Every CRATE_DIR is swept by `ktest-sweep.py` (next to this file) with the
caller's environment; at most JOBS kernels run at a time. A crate given as
`DIR:N` runs N sweeps side by side, sweep i taking every N-th test of the
crate's test list. OSDK writes the test whitelist into the one base crate a
crate has in a Cargo target directory, so each sweep of a split crate builds
into its own OUT_DIR/tgt/NAME.sI, removed when the sweep ends.

The test list comes from one extra kernel that only lists the tests, or, with
`--prev`, from the crate's ledger of an earlier sweep. With `--prev`, every test
that was TIMEOUT or ABORT there also gets a kernel of its own, so that it no
longer makes the tests after it wait for the timeout and a new kernel. Tests the
kernels list now that the earlier ledger lacks are swept at the end.

With KTEST_WRAP set, every sweep runs as `$KTEST_WRAP python3 ktest-sweep.py
...`, e.g. under a slot of a job pool shared with other tests (tool/full-test.sh).

Results: OUT_DIR/NAME/ledger.tsv (for a split crate, the ledgers merged in list
order, the run column prefixed with the sweep) and OUT_DIR/summary.tsv with one
line per crate: seconds, number of tests, status counts. NAME is CRATE_DIR with
`/` replaced by `_`.
"""
import importlib.util, os, shlex, shutil, subprocess, sys, threading, time
from collections import Counter

SWEEP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ktest-sweep.py")
WRAP = shlex.split(os.environ.get("KTEST_WRAP", ""))
_spec = importlib.util.spec_from_file_location("ktest_sweep", SWEEP)
sweep = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sweep)


def run_sweep(crate, out, names, target=None):
    env = dict(os.environ)
    if target:
        env["CARGO_TARGET_DIR"] = target
    with SLOTS, open(out + ".sweep.log", "w") as f:
        subprocess.call(WRAP + [sys.executable, SWEEP, crate, out] + names, stdout=f,
                        stderr=subprocess.STDOUT, env=env)
        if target:
            shutil.rmtree(target, ignore_errors=True)


def rows(ledger):
    if not os.path.exists(ledger):
        return []
    return [l.rstrip("\n").split("\t") for l in open(ledger) if l.strip()]


def split(crate, out, n, prev):
    """Returns a note if the crate could not be listed."""
    if prev:
        order = [r[0] for r in prev]
        alone = [r[0] for r in prev if r[1] in ("TIMEOUT", "ABORT")]
    else:
        with SLOTS:
            os.makedirs(out + ".list", exist_ok=True)
            log, _, _ = sweep.run(crate, out + ".list", ["no_such_ktest_only_list"], 0)
            order, _, err = sweep.parse(sweep.read(log))
        if not order:
            return f"no KTEST_LIST: {err}"
        alone = []
    rest = [t for t in order if t not in alone]
    groups = [g for g in (rest[i::n] for i in range(n)) if g] + [[t] for t in alone]
    name = os.path.basename(out)

    def sweep_group(i):
        run_sweep(crate, f"{out}.s{i}", groups[i], os.path.join(OUT, "tgt", f"{name}.s{i}"))

    threads = [threading.Thread(target=sweep_group, args=(i,)) for i in range(len(groups))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if prev:
        listed = sweep.parse(sweep.read(f"{out}.s0/run000.log"))[0]
        new = [t for t in listed if t not in set(order)]
        if new:
            groups.append(new)
            sweep_group(len(groups) - 1)
        order = listed or order
    merged = []
    for i in range(len(groups)):
        for r in rows(f"{out}.s{i}/ledger.tsv"):
            merged.append([r[0], r[1], f"s{i}/{r[2]}"] + r[3:])
    seen = {r[0] for r in merged}
    merged += [[t, "MISSING", "", "listed but not run by any sweep"] for t in order if t not in seen]
    pos = {t: k for k, t in enumerate(order)}
    merged.sort(key=lambda r: pos.get(r[0], len(order)))
    os.makedirs(out, exist_ok=True)
    with open(out + "/ledger.tsv", "w") as f:
        f.writelines("\t".join(r) + "\n" for r in merged)
    return ""


def crate_task(arg):
    crate, _, n = arg.partition(":")
    name = crate.strip("/").replace("/", "_")
    out, t0 = os.path.join(OUT, name), time.time()
    prev = [r for r in rows(os.path.join(PREV, name, "ledger.tsv")) if r[0] != "<runner>"] if PREV else []
    if int(n or 1) > 1 or any(r[1] in ("TIMEOUT", "ABORT") for r in prev):
        note = split(crate, out, int(n or 1), prev)
    else:
        run_sweep(crate, out, [])
        note = ""
    r = rows(out + "/ledger.tsv")
    if not r and not note:
        note = open(out + ".sweep.log").read().strip()[-200:].replace("\n", " ")
    counts = " ".join(f"{k}={v}" for k, v in sorted(Counter(x[1] for x in r).items()))
    line = f"{name}\t{int(time.time() - t0)}s\t{len(r)}\t{counts}\t{note}"
    with LOCK:
        print(line, flush=True)
        open(os.path.join(OUT, "summary.tsv"), "a").write(line + "\n")


if __name__ == "__main__":
    args, PREV = sys.argv[1:], None
    if args[:1] == ["--prev"]:
        PREV, args = os.path.abspath(args[1]), args[2:]
    if len(args) < 3:
        sys.exit(__doc__)
    OUT, crates = os.path.abspath(args[0]), args[2:]
    if os.path.exists(OUT) and os.listdir(OUT):
        sys.exit(f"{OUT} is not empty")  # ktest-sweep.py appends to ledgers
    os.makedirs(OUT, exist_ok=True)
    SLOTS, LOCK = threading.Semaphore(int(args[1])), threading.Lock()
    t0 = time.time()
    threads = [threading.Thread(target=crate_task, args=(c,)) for c in crates]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print(f"total {int(time.time() - t0)}s")
