#import "Checkout.h"

@implementation CheckoutTests

- (void)testTotal {
    CheckoutController *c = [CheckoutController new];
    [c totalFor:2];
}

@end
