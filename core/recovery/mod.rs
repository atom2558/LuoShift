//! The OS adapter filters observed or unowned VPNs before consulting this rule.
use crate::vpn;

pub(crate) fn should_restore_vpn(automatic: i32, original: i32, current: i32) -> i32 {
    if !matches!((automatic, original, current), (0..=1, 0..=1, 0..=1)) {
        return -1;
    }
    // An automatic reconnect can open a third-party sign-in prompt during exit.
    let reconnect_allowed = automatic == 0 || original == 0;
    i32::from(reconnect_allowed && vpn::needs_transition(original == 1, current == 1))
}

#[cfg(test)]
mod tests {
    use crate::luoshift_should_restore_vpn as restore;

    #[test]
    fn restoring_a_disconnected_vpn_requires_a_manual_request() {
        assert_eq!(restore(1, 1, 0), 0);
        assert_eq!(restore(0, 1, 0), 1);
    }

    #[test]
    fn release_owned_connections_without_disturbing_unchanged_ones() {
        for automatic in [0, 1] {
            assert_eq!(restore(automatic, 0, 1), 1);
            assert_eq!(restore(automatic, 0, 0), 0);
            assert_eq!(restore(automatic, 1, 1), 0);
        }
    }

    #[test]
    fn invalid_snapshot_flags_are_not_switch_requests() {
        for bad in [i32::MIN, -1, 2, i32::MAX] {
            assert_eq!(restore(bad, 0, 1), -1);
            assert_eq!(restore(0, bad, 0), -1);
            assert_eq!(restore(0, 1, bad), -1);
        }
    }
}
