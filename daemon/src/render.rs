//! Bounded image decoding, fill-mode scaling (`crop`, `fit`, `stretch`), and fast XRGB8888 blending.

use std::fs;
use std::path::Path;

use image::imageops::FilterType;
use image::{DynamicImage, ImageReader, Limits};

use crate::config::FillMode;

/// Hard caps to prevent huge or crafted images from exhausting daemon memory.
pub const MAX_IMAGE_FILE_BYTES: u64 = 128 * 1024 * 1024;
pub const MAX_IMAGE_DIMENSION: u32 = 16_384;
pub const MAX_DECODE_ALLOC_BYTES: u64 = 256 * 1024 * 1024;

/// Decode `path` within strict memory and dimension limits.
pub fn decode_image_bounded(path: &Path) -> Result<DynamicImage, String> {
    let meta = fs::metadata(path).map_err(|e| format!("cannot stat {}: {e}", path.display()))?;
    if !meta.is_file() {
        return Err(format!("not a regular file: {}", path.display()));
    }
    if meta.len() > MAX_IMAGE_FILE_BYTES {
        return Err(format!(
            "image exceeds {} MiB size cap: {}",
            MAX_IMAGE_FILE_BYTES / (1024 * 1024),
            path.display()
        ));
    }

    let mut reader = ImageReader::open(path)
        .map_err(|e| format!("cannot open {}: {e}", path.display()))?
        .with_guessed_format()
        .map_err(|e| format!("cannot detect format of {}: {e}", path.display()))?;

    let mut limits = Limits::default();
    limits.max_image_width = Some(MAX_IMAGE_DIMENSION);
    limits.max_image_height = Some(MAX_IMAGE_DIMENSION);
    limits.max_alloc = Some(MAX_DECODE_ALLOC_BYTES);
    reader.limits(limits);

    reader
        .decode()
        .map_err(|e| format!("decode failed for {}: {e}", path.display()))
}

/// Decode `path` within strict memory limits and scale it to `(dst_w, dst_h)` in `XRGB8888`.
/// Drops the decoded source image immediately before returning so idle memory stays bounded.
#[cfg(test)]
pub fn render_wallpaper_xrgb8888(
    path: &Path,
    dst_w: u32,
    dst_h: u32,
    fill_mode: FillMode,
) -> Result<Vec<u32>, String> {
    if dst_w == 0 || dst_h == 0 {
        return Err("target surface dimension is zero".to_string());
    }
    let img = decode_image_bounded(path)?;
    Ok(scale_to_xrgb8888(&img, dst_w, dst_h, fill_mode))
}

/// Scale `img` into a `(dst_w * dst_h)` XRGB8888 pixel buffer using `fill_mode`.
pub fn scale_to_xrgb8888(
    img: &DynamicImage,
    dst_w: u32,
    dst_h: u32,
    fill_mode: FillMode,
) -> Vec<u32> {
    let src_w = img.width().max(1);
    let src_h = img.height().max(1);
    let mut out = vec![0xFF00_0000u32; (dst_w as usize).saturating_mul(dst_h as usize)];

    match fill_mode {
        FillMode::Stretch => {
            let resized = image::imageops::resize(img, dst_w, dst_h, FilterType::Triangle);
            blit_rgba_to_xrgb(resized.as_raw(), dst_w, dst_h, &mut out, dst_w, 0, 0);
        }
        FillMode::Crop => {
            // Zero-copy center-crop view avoids duplicating multi-hundred-MB huge sources before resize.
            let src_ratio = u64::from(src_w) * u64::from(dst_h);
            let dst_ratio = u64::from(dst_w) * u64::from(src_h);
            let (crop_x, crop_y, crop_w, crop_h) = if src_ratio > dst_ratio {
                let cw = ((u64::from(src_h) * u64::from(dst_w)) / u64::from(dst_h))
                    .clamp(1, u64::from(src_w)) as u32;
                ((src_w - cw) / 2, 0, cw, src_h)
            } else if src_ratio < dst_ratio {
                let ch = ((u64::from(src_w) * u64::from(dst_h)) / u64::from(dst_w))
                    .clamp(1, u64::from(src_h)) as u32;
                (0, (src_h - ch) / 2, src_w, ch)
            } else {
                (0, 0, src_w, src_h)
            };
            let cropped = image::imageops::crop_imm(img, crop_x, crop_y, crop_w, crop_h);
            let resized = image::imageops::resize(&*cropped, dst_w, dst_h, FilterType::Triangle);
            blit_rgba_to_xrgb(resized.as_raw(), dst_w, dst_h, &mut out, dst_w, 0, 0);
        }
        FillMode::Fit => {
            let scale_w = f64::from(dst_w) / f64::from(src_w);
            let scale_h = f64::from(dst_h) / f64::from(src_h);
            let scale = scale_w.min(scale_h);
            let fit_w = ((f64::from(src_w) * scale).round() as u32).clamp(1, dst_w);
            let fit_h = ((f64::from(src_h) * scale).round() as u32).clamp(1, dst_h);
            let off_x = (dst_w - fit_w) / 2;
            let off_y = (dst_h - fit_h) / 2;
            let resized = image::imageops::resize(img, fit_w, fit_h, FilterType::Triangle);
            blit_rgba_to_xrgb(
                resized.as_raw(),
                fit_w,
                fit_h,
                &mut out,
                dst_w,
                off_x,
                off_y,
            );
        }
    }

    out
}

fn blit_rgba_to_xrgb(
    src_rgba: &[u8],
    src_w: u32,
    src_h: u32,
    dst: &mut [u32],
    dst_stride: u32,
    off_x: u32,
    off_y: u32,
) {
    let sw = src_w as usize;
    let sh = src_h as usize;
    let stride = dst_stride as usize;
    let ox = off_x as usize;
    let oy = off_y as usize;

    for y in 0..sh {
        let srow = &src_rgba[y * sw * 4..(y + 1) * sw * 4];
        let drow = &mut dst[(oy + y) * stride + ox..(oy + y) * stride + ox + sw];
        for (px, out_px) in srow.as_chunks::<4>().0.iter().zip(drow.iter_mut()) {
            let a = u32::from(px[3]);
            let (r, g, b) = if a == 255 {
                (u32::from(px[0]), u32::from(px[1]), u32::from(px[2]))
            } else {
                // Premultiply against black desktop background.
                (
                    (u32::from(px[0]) * a) / 255,
                    (u32::from(px[1]) * a) / 255,
                    (u32::from(px[2]) * a) / 255,
                )
            };
            *out_px = 0xFF00_0000 | (r << 16) | (g << 8) | b;
        }
    }
}

/// Branchless SWAR integer crossfade between two `XRGB8888` buffers.
/// `alpha` is in `0..=256` (`0` = 100% `from`, `256` = 100% `to`).
pub fn blend_xrgb8888(from: &[u32], to: &[u32], alpha: u32, out: &mut [u32]) {
    let a = alpha.min(256);
    if a == 0 {
        out.copy_from_slice(from);
        return;
    }
    if a == 256 {
        out.copy_from_slice(to);
        return;
    }
    let inv = 256 - a;
    for ((&s, &d), o) in from.iter().zip(to.iter()).zip(out.iter_mut()) {
        let rb = (((s & 0x00FF_00FF) * inv + (d & 0x00FF_00FF) * a) >> 8) & 0x00FF_00FF;
        let g = (((s & 0x0000_FF00) * inv + (d & 0x0000_FF00) * a) >> 8) & 0x0000_FF00;
        *o = 0xFF00_0000 | rb | g;
    }
}

#[cfg(test)]
#[allow(clippy::expect_used, clippy::unwrap_used)]
mod tests {
    use super::*;
    use image::{ImageBuffer, Rgb};

    #[test]
    fn fit_mode_adds_black_letterbox_bars() {
        // Wide 20x10 red image fitted into 20x20 canvas -> top/bottom bars must be black.
        let img: ImageBuffer<Rgb<u8>, Vec<u8>> =
            ImageBuffer::from_pixel(20, 10, Rgb([220, 30, 40]));
        let buf = scale_to_xrgb8888(&DynamicImage::ImageRgb8(img), 20, 20, FillMode::Fit);
        assert_eq!(buf[0], 0xFF00_0000);
        assert_eq!(buf[10 * 20 + 10], 0xFFDC_1E28);
        assert_eq!(buf[19 * 20 + 10], 0xFF00_0000);
    }

    #[test]
    fn crop_mode_fills_entire_canvas_from_center() {
        // 40x10 image: left 10px green, center 20px red, right 10px blue -> cropped to 20x20 keeps center red.
        let mut img: ImageBuffer<Rgb<u8>, Vec<u8>> = ImageBuffer::new(40, 10);
        for y in 0..10 {
            for x in 0..40 {
                let px = if x < 10 {
                    Rgb([0, 255, 0])
                } else if x < 30 {
                    Rgb([240, 20, 20])
                } else {
                    Rgb([0, 0, 255])
                };
                img.put_pixel(x, y, px);
            }
        }
        let buf = scale_to_xrgb8888(&DynamicImage::ImageRgb8(img), 20, 20, FillMode::Crop);
        assert_eq!(buf[10 * 20 + 10], 0xFFF0_1414);
        assert_eq!(buf[0], 0xFFF0_1414);
    }

    #[test]
    fn blend_endpoints_and_midpoint() {
        let a = [0xFF00_0000, 0xFF00_FF00];
        let b = [0xFFFF_FFFF, 0xFF00_00FF];
        let mut out = [0u32; 2];

        blend_xrgb8888(&a, &b, 0, &mut out);
        assert_eq!(out, a);

        blend_xrgb8888(&a, &b, 256, &mut out);
        assert_eq!(out, b);

        blend_xrgb8888(&a, &b, 128, &mut out);
        assert_eq!(out[0], 0xFF7F_7F7F);
        assert_eq!(out[1], 0xFF00_7F7F);
    }

    #[test]
    fn corrupt_image_returns_error_without_panic() {
        let dir = std::env::temp_dir().join(format!("shutterd-render-test-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let bad = dir.join("corrupt.png");
        fs::write(&bad, b"not a valid png at all").expect("write fixture");
        let res = render_wallpaper_xrgb8888(&bad, 64, 64, FillMode::Crop);
        let _ = fs::remove_dir_all(&dir);
        assert!(res.is_err());
    }

    #[test]
    fn huge_dimension_png_header_is_rejected_by_limits() {
        // Minimal PNG header claiming 30000x30000 (> MAX_IMAGE_DIMENSION) without allocating pixels.
        let mut crafted = vec![
            0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A, // signature
            0x00, 0x00, 0x00, 0x0D, // IHDR length
            b'I', b'H', b'D', b'R',
        ];
        crafted.extend_from_slice(&30_000u32.to_be_bytes());
        crafted.extend_from_slice(&30_000u32.to_be_bytes());
        crafted.extend_from_slice(&[8, 2, 0, 0, 0]); // 8-bit RGB
        crafted.extend_from_slice(&[0, 0, 0, 0]); // dummy CRC

        let dir = std::env::temp_dir().join(format!("shutterd-huge-test-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let huge = dir.join("huge.png");
        fs::write(&huge, &crafted).expect("write crafted png");
        let res = render_wallpaper_xrgb8888(&huge, 64, 64, FillMode::Stretch);
        let _ = fs::remove_dir_all(&dir);
        assert!(res.is_err());
    }
}
