#!/usr/bin/env python3
"""Pick the tests a change needs (the quick tier) and run them with full-test.sh.

    tool/pick-tests.py [--base REV] [--run OUT_DIR [PREV_OUT_DIR]]

Looks at what changed since REV (default: origin/main) in this repository and
in its submodules kmiri, asterinas and blueos/kernel, committed or not (a new
file counts once `git add` knows it), and
prints the tests to run, as the environment for tool/full-test.sh. With --run it
runs them with full-test.sh (which builds first).

The quick tier is for iterating. Before a merge the full tier (full-test.sh with
no subset) runs once whenever the interpreter changed: a change in its core
(anything outside the device models) reaches every test, and the quick tier then
only runs a smoke set from each kernel.
"""
import os, subprocess, sys

ROOT = os.environ.get("KMIRI_RS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# The smoke set: a few short tests from each part, together about ten minutes.
SMOKE = {
    "ui": ["kmiri"],
    "ast": ["init", "task-switch-back", "heap-vec-raw-uaf", "irq-trap-path",
            "irq-nested-bottom-half", "smp-data-race", "smp-ipi-call",
            "dma-immutable-static", "virtio-rng-q35"],
    "bos": ["SMOKE"],
    "kt": ["kernel/core/comps/cmdline"],
}
# Short BlueOS tests over the allocator, threads, synchronization, timers and
# interrupts, and one with known undefined behavior (it must stay `ub`).
BOS_SMOKE = [
    "allocator::buddy::tests::shared_local_heap_serializes_concurrent_operations",
    "asynk::channel::tests::test_send_blocking_recv_blocking",
    "sync::mutex::tests::test_mutex_multi_thread1",
    "sync::semaphore::tests::test_semaphore_release_wakes_waiter",
    "time::timer::tests::test_periodic_hwtm",
    "tests::test_local_irq",
    "tests::test_yield_now",
    "process::tests::process_state_destroy_races_last_thread_retire",
    "vfs::dirent::tests::test_dirent",
]

VIRTIO_MMIO = {"ui": ["virtio", "dma"], "ast": ["virtio-blk-microvm", "virtio-blk-microvm-misrouted",
               "dma-immutable-static", "dma-immutable-static-irq", "mmio-floating-bus"]}
VIRTIO_PCI = {"ui": ["virtio", "pci", "msix", "dma"], "ast": ["virtio-blk-q35", "virtio-blk-q35-one-vector",
              "virtio-rng-q35"], "kt": ["kernel/core/comps/pci", "kernel/core/comps/virtio",
              "kernel/core/comps/nvme:2"]}


def union(*sets):
    out = {}
    for s in sets:
        for k, v in s.items():
            out.setdefault(k, [])
            out[k] += [x for x in v if x not in out[k]]
    return out


# Device models of kmiri/src/mirch: the tests that use them. Any other
# interpreter file is core.
DEVICES = {
    "virtio_mmio.rs": VIRTIO_MMIO, "virtio_mmio_empty.rs": VIRTIO_MMIO,
    "virtio_blk.rs": union(VIRTIO_MMIO, VIRTIO_PCI),
    "virtio.rs": union(VIRTIO_MMIO, VIRTIO_PCI), "virtio_rng.rs": union(VIRTIO_MMIO, VIRTIO_PCI),
    "dma.rs": union(VIRTIO_MMIO, VIRTIO_PCI), "rvmm_log.rs": union(VIRTIO_MMIO, VIRTIO_PCI),
    "virtio_pci.rs": VIRTIO_PCI, "pci.rs": VIRTIO_PCI, "msix.rs": VIRTIO_PCI,
    "virtio_gpu.rs": {"ui": ["gpu"]},
    "pflash_cfi01.rs": {"ui": ["pflash"]},
    "uart16550.rs": {"ui": ["uart"], "ast": ["init"], "bos": ["SMOKE"]},
    "plic.rs": {"ui": ["plic"], "bos": ["SMOKE"]},
    "clint.rs": {"ui": ["clint"], "bos": ["SMOKE"]},
}


def git(*args, cwd=ROOT):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True).stdout


def changed(base):
    """Changed paths, submodule ones prefixed with the submodule path."""
    paths = set(git("diff", "--name-only", base).split())
    for sub in ("kmiri", "asterinas", "blueos/kernel"):
        old = git("ls-tree", base, sub).split()
        if not old or not os.path.exists(os.path.join(ROOT, sub, ".git")):
            continue
        d = os.path.join(ROOT, sub)
        sp = set(git("diff", "--name-only", old[2], cwd=d).split())
        paths.discard(sub)
        paths |= {f"{sub}/{p}" for p in sp}
    return sorted(paths)


def pick(paths):
    plan, why, full = {}, [], set()

    def add(what, reason):
        for k, v in what.items():
            plan.setdefault(k, [])
            plan[k] += [x for x in v if x not in plan[k]]
        why.append(reason)

    ast_tests = set(os.listdir(os.path.join(ROOT, "tests")))
    for p in paths:
        parts = p.split("/")
        if p.endswith(".md") or parts[0] in ("book", "docs") or p.endswith("/miri_debugger.log"):
            continue
        if parts[0] == "kmiri":
            rest = "/".join(parts[1:])
            if rest.startswith(("tests/pass/", "tests/fail/", "tests/panic/", "tests/pass-dep/", "tests/fail-dep/")):
                add({"ui": [os.path.splitext(rest[len("tests/"):])[0]]}, f"{p}: that UI test")
            elif rest.startswith("src/mirch/") and parts[-1] in DEVICES:
                add(DEVICES[parts[-1]], f"{p}: device model")
            elif rest.startswith("src/") or rest in ("Cargo.toml", "Cargo.lock") or rest.startswith("cargo-miri/"):
                add(SMOKE, f"{p}: interpreter core, smoke set")
                full.add("interpreter")
            elif rest == "Makefile":
                why.append(f"{p}: Asterinas test list (new tests come in with their tests/ directory)")
            elif rest.startswith("dev/test_utils/"):
                users = git("grep", "-l", parts[-1], "--", "tests", cwd=os.path.join(ROOT, "kmiri")).split()
                users = [os.path.splitext(u[len("tests/"):])[0] for u in users if u.endswith(".rs")]
                add({"ui": users or ["kmiri"]}, f"{p}: the UI tests that use it ({len(users)})")
            elif rest.startswith("tests/"):
                add({"ui": ["kmiri"]}, f"{p}: UI test support")
            else:
                why.append(f"{p}: no test")
        elif parts[0] == "tests" and len(parts) > 1:
            if parts[1] in ast_tests:
                add({"ast": [parts[1]]}, f"{p}: that Asterinas test")
            elif parts[1] == "asterinas.toml":
                add({"ast": ["ALL"]}, f"{p}: every Asterinas test")
                full.add("asterinas")
            elif parts[1] == "asterinas-ktest.toml":
                add({"kt": ["ALL"]}, f"{p}: every ktest")
            else:
                add(SMOKE, f"{p}: smoke set")
        elif parts[0] == "asterinas":
            if parts[1:2] == ["kernel"] and len(parts) > 3 and parts[2] in ("comps", "libs"):
                add({"kt": [f"kernel/{parts[2]}/{parts[3]}"]}, f"{p}: that crate's ktests")
            else:
                add({"ast": ["ALL"], "kt": ["ALL"]}, f"{p}: OSTD or OSDK, every Asterinas test")
                full.add("asterinas")
        elif parts[0] == "blueos":
            add({"bos": ["ALL"]}, f"{p}: every BlueOS test")
        elif parts[0] == "tool" and parts[-1].startswith("ktest-"):
            # The shortest ktest crate (xarray alone takes 25 minutes unsplit).
            add({"kt": ["kernel/core/comps/cmdline"]}, f"{p}: ktest driver")
        else:
            why.append(f"{p}: no test")
    return plan, why, full


def env(plan):
    e = {}
    parts = []
    if plan.get("ui"):
        parts.append("ui")
        ui = plan["ui"]
        if "kmiri" in ui:  # a filter is a substring of the test path
            ui = [u for u in ui if "kmiri/" not in u]
        e["UI_ARGS"] = " ".join(ui)
    if plan.get("ast"):
        parts.append("ast")
        if "ALL" not in plan["ast"]:
            e["AST_TESTS"] = " ".join(plan["ast"])
    bos = [t for t in plan.get("bos", []) if t != "SMOKE"] + (BOS_SMOKE if "SMOKE" in plan.get("bos", []) else [])
    if bos:
        parts.append("bos")
        if "ALL" not in bos:
            e["BOS_TESTS"] = " ".join(dict.fromkeys(bos))
    if plan.get("kt"):
        parts.append("kt")
        if "ALL" not in plan["kt"]:
            e["KT_CRATES"] = " ".join(plan["kt"])
            e["KT_SUBSET"] = "1"
    e["PARTS"] = " ".join(["build"] + parts)
    return e


def main():
    args = sys.argv[1:]
    base = "origin/main"
    if args[:1] == ["--base"]:
        base, args = args[1], args[2:]
    paths = changed(base)
    plan, why, full = pick(paths)
    for w in why[:20]:
        print("#", w)
    if len(why) > 20:
        print(f"# ... and {len(why) - 20} more")
    e = env(plan)
    for k, v in e.items():
        print(f"{k}='{v}'")
    if full:
        print("# before merging: the full tier (tool/full-test.sh OUT PREV), the change reaches every test:",
              ", ".join(sorted(full)))
    if args[:1] == ["--run"] and len(args) >= 2:
        if e["PARTS"] == "build":
            print("# nothing to run")
            return
        sys.stdout.flush()  # exec drops what is still buffered
        os.execvpe("bash", ["bash", os.path.join(ROOT, "tool", "full-test.sh")] + args[1:3], {**os.environ, **e})


if __name__ == "__main__":
    main()
