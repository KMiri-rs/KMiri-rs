#!/bin/bash
# Full pre-merge test of KMiri-rs: build, then the KMiri UI tests alone, then
# three parts side by side: the Asterinas regression tests, the BlueOS unit
# tests one at a time, and the Asterinas ktests.
#
#   tool/full-test.sh OUT_DIR [PREV_OUT_DIR]
#
# Run it in an environment whose rustup toolchain KMiri may be installed into
# (`make install` puts miri and cargo-miri into the nightly-2026-11-16 toolchain,
# whose bin directory must be on PATH for BlueOS) and that has the BlueOS
# requirements (blueos/README.md). With PREV_OUT_DIR, the outcome of every test
# is compared with that earlier run, the Asterinas tests start longest first, and
# the ktests reuse its test lists and run its timed-out tests in kernels of
# their own (tool/ktest-par.py --prev).
#
# The three parts share one pool of J slots (default 12): an Asterinas test, a
# BlueOS test and a ktest kernel each hold a slot while they run, so a part that
# finishes early leaves its slots to the others. Waiting ktests get a free slot
# first (their kernels are the longest), BlueOS tests last (short, they fill the
# gaps).
#
# Knobs (environment): PARTS (default "build ui ast bos kt"), J; AST_J, BOS_J,
# KT_J (at most that many of a part at a time, default J), BOS_SECS (BlueOS per-test timeout,
# default 1800), KT_CRATES (crate list for ktest-par.py), UI_WATCHDOG (seconds
# after which a UI test process is killed, default 180), UI_SKIP (UI tests not
# run, default one that spins until the watchdog fires). A subset (the quick
# tier, tool/pick-tests.py): UI_ARGS (filters for one `./miri test` run instead
# of the suites), AST_TESTS, BOS_TESTS (test names), KT_SUBSET=1 (KT_CRATES
# is not the whole ktest set); outcomes are then
# compared for the tests both runs have.
#
# Memory: the run goes into a systemd user scope limited to MEM_MAX (default
# half of the RAM, swap not used), so a run that needs more loses one of its own
# tests to the kernel's OOM killer, never the desktop or other users' programs
# (the summary's END line counts such kills: rerun those tests). A test starts
# only while the machine has MEM_FREE (default 4G) available and the scope has
# MEM_SLOT (default 3G) to spare for it and for each test started in the last
# 30 seconds (they have not grown yet). The tests build with TEST_BUILD_JOBS
# (default 4) jobs each: with dozens of them side by side, more jobs only add
# memory. MEM_MAX=none: no scope; a machine without
# systemd user sessions runs without one too.
#
# OUT_DIR: summary (one line per part with seconds and the comparison),
# ui/<suite>.fail, ast/times.txt, bos.tsv, kt/ (ktest-par.py output); logs next
# to them.
set -u
K=$(cd "$(dirname "$0")/.." && pwd)
[ $# -ge 1 ] || { sed -n 2,40p "$0"; exit 2; }
if [ -z "${FULL_TEST_SCOPE:-}" ] && [ "${MEM_MAX:-}" != none ]; then
  MEM_MAX=${MEM_MAX:-$(( $(awk '/^MemTotal/ {print $2}' /proc/meminfo) / 2 ))K}
  if systemd-run --user --scope -q true 2>/dev/null; then
    # OOMPolicy=continue: an OOM kill takes one test, not the whole scope (systemd's default).
    exec systemd-run --user --scope -q -p MemoryMax="$MEM_MAX" -p MemorySwapMax=0 -p OOMPolicy=continue \
      env FULL_TEST_SCOPE="$MEM_MAX" bash "$0" "$@"
  fi
  echo "no systemd user scope: no memory limit" >&2
fi
kib() { echo $(( $(numfmt --from=iec "$1") / 1024 )); }
OUT=$(realpath -m "$1"); PREV=${2:+$(realpath "$2")}
PARTS=${PARTS:-build ui ast bos kt}
J=${J:-12}; AST_J=${AST_J:-$J}; BOS_J=${BOS_J:-$J}; KT_J=${KT_J:-$J}; BOS_SECS=${BOS_SECS:-1800}
UI_WATCHDOG=${UI_WATCHDOG:-180}
# Known to spin until the watchdog kills it (and to fail; it is in every
# baseline's failure list), so the UI suites skip it.
UI_SKIP=${UI_SKIP-tests/pass/concurrency/address_reuse_happens_before.rs}
# ostd/libs/ostd-macros and ostd/libs/ostd-test have no ktests (a kernel run each to find out).
# Keep the splits: the ktests of a kernel are not independent (some ext2 tests
# pass only after another test in the same kernel ran time::init_for_ktest), so
# another split changes outcomes, and runs with different splits do not compare.
KT_CRATES=${KT_CRATES:-ostd:6 kernel/core:6 kernel/libs/xarray:3 kernel/core/comps/nvme:2 kernel/core/comps/cmdline kernel/core/comps/device kernel/core/comps/systree kernel/libs/aster-util osdk/deps/test-kernel osdk/deps/frame-allocator kernel/libs/dma-pool kernel/libs/aster-bigtcp kernel/core/comps/softirq kernel/libs/ring-buffer kernel/core/comps/framebuffer osdk/deps/heap-allocator kernel/core/comps/mlsdisk kernel/core/comps/pci kernel/core/comps/virtio}
[ -e "$OUT" ] && { echo "$OUT exists"; exit 1; }
mkdir -p "$OUT/tmp" "$OUT/slots/recent"
CG=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)
# slot.sh WAIT CMD...: runs CMD holding one of the J slots, trying every WAIT
# seconds (the lock file stays open in CMD and its children until they exit),
# once there is memory for it (see Memory above).
cat > "$OUT/slot.sh" <<SLOT
#!/bin/bash
w=\$1; shift
mem_ok() {  # KiB available on the machine and left in the scope
  local recent max anon
  recent=\$(find "$OUT/slots/recent" -type f -newermt '30 seconds ago' | wc -l)
  [ "\$(awk '/^MemAvailable/ {print \$2}' /proc/meminfo)" -ge $(kib "${MEM_FREE:-4G}") ] || return 1
  max=\$(cat "$CG/memory.max" 2>/dev/null) || return 0
  [ "\$max" = max ] && return 0
  anon=\$(awk '\$1 == "anon" {print \$2}' "$CG/memory.stat")
  [ \$(( (max - anon) / 1024 )) -ge \$(( $(kib "${MEM_SLOT:-3G}") * (recent + 1) )) ]
}
while :; do
  exec 8>"$OUT/slots/start"; flock 8
  if mem_ok; then
    for i in \$(seq $J); do
      exec 9>"$OUT/slots/\$i"
      flock -n 9 && { touch "$OUT/slots/recent/\$\$"; exec 8>&-; "\$@"; exit; }
    done
  fi
  exec 8>&- 9>&-; sleep "\$w"
done
SLOT
chmod +x "$OUT/slot.sh"
has() { case " $PARTS " in *" $1 "*) return 0;; esac; return 1; }
log() { echo "[$(date +%T)] $*" | tee -a "$OUT/summary"; }
export TMPDIR=$OUT/tmp CARGO_INCREMENTAL=0 LC_COLLATE=C
ulimit -c 0
# Miri writes miri_debugger.log into its working directory, gigabytes per run.
for d in "$K/kmiri" "$K/asterinas" "$K"/tests/* "$K/blueos"; do [ -d "$d" ] && ln -sf /dev/null "$d/miri_debugger.log"; done
for c in $KT_CRATES; do d=$K/asterinas/${c%%:*}; [ -d "$d" ] && ln -sf /dev/null "$d/miri_debugger.log"; done
T0=$(date +%s)
log "start $(git -C "$K" log --oneline -1) kmiri=$(git -C "$K/kmiri" rev-parse --short HEAD) parts=[$PARTS] J=$J mem=${FULL_TEST_SCOPE:-unlimited} prev=${PREV:-none}"
# Memory over time (MiB): the run's anonymous memory and the machine's available.
( while [ -d "$OUT/slots" ]; do
    echo "$(date +%T) $(( $(awk '$1 == "anon" {print $2}' "$CG/memory.stat" 2>/dev/null || echo 0) >> 20 )) $(awk '/^MemAvailable/ {print int($2/1024)}' /proc/meminfo)"
    sleep 30; done ) > "$OUT/mem.log" 2>/dev/null &

if has build; then
  s=$(date +%s)
  if (cd "$K/kmiri" && make install install-osdk) > "$OUT/build.log" 2>&1 &&
     (cd "$K/blueos" && ./run.sh setup && ./run.sh build) > "$OUT/bos-build.log" 2>&1; then
    log "build ok $(( $(date +%s) - s ))s"
  else
    log "BUILD FAILED $(( $(date +%s) - s ))s (build.log, bos-build.log)"; exit 1
  fi
fi

if has ui; then
  # The UI suites run alone: next to other `./miri test` runs some of their tests
  # fail. ui_test stops at the first suite with a failure, so each suite runs on
  # its own and its failure set is compared with the earlier run's.
  s=$(date +%s); mkdir -p "$OUT/ui"
  ( while [ ! -e "$OUT/ui/done" ]; do
      # ps sometimes gives a just-started process a huge etimes, hence the upper bound.
      ps -eo pid,etimes,args | awk -v t="$UI_WATCHDOG" -v m="$K/kmiri/target/debug/miri " \
        '$2 > t && $2 < 1000000 && index($0, m) && /tests\/(pass|fail|panic)/ {print $1}' | xargs -r kill -9
      sleep 10; done ) &
  skips=(); for t in $UI_SKIP; do skips+=(--skip "$t"); done
  seg() { local n=$1; shift; local s1=$(date +%s)
    (cd "$K/kmiri" && ./miri test "$@" "${skips[@]}") > "$OUT/ui/$n.log" 2>&1
    grep -a '^FAILED TEST:' "$OUT/ui/$n.log" | sort -u > "$OUT/ui/$n.fail"
    echo "$n $(( $(date +%s) - s1 ))s fails=$(wc -l < "$OUT/ui/$n.fail")"; }
  if [ -n "${UI_ARGS:-}" ]; then
    # shellcheck disable=SC2086
    r=$(seg sel $UI_ARGS)
  else
    # KMiri's own pass suites (tests/pass/kmiri, tests/pass-dep/kmiri) come
    # after tests/pass, which has failures, so they need a run of their own.
    r=$(seg pass tests/; seg passdep tests/pass-dep; seg kmiri tests/pass/kmiri tests/pass-dep/kmiri
        seg fail tests/panic tests/fail; seg faildep tests/fail/kmiri tests/fail-dep)
  fi
  touch "$OUT/ui/done"
  cmp=""
  if [ -n "$PREV" ]; then
    # A failure is new if no suite of the earlier run had it.
    prevfail() { cat "$PREV"/ui/*.fail | grep -v -x -F "$(printf 'FAILED TEST: %s\n' $UI_SKIP)" | sort -u; }
    comm -13 <(prevfail) <(cat "$OUT"/ui/*.fail | sort -u) > "$OUT/ui/new.fail"
    cmp=" new-failures=$(wc -l < "$OUT/ui/new.fail")"
    if [ -z "${UI_ARGS:-}" ]; then
      comm -23 <(prevfail) <(cat "$OUT"/ui/*.fail | sort -u) > "$OUT/ui/gone.fail"
      cmp="$cmp no-longer-failing=$(wc -l < "$OUT/ui/gone.fail")"
    fi
  fi
  log "ui $(( $(date +%s) - s ))s [$(echo $r | tr '\n' ' ')]$cmp"
fi

# compare PREV_TSV OUT_TSV DIFF_FILE: tab-separated "key... outcome" lines; prints
# how the outcomes of the keys both have differ, how many keys are new and, with
# a fourth argument (a full run), how many of the earlier keys did not run.
compare() {
  python3 - "$@" <<'PY'
import sys
def read(p):
    d = {}
    for l in open(p):
        f = l.rstrip("\n").split("\t")
        if len(f) >= 2: d["\t".join(f[:-1])] = f[-1]
    return d
a, b = read(sys.argv[1]), read(sys.argv[2])
changed = sorted(k for k in a.keys() & b.keys() if a[k] != b[k])
with open(sys.argv[3], "w") as f:
    for k in changed: f.write(f"{k}\t{a[k]} -> {b[k]}\n")
    for k in sorted(b.keys() - a.keys()): f.write(f"{k}\tnew: {b[k]}\n")
only = len(b.keys() - a.keys())
gone = len(a.keys() - b.keys()) if len(sys.argv) > 4 else 0
print(f" vs prev: {len(changed)} changed" + (" (" + ", ".join(f"{k.replace(chr(9), ' ')} {a[k]}->{b[k]}" for k in changed[:5]) + ")" if changed else "")
      + (f", {only} not in prev" if only else "") + (f", {gone} of prev MISSING" if gone else ""))
PY
}

part_ast() {
  local s=$(date +%s) L=$OUT/ast; mkdir -p "$L"
  local tests; tests=$(cd "$K/kmiri" && make -s -p -n asterinas-test-all 2>/dev/null | sed -n "s/^ASTERINAS_TESTS := //p" | head -1)
  run_one() {
    local s1=$(date +%s)
    case "$1" in
      ktest-runner) "$OUT/slot.sh" 2 make -o install -o install-osdk asterinas-ktest-runner ASTERINAS_TOML="$K/tests/asterinas.toml" ;;
      *) "$OUT/slot.sh" 2 make -o install -o install-osdk asterinas-test-all ASTERINAS_TESTS="$1" ASTERINAS_TOML="$K/tests/asterinas.toml" RUN_KTEST_RUNNER_TEST=true ;;
    esac > "$L/$1.log" 2>&1
    local rc=$?; echo "$1 rc=$rc $(( $(date +%s) - s1 ))s" >> "$L/times.txt"
    # Each test builds into its own target directory (0.7-2.2 GB); keep it only for a failure.
    [ $rc = 0 ] && [ -d "$K/tests/$1/target" ] && rm -rf "$K/tests/$1/target"
  }
  export -f run_one; export K L OUT
  [ -n "${AST_TESTS:-}" ] && tests=$AST_TESTS || tests="ktest-runner $tests"
  echo "$tests" | tr ' ' '\n' | sed '/^$/d' |
    python3 -c '
import re, sys
prev = {}
try:
    for l in open(sys.argv[1]):
        m = re.match(r"(\S+) rc=\S+ (\d+)s", l)
        if m: prev[m.group(1)] = int(m.group(2))
except OSError: pass
names = [l.strip() for l in sys.stdin if l.strip()]
names.sort(key=lambda n: -prev.get(n, 10**9))
print("\n".join(names))' "${PREV:-/nonexistent}/ast/times.txt" |
    (cd "$K/kmiri" && xargs -P "$AST_J" -I{} bash -c 'run_one "$@"' _ {})
  local failed; failed=$(grep -v ' rc=0 ' "$L/times.txt" | cut -d' ' -f1 | sort | tr '\n' ' ')
  local cmp=""
  if [ -n "$PREV" ]; then
    cmp=$(compare <(sed -E 's/ rc=(\S+) [0-9]+s$/\t\1/' "$PREV/ast/times.txt") <(sed -E 's/ rc=(\S+) [0-9]+s$/\t\1/' "$L/times.txt") "$L/diff" $([ -z "${AST_TESTS:-}" ] && echo full))
  fi
  log "ast $(( $(date +%s) - s ))s tests=$(wc -l < "$L/times.txt") failed=[${failed}]$cmp"
}

part_bos() {
  local s=$(date +%s)
  # What `run.sh sweep` does, with each kernel under a slot.
  local W=$K/blueos/work/sweep rc=0
  rm -rf "$W"; mkdir -p "$W/logs"; touch "$W/results.tsv"
  ln -sf /dev/null "$K/blueos/kernel/out/kmiri.debug.dsc/miri_debugger.log"
  if [ -n "${BOS_TESTS:-}" ]; then
    echo "$BOS_TESTS" | tr ' ' '\n' | sed '/^$/d' > "$W/tests"
  else
    (cd "$K/blueos" && "$OUT/slot.sh" 3 ./run.sh list) > "$W/tests" 2> "$OUT/bos-list.log" || rc=$?
  fi
  (cd "$K/blueos" && xargs -P "$BOS_J" -I{} "$OUT/slot.sh" 3 ./run.sh sweep-one {} "$BOS_SECS") < "$W/tests" > "$OUT/bos-sweep.log" 2>&1 || rc=$?
  cut -f1,2 "$W/results.tsv" | sort > "$OUT/bos.tsv"
  local cmp=""
  if [ -n "$PREV" ]; then
    cmp=$(compare "$PREV/bos.tsv" "$OUT/bos.tsv" "$OUT/bos.diff" $([ -z "${BOS_TESTS:-}" ] && echo full))
  fi
  log "bos $(( $(date +%s) - s ))s rc=$rc tests=$(wc -l < "$OUT/bos.tsv") $(cut -f2 "$OUT/bos.tsv" | sort | uniq -c | awk '{printf "%s=%s ", $2, $1}')$cmp"
}

part_kt() {
  local s=$(date +%s) prev=()
  [ -n "$PREV" ] && [ -d "$PREV/kt" ] && prev=(--prev "$PREV/kt")
  # shellcheck disable=SC2086
  (cd "$K/asterinas" && OSDK_LOCAL_DEV=1 PER_TEST=${PER_TEST:-300} KTEST_WRAP="$OUT/slot.sh 1" \
     MIRIFLAGS="-Zkmiri-toml=$K/tests/asterinas-ktest.toml -Zmiri-permissive-provenance -Zmiri-tree-borrows" \
     python3 "$K/tool/ktest-par.py" "${prev[@]}" "$OUT/kt" "$KT_J" $KT_CRATES) > "$OUT/kt.log" 2>&1
  # Per-test outcomes, compared by test name: shards and kernels differ between runs.
  for f in "$OUT"/kt/*/ledger.tsv; do
    case $f in *.s[0-9]*/ledger.tsv) continue;; esac
    awk -F'\t' -v c="$(basename "$(dirname "$f")")" '$1 != "<runner>" {print c "\t" $1 "\t" $2}' "$f"
  done | sort -u > "$OUT/kt.tsv"
  local cmp=""
  if [ -n "$PREV" ] && [ -f "$PREV/kt.tsv" ]; then
    cmp=$(compare "$PREV/kt.tsv" "$OUT/kt.tsv" "$OUT/kt.diff" $([ -z "${KT_SUBSET:-}" ] && echo full))
  fi
  log "kt $(( $(date +%s) - s ))s tests=$(wc -l < "$OUT/kt.tsv") $(cut -f3 "$OUT/kt.tsv" | sort | uniq -c | awk '{printf "%s=%s ", $2, $1}')$cmp"
}

export CARGO_BUILD_JOBS=${TEST_BUILD_JOBS:-4}
pids=()
has ast && { part_ast & pids+=($!); }
has bos && { part_bos & pids+=($!); }
has kt && { part_kt & pids+=($!); }
# With no part there is nothing to wait for (a bare `wait` would wait for the
# memory log, which stops only below).
[ ${#pids[@]} -gt 0 ] && wait "${pids[@]}" 2>/dev/null
rm -rf "$OUT/tmp" "$OUT/slots"
log "END $(( $(date +%s) - T0 ))s peak-mem=$(( $(cat "$CG/memory.peak" 2>/dev/null || echo 0) >> 20 ))MiB oom-killed=$(awk '$1 == "oom_kill" {print $2}' "$CG/memory.events" 2>/dev/null || echo ?)"
