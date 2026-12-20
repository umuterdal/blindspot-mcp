class CheckoutService {
    let pricing = PricingService()
    func total() -> Int {
        return pricing.rateFor(id: 1)
    }
}
