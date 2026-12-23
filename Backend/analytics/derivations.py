"""Derived tables: retailer aggregates, RetailerMonth status, data-quality issues.

Run after every refresh (ingestion.tasks.refresh_all_inline) and by seed_demo_data.
"""
import datetime as dt
import logging
import re
from collections import defaultdict

from django.db import transaction
from django.db.models import Count, Max, Min, Q, Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone

from ingestion.upsert import chunked
from warehouse.models import (
    DataQualityIssue,
    InventorySnapshot,
    Order,
    Payment,
    PendingOrderJob,
    Pincode,
    Retailer,
    RetailerMonth,
)

from .filters import add_months, month_start, today_ist
from .metrics import order_count

log = logging.getLogger(__name__)
PINCODE_RE = re.compile(r"^[1-9][0-9]{5}$")


# ----------------------------------------------------------------------------- classification
def classify_months(active_months, through):
    """Classify a retailer's months.

    active_months: iterable of month-start dates with >=1 qualifying order.
    through: last month to evaluate (month start, usually current month).
    Returns [(month, status, is_active)] where status in new|retained|reactivated|lost.
      new         = first-ever active month
      retained    = active this month and previous month
      reactivated = active this month, not previous month, not new
      lost        = active previous month, not this month (is_active False)
    """
    active = sorted(set(active_months))
    if not active:
        return []
    act = set(active)
    out = []
    cur = active[0]
    first = active[0]
    while cur <= through:
        prev = add_months(cur, -1)
        if cur in act:
            if cur == first:
                out.append((cur, "new", True))
            elif prev in act:
                out.append((cur, "retained", True))
            else:
                out.append((cur, "reactivated", True))
        elif prev in act:
            out.append((cur, "lost", False))
        cur = add_months(cur, 1)
    return out


# ----------------------------------------------------------------------------- aggregates
def refresh_retailer_aggregates():
    agg = {
        r["retailer_id"]: r
        for r in Order.objects.filter(is_qualifying=True, retailer_id__isnull=False)
        .values("retailer_id")
        .annotate(first=Min("placed_date"), last=Max("placed_date"), n=Count("split_group", distinct=True),
                  s=Sum("gross_value"))
    }
    objs = []
    for r in Retailer.objects.only("id", "first_order_date", "last_order_date", "orders_count", "total_sales"):
        a = agg.get(r.id)
        new = (a["first"], a["last"], a["n"], a["s"] or 0) if a else (None, None, 0, 0)
        if (r.first_order_date, r.last_order_date, r.orders_count, r.total_sales) != new:
            r.first_order_date, r.last_order_date, r.orders_count, r.total_sales = new
            objs.append(r)
    Retailer.objects.bulk_update(objs, ["first_order_date", "last_order_date", "orders_count", "total_sales"],
                                 batch_size=1000)
    return len(objs)


def rebuild_retailer_months(through=None):
    through = month_start(through or today_ist())
    rows = (
        Order.objects.filter(is_qualifying=True, retailer_id__isnull=False)
        .annotate(m=TruncMonth("placed_date"))
        .values("retailer_id", "m")
        .annotate(sales=Sum("gross_value"), orders=order_count(), units=Sum("units"))
    )
    per = defaultdict(dict)
    for r in rows:
        m = r["m"]
        if isinstance(m, dt.datetime):
            m = m.date()
        per[r["retailer_id"]][m] = r
    terr = {
        rid: (rg, st, asm, dist)
        for rid, rg, st, asm, dist in Retailer.objects.values_list("id", "region_id", "state_id", "asm_id",
                                                                   "distributor_id")
    }
    objs = []
    for rid, months in per.items():
        t = terr.get(rid, (None, None, None, None))
        for m, status, is_active in classify_months(months.keys(), through):
            r = months.get(m)
            objs.append(RetailerMonth(
                retailer_id=rid, month=m, status=status, is_active=is_active,
                sales=(r["sales"] or 0) if r else 0, orders=(r["orders"] or 0) if r else 0,
                units=(r["units"] or 0) if r else 0,
                region_id=t[0], state_id=t[1], asm_id=t[2], distributor_id=t[3],
            ))
    with transaction.atomic():
        RetailerMonth.objects.all().delete()
        RetailerMonth.objects.bulk_create(objs, batch_size=2000)
    return len(objs)


# ----------------------------------------------------------------------------- data quality
DQ_LABELS = {
    "missing_pincode_mapping": ("Retailer pincode not in pincode master", "medium"),
    "invalid_pincode": ("Invalid / missing retailer pincode", "medium"),
    "duplicate_retailer_phone": ("Duplicate retailers (same phone)", "low"),
    "duplicate_retailer_gst": ("Duplicate retailers (same GSTIN)", "low"),
    "order_without_distributor": ("Order not mapped to a distributor", "high"),
    "payu_success_no_order": ("PayU success with no Medusa order", "high"),
    "paid_order_no_payu": ("Medusa paid order with no PayU transaction", "medium"),
    "stale_feed": ("Data feed stale / failed", "high"),
    "paid_order_not_created": ("Payment succeeded but order not created (pending-order job)", "high"),
    "stock_above_ck": ("App stock higher than distributor billing stock (CK)", "medium"),
    # dashboard vs its sources (analytics/source_recon.py)
    "sales_vs_sheet_month": ("Month's sales differ from the finance Order Tracking sheet", "high"),
    "order_only_in_sheet": ("Order in the Order Tracking sheet but not in TD data", "high"),
    "order_missing_in_sheet": ("Paid TD order missing from the Order Tracking sheet", "medium"),
    "order_value_vs_sheet": ("Order value differs from the Order Tracking sheet", "medium"),
    "order_status_vs_sheet": ("Sheet and TD disagree whether the order was cancelled", "low"),
    "order_distributor_vs_sheet": ("TD app has the order on another distributor (the dashboard follows the sheet)", "low"),
    "import_vs_supabase": ("Month's orders differ from TD's Supabase data (import gap)", "high"),
    "targets_dont_add_up": ("Targets don't add up (overall vs regions) or differ from the target sheet", "high"),
    "sheet_distributor_unmatched": ("Distributor name in a sheet matches no distributor", "medium"),
}


def _issue(code, object_type="", object_id="", details=None, severity=None):
    label, sev = DQ_LABELS[code]
    return DataQualityIssue(code=code, label=label, severity=severity or sev, object_type=object_type,
                            object_id=str(object_id), details=details or {})


def payu_success_no_order_qs():
    cutoff = timezone.now() - dt.timedelta(minutes=30)
    return Payment.objects.filter(status="success", split_group="", added_on__lt=cutoff)


def paid_order_no_payu_qs():
    cutoff = timezone.now() - dt.timedelta(minutes=30)
    return Order.objects.filter(
        medusa_payment_status__in=["captured", "partially_refunded", "refunded"],
        payment_status_source="medusa", placed_at__lt=cutoff,
    ).exclude(status="cancelled")


def run_data_quality_checks():
    issues = []
    pins = set(Pincode.objects.values_list("pincode", flat=True))
    for rid, pin in Retailer.objects.values_list("id", "pincode"):
        pin = (pin or "").strip()
        if not PINCODE_RE.match(pin):
            issues.append(_issue("invalid_pincode", "retailer", rid, {"pincode": pin}))
        elif pin not in pins:
            issues.append(_issue("missing_pincode_mapping", "retailer", rid, {"pincode": pin}))

    for field, code in (("phone", "duplicate_retailer_phone"), ("gstin", "duplicate_retailer_gst")):
        dups = (Retailer.objects.exclude(**{field: ""}).values(field).annotate(n=Count("id")).filter(n__gt=1))
        for d in dups:
            ids = list(Retailer.objects.filter(**{field: d[field]}).values_list("id", flat=True)[:20])
            issues.append(_issue(code, "retailer", ids[0], {field: d[field], "retailer_ids": ids, "count": d["n"]}))

    for oid, disp in Order.objects.filter(distributor__isnull=True).values_list("id", "display_id")[:5000]:
        issues.append(_issue("order_without_distributor", "order", oid, {"display_id": disp}))

    if Payment.objects.exists():  # only meaningful once PayU data flows
        for p in payu_success_no_order_qs().values("id", "source_id", "txnid", "amount", "added_on")[:5000]:
            issues.append(_issue("payu_success_no_order", "payment", p["id"], {
                "payu_txn_id": p["source_id"], "txnid": p["txnid"], "amount": float(p["amount"]),
                "added_on": timezone.localtime(p["added_on"]).isoformat(timespec="seconds")}))
        for o in paid_order_no_payu_qs().values("id", "display_id", "gross_value", "placed_at")[:5000]:
            issues.append(_issue("paid_order_no_payu", "order", o["id"], {
                "display_id": o["display_id"], "value": float(o["gross_value"]),
                "placed_at": timezone.localtime(o["placed_at"]).isoformat(timespec="seconds")}))

    # Medusa ts_pending_order_job: paid, but the order was never created and no refund started
    cutoff = timezone.now() - dt.timedelta(minutes=30)
    stuck = (PendingOrderJob.objects.filter(order_source_id="", refund_initiated_at__isnull=True,
                                            job_created_at__lt=cutoff)
             .exclude(status__in=["completed", "success", "done", "refunded", "cancelled", "canceled"]))
    for j in stuck.values("id", "source_id", "cart_id", "status", "attempt", "error", "amount",
                          "job_created_at")[:5000]:
        issues.append(_issue("paid_order_not_created", "pending_order_job", j["id"], {
            "job_id": j["source_id"], "cart_id": j["cart_id"], "status": j["status"], "attempt": j["attempt"],
            "error": j["error"], "amount": float(j["amount"]) if j["amount"] is not None else None,
            "created_at": timezone.localtime(j["job_created_at"]).isoformat(timespec="seconds")}))

    # App stock vs Channel Konnect stock (only for distributors that have both feeds)
    ck = {(d, s): q for d, s, q in InventorySnapshot.objects.filter(source="ck", is_latest=True)
          .values_list("distributor_id", "sku", "quantity")}
    if ck:
        for d, s, q in InventorySnapshot.objects.filter(source="td", is_latest=True).values_list(
                "distributor_id", "sku", "quantity"):
            if (d, s) in ck and q > ck[(d, s)]:
                issues.append(_issue("stock_above_ck", "inventory", f"{d}:{s}", {
                    "distributor_id": d, "sku": s, "app_qty": q, "ck_qty": ck[(d, s)]}))

    from .envelope import freshness
    from ingestion.connectors import CONNECTORS

    for f in freshness(list(CONNECTORS)):
        if f["status"] != "ok" and f.get("detail") != "not_configured":
            issues.append(_issue("stale_feed", "source", f["source"], f,
                                 severity="high" if f["status"] == "failed" else "medium"))

    # the dashboard against its sources (finance sheet, Supabase, targets, sheet names)
    try:
        from . import source_recon

        result = source_recon.run()
        source_recon.apply_sheet_merges(result)  # order counts follow the sheet's rows
        source_recon.store(result)
        for code, otype, oid, details in source_recon.issues(result):
            issues.append(_issue(code, otype, oid, details))
    except Exception:  # noqa: BLE001 - a failed check must never stop the refresh
        log.exception("source reconciliation failed")

    with transaction.atomic():
        DataQualityIssue.objects.filter(resolved_at__isnull=True).delete()
        for chunk in chunked(issues, 2000):
            DataQualityIssue.objects.bulk_create(chunk)
    counts = defaultdict(int)
    for i in issues:
        counts[i.code] += 1
    return dict(counts)


def attribute_orders_to_distributor_asm():
    """An order counts for the ASM who managed its distributor on the order date (AsmAssignment history; the
    current distributor ASM when there is no history). Orders from distributors without an ASM keep the
    retailer-area (pincode) ASM."""
    from warehouse.models import Distributor

    from warehouse.models import AsmAssignment

    n = 0
    with_history = set(AsmAssignment.objects.values_list("distributor_id", flat=True))
    for did, asm_id in Distributor.objects.filter(asm__isnull=False).exclude(id__in=with_history).values_list(
            "id", "asm_id"):
        n += Order.objects.filter(distributor_id=did).exclude(asm_id=asm_id).update(asm_id=asm_id)
    # handovers: each order goes to the ASM in charge on its date (dates outside any window: current ASM)
    current = dict(Distributor.objects.filter(id__in=with_history).values_list("id", "asm_id"))
    for did in with_history:
        qs = Order.objects.filter(distributor_id=did)
        covered = Q(pk__in=[])
        for a in AsmAssignment.objects.filter(distributor_id=did):
            window = Q(placed_date__gte=a.start) & (Q(placed_date__lte=a.end) if a.end else Q())
            covered |= window
            w = qs.filter(window)
            n += (w.exclude(asm_id=a.asm_id).update(asm_id=a.asm_id) if a.asm_id
                  else w.exclude(asm__isnull=True).update(asm_id=None))
        if current.get(did):
            n += qs.exclude(covered).exclude(asm_id=current[did]).update(asm_id=current[did])
    for did, region_id in Distributor.objects.filter(region__isnull=False).values_list("id", "region_id"):
        Order.objects.filter(distributor_id=did, region__isnull=True).update(region_id=region_id)
    return n


def sync_retailer_asms():
    """A retailer's ASM is its distributor's ASM today (handovers included). Returns retailers changed."""
    from django.db.models import F, OuterRef, Subquery

    from warehouse.models import Distributor, Retailer

    stale = (Retailer.objects.filter(distributor__isnull=False)
             .exclude(asm_id=F("distributor__asm_id"))
             .exclude(asm__isnull=True, distributor__asm__isnull=True))
    return stale.update(asm_id=Subquery(Distributor.objects.filter(id=OuterRef("distributor_id")).values("asm_id")[:1]))


def _bo(fn):
    """BlueOrigin step; a no-op until the offline sheets have been imported."""
    from warehouse.models import BoRetailer

    if not BoRetailer.objects.exists():
        return None
    from masters import blueorigin

    return getattr(blueorigin, fn)()


def _settlement_asms():
    from masters.settlement import sync_settlement_asms

    return sync_settlement_asms()


def _split_carts():
    from masters.splits import mark_split_carts

    return mark_split_carts()


def _sheet_cancellations():
    from .source_recon import apply_sheet_cancellations

    return apply_sheet_cancellations()


def _sheet_orders():
    from .source_recon import apply_sheet_orders

    return apply_sheet_orders()


def exclude_internal_orders():
    """Orders of internal distributors (Distributor.is_internal) never count as sales. The import recomputes
    is_qualifying from status / payment, so this runs after every import, before anything is aggregated."""
    from warehouse.models import Order, sales_match_tracker

    if sales_match_tracker():
        return 0  # SALES_BASIS=tracker: the sheet lists internal orders, so they count
    return Order.objects.filter(distributor__is_internal=True, is_qualifying=True).update(is_qualifying=False)


def run_all_derivations():
    from .cache import bump_cache_version

    from ingestion.payments_link import reconcile_payments

    from masters.exclusions import apply as remove_excluded_distributors

    details = {
        # distributors the user removed from the dashboard: gone before anything is counted
        "distributors_removed": remove_excluded_distributors(),
        # first: split carts change split_group, which every order count below uses
        "split_carts": _split_carts(),
        "payments_reconciled": reconcile_payments(),
        # after the steps that re-save orders (save() recomputes is_qualifying), before any aggregate
        "internal_orders_excluded": exclude_internal_orders(),
        # TD leaves older orders' status stale: take the cancellation the finance sheet records
        "cancelled_from_sheet": _sheet_cancellations(),
        # the finance Order Tracking sheet decides an order's distributor and value (before ASMs follow distributors)
        "orders_from_sheet": _sheet_orders(),
        "retailers_asm_synced": sync_retailer_asms(),
        "blueorigin_asm_synced": _bo("sync_bo_asms"),
        "settlement_asm_synced": _settlement_asms(),
        "orders_asm_from_distributor": attribute_orders_to_distributor_asm(),
        "retailers_updated": refresh_retailer_aggregates(),
        # new sign-ups / phone changes: re-match app retailers to BlueOrigin (tier, warm)
        "blueorigin_tagged": _bo("tag_td_retailers"),
        "retailer_months": rebuild_retailer_months(),
        "dq_issues": run_data_quality_checks(),
    }
    bump_cache_version()
    return details
