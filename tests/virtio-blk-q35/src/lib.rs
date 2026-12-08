//! Asterinas' own virtio block driver (`aster-virtio`) drives the virtio block
//! device of `kmiri.toml` through its interrupt, as on QEMU q35, Asterinas'
//! default test machine:
//!
//! - The component system initializes the drivers. `aster-pci` finds the
//!   ECAM window in the ACPI MCFG table, and `aster-virtio` walks the PCI bus.
//!   It finds the block device (1af4:1042) in slot 6, reads its capabilities,
//!   sizes and acquires its BARs, sets up the virtqueue, programs an MSI-X
//!   vector for the queue and enables MSI-X.
//! - A read of block 0 through `aster-block` goes to the device; the device
//!   completes it later, on its own, and sends the MSI-X message; the driver's
//!   interrupt handler completes the bio, which wakes the reader.
//!
//! Expected: "virtio-blk-q35: read ok", and the kernel powers off. With
//! `one-vector.toml` (one MSI-X vector, QEMU's `vectors=1`) the driver panics
//! while probing and the kernel powers off with a failure.
#![no_std]
#![deny(unsafe_code)]
#![feature(format_args_nl)]

extern crate alloc;

use alloc::vec;
use core::sync::atomic::{AtomicU32, Ordering};

use aster_block::{
    BLOCK_SIZE,
    bio::{BioDirection, BioSegment, BioStatus},
    id::Bid,
};
use aster_virtio::device::block::device::BlockDevice as VirtioBlockDevice;
use component::InitStage;
use ostd::{
    mm::{VmWriter, io::util::HasVmReaderWriter},
    task::{Task, TaskOptions},
};

/// Timer interrupts so far: the periodic timer of `kmiri.toml`, as the local
/// APIC timer natively, every 20000 basic blocks.
static TICKS: AtomicU32 = AtomicU32::new(0);
/// The device completes the read 1000 basic blocks after it is notified, long
/// before this many timer interrupts arrive.
const MAX_TICKS: u32 = 100;

#[ostd::ktest::miri_main]
fn kernel_main() {
    component::init_all(InitStage::Bootstrap, component::parse_metadata!()).unwrap();

    let device = aster_block::lookup_by_name("vda").expect("no virtio block device");
    // The request thread that the kernel starts for each virtio block device
    // (`kernel/core/src/device/registry/block.rs`).
    let handler = device.clone();
    TaskOptions::new(move || {
        let device = handler.downcast_ref::<VirtioBlockDevice>().unwrap();
        loop {
            device.handle_requests();
        }
    })
    .data(())
    .spawn()
    .unwrap();

    // Waiting for the bio needs a task.
    TaskOptions::new(move || {
        let segment = BioSegment::alloc(1, BioDirection::FromDevice);
        let status = device.read_blocks(Bid::new(0), vec![segment.clone()]).unwrap();
        assert_eq!(status, BioStatus::Complete);
        let mut block = vec![0u8; BLOCK_SIZE];
        segment.reader().unwrap().read(&mut VmWriter::from(&mut block[..]));
        for (i, byte) in block.iter().enumerate() {
            assert_eq!(*byte, (i % 251) as u8, "byte {i} of the disk");
        }
        ostd::miri_println!("virtio-blk-q35: read ok");
        ostd::power::poweroff(ostd::power::ExitCode::Success);
    })
    .data(())
    .spawn()
    .unwrap();

    // Without the completion interrupt the reader sleeps forever; the timer
    // still interrupts.
    ostd::timer::register_callback_on_cpu(|| {
        // A panic cannot unwind out of an interrupt handler, so report and
        // power off instead.
        if TICKS.fetch_add(1, Ordering::Relaxed) == MAX_TICKS {
            ostd::miri_println!("virtio-blk-q35: the read did not complete");
            ostd::power::poweroff(ostd::power::ExitCode::Failure);
        }
    });
    loop {
        Task::yield_now();
    }
}
