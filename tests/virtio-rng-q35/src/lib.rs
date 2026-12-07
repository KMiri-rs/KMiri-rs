//! Asterinas' own virtio entropy driver (`aster-virtio`) drives the virtio-rng
//! device of `kmiri.toml` through its MSI-X interrupt, as on QEMU q35,
//! Asterinas' default test machine:
//!
//! - `aster-pci` finds the ECAM window in the ACPI MCFG table and
//!   `aster-virtio` walks the PCI bus. It finds the device (1af4:1044) in slot
//!   9, sets up its queue, programs an MSI-X vector for it and enables MSI-X.
//! - A read through `try_read` submits a request; the device fills the buffer
//!   and sends the MSI-X message; the driver's interrupt handler marks the
//!   buffer ready, and the next read returns the bytes.
//!
//! Expected: "virtio-rng-q35: read ok", and the kernel powers off.
#![no_std]
#![deny(unsafe_code)]
#![feature(format_args_nl)]

extern crate alloc;

use alloc::vec;
use core::sync::atomic::{AtomicU32, Ordering};

use aster_virtio::device::entropy;
use component::InitStage;
use ostd::{
    mm::VmWriter,
    task::{Task, TaskOptions},
};

/// Timer interrupts so far: the periodic timer of `kmiri.toml`, every 20000
/// basic blocks.
static TICKS: AtomicU32 = AtomicU32::new(0);
/// The device completes the request when it is notified, long before this
/// many timer interrupts arrive.
const MAX_TICKS: u32 = 100;

#[ostd::ktest::miri_main]
fn kernel_main() {
    component::init_all(InitStage::Bootstrap, component::parse_metadata!()).unwrap();

    let device = entropy::first_device().expect("no virtio entropy device");

    TaskOptions::new(move || {
        let mut bytes = vec![0u8; 64];
        let read = loop {
            let mut writer = VmWriter::from(&mut bytes[..]).to_fallible();
            if let Some(read) = device.try_read(&mut writer).unwrap() {
                break read;
            }
            // The request is in flight; the interrupt handler marks it ready.
            Task::yield_now();
        };
        assert_eq!(read, 64);
        // 64 random bytes are all 0 with probability 2^-512.
        assert!(bytes.iter().any(|byte| *byte != 0));
        ostd::miri_println!("virtio-rng-q35: read ok");
        ostd::power::poweroff(ostd::power::ExitCode::Success);
    })
    .data(())
    .spawn()
    .unwrap();

    // Without the completion interrupt the reader never gets bytes; the timer
    // still interrupts.
    ostd::timer::register_callback_on_cpu(|| {
        if TICKS.fetch_add(1, Ordering::Relaxed) == MAX_TICKS {
            ostd::miri_println!("virtio-rng-q35: the read did not complete");
            ostd::power::poweroff(ostd::power::ExitCode::Failure);
        }
    });
    loop {
        Task::yield_now();
    }
}
