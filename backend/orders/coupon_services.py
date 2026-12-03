
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import Coupon, CouponUsage


def validate_and_calculate_coupon(
    coupon_code,
    user,
    eligible_subtotal,
    lock=False
):
    """
    Validate a coupon and calculate its discount.

    Use lock=True inside transaction.atomic() during checkout.
    """

    if not coupon_code or not str(coupon_code).strip():
        raise ValidationError({
            "coupon_code": "Please enter a coupon code."
        })

    try:
        eligible_subtotal = Decimal(str(eligible_subtotal))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({
            "coupon_code": "Invalid order subtotal."
        })

    if not eligible_subtotal.is_finite() or eligible_subtotal <= 0:
        raise ValidationError({
            "coupon_code": "Eligible order subtotal must be greater than zero."
        })

    code_clean = str(coupon_code).strip().upper()

    coupon_qs = Coupon.objects.all()

    if lock:
        coupon_qs = coupon_qs.select_for_update()

    try:
        coupon = coupon_qs.get(
            code__iexact=code_clean,
            is_deleted=False
        )
    except Coupon.DoesNotExist:
        raise ValidationError({
            "coupon_code": "Invalid coupon code."
        })

    now = timezone.now()

    if not coupon.is_active:
        raise ValidationError({
            "coupon_code": "This coupon is currently inactive."
        })

    if now < coupon.start_date:
        raise ValidationError({
            "coupon_code": "This coupon is not valid yet."
        })

    if now >= coupon.expiry_date:
        raise ValidationError({
            "coupon_code": "This coupon has expired."
        })

    if eligible_subtotal < coupon.min_order_amount:
        raise ValidationError({
            "coupon_code": (
                f"Minimum order amount of "
                f"₹{coupon.min_order_amount:.2f} is required."
            )
        })

    total_usage = CouponUsage.objects.filter(
        coupon=coupon
    ).count()

    if (
        coupon.max_total_usage is not None
        and total_usage >= coupon.max_total_usage
    ):
        raise ValidationError({
            "coupon_code": (
                "This coupon has reached its maximum usage limit."
            )
        })

    if user and user.is_authenticated:
        user_usage = CouponUsage.objects.filter(
            coupon=coupon,
            user=user
        ).count()

        if user_usage >= coupon.max_usage_per_customer:
            if coupon.max_usage_per_customer == 1:
                message = "You have already used this coupon."
            else:
                message = (
                    "You have reached the maximum usage limit "
                    f"({coupon.max_usage_per_customer})."
                )

            raise ValidationError({
                "coupon_code": message
            })

    if coupon.discount_type == Coupon.DiscountType.PERCENTAGE:
        raw_discount = (
            eligible_subtotal * coupon.discount_value
        ) / Decimal("100")

        if coupon.max_discount_amount is not None:
            raw_discount = min(
                raw_discount,
                coupon.max_discount_amount
            )

        discount_amount = raw_discount

    elif coupon.discount_type == Coupon.DiscountType.FIXED:
        discount_amount = min(
            coupon.discount_value,
            eligible_subtotal
        )

    else:
        raise ValidationError({
            "coupon_code": "Unsupported coupon discount type."
        })

    discount_amount = discount_amount.quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP
    )

    discount_amount = min(
        discount_amount,
        eligible_subtotal
    )

    discount_amount = max(
        Decimal("0.00"),
        discount_amount
    )

    new_subtotal = (
        eligible_subtotal - discount_amount
    ).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP
    )

    return {
        "coupon": coupon,
        "coupon_code": coupon.code,
        "discount_type": coupon.discount_type,
        "discount_value": coupon.discount_value,
        "discount_amount": discount_amount,
        "eligible_subtotal": eligible_subtotal,
        "new_subtotal": new_subtotal,
    }


@transaction.atomic
def record_coupon_redemption(order, coupon, discount_amount):
    """
    Record a coupon redemption exactly once.

    Rechecks usage limits while holding the coupon row lock.
    """

    if not order or not coupon:
        return None

    locked_coupon = Coupon.objects.select_for_update().get(
        id=coupon.id
    )

    existing_usage = CouponUsage.objects.filter(
        coupon=locked_coupon,
        order=order
    ).first()

    if existing_usage:
        return existing_usage

    now = timezone.now()

    if (
        locked_coupon.is_deleted
        or not locked_coupon.is_active
        or now < locked_coupon.start_date
        or now >= locked_coupon.expiry_date
    ):
        raise ValidationError({
            "coupon_code": "This coupon is no longer available."
        })

    total_usage = CouponUsage.objects.filter(
        coupon=locked_coupon
    ).count()

    if (
        locked_coupon.max_total_usage is not None
        and total_usage >= locked_coupon.max_total_usage
    ):
        raise ValidationError({
            "coupon_code": "This coupon has reached its maximum usage limit."
        })

    user_usage = CouponUsage.objects.filter(
        coupon=locked_coupon,
        user=order.user
    ).count()

    if user_usage >= locked_coupon.max_usage_per_customer:
        raise ValidationError({
            "coupon_code": "You have reached the coupon usage limit."
        })

    discount_amount = Decimal(str(discount_amount)).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP
    )

    if discount_amount <= 0:
        raise ValidationError({
            "coupon_code": "Invalid coupon discount amount."
        })

    usage = CouponUsage.objects.create(
        coupon=locked_coupon,
        order=order,
        user=order.user,
        discount_amount=discount_amount
    )

    # Keep the stored counter synchronized with actual usage records.
    locked_coupon.total_used_count = (
        CouponUsage.objects.filter(coupon=locked_coupon).count()
    )
    locked_coupon.save(update_fields=["total_used_count"])

    return usage


@transaction.atomic
def revert_coupon_redemption(order):
    """
    Remove coupon redemption records for an eligible cancelled order.

    Call only when the entire order is eligible for coupon reversal.
    Do not call for individual item cancellation.
    """

    if not order:
        return

    usages = list(
        CouponUsage.objects.filter(
            order=order
        ).order_by("coupon_id", "id")
    )

    for usage in usages:
        coupon = Coupon.objects.select_for_update().get(
            id=usage.coupon_id
        )

        usage.delete()

        coupon.total_used_count = (
            CouponUsage.objects.filter(coupon=coupon).count()
        )

        coupon.save(update_fields=["total_used_count"])
