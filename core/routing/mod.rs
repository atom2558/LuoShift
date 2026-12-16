pub(crate) fn probe_dependency(explicit: i32, matched: i32, loopback: i32) -> i32 {
    match (explicit, matched, loopback) {
        (1, 0..=1, 0..=1) => 1,
        (0, 1, 0..=1) => 2,
        (0, 0, 1) => 3,
        (0, 0, 0) => 4,
        _ => 0,
    }
}
