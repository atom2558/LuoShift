//! The native adapter only passes managed VPNs after checking availability.
use crate::profiles;

pub(crate) fn plan(request: i32, current: i32) -> i32 {
    profiles::switch_plan(request, current)
}

/// Restoration is only relevant when the tunnel state differs from its snapshot.
pub(crate) fn needs_transition(original: bool, current: bool) -> bool {
    original != current
}
