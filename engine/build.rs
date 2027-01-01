//! Puts the DLLs of the speech library next to passport-engine.exe.

use std::path::{Path, PathBuf};

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    // OUT_DIR is target/<profile>/build/<crate>/out.
    let out = PathBuf::from(std::env::var_os("OUT_DIR").unwrap());
    let beside = out.ancestors().nth(3).unwrap();
    for key in ["DEP_TRANSCRIBE_CPP_RUNTIME_DIR", "DEP_TRANSCRIBE_CPP_MODULE_DIR"] {
        if let Some(folder) = std::env::var_os(key) {
            copy_dlls(Path::new(&folder), beside);
        }
    }
}

fn copy_dlls(from: &Path, to: &Path) {
    for entry in std::fs::read_dir(from).unwrap().flatten() {
        let path = entry.path();
        if path.extension().is_some_and(|kind| kind.eq_ignore_ascii_case("dll")) {
            std::fs::copy(&path, to.join(entry.file_name())).unwrap();
        }
    }
}
