use crate::checkout::pay;

#[test]
fn test_pay() {
    assert_eq!(pay(100.0), 20.0);
}
