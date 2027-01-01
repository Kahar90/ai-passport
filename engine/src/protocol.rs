//! What Passport and the engine say to each other.
//!
//! Every [`Request`] gets one [`Response`]. A message is
//! `[u32 json length][json][u32 sound length][sound]`, with little-endian numbers and the
//! sound as 16 kHz mono f32. The other side is `bridge/worker.py`.

use serde::{Deserialize, Serialize};
use std::io::{self, Read, Write};
use std::path::PathBuf;
use transcribe_cpp::{Backend, DeviceType, RunOptions, Transcript};

/// A damaged length must not reserve gigabytes. An hour of sound is about 230 MB.
const MAX_BYTES: usize = 1 << 30;

#[derive(Deserialize)]
pub enum Request {
    Hello {},
    Load { path: PathBuf, backend: Backend },
    /// The sound follows.
    Run { options: RunOptions },
}

#[derive(Serialize)]
pub enum Response {
    Hello { devices: Vec<Device> },
    Loaded { arch: String, backend: String, on_gpu: bool },
    Transcript(Transcript),
    Error(String),
}

#[derive(Serialize)]
pub struct Device {
    pub name: String,
    pub description: String,
    pub kind: String,
    pub device_type: DeviceType,
}

pub fn write(to: &mut impl Write, response: &Response) -> io::Result<()> {
    let json = serde_json::to_vec(response).map_err(io::Error::other)?;
    if json.len() > MAX_BYTES {
        return Err(io::Error::other("answer too large"));
    }
    to.write_all(&(json.len() as u32).to_le_bytes())?;
    to.write_all(&json)?;
    to.write_all(&0u32.to_le_bytes())?;
    to.flush()
}

/// `None` when Passport closed the connection between two messages.
pub fn read(from: &mut impl Read) -> io::Result<Option<(Request, Vec<f32>)>> {
    let mut first = [0u8; 1];
    if from.read(&mut first)? == 0 {
        return Ok(None);
    }
    let mut rest = [0u8; 3];
    from.read_exact(&mut rest)?;
    let json = body(from, [first[0], rest[0], rest[1], rest[2]])?;
    let request = serde_json::from_slice(&json).map_err(io::Error::other)?;
    let mut length = [0u8; 4];
    from.read_exact(&mut length)?;
    let sound = body(from, length)?;
    if sound.len() % 4 != 0 {
        return Err(io::Error::other("sound is cut off"));
    }
    let samples = sound
        .chunks_exact(4)
        .map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]]))
        .collect();
    Ok(Some((request, samples)))
}

fn body(from: &mut impl Read, length: [u8; 4]) -> io::Result<Vec<u8>> {
    let length = u32::from_le_bytes(length) as usize;
    if length > MAX_BYTES {
        return Err(io::Error::other("message too large"));
    }
    let mut bytes = vec![0u8; length];
    from.read_exact(&mut bytes)?;
    Ok(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn message(json: &str, sound: &[f32]) -> Vec<u8> {
        let mut bytes = (json.len() as u32).to_le_bytes().to_vec();
        bytes.extend(json.as_bytes());
        bytes.extend((sound.len() as u32 * 4).to_le_bytes());
        sound.iter().for_each(|s| bytes.extend(s.to_le_bytes()));
        bytes
    }

    #[test]
    fn a_request_arrives_with_its_sound() {
        let bytes = message(r#"{"Load":{"path":"C:\\m.gguf","backend":"Auto"}}"#, &[0.5, -1.0]);
        let (request, sound) = read(&mut bytes.as_slice()).unwrap().unwrap();
        assert!(matches!(request, Request::Load { .. }));
        assert_eq!(sound, [0.5, -1.0]);
    }

    #[test]
    fn a_closed_connection_is_the_end_and_a_cut_one_is_an_error() {
        assert!(read(&mut [].as_slice()).unwrap().is_none());
        let bytes = message(r#"{"Hello":{}}"#, &[0.5]);
        for cut in [1, 3, 6, bytes.len() - 1] {
            assert!(read(&mut &bytes[..cut]).is_err(), "cut at {cut}");
        }
    }

    #[test]
    fn a_damaged_length_is_refused() {
        assert!(read(&mut [0xff; 8].as_slice()).is_err());
    }
}
