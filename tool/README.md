# Commands to debug kmiri

```bash
# Build and run the kmiri docker image.
tool/run_docker.sh

# Install miri and osdk in the container.
cd /KMiri
tool/install_miri_osdk.sh
```

# Testing a change

Two tiers, both run by `tool/full-test.sh`:

- **Quick tier**, while iterating: `tool/pick-tests.py` looks at what changed
  since `origin/main` (here and in the `kmiri`, `asterinas` and `blueos/kernel`
  submodules) and picks the tests that change can reach: the UI tests and
  Asterinas tests of a device model, the ktests of a changed kernel crate, the
  test whose directory changed. A change in the interpreter core reaches every
  test; then it picks a smoke set from each part and says that the full tier is
  due before merging.

  ```bash
  tool/pick-tests.py                       # prints the plan
  tool/pick-tests.py --run OUT PREV_OUT    # runs it, compared with PREV_OUT
  ```

- **Full tier**, once before merging a change to the interpreter (or to OSTD,
  OSDK or a test configuration every test uses): `tool/full-test.sh OUT
  PREV_OUT` builds, runs the KMiri UI suites alone, then the Asterinas
  regression tests, the BlueOS unit tests (one kernel per test) and the
  Asterinas ktests (`tool/ktest-par.py`) side by side.

Both compare every test's outcome with the earlier run `PREV_OUT` (the last
full run on the same machine is the baseline; UI failures depend on the
machine), and write one line per part to `OUT/summary`, with its time and the
tests whose outcome changed. With `PREV_OUT` the Asterinas tests start longest
first and the ktests reuse its test lists and give its timed-out tests kernels
of their own.

The Asterinas tests, BlueOS tests and ktest kernels share one pool of `J` slots
(default 12). On a shared machine the run stays inside a systemd user scope
limited to `MEM_MAX` (default half of the RAM): if the tests need more, the
kernel kills one of them, not other users' programs, and the `END` line of the
summary counts such kills. A test starts only while there is memory for it
(`MEM_FREE`, `MEM_SLOT`). See the head of `full-test.sh` for all knobs; run it
with `nice` on a machine people work at.

`full-test.sh` needs an environment whose rustup toolchain KMiri may be
installed into (`make install` puts `miri` into the `nightly-2026-11-16`
toolchain, whose `bin` must be on `PATH`), and the BlueOS requirements
(`blueos/README.md`). On a shared machine use a private `RUSTUP_HOME` (a copy
of the toolchain) and `CARGO_HOME`.

# Where must an interrupt arrive?

KMiri delivers an interrupt between two statements, and `[[irq.inject]]` in the
KMiri config puts one at a chosen point: before statement S of block B of a
function. `tool/irq-sweep.py` tries every such point of one function, each in
a run of its own with a single interrupt:

```bash
# Asterinas #4253: a timer interrupt in `VmSpace::activate` (the second call).
tool/irq-sweep.py --dir tests/vmspace-activate-irq --toml base.toml \
    --function VmSpace::activate --occurrence 2 -j 6 OUT
# 134 points: 3 not reached, 73 ok, 58 ub
#   blocks 0-2: 13 ok
#   blocks 3-4: 13 ub
#   blocks 6-10: 45 ub
#   ...
```

`base.toml` is the test's `kmiri.toml` without its own injection
(`random_injection_rate = 0.0`). `OUT/results.tsv` has one line per point.
With `--hold --vector V`, the machine's own interrupts of that vector (an IPI,
a device interrupt) are held back until the point instead. See the head of the
script for all options.

The sweep covers every way a single interrupt can fall into the function on
the path the program takes. It says nothing about other paths or about two
interrupts.
