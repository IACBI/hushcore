//! The HushCore virtual pair on the PulseAudio protocol. A persistent PipeWire or PulseAudio config
//! provides it by name and it is reused. When it is absent and the engine is asked for the default
//! output, this process loads it on demand and unloads exactly those modules when it exits.

use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use anyhow::{bail, Context as _, Result};

use super::connection::{Node, Server, ServerInfo};
use super::devices::{is_microphone_node, is_sink_node};

pub const SINK_PULSE_NAME: &str = "hushcore_sink";
pub const MIC_PULSE_NAME: &str = "hushcore_mic";
const SINK_MODULE: &str = "module-null-sink";
// The description is a quoted proplist value: an unquoted space ends the value, and the server
// then keeps only the first word ("HushCore").
const SINK_ARGS: &str = r#"sink_name=hushcore_sink sink_properties="device.description=\"HushCore Sink\"""#;
const MIC_MODULE: &str = "module-remap-source";
/// Follows `master=<sink>.monitor`.
const MIC_ARGS: &str = r#"source_name=hushcore_mic source_properties="device.description=\"HushCore Microphone\"""#;
const APPEAR_TIMEOUT: Duration = Duration::from_secs(3);

/// Modules this process loaded. Only these are unloaded on exit, never a pair found by name.
static OWNED: Mutex<Owned> = Mutex::new(Owned { modules: Vec::new(), unanswered: Vec::new() });

struct Owned {
    /// Module indices, the sink's before the microphone's.
    modules: Vec<u32>,
    /// Devices whose load request got no answer in time. The server may have created them since.
    unanswered: Vec<&'static str>,
}

impl Owned {
    /// Takes over devices that appeared after an unanswered request and forgets modules that are gone.
    fn refresh(&mut self, sinks: &[Node], sources: &[Node]) {
        let modules = &mut self.modules;
        self.unanswered.retain(|name| {
            let owner = sinks.iter().chain(sources).find(|n| n.pulse_name == *name).and_then(|n| n.owner_module);
            modules.extend(owner);
            owner.is_none()
        });
        self.modules = still_ours(&self.modules, sinks, sources);
    }
}

/// Per-process lifetime of the backend. Dropping it (process exit, end of `serve`) unloads the
/// on-demand modules this process loaded.
pub struct PlatformInit;

impl PlatformInit {
    pub fn new() -> Result<Self> {
        Ok(Self)
    }
}

impl Drop for PlatformInit {
    fn drop(&mut self) {
        unload_owned();
    }
}

/// Unloads the modules this process loaded. Best effort: the server may already be gone.
fn unload_owned() {
    let Ok(mut owned) = OWNED.lock() else { return };
    if owned.modules.is_empty() && owned.unanswered.is_empty() {
        return;
    }
    let Ok(mut server) = Server::connect() else { return };
    let Ok((sinks, sources)) = nodes(&mut server) else { return };
    owned.refresh(&sinks, &sources);
    // The microphone goes first: it is built on the sink.
    for index in std::mem::take(&mut owned.modules).into_iter().rev() {
        let _ = server.unload_module(index);
    }
}

fn nodes(server: &mut Server) -> Result<(Vec<Node>, Vec<Node>)> {
    let info = server.server_info()?;
    Ok((server.sinks(&info)?, server.sources(&info)?))
}

/// The entries of `owned` that still provide a half of the pair, in the same order. A restarted server hands
/// out module indices from the start again, so an old index can belong to someone else's module.
fn still_ours(owned: &[u32], sinks: &[Node], sources: &[Node]) -> Vec<u32> {
    let ours = |nodes: &[Node], name: &str, index: u32| {
        nodes.iter().any(|n| n.pulse_name == name && n.owner_module == Some(index))
    };
    owned
        .iter()
        .copied()
        .filter(|&index| ours(sinks, SINK_PULSE_NAME, index) || ours(sources, MIC_PULSE_NAME, index))
        .collect()
}

/// True when the module at `index` was loaded by this process.
pub fn is_owned(index: Option<u32>) -> bool {
    match (index, OWNED.lock()) {
        (Some(index), Ok(owned)) => owned.modules.contains(&index),
        _ => false,
    }
}

/// Loads whichever half of the pair is missing and waits until both sinks and sources list it.
/// Returns true when this call loaded something.
pub fn ensure_pair(server: &mut Server, info: &ServerInfo) -> Result<bool> {
    let sinks = server.sinks(info)?;
    let sources = server.sources(info)?;
    if let Ok(mut owned) = OWNED.lock() {
        owned.refresh(&sinks, &sources);
    }
    let sink = sinks.iter().find(|n| is_sink_node(n)).map(|n| n.pulse_name.clone());
    let have_mic = sources.iter().any(is_microphone_node);
    if sink.is_some() && have_mic {
        return Ok(false);
    }
    // The remap source needs its master sink, so a missing sink is always loaded first.
    if sink.is_none() {
        load(server, SINK_PULSE_NAME, SINK_MODULE, SINK_ARGS).context("cannot create HushCore Sink")?;
    }
    if !have_mic {
        let master = sink.as_deref().unwrap_or(SINK_PULSE_NAME);
        let args = format!("master={master}.monitor {MIC_ARGS}");
        load(server, MIC_PULSE_NAME, MIC_MODULE, &args).context("cannot create HushCore Microphone")?;
    }
    wait_for_pair(server, info)?;
    Ok(true)
}

/// Loads the module that creates `device`, which must not exist yet, and records it as ours.
fn load(server: &mut Server, device: &'static str, module: &str, args: &str) -> Result<()> {
    let reply = server.load_module(module, args);
    if let Ok(mut owned) = OWNED.lock() {
        match &reply {
            Ok(index) => owned.modules.extend(*index),
            Err(_) => owned.unanswered.push(device),
        }
    }
    match reply? {
        Some(_) => Ok(()),
        None => bail!("the server refused to load {module} with \"{args}\""),
    }
}

fn wait_for_pair(server: &mut Server, info: &ServerInfo) -> Result<()> {
    let deadline = Instant::now() + APPEAR_TIMEOUT;
    loop {
        let sinks = server.sinks(info)?;
        let sources = server.sources(info)?;
        if sinks.iter().any(is_sink_node) && sources.iter().any(is_microphone_node) {
            return Ok(());
        }
        if Instant::now() >= deadline {
            bail!("HushCore Sink and Microphone did not appear within {} s", APPEAR_TIMEOUT.as_secs());
        }
        thread::sleep(Duration::from_millis(50));
    }
}

/// Which component provides the pair: `on-demand` when this process loaded the sink, else the server.
pub fn provider(info: &ServerInfo, sink: Option<&Node>) -> &'static str {
    if is_owned(sink.and_then(|n| n.owner_module)) {
        "on-demand"
    } else if info.server_name.to_ascii_lowercase().contains("pipewire") {
        "pipewire"
    } else {
        "pulseaudio"
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn node(pulse_name: &str, owner: u32) -> Node {
        Node {
            pulse_name: pulse_name.into(),
            description: pulse_name.into(),
            rate: 48_000,
            owner_module: Some(owner),
            is_monitor: false,
            is_default: false,
        }
    }

    #[test]
    fn only_modules_that_still_provide_the_pair_are_unloaded() {
        // 5 and 6 were loaded before the server restarted; now 5 is the sound card and 6 is gone.
        let sinks = [node("alsa_output.pci", 5), node(SINK_PULSE_NAME, 12)];
        let sources = [node("alsa_input.pci", 5), node(MIC_PULSE_NAME, 13)];
        assert_eq!(still_ours(&[5, 6, 12, 13], &sinks, &sources), [12, 13]);
        // A pair that a persistent config provides is not ours either.
        assert!(still_ours(&[5, 6], &sinks, &sources).is_empty());
    }

    #[test]
    fn a_module_loaded_after_its_request_timed_out_is_taken_over() {
        let mut owned = Owned { modules: Vec::new(), unanswered: vec![SINK_PULSE_NAME] };
        owned.refresh(&[node("alsa_output.pci", 5)], &[]);
        assert!(owned.modules.is_empty());
        assert_eq!(owned.unanswered, [SINK_PULSE_NAME]);
        // The microphone was not requested, so the one that exists belongs to somebody else.
        owned.refresh(&[node(SINK_PULSE_NAME, 12)], &[node(MIC_PULSE_NAME, 13)]);
        assert_eq!(owned.modules, [12]);
        assert!(owned.unanswered.is_empty());
    }
}
