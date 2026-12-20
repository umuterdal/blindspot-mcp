require_relative '../app/controllers/checkout_controller'

class CheckoutControllerTest
  def test_pay
    controller = CheckoutController.new
    assert_equal 20, controller.pay(100)
  end
end
