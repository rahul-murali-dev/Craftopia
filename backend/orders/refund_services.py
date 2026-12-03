
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError

from .models import Payment, Refund
from .razorpay_service import (
    create_razorpay_refund,
    fetch_razorpay_refund,
)


CENT = Decimal("0.01")


def money(value):
    return Decimal(str(value)).quantize(
        CENT,
        rounding=ROUND_HALF_UP
    )


def get_refundable_balance(payment):
    reserved_amount = sum(
        (
            money(refund.amount)
            for refund in payment.refunds.filter(
                status__in=[
                    Refund.Status.PENDING,
                    Refund.Status.PROCESSING,
                    Refund.Status.PROCESSED,
                ]
            )
        ),
        Decimal("0.00")
    )

    return money(money(payment.amount) - reserved_amount)


def create_refund_record(
    payment_id,
    amount,
    refund_type,
    reason="",
    order_item=None,
    initiated_by=None,
):
    amount = money(amount)

    if amount <= 0:
        raise ValidationError(
            "Refund amount must be greater than zero."
        )

    with transaction.atomic():

        payment = Payment.objects.select_for_update().get(
            id=payment_id
        )

        if payment.status not in [
            Payment.Status.SUCCESS,
            Payment.Status.REFUND_PENDING,
            Payment.Status.REFUND_FAILED,
        ]:
            raise ValidationError(
                "This payment is not eligible for a refund."
            )

        if payment.payment_method != Payment.Method.RAZORPAY:
            raise ValidationError(
                "This service supports Razorpay payments only."
            )

        if not payment.razorpay_payment_id:
            raise ValidationError(
                "Razorpay payment ID is missing."
            )

        balance = get_refundable_balance(payment)

        if amount > balance:
            raise ValidationError(
                f"Refund amount exceeds refundable balance: {balance}"
            )

        refund = Refund.objects.create(
            order=payment.order,
            order_item=order_item,
            payment=payment,
            refund_type=refund_type,
            amount=amount,
            reason=reason,
            initiated_by=initiated_by,
            status=Refund.Status.PENDING,
        )

        payment.status = Payment.Status.REFUND_PENDING
        payment.save(
            update_fields=[
                "status",
                "updated_at",
            ]
        )

    return refund


def update_payment_refund_status(payment):

    refunds = payment.refunds.all()

    has_pending = refunds.filter(
        status__in=[
            Refund.Status.PENDING,
            Refund.Status.PROCESSING,
        ]
    ).exists()

    has_failed = refunds.filter(
        status=Refund.Status.FAILED
    ).exists()

    processed_amount = sum(
        (
            money(refund.amount)
            for refund in refunds.filter(
                status=Refund.Status.PROCESSED
            )
        ),
        Decimal("0.00")
    )

    total_amount = money(payment.amount)

    if processed_amount >= total_amount:
        payment.status = Payment.Status.REFUNDED

    elif has_pending:
        payment.status = Payment.Status.REFUND_PENDING

    elif processed_amount > 0:
        payment.status = Payment.Status.PARTIALLY_REFUNDED

    elif has_failed:
        payment.status = Payment.Status.REFUND_FAILED

    else:
        payment.status = Payment.Status.SUCCESS

    payment.save(
        update_fields=[
            "status",
            "updated_at",
        ]
    )

def initiate_razorpay_refund(refund_id):

    with transaction.atomic():

        refund = Refund.objects.select_for_update().select_related(
            "payment"
        ).get(id=refund_id)

        if refund.status != Refund.Status.PENDING:
            raise ValidationError(
                "This refund is not available for processing."
            )

        if refund.payment.payment_method != Payment.Method.RAZORPAY:
            raise ValidationError(
                "This is not a Razorpay payment."
            )

        if not refund.payment.razorpay_payment_id:
            raise ValidationError(
                "Razorpay payment ID is missing."
            )

        refund.status = Refund.Status.PROCESSING
        refund.save(
            update_fields=[
                "status",
                "updated_at",
            ]
        )

        payment_id = refund.payment.razorpay_payment_id
        amount = money(refund.amount)

    try:
        response = create_razorpay_refund(
            payment_id,
            amount
        )

    except Exception as exc:

        # API outcome is uncertain.
        # Do not mark FAILED without verifying Razorpay.
        with transaction.atomic():

            refund = Refund.objects.select_for_update().select_related(
                "payment"
            ).get(id=refund_id)

            refund.status = Refund.Status.PROCESSING
            refund.failure_reason = (
                f"Razorpay outcome requires verification: {str(exc)}"
            )

            refund.save(
                update_fields=[
                    "status",
                    "failure_reason",
                    "updated_at",
                ]
            )

            update_payment_refund_status(refund.payment)

        raise

    with transaction.atomic():

        refund = Refund.objects.select_for_update().select_related(
            "payment"
        ).get(id=refund_id)

        provider_status = str(
            response.get("status", "")
        ).lower()

        provider_refund_id = response.get("id")

        if provider_refund_id:
            refund.razorpay_refund_id = provider_refund_id

        if provider_status == "processed":

            refund.status = Refund.Status.PROCESSED
            refund.processed_at = timezone.now()
            refund.failure_reason = ""

        elif provider_status == "failed":

            refund.status = Refund.Status.FAILED
            refund.failure_reason = (
                response.get("error_description")
                or "Razorpay reported that the refund failed."
            )

        else:

            # Pending, processing, unknown status,
            # or missing confirmation must not be retried.
            refund.status = Refund.Status.PROCESSING

            if not provider_refund_id:
                refund.failure_reason = (
                    "Razorpay refund ID is missing. "
                    "Manual verification required."
                )
            else:
                refund.failure_reason = ""

        refund.save()

        update_payment_refund_status(refund.payment)

    return response


def refresh_razorpay_refund(refund_id):

    # First, get the existing Razorpay refund ID.
    refund = Refund.objects.select_related(
        "payment"
    ).get(id=refund_id)

    if refund.payment.payment_method != Payment.Method.RAZORPAY:
        raise ValidationError(
            "This is not a Razorpay payment."
        )

    if not refund.razorpay_refund_id:
        raise ValidationError(
            "Razorpay refund ID is missing. "
            "Cannot refresh this refund status."
        )

    if refund.status != Refund.Status.PROCESSING:
        raise ValidationError(
            "Only processing refunds can be refreshed."
        )

    razorpay_refund_id = refund.razorpay_refund_id

    # Fetch the existing refund from Razorpay.
    # This does not create another refund.
    try:
        response = fetch_razorpay_refund(
            razorpay_refund_id
        )

    except Exception as exc:
        raise ValidationError(
            f"Unable to fetch refund status from Razorpay: {str(exc)}"
        )

    provider_status = str(
        response.get("status", "")
    ).lower()

    # Update local database using the latest provider status.
    with transaction.atomic():

        refund = Refund.objects.select_for_update().select_related(
            "payment"
        ).get(id=refund_id)

        payment = Payment.objects.select_for_update().get(
            id=refund.payment_id
        )

        # Do not overwrite a status already updated by another process.
        if refund.status != Refund.Status.PROCESSING:
            return response

        if provider_status == "processed":

            refund.status = Refund.Status.PROCESSED
            refund.processed_at = timezone.now()
            refund.failure_reason = ""

        elif provider_status == "failed":

            refund.status = Refund.Status.FAILED
            refund.failure_reason = (
                response.get("error_description")
                or "Razorpay reported that the refund failed."
            )

        elif provider_status in ["pending", "processing"]:

            refund.status = Refund.Status.PROCESSING
            refund.failure_reason = ""

        else:

            # Unknown provider status: keep it processing.
            refund.status = Refund.Status.PROCESSING
            refund.failure_reason = (
                f"Unrecognized Razorpay refund status: "
                f"{provider_status or 'empty'}"
            )

        refund.save(
            update_fields=[
                "status",
                "processed_at",
                "failure_reason",
                "updated_at",
            ]
        )

        update_payment_refund_status(payment)

    return response
