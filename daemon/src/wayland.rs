//! Wayland `zwlr_layer_shell_v1` background daemon and single-threaded `poll()` event loop.
//! Sleeps with zero wakeups while idle, paces crossfades via `wl_surface.frame`, and reloads
//! `config.json` automatically through Linux `inotify`.

use std::collections::HashSet;
use std::ffi::CString;
use std::os::fd::{AsFd, AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use wayland_client::backend::WaylandError;
use wayland_client::protocol::{
    wl_buffer, wl_callback, wl_compositor, wl_output, wl_registry, wl_shm, wl_shm_pool, wl_surface,
};
use wayland_client::{Connection, Dispatch, EventQueue, QueueHandle, WEnum};
use wayland_protocols_wlr::layer_shell::v1::client::{zwlr_layer_shell_v1, zwlr_layer_surface_v1};

use crate::config::{
    self, Easing, EffectivePolicy, LocalClock, OrderSelector, ShutterConfig, TransitionKind,
};
use crate::ipc::{Command, IpcServer};
use crate::render::{blend_xrgb8888, render_wallpaper_xrgb8888};
use crate::shm::ShmSlot;

/// Safety cap for waiting on a compositor `wl_surface.frame` callback during an active crossfade.
const FRAME_FALLBACK_TIMEOUT: Duration = Duration::from_millis(100);

struct Crossfade {
    from_slot: ShmSlot,
    to_pixels: Vec<u32>,
    started_at: Instant,
    duration_ms: u32,
    easing: Easing,
    frame_pending: bool,
    last_frame_at: Instant,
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
    last_schedule_key: Option<String>,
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
            last_schedule_key: None,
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
            // Drop any idle scratch slots once the compositor releases them so idle RAM stays minimal.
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
    compositor: Option<wl_compositor::WlCompositor>,
    shm: Option<wl_shm::WlShm>,
    layer_shell: Option<zwlr_layer_shell_v1::ZwlrLayerShellV1>,
    monitors: Vec<MonitorState>,
    next_buffer_id: u64,
    warned_transitions: HashSet<String>,
    warned_empty_folders: HashSet<PathBuf>,
    dirty_outputs: bool,
    should_quit: bool,
}

impl DaemonState {
    fn new(config_path: PathBuf, config: ShutterConfig) -> Self {
        Self {
            config_path,
            config,
            compositor: None,
            shm: None,
            layer_shell: None,
            monitors: Vec::new(),
            next_buffer_id: 1,
            warned_transitions: HashSet::new(),
            warned_empty_folders: HashSet::new(),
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

    fn apply_image_to_monitor(
        &mut self,
        idx: usize,
        path: PathBuf,
        allow_transition: bool,
        qh: &QueueHandle<Self>,
    ) -> Result<(), String> {
        let Some(shm) = self.shm.clone() else {
            return Err("wl_shm not available".to_string());
        };
        let (buf_w, buf_h, fill_mode, transition_cfg, has_active) = {
            let mon = &self.monitors[idx];
            if !mon.configured {
                return Err("monitor not configured yet".to_string());
            }
            let (bw, bh) = mon.buffer_size();
            let now_mins = LocalClock::now().minutes_since_midnight;
            let policy = self.policy_for(mon, now_mins);
            (
                bw,
                bh,
                policy.fill_mode,
                policy.transition,
                mon.active_slot.is_some(),
            )
        };

        let pixels = render_wallpaper_xrgb8888(&path, buf_w, buf_h, fill_mode)?;

        let (kind, duration_ms, easing) = if allow_transition && has_active {
            transition_cfg.resolve(&mut self.warned_transitions)
        } else {
            (TransitionKind::Cut, 0, Easing::Linear)
        };

        let same_size_active = self.monitors[idx]
            .active_slot
            .as_ref()
            .is_some_and(|s| s.width == buf_w && s.height == buf_h);

        if kind == TransitionKind::Crossfade && duration_ms > 0 && same_size_active {
            self.start_crossfade(idx, path, pixels, duration_ms, easing, &shm, qh)?;
        } else {
            self.commit_static_frame(idx, path, &pixels, &shm, qh)?;
        }
        Ok(())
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
        // Cancel any in-progress crossfade and retire its buffers cleanly.
        if let Some(tr) = mon.transition.take()
            && tr.from_slot.busy
        {
            mon.retiring_slots.push(tr.from_slot);
        }
        for s in mon.scratch_slots.drain(..) {
            if s.busy {
                mon.retiring_slots.push(s);
            }
        }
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
        path: PathBuf,
        to_pixels: Vec<u32>,
        duration_ms: u32,
        easing: Easing,
        shm: &wl_shm::WlShm,
        qh: &QueueHandle<Self>,
    ) -> Result<(), String> {
        let (buf_w, buf_h) = self.monitors[idx].buffer_size();

        // Ensure we have two scratch slots of the right size for tear-free double-buffered blending.
        let mon = &mut self.monitors[idx];
        let old_active = match mon.active_slot.take() {
            Some(s) => s,
            None => return self.commit_static_frame(idx, path, &to_pixels, shm, qh),
        };
        if let Some(prev_tr) = mon.transition.take()
            && prev_tr.from_slot.busy
        {
            mon.retiring_slots.push(prev_tr.from_slot);
        }
        // Drop mismatched-size scratch slots.
        let mut kept = Vec::new();
        for s in mon.scratch_slots.drain(..) {
            if s.width == buf_w && s.height == buf_h {
                kept.push(s);
            } else if s.busy {
                mon.retiring_slots.push(s);
            }
        }
        mon.scratch_slots = kept;

        while self.monitors[idx].scratch_slots.len() < 2 {
            let id = self.alloc_buffer_id();
            let slot = ShmSlot::create(shm, qh, id, buf_w, buf_h)?;
            self.monitors[idx].scratch_slots.push(slot);
        }

        let now = Instant::now();
        let mon = &mut self.monitors[idx];
        mon.current_path = Some(path);
        mon.transition = Some(Crossfade {
            from_slot: old_active,
            to_pixels,
            started_at: now,
            duration_ms,
            easing,
            frame_pending: false,
            last_frame_at: now,
        });

        self.step_crossfade(idx, qh);
        Ok(())
    }

    fn step_crossfade(&mut self, idx: usize, qh: &QueueHandle<Self>) {
        let now = Instant::now();
        let Some(shm) = self.shm.clone() else {
            return;
        };

        let (done, alpha_u32, buf_w, buf_h) = {
            let mon = &self.monitors[idx];
            let Some(tr) = &mon.transition else {
                return;
            };
            let elapsed_ms = now.saturating_duration_since(tr.started_at).as_secs_f64() * 1000.0;
            let raw_t = if tr.duration_ms == 0 {
                1.0
            } else {
                (elapsed_ms / f64::from(tr.duration_ms)).clamp(0.0, 1.0)
            };
            let eased = tr.easing.apply(raw_t);
            let alpha = (eased * 256.0).round().clamp(0.0, 256.0) as u32;
            let (bw, bh) = mon.buffer_size();
            (raw_t >= 1.0 || alpha >= 256, alpha, bw, bh)
        };

        // Pick a non-busy scratch slot (or allocate one if compositor holds both briefly).
        let free_pos = self.monitors[idx]
            .scratch_slots
            .iter()
            .position(|s| !s.busy);
        let slot_idx = match free_pos {
            Some(pos) => pos,
            None => {
                if self.monitors[idx].scratch_slots.len() >= 3 {
                    // Compositor hasn't released any buffer yet; wait for release/frame callback.
                    return;
                }
                let id = self.alloc_buffer_id();
                match ShmSlot::create(&shm, qh, id, buf_w, buf_h) {
                    Ok(s) => {
                        self.monitors[idx].scratch_slots.push(s);
                        self.monitors[idx].scratch_slots.len() - 1
                    }
                    Err(e) => {
                        eprintln!("shutterd: failed to allocate transition slot: {e}");
                        return;
                    }
                }
            }
        };

        if done {
            let final_slot = self.monitors[idx].scratch_slots.swap_remove(slot_idx);
            let mut final_slot = final_slot;
            let mon = &mut self.monitors[idx];
            if let Some(tr) = mon.transition.take() {
                final_slot.pixels_mut().copy_from_slice(&tr.to_pixels);
                if tr.from_slot.busy {
                    mon.retiring_slots.push(tr.from_slot);
                }
                // `tr.to_pixels` and idle `from_slot` drop immediately here!
            }
            if let Some(surface) = &mon.surface {
                surface.set_buffer_scale(mon.scale.max(1));
                surface.attach(Some(&final_slot.buffer), 0, 0);
                surface.damage_buffer(0, 0, buf_w as i32, buf_h as i32);
                surface.commit();
                final_slot.busy = true;
            }
            mon.active_slot = Some(final_slot);
            // Drop any non-busy scratch slots immediately; move busy ones to retiring_slots.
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

    fn advance_monitor(&mut self, idx: usize, allow_transition: bool, qh: &QueueHandle<Self>) {
        let now_clock = LocalClock::now();
        let policy = self.policy_for(&self.monitors[idx], now_clock.minutes_since_midnight);
        let interval = Duration::from_secs(u64::from(policy.interval_minutes) * 60);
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
                && let Err(e) = self.apply_image_to_monitor(idx, fb, allow_transition, qh)
            {
                eprintln!("shutterd: fallback image failed: {e}");
            }
            self.monitors[idx].next_slide_at = Some(Instant::now() + interval);
            return;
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
            match self.apply_image_to_monitor(idx, path.clone(), allow_transition, qh) {
                Ok(()) => {
                    self.monitors[idx]
                        .selector
                        .record_chosen(cand_idx, candidates.len());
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

        if !applied
            && let Some(fb) = policy.fallback_image
            && let Err(e) = self.apply_image_to_monitor(idx, fb, allow_transition, qh)
        {
            eprintln!("shutterd: all candidates and fallback failed: {e}");
        }

        self.monitors[idx].manual_pin = false;
        self.monitors[idx].next_slide_at = Some(Instant::now() + interval);
    }

    fn rerender_current_monitor(&mut self, idx: usize, qh: &QueueHandle<Self>) {
        if let Some(cur) = self.monitors[idx].current_path.clone() {
            if let Err(e) = self.apply_image_to_monitor(idx, cur, false, qh) {
                eprintln!("shutterd: failed to re-render current image on resize/scale: {e}");
                self.advance_monitor(idx, false, qh);
            }
        } else {
            self.advance_monitor(idx, false, qh);
        }
    }

    fn reload_config(&mut self, qh: &QueueHandle<Self>) -> Result<(), String> {
        let new_cfg = config::load_config(&self.config_path)?;
        let fill_changed = new_cfg.fill_mode != self.config.fill_mode;
        self.config = new_cfg;
        self.warned_empty_folders.clear();

        let now = Instant::now();
        let now_mins = LocalClock::now().minutes_since_midnight;
        for i in 0..self.monitors.len() {
            if !self.monitors[i].configured {
                continue;
            }
            let policy = self.policy_for(&self.monitors[i], now_mins);
            let interval = Duration::from_secs(u64::from(policy.interval_minutes) * 60);
            self.monitors[i].paused_override = None;
            self.monitors[i].next_slide_at = Some(now + interval);
            if fill_changed || self.monitors[i].current_path.is_none() {
                self.rerender_current_monitor(i, qh);
            }
        }
        Ok(())
    }

    fn check_timers_and_schedules(&mut self, qh: &QueueHandle<Self>) {
        let now = Instant::now();
        let clock = LocalClock::now();

        for i in 0..self.monitors.len() {
            if !self.monitors[i].configured {
                continue;
            }
            // Progress active crossfade if frame callback timed out.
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

            // Detect schedule rule transitions immediately when crossing a day/night boundary.
            let active_sched_name = config::resolve_active_schedule(
                &self.config.schedules,
                clock.minutes_since_midnight,
            )
            .map(|r| r.name.clone());
            if active_sched_name != self.monitors[i].last_schedule_key {
                let had_prev = self.monitors[i].last_schedule_key.is_some();
                self.monitors[i].last_schedule_key = active_sched_name;
                if had_prev && !self.monitors[i].manual_pin {
                    self.advance_monitor(i, true, qh);
                    continue;
                }
            }

            if let Some(due) = self.monitors[i].next_slide_at
                && now >= due
            {
                self.advance_monitor(i, true, qh);
            }
        }
    }

    fn handle_command(&mut self, cmd: Command, qh: &QueueHandle<Self>) -> String {
        match cmd {
            Command::Next { monitor } => {
                let mut matched = 0usize;
                for i in 0..self.monitors.len() {
                    if self.monitors[i].configured && self.monitors[i].matches_target(&monitor) {
                        self.advance_monitor(i, true, qh);
                        matched += 1;
                    }
                }
                if matched == 0 && monitor != "all" {
                    format!("ERR no matching monitor '{monitor}'")
                } else {
                    "OK".to_string()
                }
            }
            Command::Pause { monitor } => {
                if monitor == "all" {
                    self.config.paused = true;
                    for mon in &mut self.monitors {
                        mon.paused_override = None;
                    }
                    return "OK".to_string();
                }
                let mut matched = 0usize;
                for mon in &mut self.monitors {
                    if mon.matches_target(&monitor) {
                        mon.paused_override = Some(true);
                        matched += 1;
                    }
                }
                if matched == 0 {
                    format!("ERR no matching monitor '{monitor}'")
                } else {
                    "OK".to_string()
                }
            }
            Command::Resume { monitor } => {
                let now = Instant::now();
                let now_mins = LocalClock::now().minutes_since_midnight;
                if monitor == "all" {
                    self.config.paused = false;
                    for i in 0..self.monitors.len() {
                        let interval = Duration::from_secs(
                            u64::from(
                                self.policy_for(&self.monitors[i], now_mins)
                                    .interval_minutes,
                            ) * 60,
                        );
                        self.monitors[i].paused_override = None;
                        self.monitors[i].next_slide_at = Some(now + interval);
                    }
                    return "OK".to_string();
                }
                let mut matched = 0usize;
                for i in 0..self.monitors.len() {
                    if self.monitors[i].matches_target(&monitor) {
                        let interval = Duration::from_secs(
                            u64::from(
                                self.policy_for(&self.monitors[i], now_mins)
                                    .interval_minutes,
                            ) * 60,
                        );
                        self.monitors[i].paused_override = Some(false);
                        self.monitors[i].next_slide_at = Some(now + interval);
                        matched += 1;
                    }
                }
                if matched == 0 {
                    format!("ERR no matching monitor '{monitor}'")
                } else {
                    "OK".to_string()
                }
            }
            Command::Reload => match self.reload_config(qh) {
                Ok(()) => "OK".to_string(),
                Err(e) => format!("ERR {e}"),
            },
            Command::Set { monitor, path } => {
                if !path.is_file() {
                    return format!("ERR file not found: {}", path.display());
                }
                let mut matched = 0usize;
                let mut last_err = None;
                for i in 0..self.monitors.len() {
                    if self.monitors[i].configured && self.monitors[i].matches_target(&monitor) {
                        match self.apply_image_to_monitor(i, path.clone(), true, qh) {
                            Ok(()) => {
                                self.monitors[i].manual_pin = true;
                                let now_mins = LocalClock::now().minutes_since_midnight;
                                let interval = Duration::from_secs(
                                    u64::from(
                                        self.policy_for(&self.monitors[i], now_mins)
                                            .interval_minutes,
                                    ) * 60,
                                );
                                self.monitors[i].next_slide_at = Some(Instant::now() + interval);
                                matched += 1;
                            }
                            Err(e) => last_err = Some(e),
                        }
                    }
                }
                if matched == 0 {
                    if let Some(err) = last_err {
                        format!("ERR {err}")
                    } else {
                        format!("ERR no matching monitor '{monitor}'")
                    }
                } else {
                    "OK".to_string()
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
    fn poll_timeout_ms(&self, ipc_deadline: Option<Instant>) -> libc::c_int {
        let now = Instant::now();
        let mut earliest: Option<Instant> = ipc_deadline;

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
            && !self.config.schedules.is_empty()
            && let Some(secs) = config::seconds_until_next_schedule_change(
                &self.config.schedules,
                LocalClock::now(),
            )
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

impl Dispatch<wl_compositor::WlCompositor, ()> for DaemonState {
    fn event(
        _: &mut Self,
        _: &wl_compositor::WlCompositor,
        _: wl_compositor::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<wl_shm::WlShm, ()> for DaemonState {
    fn event(
        _: &mut Self,
        _: &wl_shm::WlShm,
        _: wl_shm::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<wl_shm_pool::WlShmPool, ()> for DaemonState {
    fn event(
        _: &mut Self,
        _: &wl_shm_pool::WlShmPool,
        _: wl_shm_pool::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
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

impl Dispatch<wl_surface::WlSurface, ()> for DaemonState {
    fn event(
        _: &mut Self,
        _: &wl_surface::WlSurface,
        _: wl_surface::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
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

impl Dispatch<zwlr_layer_shell_v1::ZwlrLayerShellV1, ()> for DaemonState {
    fn event(
        _: &mut Self,
        _: &zwlr_layer_shell_v1::ZwlrLayerShellV1,
        _: zwlr_layer_shell_v1::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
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
                    state.monitors[idx].last_schedule_key = config::resolve_active_schedule(
                        &state.config.schedules,
                        clock.minutes_since_midnight,
                    )
                    .map(|r| r.name.clone());
                    state.advance_monitor(idx, false, qh);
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

        if poll_rc > 0 && (fds[1].revents & libc::POLLIN) != 0 {
            ipc.accept_ready();
        }
        ipc.poll_clients(|cmd| state.handle_command(cmd, &qh));

        if let Some(iidx) = inotify_idx
            && let Some(ifd) = &inotify_fd
            && poll_rc > 0
            && (fds[iidx].revents & libc::POLLIN) != 0
            && drain_inotify(ifd.as_raw_fd(), &config_filename)
            && let Err(e) = state.reload_config(&qh)
        {
            eprintln!("shutterd: live config reload failed: {e}");
        }
    }

    Ok(())
}
