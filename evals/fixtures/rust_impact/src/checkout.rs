use crate::pricing::Pricing;

pub fn pay(amount: f64) -> f64 {
    Pricing::rate_for(amount)
}
