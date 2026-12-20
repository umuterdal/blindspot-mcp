namespace Shop {
    public class Checkout {
        private PricingService _pricing = new PricingService();
        public decimal Run() {
            return _pricing.RateFor(1);
        }
    }
}
