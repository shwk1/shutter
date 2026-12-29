//! Wayland `zwlr_layer_shell_v1` background daemon and single-threaded `poll()` event loop.
//! Sleeps with zero wakeups while idle (or <= 1/min when enabled schedules exist), paces
//! crossfades via `wl_surface.frame`, and reloads `config.json` automatically via Linux `inotify`.

use std::collections::{HashMap, HashSet};
use std::ffi::CString;
use std::os::fd::{AsFd, AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::time::{Duration, Instant};

use wayland_client::backend::WaylandError;
use wayland_client::protocol::{
    wl_buffer, wl_callback, wl_compositor, wl_output, wl_registry, wl_shm, wl_shm_pool, wl_surface,
};
use wayland_client::{Connection, Dispatch, EventQueue, QueueHandle, WEnum, delegate_noop};
use wayland_protocols_wlr::layer_shell::v1::client::{zwlr_layer_shell_v1, zwlr_layer_surface_v1};

use crate::config::{
    self, Easing, EffectivePolicy, FillMode, LocalClock, OrderSelector, Playlist, ScheduleRule,
    ShutterConfig, TransitionKind,
};
use crate::ipc::{Command, IpcServer};
use crate::render::{blend_xrgb8888, decode_image_bounded, scale_to_xrgb8888};
use crate::shm::ShmSlot;

/// Safety cap for waiting on a compositor `wl_surface.frame` callback during an active crossfade.
const FRAME_FALLBACK_TIMEOUT: Duration = Duration::from_millis(100);
/// Maximum sleep between schedule checks when enabled schedules exist (handles suspend/resume).
const SCHEDULE_MAX_SLEEP_SECS: u64 = 60;
/// Debounce window for `config.json` inotify events so a GUI save + immediate command coalesce
/// (matches Plasma `main.qml:575-580`).
const CONFIG_RELOAD_DEBOUNCE: Duration = Duration::from_millis(30);

/// Per-batch cache: keeps only the last full-resolution `DynamicImage` (O(1) peak source RAM
/// across distinct huge wallpapers) while sharing scaled `Rc<Vec<u32>>` buffers when monitors
/// match `(path, size, fill_mode)`.
#[derive(Default)]
struct DecodeCache {
    last_decoded: Option<(PathBuf, image::DynamicImage)>,
    scaled: HashMap<(PathBuf, u32, u32, FillMode), Rc<Vec<u32>>>,
}

impl DecodeCache {
    fn new() -> Self {
        Self::default()
    }

    fn get_or_render(
        &mut self,
        path: &Path,
        dst_w: u32,
        dst_h: u32,
        fill_mode: FillMode,
    ) -> Result<Rc<Vec<u32>>, String> {
        if dst_w == 0 || dst_h == 0 {
            return Err("target surface dimension is zero".to_string());
        }
        let key = (path.to_path_buf(), dst_w, dst_h, fill_mode);
        if let Some(hit) = self.scaled.get(&key) {
            return Ok(Rc::clone(hit));
        }
        if self.last_decoded.as_ref().is_none_or(|(p, _)| p != path) {
            // Drop previous full-resolution source before decoding the next one.
            self.last_decoded = None;
            let img = decode_image_bounded(path)?;
            self.last_decoded = Some((path.to_path_buf(), img));
        }
        let (_, img) = self
            .last_decoded
            .as_ref()
            .ok_or_else(|| "decoded image cache miss".to_string())?;
        let pixels = Rc::new(scale_to_xrgb8888(img, dst_w, dst_h, fill_mode));
        self.scaled.insert(key, Rc::clone(&pixels));
        Ok(pixels)
    }
}

fn effective_source_folder(policy: &EffectivePolicy) -> PathBuf {
    policy
        .playlist
        .as_ref()
        .filter(|p| !p.folder_path.is_empty())
        .map(|p| config::expand_tilde(&p.folder_path))
        .unwrap_or_else(|| policy.folder_path.clone())
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct MonitorSourceSnapshot {
    folder: PathBuf,
    playlist: Option<Playlist>,
    fill_mode: FillMode,
}

impl MonitorSourceSnapshot {
    fn from_policy(policy: &EffectivePolicy) -> Self {
        Self {
            folder: effective_source_folder(policy),
            playlist: policy.playlist.clone(),
            fill_mode: policy.fill_mode,
        }
    }

    fn playlist_name(&self) -> Option<&str> {
        self.playlist.as_ref().map(|p| p.name.as_str())
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ReloadAction {
    Advance,
    Rerender,
    Keep,
}

/// Decide what a monitor should do on config reload:
/// - `force_advance`, missing current image, folder change, or playlist name change -> `Advance`
/// - Editing filters on the same active playlist -> `Advance` ONLY if the current image no longer
///   matches the updated playlist (avoids changing the wallpaper on every keystroke while typing).
/// - Only `fill_mode` changed -> `Rerender`.
fn decide_reload_action(
    force_advance: bool,
    has_current: bool,
    current_still_matches: bool,
    old: &MonitorSourceSnapshot,
    new: &MonitorSourceSnapshot,
) -> ReloadAction {
    if force_advance
        || !has_current
        || old.folder != new.folder
        || old.playlist_name() != new.playlist_name()
        || (old.playlist != new.playlist && !current_still_matches)
    {
        ReloadAction::Advance
    } else if old.fill_mode != new.fill_mode {
        ReloadAction::Rerender
    } else {
        ReloadAction::Keep
    }
}

/// Decide whether a monitor should advance due to a schedule rule change, updating `last_schedule`.
/// Covers `None -> Some(rule)`, `Some(rule) -> None`, and `Some(r1) -> Some(r2)` even with equal names.
fn schedule_should_advance(
    last_schedule: &mut Option<ScheduleRule>,
    active_schedule: Option<ScheduleRule>,
    manual_pin: bool,
) -> bool {
    if active_schedule == *last_schedule {
        return false;
    }
    *last_schedule = active_schedule;
    !manual_pin
}

/// Update `last_schedule` on config reload when the reload advances the monitor OR when the
/// monitor was already in sync with `old_schedule` (so editing the active rule's name or hours
/// does not change the wallpaper, while a schedule that began during pause still fires on resume).
fn update_schedule_on_reload(
    action: ReloadAction,
    last_schedule: &mut Option<ScheduleRule>,
    old_schedule: Option<&ScheduleRule>,
    active_schedule: Option<ScheduleRule>,
) {
    if action == ReloadAction::Advance || last_schedule.as_ref() == old_schedule {
        *last_schedule = active_schedule;
    }
}

fn schedule_sleep_secs(rules: &[ScheduleRule], clock: LocalClock) -> Option<u64> {
    if !rules.iter().any(|r| r.enabled) {
        return None;
    }
    let next = config::seconds_until_next_schedule_change(rules, clock);
    Some(next.map_or(SCHEDULE_MAX_SLEEP_SECS, |s| s.min(SCHEDULE_MAX_SLEEP_SECS)))
}

struct Crossfade {
    from_slot: ShmSlot,
    to_pixels: Rc<Vec<u32>>,
    started_at: Instant,
    duration_ms: u32,
    easing: Easing,
    frame_pending: bool,
    last_frame_at: Instant,
    alloc_warned: bool,
}

struct PreparedApply {
    idx: usize,
    path: PathBuf,
    pixels: Rc<Vec<u32>>,
    allow_transition: bool,
}

struct MonitorState {
    global_name: u32,
    output: wl_output::WlOutput,
    connector: String,
    mode_width: u32,
    mode_height: u32,
    scale: i32,
    pending_scale: i32,
    logical_width: u32,
    logical_height: u32,
    configured: bool,
    surface: Option<wl_surface::WlSurface>,
    layer_surface: Option<zwlr_layer_surface_v1::ZwlrLayerSurfaceV1>,
    current_path: Option<PathBuf>,
    active_slot: Option<ShmSlot>,
    scratch_slots: Vec<ShmSlot>,
    retiring_slots: Vec<ShmSlot>,
    transition: Option<Crossfade>,
    selector: OrderSelector,
    next_slide_at: Option<Instant>,
    paused_override: Option<bool>,
    manual_pin: bool,
    last_schedule: Option<ScheduleRule>,
}

impl MonitorState {
    fn new(global_name: u32, output: wl_output::WlOutput) -> Self {
        let seed = (u64::from(global_name) << 32) ^ (std::process::id() as u64) ^ 0xA5A5_5A5A;
        Self {
            global_name,
            output,
            connector: String::new(),
            mode_width: 0,
            mode_height: 0,
            scale: 1,
            pending_scale: 1,
            logical_width: 0,
            logical_height: 0,
            configured: false,
            surface: None,
            layer_surface: None,
            current_path: None,
            active_slot: None,
            scratch_slots: Vec::new(),
            retiring_slots: Vec::new(),
            transition: None,
            selector: OrderSelector::new(seed),
            next_slide_at: None,
            paused_override: None,
            manual_pin: false,
            last_schedule: None,
        }
    }

    fn buffer_size(&self) -> (u32, u32) {
        let scale = self.scale.max(1) as u32;
        (
            self.logical_width.saturating_mul(scale),
            self.logical_height.saturating_mul(scale),
        )
    }

    fn logical_size(&self) -> (u32, u32) {
        (self.logical_width, self.logical_height)
    }

    fn physical_size(&self) -> (u32, u32) {
        if self.mode_width > 0 && self.mode_height > 0 {
            (self.mode_width, self.mode_height)
        } else {
            self.buffer_size()
        }
    }

    fn is_paused(&self, global_paused: bool) -> bool {
        self.paused_override.unwrap_or(global_paused)
    }

    fn matches_target(&self, target: &str) -> bool {
        if target == "all" {
            return true;
        }
        if !self.connector.is_empty() && self.connector == target {
            return true;
        }
        let logical = format!("{}x{}", self.logical_width, self.logical_height);
        let physical = format!("{}x{}", self.physical_size().0, self.physical_size().1);
        target == logical || target == physical
    }

    /// Abort any active crossfade and retire/drop scratch buffers so mismatched dimensions or
    /// scales can never be committed after a resize/scale change.
    fn cancel_transition(&mut self) {
        if let Some(tr) = self.transition.take()
            && tr.from_slot.busy
        {
            self.retiring_slots.push(tr.from_slot);
        }
        for s in self.scratch_slots.drain(..) {
            if s.busy {
                self.retiring_slots.push(s);
            }
        }
    }

    fn destroy_surfaces(&mut self) {
        self.transition = None;
        self.active_slot = None;
        self.scratch_slots.clear();
        self.retiring_slots.clear();
        if let Some(ls) = self.layer_surface.take() {
            ls.destroy();
        }
        if let Some(s) = self.surface.take() {
            s.destroy();
        }
        self.configured = false;
    }

    fn release_buffer(&mut self, buffer_id: u64) {
        if let Some(slot) = &mut self.active_slot
            && slot.id == buffer_id
        {
            slot.busy = false;
        }
        for slot in &mut self.scratch_slots {
            if slot.id == buffer_id {
                slot.busy = false;
            }
        }
        if let Some(tr) = &mut self.transition
            && tr.from_slot.id == buffer_id
        {
            tr.from_slot.busy = false;
        }
        self.retiring_slots.retain(|s| s.id != buffer_id);
        if self.transition.is_none() {
            self.scratch_slots.retain(|s| s.busy);
        }
    }
}

impl Drop for MonitorState {
    fn drop(&mut self) {
        self.destroy_surfaces();
        self.output.release();
    }
}

struct DaemonState {
    config_path: PathBuf,
    config: ShutterConfig,
    /// Last `paused` flag loaded from `config.json` (matches Plasma `main.qml:614-619`).
    last_config_paused: bool,
    compositor: Option<wl_compositor::WlCompositor>,
    shm: Option<wl_shm::WlShm>,
    layer_shell: Option<zwlr_layer_shell_v1::ZwlrLayerShellV1>,
    monitors: Vec<MonitorState>,
    next_buffer_id: u64,
    warned_transitions: HashSet<String>,
    warned_empty_folders: HashSet<PathBuf>,
    pending_config_reload: Option<Instant>,
    dirty_outputs: bool,
    should_quit: bool,
}

impl DaemonState {
    fn new(config_path: PathBuf, config: ShutterConfig) -> Self {
        let last_config_paused = config.paused;
        Self {
            config_path,
            config,
            last_config_paused,
            compositor: None,
            shm: None,
            layer_shell: None,
            monitors: Vec::new(),
            next_buffer_id: 1,
            warned_transitions: HashSet::new(),
            warned_empty_folders: HashSet::new(),
            pending_config_reload: None,
            dirty_outputs: false,
            should_quit: false,
        }
    }

    fn alloc_buffer_id(&mut self) -> u64 {
        let id = self.next_buffer_id;
        self.next_buffer_id = self.next_buffer_id.wrapping_add(1).max(1);
        id
    }

    fn ensure_layer_surfaces(&mut self, qh: &QueueHandle<Self>) {
        let (Some(compositor), Some(layer_shell)) = (&self.compositor, &self.layer_shell) else {
            return;
        };
        for mon in &mut self.monitors {
            if mon.layer_surface.is_some() {
                continue;
            }
            let surface = compositor.create_surface(qh, ());
            let layer_surface = layer_shell.get_layer_surface(
                &surface,
                Some(&mon.output),
                zwlr_layer_shell_v1::Layer::Background,
                "shutter".to_string(),
                qh,
                mon.global_name,
            );
            layer_surface.set_anchor(
                zwlr_layer_surface_v1::Anchor::Top
                    | zwlr_layer_surface_v1::Anchor::Bottom
                    | zwlr_layer_surface_v1::Anchor::Left
                    | zwlr_layer_surface_v1::Anchor::Right,
            );
            layer_surface.set_size(0, 0);
            layer_surface.set_exclusive_zone(-1);
            // Zero keyboard focus preserves Shikiri's `is_desktop()` right-click root menu.
            layer_surface
                .set_keyboard_interactivity(zwlr_layer_surface_v1::KeyboardInteractivity::None);
            surface.commit();

            mon.surface = Some(surface);
            mon.layer_surface = Some(layer_surface);
        }
    }

    fn policy_for(&self, mon: &MonitorState, now_mins: u16) -> EffectivePolicy {
        config::resolve_monitor_policy(
            &self.config,
            &mon.connector,
            mon.logical_size(),
            mon.physical_size(),
            now_mins,
        )
    }

    fn rearm_timer(&mut self, idx: usize, now: Instant, now_mins: u16) {
        let mins = self
            .policy_for(&self.monitors[idx], now_mins)
            .interval_minutes;
        self.monitors[idx].next_slide_at = Some(now + Duration::from_secs(u64::from(mins) * 60));
    }

    fn apply_prepared_batch(&mut self, batch: Vec<PreparedApply>, qh: &QueueHandle<Self>) {
        let Some(shm) = self.shm.clone() else {
            return;
        };
        let now = Instant::now();
        let now_mins = LocalClock::now().minutes_since_midnight;

        for item in batch {
            let (buf_w, buf_h) = self.monitors[item.idx].buffer_size();
            let transition_cfg = self
                .policy_for(&self.monitors[item.idx], now_mins)
                .transition;
            let same_size_active = self.monitors[item.idx]
                .active_slot
                .as_ref()
                .is_some_and(|s| s.width == buf_w && s.height == buf_h);

            let (kind, duration_ms, easing) = if item.allow_transition && same_size_active {
                transition_cfg.resolve(&mut self.warned_transitions)
            } else {
                (TransitionKind::Cut, 0, Easing::Linear)
            };

            let res = if kind == TransitionKind::Crossfade && duration_ms > 0 && same_size_active {
                if let Some(old_active) = self.monitors[item.idx].active_slot.take() {
                    self.start_crossfade(
                        item.idx,
                        old_active,
                        item.path,
                        item.pixels,
                        duration_ms,
                        easing,
                        now,
                        &shm,
                        qh,
                    )
                } else {
                    self.commit_static_frame(item.idx, item.path, &item.pixels, &shm, qh)
                }
            } else {
                self.commit_static_frame(item.idx, item.path, &item.pixels, &shm, qh)
            };
            if let Err(e) = res {
                eprintln!("shutterd: failed to present wallpaper: {e}");
            }
        }
    }

    fn commit_static_frame(
        &mut self,
        idx: usize,
        path: PathBuf,
        pixels: &[u32],
        shm: &wl_shm::WlShm,
        qh: &QueueHandle<Self>,
    ) -> Result<(), String> {
        let (buf_w, buf_h) = self.monitors[idx].buffer_size();
        let buf_id = self.alloc_buffer_id();
        let mut slot = ShmSlot::create(shm, qh, buf_id, buf_w, buf_h)?;
        slot.pixels_mut().copy_from_slice(pixels);

        let mon = &mut self.monitors[idx];
        mon.cancel_transition();
        if let Some(old) = mon.active_slot.take()
            && old.busy
        {
            mon.retiring_slots.push(old);
        }

        if let Some(surface) = &mon.surface {
            surface.set_buffer_scale(mon.scale.max(1));
            surface.attach(Some(&slot.buffer), 0, 0);
            surface.damage_buffer(0, 0, buf_w as i32, buf_h as i32);
            surface.commit();
            slot.busy = true;
        }
        mon.active_slot = Some(slot);
        mon.current_path = Some(path);
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn start_crossfade(
        &mut self,
        idx: usize,
        old_active: ShmSlot,
        path: PathBuf,
        to_pixels: Rc<Vec<u32>>,
        duration_ms: u32,
        easing: Easing,
        started_at: Instant,
        shm: &wl_shm::WlShm,
        qh: &QueueHandle<Self>,
    ) -> Result<(), String> {
        let (buf_w, buf_h) = self.monitors[idx].buffer_size();

        // Keep only matching-size scratch slots; retire any busy mismatched ones.
        {
            let mon = &mut self.monitors[idx];
            let mut kept = Vec::new();
            for s in mon.scratch_slots.drain(..) {
                if s.width == buf_w && s.height == buf_h {
                    kept.push(s);
                } else if s.busy {
                    mon.retiring_slots.push(s);
                }
            }
            mon.scratch_slots = kept;
        }

        while self.monitors[idx].scratch_slots.len() < 2 {
            let id = self.alloc_buffer_id();
            let slot = ShmSlot::create(shm, qh, id, buf_w, buf_h)?;
            self.monitors[idx].scratch_slots.push(slot);
        }

        let mon = &mut self.monitors[idx];
        mon.current_path = Some(path);
        mon.transition = Some(Crossfade {
            from_slot: old_active,
            to_pixels,
            started_at,
            duration_ms,
            easing,
            frame_pending: false,
            last_frame_at: started_at,
            alloc_warned: false,
        });

        self.step_crossfade(idx, qh);
        Ok(())
    }

    fn step_crossfade(&mut self, idx: usize, qh: &QueueHandle<Self>) {
        let now = Instant::now();
        let Some(shm) = self.shm.clone() else {
            return;
        };

        let (done, alpha_u32, buf_w, buf_h, size_ok) = {
            let mon = &self.monitors[idx];
            let Some(tr) = &mon.transition else {
                return;
            };
            let (bw, bh) = mon.buffer_size();
            let expected_len = (bw as usize).saturating_mul(bh as usize);
            let ok = tr.from_slot.width == bw
                && tr.from_slot.height == bh
                && tr.to_pixels.len() == expected_len;
            let elapsed_ms = now.saturating_duration_since(tr.started_at).as_secs_f64() * 1000.0;
            let raw_t = if tr.duration_ms == 0 {
                1.0
            } else {
                (elapsed_ms / f64::from(tr.duration_ms)).clamp(0.0, 1.0)
            };
            let eased = tr.easing.apply(raw_t);
            let alpha = (eased * 256.0).round().clamp(0.0, 256.0) as u32;
            (raw_t >= 1.0 || alpha >= 256, alpha, bw, bh, ok)
        };

        if !size_ok {
            // Output scale/size changed mid-transition; abort before committing mismatched geometry.
            self.monitors[idx].cancel_transition();
            return;
        }

        let free_pos = self.monitors[idx]
            .scratch_slots
            .iter()
            .position(|s| !s.busy && s.width == buf_w && s.height == buf_h);
        let slot_idx = match free_pos {
            Some(pos) => pos,
            None => {
                if self.monitors[idx].scratch_slots.len() >= 3 {
                    // Compositor hasn't released any buffer (e.g. SIGSTOP); back off to avoid 100% CPU spin.
                    if let Some(tr) = &mut self.monitors[idx].transition {
                        tr.frame_pending = true;
                        tr.last_frame_at = now;
                    }
                    return;
                }
                let id = self.alloc_buffer_id();
                match ShmSlot::create(&shm, qh, id, buf_w, buf_h) {
                    Ok(s) => {
                        self.monitors[idx].scratch_slots.push(s);
                        self.monitors[idx].scratch_slots.len() - 1
                    }
                    Err(e) => {
                        if let Some(tr) = &mut self.monitors[idx].transition {
                            if !tr.alloc_warned {
                                tr.alloc_warned = true;
                                eprintln!("shutterd: failed to allocate transition slot: {e}");
                            }
                            tr.frame_pending = true;
                            tr.last_frame_at = now;
                        }
                        return;
                    }
                }
            }
        };

        if done {
            let mut final_slot = self.monitors[idx].scratch_slots.swap_remove(slot_idx);
            let mon = &mut self.monitors[idx];
            if let Some(tr) = mon.transition.take() {
                final_slot.pixels_mut().copy_from_slice(&tr.to_pixels);
                if tr.from_slot.busy {
                    mon.retiring_slots.push(tr.from_slot);
                }
            }
            if let Some(surface) = &mon.surface {
                surface.set_buffer_scale(mon.scale.max(1));
                surface.attach(Some(&final_slot.buffer), 0, 0);
                surface.damage_buffer(0, 0, buf_w as i32, buf_h as i32);
                surface.commit();
                final_slot.busy = true;
            }
            mon.active_slot = Some(final_slot);
            for s in mon.scratch_slots.drain(..) {
                if s.busy {
                    mon.retiring_slots.push(s);
                }
            }
            return;
        }

        let mon = &mut self.monitors[idx];
        let Some(tr) = &mut mon.transition else {
            return;
        };
        let dst_slot = &mut mon.scratch_slots[slot_idx];
        blend_xrgb8888(
            tr.from_slot.pixels(),
            &tr.to_pixels,
            alpha_u32,
            dst_slot.pixels_mut(),
        );
        if let Some(surface) = &mon.surface {
            surface.set_buffer_scale(mon.scale.max(1));
            surface.attach(Some(&dst_slot.buffer), 0, 0);
            surface.damage_buffer(0, 0, buf_w as i32, buf_h as i32);
            let _cb = surface.frame(qh, mon.global_name);
            surface.commit();
            dst_slot.busy = true;
            tr.frame_pending = true;
            tr.last_frame_at = now;
        }
    }

    /// Two-phase batch advance: decode & scale for every target monitor first (deduplicating
    /// identical `(path, size, fill_mode)` pairs), then start all transitions together.
    fn advance_monitors(
        &mut self,
        indices: &[usize],
        allow_transition: bool,
        qh: &QueueHandle<Self>,
    ) {
        if indices.is_empty() {
            return;
        }
        let now = Instant::now();
        let now_mins = LocalClock::now().minutes_since_midnight;
        let active_sched =
            config::resolve_active_schedule(&self.config.schedules, now_mins).cloned();
        let mut cache = DecodeCache::new();
        let mut prepared = Vec::with_capacity(indices.len());

        for &idx in indices {
            if !self.monitors[idx].configured {
                continue;
            }
            self.monitors[idx].last_schedule = active_sched.clone();
            let policy = self.policy_for(&self.monitors[idx], now_mins);
            let (buf_w, buf_h) = self.monitors[idx].buffer_size();
            let candidates = config::candidates_for_policy(&policy);

            if candidates.is_empty() {
                if self.warned_empty_folders.insert(policy.folder_path.clone()) {
                    eprintln!(
                        "shutterd: no supported images found in {}",
                        policy.folder_path.display()
                    );
                }
                if let Some(fb) = policy.fallback_image
                    && self.monitors[idx].current_path.as_deref() != Some(fb.as_path())
                {
                    match cache.get_or_render(&fb, buf_w, buf_h, policy.fill_mode) {
                        Ok(pixels) => prepared.push(PreparedApply {
                            idx,
                            path: fb,
                            pixels,
                            allow_transition,
                        }),
                        Err(e) => eprintln!("shutterd: fallback image failed: {e}"),
                    }
                }
                self.rearm_timer(idx, now, now_mins);
                continue;
            }

            let order = {
                let mon = &mut self.monitors[idx];
                let last = mon.current_path.clone();
                mon.selector
                    .next_attempt_order(&candidates, policy.random_order, last.as_deref())
            };

            let mut applied = false;
            for cand_idx in order {
                let path = candidates[cand_idx].clone();
                match cache.get_or_render(&path, buf_w, buf_h, policy.fill_mode) {
                    Ok(pixels) => {
                        self.monitors[idx]
                            .selector
                            .record_chosen(cand_idx, candidates.len());
                        prepared.push(PreparedApply {
                            idx,
                            path,
                            pixels,
                            allow_transition,
                        });
                        applied = true;
                        break;
                    }
                    Err(err) => {
                        eprintln!(
                            "shutterd: skipping unreadable image {}: {err}",
                            path.display()
                        );
                    }
                }
            }

            if !applied && let Some(fb) = policy.fallback_image {
                match cache.get_or_render(&fb, buf_w, buf_h, policy.fill_mode) {
                    Ok(pixels) => prepared.push(PreparedApply {
                        idx,
                        path: fb,
                        pixels,
                        allow_transition,
                    }),
                    Err(e) => eprintln!("shutterd: all candidates and fallback failed: {e}"),
                }
            }

            self.monitors[idx].manual_pin = false;
            self.rearm_timer(idx, now, now_mins);
        }

        // Drop full-resolution decoded sources before allocating SHM slots for Phase 2 crossfade.
        drop(cache);
        self.apply_prepared_batch(prepared, qh);
    }

    /// Two-phase batch `set`: decodes once across all monitors (even of different sizes), shares
    /// scaled pixels for identical sizes, and starts all transitions together.
    fn set_monitors(
        &mut self,
        indices: &[usize],
        path: &Path,
        qh: &QueueHandle<Self>,
    ) -> Result<usize, String> {
        let now = Instant::now();
        let now_mins = LocalClock::now().minutes_since_midnight;
        let mut cache = DecodeCache::new();
        let mut prepared = Vec::with_capacity(indices.len());
        let mut last_err = None;

        for &idx in indices {
            let (buf_w, buf_h) = self.monitors[idx].buffer_size();
            let fill_mode = self.policy_for(&self.monitors[idx], now_mins).fill_mode;
            match cache.get_or_render(path, buf_w, buf_h, fill_mode) {
                Ok(pixels) => {
                    self.monitors[idx].manual_pin = true;
                    self.rearm_timer(idx, now, now_mins);
                    prepared.push(PreparedApply {
                        idx,
                        path: path.to_path_buf(),
                        pixels,
                        allow_transition: true,
                    });
                }
                Err(e) => last_err = Some(e),
            }
        }

        let matched = prepared.len();
        drop(cache);
        self.apply_prepared_batch(prepared, qh);
        if matched == 0 {
            Err(last_err.unwrap_or_else(|| "no matching monitor".to_string()))
        } else {
            Ok(matched)
        }
    }

    fn rerender_current_monitor(&mut self, idx: usize, qh: &QueueHandle<Self>) {
        // Always cancel any active crossfade first so mismatched old slots cannot be committed
        // with the updated scale or logical size (Finding 4).
        self.monitors[idx].cancel_transition();

        if let Some(cur) = self.monitors[idx].current_path.clone() {
            let now_mins = LocalClock::now().minutes_since_midnight;
            let (buf_w, buf_h) = self.monitors[idx].buffer_size();
            let fill_mode = self.policy_for(&self.monitors[idx], now_mins).fill_mode;
            let mut cache = DecodeCache::new();
            match cache.get_or_render(&cur, buf_w, buf_h, fill_mode) {
                Ok(pixels) => {
                    self.apply_prepared_batch(
                        vec![PreparedApply {
                            idx,
                            path: cur,
                            pixels,
                            allow_transition: false,
                        }],
                        qh,
                    );
                }
                Err(e) => {
                    eprintln!("shutterd: failed to re-render current image on resize/scale: {e}");
                    self.advance_monitors(&[idx], false, qh);
                }
            }
        } else {
            self.advance_monitors(&[idx], false, qh);
        }
    }

    /// Reload `config.json`. Monitors in `skip_advance` are updated in-place without advancing
    /// so an immediately following `next` command coalesces into a single transition (Finding B).
    fn reload_config(
        &mut self,
        force_advance: bool,
        skip_advance: &[usize],
        qh: &QueueHandle<Self>,
    ) -> Result<(), String> {
        let mut new_cfg = config::load_config(&self.config_path)?;
        let now = Instant::now();
        let now_mins = LocalClock::now().minutes_since_midnight;

        let old_snapshots: Vec<MonitorSourceSnapshot> = self
            .monitors
            .iter()
            .map(|m| MonitorSourceSnapshot::from_policy(&self.policy_for(m, now_mins)))
            .collect();

        // Preserve runtime / per-monitor pause state unless `paused` in config.json actually changed
        // (matches Plasma `main.qml:614-619`, Finding 5).
        let config_paused_changed = new_cfg.paused != self.last_config_paused;
        self.last_config_paused = new_cfg.paused;
        if !config_paused_changed {
            new_cfg.paused = self.config.paused;
        }

        let old_sched = config::resolve_active_schedule(&self.config.schedules, now_mins).cloned();
        self.config = new_cfg;
        self.warned_empty_folders.clear();

        let active_sched =
            config::resolve_active_schedule(&self.config.schedules, now_mins).cloned();

        let mut to_advance = Vec::new();
        let mut to_rerender = Vec::new();
        for (i, old_snap) in old_snapshots.iter().enumerate() {
            if config_paused_changed {
                self.monitors[i].paused_override = None;
            }
            if !self.monitors[i].configured {
                continue;
            }
            self.rearm_timer(i, now, now_mins);
            let new_policy = self.policy_for(&self.monitors[i], now_mins);
            let new_snap = MonitorSourceSnapshot::from_policy(&new_policy);
            let current_still_matches = self.monitors[i].current_path.as_ref().is_some_and(|cur| {
                if old_snap.playlist == new_snap.playlist {
                    true
                } else {
                    config::candidates_for_policy(&new_policy).contains(cur)
                }
            });
            let action = decide_reload_action(
                force_advance,
                self.monitors[i].current_path.is_some(),
                current_still_matches,
                old_snap,
                &new_snap,
            );
            update_schedule_on_reload(
                action,
                &mut self.monitors[i].last_schedule,
                old_sched.as_ref(),
                active_sched.clone(),
            );
            if skip_advance.contains(&i) {
                continue;
            }
            match action {
                ReloadAction::Advance => to_advance.push(i),
                ReloadAction::Rerender => to_rerender.push(i),
                ReloadAction::Keep => {}
            }
        }

        self.advance_monitors(&to_advance, true, qh);
        for idx in to_rerender {
            self.rerender_current_monitor(idx, qh);
        }
        Ok(())
    }

    fn set_paused(&mut self, monitor: &str, paused: bool) -> String {
        let now = Instant::now();
        let now_mins = LocalClock::now().minutes_since_midnight;
        if monitor == "all" {
            self.config.paused = paused;
            for i in 0..self.monitors.len() {
                self.monitors[i].paused_override = None;
                if !paused {
                    self.rearm_timer(i, now, now_mins);
                }
            }
            return "OK".to_string();
        }
        let mut matched = 0usize;
        for i in 0..self.monitors.len() {
            if self.monitors[i].matches_target(monitor) {
                self.monitors[i].paused_override = Some(paused);
                if !paused {
                    self.rearm_timer(i, now, now_mins);
                }
                matched += 1;
            }
        }
        if matched == 0 {
            format!("ERR no matching monitor '{monitor}'")
        } else {
            "OK".to_string()
        }
    }

    fn check_timers_and_schedules(&mut self, qh: &QueueHandle<Self>) {
        let now = Instant::now();

        if let Some(due) = self.pending_config_reload
            && now >= due
        {
            self.pending_config_reload = None;
            if let Err(e) = self.reload_config(false, &[], qh) {
                eprintln!("shutterd: live config reload failed: {e}");
            }
        }

        let clock = LocalClock::now();
        let active_sched =
            config::resolve_active_schedule(&self.config.schedules, clock.minutes_since_midnight)
                .cloned();
        let mut due_indices = Vec::new();

        for i in 0..self.monitors.len() {
            if !self.monitors[i].configured {
                continue;
            }
            if let Some(tr) = &self.monitors[i].transition {
                if !tr.frame_pending
                    || now.saturating_duration_since(tr.last_frame_at) >= FRAME_FALLBACK_TIMEOUT
                {
                    self.step_crossfade(i, qh);
                }
                continue;
            }
            if self.monitors[i].is_paused(self.config.paused) {
                continue;
            }

            let manual_pin = self.monitors[i].manual_pin;
            if schedule_should_advance(
                &mut self.monitors[i].last_schedule,
                active_sched.clone(),
                manual_pin,
            ) {
                due_indices.push(i);
                continue;
            }

            if let Some(due) = self.monitors[i].next_slide_at
                && now >= due
            {
                due_indices.push(i);
            }
        }

        self.advance_monitors(&due_indices, true, qh);
    }

    fn handle_command(&mut self, cmd: Command, qh: &QueueHandle<Self>) -> String {
        match cmd {
            Command::Next { monitor } => {
                let targets: Vec<usize> = self
                    .monitors
                    .iter()
                    .enumerate()
                    .filter(|(_, m)| m.configured && m.matches_target(&monitor))
                    .map(|(i, _)| i)
                    .collect();
                if targets.is_empty() && monitor != "all" {
                    return format!("ERR no matching monitor '{monitor}'");
                }
                // Coalesce any pending config.json save so GUI save+next advances once (Finding B).
                if self.pending_config_reload.take().is_some()
                    && let Err(e) = self.reload_config(false, &targets, qh)
                {
                    eprintln!("shutterd: live config reload failed: {e}");
                }
                self.advance_monitors(&targets, true, qh);
                "OK".to_string()
            }
            Command::Pause { .. } | Command::Resume { .. }
                if self.pending_config_reload.take().is_some() =>
            {
                if let Err(e) = self.reload_config(false, &[], qh) {
                    eprintln!("shutterd: live config reload failed: {e}");
                }
                self.handle_command(cmd, qh)
            }
            Command::Pause { monitor } => self.set_paused(&monitor, true),
            Command::Resume { monitor } => self.set_paused(&monitor, false),
            Command::Reload => {
                self.pending_config_reload = None;
                match self.reload_config(true, &[], qh) {
                    Ok(()) => "OK".to_string(),
                    Err(e) => format!("ERR {e}"),
                }
            }
            Command::Set { monitor, path } => {
                if !path.is_file() {
                    return format!("ERR file not found: {}", path.display());
                }
                let targets: Vec<usize> = self
                    .monitors
                    .iter()
                    .enumerate()
                    .filter(|(_, m)| m.configured && m.matches_target(&monitor))
                    .map(|(i, _)| i)
                    .collect();
                if targets.is_empty() {
                    return format!("ERR no matching monitor '{monitor}'");
                }
                if self.pending_config_reload.take().is_some()
                    && let Err(e) = self.reload_config(false, &targets, qh)
                {
                    eprintln!("shutterd: live config reload failed: {e}");
                }
                match self.set_monitors(&targets, &path, qh) {
                    Ok(_) => "OK".to_string(),
                    Err(e) => format!("ERR {e}"),
                }
            }
            Command::Status => {
                let monitors: Vec<serde_json::Value> = self
                    .monitors
                    .iter()
                    .map(|m| {
                        let (bw, bh) = m.buffer_size();
                        serde_json::json!({
                            "connector": m.connector,
                            "logical": format!("{}x{}", m.logical_width, m.logical_height),
                            "physical": format!("{}x{}", bw, bh),
                            "scale": m.scale,
                            "configured": m.configured,
                            "paused": m.is_paused(self.config.paused),
                            "transitioning": m.transition.is_some(),
                            "current": m.current_path.as_ref().map(|p| p.to_string_lossy().into_owned()),
                        })
                    })
                    .collect();
                let payload = serde_json::json!({
                    "paused": self.config.paused,
                    "fill_mode": self.config.fill_mode.as_str(),
                    "config_path": self.config_path.to_string_lossy(),
                    "monitors": monitors,
                });
                format!("OK {payload}")
            }
        }
    }

    /// Compute exact `poll()` timeout in milliseconds (`-1` = sleep indefinitely until an OS event).
    /// Caps sleep to 60 s ONLY when enabled schedules exist, so suspend/resume cannot miss rules.
    fn poll_timeout_ms(&self, ipc_deadline: Option<Instant>) -> libc::c_int {
        let now = Instant::now();
        let mut earliest: Option<Instant> = match (ipc_deadline, self.pending_config_reload) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (a, b) => a.or(b),
        };

        let mut any_unpaused_configured = false;
        for mon in &self.monitors {
            if let Some(tr) = &mon.transition {
                let d = if !tr.frame_pending {
                    now
                } else {
                    tr.last_frame_at + FRAME_FALLBACK_TIMEOUT
                };
                earliest = Some(earliest.map_or(d, |cur| cur.min(d)));
                continue;
            }
            if !mon.configured {
                continue;
            }
            if !mon.is_paused(self.config.paused) {
                any_unpaused_configured = true;
                if let Some(due) = mon.next_slide_at {
                    earliest = Some(earliest.map_or(due, |cur| cur.min(due)));
                }
            }
        }

        if any_unpaused_configured
            && let Some(secs) = schedule_sleep_secs(&self.config.schedules, LocalClock::now())
        {
            let d = now + Duration::from_secs(secs);
            earliest = Some(earliest.map_or(d, |cur| cur.min(d)));
        }

        match earliest {
            None => -1,
            Some(deadline) => {
                let rem = deadline.saturating_duration_since(now).as_millis();
                rem.min(libc::c_int::MAX as u128) as libc::c_int
            }
        }
    }
}

delegate_noop!(DaemonState: ignore wl_compositor::WlCompositor);
delegate_noop!(DaemonState: ignore wl_shm::WlShm);
delegate_noop!(DaemonState: ignore wl_shm_pool::WlShmPool);
delegate_noop!(DaemonState: ignore wl_surface::WlSurface);
delegate_noop!(DaemonState: ignore zwlr_layer_shell_v1::ZwlrLayerShellV1);

impl Dispatch<wl_registry::WlRegistry, ()> for DaemonState {
    fn event(
        state: &mut Self,
        registry: &wl_registry::WlRegistry,
        event: wl_registry::Event,
        _: &(),
        _: &Connection,
        qh: &QueueHandle<Self>,
    ) {
        match event {
            wl_registry::Event::Global {
                name,
                interface,
                version,
            } => match interface.as_str() {
                "wl_compositor" => {
                    state.compositor = Some(registry.bind::<wl_compositor::WlCompositor, _, _>(
                        name,
                        version.min(4),
                        qh,
                        (),
                    ));
                    state.dirty_outputs = true;
                }
                "wl_shm" => {
                    state.shm = Some(registry.bind::<wl_shm::WlShm, _, _>(name, 1, qh, ()));
                }
                "zwlr_layer_shell_v1" => {
                    state.layer_shell = Some(
                        registry.bind::<zwlr_layer_shell_v1::ZwlrLayerShellV1, _, _>(
                            name,
                            version.min(4),
                            qh,
                            (),
                        ),
                    );
                    state.dirty_outputs = true;
                }
                "wl_output" => {
                    let output =
                        registry.bind::<wl_output::WlOutput, _, _>(name, version.min(4), qh, name);
                    state.monitors.push(MonitorState::new(name, output));
                    state.dirty_outputs = true;
                }
                _ => {}
            },
            wl_registry::Event::GlobalRemove { name } => {
                state.monitors.retain(|m| m.global_name != name);
            }
            _ => {}
        }
    }
}

impl Dispatch<wl_buffer::WlBuffer, u64> for DaemonState {
    fn event(
        state: &mut Self,
        _: &wl_buffer::WlBuffer,
        event: wl_buffer::Event,
        buffer_id: &u64,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let wl_buffer::Event::Release = event {
            for mon in &mut state.monitors {
                mon.release_buffer(*buffer_id);
            }
        }
    }
}

impl Dispatch<wl_callback::WlCallback, u32> for DaemonState {
    fn event(
        state: &mut Self,
        _: &wl_callback::WlCallback,
        event: wl_callback::Event,
        global_name: &u32,
        _: &Connection,
        qh: &QueueHandle<Self>,
    ) {
        if let wl_callback::Event::Done { .. } = event
            && let Some(idx) = state
                .monitors
                .iter()
                .position(|m| m.global_name == *global_name)
        {
            if let Some(tr) = &mut state.monitors[idx].transition {
                tr.frame_pending = false;
            }
            state.step_crossfade(idx, qh);
        }
    }
}

impl Dispatch<wl_output::WlOutput, u32> for DaemonState {
    fn event(
        state: &mut Self,
        _: &wl_output::WlOutput,
        event: wl_output::Event,
        global_name: &u32,
        _: &Connection,
        qh: &QueueHandle<Self>,
    ) {
        let Some(idx) = state
            .monitors
            .iter()
            .position(|m| m.global_name == *global_name)
        else {
            return;
        };
        match event {
            wl_output::Event::Name { name } => {
                state.monitors[idx].connector = name;
            }
            wl_output::Event::Mode {
                flags,
                width,
                height,
                ..
            } => {
                if let WEnum::Value(f) = flags
                    && f.contains(wl_output::Mode::Current)
                    && width > 0
                    && height > 0
                {
                    state.monitors[idx].mode_width = width as u32;
                    state.monitors[idx].mode_height = height as u32;
                }
            }
            wl_output::Event::Scale { factor } => {
                state.monitors[idx].pending_scale = factor.max(1);
            }
            wl_output::Event::Done => {
                let new_scale = state.monitors[idx].pending_scale.max(1);
                let scale_changed = state.monitors[idx].scale != new_scale;
                state.monitors[idx].scale = new_scale;
                if scale_changed && state.monitors[idx].configured {
                    state.rerender_current_monitor(idx, qh);
                }
            }
            _ => {}
        }
    }
}

impl Dispatch<zwlr_layer_surface_v1::ZwlrLayerSurfaceV1, u32> for DaemonState {
    fn event(
        state: &mut Self,
        layer_surface: &zwlr_layer_surface_v1::ZwlrLayerSurfaceV1,
        event: zwlr_layer_surface_v1::Event,
        global_name: &u32,
        _: &Connection,
        qh: &QueueHandle<Self>,
    ) {
        let Some(idx) = state
            .monitors
            .iter()
            .position(|m| m.global_name == *global_name)
        else {
            return;
        };
        match event {
            zwlr_layer_surface_v1::Event::Configure {
                serial,
                width,
                height,
            } => {
                layer_surface.ack_configure(serial);
                if width == 0 || height == 0 {
                    return;
                }
                let prev_configured = state.monitors[idx].configured;
                let size_changed = state.monitors[idx].logical_width != width
                    || state.monitors[idx].logical_height != height;
                state.monitors[idx].logical_width = width;
                state.monitors[idx].logical_height = height;
                state.monitors[idx].configured = true;

                if !prev_configured {
                    let clock = LocalClock::now();
                    state.monitors[idx].last_schedule = config::resolve_active_schedule(
                        &state.config.schedules,
                        clock.minutes_since_midnight,
                    )
                    .cloned();
                    state.advance_monitors(&[idx], false, qh);
                } else if size_changed {
                    state.rerender_current_monitor(idx, qh);
                }
            }
            zwlr_layer_surface_v1::Event::Closed => {
                state.monitors[idx].destroy_surfaces();
            }
            _ => {}
        }
    }
}

/// Set up Linux `inotify` watching `config_path`'s parent directory for atomic renames or writes.
fn create_config_inotify(config_path: &Path) -> Option<OwnedFd> {
    let dir = config_path.parent()?;
    let _ = std::fs::create_dir_all(dir);
    let c_dir = CString::new(dir.as_os_str().as_encoded_bytes()).ok()?;

    // SAFETY: `inotify_init1` returns a fresh fd or -1.
    let raw_fd = unsafe { libc::inotify_init1(libc::IN_NONBLOCK | libc::IN_CLOEXEC) };
    if raw_fd < 0 {
        return None;
    }
    // SAFETY: `raw_fd` is newly created and owned exclusively here.
    let fd = unsafe { OwnedFd::from_raw_fd(raw_fd) };
    // Watch only completed writes and atomic renames so partially written files do not trigger noise.
    let mask = libc::IN_CLOSE_WRITE | libc::IN_MOVED_TO;
    // SAFETY: `raw_fd` and `c_dir` are valid.
    let wd = unsafe { libc::inotify_add_watch(raw_fd, c_dir.as_ptr(), mask) };
    if wd < 0 {
        return None;
    }
    Some(fd)
}

fn drain_inotify(fd: RawFd, target_name: &str) -> bool {
    let mut buf = [0u8; 4096];
    let mut matched = false;
    loop {
        // SAFETY: `fd` is a valid non-blocking inotify fd and `buf` is writable.
        let n = unsafe { libc::read(fd, buf.as_mut_ptr().cast::<libc::c_void>(), buf.len()) };
        if n <= 0 {
            break;
        }
        let n = n as usize;
        let mut offset = 0usize;
        let hdr_size = std::mem::size_of::<libc::inotify_event>();
        while offset + hdr_size <= n {
            // SAFETY: unaligned read of `inotify_event` header within bounds `n`.
            let ev = unsafe {
                std::ptr::read_unaligned(buf.as_ptr().add(offset).cast::<libc::inotify_event>())
            };
            let name_len = ev.len as usize;
            let name_start = offset + hdr_size;
            let name_end = (name_start + name_len).min(n);
            if name_len > 0 && name_end > name_start {
                let raw = &buf[name_start..name_end];
                let nul_pos = raw.iter().position(|&b| b == 0).unwrap_or(raw.len());
                if std::str::from_utf8(&raw[..nul_pos]).ok() == Some(target_name) {
                    matched = true;
                }
            }
            offset = name_start + name_len;
        }
    }
    matched
}

/// Set up `signalfd` for clean `SIGTERM` / `SIGINT` shutdown inside `poll()`.
fn create_signal_fd() -> Option<OwnedFd> {
    // SAFETY: valid sigset initialization and blocking SIGTERM/SIGINT for signalfd consumption.
    unsafe {
        let mut mask: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&mut mask);
        libc::sigaddset(&mut mask, libc::SIGTERM);
        libc::sigaddset(&mut mask, libc::SIGINT);
        if libc::sigprocmask(libc::SIG_BLOCK, &mask, std::ptr::null_mut()) != 0 {
            return None;
        }
        let raw_fd = libc::signalfd(-1, &mask, libc::SFD_NONBLOCK | libc::SFD_CLOEXEC);
        if raw_fd < 0 {
            return None;
        }
        Some(OwnedFd::from_raw_fd(raw_fd))
    }
}

pub fn run_daemon(config_path: PathBuf, socket_path: PathBuf) -> Result<(), String> {
    let initial_cfg = match config::load_config(&config_path) {
        Ok(cfg) => cfg,
        Err(e) => {
            eprintln!("shutterd: {e}; using defaults");
            ShutterConfig::default()
        }
    };

    let conn = Connection::connect_to_env()
        .map_err(|e| format!("failed to connect to Wayland display: {e}"))?;
    let mut event_queue: EventQueue<DaemonState> = conn.new_event_queue();
    let qh = event_queue.handle();

    let mut ipc = IpcServer::bind(socket_path)?;
    let inotify_fd = create_config_inotify(&config_path);
    let signal_fd = create_signal_fd();
    let config_filename = config_path
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| "config.json".to_string());

    let mut state = DaemonState::new(config_path, initial_cfg);
    let _registry = conn.display().get_registry(&qh, ());

    // Initial two roundtrips discover globals + wl_output properties (name, mode, scale).
    event_queue
        .roundtrip(&mut state)
        .map_err(|e| format!("wayland initial roundtrip failed: {e}"))?;
    if state.compositor.is_none() || state.shm.is_none() || state.layer_shell.is_none() {
        return Err(
            "compositor does not advertise required Wayland globals (wl_compositor, wl_shm, zwlr_layer_shell_v1)"
                .to_string(),
        );
    }
    event_queue
        .roundtrip(&mut state)
        .map_err(|e| format!("wayland output discovery failed: {e}"))?;

    state.ensure_layer_surfaces(&qh);
    state.dirty_outputs = false;
    event_queue
        .roundtrip(&mut state)
        .map_err(|e| format!("wayland layer surface configure roundtrip failed: {e}"))?;

    let wl_fd = conn.as_fd().as_raw_fd();
    let ipc_fd = ipc.listener_fd();

    while !state.should_quit {
        if state.dirty_outputs {
            state.ensure_layer_surfaces(&qh);
            state.dirty_outputs = false;
        }
        state.check_timers_and_schedules(&qh);

        let _ = event_queue.dispatch_pending(&mut state);
        if let Err(e) = conn.flush() {
            match e {
                WaylandError::Io(ref io) if io.kind() == std::io::ErrorKind::WouldBlock => {}
                other => return Err(format!("wayland flush failed: {other}")),
            }
        }

        let read_guard = loop {
            match event_queue.prepare_read() {
                Some(guard) => break guard,
                None => {
                    event_queue
                        .dispatch_pending(&mut state)
                        .map_err(|e| format!("wayland dispatch failed: {e}"))?;
                }
            }
        };

        let mut fds = Vec::with_capacity(4 + 16);
        fds.push(libc::pollfd {
            fd: wl_fd,
            events: libc::POLLIN,
            revents: 0,
        });
        fds.push(libc::pollfd {
            fd: ipc_fd,
            events: libc::POLLIN,
            revents: 0,
        });
        let inotify_idx = inotify_fd.as_ref().map(|fd| {
            let idx = fds.len();
            fds.push(libc::pollfd {
                fd: fd.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            });
            idx
        });
        let signal_idx = signal_fd.as_ref().map(|fd| {
            let idx = fds.len();
            fds.push(libc::pollfd {
                fd: fd.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            });
            idx
        });
        for cfd in ipc.client_fds() {
            fds.push(libc::pollfd {
                fd: cfd,
                events: libc::POLLIN,
                revents: 0,
            });
        }

        let timeout_ms = state.poll_timeout_ms(ipc.next_deadline());
        // SAFETY: `fds` is a valid contiguous slice of `pollfd`.
        let poll_rc =
            unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, timeout_ms) };

        if poll_rc > 0 && (fds[0].revents & (libc::POLLIN | libc::POLLHUP | libc::POLLERR)) != 0 {
            match read_guard.read() {
                Ok(_) => {}
                Err(WaylandError::Io(ref io)) if io.kind() == std::io::ErrorKind::WouldBlock => {}
                Err(e) => return Err(format!("wayland connection closed: {e}")),
            }
            event_queue
                .dispatch_pending(&mut state)
                .map_err(|e| format!("wayland dispatch failed: {e}"))?;
        } else {
            drop(read_guard);
        }

        if let Some(sidx) = signal_idx
            && poll_rc > 0
            && (fds[sidx].revents & libc::POLLIN) != 0
        {
            state.should_quit = true;
            break;
        }

        if let Some(iidx) = inotify_idx
            && let Some(ifd) = &inotify_fd
            && poll_rc > 0
            && (fds[iidx].revents & libc::POLLIN) != 0
            && drain_inotify(ifd.as_raw_fd(), &config_filename)
        {
            state.pending_config_reload = Some(Instant::now() + CONFIG_RELOAD_DEBOUNCE);
        }

        if poll_rc > 0 && (fds[1].revents & libc::POLLIN) != 0 {
            ipc.accept_ready();
        }
        ipc.poll_clients(|cmd| {
            // Drain any already-queued inotify write before handling next/reload so save+cmd coalesce.
            if let Some(ifd) = &inotify_fd
                && drain_inotify(ifd.as_raw_fd(), &config_filename)
            {
                state.pending_config_reload = Some(Instant::now() + CONFIG_RELOAD_DEBOUNCE);
            }
            state.handle_command(cmd, &qh)
        });
    }

    Ok(())
}

#[cfg(test)]
#[allow(clippy::expect_used, clippy::unwrap_used)]
mod tests {
    use super::*;

    #[test]
    fn reload_decision_advances_on_force_folder_playlist_or_filter_mismatch() {
        let base = MonitorSourceSnapshot {
            folder: PathBuf::from("/walls/a"),
            playlist: None,
            fill_mode: FillMode::Crop,
        };
        assert_eq!(
            decide_reload_action(false, true, true, &base, &base),
            ReloadAction::Keep
        );
        assert_eq!(
            decide_reload_action(true, true, true, &base, &base),
            ReloadAction::Advance
        );
        assert_eq!(
            decide_reload_action(false, false, true, &base, &base),
            ReloadAction::Advance
        );

        let diff_folder = MonitorSourceSnapshot {
            folder: PathBuf::from("/walls/b"),
            ..base.clone()
        };
        assert_eq!(
            decide_reload_action(false, true, true, &base, &diff_folder),
            ReloadAction::Advance
        );

        let pl_v1 = MonitorSourceSnapshot {
            playlist: Some(Playlist {
                name: "Night".into(),
                folder_path: String::new(),
                media_kind: "images".into(),
                include_pattern: "d".into(),
                files: Vec::new(),
            }),
            ..base.clone()
        };
        assert_eq!(
            decide_reload_action(false, true, true, &base, &pl_v1),
            ReloadAction::Advance
        );

        // Finding C: editing filter of the same active playlist keeps current wallpaper if it still matches,
        // and advances only if the current wallpaper no longer matches the edited filter.
        let pl_v2 = MonitorSourceSnapshot {
            playlist: Some(Playlist {
                name: "Night".into(),
                folder_path: String::new(),
                media_kind: "images".into(),
                include_pattern: "dark".into(),
                files: Vec::new(),
            }),
            ..base.clone()
        };
        assert_eq!(
            decide_reload_action(false, true, true, &pl_v1, &pl_v2),
            ReloadAction::Keep
        );
        assert_eq!(
            decide_reload_action(false, true, false, &pl_v1, &pl_v2),
            ReloadAction::Advance
        );

        let diff_fill = MonitorSourceSnapshot {
            fill_mode: FillMode::Fit,
            ..base.clone()
        };
        assert_eq!(
            decide_reload_action(false, true, true, &base, &diff_fill),
            ReloadAction::Rerender
        );
    }

    #[test]
    fn schedule_sleep_caps_at_60s_only_when_enabled_rules_exist() {
        let clock = LocalClock {
            minutes_since_midnight: 12 * 60,
            second: 0,
        };
        assert_eq!(schedule_sleep_secs(&[], clock), None);

        let disabled = vec![ScheduleRule {
            name: "Off".into(),
            enabled: false,
            start_minutes: 19 * 60,
            end_minutes: 7 * 60,
            playlist_name: String::new(),
            folder_path: String::new(),
        }];
        assert_eq!(schedule_sleep_secs(&disabled, clock), None);

        let enabled_far = vec![ScheduleRule {
            name: "Night".into(),
            enabled: true,
            start_minutes: 19 * 60,
            end_minutes: 7 * 60,
            playlist_name: String::new(),
            folder_path: String::new(),
        }];
        assert_eq!(schedule_sleep_secs(&enabled_far, clock), Some(60));

        let near = LocalClock {
            minutes_since_midnight: 18 * 60 + 59,
            second: 35,
        };
        assert_eq!(schedule_sleep_secs(&enabled_far, near), Some(25));
    }

    #[test]
    fn decode_cache_reuses_scaled_buffer_and_retains_only_last_source() {
        let dir = std::env::temp_dir().join(format!("shutterd-cache-test-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let p1 = dir.join("c1.png");
        let p2 = dir.join("c2.png");
        let img: image::ImageBuffer<image::Rgb<u8>, Vec<u8>> =
            image::ImageBuffer::from_pixel(16, 16, image::Rgb([10, 20, 30]));
        img.save(&p1).expect("save png 1");
        img.save(&p2).expect("save png 2");

        let mut cache = DecodeCache::new();
        let a = cache
            .get_or_render(&p1, 32, 32, FillMode::Crop)
            .expect("first");
        let b = cache
            .get_or_render(&p1, 32, 32, FillMode::Crop)
            .expect("cached");
        let c = cache
            .get_or_render(&p1, 64, 32, FillMode::Crop)
            .expect("diff size");
        assert!(Rc::ptr_eq(&a, &b));
        assert!(!Rc::ptr_eq(&a, &c));
        assert_eq!(
            cache.last_decoded.as_ref().map(|(p, _)| p.as_path()),
            Some(p1.as_path())
        );

        // Finding D: decoding a second distinct image replaces `last_decoded` instead of accumulating.
        let _d = cache
            .get_or_render(&p2, 32, 32, FillMode::Crop)
            .expect("second img");
        assert_eq!(
            cache.last_decoded.as_ref().map(|(p, _)| p.as_path()),
            Some(p2.as_path())
        );
        assert_eq!(cache.scaled.len(), 3);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn schedule_decision_covers_none_to_some_same_name_and_resume_after_pause() {
        let day = ScheduleRule {
            name: "Horario 3".into(),
            enabled: true,
            start_minutes: 7 * 60,
            end_minutes: 19 * 60,
            playlist_name: "Day".into(),
            folder_path: String::new(),
        };
        let night = ScheduleRule {
            name: "Horario 3".into(),
            enabled: true,
            start_minutes: 19 * 60,
            end_minutes: 7 * 60,
            playlist_name: "Night".into(),
            folder_path: String::new(),
        };

        // Finding 1 (747eeda fault): None -> Some(night) must advance immediately.
        let mut last: Option<ScheduleRule> = None;
        assert!(schedule_should_advance(
            &mut last,
            Some(night.clone()),
            false
        ));
        assert_eq!(last, Some(night.clone()));
        assert!(!schedule_should_advance(
            &mut last,
            Some(night.clone()),
            false
        ));
        // Consecutive rule with identical name -> must advance.
        assert!(schedule_should_advance(&mut last, Some(day.clone()), false));
        // Rule ends (Some -> None) -> must advance.
        assert!(schedule_should_advance(&mut last, None, false));
        // Manual pin updates last_schedule without advancing.
        assert!(!schedule_should_advance(
            &mut last,
            Some(night.clone()),
            true
        ));
        assert_eq!(last, Some(night.clone()));

        // Finding A (ab68e66 fault): GUI pause -> night rule begins -> GUI resume saves config.json
        // with ReloadAction::Keep. Here old_sched is already `night` while paused_last is `day`, so
        // last_schedule must NOT be overwritten on Keep and the next tick advances immediately.
        let mut paused_last: Option<ScheduleRule> = Some(day.clone());
        update_schedule_on_reload(
            ReloadAction::Keep,
            &mut paused_last,
            Some(&night),
            Some(night.clone()),
        );
        assert_eq!(paused_last, Some(day.clone()));
        assert!(schedule_should_advance(
            &mut paused_last,
            Some(night.clone()),
            false
        ));

        // Editing name or end_time of the currently active rule (last == old_sched) must update
        // last_schedule on Keep so the wallpaper does NOT change on every autosave keystroke.
        let mut edited_night = night.clone();
        edited_night.name = "Night edited".into();
        edited_night.end_minutes = 7 * 60 - 1;
        let mut active_last: Option<ScheduleRule> = Some(night.clone());
        update_schedule_on_reload(
            ReloadAction::Keep,
            &mut active_last,
            Some(&night),
            Some(edited_night.clone()),
        );
        assert!(!schedule_should_advance(
            &mut active_last,
            Some(edited_night),
            false
        ));

        // Whereas ReloadAction::Advance DOES stamp last_schedule so it doesn't double-advance.
        let mut adv_last: Option<ScheduleRule> = None;
        update_schedule_on_reload(
            ReloadAction::Advance,
            &mut adv_last,
            None,
            Some(night.clone()),
        );
        assert!(!schedule_should_advance(&mut adv_last, Some(night), false));
    }
}
