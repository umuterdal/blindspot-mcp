#include "pricing.hpp"

double checkoutTotal(int tier) {
    PricingService pricing;
    return pricing.rateFor(tier);
}
