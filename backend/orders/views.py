import uuid
import razorpay

from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from django.conf import settings
from django.db import transaction, IntegrityError
from django.db.models import F, Q, Prefetch,Sum
from django.http import HttpResponse
from django.utils import timezone

from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, IsAdminUser
from rest_framework.response import Response
from rest_framework import status, serializers
from .models import Refund
from .models import OrderItem
from product.models import Cart, Product, ProductImage
from users.models import Address, ArtisanProfile
from decimal import Decimal, ROUND_HALF_UP
from django.core.exceptions import ValidationError as DjangoValidationError
from .models import (
    Order,
    OrderItem,
    Payment,
    ReturnRequest,
    StockAdjustment,
    Coupon,
    CouponUsage,
)
from django.core.paginator import Paginator
from .serializers import (
    AvailableCouponSerializer,
    CheckoutSerializer,
    OrderSerializer,
    CancelOrderSerializer,
    ReturnRequestSerializer,
    BuyNowCheckoutSerializer,
    CouponAdminSerializer,
    ApplyCouponSerializer,
    CouponUsageSerializer,
)
from .coupon_services import (
    validate_and_calculate_coupon,
    record_coupon_redemption,
    revert_coupon_redemption,
)

from .razorpay_service import (
    create_razorpay_order,
    verify_razorpay_signature,
    create_razorpay_refund,
)

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)


class RazorpayOrderCreationError(Exception):
    pass



class CheckoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can place orders."},
                status=status.HTTP_403_FORBIDDEN
            )

        serializer = CheckoutSerializer(
            data=request.data,
            context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        checkout_key = data["checkout_key"]

        existing_order = Order.objects.filter(
            checkout_key=checkout_key
        ).first()

        if existing_order:

            if existing_order.user_id != request.user.id:
                return Response(
                    {"error": "Invalid checkout key."},
                    status=status.HTTP_409_CONFLICT
                )

            return Response(
                OrderSerializer(existing_order).data,
                status=status.HTTP_200_OK
            )

        if data["payment_method"] == Payment.Method.RAZORPAY:

            if (
                not settings.RAZORPAY_KEY_ID
                or not settings.RAZORPAY_KEY_SECRET
            ):
                return Response(
                    {
                        "error": (
                            "Razorpay API keys are not configured. "
                            "Please try again later."
                        )
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE
                )

        razorpay_checkout_data = None

        try:
            with transaction.atomic():

                cart = Cart.objects.select_for_update().get(
                    user=request.user
                )

                cart_items = list(
                    cart.items.select_for_update()
                    .select_related(
                        "product__category",
                        "product__artisan__user"
                    )
                    .order_by("id")
                )

                if not cart_items:
                    raise serializers.ValidationError({
                        "cart": "Your cart is empty."
                    })

                product_ids = [
                    item.product_id for item in cart_items
                ]

                products = Product.objects.select_for_update().filter(
                    id__in=product_ids
                ).select_related(
                    "category",
                    "artisan__user"
                ).order_by("id")

                product_map = {
                    product.id: product for product in products
                }

                subtotal = Decimal("0.00")
                order_items_data = []

                for item in cart_items:

                    product = product_map.get(item.product_id)

                    if product is None:
                        raise serializers.ValidationError({
                            "cart": "A product is no longer available."
                        })

                    is_available = (
                        product.is_published
                        and not product.is_deleted
                        and not product.category.is_deleted
                        and product.artisan.verification_status == "APPROVED"
                        and product.artisan.user.is_active
                        and product.stock > 0
                        and item.quantity > 0
                        and item.quantity <= product.stock
                    )

                    if not is_available:
                        raise serializers.ValidationError({
                            "cart": (
                                f"{product.name} is unavailable "
                                "or has insufficient stock."
                            )
                        })

                    if (
                        data["payment_method"] == Payment.Method.COD
                        and not product.allow_cod
                    ):
                        raise serializers.ValidationError({
                            "payment_method": (
                                f"Cash on Delivery is not available "
                                f"for {product.name}. "
                                "Please choose online payment."
                            )
                        })

                    if (
                        data["payment_method"] == Payment.Method.RAZORPAY
                        and not product.allow_online_payment
                    ):
                        raise serializers.ValidationError({
                            "payment_method": (
                                f"Online payment is not available "
                                f"for {product.name}. "
                                "Please choose Cash on Delivery."
                            )
                        })

                    unit_price = (
                        product.discount_price
                        if (
                            product.discount_price is not None
                            and product.discount_price < product.price
                        )
                        else product.price
                    )

                    item_subtotal = unit_price * item.quantity
                    subtotal += item_subtotal

                    order_items_data.append({
                        "product": product,
                        "product_name": product.name,
                        "unit_price": unit_price,
                        "quantity": item.quantity,
                        "subtotal": item_subtotal,
                    })

                address_obj = None

                if data.get("address_id"):

                    try:
                        address_obj = Address.objects.select_for_update().get(
                            id=data["address_id"],
                            user=request.user
                        )

                    except Address.DoesNotExist:
                        raise serializers.ValidationError({
                            "address_id": (
                                "Address is no longer available."
                            )
                        })

                    delivery_address = {
                        "full_name": address_obj.full_name,
                        "phone": address_obj.phone,
                        "address_line": address_obj.address_line,
                        "city": address_obj.city,
                        "state": address_obj.state,
                        "pincode": address_obj.pincode,
                    }

                else:
                    delivery_address = data["delivery_address"]

                shipping_charge = Decimal("0.00")
                tax = Decimal("0.00")

                coupon_code = data.get("coupon_code", "").strip()
                coupon_obj = None
                coupon_code_saved = ""
                discount_amount = Decimal("0.00")

                if coupon_code:
                    try:
                        coupon_calc = validate_and_calculate_coupon(
                            coupon_code=coupon_code,
                            user=request.user,
                            eligible_subtotal=subtotal,
                            lock=True,
                        )

                        coupon_obj = coupon_calc["coupon"]
                        coupon_code_saved = coupon_calc["coupon_code"]
                        discount_amount = coupon_calc["discount_amount"]

                    except DjangoValidationError as err:
                        error_msg = (
                            err.message_dict.get(
                                "coupon_code", [str(err)]
                            )[0]
                            if hasattr(err, "message_dict")
                            else str(err)
                        )

                        raise serializers.ValidationError({
                            "coupon_code": error_msg
                        })

                total_amount = max(
                    Decimal("0.00"),
                    subtotal - discount_amount + shipping_charge + tax
                )

                if data["payment_method"] == Payment.Method.RAZORPAY:
                    initial_status = Order.Status.PENDING
                else:
                    initial_status = Order.Status.CONFIRMED

                order = Order.objects.create(
                    user=request.user,
                    checkout_key=checkout_key,
                    address=address_obj,
                    full_name=delivery_address["full_name"],
                    phone=delivery_address["phone"],
                    address_line=delivery_address["address_line"],
                    city=delivery_address["city"],
                    state=delivery_address["state"],
                    pincode=delivery_address["pincode"],
                    subtotal=subtotal,
                    coupon=coupon_obj,
                    coupon_code=coupon_code_saved,
                    discount_amount=discount_amount,
                    shipping_charge=shipping_charge,
                    tax=tax,
                    total_amount=total_amount,
                    status=initial_status,
                )

                for item_data in order_items_data:

                    order_item = OrderItem.objects.create(
                        order=order,
                        product=item_data["product"],
                        product_name=item_data["product_name"],
                        unit_price=item_data["unit_price"],
                        quantity=item_data["quantity"],
                        subtotal=item_data["subtotal"],
                    )

                    updated = Product.objects.filter(
                        id=item_data["product"].id,
                        stock__gte=item_data["quantity"]
                    ).update(
                        stock=F("stock") - item_data["quantity"]
                    )

                    if updated != 1:
                        raise serializers.ValidationError({
                            "stock": (
                                f"Insufficient stock for "
                                f"{item_data['product_name']}."
                            )
                        })

                    StockAdjustment.objects.create(
                        order_item=order_item,
                        product=item_data["product"],
                        adjustment_type=(
                            StockAdjustment.AdjustmentType.DEDUCTION
                        ),
                        quantity=item_data["quantity"],
                        reference=(
                            f"order:{order.id}:"
                            f"item:{order_item.id}:DEDUCTION"
                        )
                    )

                # No artisan acceptance or rejection is required.

                if data["payment_method"] == Payment.Method.COD:

                    Payment.objects.create(
                        order=order,
                        payment_method=Payment.Method.COD,
                        amount=total_amount,
                        status=Payment.Status.PENDING,
                    )

                    if coupon_obj:
                        record_coupon_redemption(
                            order,
                            coupon_obj,
                            discount_amount
                        )

                elif data["payment_method"] == Payment.Method.RAZORPAY:

                    try:
                        razorpay_order = create_razorpay_order(
                            total_amount,
                            str(order.order_number)
                        )

                    except Exception as exc:
                        raise RazorpayOrderCreationError() from exc

                    Payment.objects.create(
                        order=order,
                        payment_method=Payment.Method.RAZORPAY,
                        amount=total_amount,
                        status=Payment.Status.PENDING,
                        razorpay_order_id=razorpay_order["id"],
                    )

                    razorpay_checkout_data = {
                        "key": settings.RAZORPAY_KEY_ID,
                        "razorpay_order_id": razorpay_order["id"],
                        "amount": razorpay_order["amount"],
                        "currency": razorpay_order["currency"],
                    }

                cart.items.all().delete()

            order_data = OrderSerializer(order).data

            if razorpay_checkout_data:

                return Response(
                    {
                        "order": order_data,
                        "razorpay": razorpay_checkout_data,
                    },
                    status=status.HTTP_201_CREATED
                )

            return Response(
                order_data,
                status=status.HTTP_201_CREATED
            )

        except RazorpayOrderCreationError:

            return Response(
                {
                    "error": (
                        "Unable to create Razorpay order. "
                        "Please try again."
                    )
                },
                status=status.HTTP_502_BAD_GATEWAY
            )

        except IntegrityError:

            existing_order = Order.objects.filter(
                checkout_key=checkout_key,
                user=request.user
            ).first()

            if existing_order:
                return Response(
                    OrderSerializer(existing_order).data,
                    status=status.HTTP_200_OK
                )

            raise

        except Cart.DoesNotExist:

            return Response(
                {"cart": "Your cart is empty."},
                status=status.HTTP_400_BAD_REQUEST
            )


class BuyNowCheckoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can place orders."},
                status=status.HTTP_403_FORBIDDEN
            )

        serializer = BuyNowCheckoutSerializer(
            data=request.data,
            context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        checkout_key = data["checkout_key"]

        existing_order = Order.objects.filter(
            checkout_key=checkout_key
        ).first()

        if existing_order:

            if existing_order.user_id != request.user.id:
                return Response(
                    {"error": "Invalid checkout key."},
                    status=status.HTTP_409_CONFLICT
                )

            return Response(
                OrderSerializer(existing_order).data,
                status=status.HTTP_200_OK
            )

        if data["payment_method"] == Payment.Method.RAZORPAY:

            if (
                not settings.RAZORPAY_KEY_ID
                or not settings.RAZORPAY_KEY_SECRET
            ):
                return Response(
                    {
                        "error": (
                            "Razorpay API keys are not configured. "
                            "Please try again later."
                        )
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE
                )

        razorpay_checkout_data = None

        try:
            with transaction.atomic():

                product = Product.objects.select_for_update().select_related(
                    "category",
                    "artisan__user"
                ).get(id=data["product_id"])

                quantity = data["quantity"]

                is_available = (
                    product.is_published
                    and not product.is_deleted
                    and not product.category.is_deleted
                    and product.artisan.verification_status == "APPROVED"
                    and product.artisan.user.is_active
                    and product.stock >= quantity
                )

                if not is_available:
                    raise serializers.ValidationError({
                        "product": (
                            f"{product.name} is unavailable "
                            "or has insufficient stock."
                        )
                    })

                if (
                    data["payment_method"] == Payment.Method.COD
                    and not product.allow_cod
                ):
                    raise serializers.ValidationError({
                        "payment_method": (
                            f"Cash on Delivery is not available "
                            f"for {product.name}. "
                            "Please choose online payment."
                        )
                    })

                if (
                    data["payment_method"] == Payment.Method.RAZORPAY
                    and not product.allow_online_payment
                ):
                    raise serializers.ValidationError({
                        "payment_method": (
                            f"Online payment is not available "
                            f"for {product.name}. "
                            "Please choose Cash on Delivery."
                        )
                    })

                unit_price = (
                    product.discount_price
                    if (
                        product.discount_price is not None
                        and product.discount_price < product.price
                    )
                    else product.price
                )

                subtotal = unit_price * quantity

                address_obj = None

                if data.get("address_id"):

                    try:
                        address_obj = Address.objects.select_for_update().get(
                            id=data["address_id"],
                            user=request.user
                        )
                    except Address.DoesNotExist:
                        raise serializers.ValidationError({
                            "address_id": (
                                "Address is no longer available."
                            )
                        })

                    delivery_address = {
                        "full_name": address_obj.full_name,
                        "phone": address_obj.phone,
                        "address_line": address_obj.address_line,
                        "city": address_obj.city,
                        "state": address_obj.state,
                        "pincode": address_obj.pincode,
                    }

                else:
                    delivery_address = data["delivery_address"]

                shipping_charge = Decimal("0.00")
                tax = Decimal("0.00")

                coupon_code = data.get("coupon_code", "").strip()
                coupon_obj = None
                coupon_code_saved = ""
                discount_amount = Decimal("0.00")

                if coupon_code:
                    try:
                        coupon_calc = validate_and_calculate_coupon(
                            coupon_code=coupon_code,
                            user=request.user,
                            eligible_subtotal=subtotal,
                            lock=True,
                        )
                        coupon_obj = coupon_calc["coupon"]
                        coupon_code_saved = coupon_calc["coupon_code"]
                        discount_amount = coupon_calc["discount_amount"]
                    except DjangoValidationError as err:
                        error_msg = err.message_dict.get("coupon_code", [str(err)])[0] if hasattr(err, "message_dict") else str(err)
                        raise serializers.ValidationError({"coupon_code": error_msg})

                total_amount = max(Decimal("0.00"), subtotal - discount_amount + shipping_charge + tax)

                if data["payment_method"] == Payment.Method.RAZORPAY:
                    initial_status = Order.Status.PENDING
                else:
                    initial_status = Order.Status.CONFIRMED

                order = Order.objects.create(
                    user=request.user,
                    checkout_key=checkout_key,
                    address=address_obj,
                    full_name=delivery_address["full_name"],
                    phone=delivery_address["phone"],
                    address_line=delivery_address["address_line"],
                    city=delivery_address["city"],
                    state=delivery_address["state"],
                    pincode=delivery_address["pincode"],
                    subtotal=subtotal,
                    coupon=coupon_obj,
                    coupon_code=coupon_code_saved,
                    discount_amount=discount_amount,
                    shipping_charge=shipping_charge,
                    tax=tax,
                    total_amount=total_amount,
                    status=initial_status,
                )

                order_item = OrderItem.objects.create(
                    order=order,
                    product=product,
                    product_name=product.name,
                    unit_price=unit_price,
                    quantity=quantity,
                    subtotal=subtotal,
                )

                updated = Product.objects.filter(
                    id=product.id,
                    stock__gte=quantity
                ).update(
                    stock=F("stock") - quantity
                )

                if updated != 1:
                    raise serializers.ValidationError({
                        "stock": (
                            f"Insufficient stock for {product.name}."
                        )
                    })

                StockAdjustment.objects.create(
                    order_item=order_item,
                    product=product,
                    adjustment_type=(
                        StockAdjustment.AdjustmentType.DEDUCTION
                    ),
                    quantity=quantity,
                    reference=(
                        f"order:{order.id}:"
                        f"item:{order_item.id}:DEDUCTION"
                    )
                )
                # No artisan acceptance or rejection is required.
                if data["payment_method"] == Payment.Method.COD:

                    Payment.objects.create(
                        order=order,
                        payment_method=Payment.Method.COD,
                        amount=total_amount,
                        status=Payment.Status.PENDING,
                    )

                    if coupon_obj:
                        record_coupon_redemption(order, coupon_obj, discount_amount)

                elif data["payment_method"] == Payment.Method.RAZORPAY:

                    try:
                        razorpay_order = create_razorpay_order(
                            total_amount,
                            str(order.order_number)
                        )

                    except Exception as exc:
                        raise RazorpayOrderCreationError() from exc

                    Payment.objects.create(
                        order=order,
                        payment_method=Payment.Method.RAZORPAY,
                        amount=total_amount,
                        status=Payment.Status.PENDING,
                        razorpay_order_id=razorpay_order["id"],
                    )

                    razorpay_checkout_data = {
                        "key": settings.RAZORPAY_KEY_ID,
                        "razorpay_order_id": razorpay_order["id"],
                        "amount": razorpay_order["amount"],
                        "currency": razorpay_order["currency"],
                    }

            order_data = OrderSerializer(order).data

            if razorpay_checkout_data:
                return Response(
                    {
                        "order": order_data,
                        "razorpay": razorpay_checkout_data,
                    },
                    status=status.HTTP_201_CREATED
                )

            return Response(
                order_data,
                status=status.HTTP_201_CREATED
            )

        except RazorpayOrderCreationError:

            return Response(
                {
                    "error": (
                        "Unable to create Razorpay order. "
                        "Please try again."
                    )
                },
                status=status.HTTP_502_BAD_GATEWAY
            )

        except IntegrityError:

            existing_order = Order.objects.filter(
                checkout_key=checkout_key,
                user=request.user
            ).first()

            if existing_order:
                return Response(
                    OrderSerializer(existing_order).data,
                    status=status.HTTP_200_OK
                )

            raise


class RetryPaymentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can retry payments."},
                status=status.HTTP_403_FORBIDDEN
            )

        if (
            not settings.RAZORPAY_KEY_ID
            or not settings.RAZORPAY_KEY_SECRET
        ):
            return Response(
                {"error": "Razorpay API keys are not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        try:
            with transaction.atomic():

                order = Order.objects.select_for_update().get(
                    id=order_id,
                    user=request.user
                )

                if order.status != Order.Status.PENDING:
                    return Response(
                        {
                            "error": (
                                "Payment retry is not available "
                                "for this order."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                # Do not allow retry if any payment has succeeded.
                if order.payments.filter(
                    status=Payment.Status.SUCCESS
                ).exists():
                    return Response(
                        {"error": "This order has already been paid."},
                        status=status.HTTP_409_CONFLICT
                    )

                # COD orders cannot use Razorpay retry.
                if order.payments.filter(
                    payment_method=Payment.Method.COD
                ).exists():
                    return Response(
                        {
                            "error": (
                                "This order is already set to "
                                "Cash on Delivery."
                            )
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                # Razorpay cannot process zero-value payments.
                if order.total_amount is None or order.total_amount <= 0:
                    return Response(
                        {
                            "error": (
                                "This order has no payable amount. "
                                "Razorpay retry is not available."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                latest_payment = (
                    order.payments.select_for_update()
                    .filter(payment_method=Payment.Method.RAZORPAY)
                    .order_by("-created_at", "-id")
                    .first()
                )

                if latest_payment is None:
                    return Response(
                        {
                            "error": (
                                "Razorpay payment record not found."
                            )
                        },
                        status=status.HTTP_404_NOT_FOUND
                    )

                if latest_payment.status not in [
                    Payment.Status.PENDING,
                    Payment.Status.FAILED,
                ]:
                    return Response(
                        {
                            "error": (
                                "This payment cannot be retried."
                            )
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                # Create a new Razorpay order.
                try:
                    razorpay_order = create_razorpay_order(
                        order.total_amount,
                        str(order.order_number)
                    )

                except Exception:
                    return Response(
                        {
                            "error": (
                                "Unable to create a new Razorpay "
                                "payment. Please try again."
                            )
                        },
                        status=status.HTTP_502_BAD_GATEWAY
                    )

                # Invalidate previous pending attempts.
                order.payments.filter(
                    payment_method=Payment.Method.RAZORPAY,
                    status=Payment.Status.PENDING
                ).update(
                    status=Payment.Status.FAILED,
                    failure_reason=(
                        "Superseded by a new payment attempt."
                    )
                )

                new_payment = Payment.objects.create(
                    order=order,
                    payment_method=Payment.Method.RAZORPAY,
                    amount=order.total_amount,
                    status=Payment.Status.PENDING,
                    razorpay_order_id=razorpay_order["id"],
                )

            return Response(
                {
                    "message": "New payment attempt created.",
                    "order_id": order.id,
                    "payment_id": new_payment.id,
                    "razorpay": {
                        "key": settings.RAZORPAY_KEY_ID,
                        "razorpay_order_id": razorpay_order["id"],
                        "amount": razorpay_order["amount"],
                        "currency": razorpay_order["currency"],
                    }
                },
                status=status.HTTP_201_CREATED
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

class ChangePaymentMethodView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can change payment methods."},
                status=status.HTTP_403_FORBIDDEN
            )

        try:
            with transaction.atomic():

                order = Order.objects.select_for_update().get(
                    id=order_id,
                    user=request.user
                )

                if order.status != Order.Status.PENDING:
                    return Response(
                        {"error": "Payment method cannot be changed for this order."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                # Prevent switching an already-paid order.
                if order.payments.filter(
                    status=Payment.Status.SUCCESS
                ).exists():
                    return Response(
                        {"error": "This order has already been paid."},
                        status=status.HTTP_409_CONFLICT
                    )

                # Prevent duplicate COD payment records.
                if order.payments.filter(
                    payment_method=Payment.Method.COD
                ).exists():
                    return Response(
                        {"error": "This order is already set to Cash on Delivery."},
                        status=status.HTTP_409_CONFLICT
                    )

                # Check whether every ordered product supports COD.
                order_items = list(
                    OrderItem.objects.select_for_update().filter(
                        order=order
                    )
                )

                if not order_items:
                    return Response(
                        {"error": "No products found in this order."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                product_ids = [
                    item.product_id
                    for item in order_items
                    if item.product_id is not None
                ]

                if len(product_ids) != len(order_items):
                    return Response(
                        {
                            "error": (
                                "COD is unavailable because one or more "
                                "ordered products are no longer available."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                products = list(
                    Product.objects.select_for_update().filter(
                        id__in=product_ids
                    )
                )

                if len(products) != len(set(product_ids)):
                    return Response(
                        {
                            "error": (
                                "COD is unavailable because one or more "
                                "ordered products could not be found."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if any(not product.allow_cod for product in products):
                    return Response(
                        {
                            "error": (
                                "COD is not available for one or more "
                                "products in this order."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                # Invalidate previous Razorpay payment attempts.
                order.payments.filter(
                    payment_method=Payment.Method.RAZORPAY,
                    status=Payment.Status.PENDING
                ).update(
                    status=Payment.Status.FAILED,
                    failure_reason="Payment method changed to COD."
                )

                # Create COD payment for the existing order.
                Payment.objects.create(
                    order=order,
                    payment_method=Payment.Method.COD,
                    amount=order.total_amount,
                    status=Payment.Status.PENDING,
                )

                # COD orders are confirmed, but payment remains pending
                # until the admin collects the cash after delivery.
                order.status = Order.Status.CONFIRMED
                order.save(
                    update_fields=["status", "updated_at"]
                )

                # Record coupon usage for the COD order.
                if order.coupon:
                    record_coupon_redemption(
                        order,
                        order.coupon,
                        order.discount_amount
                    )

            return Response(
                {
                    "message": "Payment method changed to COD successfully.",
                    "order": OrderSerializer(order).data,
                },
                status=status.HTTP_200_OK
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except IntegrityError:
            return Response(
                {"error": "Unable to change the payment method."},
                status=status.HTTP_409_CONFLICT
            )

class VerifyPaymentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):

        from .razorpay_service import (
            get_razorpay_client,
            verify_razorpay_signature
        )

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can verify payments."},
                status=status.HTTP_403_FORBIDDEN
            )

        razorpay_order_id = request.data.get("razorpay_order_id")
        razorpay_payment_id = request.data.get("razorpay_payment_id")
        razorpay_signature = request.data.get("razorpay_signature")

        if not all([
            razorpay_order_id,
            razorpay_payment_id,
            razorpay_signature
        ]):
            return Response(
                {"error": "All Razorpay payment details are required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if (
            not settings.RAZORPAY_KEY_ID
            or not settings.RAZORPAY_KEY_SECRET
        ):
            return Response(
                {"error": "Razorpay API keys are not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        try:
            with transaction.atomic():

                order = Order.objects.select_for_update().get(
                    id=order_id,
                    user=request.user
                )

                payment = Payment.objects.select_for_update().get(
                    order=order,
                    payment_method=Payment.Method.RAZORPAY,
                    razorpay_order_id=razorpay_order_id
                )

                # Idempotency protection.
                if payment.status == Payment.Status.SUCCESS:

                    if (
                        payment.signature_verified
                        and payment.razorpay_payment_id == razorpay_payment_id
                    ):
                        return Response(
                            {
                                "message": "Payment already verified.",
                                "order": OrderSerializer(order).data,
                            },
                            status=status.HTTP_200_OK
                        )

                    return Response(
                        {"error": "This payment has already been completed."},
                        status=status.HTTP_409_CONFLICT
                    )

                # Only pending payments can be verified.
                if payment.status != Payment.Status.PENDING:
                    return Response(
                        {"error": "This payment attempt is no longer active."},
                        status=status.HTTP_409_CONFLICT
                    )

                if order.status != Order.Status.PENDING:
                    return Response(
                        {"error": "This order cannot be verified."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                # Confirm that this is the latest Razorpay attempt.
                latest_payment = (
                    order.payments.filter(
                        payment_method=Payment.Method.RAZORPAY
                    )
                    .order_by("-created_at", "-id")
                    .first()
                )

                if (
                    latest_payment is None
                    or latest_payment.id != payment.id
                ):
                    return Response(
                        {"error": "This is an outdated payment attempt."},
                        status=status.HTTP_409_CONFLICT
                    )

                # Verify the Razorpay signature.
                try:
                    verify_razorpay_signature(
                        razorpay_order_id,
                        razorpay_payment_id,
                        razorpay_signature
                    )

                except razorpay.errors.SignatureVerificationError:
                    # Do not invalidate a legitimate pending attempt.
                    return Response(
                        {"error": "Payment verification failed."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                except ValueError:
                    return Response(
                        {"error": "Razorpay API keys are not configured."},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE
                    )

                # Verify the actual payment with Razorpay.
                try:
                    client = get_razorpay_client()

                    razorpay_payment = client.payment.fetch(
                        razorpay_payment_id
                    )

                except Exception:
                    return Response(
                        {
                            "error": (
                                "Unable to verify payment status with Razorpay. "
                                "Please retry verification."
                            )
                        },
                        status=status.HTTP_502_BAD_GATEWAY
                    )

                # Verify Razorpay order association.
                if razorpay_payment.get("order_id") != razorpay_order_id:
                    return Response(
                        {"error": "Payment does not belong to this Razorpay order."},
                        status=status.HTTP_409_CONFLICT
                    )

                # Verify amount and currency.
                expected_amount = int(payment.amount * 100)

                if (
                    payment.amount != order.total_amount
                    or razorpay_payment.get("amount") != expected_amount
                    or razorpay_payment.get("currency") != "INR"
                ):
                    return Response(
                        {"error": "Payment amount or currency mismatch."},
                        status=status.HTTP_409_CONFLICT
                    )

                # Capture authorized payments.
                razorpay_status = razorpay_payment.get("status")

                if razorpay_status == "authorized":

                    try:
                        razorpay_payment = client.payment.capture(
                            razorpay_payment_id,
                            expected_amount
                        )

                    except Exception:
                        return Response(
                            {
                                "error": (
                                    "Payment capture could not be confirmed. "
                                    "Please retry verification."
                                )
                            },
                            status=status.HTTP_502_BAD_GATEWAY
                        )

                    razorpay_status = razorpay_payment.get("status")

                # Never mark an uncaptured payment as successful.
                if razorpay_status != "captured":
                    return Response(
                        {
                            "error": (
                                "Razorpay payment has not been captured. "
                                "Payment status: "
                                f"{razorpay_status}"
                            )
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                # Verify captured payment details again.
                if (
                    razorpay_payment.get("order_id") != razorpay_order_id
                    or razorpay_payment.get("amount") != expected_amount
                    or razorpay_payment.get("currency") != "INR"
                ):
                    return Response(
                        {"error": "Captured payment details do not match the order."},
                        status=status.HTTP_409_CONFLICT
                    )

                # Update payment only after successful capture.
                payment.razorpay_payment_id = razorpay_payment_id
                payment.signature_verified = True
                payment.status = Payment.Status.SUCCESS
                payment.failure_reason = ""

                payment.save(
                    update_fields=[
                        "razorpay_payment_id",
                        "signature_verified",
                        "status",
                        "failure_reason",
                        "updated_at",
                    ]
                )

                # Confirm the order.
                order.status = Order.Status.CONFIRMED

                order.save(
                    update_fields=["status", "updated_at"]
                )

                # Record coupon redemption transactionally.
                if order.coupon:
                    record_coupon_redemption(
                        order,
                        order.coupon,
                        order.discount_amount
                    )

            return Response(
                {
                    "message": "Payment verified successfully.",
                    "order": OrderSerializer(order).data,
                },
                status=status.HTTP_200_OK
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except Payment.DoesNotExist:
            return Response(
                {"error": "Matching Razorpay payment not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except IntegrityError:
            return Response(
                {"error": "Payment details conflict with an existing payment."},
                status=status.HTTP_409_CONFLICT
            )



class MyOrdersView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can view their orders."},
                status=status.HTTP_403_FORBIDDEN
            )

        orders = Order.objects.filter(
            user=request.user
        ).prefetch_related(
            "items",
            "payments"
        )

        search = request.query_params.get("search", "").strip()

        if search:
            order_search = Q(order_number__icontains=search)

            short_number = search.upper().removeprefix("CRP-")

            if short_number.isdigit():
                order_search |= Q(id=int(short_number))

            orders = orders.filter(
                order_search |
                Q(status__icontains=search)
            )

        orders = orders.order_by("-created_at")

        serializer = OrderSerializer(orders, many=True)

        return Response(
            serializer.data,
            status=status.HTTP_200_OK
        )

class OrderDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, order_id):

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can view order details."},
                status=status.HTTP_403_FORBIDDEN
            )

        try:
            order = Order.objects.prefetch_related(
                "items",
                "payments"
            ).get(
                id=order_id,
                user=request.user
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = OrderSerializer(order)

        return Response(
            serializer.data,
            status=status.HTTP_200_OK
        )
    


class CancelOrderView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):

        from decimal import Decimal, ROUND_HALF_UP
        from django.db.models import Sum
        from .models import CouponUsage, Payment, Refund

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can cancel orders."},
                status=status.HTTP_403_FORBIDDEN
            )

        serializer = CancelOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        order_item_id = serializer.validated_data["order_item_id"]
        reason = serializer.validated_data.get("reason", "")

        try:
            with transaction.atomic():

                order = Order.objects.select_for_update().get(
                    id=order_id,
                    user=request.user
                )

                if order.status not in [
                    Order.Status.PENDING,
                    Order.Status.CONFIRMED,
                ]:
                    return Response(
                        {"error": "This order cannot be cancelled."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                item = OrderItem.objects.select_for_update().get(
                    id=order_item_id,
                    order=order
                )

                if item.is_cancelled:
                    return Response(
                        {"error": "This item is already cancelled."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if not item.product_id:
                    return Response(
                        {
                            "error": (
                                f"Product for {item.product_name} "
                                "is unavailable for stock restoration."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                product = Product.objects.select_for_update().get(
                    id=item.product_id
                )

                original_subtotal = Decimal(str(order.subtotal))
                original_discount = Decimal(
                    str(order.discount_amount or "0.00")
                )

                # Lock all payment attempts.
                payments = list(
                    Payment.objects.select_for_update()
                    .filter(order=order)
                    .order_by("-created_at", "-id")
                )

                # A refund does not mean the original payment
                # was unsuccessful. These statuses represent
                # payments that were previously captured.
                captured_statuses = [
                    Payment.Status.SUCCESS,
                    Payment.Status.REFUND_PENDING,
                    Payment.Status.REFUND_FAILED,
                    Payment.Status.REFUNDED,
                ]

                successful_payment = next(
                    (
                        payment for payment in payments
                        if payment.status in captured_statuses
                    ),
                    None
                )

                # COD can be refunded only after actual collection.
                if (
                    successful_payment
                    and successful_payment.payment_method
                    == Payment.Method.COD
                    and not successful_payment.cod_collected_at
                ):
                    successful_payment = None

                # 1. Restore stock exactly once.
                reference = (
                    f"order:{order.id}:"
                    f"item:{item.id}:"
                    "CANCELLATION_RESTORATION"
                )

                adjustment, created = (
                    StockAdjustment.objects.get_or_create(
                        reference=reference,
                        defaults={
                            "order_item": item,
                            "product": product,
                            "adjustment_type": (
                                StockAdjustment.AdjustmentType
                                .CANCELLATION_RESTORATION
                            ),
                            "quantity": item.quantity,
                        }
                    )
                )

                if created:
                    Product.objects.filter(
                        id=product.id
                    ).update(
                        stock=F("stock") + item.quantity
                    )

                # 2. Mark item cancelled.
                item.is_cancelled = True
                item.cancellation_reason = reason
                item.cancelled_at = timezone.now()

                item.save(
                    update_fields=[
                        "is_cancelled",
                        "cancellation_reason",
                        "cancelled_at",
                    ]
                )

                # 3. Calculate remaining items and subtotal.
                remaining_items = order.items.filter(
                    is_cancelled=False
                )

                remaining_subtotal = (
                    remaining_items.aggregate(
                        total=Sum("subtotal")
                    )["total"] or Decimal("0.00")
                )

                remaining_subtotal = Decimal(
                    str(remaining_subtotal)
                ).quantize(Decimal("0.01"))

                # 4. Recalculate coupon discount.
                discount_amount = Decimal("0.00")

                if remaining_items.exists() and order.coupon_id:

                    coupon = order.coupon

                    if remaining_subtotal >= coupon.min_order_amount:

                        if coupon.discount_type == "PERCENTAGE":

                            discount_amount = (
                                remaining_subtotal
                                * coupon.discount_value
                                / Decimal("100")
                            )

                            if coupon.max_discount_amount is not None:
                                discount_amount = min(
                                    discount_amount,
                                    coupon.max_discount_amount
                                )

                        elif coupon.discount_type == "FIXED":

                            discount_amount = min(
                                coupon.discount_value,
                                remaining_subtotal
                            )

                        discount_amount = discount_amount.quantize(
                            Decimal("0.01"),
                            rounding=ROUND_HALF_UP
                        )

                        discount_amount = min(
                            discount_amount,
                            remaining_subtotal
                        )

                        usage = (
                            CouponUsage.objects.select_for_update()
                            .filter(
                                order=order,
                                coupon_id=order.coupon_id
                            )
                            .first()
                        )

                        if usage:
                            usage.discount_amount = discount_amount
                            usage.save(
                                update_fields=["discount_amount"]
                            )

                    else:
                        revert_coupon_redemption(order)

                elif order.coupon_id:
                    revert_coupon_redemption(order)

                # 5. Create refund for captured payment.
                if successful_payment:

                    previous_refunds = (
                        Refund.objects.select_for_update()
                        .filter(
                            payment=successful_payment,
                            status__in=[
                                Refund.Status.PENDING,
                                Refund.Status.PROCESSING,
                                Refund.Status.PROCESSED,
                            ]
                        )
                        .aggregate(
                            total=Sum("amount")
                        )["total"] or Decimal("0.00")
                    )

                    remaining_refundable = max(
                        Decimal("0.00"),
                        Decimal(str(successful_payment.amount))
                        - Decimal(str(previous_refunds))
                    )

                    if not remaining_items.exists():

                        # Final item cancellation:
                        # refund the remaining captured amount.
                        refund_amount = remaining_refundable

                    else:

                        # Allocate original coupon discount
                        # proportionally to the cancelled item.
                        if original_subtotal > 0:

                            item_discount = (
                                original_discount
                                * Decimal(str(item.subtotal))
                                / original_subtotal
                            )

                        else:
                            item_discount = Decimal("0.00")

                        item_discount = item_discount.quantize(
                            Decimal("0.01"),
                            rounding=ROUND_HALF_UP
                        )

                        refund_amount = (
                            Decimal(str(item.subtotal))
                            - item_discount
                        )

                        # Never refund more than the remaining
                        # captured payment amount.
                        refund_amount = min(
                            refund_amount,
                            remaining_refundable
                        )

                    refund_amount = max(
                        Decimal("0.00"),
                        refund_amount
                    ).quantize(Decimal("0.01"))

                    if refund_amount > 0:

                        Refund.objects.create(
                            order=order,
                            order_item=item,
                            payment=successful_payment,
                            refund_type=(
                                Refund.RefundType.CANCELLATION
                            ),
                            amount=refund_amount,
                            reason=(
                                "Refund initiated due to item "
                                "cancellation. Admin processing required."
                            ),
                            status=Refund.Status.PENDING,
                            initiated_by=request.user,
                        )

                # 6. Update order financial values.
                order.subtotal = remaining_subtotal
                order.discount_amount = discount_amount

                if not remaining_items.exists():

                    order.status = Order.Status.CANCELLED
                    order.cancellation_reason = reason
                    order.shipping_charge = Decimal("0.00")
                    order.tax = Decimal("0.00")
                    order.total_amount = Decimal("0.00")

                else:

                    order.total_amount = max(
                        Decimal("0.00"),
                        (
                            order.subtotal
                            - order.discount_amount
                            + order.shipping_charge
                            + order.tax
                        )
                    )

                order.save(
                    update_fields=[
                        "subtotal",
                        "discount_amount",
                        "shipping_charge",
                        "tax",
                        "total_amount",
                        "status",
                        "cancellation_reason",
                        "updated_at",
                    ]
                )

                # 7. Update unpaid payment attempts.
                has_successful_payment = (
                    successful_payment is not None
                )

                if not has_successful_payment:

                    for payment in payments:

                        if (
                            payment.payment_method == Payment.Method.COD
                            and payment.status == Payment.Status.PENDING
                        ):

                            payment.amount = order.total_amount

                            payment.save(
                                update_fields=[
                                    "amount",
                                    "updated_at",
                                ]
                            )

                        elif (
                            payment.payment_method
                            == Payment.Method.RAZORPAY
                            and payment.status == Payment.Status.PENDING
                        ):

                            payment.status = Payment.Status.FAILED
                            payment.failure_reason = (
                                "Payment attempt invalidated because "
                                "the order was modified after cancellation. "
                                "Please retry payment."
                            )

                            payment.save(
                                update_fields=[
                                    "status",
                                    "failure_reason",
                                    "updated_at",
                                ]
                            )

            order.refresh_from_db()

            return Response(
                OrderSerializer(order).data,
                status=status.HTTP_200_OK
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except OrderItem.DoesNotExist:
            return Response(
                {"error": "Order item not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except Product.DoesNotExist:
            return Response(
                {"error": "Product not found."},
                status=status.HTTP_400_BAD_REQUEST
            )

class AdminCancelOrderItemView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, order_id):

        from decimal import Decimal, ROUND_HALF_UP
        from django.db.models import Sum, F
        from .models import CouponUsage, Payment, Refund

        serializer = CancelOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        order_item_id = serializer.validated_data["order_item_id"]
        reason = serializer.validated_data.get(
            "reason", ""
        )

        try:
            with transaction.atomic():

                order = Order.objects.select_for_update().get(
                    id=order_id
                )

                if order.status not in [
                    Order.Status.PENDING,
                    Order.Status.CONFIRMED,
                ]:
                    return Response(
                        {
                            "error": (
                                "Items can only be cancelled "
                                "before shipping."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                item = OrderItem.objects.select_for_update().get(
                    id=order_item_id,
                    order=order
                )

                if item.is_cancelled:
                    return Response(
                        {"error": "This item is already cancelled."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if not item.product_id:
                    return Response(
                        {
                            "error": (
                                f"Product for {item.product_name} "
                                "is unavailable for stock restoration."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                product = Product.objects.select_for_update().get(
                    id=item.product_id
                )

                original_subtotal = Decimal(str(order.subtotal))
                original_discount = Decimal(
                    str(order.discount_amount or "0.00")
                )

                payments = list(
                    Payment.objects.select_for_update()
                    .filter(order=order)
                    .order_by("-created_at", "-id")
                )

                captured_statuses = [
                    Payment.Status.SUCCESS,
                    Payment.Status.REFUND_PENDING,
                    Payment.Status.REFUND_FAILED,
                    Payment.Status.REFUNDED,
                ]

                successful_payment = next(
                    (
                        payment for payment in payments
                        if payment.status in captured_statuses
                    ),
                    None
                )

                if (
                    successful_payment
                    and successful_payment.payment_method
                    == Payment.Method.COD
                    and not successful_payment.cod_collected_at
                ):
                    successful_payment = None

                # RESTORE STOCK EXACTLY ONCE
                reference = (
                    f"order:{order.id}:"
                    f"item:{item.id}:"
                    "CANCELLATION_RESTORATION"
                )

                adjustment, created = (
                    StockAdjustment.objects.get_or_create(
                        reference=reference,
                        defaults={
                            "order_item": item,
                            "product": product,
                            "adjustment_type": (
                                StockAdjustment.AdjustmentType
                                .CANCELLATION_RESTORATION
                            ),
                            "quantity": item.quantity,
                        }
                    )
                )

                if created:
                    Product.objects.filter(
                        id=product.id
                    ).update(
                        stock=F("stock") + item.quantity
                    )

                # CANCEL SELECTED ITEM
                item.is_cancelled = True
                item.cancellation_reason = reason
                item.cancelled_at = timezone.now()

                item.save(
                    update_fields=[
                        "is_cancelled",
                        "cancellation_reason",
                        "cancelled_at",
                    ]
                )

                remaining_items = order.items.filter(
                    is_cancelled=False
                )

                remaining_subtotal = (
                    remaining_items.aggregate(
                        total=Sum("subtotal")
                    )["total"] or Decimal("0.00")
                )

                remaining_subtotal = Decimal(
                    str(remaining_subtotal)
                ).quantize(Decimal("0.01"))

                # RECALCULATE COUPON DISCOUNT
                discount_amount = Decimal("0.00")

                if remaining_items.exists() and order.coupon_id:

                    coupon = order.coupon

                    if remaining_subtotal >= coupon.min_order_amount:

                        if coupon.discount_type == "PERCENTAGE":

                            discount_amount = (
                                remaining_subtotal
                                * coupon.discount_value
                                / Decimal("100")
                            )

                            if coupon.max_discount_amount is not None:
                                discount_amount = min(
                                    discount_amount,
                                    coupon.max_discount_amount
                                )

                        elif coupon.discount_type == "FIXED":

                            discount_amount = min(
                                coupon.discount_value,
                                remaining_subtotal
                            )

                        discount_amount = discount_amount.quantize(
                            Decimal("0.01"),
                            rounding=ROUND_HALF_UP
                        )

                        discount_amount = min(
                            discount_amount,
                            remaining_subtotal
                        )

                        usage = (
                            CouponUsage.objects.select_for_update()
                            .filter(
                                order=order,
                                coupon_id=order.coupon_id
                            )
                            .first()
                        )

                        if usage:
                            usage.discount_amount = discount_amount
                            usage.save(
                                update_fields=["discount_amount"]
                            )

                    else:
                        revert_coupon_redemption(order)

                elif order.coupon_id:
                    revert_coupon_redemption(order)

                # CREATE REFUND FOR CAPTURED PAYMENT
                created_refund_id = None

                if successful_payment:

                    previous_refunds = (
                        Refund.objects.select_for_update()
                        .filter(
                            payment=successful_payment,
                            status__in=[
                                Refund.Status.PENDING,
                                Refund.Status.PROCESSING,
                                Refund.Status.PROCESSED,
                            ]
                        )
                        .aggregate(
                            total=Sum("amount")
                        )["total"] or Decimal("0.00")
                    )

                    remaining_refundable = max(
                        Decimal("0.00"),
                        Decimal(str(successful_payment.amount))
                        - Decimal(str(previous_refunds))
                    )

                    if not remaining_items.exists():

                        refund_amount = remaining_refundable

                    else:

                        if original_subtotal > 0:
                            item_discount = (
                                original_discount
                                * Decimal(str(item.subtotal))
                                / original_subtotal
                            )
                        else:
                            item_discount = Decimal("0.00")

                        item_discount = item_discount.quantize(
                            Decimal("0.01"),
                            rounding=ROUND_HALF_UP
                        )

                        refund_amount = (
                            Decimal(str(item.subtotal))
                            - item_discount
                        )

                        refund_amount = min(
                            refund_amount,
                            remaining_refundable
                        )

                    refund_amount = max(
                        Decimal("0.00"),
                        refund_amount
                    ).quantize(Decimal("0.01"))

                    if refund_amount > 0:

                        refund = Refund.objects.create(
                            order=order,
                            order_item=item,
                            payment=successful_payment,
                            refund_type=(
                                Refund.RefundType.CANCELLATION
                            ),
                            amount=refund_amount,
                            reason=(
                                f"Item cancelled by admin: "
                                f"{reason or item.product_name}"
                            ),
                            status=Refund.Status.PENDING,
                            initiated_by=request.user,
                        )

                        created_refund_id = refund.id

                        successful_payment.status = (
                            Payment.Status.REFUND_PENDING
                        )

                        successful_payment.save(
                            update_fields=[
                                "status",
                                "updated_at",
                            ]
                        )

                # UPDATE ORDER TOTALS
                order.subtotal = remaining_subtotal
                order.discount_amount = discount_amount

                if not remaining_items.exists():

                    order.status = Order.Status.CANCELLED
                    order.cancellation_reason = reason
                    order.shipping_charge = Decimal("0.00")
                    order.tax = Decimal("0.00")
                    order.total_amount = Decimal("0.00")

                else:

                    order.total_amount = max(
                        Decimal("0.00"),
                        (
                            order.subtotal
                            - order.discount_amount
                            + order.shipping_charge
                            + order.tax
                        )
                    )

                order.save(
                    update_fields=[
                        "subtotal",
                        "discount_amount",
                        "shipping_charge",
                        "tax",
                        "total_amount",
                        "status",
                        "cancellation_reason",
                        "updated_at",
                    ]
                )

                # UPDATE UNPAID PAYMENT ATTEMPTS
                if successful_payment is None:

                    for payment in payments:

                        if (
                            payment.payment_method == Payment.Method.COD
                            and payment.status == Payment.Status.PENDING
                        ):

                            payment.amount = order.total_amount

                            payment.save(
                                update_fields=[
                                    "amount",
                                    "updated_at",
                                ]
                            )

                        elif (
                            payment.payment_method
                            == Payment.Method.RAZORPAY
                            and payment.status == Payment.Status.PENDING
                        ):

                            payment.status = Payment.Status.FAILED
                            payment.failure_reason = (
                                "Payment attempt invalidated because "
                                "the order was modified after item "
                                "cancellation. Please retry payment."
                            )

                            payment.save(
                                update_fields=[
                                    "status",
                                    "failure_reason",
                                    "updated_at",
                                ]
                            )

            order.refresh_from_db()

            return Response(
                {
                    "message": "Order item cancelled successfully.",
                    "order_id": order.id,
                    "order_number": f"CRP-{order.id:05d}",
                    "order_status": order.status,
                    "order_total": order.total_amount,
                    "cancelled_item_id": item.id,
                    "cancelled_item_name": item.product_name,
                    "refund_id": created_refund_id,
                },
                status=status.HTTP_200_OK
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except OrderItem.DoesNotExist:
            return Response(
                {"error": "Order item not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except Product.DoesNotExist:
            return Response(
                {"error": "Product not found."},
                status=status.HTTP_400_BAD_REQUEST
            )
class ReturnRequestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can request returns."},
                status=status.HTTP_403_FORBIDDEN
            )

        serializer = ReturnRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():

                order = Order.objects.select_for_update().get(
                    id=order_id,
                    user=request.user
                )

                if order.status != Order.Status.DELIVERED:
                    return Response(
                        {
                            "error": (
                                "Only delivered orders can be returned."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                order_item = serializer.validated_data.get(
                    "order_item"
                )

                if order_item:

                    item = OrderItem.objects.select_for_update().filter(
                        id=order_item.id,
                        order=order,
                        is_cancelled=False
                    ).first()

                    if not item:
                        return Response(
                            {
                                "error": (
                                    "Invalid or cancelled order item."
                                )
                            },
                            status=status.HTTP_400_BAD_REQUEST
                        )

                    # BLOCK ONLY NON-REJECTED REQUESTS
                    existing_request = (
                        order.return_requests.filter(
                            order_item=item
                        )
                        .exclude(
                            status=ReturnRequest.Status.REJECTED
                        )
                        .exists()
                    )

                    if existing_request:
                        return Response(
                            {
                                "error": (
                                    "An active or completed return "
                                    "request already exists for this item."
                                )
                            },
                            status=status.HTTP_409_CONFLICT
                        )

                else:

                    # ALLOW NEW REQUEST IF PREVIOUS REQUESTS
                    # WERE REJECTED
                    existing_request = (
                        order.return_requests
                        .exclude(
                            status=ReturnRequest.Status.REJECTED
                        )
                        .exists()
                    )

                    if existing_request:
                        return Response(
                            {
                                "error": (
                                    "An active or completed return "
                                    "request already exists for this order."
                                )
                            },
                            status=status.HTTP_409_CONFLICT
                        )

                    if not order.items.filter(
                        is_cancelled=False
                    ).exists():
                        return Response(
                            {
                                "error": (
                                    "No eligible items are available "
                                    "for return."
                                )
                            },
                            status=status.HTTP_400_BAD_REQUEST
                        )

                return_request = serializer.save(order=order)

            return Response(
                ReturnRequestSerializer(return_request).data,
                status=status.HTTP_201_CREATED
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except IntegrityError:
            return Response(
                {
                    "error": (
                        "A return request already exists "
                        "for this item or order."
                    )
                },
                status=status.HTTP_409_CONFLICT
            )


class AdminReturnRequestListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):

        return_requests = ReturnRequest.objects.select_related(
            "order",
            "order__user",
            "order_item",
            "order_item__product",
            "reviewed_by"
        ).order_by("-created_at")

        result = []

        for item in return_requests:

            order_item_data = None

            if item.order_item:
                order_item_data = {
                    "id": item.order_item.id,
                    "product_id": item.order_item.product_id,
                    "product_name": item.order_item.product_name,
                    "quantity": item.order_item.quantity,
                    "price": str(item.order_item.price),
                }

            result.append({
                "id": item.id,
                "order_id": item.order.id,
                "order_number": str(item.order.order_number),
                "order_item": order_item_data,
                "customer": {
                    "id": item.order.user.id,
                    "username": item.order.user.username,
                    "email": item.order.user.email,
                },
                "reason": item.reason,
                "status": item.status,
                "admin_note": item.admin_note,
                "reviewed_by": (
                    item.reviewed_by.username
                    if item.reviewed_by else None
                ),
                "reviewed_at": item.reviewed_at,
                "created_at": item.created_at,
            })

        return Response(
            result,
            status=status.HTTP_200_OK
        )

class AdminReturnRequestUpdateView(APIView):
    permission_classes = [IsAdminUser]

    def patch(self, request, return_id):

        new_status = str(
            request.data.get("status", "")
        ).strip().upper()

        admin_note = request.data.get("admin_note") or ""

        if not isinstance(admin_note, str):
            return Response(
                {"error": "Admin note must be a valid string."},
                status=status.HTTP_400_BAD_REQUEST
            )

        allowed_statuses = [
            ReturnRequest.Status.APPROVED,
            ReturnRequest.Status.REJECTED,
            ReturnRequest.Status.COMPLETED,
        ]

        if new_status not in allowed_statuses:
            return Response(
                {
                    "error": (
                        "Status must be APPROVED, REJECTED "
                        "or COMPLETED."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        created_refunds = []

        try:
            with transaction.atomic():

                return_request = (
                    ReturnRequest.objects.select_for_update()
                    .get(id=return_id)
                )

                # APPROVE OR REJECT
                if new_status in [
                    ReturnRequest.Status.APPROVED,
                    ReturnRequest.Status.REJECTED,
                ]:

                    if return_request.status != ReturnRequest.Status.PENDING:
                        return Response(
                            {
                                "error": (
                                    "This return request has already "
                                    "been reviewed."
                                ),
                                "current_status": return_request.status,
                            },
                            status=status.HTTP_400_BAD_REQUEST
                        )

                    return_request.status = new_status
                    return_request.admin_note = admin_note
                    return_request.reviewed_by = request.user
                    return_request.reviewed_at = timezone.now()

                    return_request.save(
                        update_fields=[
                            "status",
                            "admin_note",
                            "reviewed_by",
                            "reviewed_at",
                            "updated_at",
                        ]
                    )

                # COMPLETE APPROVED RETURN
                else:

                    if return_request.status != ReturnRequest.Status.APPROVED:
                        return Response(
                            {
                                "error": (
                                    "Only approved return requests "
                                    "can be completed."
                                ),
                                "current_status": return_request.status,
                            },
                            status=status.HTTP_400_BAD_REQUEST
                        )

                    order = Order.objects.select_for_update().get(
                        id=return_request.order_id
                    )

                    order_items = (
                        order.items.select_for_update()
                        .filter(is_cancelled=False)
                        .order_by("id")
                    )

                    if return_request.order_item_id:
                        order_items = order_items.filter(
                            id=return_request.order_item_id
                        )

                    return_items = list(order_items)

                    if not return_items:
                        raise serializers.ValidationError({
                            "return": (
                                "No eligible order items found "
                                "for stock restoration."
                            )
                        })

                    # RESTORE STOCK WITHOUT DUPLICATION
                    for item in return_items:

                        if not item.product_id:
                            raise serializers.ValidationError({
                                "product": (
                                    f"Product for {item.product_name} "
                                    "is unavailable for stock restoration."
                                )
                            })

                        product = Product.objects.select_for_update().get(
                            id=item.product_id
                        )

                        adjustment_exists = (
                            StockAdjustment.objects.filter(
                                order_item=item,
                                adjustment_type=(
                                    StockAdjustment.AdjustmentType
                                    .RETURN_RESTORATION
                                ),
                            ).exists()
                        )

                        if not adjustment_exists:

                            reference = (
                                f"return:{return_request.id}:"
                                f"item:{item.id}:"
                                "RETURN_RESTORATION"
                            )

                            product.stock += item.quantity

                            product.save(
                                update_fields=[
                                    "stock",
                                    "updated_at",
                                ]
                            )

                            StockAdjustment.objects.create(
                                order_item=item,
                                product=product,
                                adjustment_type=(
                                    StockAdjustment.AdjustmentType
                                    .RETURN_RESTORATION
                                ),
                                quantity=item.quantity,
                                reference=reference,
                            )

                    # FIND CAPTURED PAYMENT
                    payment = (
                        Payment.objects.select_for_update()
                        .filter(
                            order=order,
                            status__in=[
                                Payment.Status.SUCCESS,
                                Payment.Status.REFUND_PENDING,
                                Payment.Status.REFUND_FAILED,
                                Payment.Status.REFUNDED,
                            ]
                        )
                        .order_by("-created_at", "-id")
                        .first()
                    )

                    # COD IS REFUNDABLE ONLY AFTER COLLECTION
                    if (
                        payment
                        and payment.payment_method == Payment.Method.COD
                        and not payment.cod_collected_at
                    ):
                        payment = None

                    if payment:

                        # PREVENT DUPLICATE RETURN REFUNDS
                        existing_item_refunds = (
                            Refund.objects.filter(
                                refund_type=Refund.RefundType.RETURN,
                                order_item_id__in=[
                                    item.id for item in return_items
                                ],
                            )
                            .exclude(
                                status=Refund.Status.FAILED
                            )
                        )

                        already_refunded_ids = set(
                            existing_item_refunds.values_list(
                                "order_item_id",
                                flat=True
                            )
                        )

                        new_refund_items = [
                            item for item in return_items
                            if item.id not in already_refunded_ids
                        ]

                        # ORIGINAL SUBTOTAL OF NON-CANCELLED ITEMS
                        total_subtotal = (
                            order.items.filter(
                                is_cancelled=False
                            ).aggregate(
                                total=Sum("subtotal")
                            )["total"] or Decimal("0.00")
                        )

                        previous_refunds = (
                            Refund.objects.filter(
                                payment=payment
                            )
                            .exclude(
                                status=Refund.Status.FAILED
                            )
                            .aggregate(
                                total=Sum("amount")
                            )["total"] or Decimal("0.00")
                        )

                        remaining_refundable = max(
                            Decimal("0.00"),
                            payment.amount - previous_refunds
                        )

                        if (
                            total_subtotal > 0
                            and remaining_refundable > 0
                        ):

                            for item in new_refund_items:

                                proportional_amount = (
                                    payment.amount
                                    * item.subtotal
                                    / total_subtotal
                                ).quantize(
                                    Decimal("0.01")
                                )

                                amount = min(
                                    proportional_amount,
                                    remaining_refundable
                                ).quantize(
                                    Decimal("0.01")
                                )

                                if amount <= 0:
                                    continue

                                refund = Refund.objects.create(
                                    order=order,
                                    order_item=item,
                                    payment=payment,
                                    refund_type=(
                                        Refund.RefundType.RETURN
                                    ),
                                    amount=amount,
                                    reason=(
                                        f"Return completed for "
                                        f"{item.product_name}"
                                    ),
                                    status=Refund.Status.PENDING,
                                    initiated_by=request.user,
                                )

                                created_refunds.append(refund.id)
                                remaining_refundable -= amount

                    # UPDATE PAYMENT REFUND STATUS
                    if created_refunds:
                        payment.status = Payment.Status.REFUND_PENDING
                        payment.save(
                            update_fields=[
                                "status",
                                "updated_at",
                            ]
                        )

                    # MARK RETURN COMPLETED
                    return_request.status = ReturnRequest.Status.COMPLETED
                    return_request.completed_at = timezone.now()

                    if "admin_note" in request.data:
                        return_request.admin_note = admin_note

                    return_request.save(
                        update_fields=[
                            "status",
                            "completed_at",
                            "admin_note",
                            "updated_at",
                        ]
                    )

            return Response(
                {
                    "message": "Return request updated successfully.",
                    "return_request_id": return_request.id,
                    "order_id": return_request.order_id,
                    "status": return_request.status,
                    "admin_note": return_request.admin_note,
                    "completed_at": return_request.completed_at,
                    "refund_ids": created_refunds,
                },
                status=status.HTTP_200_OK
            )

        except ReturnRequest.DoesNotExist:
            return Response(
                {"error": "Return request not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except Product.DoesNotExist:
            return Response(
                {"error": "Product not found."},
                status=status.HTTP_400_BAD_REQUEST
            )

        except serializers.ValidationError as exc:
            return Response(
                {"error": exc.detail},
                status=status.HTTP_400_BAD_REQUEST
            )

class InvoicePDFView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, order_id):

        from .models import Refund

        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can download invoices."},
                status=status.HTTP_403_FORBIDDEN
            )

        try:
            order = Order.objects.prefetch_related(
                "items",
                "payments",
            ).get(
                id=order_id,
                user=request.user
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        buffer = BytesIO()

        document = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            rightMargin=20 * mm,
            leftMargin=20 * mm,
            topMargin=20 * mm,
            bottomMargin=20 * mm,
        )

        styles = getSampleStyleSheet()

        title_style = ParagraphStyle(
            "InvoiceTitle",
            parent=styles["Title"],
            alignment=TA_CENTER,
            textColor=colors.HexColor("#5C3A2E"),
            fontSize=22,
            spaceAfter=15,
        )

        normal_style = styles["Normal"]
        elements = []

        elements.append(
            Paragraph("CRAFTOPIA", title_style)
        )

        elements.append(
            Paragraph(
                "INVOICE",
                ParagraphStyle(
                    "InvoiceHeading",
                    parent=styles["Heading2"],
                    alignment=TA_CENTER,
                    textColor=colors.HexColor("#8B6248"),
                )
            )
        )

        elements.append(Spacer(1, 15))

        order_data = [
            ["Order Number", f"CRP-{order.id:05d}"],
            [
                "Order Date",
                order.created_at.strftime("%d-%m-%Y")
            ],
            ["Order Status", escape(str(order.status))],
        ]

        if order.coupon_code:
            order_data.append([
                "Coupon Code",
                escape(str(order.coupon_code))
            ])

        order_table = Table(
            order_data,
            colWidths=[45 * mm, 115 * mm]
        )

        order_table.setStyle(TableStyle([
            (
                "BACKGROUND",
                (0, 0),
                (0, -1),
                colors.HexColor("#F8F4ED")
            ),
            (
                "TEXTCOLOR",
                (0, 0),
                (0, -1),
                colors.HexColor("#5C3A2E")
            ),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("PADDING", (0, 0), (-1, -1), 8),
        ]))

        elements.append(order_table)
        elements.append(Spacer(1, 15))

        elements.append(
            Paragraph(
                "Customer & Delivery Details",
                styles["Heading2"]
            )
        )

        address_text = (
            f"<b>{escape(str(order.full_name))}</b><br/>"
            f"{escape(str(order.phone))}<br/>"
            f"{escape(str(order.address_line))}<br/>"
            f"{escape(str(order.city))}, "
            f"{escape(str(order.state))} - "
            f"{escape(str(order.pincode))}"
        )

        elements.append(
            Paragraph(address_text, normal_style)
        )

        elements.append(Spacer(1, 20))

        elements.append(
            Paragraph("Order Items", styles["Heading2"])
        )

        item_data = [
            [
                "Product",
                "Unit Price",
                "Quantity",
                "Subtotal",
                "Status",
            ]
        ]

        for item in order.items.all():

            item_status = (
                "Cancelled" if item.is_cancelled else "Active"
            )

            item_data.append([
                Paragraph(
                    escape(str(item.product_name)),
                    normal_style
                ),
                f"INR {item.unit_price}",
                str(item.quantity),
                f"INR {item.subtotal}",
                item_status,
            ])

            if item.is_cancelled and item.cancellation_reason:
                item_data.append([
                    Paragraph(
                        (
                            "Cancellation reason: "
                            f"{escape(str(item.cancellation_reason))}"
                        ),
                        normal_style
                    ),
                    "",
                    "",
                    "",
                    "",
                ])

        item_table = Table(
            item_data,
            colWidths=[
                48 * mm,
                29 * mm,
                20 * mm,
                32 * mm,
                31 * mm,
            ],
            repeatRows=1,
        )

        item_table.setStyle(TableStyle([
            (
                "BACKGROUND",
                (0, 0),
                (-1, 0),
                colors.HexColor("#5C3A2E")
            ),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("PADDING", (0, 0), (-1, -1), 6),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ]))

        elements.append(item_table)
        elements.append(Spacer(1, 20))

        total_data = [
            ["Subtotal", f"INR {order.subtotal}"],
            [
                "Coupon Discount",
                f"- INR {order.discount_amount}"
            ],
            [
                "Shipping Charge",
                f"INR {order.shipping_charge}"
            ],
            ["Tax", f"INR {order.tax}"],
            ["Total Amount", f"INR {order.total_amount}"],
        ]

        total_table = Table(
            total_data,
            colWidths=[120 * mm, 40 * mm],
            hAlign="RIGHT",
        )

        total_table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("PADDING", (0, 0), (-1, -1), 8),
            (
                "BACKGROUND",
                (0, -1),
                (-1, -1),
                colors.HexColor("#F8F4ED")
            ),
            (
                "TEXTCOLOR",
                (0, -1),
                (-1, -1),
                colors.HexColor("#5C3A2E")
            ),
            (
                "FONTNAME",
                (0, -1),
                (-1, -1),
                "Helvetica-Bold"
            ),
        ]))

        elements.append(total_table)
        elements.append(Spacer(1, 20))

        # Payment details.
        elements.append(
            Paragraph("Payment Details", styles["Heading2"])
        )

        payment_data = [
            [
                "Payment Method",
                "Payment Amount",
                "Payment Status",
            ]
        ]

        for payment in order.payments.all():
            payment_data.append([
                escape(str(payment.payment_method)),
                f"INR {payment.amount}",
                escape(str(payment.status)),
            ])

        if len(payment_data) == 1:
            payment_data.append([
                "Not Available",
                "-",
                "Not Available",
            ])

        payment_table = Table(
            payment_data,
            colWidths=[55 * mm, 50 * mm, 55 * mm],
            repeatRows=1,
        )

        payment_table.setStyle(TableStyle([
            (
                "BACKGROUND",
                (0, 0),
                (-1, 0),
                colors.HexColor("#5C3A2E")
            ),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("PADDING", (0, 0), (-1, -1), 7),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))

        elements.append(payment_table)
        elements.append(Spacer(1, 20))

        # Refund details.
        refunds = Refund.objects.filter(
            order=order
        ).order_by("created_at", "id")

        if refunds.exists():

            elements.append(
                Paragraph("Refund Details", styles["Heading2"])
            )

            refund_data = [
                [
                    "Refund Type",
                    "Amount",
                    "Refund Status",
                ]
            ]

            for refund in refunds:
                refund_data.append([
                    escape(str(refund.refund_type)),
                    f"INR {refund.amount}",
                    escape(str(refund.status)),
                ])

            refund_table = Table(
                refund_data,
                colWidths=[55 * mm, 50 * mm, 55 * mm],
                repeatRows=1,
            )

            refund_table.setStyle(TableStyle([
                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.HexColor("#5C3A2E")
                ),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("PADDING", (0, 0), (-1, -1), 7),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]))

            elements.append(refund_table)
            elements.append(Spacer(1, 20))

        elements.append(
            Paragraph(
                "Thank you for shopping with Craftopia!",
                ParagraphStyle(
                    "Footer",
                    parent=normal_style,
                    alignment=TA_CENTER,
                    textColor=colors.HexColor("#8B6248"),
                )
            )
        )

        document.build(elements)

        pdf = buffer.getvalue()
        buffer.close()

        response = HttpResponse(
            pdf,
            content_type="application/pdf"
        )

        response["Content-Disposition"] = (
            f'attachment; filename="Craftopia_Invoice_{order.id}.pdf"'
        )

        return response


class AdminOrderListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):

        orders = Order.objects.select_related(
            "user"
        ).prefetch_related(
            "items",
            "payments"
        ).order_by("-created_at")

        # Search
        search = request.query_params.get("search", "").strip()
        order_status = request.query_params.get(
            "status", ""
        ).strip().upper()

        if search:
            order_search = Q(order_number__icontains=search)

            short_number = search.upper().removeprefix("CRP-")

            if short_number.isdigit():
                order_search |= Q(id=int(short_number))

            orders = orders.filter(
                order_search |
                Q(user__username__icontains=search) |
                Q(user__email__icontains=search) |
                Q(full_name__icontains=search) |
                Q(phone__icontains=search)
            )

        # Status filter
        if order_status:
            valid_statuses = [
                choice[0] for choice in Order.Status.choices
            ]

            if order_status not in valid_statuses:
                return Response(
                    {"error": "Invalid order status."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            orders = orders.filter(status=order_status)

        # Sorting
        sort_by = request.query_params.get(
            "sort_by", "created_at"
        )

        allowed_sort_fields = [
            "created_at",
            "total_amount",
            "status",
            "order_number",
        ]

        if sort_by not in allowed_sort_fields:
            return Response(
                {"error": "Invalid sorting field."},
                status=status.HTTP_400_BAD_REQUEST
            )

        sort_order = request.query_params.get(
            "sort_order", "desc"
        ).lower()

        if sort_order not in ["asc", "desc"]:
            return Response(
                {"error": "Invalid sorting order."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if sort_order == "desc":
            sort_by = f"-{sort_by}"

        orders = orders.order_by(sort_by, "-id")

        # Pagination
        try:
            page = max(1, int(request.query_params.get("page", 1)))
            page_size = int(
                request.query_params.get("page_size", 10)
            )

            if page_size < 1 or page_size > 50:
                raise ValueError

        except (ValueError, TypeError):
            return Response(
                {"error": "Invalid pagination parameters."},
                status=status.HTTP_400_BAD_REQUEST
            )

        paginator = Paginator(orders, page_size)
        current_page = paginator.get_page(page)

        result = []

        for order in current_page.object_list:

            result.append({
                "id": order.id,
                "order_number": f"CRP-{order.id:05d}",
                "customer": {
                    "id": order.user.id,
                    "username": order.user.username,
                    "first_name": order.user.first_name,
                    "last_name": order.user.last_name,
                    "email": order.user.email,
                },
                "full_name": order.full_name,
                "phone": order.phone,
                "address_line": order.address_line,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "subtotal": order.subtotal,
                "shipping_charge": order.shipping_charge,
                "tax": order.tax,
                "total_amount": order.total_amount,
                "status": order.status,
                "created_at": order.created_at,
                "items_count": order.items.count(),
            })

        return Response({
            "count": paginator.count,
            "total_pages": paginator.num_pages,
            "current_page": current_page.number,
            "page_size": page_size,
            "next": current_page.has_next(),
            "previous": current_page.has_previous(),
            "results": result,
        }, status=status.HTTP_200_OK)
    

class AdminOrderDetailView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, order_id):

        try:
            order = Order.objects.select_related(
                "user"
            ).prefetch_related(
                "items__product__images",
                "payments"
            ).get(id=order_id)

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        items = []

        for item in order.items.all():

            image_urls = []

            if item.product_id:
                for product_image in item.product.images.all():

                    if product_image.image:
                        image_urls.append(
                            request.build_absolute_uri(
                                product_image.image.url
                            )
                        )

            items.append({
                "id": item.id,
                "product_id": item.product_id,
                "product_name": item.product_name,
                "unit_price": item.unit_price,
                "quantity": item.quantity,
                "subtotal": item.subtotal,
                "images": image_urls,
                "image": image_urls[0] if image_urls else None,
                "is_cancelled": item.is_cancelled,
                "cancellation_reason": item.cancellation_reason,
                "cancelled_at": item.cancelled_at,
            })

        payments = []

        for payment in order.payments.all():

            payments.append({
                "id": payment.id,
                "payment_method": payment.payment_method,
                "amount": payment.amount,
                "status": payment.status,
                "cod_collected_at": payment.cod_collected_at,
                "cod_collected_by": (
                    payment.cod_collected_by.username
                    if payment.cod_collected_by else None
                ),
                "created_at": payment.created_at,
            })

        return Response(
            {
                "id": order.id,
                "order_number": f"CRP-{order.id:05d}",
                "customer": {
                    "id": order.user.id,
                    "username": order.user.username,
                    "first_name": order.user.first_name,
                    "last_name": order.user.last_name,
                    "email": order.user.email,
                },
                "delivery_address": {
                    "full_name": order.full_name,
                    "phone": order.phone,
                    "address_line": order.address_line,
                    "city": order.city,
                    "state": order.state,
                    "pincode": order.pincode,
                },
                "items": items,
                "subtotal": order.subtotal,
                "coupon_code": order.coupon_code,
                "discount_amount": order.discount_amount,
                "shipping_charge": order.shipping_charge,
                "tax": order.tax,
                "total_amount": order.total_amount,
                "status": order.status,
                "cancellation_reason": order.cancellation_reason,
                "payments": payments,
                "created_at": order.created_at,
                "updated_at": order.updated_at,
            },
            status=status.HTTP_200_OK
        )


class AdminOrderStatusUpdateView(APIView):
    permission_classes = [IsAdminUser]

    def patch(self, request, order_id):

        new_status = request.data.get("status", "").strip().upper()

        allowed_transitions = {
            Order.Status.CONFIRMED: Order.Status.SHIPPED,
            Order.Status.SHIPPED: Order.Status.OUT_FOR_DELIVERY,
            Order.Status.OUT_FOR_DELIVERY: Order.Status.DELIVERED,
        }

        try:
            order = Order.objects.get(id=order_id)

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        if new_status not in Order.Status.values:
            return Response(
                {"error": "Invalid order status."},
                status=status.HTTP_400_BAD_REQUEST
            )

        expected_status = allowed_transitions.get(order.status)

        if expected_status is None:
            return Response(
                {
                    "error": "This order cannot be updated.",
                    "current_status": order.status,
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        if new_status != expected_status:
            return Response(
                {
                    "error": "Invalid status transition.",
                    "current_status": order.status,
                    "allowed_next_status": expected_status,
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        order.status = new_status
        order.save(update_fields=["status", "updated_at"])

        return Response(
            {
                "message": "Order status updated successfully.",
                "order_id": order.id,
               "order_number": f"CRP-{order.id:05d}",
                "status": order.status,
            },
            status=status.HTTP_200_OK
        )



class AdminPaymentListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):

        from .models import Refund

        payments = Payment.objects.select_related(
            "order",
            "order__user"
        ).order_by("-created_at", "-id")

        search = request.query_params.get(
            "search", ""
        ).strip()

        payment_method = request.query_params.get(
            "method", ""
        ).strip().upper()

        payment_status = request.query_params.get(
            "status", ""
        ).strip().upper()

        # SEARCH
        if search:

            order_search = Q(
                order__order_number__icontains=search
            )

            short_number = search.upper().removeprefix("CRP-")

            if short_number.isdigit():
                order_search |= Q(
                    order__id=int(short_number)
                )

            payments = payments.filter(
                order_search
                | Q(order__user__username__icontains=search)
                | Q(order__user__email__icontains=search)
                | Q(order__full_name__icontains=search)
                | Q(order__phone__icontains=search)
                | Q(razorpay_order_id__icontains=search)
                | Q(razorpay_payment_id__icontains=search)
                | Q(razorpay_refund_id__icontains=search)
            )

        # PAYMENT METHOD FILTER
        if payment_method:

            valid_methods = [
                choice[0]
                for choice in Payment.Method.choices
            ]

            if payment_method not in valid_methods:
                return Response(
                    {"error": "Invalid payment method."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            payments = payments.filter(
                payment_method=payment_method
            )

        # PAYMENT STATUS FILTER
        if payment_status:

            valid_statuses = [
                choice[0]
                for choice in Payment.Status.choices
            ]

            if payment_status not in valid_statuses:
                return Response(
                    {"error": "Invalid payment status."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            payments = payments.filter(
                status=payment_status
            )

        payment_list = list(payments)

        # FETCH REFUNDS IN ONE QUERY
        payment_ids = [
            payment.id for payment in payment_list
        ]

        refunds = Refund.objects.filter(
            payment_id__in=payment_ids
        ).select_related(
            "order_item",
            "initiated_by"
        ).order_by("-created_at", "-id")

        refunds_by_payment = {}

        for refund in refunds:
            refunds_by_payment.setdefault(
                refund.payment_id, []
            ).append(refund)

        result = []

        for payment in payment_list:

            order = payment.order
            customer = order.user

            payment_refunds = refunds_by_payment.get(
                payment.id, []
            )

            refund_total = sum(
                (
                    refund.amount
                    for refund in payment_refunds
                    if refund.status == Refund.Status.PROCESSED
                ),
                Decimal("0.00")
            )

            pending_refund_total = sum(
                (
                    refund.amount
                    for refund in payment_refunds
                    if refund.status in [
                        Refund.Status.PENDING,
                        Refund.Status.PROCESSING,
                    ]
                ),
                Decimal("0.00")
            )

            refund_data = []

            for refund in payment_refunds:

                refund_data.append({
                    "id": refund.id,
                    "order_item_id": refund.order_item_id,
                    "refund_type": refund.refund_type,
                    "amount": refund.amount,
                    "status": refund.status,
                    "reason": refund.reason,
                    "admin_note": refund.admin_note,
                    "failure_reason": refund.failure_reason,
                    "razorpay_refund_id": (
                        refund.razorpay_refund_id
                    ),
                    "initiated_by": (
                        refund.initiated_by.username
                        if refund.initiated_by else None
                    ),
                    "created_at": refund.created_at,
                    "processed_at": refund.processed_at,
                })

            result.append({
                "id": payment.id,
                "order": {
                    "id": order.id,
                    "order_number": f"CRP-{order.id:05d}",
                    "total_amount": order.total_amount,
                    "order_status": order.status,
                },
                "customer": {
                    "id": customer.id,
                    "username": customer.username,
                    "first_name": customer.first_name,
                    "last_name": customer.last_name,
                    "email": customer.email,
                },
                "payment_method": payment.payment_method,
                "amount": payment.amount,
                "status": payment.status,
                "razorpay_order_id": payment.razorpay_order_id,
                "razorpay_payment_id": payment.razorpay_payment_id,
                "razorpay_refund_id": payment.razorpay_refund_id,
                "signature_verified": payment.signature_verified,
                "failure_reason": payment.failure_reason,
                "refund_total": refund_total,
                "pending_refund_total": pending_refund_total,
                "refunds": refund_data,
                "created_at": payment.created_at,
                "updated_at": payment.updated_at,
            })

        return Response(
            result,
            status=status.HTTP_200_OK
        )

# ---------------------------------------------------------
# ARTISAN ORDER APIs
# ---------------------------------------------------------

def get_artisan_item_data(item, request):
    """
    Return one artisan's order item and its product images.
    """

    image_urls = []

    if item.product_id:

        for product_image in item.product.images.all():

            if product_image.image:
                image_urls.append(
                    request.build_absolute_uri(
                        product_image.image.url
                    )
                )

    return {
        "id": item.id,
        "product_id": item.product_id,
        "product_name": item.product_name,
        "unit_price": item.unit_price,
        "quantity": item.quantity,
        "subtotal": item.subtotal,
        "images": image_urls,
        "image": image_urls[0] if image_urls else None,
    }
class ArtisanOrderListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):

        # Only artisans can access this API
        if request.user.role != "ARTISAN":
            return Response(
                {"error": "Only artisans can view orders."},
                status=status.HTTP_403_FORBIDDEN
            )

        artisan = ArtisanProfile.objects.filter(
            user=request.user,
            verification_status="APPROVED"
        ).first()

        if not artisan or not request.user.is_active:
            return Response(
                {"error": "Approved artisan profile not found."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Get only this artisan's order items
        artisan_items = OrderItem.objects.filter(
            product__artisan=artisan
        ).select_related(
            "product"
        ).prefetch_related(
            "product__images"
        ).order_by("id")

        # Get only orders containing this artisan's products
        all_orders = Order.objects.filter(
            items__product__artisan=artisan
        ).distinct()

        # Overall statistics (not affected by search or status filter)
        total_orders = all_orders.count()

        active_orders = all_orders.exclude(
            status__in=[
                Order.Status.DELIVERED,
                Order.Status.CANCELLED,
            ]
        ).count()

        completed_orders = all_orders.filter(
            status=Order.Status.DELIVERED
        ).count()

        total_items = OrderItem.objects.filter(
            product__artisan=artisan
        ).aggregate(
            total=Sum("quantity")
        )["total"] or 0

        summary = {
            "total_orders": total_orders,
            "active_orders": active_orders,
            "completed_orders": completed_orders,
            "total_items": total_items,
        }

        # Prepare orders with only this artisan's items
        orders = all_orders.prefetch_related(
            Prefetch(
                "items",
                queryset=artisan_items,
                to_attr="artisan_order_items"
            )
        ).order_by("-created_at")

        # Search
        search = request.query_params.get(
            "search", ""
        ).strip()

        if search:
            order_search = Q(order_number__icontains=search)

            short_number = search.upper().removeprefix("CRP-")

            if short_number.isdigit():
                order_search |= Q(id=int(short_number))

            orders = orders.filter(
                order_search |
                Q(full_name__icontains=search) |
                Q(phone__icontains=search) |
                Q(items__product_name__icontains=search)
            ).distinct()

        # Filter by order status
        status_filter = request.query_params.get(
            "status", ""
        ).strip().upper()

        if status_filter:
            valid_statuses = [
                choice[0] for choice in Order.Status.choices
            ]

            if status_filter not in valid_statuses:
                return Response(
                    {"error": "Invalid order status."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            orders = orders.filter(
                status=status_filter
            )

        # Pagination
        try:
            page_size = int(
                request.query_params.get("page_size", 10)
            )
        except (TypeError, ValueError):
            page_size = 10

        page_size = max(1, min(page_size, 50))

        paginator = Paginator(orders, page_size)

        page_number = request.query_params.get("page", 1)
        page_obj = paginator.get_page(page_number)

        result = []

        for order in page_obj.object_list:

            items = order.artisan_order_items

            artisan_subtotal = sum(
                (item.subtotal for item in items),
                Decimal("0.00")
            )

            total_quantity = sum(
                item.quantity for item in items
            )

            result.append({
                "id": order.id,
                "order_number": f"CRP-{order.id:05d}",

                "customer": {
                    "full_name": order.full_name,
                },

                "delivery_address": {
                    "full_name": order.full_name,
                    "phone": order.phone,
                    "address_line": order.address_line,
                    "city": order.city,
                    "state": order.state,
                    "pincode": order.pincode,
                },

                "items": [
                    get_artisan_item_data(item, request)
                    for item in items
                ],

                "items_count": len(items),
                "total_quantity": total_quantity,
                "artisan_subtotal": artisan_subtotal,
                "order_status": order.status,
                "created_at": order.created_at,
            })

        return Response(
            {
                "count": paginator.count,
                "page": page_obj.number,
                "page_size": page_size,
                "total_pages": paginator.num_pages,
                "next": (
                    page_obj.next_page_number()
                    if page_obj.has_next()
                    else None
                ),
                "previous": (
                    page_obj.previous_page_number()
                    if page_obj.has_previous()
                    else None
                ),
                "summary": summary,
                "results": result,
            },
            status=status.HTTP_200_OK
        )

class ArtisanOrderDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, order_id):

        if request.user.role != "ARTISAN":
            return Response(
                {"error": "Only artisans can view order details."},
                status=status.HTTP_403_FORBIDDEN
            )

        artisan = ArtisanProfile.objects.filter(
            user=request.user,
            verification_status="APPROVED"
        ).first()

        if not artisan or not request.user.is_active:
            return Response(
                {"error": "Approved artisan profile not found."},
                status=status.HTTP_403_FORBIDDEN
            )

        try:
            order = Order.objects.prefetch_related(
                Prefetch(
                    "items",
                    queryset=OrderItem.objects.filter(
                        product__artisan=artisan
                    ).select_related(
                        "product"
                    ).prefetch_related(
                        "product__images"
                    ),
                    to_attr="artisan_order_items"
                )
            ).get(
                id=order_id,
                items__product__artisan=artisan
            )

        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        items = order.artisan_order_items

        artisan_subtotal = sum(
            (item.subtotal for item in items),
            Decimal("0.00")
        )

        result = {
            "id": order.id,
            "order_number": f"CRP-{order.id:05d}",

            "customer": {
                "full_name": order.full_name,
            },

            "delivery_address": {
                "full_name": order.full_name,
                "phone": order.phone,
                "address_line": order.address_line,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
            },

            "items": [
                get_artisan_item_data(item, request)
                for item in items
            ],

            "items_count": len(items),
            "artisan_subtotal": artisan_subtotal,
            "order_status": order.status,

            "created_at": order.created_at,
            "updated_at": order.updated_at,
        }

        return Response(
            result,
            status=status.HTTP_200_OK
        )




class MarkCODPaymentCollectedView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, payment_id):

        from .models import Refund

        try:
            with transaction.atomic():

                payment = Payment.objects.select_for_update().select_related(
                    "order"
                ).get(id=payment_id)

                if payment.payment_method != Payment.Method.COD:
                    return Response(
                        {"error": "This is not a COD payment."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if payment.cod_collected_at:
                    return Response(
                        {"error": "This COD payment is already collected."},
                        status=status.HTTP_409_CONFLICT
                    )

                if payment.status != Payment.Status.PENDING:
                    return Response(
                        {"error": "This payment cannot be marked as collected."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if payment.order.status != Order.Status.DELIVERED:
                    return Response(
                        {
                            "error": (
                                "COD payment can be collected only "
                                "after the order is delivered."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                has_pending_refunds = Refund.objects.filter(
                    payment=payment,
                    status__in=[
                        Refund.Status.PENDING,
                        Refund.Status.PROCESSING,
                    ]
                ).exists()

                if has_pending_refunds:
                    payment.status = Payment.Status.REFUND_PENDING
                else:
                    payment.status = Payment.Status.SUCCESS

                payment.cod_collected_at = timezone.now()
                payment.cod_collected_by = request.user

                payment.save(
                    update_fields=[
                        "status",
                        "cod_collected_at",
                        "cod_collected_by",
                        "updated_at",
                    ]
                )

            return Response(
                {
                    "message": "COD payment marked as collected successfully.",
                    "payment_id": payment.id,
                    "status": payment.status,
                    "cod_collected_at": payment.cod_collected_at,
                    "cod_collected_by": request.user.username,
                },
                status=status.HTTP_200_OK
            )

        except Payment.DoesNotExist:
            return Response(
                {"error": "Payment not found."},
                status=status.HTTP_404_NOT_FOUND
            )


# ==========================================
# COUPON VIEWS
# ==========================================

class ApplyCouponView(APIView):
    """
    Customer endpoint to validate and preview coupon discount against cart or buy-now item.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can apply coupons."},
                status=status.HTTP_403_FORBIDDEN
            )

        serializer = ApplyCouponSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        coupon_code = data["code"].strip()
        product_id = data.get("product_id")
        quantity = data.get("quantity", 1)

        eligible_subtotal = Decimal("0.00")

        if product_id:
            try:
                product = Product.objects.select_related("category", "artisan__user").get(id=product_id)
            except Product.DoesNotExist:
                return Response(
                    {"error": "Product not found."},
                    status=status.HTTP_404_NOT_FOUND
                )

            is_available = (
                product.is_published
                and not product.is_deleted
                and not product.category.is_deleted
                and product.artisan.verification_status == "APPROVED"
                and product.artisan.user.is_active
                and product.stock >= quantity
            )
            if not is_available:
                return Response(
                    {"error": f"{product.name} is unavailable or has insufficient stock."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            unit_price = (
                product.discount_price
                if (product.discount_price is not None and product.discount_price < product.price)
                else product.price
            )
            eligible_subtotal = unit_price * quantity
        else:
            try:
                cart = Cart.objects.prefetch_related(
                    "items__product__category",
                    "items__product__artisan__user"
                ).get(user=request.user)
            except Cart.DoesNotExist:
                return Response(
                    {"error": "Your cart is empty."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            cart_items = list(cart.items.all())
            if not cart_items:
                return Response(
                    {"error": "Your cart is empty."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            for item in cart_items:
                product = item.product
                is_available = (
                    product.is_published
                    and not product.is_deleted
                    and not product.category.is_deleted
                    and product.artisan.verification_status == "APPROVED"
                    and product.artisan.user.is_active
                    and product.stock > 0
                    and item.quantity > 0
                    and item.quantity <= product.stock
                )
                if not is_available:
                    return Response(
                        {"error": f"{product.name} is unavailable or has insufficient stock."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                unit_price = (
                    product.discount_price
                    if (product.discount_price is not None and product.discount_price < product.price)
                    else product.price
                )
                eligible_subtotal += unit_price * item.quantity

        if eligible_subtotal <= Decimal("0.00"):
            return Response(
                {"error": "No eligible items for coupon application."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            coupon_calc = validate_and_calculate_coupon(
                coupon_code=coupon_code,
                user=request.user,
                eligible_subtotal=eligible_subtotal,
                lock=False,
            )
        except DjangoValidationError as err:
            error_msg = err.message_dict.get("coupon_code", [str(err)])[0] if hasattr(err, "message_dict") else str(err)
            return Response({"error": error_msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                "valid": True,
                "coupon": {
                    "id": coupon_calc["coupon"].id,
                    "code": coupon_calc["coupon_code"],
                    "discount_type": coupon_calc["discount_type"],
                    "discount_value": str(coupon_calc["discount_value"]),
                    "discount_amount": str(coupon_calc["discount_amount"]),
                    "eligible_subtotal": str(coupon_calc["eligible_subtotal"]),
                    "new_subtotal": str(coupon_calc["new_subtotal"]),
                },
                "message": f"Coupon {coupon_calc['coupon_code']} applied successfully! You saved ₹{coupon_calc['discount_amount']:.2f}.",
            },
            status=status.HTTP_200_OK
        )

class AvailableCouponsView(APIView):
    """
    Returns currently available coupons for the logged-in customer.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if request.user.role != "CUSTOMER":
            return Response(
                {"error": "Only customers can view available coupons."},
                status=status.HTTP_403_FORBIDDEN
            )

        now = timezone.now()

        coupons = Coupon.objects.filter(
            is_active=True,
            is_deleted=False,
            start_date__lte=now,
            expiry_date__gte=now,
        ).order_by("expiry_date")

        available_coupons = []

        for coupon in coupons:
            total_usage = CouponUsage.objects.filter(
                coupon=coupon
            ).count()

            current_total_usage = max(
                coupon.total_used_count,
                total_usage
            )

            if (
                coupon.max_total_usage is not None
                and current_total_usage >= coupon.max_total_usage
            ):
                continue

            customer_usage = CouponUsage.objects.filter(
                coupon=coupon,
                user=request.user
            ).count()

            if customer_usage >= coupon.max_usage_per_customer:
                continue

            available_coupons.append(coupon)

        serializer = AvailableCouponSerializer(
            available_coupons,
            many=True
        )

        return Response(
            {
                "count": len(available_coupons),
                "coupons": serializer.data
            },
            status=status.HTTP_200_OK
        )


class AdminCouponListCreateView(APIView):
    """
    Admin endpoint to list all coupons and create a new coupon.
    """
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = Coupon.objects.filter(is_deleted=False).prefetch_related("usages").order_by("-created_at")

        search = request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(code__icontains=search)

        status_filter = request.query_params.get("status", "").strip().lower()
        now = timezone.now()
        if status_filter == "active":
            qs = qs.filter(is_active=True, expiry_date__gte=now)
        elif status_filter == "inactive":
            qs = qs.filter(is_active=False)
        elif status_filter == "expired":
            qs = qs.filter(expiry_date__lt=now)

        serializer = CouponAdminSerializer(qs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request):
        serializer = CouponAdminSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        coupon = serializer.save()
        return Response(
            CouponAdminSerializer(coupon).data,
            status=status.HTTP_201_CREATED
        )


class AdminCouponDetailView(APIView):
    """
    Admin endpoint to retrieve, update, or soft-delete a coupon.
    """
    permission_classes = [IsAdminUser]

    def get_object(self, pk):
        try:
            return Coupon.objects.prefetch_related("usages__user", "usages__order").get(pk=pk, is_deleted=False)
        except Coupon.DoesNotExist:
            return None

    def get(self, request, pk):
        coupon = self.get_object(pk)
        if not coupon:
            return Response({"error": "Coupon not found."}, status=status.HTTP_404_NOT_FOUND)

        serializer = CouponAdminSerializer(coupon)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def patch(self, request, pk):
        coupon = self.get_object(pk)
        if not coupon:
            return Response({"error": "Coupon not found."}, status=status.HTTP_404_NOT_FOUND)

        serializer = CouponAdminSerializer(coupon, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated_coupon = serializer.save()
        return Response(CouponAdminSerializer(updated_coupon).data, status=status.HTTP_200_OK)

    def delete(self, request, pk):
        coupon = self.get_object(pk)
        if not coupon:
            return Response({"error": "Coupon not found."}, status=status.HTTP_404_NOT_FOUND)

        coupon.is_deleted = True
        coupon.is_active = False
        coupon.save(update_fields=["is_deleted", "is_active", "updated_at"])
        return Response(
            {"message": f"Coupon {coupon.code} has been successfully deleted."},
            status=status.HTTP_200_OK
        )
class AdminCouponToggleStatusView(APIView):
    """
    Admin endpoint to quickly toggle a coupon's active / inactive status.
    """
    permission_classes = [IsAdminUser]
    def patch(self, request, pk):
        try:
            coupon = Coupon.objects.get(pk=pk, is_deleted=False)
        except Coupon.DoesNotExist:
            return Response({"error": "Coupon not found."}, status=status.HTTP_404_NOT_FOUND)

        coupon.is_active = not coupon.is_active
        coupon.save(update_fields=["is_active", "updated_at"])

        status_text = "activated" if coupon.is_active else "deactivated"
        return Response(
            {
                "message": f"Coupon {coupon.code} {status_text} successfully.",
                "is_active": coupon.is_active,
                "id": coupon.id,
            },
            status=status.HTTP_200_OK
        )




class AdminRefundProcessView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, refund_id):

        from .models import Refund, Payment
        from .refund_services import (
            initiate_razorpay_refund,
            update_payment_refund_status,
        )
        from django.core.exceptions import ValidationError

        try:
            with transaction.atomic():

                refund = (
                    Refund.objects.select_for_update()
                    .select_related("payment", "order")
                    .get(id=refund_id)
                )

                payment = Payment.objects.select_for_update().get(
                    id=refund.payment_id
                )

                if refund.status == Refund.Status.PROCESSED:
                    return Response(
                        {"error": "This refund has already been processed."},
                        status=status.HTTP_409_CONFLICT
                    )

                if refund.status == Refund.Status.PROCESSING:
                    return Response(
                        {
                            "error": (
                                "This refund is already processing. "
                                "Verify its status before retrying."
                            )
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                if refund.status == Refund.Status.FAILED:
                    return Response(
                        {
                            "error": (
                                "This refund previously failed or its "
                                "outcome is uncertain. Verify the Razorpay "
                                "dashboard before allowing another attempt."
                            )
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                if refund.status != Refund.Status.PENDING:
                    return Response(
                        {
                            "error": (
                                "This refund is not available "
                                "for processing."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                # COD REFUND
                if payment.payment_method == Payment.Method.COD:

                    if not payment.cod_collected_at:
                        return Response(
                            {
                                "error": (
                                    "COD payment must be collected "
                                    "before processing a refund."
                                )
                            },
                            status=status.HTTP_400_BAD_REQUEST
                        )

                    previous_refunds = (
                        Refund.objects.filter(
                            payment=payment,
                            status__in=[
                                Refund.Status.PENDING,
                                Refund.Status.PROCESSING,
                                Refund.Status.PROCESSED,
                            ]
                        )
                        .exclude(id=refund.id)
                        .aggregate(
                            total=Sum("amount")
                        )["total"] or Decimal("0.00")
                    )

                    if previous_refunds + refund.amount > payment.amount:
                        return Response(
                            {
                                "error": (
                                    "Refund amount exceeds the "
                                    "remaining collected amount."
                                )
                            },
                            status=status.HTTP_400_BAD_REQUEST
                        )

                    # Admin confirms manual refund.
                    refund.status = Refund.Status.PROCESSED
                    refund.processed_at = timezone.now()
                    refund.admin_note = (
                        f"{refund.admin_note or ''}\n"
                        "Manually refunded by admin."
                    ).strip()

                    refund.save(
                        update_fields=[
                            "status",
                            "processed_at",
                            "admin_note",
                            "updated_at",
                        ]
                    )

                    update_payment_refund_status(payment)

                    return Response(
                        {
                            "message": (
                                "COD refund marked as manually processed."
                            ),
                            "refund_id": refund.id,
                            "refund_status": refund.status,
                            "amount": refund.amount,
                            "payment_status": payment.status,
                        },
                        status=status.HTTP_200_OK
                    )

                # RAZORPAY REFUND
                if payment.payment_method != Payment.Method.RAZORPAY:
                    return Response(
                        {"error": "Unsupported payment method."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if payment.status not in [
                    Payment.Status.SUCCESS,
                    Payment.Status.REFUND_PENDING,
                    Payment.Status.REFUND_FAILED,
                ]:
                    return Response(
                        {
                            "error": (
                                "This payment is not eligible "
                                "for refund processing."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if not payment.razorpay_payment_id:
                    return Response(
                        {"error": "Razorpay payment ID is missing."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                refund_id_value = refund.id

            # INITIATE RAZORPAY REFUND
            try:
                initiate_razorpay_refund(refund_id_value)

            except ValidationError as exc:
                return Response(
                    {"error": str(exc)},
                    status=status.HTTP_400_BAD_REQUEST
                )

            except Exception:
                # Keep uncertain outcomes for manual verification.
                return Response(
                    {
                        "error": (
                            "Unable to confirm the Razorpay refund "
                            "result. Check the Razorpay dashboard "
                            "before retrying."
                        ),
                        "refund_id": refund_id_value,
                    },
                    status=status.HTTP_502_BAD_GATEWAY
                )

            refund = Refund.objects.select_related("payment").get(
                id=refund_id_value
            )

            payment = refund.payment

            if refund.status == Refund.Status.PROCESSED:
                message = "Refund processed successfully."

            elif refund.status == Refund.Status.PROCESSING:
                message = (
                    "Refund submitted to Razorpay and is awaiting "
                    "confirmation."
                )

            else:
                message = "Refund status updated."

            return Response(
                {
                    "message": message,
                    "refund_id": refund.id,
                    "razorpay_refund_id": refund.razorpay_refund_id,
                    "refund_amount": refund.amount,
                    "refund_status": refund.status,
                    "payment_status": payment.status,
                },
                status=status.HTTP_200_OK
            )

        except Refund.DoesNotExist:
            return Response(
                {"error": "Refund not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except Payment.DoesNotExist:
            return Response(
                {"error": "Payment not found."},
                status=status.HTTP_404_NOT_FOUND
            )

class AdminRefundRefreshView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, refund_id):

        from .models import Refund
        from .refund_services import refresh_razorpay_refund
        from django.core.exceptions import ValidationError

        try:
            response = refresh_razorpay_refund(refund_id)

            refund = Refund.objects.select_related(
                "payment"
            ).get(id=refund_id)

            if refund.status == Refund.Status.PROCESSED:
                message = "Refund processed successfully."

            elif refund.status == Refund.Status.FAILED:
                message = "Razorpay reported that the refund failed."

            else:
                message = (
                    "Refund is still awaiting confirmation "
                    "from Razorpay."
                )

            return Response(
                {
                    "message": message,
                    "refund_id": refund.id,
                    "razorpay_refund_id": refund.razorpay_refund_id,
                    "refund_amount": refund.amount,
                    "refund_status": refund.status,
                    "payment_status": refund.payment.status,
                    "razorpay_status": response.get("status"),
                    "failure_reason": refund.failure_reason,
                },
                status=status.HTTP_200_OK
            )

        except Refund.DoesNotExist:
            return Response(
                {"error": "Refund not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        except ValidationError as exc:
            return Response(
                {"error": str(exc)},
                status=status.HTTP_400_BAD_REQUEST
            )

        except Exception:
            return Response(
                {
                    "error": (
                        "Unable to refresh refund status "
                        "from Razorpay. Please try again later."
                    )
                },
                status=status.HTTP_502_BAD_GATEWAY
            )
