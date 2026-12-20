pub struct Pricing;

impl Pricing {
    pub fn rate_for(amount: f64) -> f64 {
        amount * 0.2
    }
}
