import datetime as dt
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from analytics.source_recon import apply_sheet_orders
from warehouse.models import Distributor, DistributorSettlement, Order

DAY = dt.date(2026, 11, 10)


def order(display_id, dist, value, merged_into=""):
    return Order.objects.create(
        source_id=f"o{display_id}", display_id=display_id, split_group=f"o{display_id}", distributor=dist,
        td_distributor=dist, gross_value=Decimal(value), td_gross_value=Decimal(value), merged_into=merged_into,
        placed_at=timezone.now(), placed_date=DAY, status="delivered", payment_status="captured")


class SheetOrdersTests(TestCase):
    """The finance Order Tracking sheet decides an order's distributor and value (user, 2026-12-23)."""

    def setUp(self):
        self.md = Distributor.objects.create(code="MD", name="MD Creation")
        self.kumar = Distributor.objects.create(code="KUMAR", name="Kumar Enterprises")

    def sheet(self, o, dist, value):
        return DistributorSettlement.objects.create(order_ref=o.display_id, order=o, distributor=dist,
                                                    order_date=DAY, order_value=Decimal(value))

    def test_sheet_wins_and_td_values_kept(self):
        moved, revalued, same = order("27757", self.md, "11804"), order("28796", self.kumar, "50414"), order("1", self.md, "500")
        self.sheet(moved, self.kumar, "11804")
        self.sheet(revalued, self.kumar, "35079")
        self.sheet(same, self.md, "500")
        self.assertEqual(apply_sheet_orders(), 2)
        moved.refresh_from_db(); revalued.refresh_from_db()
        self.assertEqual((moved.distributor, moved.td_distributor), (self.kumar, self.md))
        self.assertEqual((revalued.gross_value, revalued.td_gross_value), (Decimal("35079"), Decimal("50414")))
        self.assertEqual(apply_sheet_orders(), 0)  # nothing left to change

    def test_after_import_and_when_the_row_goes(self):
        o = order("28481", self.md, "17440")
        row = self.sheet(o, self.kumar, "17440")
        apply_sheet_orders()
        # the next import writes TD's values again; the step puts the sheet's back
        Order.objects.filter(id=o.id).update(distributor=self.md, td_distributor=self.md)
        apply_sheet_orders()
        o.refresh_from_db()
        self.assertEqual(o.distributor, self.kumar)
        # the sheet no longer lists it: back to the TD app's distributor
        row.delete()
        apply_sheet_orders()
        o.refresh_from_db()
        self.assertEqual(o.distributor, self.md)

    def test_unmatched_name_and_merged_rows_keep_td(self):
        a, b = order("100", self.md, "1000"), order("101", self.md, "400", merged_into="100")
        self.sheet(a, None, "1400")  # sheet name matched no distributor; row also holds the merged order 101
        apply_sheet_orders()
        a.refresh_from_db()
        self.assertEqual((a.distributor, a.gross_value), (self.md, Decimal("1000")))
