
import razorpay

from decimal import Decimal, InvalidOperation

from django.conf import settings


def get_razorpay_client():
    key_id = getattr(settings, "RAZORPAY_KEY_ID", None)
    key_secret = getattr(settings, "RAZORPAY_KEY_SECRET", None)

    if not key_id or not key_secret:
        raise ValueError("Razorpay API keys are not configured.")

    return razorpay.Client(
        auth=(key_id, key_secret)
    )


def convert_to_paise(amount):
    """
    Convert INR to paise safely.
    """

    try:
        amount = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Invalid payment amount.")

    if not amount.is_finite():
        raise ValueError("Invalid payment amount.")

    if amount <= Decimal("0.00"):
        raise ValueError("Amount must be greater than zero.")

    paise_amount = amount * 100

    if paise_amount != paise_amount.to_integral_value():
        raise ValueError(
            "Amount cannot contain more than two decimal places."
        )

    return int(paise_amount)


def create_razorpay_order(amount, receipt):
    """
    Create a Razorpay order.
    """

    client = get_razorpay_client()

    amount_in_paise = convert_to_paise(amount)

    if not receipt:
        raise ValueError("A valid receipt is required.")

    data = {
        "amount": amount_in_paise,
        "currency": "INR",
        "receipt": str(receipt)[:40],
    }

    return client.order.create(data=data)


def verify_razorpay_signature(
    razorpay_order_id,
    razorpay_payment_id,
    razorpay_signature
):
    """
    Verify Razorpay payment signature.
    """

    if not all([
        razorpay_order_id,
        razorpay_payment_id,
        razorpay_signature,
    ]):
        raise ValueError("Missing Razorpay verification details.")

    client = get_razorpay_client()

    client.utility.verify_payment_signature({
        "razorpay_order_id": razorpay_order_id,
        "razorpay_payment_id": razorpay_payment_id,
        "razorpay_signature": razorpay_signature,
    })

    return True


def create_razorpay_refund(payment_id, amount):
    """
    Initiate a Razorpay refund.
    """

    if not payment_id:
        raise ValueError("Razorpay payment ID is required.")

    client = get_razorpay_client()

    amount_in_paise = convert_to_paise(amount)

    return client.payment.refund(
        payment_id,
        {
            "amount": amount_in_paise,
            "speed": "normal",
        }
    )


def fetch_razorpay_refund(refund_id):
    """
    Fetch the latest status of an existing Razorpay refund.
    This does not create a new refund.
    """

    if not refund_id:
        raise ValueError("Razorpay refund ID is required.")

    client = get_razorpay_client()

    return client.refund.fetch(refund_id)
