#!/usr/bin/env python3
"""Offline Pi service regressions; no provider or notification requests."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
SERVER_PATH = ROOT / "pi_host" / "dsh_ydmap" / "server.py"
TODAY = date(2026, 11, 1)
TOMORROW = TODAY + timedelta(days=1)


def install_selenium_stubs() -> None:
    modules = {
        name: types.ModuleType(name)
        for name in (
            "selenium",
            "selenium.webdriver",
            "selenium.webdriver.chrome",
            "selenium.webdriver.chrome.options",
            "selenium.webdriver.chrome.service",
            "selenium.webdriver.common",
            "selenium.webdriver.common.actions",
            "selenium.webdriver.common.actions.action_builder",
        )
    }
    modules["selenium.webdriver.chrome.options"].Options = type("Options", (), {})
    modules["selenium.webdriver.chrome.service"].Service = type("Service", (), {})
    modules["selenium.webdriver"].Chrome = type("Chrome", (), {})
    modules["selenium.webdriver.common.actions.action_builder"].ActionBuilder = type(
        "ActionBuilder", (), {}
    )
    for name, module in modules.items():
        sys.modules.setdefault(name, module)


def load_server() -> types.ModuleType:
    install_selenium_stubs()
    spec = importlib.util.spec_from_file_location("pi_dsh_ydmap_server", SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


server = load_server()


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        # Shanghai has crossed midnight while a UTC host has not.
        instant = datetime(2026, 10, 31, 18, tzinfo=UTC)
        return instant.astimezone(tz)


class AccessDiagnosticsTest(unittest.TestCase):
    def test_initial_resource_and_execution_errors_export_only_categories(self):
        driver = Mock(spec=["execute_script", "execute"])
        driver.execute_script.return_value = {"vueRootPresent": 0, "scriptReferences": 3}
        entries = [
            {
                "message": json.dumps(
                    {
                        "message": {
                            "method": "Network.responseReceived",
                            "params": {
                                "type": kind,
                                "response": {
                                    "url": "https://private.test/" + path,
                                    "mimeType": "text/html",
                                    "status": status,
                                },
                            },
                        }
                    }
                )
            }
            for kind, path, status in (
                ("Document", "start", 503),
                ("Script", "main.js", 403),
                ("Image", "favicon.ico", 404),
            )
        ]
        driver.execute.side_effect = [
            {"value": entries},
            {
                "value": [
                    {
                        "message": "TypeError SyntaxError MIME type; status of 403; net::ERR_CERT_INVALID; private-token"
                    }
                ]
            },
        ]
        result = server._access_diagnostics(driver)
        self.assertEqual(result["httpErrors"], 3)
        self.assertEqual(result["documentHttpErrors"], 1)
        self.assertEqual(result["faviconHttpErrors"], 1)
        for key in (
            "scriptHtmlResponses",
            "scriptHttpErrors",
            "typeErrors",
            "syntaxErrors",
            "mimeTypeErrors",
            "consoleHttp403Errors",
            "consoleTlsErrors",
        ):
            self.assertEqual(result[key], 1)
        self.assertNotIn("private", json.dumps(result))

    def test_empty_logs_and_unavailable_logging_remain_distinct(self):
        driver = Mock(spec=["execute_script", "execute"])
        driver.execute_script.return_value = {}
        driver.execute.return_value = {"value": []}
        result = server._access_diagnostics(driver)
        self.assertEqual(result, {"performanceLogEntries": 0, "browserLogEntries": 0})
        driver.execute.side_effect = RuntimeError("never-export")
        self.assertEqual(
            server._access_diagnostics(driver),
            {
                "performanceLogUnavailable": 1,
                "browserLogUnavailable": 1,
            },
        )

    def test_passive_logs_distinguish_html_api_and_resource_failures_without_secrets(self):
        driver = Mock(spec=["execute_script", "execute"])
        driver.execute_script.return_value = {
            "maskRoots": 1,
            "legacyHandles": 1,
            "semanticHandles": 0,
            "frames": 0,
            "private": "never-export",
            "maskChildren": True,
        }

        def event(method, **params):
            return {"message": json.dumps({"message": {"method": method, "params": params}})}

        logs = [
            [
                event(
                    "Network.requestWillBeSent",
                    requestId="private-id",
                    request={
                        "url": "https://bawtt.ydmap.cn/api/getVenueOrderList?token=never-export"
                    },
                ),
                event(
                    "Network.responseReceived",
                    response={
                        "url": "https://bawtt.ydmap.cn/api/getVenueOrderList?token=never-export",
                        "status": 200,
                        "mimeType": "text/html",
                        "headers": {"secret": "never-export"},
                    },
                ),
                event(
                    "Network.loadingFailed",
                    requestId="private-id",
                    type="XHR",
                    errorText="net::ERR_CERT_AUTHORITY_INVALID",
                ),
                event(
                    "Network.loadingFailed", type="Script", errorText="net::ERR_NAME_NOT_RESOLVED"
                ),
                event("Network.loadingFailed", type="Script", blockedReason="csp"),
                event(
                    "Network.responseReceived",
                    response={
                        "url": "https://bawtt.ydmap.cn/api/getSportVenueConfig?token=never-export",
                        "status": 200,
                        "mimeType": "text/html",
                    },
                ),
            ],
            [
                {"message": "Content Security Policy never-export"},
                {"message": "ReferenceError never-export"},
            ],
        ]
        driver.execute.side_effect = [{"value": events} for events in logs]
        result = server._access_diagnostics(driver)
        self.assertEqual(driver.execute.call_args_list[0].args, ("getLog", {"type": "performance"}))
        self.assertEqual(driver.execute.call_args_list[1].args, ("getLog", {"type": "browser"}))
        self.assertEqual(result["performanceLogEntries"], 6)
        self.assertEqual(result["configHtmlResponses"], 1)
        self.assertEqual(result["browserLogEntries"], 2)
        self.assertEqual(result["orderHtmlResponses"], 1)
        self.assertEqual(result["lastOrderStatus"], 200)
        self.assertEqual(result["orderFailures"], 1)
        self.assertEqual(result["scriptFailures"], 2)
        for key in (
            "tlsFailures",
            "dnsFailures",
            "blockedFailures",
            "cspErrors",
            "referenceErrors",
        ):
            self.assertEqual(result[key], 1)
        self.assertEqual(result["legacyHandles"], 1)
        self.assertNotIn("maskChildren", result)
        self.assertNotIn("never-export", json.dumps(result))
        self.assertTrue(all(type(value) is int for value in result.values()))


class Clock:
    value = 100.0

    def monotonic(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


class FakeElement:
    def __init__(self, driver: FakeDriver, target: str) -> None:
        self.driver = driver
        self.target = target

    def click(self) -> None:
        self.driver.clicked.append(self.target)


class FakeDriver:
    def __init__(self) -> None:
        self.visited: list[str] = []
        self.clicked: list[str] = []

    def get(self, url: str) -> None:
        self.visited.append(url)

    def set_page_load_timeout(self, seconds: float) -> None:
        pass

    def execute_script(self, script: str, argument: str) -> FakeElement:
        if script != server.FIND_DATE_JS:
            raise AssertionError("unexpected browser script")
        return FakeElement(self, argument)


def snapshot(
    booking_date: date = TODAY,
    generation: int = 1,
    *,
    venue: str = "dsh",
    key: str = "",
    available: bool = True,
) -> dict[str, object]:
    if venue != "dsh" or key:
        raise ValueError("unsupported fixture venue or product")
    product_id, product_name, court_name = "100000", "网球场", "1号风雨场"
    host, sales_id = "wxsports.ydmap.cn", "100220"
    return {
        "captcha": False,
        "accessError": None,
        "ready": True,
        "signature": "same-availability",
        "courts": {court_name: [["18:00", "19:00"]]} if available else {},
        "courtNames": [court_name],
        "cellCount": 12,
        "pageHost": host,
        "selectedDate": booking_date.isoformat(),
        "queryDate": booking_date.isoformat(),
        "selectedProduct": product_id,
        "sourceProduct": product_id,
        "selectedSalesId": sales_id,
        "sourceSalesId": sales_id,
        "productName": product_name,
        "productNameField": "itemName",
        "productInCatalog": True,
        "availableDates": [(TODAY + timedelta(days=offset)).isoformat() for offset in range(7)],
        "loadingCounter": 0,
        "loadGeneration": generation,
        "dataVersion": {"platforms": generation * 2 - 1, "orders": generation * 2},
    }


DSH_IDENTITY = {
    "host": "wxsports.ydmap.cn",
    "sales_id": "100220",
    "sales_item_id": "100000",
    "label": "",
}


class PiYdmapScraperTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.driver = FakeDriver()
        self.browser_starts: list[tuple[str, Path, float]] = []
        self.browser_events: list[str] = []

        def start(url, *, profile):
            self.browser_events.append("start")
            self.browser_starts.append((url, profile, self.clock.value))
            return object()

        contexts = [
            patch.object(server, "datetime", FixedDatetime),
            patch.object(server.time, "monotonic", self.clock.monotonic),
            patch.object(server.time, "sleep", self.clock.sleep),
            patch.object(server, "_cleanup_stale_browser"),
            patch.object(server, "_start_chromium", side_effect=start),
            patch.object(server, "_wait_devtools"),
            patch.object(server, "_attach", return_value=self.driver),
            patch.object(
                server, "_stop", side_effect=lambda *_: self.browser_events.append("stop")
            ),
        ]
        for context in contexts:
            context.start()
            self.addCleanup(context.stop)

    def install_payloads(self, payloads: list[dict[str, object]]) -> None:
        queue = list(payloads)
        last = queue[-1]

        def extract(_driver, **kwargs):
            nonlocal last
            if queue:
                last = queue.pop(0)
            return dict(last)

        context = patch.object(server, "_extract_day", side_effect=extract)
        self.extract = context.start()
        self.addCleanup(context.stop)

    def test_initial_page_warmup_precedes_attach_without_reloading(self) -> None:
        self.install_payloads([{"captcha": True, "ready": False}])
        attached_at = []
        server._attach.side_effect = (
            lambda **kwargs: attached_at.append(self.clock.value) or self.driver
        )
        result = server.scrape_available_slots("dsh", 2)
        self.assertEqual(attached_at, [104.0])
        self.assertEqual(result["error"], "captcha")
        self.assertEqual(self.driver.visited, [])

    def test_browser_environment_reports_versions_without_private_capabilities(self) -> None:
        driver = types.SimpleNamespace(
            capabilities={
                "browserVersion": "137.0.7151.119",
                "chrome": {
                    "chromedriverVersion": "138.0.1.2 (private-build)",
                    "userDataDir": "private-profile",
                },
                "secret": "private-cookie",
            }
        )
        report = server._browser_environment(driver)
        self.assertFalse(report["userAgentOverrideEnabled"])
        self.assertFalse(report["driverMajorMatchesBrowser"])
        self.assertEqual(report["driverVersion"], "138.0.1.2")
        self.assertFalse(report["profileResetBeforeScrape"])
        self.assertNotIn("private", str(report))
        driver.capabilities["browserVersion"] = "private-token"
        self.assertEqual(server._browser_environment(driver), {})

    def group_payloads(self, *, venue="dsh", key="", available=True):
        return [
            snapshot(TODAY, 1, venue=venue, key=key, available=available),
            snapshot(TOMORROW, 2, venue=venue, key=key, available=available),
            snapshot(TODAY, 3, venue=venue, key=key, available=available),
        ]

    def test_browser_exception_retains_only_bounded_phase_and_sentinel(self) -> None:
        exception_type = type("JavascriptException", (Exception,), {})
        with patch.object(
            server,
            "_extract_day",
            side_effect=exception_type("bookability_predicate_invalid private-cookie-value"),
        ):
            result = server.scrape_available_slots("dsh", 2)
        self.assertEqual(result["error"], "bookability_predicate_invalid")
        self.assertEqual(result["days"], [])
        self.assertEqual(
            result["diagnostics"],
            {"failurePhase": "initial_schedule", "requestedProduct": "100000"},
        )
        self.assertNotIn("private-cookie-value", str(result))

    def test_driver_deadline_aborts_hung_command_without_repeating_source_request(self) -> None:
        service = object()
        self.driver._ydmap_service = service
        timer = Mock()
        error = type("ReadTimeoutError", (Exception,), {})

        def hung(*args, **kwargs):
            timer_factory.call_args.args[1]()
            raise error("private-wire-message")

        with (
            patch.object(server.threading, "Timer", return_value=timer) as timer_factory,
            patch.object(server, "_extract_day", side_effect=hung) as extract,
            patch.object(server, "_stop_driver_service") as stop_service,
            patch.object(server, "_access_diagnostics", return_value={"browserLogUnavailable": 1}),
        ):
            result = server.scrape_available_slots("dsh", 2)
        self.assertEqual(timer_factory.call_args.args[0], 105)
        timer.start.assert_called_once()
        timer.cancel.assert_called_once()
        stop_service.assert_called_once_with(service)
        extract.assert_called_once()
        self.assertEqual(result["error"], "ReadTimeoutError")
        self.assertEqual(result["days"], [])
        self.assertEqual(result["diagnostics"]["accessDiagnostics"], {"browserLogUnavailable": 1})
        self.assertEqual(self.browser_events, ["start", "stop"])
        self.assertNotIn("private-wire-message", str(result))

    def wait_for_tomorrow(self):
        return server._wait_for_schedule(
            self.driver,
            timeout=2,
            expected_date=TOMORROW.isoformat(),
            previous=snapshot(),
            **DSH_IDENTITY,
        )

    def test_initial_schedule_timeout_keeps_passive_diagnostics_without_challenge(self):
        self.install_payloads([{"ready": False, "captcha": False}])
        with patch.object(server, "_access_diagnostics", return_value={"typeErrors": 1}) as probe:
            result = self.wait_for_tomorrow()
        probe.assert_called_once_with(self.driver)
        self.assertEqual(result["error"], "schedule_not_ready")
        self.assertEqual(result["accessDiagnostics"], {"typeErrors": 1})

    def test_missing_schedule_without_challenge_is_available_to_opt_in_ui_diagnostic(self):
        for diagnostic in (False, True):
            with (
                self.subTest(diagnostic=diagnostic),
                patch.object(
                    server, "_wait_for_schedule", return_value={"ready": False, "captcha": False}
                ),
                patch.object(server, "_capture_failure_ui", return_value=None) as capture,
            ):
                result = server.scrape_available_slots("dsh", 2, source_evidence=diagnostic)
                self.assertEqual(capture.call_count, int(diagnostic))
                self.assertEqual(result["error"], "schedule_not_ready")
                self.assertFalse(result["captcha"])
                self.assertEqual(result["days"], [])

    def test_dsh_preserves_names_and_single_group(self) -> None:
        self.install_payloads(self.group_payloads(venue="dsh"))
        result = server.scrape_available_slots("dsh", 2)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.driver.visited, [])
        self.assertEqual(self.clock.value, 104)  # Only its existing initial warm-up.
        for day in result["days"]:
            self.assertEqual(day["courts"], {"1号风雨场": [["18:00", "19:00"]]})
            self.assertEqual([group["key"] for group in day["groups"]], [""])

    def test_empty_availability_is_valid_when_all_courts_are_loaded(self) -> None:
        self.install_payloads(self.group_payloads(available=False))
        result = server.scrape_available_slots("dsh", 2)
        self.assertTrue(result["ok"], result)
        for day in result["days"]:
            self.assertEqual(day["courts"], {})
            self.assertEqual(day["court_names"], ["1号风雨场"])

    def test_unknown_venue_does_not_start_browser(self) -> None:
        for venue in ("nope", "baoti"):
            with self.subTest(venue=venue):
                result = server.scrape_available_slots(venue, 2)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "unknown_venue:" + venue)
        server._start_chromium.assert_not_called()

    def test_retired_source_and_verification_inputs_cannot_start_browser(self) -> None:
        with patch.dict(
            server.os.environ,
            {
                "YDMAP_AUTHORIZED_VERIFICATION": "1",
                "YDMAP_DIAGNOSTIC_FIRST_PRODUCT": "windrain",
            },
        ):
            for query in ("venue=baoti", "venue=dsh&verification=once"):
                with self.subTest(query=query):
                    handler = server.Handler.__new__(server.Handler)
                    handler.path = "/inspect?" + query
                    responses = []
                    handler._send_json = lambda status, body, target=responses: target.append(
                        (status, body)
                    )
                    handler.do_GET()
                    self.assertEqual(responses[0][0], 400)
                    self.assertEqual(responses[0][1]["error"], "unsupported_inspection")
        server._start_chromium.assert_not_called()

    def test_mid_date_challenge_discards_all_partial_days(self) -> None:
        self.install_payloads(
            [snapshot(), snapshot(TOMORROW, 2), {"captcha": True, "ready": False}]
        )
        result = server.scrape_available_slots("dsh", 2)
        self.assertFalse(result["ok"])
        self.assertTrue(result["captcha"])
        self.assertEqual(result["error"], "captcha")
        self.assertEqual(result["days"], [])
        self.assertEqual(self.driver.visited, [])
        self.assertEqual(len(self.browser_starts), 1)
        self.assertEqual(server._stop.call_count, 1)

    def test_mid_date_failure_discards_all_partial_days(self) -> None:
        stale = {**snapshot(TODAY, 2), "signature": "different"}
        self.install_payloads([snapshot(), snapshot(TOMORROW, 2), stale])
        result = server.scrape_available_slots("dsh", 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "source_not_refreshed")
        self.assertEqual(result["days"], [])

    def test_wrong_venue_or_product_cannot_be_relabelled(self) -> None:
        cases = [
            ("pageHost", "bawtt.ydmap.cn", "venue_host_mismatch"),
            ("sourceSalesId", "104036", "venue_id_mismatch"),
            ("sourceProduct", "111317", "product_id_mismatch"),
            ("productInCatalog", False, "product_name_unverified"),
            ("productName", "", "product_name_unverified"),
        ]
        for key, value, error in cases:
            with self.subTest(key=key):
                self.assertEqual(
                    server._snapshot_issue({**snapshot(), key: value}, **DSH_IDENTITY), error
                )

    def test_unavailable_calendar_date_fails_without_selecting_another_day(self) -> None:
        self.install_payloads([{**snapshot(), "availableDates": [TODAY.isoformat()]}])
        result = server.scrape_available_slots("dsh", 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "requested_date_unavailable")
        self.assertEqual(self.driver.clicked, [])

    def test_one_day_request_observes_refresh_before_emitting_today(self) -> None:
        self.install_payloads(self.group_payloads(venue="dsh"))
        result = server.scrape_available_slots("dsh", 1)
        self.assertTrue(result["ok"], result)
        self.assertEqual([day["date"] for day in result["days"]], [TODAY.isoformat()])
        self.assertEqual(self.driver.clicked, ["11-02", "11-01"])

    def test_stale_date_with_changed_availability_is_not_accepted(self) -> None:
        self.install_payloads([{**snapshot(TODAY, 2), "signature": "changed"}])
        result = self.wait_for_tomorrow()
        self.assertFalse(result["ready"])
        self.assertEqual(result["error"], "date_not_selected")

    def test_selected_date_without_refreshed_source_arrays_is_not_accepted(self) -> None:
        self.install_payloads([{**snapshot(TOMORROW, 2), "dataVersion": snapshot()["dataVersion"]}])
        result = self.wait_for_tomorrow()
        self.assertFalse(result["ready"])
        self.assertEqual(result["error"], "source_not_refreshed")

    def test_identical_availability_with_fresh_source_date_is_accepted(self) -> None:
        self.install_payloads([snapshot(TOMORROW, 2)])
        result = self.wait_for_tomorrow()
        self.assertTrue(result["ready"])
        self.assertEqual(self.extract.call_count, 1)

    def test_only_one_refreshed_array_or_incomplete_load_is_not_accepted(self) -> None:
        cases = [
            ("dataVersion", {"platforms": 3, "orders": 2}, "source_not_refreshed"),
            ("dataVersion", {"platforms": 1, "orders": 4}, "source_not_refreshed"),
            ("loadGeneration", 1, "source_not_refreshed"),
            ("loadingCounter", 1, "schedule_loading"),
            ("queryDate", TODAY.isoformat(), "date_identity_mismatch"),
        ]
        for key, value, error in cases:
            with self.subTest(key=key, value=value):
                result = server._snapshot_issue(
                    {**snapshot(TOMORROW, 2), key: value},
                    expected_date=TOMORROW.isoformat(),
                    previous=snapshot(),
                    **DSH_IDENTITY,
                )
                self.assertEqual(result, error)

    def test_access_restriction_is_terminal_without_retries(self) -> None:
        for error in ("captcha", "rate_limited", "login_required"):
            with self.subTest(error=error):
                self.install_payloads([{**snapshot(), "accessError": error}])
                result = server._wait_for_schedule(self.driver, timeout=25, **DSH_IDENTITY)
                self.assertFalse(result["ready"])
                self.assertEqual(result["error"], error)
                self.assertEqual(self.extract.call_count, 1)

    def test_total_deadline_caps_wait(self) -> None:
        self.install_payloads([{}])
        result = server._wait_for_schedule(
            self.driver, timeout=45, deadline=self.clock.value + 2, **DSH_IDENTITY
        )
        self.assertFalse(result["ready"])
        self.assertEqual(self.clock.value, 102.0)

    def test_health_identifies_exact_server_source_release_and_busy_state(self) -> None:
        handler = server.Handler.__new__(server.Handler)
        handler.path = "/healthz"
        responses = []
        handler._send_json = lambda status, body: responses.append((status, body))
        with patch.dict(server.os.environ, {"YDMAP_DEPLOYMENT_COMMIT": "a" * 40}):
            server.SCRAPE_LOCK.acquire()
            try:
                handler.do_GET()
            finally:
                server.SCRAPE_LOCK.release()
        status, body = responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(body["protocolVersion"], 2)
        self.assertEqual(body["deploymentCommit"], "a" * 40)
        self.assertEqual(body["sourceSha256"], hashlib.sha256(SERVER_PATH.read_bytes()).hexdigest())
        self.assertEqual(
            body["venues"],
            ["baoti_covered", "baoti_indoor", "baoti_outdoor", "dsh", "hmg", "lhty", "xmty"],
        )
        self.assertTrue(body["busy"])
        self.assertFalse(body["baoti_busy"])
        self.assertFalse(body["ftty_busy"])

    def test_optional_evidence_is_collected_only_after_validated_date_refresh(self) -> None:
        diagnostic = {
            "schema_version": 1,
            "bookability_verified": False,
            "source_cell_count": 12,
            "matched_cell_count": 0,
            "unmatched_cell_count": 12,
            "coverage_complete": False,
            "component_scan_truncated": False,
            "source_truncated": False,
            "components": [],
            "methods": [],
            "samples": [],
        }
        self.install_payloads(
            [
                snapshot(venue="dsh"),
                snapshot(TOMORROW, 2, venue="dsh"),
                {**snapshot(TOMORROW, 2, venue="dsh"), "sourceEvidence": diagnostic},
                snapshot(TODAY, 3, venue="dsh"),
                {**snapshot(TODAY, 3, venue="dsh"), "sourceEvidence": diagnostic},
            ]
        )
        result = server.scrape_available_slots("dsh", 2, source_evidence=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            [call.kwargs for call in self.extract.call_args_list],
            [{}, {}, {"source_evidence": True}, {}, {"source_evidence": True}],
        )
        for day in result["days"]:
            self.assertFalse(day["groups"][0]["source_evidence"]["bookability_verified"])

    def test_evidence_capture_revalidates_identity_and_discards_failure(self) -> None:
        for failed in (
            {"captcha": True, "ready": False},
            {**snapshot(TODAY, 2, venue="dsh"), "sourceEvidence": {"private": "never-export"}},
        ):
            with self.subTest(failed=failed):
                self.install_payloads(
                    [snapshot(venue="dsh"), snapshot(TOMORROW, 2, venue="dsh"), failed]
                )
                result = server.scrape_available_slots("dsh", 2, source_evidence=True)
                self.assertFalse(result["ok"])
                self.assertEqual(result["days"], [])
                self.assertNotIn("source_evidence", str(result))
                self.assertNotIn("never-export", str(result))

    def test_http_evidence_requires_exact_explicit_flag(self) -> None:
        for suffix, expected in (
            ("", False),
            ("&evidence=true", False),
            ("&evidence=source-v1", True),
            ("&evidence=source-v1&evidence=other", False),
        ):
            with self.subTest(suffix=suffix):
                handler = server.Handler.__new__(server.Handler)
                handler.path = "/inspect?venue=dsh&days=2" + suffix
                handler._send_json = lambda *args: None
                with patch.object(
                    server, "scrape_available_slots", return_value={"ok": True}
                ) as scrape:
                    handler.do_GET()
                    scrape.assert_called_once_with("dsh", 2, source_evidence=expected)

    def test_ordinary_watcher_results_never_include_source_evidence(self) -> None:
        self.install_payloads(self.group_payloads(venue="dsh"))
        result = server.scrape_available_slots("dsh", 2)
        self.assertTrue(result["ok"])
        self.assertNotIn("source_evidence", str(result))
        self.assertTrue(all(not call.kwargs for call in self.extract.call_args_list))

    def test_busy_inspect_is_serialized_before_starting_a_second_browser(self) -> None:
        handler = server.Handler.__new__(server.Handler)
        handler.path = "/inspect?venue=dsh&days=2"
        responses = []
        handler._send_json = lambda status, body: responses.append((status, body))
        server.SCRAPE_LOCK.acquire()
        try:
            handler.do_GET()
        finally:
            server.SCRAPE_LOCK.release()
        self.assertEqual(responses[0][0], 429)
        self.assertEqual(responses[0][1]["error"], "busy")
        server._start_chromium.assert_not_called()


class PiDriverLifecycleTest(unittest.TestCase):
    def test_ui_capture_is_opt_in_and_refuses_contact_or_login_content(self) -> None:
        driver = Mock(spec=["execute_script", "get_screenshot_as_png"])
        with patch.dict(server.os.environ, {"YDMAP_CAPTURE_BROWSER_UI": "0"}):
            self.assertIsNone(server._capture_failure_ui(driver, "dsh"))
        driver.execute_script.assert_not_called()
        driver.execute_script.return_value = True
        with patch.dict(server.os.environ, {"YDMAP_CAPTURE_BROWSER_UI": "1"}):
            self.assertIsNone(server._capture_failure_ui(driver, "dsh"))
        driver.get_screenshot_as_png.assert_not_called()

    def test_public_verification_capture_is_bounded_and_hash_identified(self) -> None:
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl0l3sAAAAASUVORK5CYII="
        )
        driver = Mock(spec=["execute_script", "get_screenshot_as_png"])
        driver.execute_script.return_value = False
        driver.get_screenshot_as_png.return_value = png
        with patch.dict(server.os.environ, {"YDMAP_CAPTURE_BROWSER_UI": "1"}):
            image = server._capture_failure_ui(driver, "dsh")
            self.assertEqual(image["sha256"], hashlib.sha256(png).hexdigest())
            self.assertEqual(base64.b64decode("".join(image["chunks"])), png)
            driver.get_screenshot_as_png.return_value = b"x" * (server.UI_CAPTURE_MAX_BYTES + 1)
            self.assertIsNone(server._capture_failure_ui(driver, "dsh"))

    def test_native_browser_launch_uses_fixed_profile_and_no_user_agent_override(self) -> None:
        profile = Path("/tmp/service-profile/dsh-main")
        with patch.object(server.subprocess, "Popen") as popen:
            server._start_chromium(server.DSH_BOOKING_URL, profile=profile)
        command = popen.call_args.args[0]
        self.assertIn("--user-data-dir=" + str(profile), command)
        self.assertFalse(any(argument.startswith("--user-agent=") for argument in command))

    def test_source_sanitizer_removes_nested_private_literals_and_comments(self) -> None:
        code = """function textFun(e) {
          const a = `private-template ${/}/.test(e) ? `nested-private ${e}` : "private-string"}`;
          const b = "https://private.example/?token=private-token";
          const c = /private-regexp/g; /* private-comment */
          return e.className === "noOpen" ? "已预订" : "免费";
        }"""
        source, redacted, incomplete = server._sanitize_function_source(code)
        self.assertTrue(redacted)
        self.assertFalse(incomplete)
        self.assertNotIn("private", source)
        self.assertNotIn("https://", source)
        self.assertNotIn("`", source)
        self.assertIn('"noOpen"', source)
        self.assertIn('"已预订"', source)

    def test_unterminated_literal_is_redacted_and_marked_incomplete(self) -> None:
        source, redacted, incomplete = server._sanitize_function_source(
            'function textFun(){return "private-unfinished'
        )
        self.assertTrue(redacted)
        self.assertTrue(incomplete)
        self.assertNotIn("private", source)

    def test_connection_timeout_is_set_before_creating_session(self) -> None:
        connection = Mock()
        remote_module = types.ModuleType("selenium.webdriver.remote.remote_connection")
        remote_module.RemoteConnection = Mock(return_value=connection)
        config_module = types.ModuleType("selenium.webdriver.remote.client_config")
        config_module.ClientConfig = Mock(
            side_effect=lambda **kwargs: types.SimpleNamespace(**kwargs)
        )
        service = Mock(service_url="http://127.0.0.1:12345")
        driver = Mock()
        timer = Mock()

        def attach_remote(*, command_executor, options):
            self.assertIs(command_executor, connection)
            config = remote_module.RemoteConnection.call_args.kwargs["client_config"]
            self.assertEqual(config.timeout, 30)
            self.assertGreater(config.timeout, 20)
            self.assertFalse(config.keep_alive)
            self.assertEqual(config.remote_server_addr, service.service_url)
            self.assertEqual(options.debugger_address, f"127.0.0.1:{server.DEBUG_PORT}")
            return driver

        with (
            patch.dict(
                sys.modules,
                {remote_module.__name__: remote_module, config_module.__name__: config_module},
            ),
            patch.object(server, "Options", return_value=Mock()),
            patch.object(server, "Service", return_value=service),
            patch.object(server.threading, "Timer", return_value=timer) as timer_factory,
            patch.object(server.webdriver, "Remote", side_effect=attach_remote, create=True),
        ):
            self.assertIs(server._attach(timeout=17), driver)
        timer_factory.assert_called_once_with(17, server._stop_driver_service, args=(service,))
        timer.start.assert_called_once()
        timer.cancel.assert_called_once()
        service.start.assert_called_once()
        self.assertIs(driver._ydmap_service, service)
        self.assertEqual(driver._ydmap_client_config.timeout, 30)
        connection.set_timeout.assert_not_called()
        driver.set_page_load_timeout.assert_called_once_with(20)
        driver.set_script_timeout.assert_called_once_with(8)

    def test_cleanup_keeps_short_wire_timeout_inside_reserved_budget(self) -> None:
        driver, proc = Mock(), Mock(pid=12345)
        driver._ydmap_client_config = types.SimpleNamespace(timeout=30)
        driver._ydmap_service = types.SimpleNamespace(process=None)

        def quit_driver():
            self.assertEqual(driver._ydmap_client_config.timeout, 5)

        driver.quit.side_effect = quit_driver
        with patch.object(server.os, "killpg"):
            server._stop(proc, driver)
        driver.quit.assert_called_once()
        driver.close.assert_called_once()
        proc.wait.assert_called_once_with(timeout=5)

    def test_graceful_close_falls_back_to_bounded_process_termination(self) -> None:
        driver, proc = Mock(), Mock(pid=12345)
        driver._ydmap_client_config = types.SimpleNamespace(timeout=30)
        driver._ydmap_service = types.SimpleNamespace(process=None)
        proc.wait.side_effect = [TimeoutError(), None]
        with patch.object(server.os, "killpg") as terminate:
            server._stop(proc, driver)
        self.assertEqual(proc.wait.call_args_list, [call(timeout=5), call(timeout=8)])
        terminate.assert_called_once()

    def test_unresponsive_driver_process_is_killed_with_bounded_wait(self) -> None:
        process = Mock()
        process.wait.side_effect = TimeoutError()
        service = Mock(process=process)
        server._stop_driver_service(service)
        process.wait.assert_called_once_with(timeout=2)
        process.kill.assert_called_once()
        self.assertIsNone(service.process)

    def test_cleanup_rejects_shared_or_outside_tmp_profile(self) -> None:
        for path in ("/tmp", "/", "/home"):
            with (
                self.subTest(path=path),
                patch.object(server, "PROFILE", Path(path)),
                patch.object(server.subprocess, "run") as run,
            ):
                with self.assertRaisesRegex(ValueError, "dedicated directory"):
                    server._cleanup_stale_browser()
                run.assert_not_called()

    def test_cleanup_preserves_dedicated_session_and_private_permissions(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="pi-ydmap-test-") as directory:
            profile = Path(directory) / "profile"
            profile.mkdir(mode=0o755)
            marker = profile / "Cookies"
            marker.write_bytes(b"offline-test-session")
            with (
                patch.object(server, "PROFILE", profile),
                patch.object(server.subprocess, "run"),
                patch.object(server.time, "sleep"),
            ):
                server._cleanup_stale_browser()
                server._cleanup_stale_browser()
            self.assertEqual(marker.read_bytes(), b"offline-test-session")
            self.assertEqual(profile.stat().st_mode & 0o777, 0o700)

    def test_service_recreates_marked_root_after_temporary_storage_loss(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="pi-ydmap-test-") as directory:
            profile = Path(directory) / "new-service-profile"
            product = profile / "baoti-windrain"
            with (
                patch.object(server, "PROFILE", profile),
                patch.object(server.subprocess, "run"),
                patch.object(server.time, "sleep"),
            ):
                server._cleanup_stale_browser(product)
                marker = profile / ".pi-ydmap-profile"
                self.assertEqual(marker.read_bytes(), b"pi-ydmap-service-profile-v2\n")
                self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
                cache = product / "Cookies"
                cache.write_bytes(b"offline-test-session")
                marker_before = marker.stat().st_mtime_ns
                server._cleanup_stale_browser(product)
                self.assertEqual(marker.stat().st_mtime_ns, marker_before)
                self.assertEqual(cache.read_bytes(), b"offline-test-session")
                self.assertEqual(profile.stat().st_mode & 0o777, 0o700)

    def test_product_profile_cannot_escape_service_directory(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="pi-ydmap-test-") as directory:
            base = Path(directory) / "service"
            other = Path(directory) / "other"
            other.mkdir(mode=0o755)
            with (
                patch.object(server, "PROFILE", base),
                patch.object(server.subprocess, "run") as run,
            ):
                with self.assertRaisesRegex(ValueError, "dedicated directory"):
                    server._cleanup_stale_browser(other)
                run.assert_not_called()
            self.assertEqual(other.stat().st_mode & 0o777, 0o755)

    def test_product_profile_rejects_cross_product_symlink(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="pi-ydmap-test-") as directory:
            base = Path(directory)
            target = base / "baoti-indoor"
            target.mkdir(mode=0o755)
            link = base / "baoti-outdoor"
            link.symlink_to(target)
            with (
                patch.object(server, "PROFILE", base),
                patch.object(server.subprocess, "run") as run,
            ):
                with self.assertRaisesRegex(ValueError, "dedicated directory"):
                    server._cleanup_stale_browser(link)
                run.assert_not_called()
            self.assertEqual(target.stat().st_mode & 0o777, 0o755)

    def test_cleanup_rejects_profile_symlink_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="pi-ydmap-test-") as directory:
            target = Path(directory) / "target"
            target.mkdir(mode=0o755)
            link = Path(directory) / "profile"
            link.symlink_to(target)
            with (
                patch.object(server, "PROFILE", link),
                patch.object(server.subprocess, "run") as run,
            ):
                with self.assertRaisesRegex(ValueError, "dedicated directory"):
                    server._cleanup_stale_browser()
                run.assert_not_called()
            self.assertEqual(target.stat().st_mode & 0o777, 0o755)


class BaotiProxyScrapeTest(unittest.TestCase):
    def setUp(self) -> None:
        with server._PROXY_STATE_LOCK:
            server._STICKY_PROXY = None
            server._PROXY_LIST_CACHE = (0.0, [])
            server._PROXY_COOLDOWNS.clear()

    def test_validate_proxy_accepts_only_global_ipv4_endpoints(self) -> None:
        self.assertEqual(server._validate_proxy("36.147.78.166:443"), "36.147.78.166:443")
        for bad in (
            "",
            "127.0.0.1:8080",
            "10.0.0.1:8080",
            "192.168.1.1:8080",
            "169.254.169.254:80",
            "example.com:8080",
            "http://36.147.78.166:443",
            "user:pass@36.147.78.166:443",
            "36.147.78.166:0",
            "36.147.78.166:70000",
            "36.147.78.166",
            "36.147.78.166:443 extra",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(server._validate_proxy(bad))

    def test_probe_proxy_uses_http11_connect_and_strict_tls_html_check(self) -> None:
        sent_chunks: list[bytes] = []

        class FakeTlsSock:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload
                self._offset = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def settimeout(self, timeout: float) -> None:
                pass

            def sendall(self, data: bytes) -> None:
                sent_chunks.append(data)

            def recv(self, size: int) -> bytes:
                chunk = self._payload[self._offset : self._offset + size]
                self._offset += len(chunk)
                return chunk

        class FakeRawSock:
            def __init__(self, connect_resp: bytes) -> None:
                self._connect_resp = connect_resp
                self._sent = False

            def settimeout(self, timeout: float) -> None:
                pass

            def sendall(self, data: bytes) -> None:
                sent_chunks.append(data)

            def recv(self, size: int) -> bytes:
                if not self._sent:
                    self._sent = True
                    return self._connect_resp
                return b""

            def close(self) -> None:
                pass

        html_body = b"<!DOCTYPE html><html>" + b"x" * 1200 + b"</html>"
        good_tls = FakeTlsSock(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n" + html_body)
        ctx = Mock()
        ctx.wrap_socket.return_value = good_tls
        with (
            patch.object(
                server.socket,
                "create_connection",
                return_value=FakeRawSock(b"HTTP/1.1 200 Connection Established\r\n\r\n"),
            ),
            patch.object(server.ssl, "create_default_context", return_value=ctx),
        ):
            ok, elapsed = server._probe_proxy(
                "36.147.78.166:443",
                "https://bawtt.ydmap.cn/booking/schedule/104036?salesItemId=111317",
            )
        self.assertTrue(ok)
        self.assertGreaterEqual(elapsed, 0.0)
        self.assertIn(b"CONNECT bawtt.ydmap.cn:443 HTTP/1.1\r\n", sent_chunks[0])
        self.assertIn(b"Host: bawtt.ydmap.cn:443\r\n", sent_chunks[0])
        ctx.wrap_socket.assert_called_once()
        self.assertEqual(ctx.wrap_socket.call_args.kwargs["server_hostname"], "bawtt.ydmap.cn")

        # Reject tiny/non-HTML or challenge responses.
        bad_tls = FakeTlsSock(b"HTTP/1.1 200 OK\r\n\r\n<html>tiny</html>")
        ctx.wrap_socket.return_value = bad_tls
        with (
            patch.object(
                server.socket,
                "create_connection",
                return_value=FakeRawSock(b"HTTP/1.1 200 Connection Established\r\n\r\n"),
            ),
            patch.object(server.ssl, "create_default_context", return_value=ctx),
        ):
            ok, _ = server._probe_proxy(
                "36.147.78.166:443",
                "https://bawtt.ydmap.cn/booking/schedule/104036?salesItemId=111317",
            )
        self.assertFalse(ok)

    def test_start_chromium_only_sets_proxy_flag_when_provided(self) -> None:
        profile = Path("/tmp/service-profile/baoti-main")
        with patch.object(server.subprocess, "Popen") as popen:
            server._start_chromium(server.DSH_BOOKING_URL, profile=profile)
            direct_cmd = popen.call_args.args[0]
            server._start_chromium(
                server.BAOTI_BOOKING_URL + "111317",
                profile=profile,
                proxy="36.147.78.166:443",
            )
            proxy_cmd = popen.call_args.args[0]
        self.assertFalse(any(arg.startswith("--proxy-server=") for arg in direct_cmd))
        self.assertIn("--proxy-server=http://36.147.78.166:443", proxy_cmd)
        self.assertNotIn("--ignore-certificate-errors", proxy_cmd)

    def test_proxy_unavailable_fails_without_starting_browser_or_leaking_ips(self) -> None:
        with server._PROXY_STATE_LOCK:
            server._BAOTI_DIRECT_COOLDOWN_UNTIL = server.time.monotonic() + 600.0
        try:
            with (
                patch.object(server, "_select_working_proxies", return_value=[]),
                patch.object(server, "_start_chromium") as start_browser,
            ):
                result = server.scrape_available_slots(
                    "baoti_outdoor", 2, proxies=["36.147.78.166:443"]
                )
        finally:
            with server._PROXY_STATE_LOCK:
                server._BAOTI_DIRECT_COOLDOWN_UNTIL = 0.0
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "proxy_unavailable")
        self.assertNotIn("36.147.78.166", json.dumps(result))
        start_browser.assert_not_called()

    def test_proxy_failover_cools_down_captcha_proxy_and_keeps_sticky_winner(self) -> None:
        attempts: list[str | None] = []

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, proxy=None, budget_seconds=135
        ):
            attempts.append(proxy)
            if proxy == "36.147.78.166:443":
                return server._stop_with_error(error="captcha", venue=venue, captcha=True)
            return {
                "schema_version": 2,
                "ok": True,
                "captcha": False,
                "venue": venue,
                "days": [],
            }

        with server._PROXY_STATE_LOCK:
            server._BAOTI_DIRECT_COOLDOWN_UNTIL = server.time.monotonic() + 600.0
        try:
            with (
                patch.object(
                    server,
                    "_select_working_proxies",
                    return_value=["36.147.78.166:443", "101.251.204.174:8080"],
                ),
                patch.object(server, "_scrape_available_slots", side_effect=fake_scrape),
            ):
                result = server.scrape_available_slots(
                    "baoti_indoor", 2, proxies=["36.147.78.166:443", "101.251.204.174:8080"]
                )
        finally:
            with server._PROXY_STATE_LOCK:
                server._BAOTI_DIRECT_COOLDOWN_UNTIL = 0.0
        self.assertTrue(result["ok"])
        self.assertEqual(result["diagnostics"]["transport"], "proxy")
        self.assertEqual(attempts, ["36.147.78.166:443", "101.251.204.174:8080"])
        self.assertEqual(server._STICKY_PROXY, "101.251.204.174:8080")
        self.assertIn("36.147.78.166:443", server._PROXY_COOLDOWNS)

    def test_http_inspect_passes_validated_proxies_only_for_proxy_venues(self) -> None:
        handler = server.Handler.__new__(server.Handler)
        handler.path = (
            "/inspect?venue=baoti_outdoor&days=2&proxies=127.0.0.1:8080,36.147.78.166:443"
        )
        handler._send_json = lambda *args: None
        with patch.object(server, "scrape_available_slots", return_value={"ok": True}) as scrape:
            handler.do_GET()
            scrape.assert_called_once_with(
                "baoti_outdoor",
                2,
                source_evidence=False,
                proxies=["36.147.78.166:443"],
            )

        handler.path = "/inspect?venue=dsh&days=2&proxies=36.147.78.166:443"
        with patch.object(server, "scrape_available_slots", return_value={"ok": True}) as scrape:
            handler.do_GET()
            scrape.assert_called_once_with("dsh", 2, source_evidence=False)

    def test_select_working_proxies_tracks_live_passed_list_and_drops_evicted_sticky(self) -> None:
        with server._PROXY_STATE_LOCK:
            server._STICKY_PROXY = "9.9.9.9:8080"
        probed: list[str] = []

        def fake_probe(proxy: str, url: str) -> tuple[bool, float]:
            probed.append(proxy)
            return True, 0.2

        with patch.object(server, "_probe_proxy", side_effect=fake_probe):
            selected = server._select_working_proxies(
                "https://bawtt.ydmap.cn/booking/schedule/104036?salesItemId=111317",
                ["36.147.78.166:443", "101.251.204.174:8080"],
                limit=2,
            )
        self.assertNotIn("9.9.9.9:8080", probed)
        self.assertEqual(set(selected), {"36.147.78.166:443", "101.251.204.174:8080"})
        self.assertEqual(server._PROXY_LIST_CACHE[1], ["36.147.78.166:443", "101.251.204.174:8080"])

    def test_select_working_proxies_avoids_cooldown_starvation_and_keeps_challenge_blocked(
        self,
    ) -> None:
        dead_proxies = [f"8.8.8.{i}:8080" for i in range(1, 11)]
        cooled_good = "36.147.78.166:443"
        cooled_captcha = "101.251.204.174:8080"
        with server._PROXY_STATE_LOCK:
            server._STICKY_PROXY = None
            server._PROXY_COOLDOWNS.clear()
            server._PROXY_COOLDOWNS[cooled_good] = (server.time.monotonic() + 120.0, False)
            server._PROXY_COOLDOWNS[cooled_captcha] = (server.time.monotonic() + 900.0, True)

        probed: list[str] = []

        def fake_probe(proxy: str, url: str) -> tuple[bool, float]:
            probed.append(proxy)
            if proxy in {cooled_good, cooled_captcha}:
                return True, 0.3
            return False, float("inf")

        with (
            patch.object(server, "_probe_proxy", side_effect=fake_probe),
            patch.object(server, "_fetch_remote_proxy_list", return_value=[]),
        ):
            selected = server._select_working_proxies(
                "https://bawtt.ydmap.cn/booking/schedule/104036?salesItemId=111317",
                [*dead_proxies, cooled_good, cooled_captcha],
                limit=3,
            )
        self.assertEqual(selected, [cooled_good])
        self.assertIn(cooled_good, probed)
        self.assertNotIn(cooled_captcha, probed)

    def test_select_working_proxies_uses_only_isz_list_without_secondary_fallback(self) -> None:
        with server._PROXY_STATE_LOCK:
            server._STICKY_PROXY = None
            server._PROXY_COOLDOWNS.clear()
            server._PROXY_LIST_CACHE = (0.0, [])

        with (
            patch.object(server, "_fetch_remote_proxy_list", return_value=[]) as remote_fetch,
            patch.object(server, "_probe_proxy", return_value=(False, float("inf"))),
        ):
            selected = server._select_working_proxies(
                "https://bawtt.ydmap.cn/booking/schedule/104036?salesItemId=111317",
                ["8.8.8.1:8080"],
                limit=3,
            )
        self.assertEqual(selected, [])
        remote_fetch.assert_not_called()
        self.assertFalse(hasattr(server, "BAOTI_FALLBACK_PROXY_LIST_URL"))

    def test_baoti_lock_and_debug_port_are_isolated_from_direct_venues(self) -> None:
        responses: list[tuple[int, dict[str, object]]] = []

        def fake_send(status: int, payload: dict[str, object]) -> None:
            responses.append((status, payload))

        handler = server.Handler.__new__(server.Handler)
        handler._send_json = fake_send

        # Holding SCRAPE_LOCK blocks direct venues, not baoti.
        server.SCRAPE_LOCK.acquire()
        try:
            handler.path = "/inspect?venue=dsh&days=2"
            with patch.object(server, "scrape_available_slots") as scrape:
                handler.do_GET()
                scrape.assert_not_called()
            handler.path = "/inspect?venue=baoti_outdoor&days=2"
            with patch.object(server, "scrape_available_slots", return_value={"ok": True}):
                handler.do_GET()
        finally:
            server.SCRAPE_LOCK.release()
        self.assertEqual([s for s, _ in responses], [429, 200])
        self.assertEqual(responses[0][1]["error"], "busy")

        responses.clear()
        # Holding BAOTI_SCRAPE_LOCK blocks baoti, not direct venues.
        server.BAOTI_SCRAPE_LOCK.acquire()
        try:
            handler.path = "/inspect?venue=baoti_indoor&days=2"
            with patch.object(server, "scrape_available_slots") as scrape:
                handler.do_GET()
                scrape.assert_not_called()
            handler.path = "/inspect?venue=hmg&days=2"
            with patch.object(server, "scrape_available_slots", return_value={"ok": True}):
                handler.do_GET()
        finally:
            server.BAOTI_SCRAPE_LOCK.release()
        self.assertEqual([s for s, _ in responses], [429, 200])
        self.assertEqual(responses[0][1]["error"], "busy")

        # Both direct and proxied baoti use BAOTI_DEBUG_PORT, direct dsh uses DEBUG_PORT.
        seen_ports: list[int] = []

        def fake_start(url, *, profile=None, proxy=None, debug_port=server.DEBUG_PORT):
            seen_ports.append(debug_port)
            return Mock(pid=1)

        with (
            patch.object(server, "_cleanup_stale_browser") as cleanup,
            patch.object(server, "_start_chromium", side_effect=fake_start),
            patch.object(server, "_wait_devtools") as wait_dev,
            patch.object(server, "_attach", side_effect=RuntimeError("stop_after_attach")) as att,
            patch.object(server, "_stop"),
            patch.object(server.time, "sleep"),
        ):
            server._scrape_available_slots("dsh", 2, source_evidence=False)
            server._scrape_available_slots("baoti_outdoor", 2, source_evidence=False, proxy=None)
            server._scrape_available_slots(
                "baoti_outdoor", 2, source_evidence=False, proxy="36.147.78.166:443"
            )
        self.assertEqual(
            seen_ports, [server.DEBUG_PORT, server.BAOTI_DEBUG_PORT, server.BAOTI_DEBUG_PORT]
        )
        self.assertEqual(
            cleanup.call_args_list[0].kwargs.get("debug_port", server.DEBUG_PORT),
            server.DEBUG_PORT,
        )
        self.assertEqual(cleanup.call_args_list[1].kwargs["debug_port"], server.BAOTI_DEBUG_PORT)
        self.assertEqual(cleanup.call_args_list[2].kwargs["debug_port"], server.BAOTI_DEBUG_PORT)
        self.assertEqual(
            wait_dev.call_args_list[0].kwargs.get("debug_port", server.DEBUG_PORT),
            server.DEBUG_PORT,
        )
        self.assertEqual(wait_dev.call_args_list[1].kwargs["debug_port"], server.BAOTI_DEBUG_PORT)
        self.assertEqual(wait_dev.call_args_list[2].kwargs["debug_port"], server.BAOTI_DEBUG_PORT)
        self.assertEqual(
            att.call_args_list[0].kwargs.get("debug_port", server.DEBUG_PORT),
            server.DEBUG_PORT,
        )
        self.assertEqual(att.call_args_list[1].kwargs["debug_port"], server.BAOTI_DEBUG_PORT)
        self.assertFalse(att.call_args_list[1].kwargs["proxied"])
        self.assertEqual(att.call_args_list[2].kwargs["debug_port"], server.BAOTI_DEBUG_PORT)
        self.assertTrue(att.call_args_list[2].kwargs["proxied"])

    def test_ftty_lock_and_debug_port_are_isolated_from_dsh_and_baoti(self) -> None:
        responses: list[tuple[int, dict[str, object]]] = []

        def fake_send(status: int, payload: dict[str, object]) -> None:
            responses.append((status, payload))

        handler = server.Handler.__new__(server.Handler)
        handler._send_json = fake_send

        # Holding FTTY_SCRAPE_LOCK blocks xmty/hmg/lhty, not dsh or baoti.
        server.FTTY_SCRAPE_LOCK.acquire()
        try:
            for venue in ("xmty", "hmg", "lhty"):
                handler.path = f"/inspect?venue={venue}&days=2"
                with patch.object(server, "scrape_available_slots") as scrape:
                    handler.do_GET()
                    scrape.assert_not_called()
            for venue in ("dsh", "baoti_outdoor"):
                handler.path = f"/inspect?venue={venue}&days=2"
                with patch.object(server, "scrape_available_slots", return_value={"ok": True}):
                    handler.do_GET()
        finally:
            server.FTTY_SCRAPE_LOCK.release()
        self.assertEqual([s for s, _ in responses], [429, 429, 429, 200, 200])
        self.assertEqual(responses[0][1]["error"], "busy")

        # Holding SCRAPE_LOCK blocks dsh, not ftty or baoti.
        responses.clear()
        server.SCRAPE_LOCK.acquire()
        try:
            handler.path = "/inspect?venue=dsh&days=2"
            with patch.object(server, "scrape_available_slots") as scrape:
                handler.do_GET()
                scrape.assert_not_called()
            for venue in ("hmg", "baoti_outdoor"):
                handler.path = f"/inspect?venue={venue}&days=2"
                with patch.object(server, "scrape_available_slots", return_value={"ok": True}):
                    handler.do_GET()
        finally:
            server.SCRAPE_LOCK.release()
        self.assertEqual([s for s, _ in responses], [429, 200, 200])

        # Direct hmg uses FTTY_DEBUG_PORT with proxied=False, distinct from dsh and baoti.
        seen_ports: list[int] = []

        def fake_start(url, *, profile=None, proxy=None, debug_port=server.DEBUG_PORT):
            seen_ports.append(debug_port)
            return Mock(pid=1)

        with (
            patch.object(server, "_cleanup_stale_browser") as cleanup,
            patch.object(server, "_start_chromium", side_effect=fake_start),
            patch.object(server, "_wait_devtools") as wait_dev,
            patch.object(server, "_attach", side_effect=RuntimeError("stop_after_attach")) as att,
            patch.object(server, "_stop"),
            patch.object(server.time, "sleep"),
        ):
            server._scrape_available_slots("dsh", 2, source_evidence=False)
            server._scrape_available_slots("baoti_outdoor", 2, source_evidence=False, proxy=None)
            server._scrape_available_slots("hmg", 2, source_evidence=False)
        self.assertEqual(
            seen_ports, [server.DEBUG_PORT, server.BAOTI_DEBUG_PORT, server.FTTY_DEBUG_PORT]
        )
        self.assertEqual(cleanup.call_args_list[2].kwargs["debug_port"], server.FTTY_DEBUG_PORT)
        self.assertEqual(wait_dev.call_args_list[2].kwargs["debug_port"], server.FTTY_DEBUG_PORT)
        self.assertEqual(att.call_args_list[2].kwargs["debug_port"], server.FTTY_DEBUG_PORT)
        self.assertFalse(att.call_args_list[2].kwargs["proxied"])

    def test_scrape_retries_up_to_three_proxies_and_leaves_direct_untouched(self) -> None:
        with server._PROXY_STATE_LOCK:
            server._STICKY_PROXY = None
            server._PROXY_COOLDOWNS.clear()
            server._BAOTI_DIRECT_COOLDOWN_UNTIL = server.time.monotonic() + 600.0
        attempts: list[str | None] = []

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, proxy=None, budget_seconds=135
        ):
            attempts.append(proxy)
            if proxy == "1.1.1.1:80":
                return server._stop_with_error(error="TimeoutException", venue=venue)
            if proxy == "2.2.2.2:80":
                return server._stop_with_error(error="schedule_not_ready", venue=venue)
            return {"schema_version": 2, "ok": True, "captcha": False, "venue": venue, "days": []}

        try:
            with (
                patch.object(
                    server,
                    "_select_working_proxies",
                    return_value=["1.1.1.1:80", "2.2.2.2:80", "3.3.3.3:80"],
                ),
                patch.object(server, "_scrape_available_slots", side_effect=fake_scrape),
            ):
                result = server.scrape_available_slots("baoti_covered", 2)
        finally:
            with server._PROXY_STATE_LOCK:
                server._BAOTI_DIRECT_COOLDOWN_UNTIL = 0.0
        self.assertTrue(result["ok"])
        self.assertEqual(result["diagnostics"]["transport"], "proxy")
        self.assertEqual(attempts, ["1.1.1.1:80", "2.2.2.2:80", "3.3.3.3:80"])
        self.assertEqual(server._STICKY_PROXY, "3.3.3.3:80")
        self.assertIn("1.1.1.1:80", server._PROXY_COOLDOWNS)
        self.assertIn("2.2.2.2:80", server._PROXY_COOLDOWNS)

    def test_baoti_direct_first_succeeds_without_selecting_proxies(self) -> None:
        with server._PROXY_STATE_LOCK:
            server._BAOTI_DIRECT_COOLDOWN_UNTIL = 0.0
        seen_proxies: list[str | None] = []

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, proxy=None, budget_seconds=135
        ):
            seen_proxies.append(proxy)
            return {"schema_version": 2, "ok": True, "captcha": False, "venue": venue, "days": []}

        with (
            patch.object(server, "_select_working_proxies") as select_proxies,
            patch.object(server, "_scrape_available_slots", side_effect=fake_scrape),
        ):
            result = server.scrape_available_slots(
                "baoti_outdoor", 2, proxies=["36.147.78.166:443"]
            )
        self.assertTrue(result["ok"])
        self.assertEqual(seen_proxies, [None])
        self.assertEqual(result["diagnostics"]["transport"], "direct")
        select_proxies.assert_not_called()

    def test_baoti_direct_challenge_trips_cooldown_and_falls_back_to_isz_proxies(self) -> None:
        with server._PROXY_STATE_LOCK:
            server._STICKY_PROXY = None
            server._PROXY_COOLDOWNS.clear()
            server._BAOTI_DIRECT_COOLDOWN_UNTIL = 0.0
        attempts: list[str | None] = []

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, proxy=None, budget_seconds=135
        ):
            attempts.append(proxy)
            if proxy is None:
                return server._stop_with_error(error="captcha", venue=venue, captcha=True)
            return {"schema_version": 2, "ok": True, "captcha": False, "venue": venue, "days": []}

        try:
            with (
                patch.object(
                    server, "_select_working_proxies", return_value=["36.147.78.166:443"]
                ) as select_proxies,
                patch.object(server, "_scrape_available_slots", side_effect=fake_scrape),
            ):
                result = server.scrape_available_slots(
                    "baoti_outdoor", 2, proxies=["36.147.78.166:443"]
                )
            self.assertTrue(result["ok"])
            self.assertEqual(result["diagnostics"]["transport"], "proxy")
            self.assertEqual(attempts, [None, "36.147.78.166:443"])
            self.assertTrue(server._baoti_direct_in_cooldown())
            select_proxies.assert_called_once()

            # When no fallback proxy is available after rate_limited, return original error cleanly.
            with server._PROXY_STATE_LOCK:
                server._BAOTI_DIRECT_COOLDOWN_UNTIL = 0.0
            with (
                patch.object(server, "_select_working_proxies", return_value=[]),
                patch.object(
                    server,
                    "_scrape_available_slots",
                    return_value=server._stop_with_error(
                        error="rate_limited", venue="baoti_indoor"
                    ),
                ),
            ):
                no_proxy = server.scrape_available_slots("baoti_indoor", 2, proxies=[])
            self.assertFalse(no_proxy["ok"])
            self.assertEqual(no_proxy["error"], "rate_limited")
            self.assertEqual(no_proxy["diagnostics"]["proxyFallback"], "unavailable")
            self.assertTrue(server._baoti_direct_in_cooldown())
        finally:
            with server._PROXY_STATE_LOCK:
                server._BAOTI_DIRECT_COOLDOWN_UNTIL = 0.0

    def test_baoti_direct_transient_error_does_not_trip_cooldown_or_use_proxy(self) -> None:
        with server._PROXY_STATE_LOCK:
            server._BAOTI_DIRECT_COOLDOWN_UNTIL = 0.0
        with (
            patch.object(server, "_select_working_proxies") as select_proxies,
            patch.object(
                server,
                "_scrape_available_slots",
                return_value=server._stop_with_error(
                    error="ReadTimeoutError", venue="baoti_outdoor"
                ),
            ),
        ):
            result = server.scrape_available_slots(
                "baoti_outdoor", 2, proxies=["36.147.78.166:443"]
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "ReadTimeoutError")
        self.assertEqual(result["diagnostics"]["transport"], "direct")
        self.assertFalse(server._baoti_direct_in_cooldown())
        select_proxies.assert_not_called()

    def test_baoti_select_date_tab_uses_pointer_actions_and_checks_occlusion(self) -> None:
        driver = Mock()
        recorded: list[tuple[str, object]] = []

        class FakeActionBuilder:
            def __init__(self, target_driver: object) -> None:
                recorded.append(("init", target_driver))
                self.pointer_action = self

            def move_to_location(self, x: int, y: int) -> None:
                recorded.append(("move", (x, y)))

            def click(self) -> None:
                recorded.append(("click", None))

            def perform(self) -> None:
                recorded.append(("perform", None))

        action_mod = sys.modules["selenium.webdriver.common.actions.action_builder"]
        with patch.object(action_mod, "ActionBuilder", FakeActionBuilder, create=True):
            driver.execute_script.return_value = {"x": 693.4, "y": 89.2, "clickable": True}
            self.assertIsNone(server._select_date_tab(driver, "baoti_outdoor", "2026-11-28"))
            self.assertEqual(
                recorded,
                [("init", driver), ("move", (693, 89)), ("click", None), ("perform", None)],
            )

            recorded.clear()
            driver.execute_script.return_value = {"x": 693.4, "y": 89.2, "clickable": False}
            self.assertEqual(
                server._select_date_tab(driver, "baoti_outdoor", "2026-11-28"),
                "date_tab_occluded:2026-11-28",
            )
            self.assertEqual(recorded, [])

            driver.execute_script.return_value = None
            self.assertEqual(
                server._select_date_tab(driver, "baoti_outdoor", "2026-11-28"),
                "date_tab_not_found:2026-11-28",
            )

    def test_probe_proxy_rejects_ydmap_rate_limit_json_200(self) -> None:
        class FakeTlsSock:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload
                self._offset = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def settimeout(self, timeout: float) -> None:
                pass

            def sendall(self, data: bytes) -> None:
                pass

            def recv(self, size: int) -> bytes:
                chunk = self._payload[self._offset : self._offset + size]
                self._offset += len(chunk)
                return chunk

        class FakeRawSock:
            def __init__(self, connect_resp: bytes) -> None:
                self._connect_resp = connect_resp
                self._sent = False

            def settimeout(self, timeout: float) -> None:
                pass

            def sendall(self, data: bytes) -> None:
                pass

            def recv(self, size: int) -> bytes:
                if not self._sent:
                    self._sent = True
                    return self._connect_resp
                return b""

            def close(self) -> None:
                pass

        rate_limit_html = (
            "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n<!DOCTYPE html><html>"
            + '{"code":999998,"msg":"您访问的频次过快"}'
            + "x" * 1200
        ).encode()
        ctx = Mock()
        ctx.wrap_socket.return_value = FakeTlsSock(rate_limit_html)
        with (
            patch.object(
                server.socket,
                "create_connection",
                return_value=FakeRawSock(b"HTTP/1.1 200 Connection Established\r\n\r\n"),
            ),
            patch.object(server.ssl, "create_default_context", return_value=ctx),
        ):
            ok, _ = server._probe_proxy(
                "36.147.78.166:443",
                "https://bawtt.ydmap.cn/booking/schedule/104036?salesItemId=111317",
            )
        self.assertFalse(ok)

    def test_venue_profile_shares_persistent_profile_per_origin(self) -> None:
        base = Path("/var/lib/pi-ydmap-scraper/profile-v2")
        with patch.object(server, "PROFILE", base):
            self.assertEqual(server._venue_profile("dsh", ""), base / "dsh-main")
            for ftty in ("xmty", "hmg", "lhty"):
                self.assertEqual(server._venue_profile(ftty, ""), base / "ftty-main")
            for baoti in ("baoti_outdoor", "baoti_indoor", "baoti_covered"):
                self.assertEqual(server._venue_profile(baoti, ""), base / "baoti-main")

    def test_cleanup_allows_dedicated_persistent_profile_base_and_rejects_base_itself(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="pi-ydmap-persist-") as directory:
            persist_base = Path(directory) / "pi-ydmap-scraper"
            persist_base.mkdir(mode=0o755)
            profile = persist_base / "profile-v2"
            with (
                patch.object(server, "PROFILE_BASE", persist_base),
                patch.object(server, "ALLOWED_PROFILE_ROOTS", (persist_base,)),
                patch.object(server, "PROFILE", persist_base),
                patch.object(server.subprocess, "run") as run,
            ):
                with self.assertRaisesRegex(ValueError, "dedicated directory"):
                    server._cleanup_stale_browser()
                run.assert_not_called()

            with (
                patch.object(server, "PROFILE_BASE", persist_base),
                patch.object(server, "ALLOWED_PROFILE_ROOTS", (persist_base,)),
                patch.object(server, "PROFILE", profile),
                patch.object(server.subprocess, "run"),
                patch.object(server.time, "sleep"),
            ):
                server._cleanup_stale_browser(profile / "ftty-main", debug_port=9226)
                self.assertEqual(
                    (profile / ".pi-ydmap-profile").read_bytes(),
                    b"pi-ydmap-service-profile-v2\n",
                )
                self.assertTrue((profile / "ftty-main").is_dir())

    def test_chromium_tmpdir_is_isolated_per_port_and_removed_on_stop(self) -> None:
        profile = Path("/tmp/service-profile/ftty-main")
        debug_port = 19299
        tmpdir = server._chromium_tmpdir(debug_port)
        server._remove_chromium_tmpdir(tmpdir)
        try:
            with patch.object(server.subprocess, "Popen") as popen:
                fake_proc = Mock(pid=54321)
                fake_proc.wait.return_value = 0
                popen.return_value = fake_proc
                proc = server._start_chromium(
                    server.FTTY_BOOKING_URLS["xmty"],
                    profile=profile,
                    debug_port=debug_port,
                )
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env["TMPDIR"], str(tmpdir))
            self.assertTrue(tmpdir.is_dir())
            (tmpdir / ".org.chromium.Chromium.dummy").mkdir()
            driver = Mock()
            driver._ydmap_client_config = types.SimpleNamespace(timeout=30)
            driver._ydmap_service = types.SimpleNamespace(process=None)
            server._stop(proc, driver)
            self.assertFalse(tmpdir.exists())
        finally:
            server._remove_chromium_tmpdir(tmpdir)

    def test_login_redirect_and_401_order_status_classify_as_login_required(self) -> None:
        self.assertIn("/(?:user\\/login|pages\\/login\\/login)", server.EXTRACT_DAY_JS)
        self.assertIn("您好，?请登录", server.EXTRACT_DAY_JS)
        self.assertIn("手机短信验证登录", server.EXTRACT_DAY_JS)

        driver = Mock()
        with (
            patch.object(server, "_extract_day", return_value={"ready": False, "cellCount": 0}),
            patch.object(
                server,
                "_access_diagnostics",
                return_value={"orderJsonResponses": 1, "lastOrderStatus": 401},
            ),
            patch.object(server.time, "sleep"),
            patch.object(server.time, "monotonic", side_effect=[0.0, 0.0, 0.5, 5.0]),
        ):
            result = server._wait_for_schedule(driver, timeout=1, **DSH_IDENTITY)
        self.assertFalse(result["ready"])
        self.assertEqual(result["error"], "login_required")
        self.assertEqual(result["accessDiagnostics"]["lastOrderStatus"], 401)


class PiFttyMultiAccountFailoverTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(dir="/tmp", prefix="pi-ydmap-ftty-acct-")
        self.addCleanup(self._tmpdir.cleanup)
        self.profile_root = Path(self._tmpdir.name) / "profile-v2"
        self.profile_root.mkdir(mode=0o700)
        self.clock = Clock()
        self.reset_state()
        contexts = [
            patch.object(server, "PROFILE", self.profile_root),
            patch.object(server.time, "monotonic", self.clock.monotonic),
        ]
        for context in contexts:
            context.start()
            self.addCleanup(context.stop)
        self.addCleanup(self.reset_state)

    @staticmethod
    def reset_state() -> None:
        with server._FTTY_ACCOUNT_LOCK:
            server._FTTY_ACCOUNT_STATES.clear()
            server._FTTY_SEEN_RESET_TOKENS.clear()
            server._FTTY_ROTATION_BAG.clear()
            server._FTTY_ROTATION_CYCLE_MEMBERS.clear()
            server._FTTY_LAST_GLOBAL_ACCOUNT = None
            server._FTTY_LAST_VENUE_ACCOUNT.clear()

    def write_accounts(self, accounts: list[dict[str, object]]) -> None:
        (self.profile_root / server.FTTY_ACCOUNTS_CONFIG_NAME).write_text(
            json.dumps({"schema_version": 1, "accounts": accounts}),
            encoding="utf-8",
        )

    def test_missing_config_falls_back_to_ftty_main_and_rejects_bad_ids(self) -> None:
        enabled, _ = server._load_ftty_accounts_config()
        self.assertEqual(enabled, ["ftty-main"])
        self.assertEqual(
            server._venue_profile("xmty", "", account_id="ftty-acct-2"),
            self.profile_root / "ftty-acct-2",
        )
        with self.assertRaises(ValueError):
            server._venue_profile("xmty", "", account_id="../escape")

    def test_shuffled_rotation_never_repeats_adjacent_global_or_venue_accounts(self) -> None:
        self.write_accounts(
            [
                {"id": "ftty-main", "enabled": True},
                {"id": "ftty-acct-2", "enabled": True},
                {"id": "ftty-acct-3", "enabled": True},
                {"id": "ftty-disabled", "enabled": False},
            ]
        )
        rng = server.random.Random(20261225)
        venues = ("xmty", "hmg", "lhty")
        last_global: str | None = None
        last_per_venue: dict[str, str] = {}
        counts: dict[str, int] = {"ftty-main": 0, "ftty-acct-2": 0, "ftty-acct-3": 0}

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, budget_seconds=135, account_id=None
        ):
            return {
                "schema_version": 2,
                "ok": True,
                "captcha": False,
                "venue": venue,
                "days": [],
            }

        with (
            patch.object(server, "_FTTY_SHUFFLE", rng.shuffle),
            patch.object(server, "_scrape_available_slots", side_effect=fake_scrape),
        ):
            for step in range(30):
                venue = venues[step % len(venues)]
                result = server.scrape_available_slots(venue, 2)
                self.assertTrue(result["ok"])
                picked = result["diagnostics"]["accountId"]
                self.assertIn(picked, counts)
                self.assertNotEqual(picked, last_global)
                self.assertNotEqual(picked, last_per_venue.get(venue))
                last_global = picked
                last_per_venue[venue] = picked
                counts[picked] += 1

        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)

    def test_login_required_quarantines_account_and_fails_over_within_same_request(self) -> None:
        self.write_accounts(
            [
                {"id": "ftty-main", "enabled": True, "reset_at": "2026-12-25T00:00:00+00:00"},
                {"id": "ftty-acct-2", "enabled": True},
                {"id": "ftty-acct-3", "enabled": True},
            ]
        )
        attempts: list[str] = []

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, budget_seconds=135, account_id=None
        ):
            assert account_id is not None
            attempts.append(account_id)
            if account_id == "ftty-main":
                return server._stop_with_error(error="login_required", venue=venue)
            return {"schema_version": 2, "ok": True, "captcha": False, "venue": venue, "days": []}

        with (
            patch.object(server, "_FTTY_SHUFFLE", lambda seq: None),
            patch.object(server, "_scrape_available_slots", side_effect=fake_scrape),
        ):
            first = server.scrape_available_slots("xmty", 2)
            self.assertTrue(first["ok"])
            self.assertEqual(attempts, ["ftty-main", "ftty-acct-2"])
            self.assertEqual(first["diagnostics"]["accountId"], "ftty-acct-2")
            self.assertEqual(
                first["diagnostics"]["attemptedAccounts"], ["ftty-main", "ftty-acct-2"]
            )
            self.assertEqual(first["diagnostics"]["failoverCount"], 1)
            self.assertEqual(first["diagnostics"]["healthyAccountCount"], 2)
            self.assertEqual(first["diagnostics"]["degradedAccounts"], ["ftty-main"])

            # Subsequent calls must keep ftty-main quarantined even though reset_at existed at boot.
            attempts.clear()
            second = server.scrape_available_slots("hmg", 2)
            self.assertTrue(second["ok"])
            self.assertEqual(attempts, ["ftty-acct-3"])

            # Operator bumps reset_at via CLI; ftty-main immediately returns to healthy.
            server._mutate_ftty_account_entry("ftty-main", bump_reset=True)
            summary = server._ftty_accounts_summary()
            self.assertEqual(summary["healthyCount"], 3)
            self.assertEqual(summary["degradedAccounts"], [])

    def test_quick_transient_failures_still_reach_third_healthy_account(self) -> None:
        """Two fast schedule_timeouts must not skip a remaining healthy account.

        Distinct from the 70s non-final attempt-budget truncation: failures here
        finish in well under FTTY_MIN_FAILOVER_REMAINING_SECONDS, so budget is
        not the limiter — only the old per-request transient cap of 2 was.
        """
        self.write_accounts(
            [
                {"id": "ftty-main", "enabled": True},
                {"id": "ftty-acct-2", "enabled": True},
                {"id": "ftty-acct-3", "enabled": True},
            ]
        )
        attempts: list[str] = []

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, budget_seconds=135, account_id=None
        ):
            assert account_id is not None
            attempts.append(account_id)
            if account_id in {"ftty-main", "ftty-acct-2"}:
                return server._stop_with_error(error="schedule_timeout", venue=venue)
            return {
                "schema_version": 2,
                "ok": True,
                "captcha": False,
                "venue": venue,
                "days": [{"date": "2026-12-28", "courts": {"1号场": [["18:00", "19:00"]]}}],
            }

        with (
            patch.object(server, "_FTTY_SHUFFLE", lambda seq: None),
            patch.object(server, "_scrape_available_slots", side_effect=fake_scrape),
        ):
            result = server.scrape_available_slots("xmty", 2)

        self.assertTrue(result["ok"], result)
        self.assertEqual(attempts, ["ftty-main", "ftty-acct-2", "ftty-acct-3"])
        self.assertEqual(result["diagnostics"]["accountId"], "ftty-acct-3")
        self.assertEqual(result["diagnostics"]["failoverCount"], 2)
        self.assertNotIn("failoverStoppedReason", result["diagnostics"])
        summary = server._ftty_accounts_summary()
        by_id = {item["id"]: item for item in summary["accounts"]}
        self.assertEqual(by_id["ftty-main"]["status"], "cooldown")
        self.assertEqual(by_id["ftty-acct-2"]["status"], "cooldown")
        self.assertEqual(by_id["ftty-acct-3"]["status"], "healthy")

    def test_rotation_after_success_still_fails_over_past_two_transient_accounts(self) -> None:
        """No-repeat rotation must not leave the healthy account unreachable.

        After acct-3 succeeds, the next tick prefers other accounts first. If
        those two fail quickly, failover must still reach acct-3 in-request
        instead of stopping at transient_limit_reached and wiping availability.
        """
        self.write_accounts(
            [
                {"id": "ftty-main", "enabled": True},
                {"id": "ftty-acct-2", "enabled": True},
                {"id": "ftty-acct-3", "enabled": True},
            ]
        )
        # Seed rotation memory as if acct-3 just won the previous venue tick.
        server._mark_ftty_account_success("ftty-acct-3", venue="xmty")
        with server._FTTY_ACCOUNT_LOCK:
            server._FTTY_ROTATION_BAG[:] = ["ftty-main", "ftty-acct-2", "ftty-acct-3"]
            server._FTTY_ROTATION_CYCLE_MEMBERS = {
                "ftty-main",
                "ftty-acct-2",
                "ftty-acct-3",
            }

        attempts: list[str] = []

        def two_bad_one_good(
            venue, days, *, source_evidence, runtime=None, budget_seconds=135, account_id=None
        ):
            assert account_id is not None
            attempts.append(account_id)
            if account_id == "ftty-acct-3":
                return {
                    "schema_version": 2,
                    "ok": True,
                    "captcha": False,
                    "venue": venue,
                    "days": [],
                }
            return server._stop_with_error(error="schedule_timeout", venue=venue)

        with (
            patch.object(server, "_FTTY_SHUFFLE", lambda seq: None),
            patch.object(server, "_scrape_available_slots", side_effect=two_bad_one_good),
        ):
            result = server.scrape_available_slots("hmg", 2)

        self.assertTrue(result["ok"], result)
        self.assertEqual(attempts[0], "ftty-main")
        self.assertIn("ftty-acct-2", attempts)
        self.assertEqual(attempts[-1], "ftty-acct-3")
        self.assertEqual(result["diagnostics"]["accountId"], "ftty-acct-3")
        self.assertGreaterEqual(result["diagnostics"]["failoverCount"], 2)
        self.assertNotIn("failoverStoppedReason", result["diagnostics"])

    def test_consecutive_challenges_stop_failover_to_protect_remaining_accounts(self) -> None:
        self.write_accounts(
            [
                {"id": "ftty-main", "enabled": True},
                {"id": "ftty-acct-2", "enabled": True},
                {"id": "ftty-acct-3", "enabled": True},
            ]
        )
        attempts: list[str] = []

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, budget_seconds=135, account_id=None
        ):
            assert account_id is not None
            attempts.append(account_id)
            return server._stop_with_error(error="captcha", venue=venue, captcha=True)

        with (
            patch.object(server, "_FTTY_SHUFFLE", lambda seq: None),
            patch.object(server, "_scrape_available_slots", side_effect=fake_scrape),
        ):
            result = server.scrape_available_slots("xmty", 2)
        self.assertFalse(result["ok"])
        self.assertEqual(attempts, ["ftty-main", "ftty-acct-2"])
        self.assertEqual(result["diagnostics"]["failoverStoppedReason"], "suspected_ip_challenge")
        summary = server._ftty_accounts_summary()
        by_id = {item["id"]: item for item in summary["accounts"]}
        self.assertEqual(by_id["ftty-main"]["status"], "cooldown")
        self.assertEqual(by_id["ftty-acct-2"]["status"], "cooldown")
        self.assertEqual(by_id["ftty-acct-3"]["status"], "healthy")

    def test_structural_error_does_not_penalize_account_or_fail_over(self) -> None:
        self.write_accounts(
            [
                {"id": "ftty-main", "enabled": True},
                {"id": "ftty-acct-2", "enabled": True},
            ]
        )
        attempts: list[str] = []

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, budget_seconds=135, account_id=None
        ):
            assert account_id is not None
            attempts.append(account_id)
            return server._stop_with_error(error="bookability_predicate_unavailable", venue=venue)

        with (
            patch.object(server, "_FTTY_SHUFFLE", lambda seq: None),
            patch.object(server, "_scrape_available_slots", side_effect=fake_scrape),
        ):
            result = server.scrape_available_slots("hmg", 2)
        self.assertFalse(result["ok"])
        self.assertEqual(attempts, ["ftty-main"])
        self.assertEqual(result["diagnostics"]["failoverStoppedReason"], "non_account_error")
        self.assertEqual(server._ftty_accounts_summary()["healthyCount"], 2)

    def test_explicit_account_query_runs_only_target_and_clears_quarantine_on_success(self) -> None:
        server._mark_ftty_account_login_required("ftty-acct-2")
        seen: list[str] = []

        def fake_scrape(
            venue, days, *, source_evidence, runtime=None, budget_seconds=135, account_id=None
        ):
            assert account_id is not None
            seen.append(account_id)
            return {"schema_version": 2, "ok": True, "captcha": False, "venue": venue, "days": []}

        handler = server.Handler.__new__(server.Handler)
        responses: list[tuple[int, dict[str, object]]] = []
        handler._send_json = lambda status, body: responses.append((status, body))
        with patch.object(server, "_scrape_available_slots", side_effect=fake_scrape):
            handler.path = "/inspect?venue=xmty&days=2&account=ftty-acct-2"
            handler.do_GET()
            handler.path = "/inspect?venue=xmty&days=2&account=../bad"
            handler.do_GET()
            handler.path = "/inspect?venue=dsh&days=2&account=ftty-acct-2"
            handler.do_GET()
        self.assertEqual([s for s, _ in responses], [200, 400, 400])
        self.assertEqual(seen, ["ftty-acct-2"])
        self.assertEqual(responses[1][1]["error"], "invalid_account")
        self.assertEqual(responses[2][1]["error"], "unsupported_inspection")
        with server._FTTY_ACCOUNT_LOCK:
            self.assertEqual(server._FTTY_ACCOUNT_STATES["ftty-acct-2"]["status"], "healthy")

    def test_healthz_exposes_privacy_safe_ftty_account_summary_and_cli_manages_config(self) -> None:
        (self.profile_root / "ftty-acct-2").mkdir(mode=0o700)
        doc = server._mutate_ftty_account_entry(
            "ftty-acct-2", enabled=True, bump_reset=True, require_profile_dir=True
        )
        self.assertEqual([a["id"] for a in doc["accounts"]], ["ftty-main", "ftty-acct-2"])
        handler = server.Handler.__new__(server.Handler)
        handler.path = "/healthz"
        responses: list[tuple[int, dict[str, object]]] = []
        handler._send_json = lambda status, body: responses.append((status, body))
        handler.do_GET()
        status, body = responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(body["fttyAccounts"]["enabledCount"], 2)
        self.assertEqual(body["fttyAccounts"]["healthyCount"], 2)
        server._mutate_ftty_account_entry("ftty-acct-2", enabled=False)
        self.assertEqual(server._load_ftty_accounts_config()[0], ["ftty-main"])


if __name__ == "__main__":
    unittest.main()
