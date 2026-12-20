require_relative '../services/pricing_service'

class CheckoutController
  def pay(amount)
    svc = PricingService.new
    svc.rate_for(amount)
  end
end
