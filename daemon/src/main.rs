//! `shutterd` — Native Wayland layer-shell wallpaper daemon and CLI controller for Shutter.

mod config;
mod ipc;
mod render;
mod shm;
mod wayland;

use std::env;
use std::path::PathBuf;
use std::process::ExitCode;

fn print_usage() {
    println!(
        "shutterd {} — native Wayland layer-shell wallpaper daemon and controller\n\
         \n\
         USAGE:\n\
         \x20 shutterd [--config PATH] [--socket PATH] [daemon]\n\
         \x20 shutterd [--socket PATH] next [--monitor KEY]\n\
         \x20 shutterd [--socket PATH] pause [--monitor KEY]\n\
         \x20 shutterd [--socket PATH] resume [--monitor KEY]\n\
         \x20 shutterd [--socket PATH] reload\n\
         \x20 shutterd [--socket PATH] set <PATH> [--monitor KEY]\n\
         \x20 shutterd [--socket PATH] status\n\
         \x20 shutterd --help | --version",
        env!("CARGO_PKG_VERSION")
    );
}

enum Action {
    Daemon,
    Client(String),
}

fn parse_args(args: &[String]) -> Result<(PathBuf, PathBuf, Action), String> {
    let mut config_path = config::default_config_path();
    let mut socket_path = ipc::default_socket_path();
    let mut monitor = "all".to_string();
    let mut positional: Vec<String> = Vec::new();

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "-h" | "--help" => {
                print_usage();
                std::process::exit(0);
            }
            "-V" | "--version" => {
                println!("shutterd {}", env!("CARGO_PKG_VERSION"));
                std::process::exit(0);
            }
            "--config" => {
                i += 1;
                let val = args
                    .get(i)
                    .ok_or_else(|| "--config requires a path".to_string())?;
                config_path = config::expand_tilde(val);
            }
            "--socket" => {
                i += 1;
                let val = args
                    .get(i)
                    .ok_or_else(|| "--socket requires a path".to_string())?;
                socket_path = config::expand_tilde(val);
            }
            "--monitor" | "-m" => {
                i += 1;
                let val = args
                    .get(i)
                    .ok_or_else(|| "--monitor requires a monitor key".to_string())?;
                monitor = val.clone();
            }
            other if other.starts_with('-') => {
                return Err(format!("unknown option '{other}' (try --help)"));
            }
            other => positional.push(other.to_string()),
        }
        i += 1;
    }

    let action = match positional.first().map(String::as_str) {
        None | Some("daemon") => {
            if positional.len() > 1 {
                return Err("daemon takes no extra arguments".to_string());
            }
            Action::Daemon
        }
        Some("next") => Action::Client(format!("next {monitor}")),
        Some("pause") => Action::Client(format!("pause {monitor}")),
        Some("resume") => Action::Client(format!("resume {monitor}")),
        Some("reload") => Action::Client("reload".to_string()),
        Some("status") => Action::Client("status".to_string()),
        Some("set") => {
            let raw_path = positional
                .get(1)
                .ok_or_else(|| "set requires an image path".to_string())?;
            let expanded = config::expand_tilde(raw_path);
            let abs = std::fs::canonicalize(&expanded).unwrap_or(expanded);
            Action::Client(format!("set {monitor} {}", abs.to_string_lossy()))
        }
        Some(other) => return Err(format!("unknown command '{other}' (try --help)")),
    };

    Ok((config_path, socket_path, action))
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    let (config_path, socket_path, action) = match parse_args(&args) {
        Ok(parsed) => parsed,
        Err(err) => {
            eprintln!("shutterd: {err}");
            return ExitCode::from(2);
        }
    };

    match action {
        Action::Daemon => match wayland::run_daemon(config_path, socket_path) {
            Ok(()) => ExitCode::SUCCESS,
            Err(err) => {
                eprintln!("shutterd: {err}");
                ExitCode::FAILURE
            }
        },
        Action::Client(line) => match ipc::send_client_command(&socket_path, &line) {
            Ok(reply) => {
                if let Some(rest) = reply.strip_prefix("OK") {
                    let trimmed = rest.trim();
                    if !trimmed.is_empty() {
                        println!("{trimmed}");
                    }
                    ExitCode::SUCCESS
                } else {
                    eprintln!("shutterd: {reply}");
                    ExitCode::FAILURE
                }
            }
            Err(err) => {
                eprintln!("shutterd: {err}");
                ExitCode::FAILURE
            }
        },
    }
}
