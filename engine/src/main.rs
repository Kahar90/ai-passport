//! Passport's speech engine.
//!
//! Passport starts it, sends recorded speech to its stdin and reads the text from its stdout.
//! It has no window and no settings, opens no network connection and writes no file. It runs
//! on its own so that a graphics driver that crashes can't take Passport with it, and it ends
//! when Passport does.
//!
//! It began as the transcription worker of Handy (MIT, see LICENSE.txt).

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod protocol;

use protocol::{Device, Request, Response};
use std::fs::File;
use std::io::{self, BufReader, Write};
use std::path::Path;
use std::sync::mpsc;
use std::thread;
use transcribe_cpp::{Backend, DeviceType, Model, ModelOptions, Session};

fn main() {
    // Programs that lie over games, such as screen recorders, load themselves into everything
    // that uses Vulkan, and some of them crash it.
    if std::env::var_os("VK_LOADER_LAYERS_DISABLE").is_none() {
        std::env::set_var("VK_LOADER_LAYERS_DISABLE", "~implicit~");
    }
    std::process::exit(match run() {
        Ok(()) => 0,
        Err(error) => {
            eprintln!("passport-engine: {error}");
            1
        }
    });
}

fn run() -> io::Result<()> {
    // Before any native code runs: some of it prints to stdout.
    let mut output = take_stdout()?;
    let (sender, requests) = mpsc::channel();
    thread::spawn(move || listen(sender));

    transcribe_cpp::init_logging();
    let problem = transcribe_cpp::init_backends_default()
        .err()
        .map(|error| format!("no device can run a model: {error}"));
    let mut session: Option<Session> = None;

    while let Ok((request, sound)) = requests.recv() {
        let response = match request {
            Request::Hello {} => match &problem {
                Some(problem) => Response::Error(problem.clone()),
                None => Response::Hello { devices: devices() },
            },
            Request::Load { path, backend } => {
                session = None; // never two models in memory
                match load(&path, backend) {
                    Ok((loaded, response)) => {
                        session = Some(loaded);
                        response
                    }
                    Err(error) => Response::Error(error),
                }
            }
            Request::Run { options } => match session.as_mut() {
                Some(session) => match session.run(&sound, &options) {
                    Ok(transcript) => Response::Transcript(transcript),
                    Err(error) => Response::Error(error.to_string()),
                },
                None => Response::Error("no model loaded".to_string()),
            },
        };
        protocol::write(&mut output, &response)?;
    }
    Ok(())
}

/// Reads on a thread of its own, so that the engine ends with Passport even while it works.
fn listen(requests: mpsc::Sender<(Request, Vec<f32>)>) {
    let mut input = BufReader::new(io::stdin().lock());
    loop {
        match protocol::read(&mut input) {
            Ok(Some(message)) => {
                if requests.send(message).is_err() {
                    leave(1);
                }
            }
            Ok(None) => leave(0),
            Err(error) => {
                eprintln!("passport-engine: {error}");
                leave(1);
            }
        }
    }
}

/// Ends at once, without the clean-up of native code that a loaded model can upset.
fn leave(code: i32) -> ! {
    let _ = io::stderr().flush();
    // SAFETY: `_exit` only ends the process.
    unsafe { libc::_exit(code) }
}

fn is_gpu(device: &transcribe_cpp::Device) -> bool {
    matches!(device.device_type, DeviceType::Gpu | DeviceType::Igpu)
}

fn devices() -> Vec<Device> {
    transcribe_cpp::devices()
        .iter()
        .map(|device| Device {
            name: device.name.clone(),
            description: device.description.clone(),
            kind: device.kind.clone(),
            device_type: device.device_type,
        })
        .collect()
}

fn load(path: &Path, backend: Backend) -> Result<(Session, Response), String> {
    let model = Model::load_with(path, &ModelOptions { backend, device: None })
        .map_err(|error| format!("the model did not load: {error}"))?;
    let session = model.session().map_err(|error| error.to_string())?;
    let response = Response::Loaded {
        arch: model.arch(),
        backend: model.backend(),
        on_gpu: model.device().map(|device| is_gpu(&device)).unwrap_or(false),
    };
    Ok((session, response))
}

/// Keeps the real stdout for the answers, and sends what native code prints there to stderr.
fn take_stdout() -> io::Result<File> {
    use std::os::windows::io::FromRawHandle;
    // SAFETY: the duplicate belongs to the returned File for as long as the process runs.
    unsafe {
        let copy = libc::dup(1);
        if copy < 0 || libc::dup2(2, 1) < 0 {
            return Err(io::Error::last_os_error());
        }
        match libc::get_osfhandle(copy) {
            -1 => Err(io::Error::last_os_error()),
            handle => Ok(File::from_raw_handle(handle as _)),
        }
    }
}
