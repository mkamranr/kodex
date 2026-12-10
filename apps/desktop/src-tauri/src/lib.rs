//! Kodex desktop shell.
//!
//! The shell owns exactly one local Kodex runtime: it finds the `kodex` executable, starts
//! `kodex serve` on a free loopback port with a fresh random token, and hands `{base_url, token}`
//! to the UI through the `runtime_info` command. The token never appears in a URL, a file the UI
//! reads, or the process list (it is passed via the environment). On exit the shell asks the
//! runtime to cancel all running work, then stops it.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::Serialize;
use tauri::{Manager, RunEvent};

#[derive(Clone, Serialize)]
struct RuntimeInfo {
    base_url: String,
    token: String,
}

#[derive(Default)]
struct Runtime {
    child: Option<Child>,
    info: Option<RuntimeInfo>,
    error: Option<String>,
}

struct RuntimeState(Mutex<Runtime>);

fn exe_name() -> &'static str {
    if cfg!(windows) { "kodex.exe" } else { "kodex" }
}

/// KODEX_BIN, then a `kodex` next to this executable (bundled sidecar), then the offline installer's
/// default location (~/.kodex/venv), then PATH.
fn find_kodex() -> Option<PathBuf> {
    if let Some(p) = std::env::var_os("KODEX_BIN") {
        let p = PathBuf::from(p);
        if p.is_file() { return Some(p); }
    }
    if let Ok(me) = std::env::current_exe() {
        if let Some(dir) = me.parent() {
            for cand in [dir.join(exe_name()), dir.join("kodex-runtime").join("bin").join(exe_name()),
                         dir.join("kodex-runtime").join("Scripts").join(exe_name())] {
                if cand.is_file() { return Some(cand); }
            }
        }
    }
    if let Some(home) = std::env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" }) {
        let venv = PathBuf::from(home).join(".kodex").join("venv");
        let cand = venv.join(if cfg!(windows) { "Scripts" } else { "bin" }).join(exe_name());
        if cand.is_file() { return Some(cand); }
    }
    let path = std::env::var_os("PATH")?;
    std::env::split_paths(&path).map(|d| d.join(exe_name())).find(|p| p.is_file())
}

fn free_port() -> std::io::Result<u16> {
    Ok(TcpListener::bind("127.0.0.1:0")?.local_addr()?.port())
}

fn random_token() -> Result<String, String> {
    let mut buf = [0u8; 32];
    getrandom::getrandom(&mut buf).map_err(|e| format!("no secure random source: {e}"))?;
    Ok(buf.iter().map(|b| format!("{b:02x}")).collect())
}

fn http_ok(port: u16, path: &str, method: &str, token: &str) -> bool {
    let addr: SocketAddr = ([127, 0, 0, 1], port).into();
    let Ok(mut s) = TcpStream::connect_timeout(&addr, Duration::from_millis(300)) else { return false };
    let _ = s.set_read_timeout(Some(Duration::from_secs(3)));
    let req = format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
    if s.write_all(req.as_bytes()).is_err() { return false; }
    let mut head = [0u8; 16];
    matches!(s.read(&mut head), Ok(n) if n >= 12 && &head[9..12] == b"200")
}

fn start_runtime() -> Result<(Child, RuntimeInfo), String> {
    let bin = find_kodex().ok_or_else(|| {
        "Could not find the kodex executable. Install Kodex, put kodex on your PATH, or set KODEX_BIN.".to_string()
    })?;
    let port = free_port().map_err(|e| format!("no free local port: {e}"))?;
    let token = random_token()?;
    let mut cmd = Command::new(&bin);
    // The runtime exits when this pipe closes, so it never outlives the shell, even after a crash or kill.
    cmd.args(["serve", "--host", "127.0.0.1", "--port", &port.to_string(), "--exit-with-stdin"])
        .env("KODEX_API_TOKEN", &token)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::inherit());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let mut child = cmd.spawn().map_err(|e| format!("could not start {}: {e}", bin.display()))?;
    let deadline = Instant::now() + Duration::from_secs(30);
    while Instant::now() < deadline {
        if let Ok(Some(status)) = child.try_wait() {
            return Err(format!("the runtime exited during start-up ({status})"));
        }
        if http_ok(port, "/api/health", "GET", &token) {
            return Ok((child, RuntimeInfo { base_url: format!("http://127.0.0.1:{port}"), token }));
        }
        std::thread::sleep(Duration::from_millis(150));
    }
    let _ = child.kill();
    Err("the runtime did not answer within 30 seconds".into())
}

fn stop_runtime(rt: &mut Runtime) {
    if let (Some(child), Some(info)) = (rt.child.as_mut(), rt.info.as_ref()) {
        if let Some(port) = info.base_url.rsplit(':').next().and_then(|p| p.parse::<u16>().ok()) {
            // Cancel running tasks first so their commands are terminated cleanly.
            let _ = http_ok(port, "/api/cancel-all", "POST", &info.token);
        }
        drop(child.stdin.take()); // closing the pipe asks the runtime to shut down cleanly
        let deadline = Instant::now() + Duration::from_secs(3);
        #[cfg(unix)]
        unsafe {
            extern "C" { fn kill(pid: i32, sig: i32) -> i32; }
            kill(child.id() as i32, 15); // SIGTERM: lets the runtime remove runtime.json
        }
        while Instant::now() < deadline {
            if let Ok(Some(_)) = child.try_wait() { break; }
            std::thread::sleep(Duration::from_millis(100));
        }
        let _ = child.kill();
        let _ = child.wait();
    }
    rt.child = None;
    rt.info = None;
}

#[tauri::command]
fn runtime_info(state: tauri::State<'_, RuntimeState>) -> Result<RuntimeInfo, String> {
    let mut rt = state.0.lock().map_err(|_| "runtime state poisoned".to_string())?;
    // Restart if the runtime died (e.g. killed externally) and the UI asks again via Retry.
    let dead = match rt.child.as_mut() { Some(c) => !matches!(c.try_wait(), Ok(None)), None => true };
    if dead {
        stop_runtime(&mut rt);
        match start_runtime() {
            Ok((child, info)) => { rt.child = Some(child); rt.info = Some(info); rt.error = None; }
            Err(e) => { rt.error = Some(e); }
        }
    }
    match (&rt.info, &rt.error) {
        (Some(info), _) => Ok(info.clone()),
        (None, Some(e)) => Err(e.clone()),
        _ => Err("runtime not started".into()),
    }
}

pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(RuntimeState(Mutex::new(Runtime::default())))
        .invoke_handler(tauri::generate_handler![runtime_info])
        .setup(|app| {
            // Start the runtime while the window loads; runtime_info picks up the result.
            let state = app.state::<RuntimeState>();
            let mut rt = state.0.lock().unwrap();
            match start_runtime() {
                Ok((child, info)) => { rt.child = Some(child); rt.info = Some(info); }
                Err(e) => { eprintln!("kodex: {e}"); rt.error = Some(e); }
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to build the Kodex desktop app");

    app.run(|handle, event| {
        if let RunEvent::Exit = event {
            if let Ok(mut rt) = handle.state::<RuntimeState>().0.lock() { stop_runtime(&mut rt); }
        }
    });
}
