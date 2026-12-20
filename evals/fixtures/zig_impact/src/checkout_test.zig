const checkout = @import("checkout.zig");

pub fn testRun() u32 {
    return checkout.run(null);
}
