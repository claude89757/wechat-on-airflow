#!/usr/bin/env python3
from __future__ import annotations

import importlib
import sys
import types
import unittest


class FakeDAG:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.args = args
        self.kwargs = kwargs

    def __enter__(self) -> FakeDAG:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


class FakePythonOperator:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.args = args
        self.kwargs = kwargs

    def __rshift__(self, other: object) -> object:
        return other


class FakeVariable:
    values: dict[str, object] = {}

    @classmethod
    def get(cls, key: str, default: object = None, deserialize_json: bool = False) -> object:
        return cls.values.get(key, default)

    @classmethod
    def set(
        cls,
        key: str,
        value: object,
        description: str | None = None,
        serialize_json: bool = False,
    ) -> None:
        cls.values[key] = value


def _slot(court_name: str, start: str) -> dict[str, object]:
    end_hour, end_minute = (int(part) for part in start.split(":"))
    return {
        "classRoomName": court_name,
        "beginDatetime": f"2026-11-07 {start}:00",
        "endDatetime": f"2026-11-07 {end_hour:02d}:59:00",
        "apptInfo": {"canApptOrNot": True},
    }


def install_import_stubs() -> None:
    airflow_module = types.ModuleType("airflow")
    airflow_sdk_module = types.ModuleType("airflow.sdk")
    airflow_sdk_module.DAG = FakeDAG
    airflow_sdk_module.Variable = FakeVariable
    python_module = types.ModuleType("airflow.providers.standard.operators.python")
    python_module.PythonOperator = FakePythonOperator
    sys.modules.setdefault("airflow", airflow_module)
    sys.modules.setdefault("airflow.sdk", airflow_sdk_module)
    sys.modules.setdefault("airflow.providers", types.ModuleType("airflow.providers"))
    sys.modules.setdefault(
        "airflow.providers.standard", types.ModuleType("airflow.providers.standard")
    )
    sys.modules.setdefault(
        "airflow.providers.standard.operators",
        types.ModuleType("airflow.providers.standard.operators"),
    )
    sys.modules["airflow.providers.standard.operators.python"] = python_module


install_import_stubs()
pospal_venue = importlib.import_module("wechat_airflow.venues.pospal_venue")
pospal_venue.Variable = FakeVariable
fsb_shenyun_watcher = importlib.import_module("wechat_airflow.venues.fsb_shenyun_watcher")
fft_qianhai_watcher = importlib.import_module("wechat_airflow.venues.fft_qianhai_watcher")
swjj_watcher = importlib.import_module("wechat_airflow.venues.swjj_watcher")


class PosPalVenueTest(unittest.TestCase):
    def setUp(self) -> None:
        FakeVariable.values = {}

    def test_standard_tennis_courts_exclude_small_pickleball_and_practice(self) -> None:
        self.assertTrue(pospal_venue.is_standard_tennis_court("1号场"))
        self.assertTrue(pospal_venue.is_standard_tennis_court("9号风雨场"))
        self.assertTrue(pospal_venue.is_standard_tennis_court("3号场【常用】"))
        self.assertTrue(pospal_venue.is_standard_tennis_court("2号红土风雨场"))
        self.assertTrue(pospal_venue.is_standard_tennis_court("标准场"))
        self.assertFalse(pospal_venue.is_standard_tennis_court("网球小场"))
        self.assertFalse(pospal_venue.is_standard_tennis_court("1号匹克球场"))
        self.assertFalse(pospal_venue.is_standard_tennis_court("练习场【常用】"))
        self.assertFalse(pospal_venue.is_standard_tennis_court("E栋3号场（非标场）"))
        self.assertFalse(pospal_venue.is_standard_tennis_court("4号非标准场"))
        self.assertFalse(pospal_venue.is_standard_tennis_court("室内发球机"))
        self.assertFalse(pospal_venue.is_standard_tennis_court("1号场室内发球机"))

    def test_parse_availability_keeps_only_standard_bookable_courts(self) -> None:
        result = pospal_venue.parse_availability(
            {
                "successed": True,
                "status": "success",
                "result": {
                    "slots": [
                        {
                            "classRoomName": "1号场",
                            "beginDatetime": "2026-08-29 18:00:00",
                            "endDatetime": "2026-08-29 18:59:00",
                            "apptInfo": {"canApptOrNot": True},
                        },
                        {
                            "classRoomName": "9号风雨场",
                            "beginDatetime": "2026-08-29 18:00:00",
                            "endDatetime": "2026-08-29 18:59:00",
                            "apptInfo": {"canApptOrNot": True},
                        },
                        {
                            "classRoomName": "网球小场",
                            "beginDatetime": "2026-08-29 18:00:00",
                            "endDatetime": "2026-08-29 18:59:00",
                            "apptInfo": {"canApptOrNot": True},
                        },
                        {
                            "classRoomName": "1号匹克球场",
                            "beginDatetime": "2026-08-29 18:00:00",
                            "endDatetime": "2026-08-29 18:59:00",
                            "apptInfo": {"canApptOrNot": True},
                        },
                        {
                            "classRoomName": "练习场",
                            "beginDatetime": "2026-08-29 18:00:00",
                            "endDatetime": "2026-08-29 18:59:00",
                            "apptInfo": {"canApptOrNot": True},
                        },
                        {
                            "classRoomName": "4号非标准场",
                            "beginDatetime": "2026-08-29 18:00:00",
                            "endDatetime": "2026-08-29 18:59:00",
                            "apptInfo": {"canApptOrNot": True},
                        },
                        {
                            "classRoomName": "室内发球机",
                            "beginDatetime": "2026-08-29 18:00:00",
                            "endDatetime": "2026-08-29 18:59:00",
                            "apptInfo": {"canApptOrNot": True},
                        },
                    ]
                },
            }
        )

        self.assertEqual(
            result,
            {
                "1号场": [["18:00", "19:00"]],
                "9号风雨场": [["18:00", "19:00"]],
            },
        )

    def test_fft_qianhai_configuration_matches_verified_public_ids(self) -> None:
        venue = pospal_venue.FFT_QIANHAI

        self.assertEqual(venue.venue_id, "fft_qianhai")
        self.assertEqual(venue.venue_name, "FFTENNIS前海国际网球中心")
        self.assertEqual(venue.store_id, "5934657")
        self.assertEqual(venue.project_uid, "1756717886546691955")
        self.assertTrue(venue.try_direct_first)
        self.assertTrue(venue.verify_tls)
        self.assertTrue(venue.include_user_id)
        self.assertEqual(venue.notification_baseline_key, "FFT_QIANHAI_NOTIFICATION_BASELINE")
        self.assertIn("非标", venue.excluded_court_tokens)
        self.assertIn("发球机", venue.excluded_court_tokens)
        self.assertEqual(venue.allowed_court_numbers, frozenset(range(1, 7)))

    def test_fft_qianhai_direct_query_uses_public_contract_and_filters_rooms(self) -> None:
        original_post = pospal_venue.requests.post
        original_sleep = pospal_venue.time.sleep
        captured: dict[str, object] = {}

        class FakeResponse:
            status_code = 200

            @staticmethod
            def json() -> dict[str, object]:
                return {
                    "successed": True,
                    "status": "success",
                    "result": {
                        "validClassRooms": [{"name": "1号（双打场）"}],
                        "slots": [
                            {
                                "classRoomName": "1号（双打场）",
                                "beginDatetime": "2026-08-30 18:00:00",
                                "endDatetime": "2026-08-30 18:59:00",
                                "apptInfo": {"canApptOrNot": True},
                            },
                            {
                                "classRoomName": "7号（非标单打场）",
                                "beginDatetime": "2026-08-30 18:00:00",
                                "endDatetime": "2026-08-30 18:59:00",
                                "apptInfo": {"canApptOrNot": True},
                            },
                            {
                                "classRoomName": "9号（发球机场）",
                                "beginDatetime": "2026-08-30 18:00:00",
                                "endDatetime": "2026-08-30 18:59:00",
                                "apptInfo": {"canApptOrNot": True},
                            },
                        ],
                    },
                }

        def fake_post(url: str, **kwargs: object) -> FakeResponse:
            captured["url"] = url
            captured.update(kwargs)
            return FakeResponse()

        pospal_venue.requests.post = fake_post
        pospal_venue.time.sleep = lambda *_args, **_kwargs: None
        try:
            result = pospal_venue.get_tennis_court_availability(
                pospal_venue.FFT_QIANHAI, "2026-08-30", ["https://proxy.invalid"]
            )
        finally:
            pospal_venue.requests.post = original_post
            pospal_venue.time.sleep = original_sleep

        self.assertEqual(result, {"1号（双打场）": [["18:00", "19:00"]]})
        self.assertEqual(captured["url"], pospal_venue.POSPAL_API_URL)
        self.assertNotIn("proxies", captured)
        self.assertIs(captured["verify"], True)
        self.assertEqual(
            captured["json"],
            {
                "dateTime": "2026-08-30",
                "projectUid": "1756717886546691955",
                "userId": 5934657,
            },
        )
        headers = captured["headers"]
        self.assertIsInstance(headers, dict)
        assert isinstance(headers, dict)
        self.assertEqual(headers["STOREID"], "5934657")
        self.assertEqual(headers["PSPLVISITORAUTO"], "API")
        self.assertEqual(headers["APPTYPE"], "1")
        self.assertEqual(headers["VERSIONINFO"], "NC|2026.07.25")

    def test_swjj_configuration_matches_verified_public_ids(self) -> None:
        venue = pospal_venue.SWJJ

        self.assertEqual(venue.venue_id, "swjj")
        self.assertEqual(venue.venue_name, "深湾竞界")
        self.assertEqual(venue.store_id, "6149033")
        self.assertEqual(venue.project_uid, "1793192927642251816")
        self.assertEqual(venue.cache_key, "深湾竞界网球场")
        self.assertEqual(venue.dag_id, "深湾竞界网球场巡检")
        self.assertEqual(venue.proxy_cache_key, "SWJJ_PROXY_CACHE")
        self.assertTrue(venue.try_direct_first)
        self.assertTrue(venue.verify_tls)
        self.assertTrue(venue.include_user_id)
        self.assertEqual(venue.notification_baseline_key, "SWJJ_NOTIFICATION_BASELINE")
        self.assertEqual(venue.lookahead_days, 7)
        self.assertTrue(venue.require_rooms_when_in_window)
        self.assertGreaterEqual(venue.max_cached_messages, 280)
        # The store names courts with a trailing number, so the shared
        # prefix-number allowlist cannot express its court set.
        self.assertIsNone(venue.allowed_court_numbers)
        self.assertIn("单打", venue.excluded_court_tokens)
        for token in ("小场", "匹克", "练习", "非标", "发球机"):
            self.assertIn(token, venue.excluded_court_tokens)

    def test_swjj_trims_court_names_and_drops_the_singles_court(self) -> None:
        payload = {
            "successed": True,
            "status": "success",
            "result": {
                "slots": [
                    _slot("网球标准场1号", "18:00"),
                    _slot("网球标准场2号\t", "18:00"),
                    _slot("VIP网球风雨场5号\t", "18:00"),
                    _slot("网球单打场8号", "18:00"),
                ]
            },
        }

        self.assertEqual(
            pospal_venue.parse_availability(
                payload,
                pospal_venue.SWJJ.excluded_court_tokens,
                pospal_venue.SWJJ.allowed_court_numbers,
            ),
            {
                "网球标准场1号": [["18:00", "19:00"]],
                "网球标准场2号": [["18:00", "19:00"]],
                "VIP网球风雨场5号": [["18:00", "19:00"]],
            },
        )

    def test_swjj_empty_inventory_is_not_a_healthy_empty_result(self) -> None:
        original_post = pospal_venue.requests.post

        class EmptyResponse:
            status_code = 200

            @staticmethod
            def json() -> dict[str, object]:
                return {
                    "successed": True,
                    "status": "success",
                    "result": {"slots": [], "validClassRooms": []},
                }

        pospal_venue.requests.post = lambda *args, **kwargs: EmptyResponse()
        try:
            with self.assertRaises(pospal_venue.PosPalEmptyInventoryError):
                pospal_venue.get_tennis_court_availability(
                    pospal_venue.SWJJ, "2026-11-07", ["https://proxy.invalid"]
                )
        finally:
            pospal_venue.requests.post = original_post

    def test_swjj_short_publishing_horizon_stays_healthy(self) -> None:
        original_load_proxy = pospal_venue.load_proxy_list
        original_get_availability = pospal_venue.get_tennis_court_availability
        original_publish = pospal_venue.publish_venue_observation
        original_datetime = pospal_venue.datetime
        original_sleep = pospal_venue.time.sleep

        class FixedDatetime(original_datetime.datetime):
            @classmethod
            def now(cls, tz: object = None) -> FixedDatetime:
                return cls(2026, 11, 7, 13, 0, 0)

        class FixedDatetimeModule:
            datetime = FixedDatetime
            time = original_datetime.time
            timedelta = original_datetime.timedelta

        def fake_get_availability(
            venue: object, date: str, proxy_list: list[str] | None = None, **_kwargs: object
        ) -> dict[str, list[list[str]]]:
            # The store publishes three days; later days return no rooms.
            if date <= "2026-11-09":
                return {"网球标准场1号": [["16:00", "18:00"]]}
            raise pospal_venue.PosPalEmptyInventoryError(f"empty {date}")

        captured: dict[str, object] = {}

        def fake_publish(*args: object, **kwargs: object) -> dict[str, bool]:
            captured["healthy"] = kwargs.get("healthy")
            captured["error"] = kwargs.get("error")
            return {"success": True}

        pospal_venue.load_proxy_list = lambda: []
        pospal_venue.get_tennis_court_availability = fake_get_availability
        pospal_venue.publish_venue_observation = fake_publish
        pospal_venue.datetime = FixedDatetimeModule
        pospal_venue.time.sleep = lambda *_args, **_kwargs: None
        try:
            swjj_watcher.run_check_tennis_courts()
        finally:
            pospal_venue.load_proxy_list = original_load_proxy
            pospal_venue.get_tennis_court_availability = original_get_availability
            pospal_venue.publish_venue_observation = original_publish
            pospal_venue.datetime = original_datetime
            pospal_venue.time.sleep = original_sleep

        self.assertTrue(captured["healthy"])
        self.assertIsNone(captured["error"])

    def test_swjj_entire_empty_window_is_reported_unhealthy(self) -> None:
        original_load_proxy = pospal_venue.load_proxy_list
        original_get_availability = pospal_venue.get_tennis_court_availability
        original_publish = pospal_venue.publish_venue_observation
        original_datetime = pospal_venue.datetime
        original_sleep = pospal_venue.time.sleep

        class FixedDatetime(original_datetime.datetime):
            @classmethod
            def now(cls, tz: object = None) -> FixedDatetime:
                return cls(2026, 11, 7, 13, 0, 0)

        class FixedDatetimeModule:
            datetime = FixedDatetime
            time = original_datetime.time
            timedelta = original_datetime.timedelta

        def fake_get_availability(venue: object, date: str, proxy_list: list[str] | None = None, **_kwargs: object) -> object:
            raise pospal_venue.PosPalEmptyInventoryError(f"empty {date}")

        captured: dict[str, object] = {}

        def fake_publish(*args: object, **kwargs: object) -> dict[str, bool]:
            captured["healthy"] = kwargs.get("healthy")
            captured["error"] = kwargs.get("error")
            return {"success": True}

        pospal_venue.load_proxy_list = lambda: []
        pospal_venue.get_tennis_court_availability = fake_get_availability
        pospal_venue.publish_venue_observation = fake_publish
        pospal_venue.datetime = FixedDatetimeModule
        pospal_venue.time.sleep = lambda *_args, **_kwargs: None
        try:
            swjj_watcher.run_check_tennis_courts()
        finally:
            pospal_venue.load_proxy_list = original_load_proxy
            pospal_venue.get_tennis_court_availability = original_get_availability
            pospal_venue.publish_venue_observation = original_publish
            pospal_venue.datetime = original_datetime
            pospal_venue.time.sleep = original_sleep

        self.assertFalse(captured["healthy"])
        error = captured["error"]
        assert isinstance(error, str)
        self.assertIn("未来 7 天均返回空 validClassRooms", error)

    def test_legacy_venues_still_treat_empty_inventory_as_healthy(self) -> None:
        original_post = pospal_venue.requests.post

        class EmptyResponse:
            status_code = 200

            @staticmethod
            def json() -> dict[str, object]:
                return {
                    "successed": True,
                    "status": "success",
                    "result": {"slots": [], "validClassRooms": []},
                }

        original_sleep = pospal_venue.time.sleep
        pospal_venue.requests.post = lambda *args, **kwargs: EmptyResponse()
        pospal_venue.time.sleep = lambda *_args, **_kwargs: None
        try:
            self.assertEqual(
                pospal_venue.get_tennis_court_availability(
                    pospal_venue.FSB_SHENYUN, "2026-11-07", ["https://proxy.invalid"]
                ),
                {},
            )
        finally:
            pospal_venue.requests.post = original_post
            pospal_venue.time.sleep = original_sleep

    def test_swjj_direct_query_uses_the_store_contract(self) -> None:
        original_post = pospal_venue.requests.post
        original_sleep = pospal_venue.time.sleep
        captured: dict[str, object] = {}

        class FakeResponse:
            status_code = 200

            @staticmethod
            def json() -> dict[str, object]:
                return {
                    "successed": True,
                    "status": "success",
                    "result": {
                        "validClassRooms": [{"name": "网球标准场1号"}],
                        "slots": [_slot("网球标准场1号", "18:00")],
                    },
                }

        def fake_post(url: str, **kwargs: object) -> FakeResponse:
            captured["url"] = url
            captured.update(kwargs)
            return FakeResponse()

        pospal_venue.requests.post = fake_post
        pospal_venue.time.sleep = lambda *_args, **_kwargs: None
        try:
            result = pospal_venue.get_tennis_court_availability(
                pospal_venue.SWJJ, "2026-11-07", ["https://proxy.invalid"]
            )
        finally:
            pospal_venue.requests.post = original_post
            pospal_venue.time.sleep = original_sleep

        self.assertEqual(result, {"网球标准场1号": [["18:00", "19:00"]]})
        self.assertEqual(captured["url"], pospal_venue.POSPAL_API_URL)
        self.assertNotIn("proxies", captured)
        self.assertIs(captured["verify"], True)
        self.assertEqual(
            captured["json"],
            {
                "dateTime": "2026-11-07",
                "projectUid": "1793192927642251816",
                "userId": 6149033,
            },
        )
        headers = captured["headers"]
        self.assertIsInstance(headers, dict)
        assert isinstance(headers, dict)
        self.assertEqual(headers["STOREID"], "6149033")
        self.assertEqual(headers["PSPLVISITORAUTO"], "API")
        self.assertEqual(headers["APPTYPE"], "1")
        self.assertEqual(headers["VERSIONINFO"], "NC|2026.10.28")

    def test_try_direct_first_false_still_skips_direct_and_noop_cache_skips_set(self) -> None:
        original_post = pospal_venue.requests.post
        set_calls: list[str] = []
        original_set = FakeVariable.set

        @classmethod  # type: ignore[misc]
        def spy_set(cls: type[FakeVariable], key: str, value: object, **kwargs: object) -> None:
            set_calls.append(key)
            cls.values[key] = value

        def fail_if_called(*args: object, **kwargs: object) -> None:
            raise AssertionError(
                "PosPal API should not be called directly when try_direct_first=False"
            )

        FakeVariable.set = spy_set  # type: ignore[method-assign]
        pospal_venue.requests.post = fail_if_called
        proxy_only = pospal_venue.PosPalVenue(
            venue_id="test",
            venue_name="Test",
            store_id="1",
            project_uid="1",
            cache_key="k",
            dag_id="d",
            try_direct_first=False,
        )
        try:
            pospal_venue.update_proxy_cache(pospal_venue.FSB_PROXY_CACHE_KEY, "1.2.3.4:8080", False)
            self.assertEqual(set_calls, [])
            with self.assertRaisesRegex(Exception, "all proxies failed"):
                pospal_venue.get_tennis_court_availability(proxy_only, "2026-08-29", [])
        finally:
            FakeVariable.set = original_set  # type: ignore[method-assign]
            pospal_venue.requests.post = original_post

    def test_chain_venues_enable_direct_first_and_bound_proxy_fallback(self) -> None:
        self.assertTrue(pospal_venue.FSB_SHENYUN.try_direct_first)
        original_post = pospal_venue.requests.post
        calls: list[dict[str, object]] = []

        def fail_post(*args: object, **kwargs: object) -> None:
            calls.append(dict(kwargs))
            raise RuntimeError("boom")

        pospal_venue.requests.post = fail_post  # type: ignore[assignment]
        proxies = [f"8.8.8.{i}:8080" for i in range(1, 25)]
        try:
            with self.assertRaisesRegex(Exception, "all proxies failed"):
                pospal_venue.get_tennis_court_availability(
                    pospal_venue.FSB_SHENYUN, "2026-08-29", proxies
                )
            self.assertEqual(len(calls), 1 + pospal_venue.MAX_PROXY_ATTEMPTS)
            self.assertNotIn("proxies", calls[0])
        finally:
            pospal_venue.requests.post = original_post

    def test_swjj_proxy_attempts_fit_freshness_budget(self) -> None:
        # 7-day lookahead at 8s timeouts must stay under the 10-minute freshness SLO
        # even when every direct + proxy attempt hits the full request timeout.
        self.assertEqual(pospal_venue.proxy_attempt_limit(3), pospal_venue.MAX_PROXY_ATTEMPTS)
        swjj_limit = pospal_venue.proxy_attempt_limit(pospal_venue.SWJJ.lookahead_days)
        self.assertLessEqual(swjj_limit, pospal_venue.MAX_PROXY_ATTEMPTS)
        worst_case_seconds = pospal_venue.SWJJ.lookahead_days * (
            pospal_venue.PROXY_REQUEST_TIMEOUT_SECONDS
            + swjj_limit * pospal_venue.PROXY_REQUEST_TIMEOUT_SECONDS
        )
        self.assertLessEqual(worst_case_seconds, pospal_venue.FRESHNESS_BUDGET_SECONDS)

        original_post = pospal_venue.requests.post
        calls: list[dict[str, object]] = []

        def fail_post(*args: object, **kwargs: object) -> None:
            calls.append(dict(kwargs))
            raise RuntimeError("boom")

        pospal_venue.requests.post = fail_post  # type: ignore[assignment]
        proxies = [f"8.8.8.{i}:8080" for i in range(1, 25)]
        try:
            with self.assertRaisesRegex(Exception, "all proxies failed"):
                pospal_venue.get_tennis_court_availability(pospal_venue.SWJJ, "2026-11-07", proxies)
            self.assertEqual(len(calls), 1 + swjj_limit)
        finally:
            pospal_venue.requests.post = original_post

    def test_run_check_loads_proxy_list_once_across_fallback_days(self) -> None:
        original_load_proxy = pospal_venue.load_proxy_list
        original_get_availability = pospal_venue.get_tennis_court_availability
        original_publish = pospal_venue.publish_venue_observation
        original_datetime = pospal_venue.datetime
        original_sleep = pospal_venue.time.sleep
        load_calls = 0

        class FixedDatetime(original_datetime.datetime):
            @classmethod
            def now(cls, tz: object = None) -> FixedDatetime:
                return cls(2026, 11, 7, 13, 0, 0)

        class FixedDatetimeModule:
            datetime = FixedDatetime
            time = original_datetime.time
            timedelta = original_datetime.timedelta

        def counting_loader() -> list[str]:
            nonlocal load_calls
            load_calls += 1
            return [f"9.9.9.{load_calls}:8080"]

        def fake_get(
            venue: object,
            date: str,
            proxy_list: list[str] | None = None,
            *,
            proxy_loader: object = None,
        ) -> dict[str, list[list[str]]]:
            if proxy_list is None and callable(proxy_loader):
                proxy_loader()
            raise Exception("all proxies failed")

        pospal_venue.load_proxy_list = counting_loader
        pospal_venue.get_tennis_court_availability = fake_get  # type: ignore[assignment]
        pospal_venue.publish_venue_observation = lambda *a, **k: {"success": True}
        pospal_venue.datetime = FixedDatetimeModule
        pospal_venue.time.sleep = lambda *_args, **_kwargs: None
        try:
            swjj_watcher.run_check_tennis_courts()
        finally:
            pospal_venue.load_proxy_list = original_load_proxy
            pospal_venue.get_tennis_court_availability = original_get_availability
            pospal_venue.publish_venue_observation = original_publish
            pospal_venue.datetime = original_datetime
            pospal_venue.time.sleep = original_sleep

        self.assertEqual(load_calls, 1)

    def test_notification_filter_drops_small_pickleball_and_practice_courts(self) -> None:
        filtered = pospal_venue.filter_court_data_for_notification(
            pospal_venue.FSB_SHEKOU,
            "2026-08-29",
            {
                "1号场": [["16:00", "18:00"]],
                "网球小场": [["16:00", "18:00"]],
                "1号匹克球场": [["16:00", "18:00"]],
                "练习场": [["16:00", "18:00"]],
                "4号非标准场": [["16:00", "18:00"]],
                "室内发球机": [["16:00", "18:00"]],
            },
        )

        self.assertEqual(
            [item["court_name"] for item in filtered],
            ["泛思博特蛇口1号场"],
        )

    def test_chain_venues_use_shared_project_and_distinct_stores(self) -> None:
        self.assertEqual(
            {venue.venue_id: venue.store_id for venue in pospal_venue.CHAIN_VENUES.values()},
            {
                "fsb_shenyun": "6019572",
                "fsb_shekou": "6019561",
                "fsb_xinan": "6019579",
                "fsb_zhengzhong": "6019533",
                "fsb_atuoshan": "6019581",
                "fsb_zonglvquan": "6003756",
                "fsb_guanhu": "6019554",
                "fsb_bantian": "6019542",
                "fsb_shahe": "6003754",
                "fsb_baoshui": "6019577",
                "fsb_nanyou": "6019557",
                "fsb_xinqiao": "6019571",
                "fsb_yifangcheng": "6019568",
                "fsb_qilin": "6019569",
                "fsb_maozhouhe": "6019555",
            },
        )
        self.assertTrue(
            all(
                venue.project_uid == pospal_venue.FSB_CHAIN_PROJECT_UID
                for venue in pospal_venue.CHAIN_VENUES.values()
            )
        )

    def test_fft_first_successful_observation_warm_starts_without_wechat(self) -> None:
        expected_msg = "【FFTENNIS前海国际网球中心1号（双打场）】星期日(08-30)空场: 16:00-18:00"
        original_load_proxy = pospal_venue.load_proxy_list
        original_get_availability = pospal_venue.get_tennis_court_availability
        original_publish = pospal_venue.publish_venue_observation
        original_enqueue = pospal_venue.enqueue_wechat_message
        original_datetime = pospal_venue.datetime
        original_sleep = pospal_venue.time.sleep

        class FixedDatetime(original_datetime.datetime):
            @classmethod
            def now(cls, tz: object = None) -> FixedDatetime:
                return cls(2026, 8, 30, 13, 0, 0)

        class FixedDatetimeModule:
            datetime = FixedDatetime
            time = original_datetime.time
            timedelta = original_datetime.timedelta

        def fake_get_availability(
            venue: object, date: str, proxy_list: list[str] | None = None, **_kwargs: object
        ) -> dict[str, list[list[str]]]:
            self.assertEqual(venue, pospal_venue.FFT_QIANHAI)
            if date == "2026-08-30":
                return {"1号（双打场）": [["16:00", "18:00"]]}
            return {}

        events: list[str] = []

        def fake_publish(*_args: object, **_kwargs: object) -> dict[str, bool]:
            events.append("webapp")
            return {"success": True}

        def unexpected_wechat(_venue: object, _msg: str) -> object:
            events.append("wechat")
            raise AssertionError("warm-start must not send WeChat")

        pospal_venue.load_proxy_list = lambda: []
        pospal_venue.get_tennis_court_availability = fake_get_availability
        pospal_venue.publish_venue_observation = fake_publish
        pospal_venue.enqueue_wechat_message = unexpected_wechat
        pospal_venue.datetime = FixedDatetimeModule
        pospal_venue.time.sleep = lambda *_args, **_kwargs: None
        try:
            fft_qianhai_watcher.run_check_tennis_courts()
        finally:
            pospal_venue.load_proxy_list = original_load_proxy
            pospal_venue.get_tennis_court_availability = original_get_availability
            pospal_venue.publish_venue_observation = original_publish
            pospal_venue.enqueue_wechat_message = original_enqueue
            pospal_venue.datetime = original_datetime
            pospal_venue.time.sleep = original_sleep

        self.assertEqual(events, ["webapp"])
        self.assertIn(expected_msg, FakeVariable.values[pospal_venue.FFT_QIANHAI.cache_key])
        marker = FakeVariable.values[pospal_venue.FFT_NOTIFICATION_BASELINE_KEY]
        self.assertIsInstance(marker, dict)
        assert isinstance(marker, dict)
        self.assertTrue(marker["initialized"])

    def test_swjj_warm_start_covers_seven_days_without_wechat(self) -> None:
        original_load_proxy = pospal_venue.load_proxy_list
        original_get_availability = pospal_venue.get_tennis_court_availability
        original_publish = pospal_venue.publish_venue_observation
        original_enqueue = pospal_venue.enqueue_wechat_message
        original_datetime = pospal_venue.datetime
        original_sleep = pospal_venue.time.sleep

        class FixedDatetime(original_datetime.datetime):
            @classmethod
            def now(cls, tz: object = None) -> FixedDatetime:
                return cls(2026, 11, 7, 13, 0, 0)

        class FixedDatetimeModule:
            datetime = FixedDatetime
            time = original_datetime.time
            timedelta = original_datetime.timedelta

        requested_dates: list[str] = []

        def fake_get_availability(
            venue: object, date: str, proxy_list: list[str] | None = None, **_kwargs: object
        ) -> dict[str, list[list[str]]]:
            self.assertEqual(venue, pospal_venue.SWJJ)
            requested_dates.append(date)
            if date == "2026-11-07":
                return {"网球标准场1号": [["16:00", "18:00"]]}
            return {}

        events: list[str] = []

        def fake_publish(*_args: object, **_kwargs: object) -> dict[str, bool]:
            events.append("webapp")
            return {"success": True}

        def unexpected_wechat(_venue: object, _msg: str) -> object:
            events.append("wechat")
            raise AssertionError("warm-start must not send WeChat")

        pospal_venue.load_proxy_list = lambda: []
        pospal_venue.get_tennis_court_availability = fake_get_availability
        pospal_venue.publish_venue_observation = fake_publish
        pospal_venue.enqueue_wechat_message = unexpected_wechat
        pospal_venue.datetime = FixedDatetimeModule
        pospal_venue.time.sleep = lambda *_args, **_kwargs: None
        try:
            swjj_watcher.run_check_tennis_courts()
        finally:
            pospal_venue.load_proxy_list = original_load_proxy
            pospal_venue.get_tennis_court_availability = original_get_availability
            pospal_venue.publish_venue_observation = original_publish
            pospal_venue.enqueue_wechat_message = original_enqueue
            pospal_venue.datetime = original_datetime
            pospal_venue.time.sleep = original_sleep

        self.assertEqual(
            requested_dates,
            [f"2026-11-{day:02d}" for day in range(7, 14)],
        )
        self.assertEqual(events, ["webapp"])
        expected_msg = "【深湾竞界网球标准场1号】星期六(11-07)空场: 16:00-18:00"
        self.assertIn(expected_msg, FakeVariable.values[pospal_venue.SWJJ.cache_key])
        marker = FakeVariable.values[pospal_venue.SWJJ_NOTIFICATION_BASELINE_KEY]
        self.assertIsInstance(marker, dict)
        assert isinstance(marker, dict)
        self.assertTrue(marker["initialized"])

    def test_check_publishes_webapp_before_wechat_and_filters_courts(self) -> None:
        expected_msg = "【泛思博特深云1号场】星期六(08-29)空场: 16:00-18:00"
        original_load_proxy = pospal_venue.load_proxy_list
        original_get_availability = pospal_venue.get_tennis_court_availability
        original_publish = pospal_venue.publish_venue_observation
        original_enqueue = pospal_venue.enqueue_wechat_message
        original_datetime = pospal_venue.datetime
        original_sleep = pospal_venue.time.sleep

        class FixedDatetime(original_datetime.datetime):
            @classmethod
            def now(cls, tz: object = None) -> FixedDatetime:
                return cls(2026, 8, 29, 13, 0, 0)

        class FixedDatetimeModule:
            datetime = FixedDatetime
            time = original_datetime.time
            timedelta = original_datetime.timedelta

        def fake_get_availability(
            venue: object, date: str, proxy_list: list[str] | None = None, **_kwargs: object
        ) -> dict[str, list[list[str]]]:
            self.assertEqual(venue, pospal_venue.FSB_SHENYUN)
            if date == "2026-08-29":
                return {"1号场": [["16:00", "18:00"]]}
            return {}

        events: list[str] = []
        observations: list[tuple[tuple[object, ...], dict[str, object]]] = []

        def fake_publish(*args: object, **kwargs: object) -> dict[str, bool]:
            events.append("webapp")
            observations.append((args, kwargs))
            return {"success": True}

        def fallback_wechat(venue: object, msg: str) -> list[dict[str, object]]:
            events.append("wechat")
            self.assertEqual(venue, pospal_venue.FSB_SHENYUN)
            self.assertNotIn("小场", msg)
            return [{"success": False, "error": "device_busy"}]

        pospal_venue.load_proxy_list = lambda: []
        pospal_venue.get_tennis_court_availability = fake_get_availability
        pospal_venue.publish_venue_observation = fake_publish
        pospal_venue.enqueue_wechat_message = fallback_wechat
        pospal_venue.datetime = FixedDatetimeModule
        pospal_venue.time.sleep = lambda *_args, **_kwargs: None
        try:
            fsb_shenyun_watcher.run_check_tennis_courts()
            self.assertIn(
                expected_msg, FakeVariable.values.get(pospal_venue.FSB_SHENYUN.cache_key, [])
            )
            self.assertEqual(events, ["webapp", "wechat"])
            self.assertEqual(observations[0][0][0:2], ("fsb_shenyun", "泛思博特深云"))
            published_slots = observations[0][0][2]
            self.assertTrue(isinstance(published_slots, list))
            self.assertTrue(all("小场" not in str(slot) for slot in published_slots))
        finally:
            pospal_venue.load_proxy_list = original_load_proxy
            pospal_venue.get_tennis_court_availability = original_get_availability
            pospal_venue.publish_venue_observation = original_publish
            pospal_venue.enqueue_wechat_message = original_enqueue
            pospal_venue.datetime = original_datetime
            pospal_venue.time.sleep = original_sleep


if __name__ == "__main__":
    unittest.main()
