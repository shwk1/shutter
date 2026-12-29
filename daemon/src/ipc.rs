//! User-private (`0600`) Unix socket IPC server and client for `shutterd`.
//! Enforces message size cap, per-client timeouts, and non-blocking event-loop polling.

use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Read, Write};
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

static BIND_SEQ: AtomicU64 = AtomicU64::new(0);

pub const MAX_MSG_BYTES: usize = 4096;
pub const CLIENT_TIMEOUT: Duration = Duration::from_secs(2);
const MAX_CLIENTS: usize = 16;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Command {
    Next { monitor: String },
    Pause { monitor: String },
    Resume { monitor: String },
    Reload,
    Set { monitor: String, path: PathBuf },
    Status,
}

pub fn default_socket_path() -> PathBuf {
    if let Ok(rt) = std::env::var("XDG_RUNTIME_DIR") {
        let trimmed = rt.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed).join("shutter.sock");
        }
    }
    // SAFETY: `getuid` has no preconditions and never fails.
    let uid = unsafe { libc::getuid() };
    PathBuf::from(format!("/run/user/{uid}/shutter.sock"))
}

fn is_valid_monitor_token(token: &str) -> bool {
    !token.is_empty()
        && token.len() <= 128
        && token
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.' | b':'))
}

/// Parse a single newline-stripped UTF-8 command line. Never panics on hostile input.
pub fn parse_command(line: &str) -> Result<Command, String> {
    let trimmed = line.trim_end_matches(['\r', '\n']);
    if trimmed.is_empty() {
        return Err("empty command".to_string());
    }
    if trimmed.bytes().any(|b| b == 0 || b == b'\r' || b == b'\n') {
        return Err("control character in command".to_string());
    }

    let mut parts = trimmed.splitn(2, ' ');
    let verb = parts.next().unwrap_or_default();
    let rest = parts.next().map(str::trim_start).unwrap_or("");

    match verb {
        "next" | "pause" | "resume" => {
            let monitor = if rest.is_empty() { "all" } else { rest };
            if !is_valid_monitor_token(monitor) {
                return Err("invalid monitor key".to_string());
            }
            let monitor = monitor.to_string();
            Ok(match verb {
                "next" => Command::Next { monitor },
                "pause" => Command::Pause { monitor },
                _ => Command::Resume { monitor },
            })
        }
        "reload" => {
            if !rest.is_empty() {
                return Err("reload takes no arguments".to_string());
            }
            Ok(Command::Reload)
        }
        "status" => {
            if !rest.is_empty() {
                return Err("status takes no arguments".to_string());
            }
            Ok(Command::Status)
        }
        "set" => {
            let mut set_parts = rest.splitn(2, ' ');
            let first = set_parts.next().unwrap_or("");
            let second = set_parts.next().map(str::trim).unwrap_or("");
            if first.is_empty() {
                return Err("set requires <monitor> <path>".to_string());
            }
            let (monitor, raw_path) = if !second.is_empty() {
                if !is_valid_monitor_token(first) {
                    return Err("invalid monitor key".to_string());
                }
                (first.to_string(), second)
            } else if first.starts_with('/') || first.starts_with("~/") {
                ("all".to_string(), first)
            } else {
                return Err("set requires <monitor> <path>".to_string());
            };
            if raw_path.is_empty() {
                return Err("set requires a non-empty path".to_string());
            }
            Ok(Command::Set {
                monitor,
                path: crate::config::expand_tilde(raw_path),
            })
        }
        _ => Err(format!("unknown command '{verb}'")),
    }
}

struct PendingClient {
    stream: UnixStream,
    buf: Vec<u8>,
    deadline: Instant,
}

/// Non-blocking Unix socket server owned by the single-threaded daemon event loop.
/// Holds an exclusive `flock` on `<sock>.lock` for its lifetime and tracks its own socket
/// `(dev, ino)` so Drop never deletes another daemon's socket or a non-socket file.
pub struct IpcServer {
    path: PathBuf,
    sock_dev: u64,
    sock_ino: u64,
    _lock_file: File,
    listener: UnixListener,
    clients: Vec<PendingClient>,
}

fn lock_path_for(sock_path: &Path) -> PathBuf {
    let mut os = sock_path.as_os_str().to_os_string();
    os.push(".lock");
    PathBuf::from(os)
}

impl IpcServer {
    /// Bind a user-only (`0600`) socket at `path`. Refuses to replace a live daemon or non-socket file.
    pub fn bind(path: PathBuf) -> Result<Self, String> {
        let parent = path
            .parent()
            .ok_or_else(|| format!("socket path has no parent directory: {}", path.display()))?;
        fs::create_dir_all(parent)
            .map_err(|e| format!("cannot create socket dir {}: {e}", parent.display()))?;

        // Acquire an exclusive non-blocking flock for the entire daemon lifetime to serialize
        // startup races cleanly without TOCTOU between checking and binding.
        let lock_path = lock_path_for(&path);
        let lock_file = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .mode(0o600)
            .open(&lock_path)
            .map_err(|e| format!("cannot open lock file {}: {e}", lock_path.display()))?;
        // SAFETY: `lock_file` is a valid open fd for `flock`.
        let flock_rc = unsafe { libc::flock(lock_file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        if flock_rc != 0 {
            return Err(format!(
                "another shutterd instance already holds {}",
                lock_path.display()
            ));
        }

        // Never delete a regular file, directory, or symlink at the socket path.
        match fs::symlink_metadata(&path) {
            Ok(meta) => {
                if !meta.file_type().is_socket() {
                    return Err(format!(
                        "refusing to overwrite non-socket file: {}",
                        path.display()
                    ));
                }
                if UnixStream::connect(&path).is_ok() {
                    return Err(format!(
                        "another shutterd instance is already listening on {}",
                        path.display()
                    ));
                }
                fs::remove_file(&path)
                    .map_err(|e| format!("cannot remove stale socket {}: {e}", path.display()))?;
            }
            Err(e) if e.kind() == ErrorKind::NotFound => {}
            Err(e) => return Err(format!("cannot stat {}: {e}", path.display())),
        }

        // Bind inside an atomic 0700 staging directory, chmod 0600, then rename into place.
        let seq = BIND_SEQ.fetch_add(1, Ordering::Relaxed);
        let stage_dir = parent.join(format!(".shutterd-bind-{}-{seq}", std::process::id()));
        let _ = fs::remove_dir_all(&stage_dir);
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&stage_dir)
            .map_err(|e| format!("cannot create staging dir {}: {e}", stage_dir.display()))?;

        let stage_sock = stage_dir.join("s.sock");
        let bind_result = (|| -> Result<(UnixListener, u64, u64), String> {
            let listener = UnixListener::bind(&stage_sock)
                .map_err(|e| format!("cannot bind socket {}: {e}", stage_sock.display()))?;
            fs::set_permissions(&stage_sock, fs::Permissions::from_mode(0o600))
                .map_err(|e| format!("cannot chmod 0600 {}: {e}", stage_sock.display()))?;
            let meta = fs::symlink_metadata(&stage_sock)
                .map_err(|e| format!("cannot stat staged socket: {e}"))?;
            fs::rename(&stage_sock, &path).map_err(|e| {
                format!(
                    "cannot publish socket {} -> {}: {e}",
                    stage_sock.display(),
                    path.display()
                )
            })?;
            Ok((listener, meta.dev(), meta.ino()))
        })();
        let _ = fs::remove_dir_all(&stage_dir);

        let (listener, sock_dev, sock_ino) = bind_result?;
        listener
            .set_nonblocking(true)
            .map_err(|e| format!("cannot set nonblocking socket: {e}"))?;

        Ok(Self {
            path,
            sock_dev,
            sock_ino,
            _lock_file: lock_file,
            listener,
            clients: Vec::new(),
        })
    }

    pub fn listener_fd(&self) -> RawFd {
        self.listener.as_raw_fd()
    }

    pub fn client_fds(&self) -> impl Iterator<Item = RawFd> + '_ {
        self.clients.iter().map(|c| c.stream.as_raw_fd())
    }

    /// Earliest timeout among pending clients, so idle clients expire promptly.
    pub fn next_deadline(&self) -> Option<Instant> {
        self.clients.iter().map(|c| c.deadline).min()
    }

    pub fn accept_ready(&mut self) {
        loop {
            match self.listener.accept() {
                Ok((stream, _)) => {
                    if self.clients.len() >= MAX_CLIENTS {
                        let _ = write_reply(&stream, "ERR too many concurrent clients");
                        continue;
                    }
                    if stream.set_nonblocking(true).is_err() {
                        continue;
                    }
                    self.clients.push(PendingClient {
                        stream,
                        buf: Vec::with_capacity(256),
                        deadline: Instant::now() + CLIENT_TIMEOUT,
                    });
                }
                Err(e) if e.kind() == ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
    }

    /// Pump all ready/expired clients and run `handler` for each complete command.
    pub fn poll_clients<F>(&mut self, mut handler: F)
    where
        F: FnMut(Command) -> String,
    {
        let now = Instant::now();
        let mut i = 0;
        while i < self.clients.len() {
            if now >= self.clients[i].deadline {
                let client = self.clients.swap_remove(i);
                let _ = write_reply(&client.stream, "ERR timeout");
                continue;
            }

            let mut tmp = [0u8; 512];
            let mut finished_reply: Option<String> = None;
            loop {
                match self.clients[i].stream.read(&mut tmp) {
                    Ok(0) => {
                        // EOF: process whatever was buffered if non-empty.
                        if self.clients[i].buf.is_empty() {
                            finished_reply = Some(String::new());
                        } else {
                            finished_reply =
                                Some(dispatch_buffer(&self.clients[i].buf, &mut handler));
                        }
                        break;
                    }
                    Ok(n) => {
                        if self.clients[i].buf.len() + n > MAX_MSG_BYTES {
                            finished_reply = Some("ERR message too large".to_string());
                            break;
                        }
                        self.clients[i].buf.extend_from_slice(&tmp[..n]);
                        if let Some(pos) = self.clients[i].buf.iter().position(|&b| b == b'\n') {
                            let line = &self.clients[i].buf[..pos];
                            finished_reply = Some(dispatch_buffer(line, &mut handler));
                            break;
                        }
                    }
                    Err(e) if e.kind() == ErrorKind::WouldBlock => break,
                    Err(_) => {
                        finished_reply = Some(String::new());
                        break;
                    }
                }
            }

            if let Some(reply) = finished_reply {
                let client = self.clients.swap_remove(i);
                if !reply.is_empty() {
                    let _ = write_reply(&client.stream, &reply);
                }
            } else {
                i += 1;
            }
        }
    }
}

impl Drop for IpcServer {
    fn drop(&mut self) {
        if let Ok(meta) = fs::symlink_metadata(&self.path)
            && meta.file_type().is_socket()
            && meta.dev() == self.sock_dev
            && meta.ino() == self.sock_ino
        {
            let _ = fs::remove_file(&self.path);
        }
    }
}

fn dispatch_buffer<F>(raw: &[u8], handler: &mut F) -> String
where
    F: FnMut(Command) -> String,
{
    let Ok(text) = std::str::from_utf8(raw) else {
        return "ERR invalid utf-8".to_string();
    };
    match parse_command(text) {
        Ok(cmd) => handler(cmd),
        Err(err) => format!("ERR {err}"),
    }
}

fn write_reply(mut stream: &UnixStream, line: &str) -> std::io::Result<()> {
    let _ = stream.set_nonblocking(false);
    let _ = stream.set_write_timeout(Some(Duration::from_millis(500)));
    stream.write_all(line.as_bytes())?;
    if !line.ends_with('\n') {
        stream.write_all(b"\n")?;
    }
    stream.flush()
}

/// Send one command line to `sock_path` and read one bounded reply line.
pub fn send_client_command(sock_path: &Path, line: &str) -> Result<String, String> {
    if line.len() >= MAX_MSG_BYTES {
        return Err("command exceeds maximum message size".to_string());
    }
    let mut stream = UnixStream::connect(sock_path)
        .map_err(|e| format!("cannot connect to {}: {e}", sock_path.display()))?;
    stream
        .set_write_timeout(Some(CLIENT_TIMEOUT))
        .map_err(|e| e.to_string())?;
    stream
        .set_read_timeout(Some(CLIENT_TIMEOUT))
        .map_err(|e| e.to_string())?;

    stream
        .write_all(line.as_bytes())
        .and_then(|()| stream.write_all(b"\n"))
        .and_then(|()| stream.flush())
        .map_err(|e| format!("socket write failed: {e}"))?;

    let mut buf = Vec::with_capacity(256);
    let mut chunk = [0u8; 512];
    loop {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                if buf.len() + n > 64 * 1024 {
                    return Err("reply too large".to_string());
                }
                buf.extend_from_slice(&chunk[..n]);
                if buf.contains(&b'\n') {
                    break;
                }
            }
            Err(e) => return Err(format!("socket read failed: {e}")),
        }
    }
    let text = String::from_utf8_lossy(&buf);
    let first_line = text.lines().next().unwrap_or("").trim().to_string();
    if first_line.is_empty() {
        return Err("empty reply from shutterd".to_string());
    }
    Ok(first_line)
}

#[cfg(test)]
#[allow(clippy::expect_used, clippy::unwrap_used)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    static COUNTER: AtomicU64 = AtomicU64::new(0);

    fn temp_sock(name: &str) -> PathBuf {
        let id = COUNTER.fetch_add(1, Ordering::Relaxed);
        std::env::temp_dir().join(format!(
            "shutterd-ipc-test-{}-{}-{name}.sock",
            std::process::id(),
            id
        ))
    }

    #[test]
    fn socket_has_mode_0600_and_handles_valid_and_hostile_inputs() {
        let path = temp_sock("basic");
        let mut srv = IpcServer::bind(path.clone()).expect("bind socket");
        let mode = fs::metadata(&path).expect("stat").permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);

        // Refuses second bind while active.
        assert!(IpcServer::bind(path.clone()).is_err());

        // Valid roundtrip.
        let mut c1 = UnixStream::connect(&path).expect("connect");
        c1.write_all(b"set DP-1 /tmp/my wall.png\n").expect("write");
        srv.accept_ready();
        let mut seen = Vec::new();
        srv.poll_clients(|cmd| {
            seen.push(cmd);
            "OK".to_string()
        });
        assert_eq!(
            seen,
            vec![Command::Set {
                monitor: "DP-1".into(),
                path: PathBuf::from("/tmp/my wall.png")
            }]
        );
        let mut resp = String::new();
        c1.read_to_string(&mut resp).expect("read");
        assert_eq!(resp.trim(), "OK");

        // Invalid UTF-8 does not panic and returns ERR.
        let mut c2 = UnixStream::connect(&path).expect("connect");
        c2.write_all(&[0xFF, 0xFE, b'\n']).expect("write");
        srv.accept_ready();
        srv.poll_clients(|_| "OK".to_string());
        let mut resp2 = String::new();
        c2.read_to_string(&mut resp2).expect("read");
        assert!(resp2.starts_with("ERR "));

        // Oversized message (> MAX_MSG_BYTES) returns ERR without panic.
        let mut c3 = UnixStream::connect(&path).expect("connect");
        let big = vec![b'a'; MAX_MSG_BYTES + 128];
        let _ = c3.write_all(&big);
        srv.accept_ready();
        srv.poll_clients(|_| "OK".to_string());
        let mut resp3 = String::new();
        let _ = c3.read_to_string(&mut resp3);
        assert!(resp3.starts_with("ERR message too large"));
    }

    #[test]
    fn parse_command_validates_all_verbs() {
        assert_eq!(
            parse_command("next").expect("next"),
            Command::Next {
                monitor: "all".into()
            }
        );
        assert_eq!(
            parse_command("pause DP-1").expect("pause"),
            Command::Pause {
                monitor: "DP-1".into()
            }
        );
        assert_eq!(
            parse_command("resume 1920x1200").expect("resume"),
            Command::Resume {
                monitor: "1920x1200".into()
            }
        );
        assert_eq!(parse_command("reload").expect("reload"), Command::Reload);
        assert_eq!(parse_command("status").expect("status"), Command::Status);
        assert!(parse_command("next bad monitor").is_err());
        assert!(parse_command("bogus").is_err());
        assert!(parse_command("").is_err());
    }

    #[test]
    fn stale_socket_is_replaced_and_expired_client_times_out() {
        let path = temp_sock("stale-timeout");
        // Create a stale socket file with no listener.
        {
            let _l = UnixListener::bind(&path).expect("bind stale");
        }
        assert!(path.exists());

        let mut srv = IpcServer::bind(path.clone()).expect("replace stale socket");
        let mut slow = UnixStream::connect(&path).expect("connect slow");
        srv.accept_ready();
        assert_eq!(srv.clients.len(), 1);
        // Simulate deadline expiry without waiting 2 real seconds.
        srv.clients[0].deadline = Instant::now() - Duration::from_millis(1);
        srv.poll_clients(|_| "OK".to_string());
        assert!(srv.clients.is_empty());

        let mut reply = String::new();
        slow.read_to_string(&mut reply).expect("read timeout reply");
        assert_eq!(reply.trim(), "ERR timeout");
        drop(srv);
        let _ = fs::remove_file(lock_path_for(&path));
    }

    #[test]
    fn refuses_to_overwrite_non_socket_file_and_protects_replaced_inode() {
        let regular = temp_sock("regular-file");
        fs::write(&regular, b"important data").expect("write regular file");
        let err = IpcServer::bind(regular.clone()).err().expect("must fail");
        assert!(err.contains("non-socket"), "unexpected error: {err}");
        assert_eq!(fs::read(&regular).expect("still intact"), b"important data");
        let _ = fs::remove_file(&regular);
        let _ = fs::remove_file(lock_path_for(&regular));

        // Dropping server A after its socket file was replaced externally must not delete B's socket.
        let path = temp_sock("inode-check");
        let srv_a = IpcServer::bind(path.clone()).expect("bind A");
        fs::remove_file(&path).expect("unlink A");
        let _other = UnixListener::bind(&path).expect("bind replacement socket");
        drop(srv_a);
        assert!(path.exists(), "replacement socket must remain intact");
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(lock_path_for(&path));
    }
}
