// SPDX-License-Identifier: MPL-2.0

//! Two CPUs, each with a `VmSpace` of its own activated. Both spaces map the
//! user address `USER`, onto different frames. Each CPU keeps writing a value
//! of its own there and reading it back while the other CPU does the same.
//! A CPU translates through its own page table, so it reads what it wrote.

#![no_std]
#![deny(unsafe_code)]
#![feature(format_args_nl)]

extern crate alloc;

#[path = "../../smp-ap-tasks/src/pin_sched.rs"]
mod pin_sched;

use alloc::sync::Arc;
use core::sync::atomic::{AtomicUsize, Ordering::SeqCst};

use ostd::{
    cpu::num_cpus,
    mm::{CachePolicy, FrameAllocOptions, PageFlags, PageProperty, VmSpace},
    task::{Task, TaskOptions},
};
use pin_sched::Pinned;

const USER: usize = 0x1000;
const ROUNDS: usize = 20;

static ACTIVATED: AtomicUsize = AtomicUsize::new(0);
static DONE: AtomicUsize = AtomicUsize::new(0);

fn wait_until(what: &str, cond: impl Fn() -> bool) {
    for _ in 0..10_000 {
        if cond() {
            return;
        }
        Task::yield_now();
    }
    panic!("timed out waiting until {what}");
}

fn user_task(cpu: usize) {
    let vm = Arc::new(VmSpace::new());
    let frame = FrameAllocOptions::new().zeroed(true).alloc_frame().unwrap();
    let prop = PageProperty::new_user(PageFlags::RW, CachePolicy::Writeback);
    {
        let preempt = ostd::task::disable_preempt();
        let mut cursor = vm.cursor_mut(&preempt, &(USER..USER + 0x1000)).unwrap();
        cursor.map(frame.into(), prop);
    }
    vm.activate();
    ACTIVATED.fetch_add(1, SeqCst);
    wait_until("both CPUs activated a VmSpace", || ACTIVATED.load(SeqCst) == 2);

    for round in 0..ROUNDS {
        let value = ((cpu + 1) << 32 | round) as u64;
        vm.writer(USER, 8).unwrap().write_val(&value).unwrap();
        Task::yield_now();
        let read: u64 = vm.reader(USER, 8).unwrap().read_val().unwrap();
        assert_eq!(read, value, "CPU {cpu} read another CPU's frame");
    }
    DONE.fetch_add(1, SeqCst);
}

fn ap_entry() {
    let cpu = pin_sched::cpu();
    TaskOptions::new(move || user_task(cpu)).data(Pinned(cpu)).spawn().unwrap();
}

#[ostd::ktest::miri_main]
fn kernel_main() {
    assert_eq!(num_cpus(), 2);
    pin_sched::install(ap_entry);

    TaskOptions::new(|| user_task(0)).spawn().unwrap();

    while DONE.load(SeqCst) != 2 {
        Task::yield_now();
    }
    ostd::miri_println!("smp-vmspace-per-cpu: ok, rounds = {ROUNDS}");
}
