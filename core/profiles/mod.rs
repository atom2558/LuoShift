pub(crate) fn switch_plan(request: i32, current: i32) -> i32 {
    if !(0..=1).contains(&current) || !(0..=2).contains(&request) {
        return -1;
    }
    if request == 0 {
        return current;
    }
    let target = request - 1;
    target | 2 | ((current ^ target) << 2)
}
