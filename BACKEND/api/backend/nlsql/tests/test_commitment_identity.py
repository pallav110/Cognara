"""Identifier matching for live catalog lookups."""
from nlsql.commitment.identity import alnum_ident, bare_ident, catalog_ident, match_ident


class TestBareIdent:
    def test_unqualified_passes_through(self):
        assert bare_ident("oim_jobs") == "oim_jobs"
        assert bare_ident("orders") == "orders"

    def test_schema_prefixes(self):
        assert bare_ident("public.orders") == "orders"
        assert bare_ident("dbo.Orders") == "Orders"
        assert bare_ident("mavenerp.proposals") == "proposals"
        assert bare_ident("shop.order_items") == "order_items"

    def test_quotes_and_brackets(self):
        assert bare_ident("`orders`") == "orders"
        assert bare_ident('"Orders"') == "Orders"
        assert bare_ident("[Orders]") == "Orders"
        assert bare_ident("`shop`.`order_items`") == "order_items"
        assert bare_ident('public."Order Items"') == "Order Items"

    def test_does_not_fold_table_prefix(self):
        assert bare_ident("oim_jobs") != "jobs"
        assert catalog_ident("oim_jobs") != catalog_ident("jobs")


class TestCatalogIdent:
    def test_case_and_schema(self):
        assert catalog_ident("public.ORDERS") == catalog_ident("orders")
        assert catalog_ident("dbo.[Jobs]") == catalog_ident("jobs")

    def test_alnum_column_spellings(self):
        assert alnum_ident("job_status") == alnum_ident("JobStatus")
        assert alnum_ident("job_status") == alnum_ident("job status")
        assert alnum_ident("id") != alnum_ident("order_id")
        assert alnum_ident("status") != alnum_ident("job_status")


class TestMatchIdent:
    def test_schema_qualified_against_bare(self):
        assert match_ident("public.orders", ["orders", "order_items"]) == "orders"
        assert match_ident("`oim_jobs`", ["oim_jobs"]) == "oim_jobs"

    def test_unambiguous_alnum_column(self):
        assert match_ident("JobStatus", ["job_id", "job_status"]) == "job_status"

    def test_ambiguous_alnum_does_not_guess(self):
        assert match_ident("job status", ["job_status", "JobStatus"]) is None
        assert match_ident("Order ID", ["order_id", "orderid"]) is None

    def test_prefix_table_is_not_the_same_object(self):
        assert match_ident("jobs", ["oim_jobs", "scheduled_jobs"]) is None
        assert match_ident("oim_jobs", ["jobs"]) is None
