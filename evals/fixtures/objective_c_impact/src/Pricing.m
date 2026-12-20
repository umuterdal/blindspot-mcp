#import "Pricing.h"

@implementation PricingService

- (double)rateFor:(int)tier {
    return tier * 1.25;
}

@end
