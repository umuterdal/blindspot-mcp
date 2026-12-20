#include "pricing.hpp"

double PricingService::rateFor(int tier) const {
    return tier * 1.25;
}
