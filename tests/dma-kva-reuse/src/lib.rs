// SPDX-License-Identifier: MPL-2.0

//! DMA buffers are allocated and dropped one after another. A `DmaCoherent`
//! for a device that is not cache-coherent maps its frames in a kernel virtual
//! area. Dropping it unmaps the area without flushing the TLB (`KVirtArea`
//! leaves that to its users, Asterinas issue #2849) and frees the frames after
//! an RCU grace period. The next buffer takes the same kernel virtual
//! addresses, on other frames (the test has the freed frame taken first), and
//! `alloc_kva` flushes them on all CPUs then.
//!
//! KMiri gives every CPU a TLB (`[tlb]`), so without that flush the accesses
//! to a buffer would reach the freed frames of the one before. KMiri must
//! report nothing.

#![no_std]
#![deny(unsafe_code)]
#![feature(format_args_nl)]

extern crate alloc;

use alloc::{boxed::Box, vec::Vec};
use core::sync::atomic::{AtomicBool, AtomicUsize, Ordering::SeqCst};

use ostd::{
    mm::{FrameAllocOptions, VmIo, dma::DmaCoherent},
    sync::Rcu,
    task::{Task, TaskOptions},
};

const ROUNDS: usize = 4;

/// The RCU grace periods that have passed.
static GRACE_PERIODS: AtomicUsize = AtomicUsize::new(0);
static STOP: AtomicBool = AtomicBool::new(false);
static DRIVER_DONE: AtomicBool = AtomicBool::new(false);

/// Counts a grace period when RCU reclaims it.
struct Old(bool);

impl Drop for Old {
    fn drop(&mut self) {
        if self.0 {
            GRACE_PERIODS.fetch_add(1, SeqCst);
        }
    }
}

/// Waits until what was handed to RCU so far has been reclaimed.
fn wait_for_grace_period() {
    let passed = GRACE_PERIODS.load(SeqCst);
    let rcu = Rcu::new(Box::new(Old(true)));
    rcu.update(Box::new(Old(false)));
    for _ in 0..10_000 {
        if GRACE_PERIODS.load(SeqCst) != passed {
            return;
        }
        Task::yield_now();
    }
    panic!("timed out waiting for an RCU grace period");
}

#[ostd::ktest::miri_main]
fn kernel_main() {
    TaskOptions::new(|| {
        // A second task, so that the CPU switches tasks: a grace period needs that.
        let _peer = TaskOptions::new(|| {
            while !STOP.load(SeqCst) {
                Task::yield_now();
            }
        })
        .spawn()
        .unwrap();

        let mut others = Vec::new();
        for round in 0..ROUNDS {
            let dma = DmaCoherent::alloc(1, false).unwrap();
            // A new buffer is zeroed.
            assert_eq!(dma.read_val::<u64>(0).unwrap(), 0);
            let value = 0xd0d0_0000 + round as u64;
            dma.write_val(0, &value).unwrap();
            assert_eq!(dma.read_val::<u64>(0).unwrap(), value);
            drop(dma);
            // The frame of the buffer is freed, and something else takes it:
            // the next buffer is on another frame.
            wait_for_grace_period();
            others.push(FrameAllocOptions::new().alloc_frame().unwrap());
        }

        STOP.store(true, SeqCst);
        ostd::miri_println!("dma-kva-reuse: ok, rounds = {ROUNDS}");
        DRIVER_DONE.store(true, SeqCst);
    })
    .spawn()
    .unwrap();

    while !DRIVER_DONE.load(SeqCst) {
        Task::yield_now();
    }
}
