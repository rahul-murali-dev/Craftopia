import React, { useEffect, useState } from "react";
import {
  CreditCard,
  Search,
  RefreshCw,
  CheckCircle,
  Clock,
  Wallet,
  ShieldCheck,
  ChevronDown,
  ChevronUp,
  Receipt,
  RotateCcw,
} from "lucide-react";

import api from "../config/axiosInstance";

const formatPrice = (price) =>
  new Intl.NumberFormat("en-IN", {
    style: "currency",
    currency: "INR",
    maximumFractionDigits: 2,
  }).format(Number(price || 0));

const formatDate = (date) => {
  if (!date) return "-";

  const parsedDate = new Date(date);

  if (Number.isNaN(parsedDate.getTime())) return "-";

  return new Intl.DateTimeFormat("en-IN", {
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(parsedDate);
};

const PAYMENT_STATUS_STYLES = {
  PENDING: "bg-amber-50 text-amber-700 border-amber-200",
  SUCCESS: "bg-green-50 text-green-700 border-green-200",
  FAILED: "bg-red-50 text-red-700 border-red-200",
  REFUND_PENDING: "bg-orange-50 text-orange-700 border-orange-200",
  REFUND_FAILED: "bg-red-50 text-red-700 border-red-200",
  REFUNDED: "bg-purple-50 text-purple-700 border-purple-200",
};

const REFUND_STATUS_STYLES = {
  PENDING: "bg-amber-50 text-amber-700 border-amber-200",
  PROCESSING: "bg-blue-50 text-blue-700 border-blue-200",
  PROCESSED: "bg-green-50 text-green-700 border-green-200",
  FAILED: "bg-red-50 text-red-700 border-red-200",
};

const PAYMENT_STATUSES = [
  "PENDING",
  "SUCCESS",
  "FAILED",
  "REFUND_PENDING",
  "REFUND_FAILED",
  "REFUNDED",
];

function AdminPaymentsPage() {
  const [payments, setPayments] = useState([]);

  const [search, setSearch] = useState("");
  const [method, setMethod] = useState("");
  const [status, setStatus] = useState("");

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const [collectingPaymentId, setCollectingPaymentId] = useState(null);
  const [processingRefundId, setProcessingRefundId] = useState(null);
  const [refreshingRefundId, setRefreshingRefundId] = useState(null);

  const [expandedPaymentId, setExpandedPaymentId] = useState(null);

  const [actionMessage, setActionMessage] = useState("");
  const [actionError, setActionError] = useState("");

  const fetchPayments = async (
    searchValue = search,
    methodValue = method,
    statusValue = status
  ) => {
    try {
      setLoading(true);
      setError("");

      const params = {};

      if (searchValue.trim()) {
        params.search = searchValue.trim();
      }

      if (methodValue) {
        params.method = methodValue;
      }

      if (statusValue) {
        params.status = statusValue;
      }

      const response = await api.get("/orders/admin/payments/", {
        params,
      });

      const data = response.data;

      setPayments(
        Array.isArray(data) ? data : data.results || []
      );
    } catch (err) {
      console.error("Admin payments error:", err);

      setError(
        err.response?.data?.error ||
          err.response?.data?.detail ||
          "Unable to load payments. Please try again."
      );
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchPayments();
  }, [method, status]);

  const handleSearch = (event) => {
    event.preventDefault();
    fetchPayments(search, method, status);
  };

  const handleClearFilters = () => {
    setSearch("");
    setMethod("");
    setStatus("");
    fetchPayments("", "", "");
  };

  const handleMarkCODCollected = async (paymentId) => {
    try {
      setCollectingPaymentId(paymentId);
      setActionMessage("");
      setActionError("");

      const response = await api.post(
        `/orders/admin/payments/${paymentId}/collect-cod/`
      );

      setActionMessage(
        response.data?.message ||
          "COD payment marked as collected successfully."
      );

      await fetchPayments();
    } catch (err) {
      console.error("COD collection error:", err);

      setActionError(
        err.response?.data?.error ||
          err.response?.data?.detail ||
          "Unable to update COD payment. Please try again."
      );
    } finally {
      setCollectingPaymentId(null);
    }
  };

  const handleProcessRefund = async (payment, refund) => {
    if (refund.status !== "PENDING") {
      setActionError("Only pending refunds can be processed.");
      return;
    }

    if (
      payment.payment_method === "COD" &&
      !payment.cod_collected_at
    ) {
      setActionError(
        "COD payment must be collected before processing its refund."
      );
      return;
    }

    const confirmed = window.confirm(
      `Process refund of ${formatPrice(refund.amount)} for Order ${
        payment.order?.order_number || payment.order?.id || ""
      }?`
    );

    if (!confirmed) return;

    try {
      setProcessingRefundId(refund.id);
      setActionMessage("");
      setActionError("");

      const response = await api.post(
        `/orders/admin/refunds/${refund.id}/process/`
      );

      setActionMessage(
        response.data?.message ||
          "Refund processing request submitted successfully."
      );

      await fetchPayments();
    } catch (err) {
      console.error("Refund processing error:", err);

      setActionError(
        err.response?.data?.error ||
          err.response?.data?.detail ||
          err.response?.data?.message ||
          "Unable to process refund. Please try again."
      );

      await fetchPayments();
    } finally {
      setProcessingRefundId(null);
    }
  };

  const handleRefreshRefund = async (refundId) => {
    try {
      setRefreshingRefundId(refundId);
      setActionMessage("");
      setActionError("");

      const response = await api.post(
        `/orders/admin/refunds/${refundId}/refresh/`
      );

      setActionMessage(
        response.data?.message ||
          "Refund status refreshed successfully."
      );

      await fetchPayments();
    } catch (err) {
      console.error("Refund refresh error:", err);

      setActionError(
        err.response?.data?.error ||
          err.response?.data?.detail ||
          "Unable to refresh refund status. Please try again."
      );

      await fetchPayments();
    } finally {
      setRefreshingRefundId(null);
    }
  };

  const togglePaymentDetails = (paymentId) => {
    setExpandedPaymentId((current) =>
      current === paymentId ? null : paymentId
    );
  };

  const displayStatus = (value) =>
    value?.replaceAll("_", " ") || "-";

  const successfulPayments = payments.filter(
    (payment) => payment.status === "SUCCESS"
  ).length;

  const pendingPayments = payments.filter(
    (payment) => payment.status === "PENDING"
  ).length;

  const failedPayments = payments.filter(
    (payment) =>
      payment.status === "FAILED" ||
      payment.status === "REFUND_FAILED"
  ).length;

  const totalAmount = payments
    .filter((payment) => payment.status === "SUCCESS")
    .reduce(
      (total, payment) => total + Number(payment.amount || 0),
      0
    );

  const getCustomerName = (customer) =>
    `${customer?.first_name || ""} ${
      customer?.last_name || ""
    }`.trim() ||
    customer?.username ||
    "Customer";

  const getMethodLabel = (payment) =>
    payment.payment_method === "RAZORPAY"
      ? "Razorpay"
      : "Cash on Delivery";

  const getRefundReason = (refund) => {
    if (refund.reason) return refund.reason;

    if (typeof refund.notes === "string") {
      return refund.notes;
    }

    if (refund.notes && typeof refund.notes === "object") {
      return (
        refund.notes.reason ||
        refund.notes.admin_note ||
        refund.notes.failure_reason ||
        "-"
      );
    }

    return "-";
  };

  const getRefundFailureReason = (refund) => {
    if (refund.failure_reason) return refund.failure_reason;

    if (refund.notes && typeof refund.notes === "object") {
      return refund.notes.failure_reason || "";
    }

    return "";
  };

  return (
    <div className="min-h-screen bg-[#F8F4ED]">
      <main className="space-y-8 px-4 py-6 sm:px-6 lg:px-10 lg:py-8">

        {/* Header */}

        <section className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
          <div>
            <p className="mb-2 text-xs font-semibold uppercase tracking-widest text-[#B87552]">
              Administration
            </p>

            <h1 className="font-serif text-3xl font-bold text-[#30231E] md:text-4xl">
              Payment Management
            </h1>

            <p className="mt-2 text-sm text-[#8B6248]">
              Monitor customer payments, transaction records and refund details.
            </p>
          </div>

          <button
            type="button"
            onClick={() => fetchPayments()}
            disabled={loading}
            className="flex items-center gap-2 rounded-lg border border-[#5C3A2E]/15 bg-white px-4 py-3 text-sm font-medium text-[#5C3A2E] hover:bg-[#F8F4ED] disabled:opacity-50"
          >
            <RefreshCw
              className={`h-4 w-4 ${
                loading ? "animate-spin" : ""
              }`}
            />
            Refresh
          </button>
        </section>

        {/* Summary Cards */}

        <section className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
          <SummaryCard
            icon={<CreditCard className="h-5 w-5 text-[#5C3A2E]" />}
            label="Payments Found"
            value={payments.length}
            iconBg="bg-[#B87552]/15"
          />

          <SummaryCard
            icon={<CheckCircle className="h-5 w-5 text-green-700" />}
            label="Successful Payments"
            value={successfulPayments}
            iconBg="bg-green-100"
          />

          <SummaryCard
            icon={<Clock className="h-5 w-5 text-amber-700" />}
            label="Pending Payments"
            value={pendingPayments}
            iconBg="bg-amber-100"
          />

          <SummaryCard
            icon={<Wallet className="h-5 w-5 text-[#5C3A2E]" />}
            label="Successful Amount"
            value={formatPrice(totalAmount)}
            iconBg="bg-[#B87552]/15"
          />
        </section>

        {/* Additional Summary */}

        <section className="grid grid-cols-1 gap-4 sm:grid-cols-3">
          <div className="rounded-xl border border-[#5C3A2E]/10 bg-white p-4">
            <p className="text-sm text-[#8B6248]">
              Razorpay Transactions
            </p>
            <p className="mt-1 text-xl font-bold text-[#30231E]">
              {
                payments.filter(
                  (payment) =>
                    payment.payment_method === "RAZORPAY"
                ).length
              }
            </p>
          </div>

          <div className="rounded-xl border border-[#5C3A2E]/10 bg-white p-4">
            <p className="text-sm text-[#8B6248]">
              COD Orders
            </p>
            <p className="mt-1 text-xl font-bold text-[#30231E]">
              {
                payments.filter(
                  (payment) => payment.payment_method === "COD"
                ).length
              }
            </p>
          </div>

          <div className="rounded-xl border border-[#5C3A2E]/10 bg-white p-4">
            <p className="text-sm text-[#8B6248]">
              Failed Transactions
            </p>
            <p className="mt-1 text-xl font-bold text-red-700">
              {failedPayments}
            </p>
          </div>
        </section>

        {/* Search and Filters */}

        <section className="rounded-xl border border-[#5C3A2E]/10 bg-white p-5 shadow-sm">
          <form
            onSubmit={handleSearch}
            className="grid grid-cols-1 gap-4 md:grid-cols-3"
          >
            <div>
              <label className="mb-2 block text-sm font-medium text-[#30231E]">
                Search Payments
              </label>

              <div className="flex items-center gap-2 rounded-lg border border-gray-300 px-3 focus-within:border-[#8B6248]">
                <Search className="h-5 w-5 text-[#8B6248]" />

                <input
                  type="text"
                  value={search}
                  onChange={(event) =>
                    setSearch(event.target.value)
                  }
                  placeholder="Order number, customer or transaction ID..."
                  className="w-full py-3 text-sm outline-none"
                />
              </div>
            </div>

            <div>
              <label className="mb-2 block text-sm font-medium text-[#30231E]">
                Payment Method
              </label>

              <select
                value={method}
                onChange={(event) =>
                  setMethod(event.target.value)
                }
                className="w-full rounded-lg border border-gray-300 px-3 py-3 text-sm outline-none focus:border-[#8B6248]"
              >
                <option value="">All Methods</option>
                <option value="COD">Cash on Delivery</option>
                <option value="RAZORPAY">Razorpay</option>
              </select>
            </div>

            <div>
              <label className="mb-2 block text-sm font-medium text-[#30231E]">
                Payment Status
              </label>

              <select
                value={status}
                onChange={(event) =>
                  setStatus(event.target.value)
                }
                className="w-full rounded-lg border border-gray-300 px-3 py-3 text-sm outline-none focus:border-[#8B6248]"
              >
                <option value="">All Statuses</option>

                {PAYMENT_STATUSES.map((item) => (
                  <option key={item} value={item}>
                    {displayStatus(item)}
                  </option>
                ))}
              </select>
            </div>

            <div className="flex flex-wrap gap-3 md:col-span-3">
              <button
                type="submit"
                disabled={loading}
                className="rounded-lg bg-[#5C3A2E] px-6 py-2.5 text-sm font-semibold text-white hover:bg-[#30231E] disabled:opacity-50"
              >
                Search
              </button>

              <button
                type="button"
                onClick={handleClearFilters}
                className="rounded-lg border border-[#8B6248] px-6 py-2.5 text-sm font-semibold text-[#5C3A2E] hover:bg-[#F8F4ED]"
              >
                Clear Filters
              </button>
            </div>
          </form>
        </section>

        {/* Error */}

        {!loading && error && (
          <div className="rounded-xl border border-red-200 bg-red-50 p-5">
            <p className="font-medium text-red-700">
              {error}
            </p>

            <button
              type="button"
              onClick={() => fetchPayments()}
              className="mt-3 text-sm font-semibold text-red-700 underline"
            >
              Try Again
            </button>
          </div>
        )}

        {/* Action Feedback */}

        {actionMessage && (
          <div className="rounded-xl border border-green-200 bg-green-50 p-4 text-sm font-medium text-green-700">
            {actionMessage}
          </div>
        )}

        {actionError && (
          <div className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm font-medium text-red-700">
            {actionError}
          </div>
        )}

        {/* Payment Table */}

        <section className="overflow-hidden rounded-xl border border-[#5C3A2E]/10 bg-white shadow-sm">
          <div className="border-b border-[#5C3A2E]/10 p-5">
            <h2 className="font-serif text-lg font-semibold text-[#30231E]">
              Customer Payments
            </h2>

            <p className="mt-1 text-xs text-[#8B6248]">
              Payment attempts are displayed with the newest first. Select a payment to view its details and refunds.
            </p>
          </div>

          {loading ? (
            <div className="p-10 text-center">
              <RefreshCw className="mx-auto mb-3 h-7 w-7 animate-spin text-[#8B6248]" />
              <p className="text-sm text-[#8B6248]">
                Loading payments...
              </p>
            </div>
          ) : !error && payments.length === 0 ? (
            <div className="p-10 text-center">
              <CreditCard className="mx-auto mb-3 h-9 w-9 text-[#8B6248]" />

              <p className="font-medium text-[#30231E]">
                No payments found.
              </p>

              <p className="mt-1 text-sm text-[#8B6248]">
                Try changing your search or filters.
              </p>
            </div>
          ) : !error ? (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[1650px] text-sm">
                <thead>
                  <tr className="border-b border-[#5C3A2E]/10 bg-[#F8F4ED]/60 text-left text-xs text-[#8B6248]">
                    <th className="px-5 py-4 font-medium">Payment ID</th>
                    <th className="px-5 py-4 font-medium">Order</th>
                    <th className="px-5 py-4 font-medium">Customer</th>
                    <th className="px-5 py-4 font-medium">Date</th>
                    <th className="px-5 py-4 font-medium">Amount</th>
                    <th className="px-5 py-4 font-medium">Method</th>
                    <th className="px-5 py-4 font-medium">Payment Status</th>
                    <th className="px-5 py-4 font-medium">Order Status</th>
                    <th className="px-5 py-4 font-medium">Transaction ID</th>
                    <th className="px-5 py-4 font-medium">Refund ID</th>
                    <th className="px-5 py-4 font-medium">Verification</th>
                    <th className="px-5 py-4 font-medium">Action</th>
                  </tr>
                </thead>

                <tbody className="divide-y divide-[#5C3A2E]/5">
                  {payments.map((payment) => {
                    const canCollectCOD =
                      payment.payment_method === "COD" &&
                      payment.status === "PENDING" &&
                      payment.order?.order_status === "DELIVERED";

                    const refunds = payment.refunds || [];
                    const hasRefunds = refunds.length > 0;
                    const expanded =
                      expandedPaymentId === payment.id;

                    return (
                      <React.Fragment key={payment.id}>
                        <tr
                          className={`transition ${
                            expanded
                              ? "bg-[#F8F4ED]/70"
                              : "hover:bg-[#F8F4ED]/50"
                          }`}
                        >
                          <td className="px-5 py-4 font-mono text-xs font-medium text-[#5C3A2E]">
                            #{payment.id}
                          </td>

                          <td className="px-5 py-4">
                            <p className="font-medium text-[#30231E]">
                              #{payment.order?.id || "-"}
                            </p>

                            <p className="mt-1 max-w-[190px] truncate text-xs text-gray-500">
                              {payment.order?.order_number || "-"}
                            </p>
                          </td>

                          <td className="px-5 py-4">
                            <p className="font-medium text-[#30231E]">
                              {getCustomerName(payment.customer)}
                            </p>

                            <p className="mt-1 text-xs text-gray-500">
                              {payment.customer?.email || "-"}
                            </p>
                          </td>

                          <td className="px-5 py-4 whitespace-nowrap text-xs text-gray-600">
                            {formatDate(payment.created_at)}
                          </td>

                          <td className="px-5 py-4 whitespace-nowrap font-semibold text-[#30231E]">
                            {formatPrice(payment.amount)}
                          </td>

                          <td className="px-5 py-4">
                            <span className="inline-flex whitespace-nowrap rounded-full border border-[#5C3A2E]/15 bg-[#F8F4ED] px-3 py-1 text-xs font-medium text-[#5C3A2E]">
                              {getMethodLabel(payment)}
                            </span>
                          </td>

                          <td className="px-5 py-4">
                            <span
                              className={`inline-flex whitespace-nowrap rounded-full border px-3 py-1 text-xs font-medium ${
                                PAYMENT_STATUS_STYLES[payment.status] ||
                                "border-gray-200 bg-gray-50 text-gray-600"
                              }`}
                            >
                              {displayStatus(payment.status)}
                            </span>

                            {payment.failure_reason && (
                              <p className="mt-1 max-w-[180px] text-xs text-red-600">
                                {payment.failure_reason}
                              </p>
                            )}
                          </td>

                          <td className="px-5 py-4">
                            <span className="whitespace-nowrap text-xs font-medium text-[#5C3A2E]">
                              {displayStatus(
                                payment.order?.order_status
                              )}
                            </span>
                          </td>

                          <td className="px-5 py-4">
                            {payment.razorpay_payment_id ? (
                              <p className="max-w-[180px] break-all font-mono text-xs text-[#5C3A2E]">
                                {payment.razorpay_payment_id}
                              </p>
                            ) : (
                              <span className="text-xs text-gray-400">
                                -
                              </span>
                            )}
                          </td>

                          {/* Clickable Refund ID */}

                          <td className="px-5 py-4">
                            {hasRefunds ? (
                              <div className="space-y-2">
                                {refunds.map((refund) => (
                                  <div key={refund.id}>
                                    <button
                                      type="button"
                                      onClick={() =>
                                        togglePaymentDetails(payment.id)
                                      }
                                      className="font-mono text-xs font-semibold text-purple-700 underline hover:text-purple-900"
                                    >
                                      Refund #{refund.id}
                                    </button>

                                    {refund.razorpay_refund_id && (
                                      <p className="mt-1 max-w-[180px] break-all font-mono text-xs text-gray-500">
                                        {refund.razorpay_refund_id}
                                      </p>
                                    )}

                                    <span
                                      className={`mt-1 inline-flex rounded-full border px-2 py-1 text-xs ${
                                        REFUND_STATUS_STYLES[refund.status] ||
                                        "border-gray-200 bg-gray-50 text-gray-600"
                                      }`}
                                    >
                                      {displayStatus(refund.status)}
                                    </span>
                                  </div>
                                ))}
                              </div>
                            ) : (
                              <span className="text-xs text-gray-400">
                                No refund
                              </span>
                            )}
                          </td>

                          <td className="px-5 py-4">
                            {payment.payment_method === "RAZORPAY" ? (
                              payment.signature_verified ? (
                                <span className="inline-flex items-center gap-1 text-xs font-medium text-green-700">
                                  <ShieldCheck className="h-4 w-4" />
                                  Verified
                                </span>
                              ) : (
                                <span className="text-xs font-medium text-amber-700">
                                  Not verified
                                </span>
                              )
                            ) : (
                              <span className="text-xs text-gray-500">
                                Not applicable
                              </span>
                            )}
                          </td>

                          <td className="px-5 py-4">
                            <div className="flex flex-col items-start gap-2">
                              {canCollectCOD && (
                                <button
                                  type="button"
                                  onClick={() =>
                                    handleMarkCODCollected(payment.id)
                                  }
                                  disabled={collectingPaymentId !== null}
                                  className="inline-flex min-w-[150px] items-center justify-center gap-2 whitespace-nowrap rounded-lg bg-[#5C3A2E] px-3 py-2 text-xs font-semibold text-white hover:bg-[#30231E] disabled:cursor-not-allowed disabled:opacity-50"
                                >
                                  {collectingPaymentId === payment.id ? (
                                    <>
                                      <RefreshCw className="h-3.5 w-3.5 animate-spin" />
                                      Updating...
                                    </>
                                  ) : (
                                    "Mark as Collected"
                                  )}
                                </button>
                              )}

                              {payment.payment_method === "COD" &&
                                payment.status === "PENDING" &&
                                !canCollectCOD && (
                                  <span className="whitespace-nowrap text-xs text-amber-700">
                                    Awaiting delivery
                                  </span>
                                )}

                              <button
                                type="button"
                                onClick={() =>
                                  togglePaymentDetails(payment.id)
                                }
                                className="inline-flex items-center gap-1 whitespace-nowrap rounded-lg border border-[#8B6248]/30 px-3 py-2 text-xs font-semibold text-[#5C3A2E] hover:bg-[#F8F4ED]"
                              >
                                {expanded ? (
                                  <>
                                    <ChevronUp size={14} />
                                    Hide Details
                                  </>
                                ) : (
                                  <>
                                    <ChevronDown size={14} />
                                    View Details
                                  </>
                                )}
                              </button>
                            </div>
                          </td>
                        </tr>

                        {/* Expanded Payment Details */}

                        {expanded && (
                          <tr>
                            <td colSpan={12} className="bg-[#F8F4ED]/50 p-5">
                              <div className="space-y-5">
                                <div className="flex items-center gap-2">
                                  <Receipt className="h-5 w-5 text-[#8B6248]" />
                                  <h3 className="font-bold text-[#30231E]">
                                    Payment Details - #{payment.id}
                                  </h3>
                                </div>

                                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
                                  <DetailBox
                                    label="Order Number"
                                    value={payment.order?.order_number || "-"}
                                  />

                                  <DetailBox
                                    label="Customer"
                                    value={getCustomerName(payment.customer)}
                                  />

                                  <DetailBox
                                    label="Payment Method"
                                    value={getMethodLabel(payment)}
                                  />

                                  <DetailBox
                                    label="Payment Amount"
                                    value={formatPrice(payment.amount)}
                                  />

                                  <DetailBox
                                    label="Payment Status"
                                    value={displayStatus(payment.status)}
                                  />

                                  <DetailBox
                                    label="Transaction ID"
                                    value={payment.razorpay_payment_id || "-"}
                                  />

                                  <DetailBox
                                    label="Created At"
                                    value={formatDate(payment.created_at)}
                                  />

                                  <DetailBox
                                    label="Refund Total"
                                    value={formatPrice(payment.refund_total)}
                                  />

                                  <DetailBox
                                    label="Pending Refund Total"
                                    value={formatPrice(payment.pending_refund_total)}
                                  />
                                </div>

                                {/* Refund Details */}

                                <div className="rounded-xl border border-[#5C3A2E]/10 bg-white p-4">
                                  <h4 className="mb-4 font-bold text-[#30231E]">
                                    Refund Details
                                  </h4>

                                  {refunds.length > 0 ? (
                                    <div className="space-y-4">
                                      {refunds.map((refund) => {
                                        const canProcess =
                                          refund.status === "PENDING" &&
                                          payment.status === "REFUND_PENDING";

                                        const codAwaitingCollection =
                                          payment.payment_method === "COD" &&
                                          !payment.cod_collected_at;

                                        return (
                                          <div
                                            key={refund.id}
                                            className="rounded-lg border border-gray-200 p-4"
                                          >
                                            <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                                              <div>
                                                <p className="font-semibold text-[#30231E]">
                                                  Refund #{refund.id}
                                                </p>

                                                <p className="mt-1 text-xs text-gray-500">
                                                  {displayStatus(refund.refund_type)}
                                                </p>
                                              </div>

                                              <span
                                                className={`inline-flex w-fit rounded-full border px-3 py-1 text-xs font-semibold ${
                                                  REFUND_STATUS_STYLES[refund.status] ||
                                                  "border-gray-200 bg-gray-50 text-gray-600"
                                                }`}
                                              >
                                                {displayStatus(refund.status)}
                                              </span>
                                            </div>

                                            <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
                                              <DetailBox
                                                label="Refund Amount"
                                                value={formatPrice(refund.amount)}
                                              />

                                              <DetailBox
                                                label="Order Item ID"
                                                value={refund.order_item_id || "-"}
                                              />

                                              <DetailBox
                                                label="Refund Created"
                                                value={formatDate(refund.created_at)}
                                              />

                                              <DetailBox
                                                label="Razorpay Refund ID"
                                                value={refund.razorpay_refund_id || "Not generated yet"}
                                              />

                                              <DetailBox
                                                label="Processed At"
                                                value={formatDate(refund.processed_at)}
                                              />

                                              <DetailBox
                                                label="Initiated By"
                                                value={
                                                  refund.initiated_by?.username ||
                                                  refund.initiated_by ||
                                                  "-"
                                                }
                                              />
                                            </div>

                                            <div className="mt-3">
                                              <p className="text-xs font-medium text-gray-500">
                                                Reason
                                              </p>
                                              <p className="mt-1 text-sm text-[#30231E]">
                                                {getRefundReason(refund)}
                                              </p>
                                            </div>

                                            {getRefundFailureReason(refund) && (
                                              <p className="mt-3 rounded-lg bg-red-50 p-3 text-sm text-red-700">
                                                {getRefundFailureReason(refund)}
                                              </p>
                                            )}

                                            {canProcess && !codAwaitingCollection && (
                                              <button
                                                type="button"
                                                onClick={() =>
                                                  handleProcessRefund(payment, refund)
                                                }
                                                disabled={processingRefundId !== null}
                                                className="mt-4 inline-flex items-center justify-center gap-2 rounded-lg bg-[#5C3A2E] px-5 py-2.5 text-sm font-semibold text-white hover:bg-[#30231E] disabled:cursor-not-allowed disabled:opacity-50"
                                              >
                                                {processingRefundId === refund.id ? (
                                                  <>
                                                    <RefreshCw className="h-4 w-4 animate-spin" />
                                                    Processing...
                                                  </>
                                                ) : (
                                                  <>
                                                    <RotateCcw className="h-4 w-4" />
                                                    Process Refund
                                                  </>
                                                )}
                                              </button>
                                            )}

                                            {canProcess && codAwaitingCollection && (
                                              <p className="mt-4 rounded-lg bg-amber-50 p-3 text-sm text-amber-800">
                                                COD payment must be collected before this refund can be processed.
                                              </p>
                                            )}

                                            {refund.status === "PROCESSING" && (
                                              <div className="mt-4 space-y-3">
                                                <p className="rounded-lg bg-blue-50 p-3 text-sm text-blue-800">
                                                  Refund request is being processed.
                                                </p>

                                                {payment.payment_method === "RAZORPAY" &&
                                                  refund.razorpay_refund_id && (
                                                    <button
                                                      type="button"
                                                      onClick={() =>
                                                        handleRefreshRefund(refund.id)
                                                      }
                                                      disabled={refreshingRefundId !== null}
                                                      className="inline-flex items-center justify-center gap-2 rounded-lg border border-blue-300 bg-white px-5 py-2.5 text-sm font-semibold text-blue-700 hover:bg-blue-50 disabled:cursor-not-allowed disabled:opacity-50"
                                                    >
                                                      {refreshingRefundId === refund.id ? (
                                                        <>
                                                          <RefreshCw className="h-4 w-4 animate-spin" />
                                                          Checking Status...
                                                        </>
                                                      ) : (
                                                        <>
                                                          <RefreshCw className="h-4 w-4" />
                                                          Refresh Refund Status
                                                        </>
                                                      )}
                                                    </button>
                                                  )}
                                              </div>
                                            )}

                                            {refund.status === "PROCESSED" && (
                                              <p className="mt-4 rounded-lg bg-green-50 p-3 text-sm text-green-800">
                                                Refund has been successfully processed.
                                              </p>
                                            )}
                                          </div>
                                        );
                                      })}
                                    </div>
                                  ) : (
                                    <p className="text-sm text-gray-500">
                                      No refund records are linked to this payment.
                                    </p>
                                  )}
                                </div>
                              </div>
                            </td>
                          </tr>
                        )}
                      </React.Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : null}
        </section>

        <p className="pb-4 text-center text-xs text-[#8B6248]/70">
          Craftopia Admin Panel
        </p>
      </main>
    </div>
  );
}

function DetailBox({ label, value }) {
  return (
    <div className="min-w-0 rounded-lg bg-[#F8F4ED] p-3">
      <p className="text-xs text-gray-500">{label}</p>
      <p className="mt-1 break-words text-sm font-semibold text-[#30231E]">
        {value || "-"}
      </p>
    </div>
  );
}

function SummaryCard({ icon, label, value, iconBg }) {
  return (
    <div className="rounded-xl border border-[#5C3A2E]/10 bg-white p-5 shadow-sm">
      <div className="flex items-center gap-3">
        <div
          className={`flex h-11 w-11 items-center justify-center rounded-full ${iconBg}`}
        >
          {icon}
        </div>

        <div className="min-w-0">
          <p className="text-sm text-[#8B6248]">{label}</p>
          <p className="break-words text-2xl font-bold text-[#30231E]">
            {value}
          </p>
        </div>
      </div>
    </div>
  );
}

export default AdminPaymentsPage;