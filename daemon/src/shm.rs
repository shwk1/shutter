//! `wl_shm` buffer backed by an anonymous Linux `memfd` (`XRGB8888`).

use std::ffi::CString;
use std::os::fd::{AsFd, FromRawFd, OwnedFd};
use std::ptr::NonNull;

use wayland_client::QueueHandle;
use wayland_client::protocol::wl_buffer::WlBuffer;
use wayland_client::protocol::wl_shm::{Format, WlShm};

/// Single `wl_shm` buffer mapped in memory and tracked by `busy` (`wl_buffer.release`).
pub struct ShmSlot {
    pub id: u64,
    pub width: u32,
    pub height: u32,
    pub busy: bool,
    pub buffer: WlBuffer,
    _fd: OwnedFd,
    ptr: NonNull<u32>,
    byte_len: usize,
    pixel_len: usize,
}

impl ShmSlot {
    pub fn create<D>(
        shm: &WlShm,
        qh: &QueueHandle<D>,
        id: u64,
        width: u32,
        height: u32,
    ) -> Result<Self, String>
    where
        D: wayland_client::Dispatch<WlBuffer, u64>
            + wayland_client::Dispatch<wayland_client::protocol::wl_shm_pool::WlShmPool, ()>
            + 'static,
    {
        if width == 0 || height == 0 {
            return Err("cannot allocate zero-sized shm buffer".to_string());
        }
        let stride_u64 = u64::from(width) * 4;
        let size_u64 = stride_u64.saturating_mul(u64::from(height));
        if stride_u64 > i32::MAX as u64 || size_u64 > i32::MAX as u64 {
            return Err(format!(
                "shm buffer dimensions overflow i32: {width}x{height}"
            ));
        }
        let stride = stride_u64 as i32;
        let size_i32 = size_u64 as i32;
        let byte_len = size_u64 as usize;
        let pixel_len = (width as usize).saturating_mul(height as usize);

        let name = CString::new("shutterd-wl").map_err(|e| e.to_string())?;
        // SAFETY: `SYS_memfd_create` takes a valid NUL-terminated name and `MFD_CLOEXEC`.
        let raw_fd = unsafe {
            libc::syscall(
                libc::SYS_memfd_create,
                name.as_ptr(),
                libc::MFD_CLOEXEC as libc::c_uint,
            ) as libc::c_int
        };
        if raw_fd < 0 {
            return Err(format!(
                "memfd_create failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        // SAFETY: `raw_fd` is a newly created valid file descriptor owned exclusively here.
        let fd = unsafe { OwnedFd::from_raw_fd(raw_fd) };

        // SAFETY: `fd` is valid and `size_i32 > 0`.
        let trunc_rc = unsafe { libc::ftruncate(raw_fd, size_i32 as libc::off_t) };
        if trunc_rc != 0 {
            return Err(format!(
                "ftruncate({size_i32}) failed: {}",
                std::io::Error::last_os_error()
            ));
        }

        // SAFETY: mapping `byte_len` bytes of our freshly sized memfd with read/write shared access.
        let mapped = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                byte_len,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                raw_fd,
                0,
            )
        };
        if mapped == libc::MAP_FAILED {
            return Err(format!("mmap failed: {}", std::io::Error::last_os_error()));
        }
        let Some(ptr) = NonNull::new(mapped.cast::<u32>()) else {
            // SAFETY: unmap non-null check failure cannot happen on valid mmap, guard anyway.
            unsafe {
                libc::munmap(mapped, byte_len);
            }
            return Err("mmap returned null pointer".to_string());
        };

        let pool = shm.create_pool(fd.as_fd(), size_i32, qh, ());
        let buffer = pool.create_buffer(
            0,
            width as i32,
            height as i32,
            stride,
            Format::Xrgb8888,
            qh,
            id,
        );
        // The Wayland spec guarantees the buffer retains the pool's backing memory after pool destroy.
        pool.destroy();

        Ok(Self {
            id,
            width,
            height,
            busy: false,
            buffer,
            _fd: fd,
            ptr,
            byte_len,
            pixel_len,
        })
    }

    pub fn pixels(&self) -> &[u32] {
        // SAFETY: `self.ptr` points to `pixel_len` initialized `u32` elements (zeroed by memfd).
        unsafe { std::slice::from_raw_parts(self.ptr.as_ptr(), self.pixel_len) }
    }

    pub fn pixels_mut(&mut self) -> &mut [u32] {
        // SAFETY: exclusive `&mut self` guarantees unique access to the mapped memfd slice.
        unsafe { std::slice::from_raw_parts_mut(self.ptr.as_ptr(), self.pixel_len) }
    }
}

impl Drop for ShmSlot {
    fn drop(&mut self) {
        self.buffer.destroy();
        // SAFETY: `self.ptr` and `self.byte_len` came directly from `libc::mmap` in `create`.
        unsafe {
            libc::munmap(self.ptr.as_ptr().cast::<libc::c_void>(), self.byte_len);
        }
    }
}
