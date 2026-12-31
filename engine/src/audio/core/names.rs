//! Device-name matching rules from PROTOCOL.md. Pure logic, so it is tested without audio hardware.

use anyhow::{anyhow, Result};

/// Render endpoint the engine writes to. Every platform's virtual device uses this name (on Windows the
/// endpoint name is followed by the adapter name in parentheses, so matching is by substring).
pub const SINK_NAME: &str = "HushCore Sink";
/// Capture endpoint other apps read the processed voice from.
pub const MICROPHONE_NAME: &str = "HushCore Microphone";

/// Removes a trailing ` [host API]` suffix that the UI appends to device names.
pub fn strip_host_suffix(name: &str) -> &str {
    let trimmed = name.trim();
    if let Some(body) = trimmed.strip_suffix(']') {
        if let Some(idx) = body.rfind(" [") {
            return body[..idx].trim_end();
        }
    }
    trimmed
}

/// Index of the device matching `requested`: case-insensitive equality first, then substring.
/// An empty request matches nothing; the caller decides what "default" means.
///
/// Pass the request as the UI sent it. The exact name is tried before any ` [host API]` suffix is removed,
/// because a device's own name may end in brackets ("Line In [Front]").
pub fn match_device(requested: &str, names: &[String]) -> Option<usize> {
    for exact in [requested.trim(), strip_host_suffix(requested)] {
        let exact = exact.to_lowercase();
        if let Some(index) = names.iter().position(|n| !exact.is_empty() && n.trim().to_lowercase() == exact) {
            return Some(index);
        }
    }
    let want = strip_host_suffix(requested).to_lowercase();
    if want.is_empty() {
        return None;
    }
    let lowered: Vec<String> = names.iter().map(|n| strip_host_suffix(n).to_lowercase()).collect();
    lowered
        .iter()
        .position(|n| *n == want)
        .or_else(|| lowered.iter().position(|n| n.contains(&want)))
}

fn contains_ignore_case(name: &str, needle: &str) -> bool {
    name.to_lowercase().contains(&needle.to_lowercase())
}

/// True for HushCore's own virtual sink.
pub fn is_hushcore_sink(name: &str) -> bool {
    contains_ignore_case(name, SINK_NAME)
}

/// True for HushCore's own virtual microphone. The engine never captures from it by default, which
/// would feed its own output back into its input.
pub fn is_hushcore_microphone(name: &str) -> bool {
    contains_ignore_case(name, MICROPHONE_NAME)
}

/// Output picked when the request is empty: the HushCore sink if installed, else the default endpoint.
pub fn default_output_index(names: &[String], default_index: Option<usize>) -> Option<usize> {
    names.iter().position(|n| is_hushcore_sink(n)).or(default_index)
}

/// Why a monitor is refused when its device would be HushCore Sink.
pub const NO_MONITOR_OUTPUT: &str = "no monitor output available; choose headphones or speakers as the monitor device";

/// Output for the monitor: the named device, or the default endpoint when the request is empty. Never
/// HushCore Sink, because other apps would then receive the processed voice twice.
pub fn monitor_output_index(requested: &str, names: &[String], default_index: Option<usize>) -> Result<usize> {
    let wanted = strip_host_suffix(requested);
    let index = if wanted.is_empty() {
        default_index
    } else {
        Some(match_device(requested, names).ok_or_else(|| anyhow!("no output device matches \"{wanted}\""))?)
    };
    index.filter(|&i| names.get(i).is_some_and(|n| !is_hushcore_sink(n))).ok_or_else(|| anyhow!(NO_MONITOR_OUTPUT))
}

/// Input picked when the request is empty: the default endpoint, unless that is the HushCore
/// microphone (a feedback loop), in which case the first other input.
pub fn default_input_index(names: &[String], default_index: Option<usize>) -> Option<usize> {
    match default_index {
        Some(i) if names.get(i).is_some_and(|n| !is_hushcore_microphone(n)) => Some(i),
        _ => names.iter().position(|n| !is_hushcore_microphone(n)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn names(items: &[&str]) -> Vec<String> {
        items.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn strips_trailing_host_api_suffix_only() {
        assert_eq!(
            strip_host_suffix("Mikrofon (Realtek(R) Audio) [Windows WASAPI]"),
            "Mikrofon (Realtek(R) Audio)"
        );
        assert_eq!(strip_host_suffix("Speakers"), "Speakers");
        assert_eq!(strip_host_suffix("Odd [x] name"), "Odd [x] name");
        assert_eq!(strip_host_suffix("  Spaced [MME]  "), "Spaced");
    }

    #[test]
    fn equality_is_case_insensitive_and_beats_substring() {
        let list = names(&["Speakers (Realtek)", "Speakers"]);
        assert_eq!(match_device("speakers", &list), Some(1));
        assert_eq!(match_device("SPEAKERS (REALTEK) [Windows WASAPI]", &list), Some(0));
    }

    #[test]
    fn brackets_in_a_device_name_are_not_a_host_suffix() {
        let list = names(&["Line In [Rear]", "Line In [Front]", "Line In"]);
        assert_eq!(match_device("Line In [Front]", &list), Some(1));
        assert_eq!(match_device("line in [front] [Windows WASAPI]", &list), Some(1));
        assert_eq!(match_device("Line In", &list), Some(2));
    }

    #[test]
    fn falls_back_to_substring() {
        let list = names(&["Microphone Array (Intel)", "HushCore Microphone (HushCore Virtual Audio)"]);
        assert_eq!(match_device("hushcore microphone", &list), Some(1));
        assert_eq!(match_device("nope", &list), None);
    }

    #[test]
    fn empty_request_matches_nothing() {
        assert_eq!(match_device("   ", &names(&["A"])), None);
        assert_eq!(match_device(" [Windows WASAPI]", &names(&["A"])), None);
    }

    #[test]
    fn output_default_prefers_hushcore_sink() {
        let list = names(&["Speakers", "HushCore Sink (HushCore Virtual Audio)"]);
        assert_eq!(default_output_index(&list, Some(0)), Some(1));
        let plain = names(&["Speakers", "Headphones"]);
        assert_eq!(default_output_index(&plain, Some(1)), Some(1));
        assert_eq!(default_output_index(&plain, None), None);
    }

    #[test]
    fn monitor_never_plays_into_the_hushcore_sink() {
        let list = names(&["Speakers", "HushCore Sink (HushCore Virtual Audio)", "Headphones"]);
        assert_eq!(monitor_output_index("", &list, Some(0)).unwrap(), 0);
        assert_eq!(monitor_output_index("headphones [Windows WASAPI]", &list, Some(0)).unwrap(), 2);
        for (requested, default) in [("", Some(1)), ("", None), ("HushCore Sink", Some(0))] {
            let error = monitor_output_index(requested, &list, default).unwrap_err().to_string();
            assert_eq!(error, NO_MONITOR_OUTPUT, "{requested:?} with default {default:?}");
        }
        assert!(monitor_output_index("Gone", &list, Some(0)).unwrap_err().to_string().contains("Gone"));
    }

    #[test]
    fn input_default_never_picks_hushcore_microphone() {
        let list = names(&["HushCore Microphone (HushCore Virtual Audio)", "Mic (USB)"]);
        assert_eq!(default_input_index(&list, Some(0)), Some(1));
        assert_eq!(default_input_index(&list, Some(1)), Some(1));
        assert_eq!(default_input_index(&list, None), Some(1));
        assert_eq!(default_input_index(&names(&["HushCore Microphone"]), Some(0)), None);
    }
}
