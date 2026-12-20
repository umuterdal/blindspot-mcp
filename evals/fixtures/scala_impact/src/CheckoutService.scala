class CheckoutService {
  def total(): Int = {
    val p = new PricingService
    p.rateFor(1)
  }
}
