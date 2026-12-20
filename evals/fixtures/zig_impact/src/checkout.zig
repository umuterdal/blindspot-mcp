const p = @import("pricing.zig");
const PricingService = p.PricingService;

pub fn run(svc: *PricingService) u32 {
    return svc.rateFor(1);
}
