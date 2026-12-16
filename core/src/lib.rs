//! Pure decisions shared by the native LuoShift clients. ABI v1 transfers
//! fixed-width integers only. No OS calls, addresses, secrets or ownership cross it.
#![deny(unsafe_code)]
// Each unmangled name is unique to this library and part of the documented C ABI.
#[allow(unsafe_code)]
#[no_mangle]
pub extern "C" fn luoshift_abi_version() -> i32 {
    1
}

/// Schemes: 1 HTTP, 2 HTTPS, 3 SSH. Port -1 means omitted (not empty).
/// User: 0 absent, 1 valid username, 2 malformed. Password: 0 absent, 1 present.
/// Returns 0 valid, 1 scheme, 2 port, 3 credentials, 4 invalid flags.
#[allow(unsafe_code)]
#[no_mangle]
pub extern "C" fn luoshift_validate_target(
    scheme: i32,
    port: i32,
    user: i32,
    password: i32,
) -> i32 {
    if !(0..=2).contains(&user) || !(0..=1).contains(&password) {
        return 4;
    }
    if !(1..=3).contains(&scheme) {
        return 1;
    }
    if password != 0 || user == 2 || (user == 1 && scheme != 3) {
        return 3;
    }
    if port != -1 && !(1..=65535).contains(&port) {
        return 2;
    }
    0
}

/// Select the source of a probe requirement. Actual route identifiers stay local.
/// Reject unknown states rather than accidentally allowing an unconditional probe.
#[allow(unsafe_code)]
#[no_mangle]
pub extern "C" fn luoshift_probe_dependency(explicit: i32, matched: i32, loopback: i32) -> i32 {
    match (explicit, matched, loopback) {
        (1, 0..=1, 0..=1) => 1,
        (0, 1, 0..=1) => 2,
        (0, 0, 1) => 3,
        (0, 0, 0) => 4,
        _ => 0,
    }
}

/// A keep request never acquires ownership. Explicit requests stay managed
/// even when already satisfied, but must not trigger another sign-in.
/// Input: 0 keep, 1 off, 2 on. Output bits: target on, managed, change needed.
#[allow(unsafe_code)]
#[no_mangle]
pub extern "C" fn luoshift_switch_plan(request: i32, current: i32) -> i32 {
    if !(0..=1).contains(&current) || !(0..=2).contains(&request) {
        return -1;
    }
    if request == 0 {
        return current;
    }
    let target = request - 1;
    target | 2 | ((current ^ target) << 2)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn explicit_ownership_and_no_redundant_switches() {
        for (request, expected) in [(0, [0, 1]), (1, [2, 6]), (2, [7, 3])] {
            for current in 0..=1 {
                assert_eq!(
                    luoshift_switch_plan(request, current),
                    expected[current as usize]
                );
            }
        }
        assert_eq!(luoshift_switch_plan(3, 1), -1);
        assert_eq!(luoshift_switch_plan(0, -1), -1);
    }

    #[test]
    fn dependency_precedence() {
        for (bits, expected) in [4, 3, 2, 2, 1, 1, 1, 1].into_iter().enumerate() {
            let b = bits as i32;
            assert_eq!(
                luoshift_probe_dependency(b >> 2, b >> 1 & 1, b & 1),
                expected
            );
        }
    }

    #[test]
    fn unknown_flags_are_not_truthy() {
        for bad in [i32::MIN, -1, 2, i32::MAX] {
            assert_eq!(luoshift_probe_dependency(bad, 1, 1), 0);
            assert_eq!(luoshift_probe_dependency(1, bad, 1), 0);
            assert_eq!(luoshift_probe_dependency(1, 1, bad), 0);
            assert_eq!(luoshift_validate_target(3, 22, 0, bad), 4);
        }
        assert_eq!(luoshift_validate_target(3, 22, 3, 0), 4);
    }

    #[test]
    fn credential_policy() {
        for scheme in 1..=3 {
            assert_eq!(
                luoshift_validate_target(scheme, -1, 1, 0),
                if scheme == 3 { 0 } else { 3 }
            );
            assert_eq!(luoshift_validate_target(scheme, -1, 2, 0), 3);
            for user in 0..=2 {
                assert_eq!(luoshift_validate_target(scheme, -1, user, 1), 3);
            }
        }
    }

    #[test]
    fn port_boundaries_and_protocols() {
        for port in [i32::MIN, -2, 0, 65536, i32::MAX] {
            assert_eq!(luoshift_validate_target(1, port, 0, 0), 2);
        }
        for port in [-1, 1, 65535] {
            for scheme in 1..=3 {
                assert_eq!(luoshift_validate_target(scheme, port, 0, 0), 0);
            }
        }
        for scheme in [-1, 0, 4, i32::MAX] {
            assert_eq!(luoshift_validate_target(scheme, 443, 0, 0), 1);
        }
    }
}
