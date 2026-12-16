pub(crate) fn validate_target(scheme: i32, port: i32, user: i32, password: i32) -> i32 {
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
