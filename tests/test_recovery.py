import unittest
from unittest.mock import Mock, patch
from playwright.sync_api import TimeoutError as BrowserTimeout
from jobs_crawler import scheduled as scheduled
from jobs_crawler.adapters import board, routes
from tests.test_daily import company


class Recovery(unittest.TestCase):
    def page(self):
        page = Mock()
        page.url = "https://example.org/jobs"
        page.locator.return_value.count.return_value = 0
        return page

    def response(self, status, retry_after=None):
        return Mock(ok=status < 400, status=status,
                    headers={} if retry_after is None else {"retry-after": retry_after})

    def test_rate_limit_recovers_with_backoff(self):
        page = self.page()
        page.goto.side_effect = [self.response(429, "3"), self.response(200)]
        with patch.object(board.time, "sleep") as sleep:
            self.assertEqual(board.visit(page, page.url).status, 200)
        sleep.assert_called_once_with(3)
        self.assertEqual(page.goto.call_count, 2)

    def test_denial_or_long_retry_after_not_retried(self):
        for status, retry_after in [(403, None), (429, "300")]:
            page = self.page()
            page.goto.return_value = self.response(status, retry_after)
            with patch.object(board.time, "sleep") as sleep, self.assertRaises(board.NavigationError) as err:
                board.visit(page, page.url)
            self.assertEqual(err.exception.status, status)
            sleep.assert_not_called()
            page.goto.assert_called_once()

    def test_pagination_canonical_and_late_cards(self):
        page = self.page()
        links = Mock()
        links.evaluate_all.side_effect = [
            ["https://example.org/job/1?b=2&a=1&utm_source=x"],
            ["https://example.org/job/1?a=1&b=2", "https://example.org/job/2"],
        ]
        routes.wait_for_new_cards(page, links, {"https://example.org/job/1?a=1&b=2"}, steps=2)
        page.wait_for_timeout.assert_called_once_with(500)

    def test_discovery_retries_without_combining_snapshots(self):
        page = self.page()
        calls = []
        def discovery(page, key, report):
            calls.append(report)
            report.update(pages=[1], expected=1, complete=True, http=200)
            if len(calls) == 1:
                yield {"job_url": "https://example.org/job/old"}
                raise BrowserTimeout("fixture")
            yield {"job_url": "https://example.org/job/new"}
        stats = {}
        with patch.object(routes, "discover", discovery):
            rows = routes.verified_cards(page, "dekra", stats)
        self.assertEqual([r["job_url"] for r in rows], ["https://example.org/job/new"])
        self.assertEqual(stats["discovery_retries"], 1)
        self.assertEqual(stats["coverage"], "count_matched")

    def test_rate_limited_discovery_not_retried_again(self):
        page = self.page()
        with patch.object(routes, "discover", side_effect=board.NavigationError(429)) as discover:
            with self.assertRaises(board.NavigationError):
                routes.verified_cards(page, "applus", {})
        discover.assert_called_once()

    def test_detail_skips_placeholders_and_short_text(self):
        page = self.page()
        text = "Inspect and test manufacturing equipment. " * 6
        page.locator.return_value.evaluate_all.side_effect = [["Job description"], ["", text]]
        self.assertEqual(board.select_description(page, ".job-description", 100), text)
        page.wait_for_timeout.assert_called_once_with(500)

    def test_detail_retries_in_fresh_tab(self):
        page = self.page()
        retry = page.context.new_page.return_value
        row = {"job_url": "https://example.org/job/1"}
        with patch.object(board, "_enrich", side_effect=[ValueError("No detail"), None]) as enrich:
            board.enrich(page, row)
        self.assertEqual(enrich.call_args_list[1].args[0], retry)
        retry.close.assert_called_once()

    def test_invalid_details_do_not_block_later_valid_rows(self):
        client = Mock()
        client.get.return_value = []
        co = company("sgs")
        cfg = scheduled.daily.config_for(co)
        rows = [dict(title="Engineer", job_id=str(i), job_url=f"https://example.org/job/{i}") for i in range(7)]
        def detail(row):
            if row["job_id"] != "6":
                raise ValueError("Short description")
            row["description_raw"] = "Engineering work and requirements " * 10
        stats = {}
        with patch.object(scheduled.db, "_get_or_create_career_source", return_value={"id": "source"}):
            scheduled.ingest(client, co, cfg, rows, detail, stats)
        self.assertEqual(stats["written"], 1)
        self.assertEqual(stats["failed"], 6)
        self.assertEqual(stats["deferred"], 0)
        self.assertEqual(client.request.call_count, 2)

    def test_rate_limit_defers_remaining_new_details(self):
        client = Mock()
        client.get.return_value = []
        co = company("sgs")
        cfg = scheduled.daily.config_for(co)
        rows = [dict(title="Engineer", job_id=str(i), job_url=f"https://example.org/job/{i}") for i in range(3)]
        detail = Mock(side_effect=board.NavigationError(429))
        stats = {}
        with patch.object(scheduled.db, "_get_or_create_career_source", return_value={"id": "source"}):
            scheduled.ingest(client, co, cfg, rows, detail, stats)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["deferred"], 2)
        self.assertEqual(stats["written"], 0)
        detail.assert_called_once()
        client.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
