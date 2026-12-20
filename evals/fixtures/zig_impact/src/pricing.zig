pub const PricingService = struct {
    pub fn rateFor(self: *PricingService, id: u32) u32 {
        return id * 2;
    }
};
