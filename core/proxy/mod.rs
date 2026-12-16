//! A TUN in keep mode must not acquire ownership. Callers preserve an absent
//! controller setting as unknown and only pass known on/off states here.
use crate::profiles;

pub(crate) fn tun_plan(request: i32, current: i32) -> i32 {
    profiles::switch_plan(request, current)
}
