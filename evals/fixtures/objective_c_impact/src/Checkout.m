#import "Pricing.h"

@implementation CheckoutController

- (double)totalFor:(int)tier {
    PricingService *pricing = [PricingService new];
    return [pricing rateFor:tier];
}

@end
