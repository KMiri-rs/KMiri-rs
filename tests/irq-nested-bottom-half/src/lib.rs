// SPDX-License-Identifier: MPL-2.0

//! Checks that an interrupt that arrives while the level-1 bottom half runs
//! with local IRQs on nests, as it does on the hardware: it goes through
//! Asterinas' native trap path again, at interrupt level 2, where OSTD runs
//! the level-2 bottom half instead of the level-1 one.
//!
//! `kmiri.toml` injects a timer interrupt at the first point after
//! `process_l1` turns local IRQs on. If KMiri did not deliver interrupts
//! inside a handler, that point would never be eligible, the level-2 bottom
//! half would never run, and the final assertion would fail.

#![no_std]
#![deny(unsafe_code)]
#![feature(format_args_nl)]

extern crate alloc;

use core::sync::atomic::{AtomicUsize, Ordering};

static TICKS: AtomicUsize = AtomicUsize::new(0);
static L1_RUNS: AtomicUsize = AtomicUsize::new(0);
static L2_RUNS: AtomicUsize = AtomicUsize::new(0);

fn bottom_half_l1(
    guard: ostd::irq::DisabledLocalIrqGuard,
    _irq_num: u8,
) -> ostd::irq::DisabledLocalIrqGuard {
    L1_RUNS.fetch_add(1, Ordering::SeqCst);
    guard
}

fn bottom_half_l2(_irq_num: u8) {
    L2_RUNS.fetch_add(1, Ordering::SeqCst);
}

#[ostd::ktest::miri_main]
fn kernel_main() {
    ostd::irq::register_bottom_half_handler_l1(bottom_half_l1);
    ostd::irq::register_bottom_half_handler_l2(bottom_half_l2);
    ostd::timer::register_callback_on_cpu(|| {
        TICKS.fetch_add(1, Ordering::SeqCst);
    });

    for _ in 0..10_000 {
        if L2_RUNS.load(Ordering::SeqCst) >= 1 {
            break;
        }
        core::hint::spin_loop();
    }

    let ticks = TICKS.load(Ordering::SeqCst);
    let l1_runs = L1_RUNS.load(Ordering::SeqCst);
    let l2_runs = L2_RUNS.load(Ordering::SeqCst);
    ostd::miri_println!(
        "irq-nested-bottom-half: ticks={} l1_runs={} l2_runs={}",
        ticks,
        l1_runs,
        l2_runs
    );
    assert!(l2_runs >= 1, "no interrupt nested in the level-1 bottom half");
    assert!(ticks >= l1_runs + l2_runs);
    ostd::miri_println!("irq-nested-bottom-half: nested interrupt verified");
}
