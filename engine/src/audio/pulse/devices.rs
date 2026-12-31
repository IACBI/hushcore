//! Device selection over the server's sink and source lists. Pure logic: no server is needed to test it.

use anyhow::{anyhow, bail, Result};

use super::connection::Node;
use super::modules::{MIC_PULSE_NAME, SINK_PULSE_NAME};
use crate::audio::core::names::{
    is_hushcore_microphone, is_hushcore_sink, match_device, strip_host_suffix, NO_MONITOR_OUTPUT,
};
use crate::audio::core::DeviceSummary;

/// Minimum period the engine uses on this backend (see `streams::CAPTURE_PERIOD_MS`).
pub const MIN_PERIOD_MS: f32 = 5.0;

/// HushCore's virtual sink, by pulse name or by the description a persistent config gave it.
pub fn is_sink_node(node: &Node) -> bool {
    !node.is_monitor && (node.pulse_name == SINK_PULSE_NAME || is_hushcore_sink(&node.description))
}

/// HushCore's virtual microphone.
pub fn is_microphone_node(node: &Node) -> bool {
    !node.is_monitor && (node.pulse_name == MIC_PULSE_NAME || is_hushcore_microphone(&node.description))
}

/// Sources that carry the engine's own output: the virtual microphone and the monitor of the sink it is fed
/// from ("Monitor of HushCore Sink"). Capturing either is a feedback loop.
fn is_own_output(node: &Node) -> bool {
    is_microphone_node(node)
        || node.is_monitor
            && (node.pulse_name.strip_suffix(".monitor") == Some(SINK_PULSE_NAME) || is_hushcore_sink(&node.description))
}

/// Inputs as the UI lists them: non-monitor sources, by description.
pub fn input_summaries(sources: &[Node]) -> Vec<DeviceSummary> {
    sources.iter().filter(|n| !n.is_monitor).map(summary).collect()
}

/// Outputs as the UI lists them: every sink, by description.
pub fn output_summaries(sinks: &[Node]) -> Vec<DeviceSummary> {
    sinks.iter().map(summary).collect()
}

fn summary(node: &Node) -> DeviceSummary {
    DeviceSummary {
        name: node.description.clone(),
        is_default: node.is_default,
        min_period_ms: MIN_PERIOD_MS,
        sample_rate: node.rate,
    }
}

/// Picks the output for `requested`. An empty request means HushCore's sink when installed (only when
/// `prefer_virtual`), else the server default. A non-empty request matches the exact pulse name first,
/// then the UI name the same way the other backends do.
pub fn resolve_output<'a>(sinks: &'a [Node], requested: &str, prefer_virtual: bool) -> Result<&'a Node> {
    let wanted = strip_host_suffix(requested);
    let descriptions: Vec<String> = sinks.iter().map(|n| n.description.clone()).collect();
    if wanted.is_empty() {
        let default_index = sinks.iter().position(|n| n.is_default);
        let virtual_index = if prefer_virtual { sinks.iter().position(is_sink_node) } else { None };
        let index = virtual_index.or(default_index);
        return index.map(|i| &sinks[i]).ok_or_else(|| anyhow!("no default output device"));
    }
    if let Some(node) = sinks.iter().find(|n| n.pulse_name == wanted) {
        return Ok(node);
    }
    match_device(requested, &descriptions)
        .map(|i| &sinks[i])
        .ok_or_else(|| anyhow!("no output device matches \"{wanted}\""))
}

/// Picks the monitor's output: the named sink, or the server default when the request is empty. Never
/// HushCore's sink, because other apps would then receive the processed voice twice.
pub fn resolve_monitor<'a>(sinks: &'a [Node], requested: &str) -> Result<&'a Node> {
    if strip_host_suffix(requested).is_empty() && !sinks.iter().any(|n| n.is_default) {
        bail!(NO_MONITOR_OUTPUT);
    }
    let node = resolve_output(sinks, requested, false)?;
    if is_sink_node(node) {
        bail!(NO_MONITOR_OUTPUT);
    }
    Ok(node)
}

/// Picks the input for `requested`. An empty request means the server default source, unless that is
/// HushCore's microphone (a feedback loop), then the first other real source. Monitor sources are never
/// chosen by an empty request unless the user made one the default. A non-empty request matches the
/// exact pulse name, then the UI name among real sources, then an exact monitor name or description.
/// The engine's own output is refused either way (see `is_own_output`).
pub fn resolve_input<'a>(sources: &'a [Node], requested: &str) -> Result<&'a Node> {
    let wanted = strip_host_suffix(requested);
    if wanted.is_empty() {
        let mut usable = sources.iter().filter(|n| !is_own_output(n));
        return usable
            .clone()
            .find(|n| n.is_default)
            .or_else(|| usable.find(|n| !n.is_monitor))
            .ok_or_else(|| anyhow!("no usable input device (HushCore Microphone is never captured)"));
    }
    let node = find_input(sources, requested, wanted).ok_or_else(|| anyhow!("no input device matches \"{wanted}\""))?;
    if is_own_output(node) {
        bail!("\"{}\" is HushCore's own output; choose a physical microphone", node.description);
    }
    Ok(node)
}

fn find_input<'a>(sources: &'a [Node], requested: &str, wanted: &str) -> Option<&'a Node> {
    if let Some(node) = sources.iter().find(|n| n.pulse_name == wanted) {
        return Some(node);
    }
    let real: Vec<&Node> = sources.iter().filter(|n| !n.is_monitor).collect();
    let descriptions: Vec<String> = real.iter().map(|n| n.description.clone()).collect();
    if let Some(i) = match_device(requested, &descriptions) {
        return Some(real[i]);
    }
    sources
        .iter()
        .filter(|n| n.is_monitor)
        .find(|n| n.pulse_name.eq_ignore_ascii_case(wanted) || n.description.eq_ignore_ascii_case(wanted))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn node(pulse: &str, desc: &str, default: bool, monitor: bool) -> Node {
        Node {
            pulse_name: pulse.into(),
            description: desc.into(),
            rate: 48_000,
            owner_module: None,
            is_monitor: monitor,
            is_default: default,
        }
    }

    #[test]
    fn empty_output_prefers_the_hushcore_sink() {
        let sinks = [node("alsa", "Speakers", true, false), node("hushcore_sink", "HushCore Sink", false, false)];
        assert_eq!(resolve_output(&sinks, "", true).unwrap().pulse_name, "hushcore_sink");
        assert_eq!(resolve_output(&sinks, "", false).unwrap().pulse_name, "alsa");
    }

    #[test]
    fn output_accepts_pulse_name_then_description() {
        let sinks = [node("alsa", "Speakers", true, false), node("hushcore_sink", "HushCore Sink", false, false)];
        assert_eq!(resolve_output(&sinks, "hushcore_sink", false).unwrap().pulse_name, "hushcore_sink");
        assert_eq!(resolve_output(&sinks, "speakers [Linux PulseAudio]", false).unwrap().pulse_name, "alsa");
        assert!(resolve_output(&sinks, "nope", false).is_err());
    }

    #[test]
    fn empty_input_never_captures_the_hushcore_microphone() {
        let sources = [
            node("hushcore_mic", "HushCore Microphone", true, false),
            node("mic", "USB Mic", false, false),
        ];
        assert_eq!(resolve_input(&sources, "").unwrap().pulse_name, "mic");
    }

    #[test]
    fn empty_input_uses_a_monitor_only_when_it_is_the_default() {
        let sources = [node("real", "Built-in", false, false), node("fake.monitor", "Monitor of fake", true, true)];
        assert_eq!(resolve_input(&sources, "").unwrap().pulse_name, "fake.monitor");
        let plain = [node("real", "Built-in", true, false), node("fake.monitor", "Monitor of fake", false, true)];
        assert_eq!(resolve_input(&plain, "").unwrap().pulse_name, "real");
    }

    #[test]
    fn explicit_monitor_request_resolves_by_exact_name_or_description() {
        let sources = [node("real", "Built-in", true, false), node("fake.monitor", "Monitor of fake", false, true)];
        assert_eq!(resolve_input(&sources, "fake.monitor").unwrap().pulse_name, "fake.monitor");
        assert_eq!(resolve_input(&sources, "monitor of fake").unwrap().pulse_name, "fake.monitor");
        assert!(resolve_input(&sources, "fake").is_err());
    }

    #[test]
    fn monitor_never_plays_into_the_hushcore_sink() {
        let mut sinks = [node("alsa", "Speakers", true, false), node("hushcore_sink", "HushCore Sink", false, false)];
        assert_eq!(resolve_monitor(&sinks, "").unwrap().pulse_name, "alsa");
        assert_eq!(resolve_monitor(&sinks, "speakers").unwrap().pulse_name, "alsa");
        for own in ["hushcore_sink", "HushCore Sink [Linux PulseAudio]"] {
            assert_eq!(resolve_monitor(&sinks, own).unwrap_err().to_string(), NO_MONITOR_OUTPUT);
        }
        sinks[0].is_default = false;
        assert_eq!(resolve_monitor(&sinks, "").unwrap_err().to_string(), NO_MONITOR_OUTPUT);
        sinks[1].is_default = true;
        assert_eq!(resolve_monitor(&sinks, "").unwrap_err().to_string(), NO_MONITOR_OUTPUT);
    }

    #[test]
    fn the_engine_never_captures_its_own_output() {
        let sources = [
            node("mic", "USB Mic", false, false),
            node("hushcore_sink.monitor", "Monitor of HushCore Sink", true, true),
            node("hushcore_mic", "HushCore Microphone", false, false),
        ];
        // By default, even when the server's default source is the sink's monitor.
        assert_eq!(resolve_input(&sources, "").unwrap().pulse_name, "mic");
        for own in [
            "hushcore_mic",
            "HushCore Microphone",
            "hushcore microphone [Linux PulseAudio]",
            "hushcore_sink.monitor",
            "Monitor of HushCore Sink",
        ] {
            let error = resolve_input(&sources, own).expect_err(own).to_string();
            assert!(error.contains("own output"), "{own}: {error}");
        }
        assert!(resolve_input(&sources[1..], "").is_err());
    }

    #[test]
    fn input_summaries_hide_monitors() {
        let sources = [node("real", "Built-in", true, false), node("fake.monitor", "Monitor of fake", false, true)];
        let list = input_summaries(&sources);
        assert_eq!(list.len(), 1);
        assert_eq!(list[0].name, "Built-in");
        assert!(list[0].is_default);
    }
}
