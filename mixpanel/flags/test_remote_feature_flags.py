from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from unittest.mock import Mock

import httpx
import pytest
import respx

from mixpanel.credentials import ServiceAccountCredentials
from mixpanel.identity import MixpanelIdentity

from .remote_feature_flags import RemoteFeatureFlagsProvider
from .types import (
    RemoteFlagsConfig,
    RemoteFlagsResponse,
    SelectedVariant,
    VariantSource,
)

ENDPOINT = "https://api.mixpanel.com/flags"


def create_success_response(
    assigned_variants_per_flag: dict[str, SelectedVariant],
) -> httpx.Response:
    serialized_response = asdict(
        RemoteFlagsResponse(code=200, flags=assigned_variants_per_flag)
    )
    return httpx.Response(status_code=200, json=serialized_response)


EXPERIMENT_PROPERTY_KEYS = ("$experiment_id", "$is_experiment_active", "$is_qa_tester")
EXPERIMENT_PROPERTY_CASES = [
    (
        SelectedVariant(
            variant_key="treatment",
            variant_value="treatment",
            experiment_id="exp-123",
            is_experiment_active=True,
            is_qa_tester=False,
        ),
        {
            "$experiment_id": "exp-123",
            "$is_experiment_active": True,
            "$is_qa_tester": False,
        },
    ),
    (
        SelectedVariant(variant_key="treatment", variant_value="treatment"),
        {},
    ),
]


class TestRemoteFeatureFlagsProviderAsync:
    @pytest.fixture(autouse=True)
    async def setup_method(self):
        config = RemoteFlagsConfig()
        self.mock_tracker = Mock()
        self._flags = RemoteFeatureFlagsProvider(
            "test-token", config, "1.0.0", self.mock_tracker
        )
        yield
        await self._flags.__aexit__(None, None, None)

    @respx.mock
    @pytest.mark.asyncio
    async def test_get_variant_value_is_fallback_if_call_fails(self):
        respx.get(ENDPOINT).mock(side_effect=httpx.RequestError("Network error"))

        result = await self._flags.aget_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        assert result == "control"

    @respx.mock
    async def test_get_variant_value_is_fallback_if_bad_response_format(self):
        respx.get(ENDPOINT).mock(return_value=httpx.Response(200, text="invalid json"))

        result = await self._flags.aget_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        assert result == "control"

    @respx.mock
    async def test_get_variant_value_is_fallback_if_success_but_no_flag_found(self):
        respx.get(ENDPOINT).mock(return_value=create_success_response({}))

        result = await self._flags.aget_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        assert result == "control"

    @respx.mock
    async def test_get_variant_value_returns_expected_variant_from_api(self):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="treatment", variant_value="treatment"
                    )
                }
            )
        )

        result = await self._flags.aget_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        assert result == "treatment"

    @respx.mock
    async def test_get_variant_value_tracks_exposure_event_if_variant_selected(self):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="treatment", variant_value="treatment"
                    )
                }
            )
        )

        await self._flags.aget_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )

        pending = [
            task
            for task in asyncio.all_tasks()
            if not task.done() and task != asyncio.current_task()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        self.mock_tracker.assert_called_once()

    @respx.mock
    @pytest.mark.parametrize(
        ("variant", "expected"),
        EXPERIMENT_PROPERTY_CASES,
    )
    async def test_aget_variant_exposure_carries_experiment_properties(
        self, variant, expected
    ):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response({"test_flag": variant})
        )

        await self._flags.aget_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )

        pending = [
            task
            for task in asyncio.all_tasks()
            if not task.done() and task != asyncio.current_task()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        properties = self.mock_tracker.call_args.args[2]
        assert {
            key: properties[key]
            for key in EXPERIMENT_PROPERTY_KEYS
            if key in properties
        } == expected

    @respx.mock
    @pytest.mark.parametrize(
        ("extra_context", "expect_marker"),
        [({"$openfeature_provider": True}, True), ({}, False)],
    )
    async def test_aget_variant_exposure_openfeature_provider_marker(
        self, extra_context, expect_marker
    ):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="treatment", variant_value="treatment"
                    )
                }
            )
        )

        await self._flags.aget_variant(
            "test_flag",
            SelectedVariant(variant_value="control"),
            {"distinct_id": "user123", **extra_context},
        )

        pending = [
            task
            for task in asyncio.all_tasks()
            if not task.done() and task != asyncio.current_task()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        self.mock_tracker.assert_called_once()
        properties = self.mock_tracker.call_args[0][2]
        if expect_marker:
            assert properties["$openfeature_provider"] is True
        else:
            assert "$openfeature_provider" not in properties

    @respx.mock
    async def test_get_variant_value_does_not_track_exposure_event_if_fallback(self):
        respx.get(ENDPOINT).mock(side_effect=httpx.RequestError("Network error"))
        await self._flags.aget_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        self.mock_tracker.assert_not_called()

    @respx.mock
    async def test_ais_enabled_returns_true_for_true_variant_value(self):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="enabled", variant_value=True
                    )
                }
            )
        )

        result = await self._flags.ais_enabled("test_flag", {"distinct_id": "user123"})
        assert result is True

    @respx.mock
    async def test_ais_enabled_returns_false_for_false_variant_value(self):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="disabled", variant_value=False
                    )
                }
            )
        )

        result = await self._flags.ais_enabled("test_flag", {"distinct_id": "user123"})
        assert result is False

    @respx.mock
    async def test_aget_all_variants_returns_all_variants_from_api(self):
        variants = {
            "flag1": SelectedVariant(variant_key="treatment1", variant_value="value1"),
            "flag2": SelectedVariant(variant_key="treatment2", variant_value="value2"),
        }
        respx.get(ENDPOINT).mock(return_value=create_success_response(variants))

        result = await self._flags.aget_all_variants({"distinct_id": "user123"})

        assert set(result.keys()) == {"flag1", "flag2"}
        assert result["flag1"].variant_value == "value1"
        assert result["flag2"].variant_value == "value2"
        # Every returned variant must be tagged with variant_source=REMOTE.
        assert all(v.variant_source == VariantSource.REMOTE for v in result.values())

    @respx.mock
    async def test_aget_all_variants_returns_none_on_network_error(self):
        respx.get(ENDPOINT).mock(side_effect=httpx.RequestError("Network error"))

        result = await self._flags.aget_all_variants({"distinct_id": "user123"})

        assert result is None

    @respx.mock
    async def test_aget_all_variants_does_not_track_exposure_events(self):
        variants = {
            "flag1": SelectedVariant(variant_key="treatment1", variant_value="value1"),
            "flag2": SelectedVariant(variant_key="treatment2", variant_value="value2"),
        }
        respx.get(ENDPOINT).mock(return_value=create_success_response(variants))

        await self._flags.aget_all_variants({"distinct_id": "user123"})

        self.mock_tracker.assert_not_called()

    @respx.mock
    async def test_aget_all_variants_handles_empty_response(self):
        respx.get(ENDPOINT).mock(return_value=create_success_response({}))

        result = await self._flags.aget_all_variants({"distinct_id": "user123"})

        assert result == {}

    @respx.mock
    async def test_atrack_exposure_event_successfully_tracks(self):
        variant = SelectedVariant(variant_key="treatment", variant_value="treatment")

        await self._flags.atrack_exposure_event(
            "test_flag", variant, {"distinct_id": "user123"}
        )

        pending = [
            task
            for task in asyncio.all_tasks()
            if not task.done() and task != asyncio.current_task()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        self.mock_tracker.assert_called_once()


class TestPrepareQueryParams:
    def setup_method(self):
        config = RemoteFlagsConfig()
        self.mock_tracker = Mock()
        self._flags = RemoteFeatureFlagsProvider(
            "test-token", config, "1.0.0", self.mock_tracker
        )

    def teardown_method(self):
        self._flags.__exit__(None, None, None)

    def test_context_is_json_string_not_url_encoded(self):
        context = {"distinct_id": "user123", "plan": "premium"}
        params = self._flags._prepare_query_params(context)
        assert params["context"] == '{"distinct_id": "user123", "plan": "premium"}'

    def test_context_is_not_bytes(self):
        context = {"distinct_id": "user123"}
        params = self._flags._prepare_query_params(context)
        assert isinstance(params["context"], str)

    def test_flag_key_included_when_provided(self):
        context = {"distinct_id": "user123"}
        params = self._flags._prepare_query_params(context, flag_key="my_flag")
        assert params["flag_key"] == "my_flag"

    def test_flag_key_absent_when_not_provided(self):
        context = {"distinct_id": "user123"}
        params = self._flags._prepare_query_params(context)
        assert "flag_key" not in params

    @respx.mock
    def test_request_url_has_properly_encoded_context(self):
        respx.get(ENDPOINT).mock(return_value=create_success_response({}))
        self._flags.get_all_variants({"distinct_id": "user123"})

        request = respx.calls.last.request
        url_str = str(request.url)
        assert "%257B" not in url_str, "context param is double-encoded"
        assert "b%27" not in url_str, "context param contains bytes literal"


class TestRemoteFeatureFlagsProviderSync:
    def setup_method(self):
        config = RemoteFlagsConfig()
        self.mock_tracker = Mock()
        self._flags = RemoteFeatureFlagsProvider(
            "test-token", config, "1.0.0", self.mock_tracker
        )

    def teardown_method(self):
        self._flags.__exit__(None, None, None)

    @respx.mock
    def test_get_variant_value_is_fallback_if_call_fails(self):
        respx.get(ENDPOINT).mock(side_effect=httpx.RequestError("Network error"))

        result = self._flags.get_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        assert result == "control"

    @respx.mock
    def test_get_variant_tags_fallback_with_backend_message_on_http_error(self):
        """SDK-83: the backend's response message must propagate through
        FallbackReason.message so the OpenFeature wrapper can forward it
        as error_message instead of swallowing it into a bare GENERAL."""
        respx.get(ENDPOINT).mock(
            return_value=httpx.Response(
                400, text="distinct_id must be provided in evalContext as a string"
            )
        )

        fallback = SelectedVariant(variant_value="control")
        result = self._flags.get_variant(
            "test_flag", fallback, {"distinct_id": "user123"}, reportExposure=False
        )

        assert result.variant_source == VariantSource.FALLBACK
        assert result.fallback_reason.kind == "BACKEND_ERROR"
        assert "distinct_id must be provided" in result.fallback_reason.message

    @respx.mock
    def test_backend_error_message_never_leaks_token_or_distinct_id(self):
        """Empty-body HTTP error must NOT expose the request URL — httpx's
        default str(exc) formatting would include the query string, which
        carries the project token and JSON-encoded context (SDK-83 security
        review). Only the status code should surface downstream."""
        respx.get(ENDPOINT).mock(return_value=httpx.Response(500, text=""))

        fallback = SelectedVariant(variant_value="control")
        result = self._flags.get_variant(
            "test_flag", fallback, {"distinct_id": "user123"}, reportExposure=False
        )

        assert result.variant_source == VariantSource.FALLBACK
        assert result.fallback_reason.kind == "BACKEND_ERROR"
        message = result.fallback_reason.message
        assert message == "HTTP 500"
        assert "test-token" not in message
        assert "distinct_id" not in message
        assert "user123" not in message

    @respx.mock
    def test_get_variant_value_is_fallback_if_bad_response_format(self):
        respx.get(ENDPOINT).mock(return_value=httpx.Response(200, text="invalid json"))

        result = self._flags.get_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        assert result == "control"

    @respx.mock
    def test_get_variant_value_is_fallback_if_success_but_no_flag_found(self):
        respx.get(ENDPOINT).mock(return_value=create_success_response({}))

        result = self._flags.get_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        assert result == "control"

    @respx.mock
    def test_get_variant_value_returns_expected_variant_from_api(self):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="treatment", variant_value="treatment"
                    )
                }
            )
        )

        result = self._flags.get_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        assert result == "treatment"

    @respx.mock
    def test_get_variant_value_tracks_exposure_event_if_variant_selected(self):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="treatment", variant_value="treatment"
                    )
                }
            )
        )

        self._flags.get_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        self.mock_tracker.assert_called_once()

    @respx.mock
    @pytest.mark.parametrize(
        ("variant", "expected"),
        EXPERIMENT_PROPERTY_CASES,
    )
    def test_get_variant_exposure_carries_experiment_properties(
        self, variant, expected
    ):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response({"test_flag": variant})
        )

        self._flags.get_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )

        properties = self.mock_tracker.call_args.args[2]
        assert {
            key: properties[key]
            for key in EXPERIMENT_PROPERTY_KEYS
            if key in properties
        } == expected

    @respx.mock
    @pytest.mark.parametrize(
        ("extra_context", "expect_marker"),
        [({"$openfeature_provider": True}, True), ({}, False)],
    )
    def test_get_variant_exposure_openfeature_provider_marker(
        self, extra_context, expect_marker
    ):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="treatment", variant_value="treatment"
                    )
                }
            )
        )

        self._flags.get_variant(
            "test_flag",
            SelectedVariant(variant_value="control"),
            {"distinct_id": "user123", **extra_context},
        )

        self.mock_tracker.assert_called_once()
        properties = self.mock_tracker.call_args[0][2]
        if expect_marker:
            assert properties["$openfeature_provider"] is True
        else:
            assert "$openfeature_provider" not in properties

    @respx.mock
    def test_get_variant_value_does_not_track_exposure_event_if_fallback(self):
        respx.get(ENDPOINT).mock(side_effect=httpx.RequestError("Network error"))
        self._flags.get_variant_value(
            "test_flag", "control", {"distinct_id": "user123"}
        )
        self.mock_tracker.assert_not_called()

    def test_default_exposure_runs_inline_on_calling_thread(self):
        """Smoke test: exposure_executor defaults to None, tracker runs inline."""
        called_on: list[threading.Thread] = []

        def tracker(_distinct_id, _event, _properties):
            called_on.append(threading.current_thread())

        provider = RemoteFeatureFlagsProvider(
            "test-token", RemoteFlagsConfig(), "1.0.0", tracker
        )
        try:
            provider.track_exposure_event(
                "manual",
                SelectedVariant(variant_key="treatment", variant_value="x"),
                {"distinct_id": "user123"},
            )
            assert called_on == [threading.current_thread()]
        finally:
            provider.__exit__(None, None, None)

    def test_track_exposure_event_routes_through_executor(self):
        """Manual API also honors exposure_executor."""
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="exposure")
        try:
            tracker_done = threading.Event()
            captured: list[threading.Thread] = []

            def tracker(_distinct_id, _event, _properties):
                captured.append(threading.current_thread())
                tracker_done.set()

            provider = RemoteFeatureFlagsProvider(
                "test-token",
                RemoteFlagsConfig(exposure_executor=executor),
                "1.0.0",
                Mock(side_effect=tracker),
            )
            try:
                provider.track_exposure_event(
                    "manual",
                    SelectedVariant(variant_key="treatment", variant_value="x"),
                    {"distinct_id": "user123"},
                )
                assert tracker_done.wait(timeout=2.0)
                assert captured[0] is not threading.current_thread()
                assert captured[0].name.startswith("exposure")
            finally:
                provider.__exit__(None, None, None)
        finally:
            executor.shutdown(wait=True)

    @respx.mock
    def test_exposure_executor_dispatches_tracker_off_calling_thread(self):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="treatment", variant_value="treatment"
                    )
                }
            )
        )

        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="exposure")
        try:
            calling_thread = threading.current_thread()
            tracker_thread = threading.Event()
            captured_thread: list[threading.Thread] = []

            def tracker(_distinct_id, _event, _properties):
                captured_thread.append(threading.current_thread())
                tracker_thread.set()

            tracker_mock = Mock(side_effect=tracker)
            config = RemoteFlagsConfig(exposure_executor=executor)
            provider = RemoteFeatureFlagsProvider(
                "test-token", config, "1.0.0", tracker_mock
            )
            try:
                provider.get_variant_value(
                    "test_flag", "control", {"distinct_id": "user123"}
                )
                assert tracker_thread.wait(timeout=2.0), "tracker never ran"
                assert captured_thread[0] is not calling_thread
                assert captured_thread[0].name.startswith("exposure")
            finally:
                provider.__exit__(None, None, None)
        finally:
            executor.shutdown(wait=True)

    @respx.mock
    def test_is_enabled_returns_true_for_true_variant_value(self):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="enabled", variant_value=True
                    )
                }
            )
        )

        result = self._flags.is_enabled("test_flag", {"distinct_id": "user123"})
        assert result is True

    @respx.mock
    def test_is_enabled_returns_false_for_false_variant_value(self):
        respx.get(ENDPOINT).mock(
            return_value=create_success_response(
                {
                    "test_flag": SelectedVariant(
                        variant_key="disabled", variant_value=False
                    )
                }
            )
        )

        result = self._flags.is_enabled("test_flag", {"distinct_id": "user123"})
        assert result is False

    @respx.mock
    def test_get_all_variants_returns_all_variants_from_api(self):
        variants = {
            "flag1": SelectedVariant(variant_key="treatment1", variant_value="value1"),
            "flag2": SelectedVariant(variant_key="treatment2", variant_value="value2"),
        }
        respx.get(ENDPOINT).mock(return_value=create_success_response(variants))

        result = self._flags.get_all_variants({"distinct_id": "user123"})

        assert set(result.keys()) == {"flag1", "flag2"}
        assert result["flag1"].variant_value == "value1"
        assert result["flag2"].variant_value == "value2"
        assert all(v.variant_source == VariantSource.REMOTE for v in result.values())

    @respx.mock
    def test_get_all_variants_returns_none_on_network_error(self):
        respx.get(ENDPOINT).mock(side_effect=httpx.RequestError("Network error"))

        result = self._flags.get_all_variants({"distinct_id": "user123"})

        assert result is None

    @respx.mock
    def test_get_all_variants_does_not_track_exposure_events(self):
        variants = {
            "flag1": SelectedVariant(variant_key="treatment1", variant_value="value1"),
            "flag2": SelectedVariant(variant_key="treatment2", variant_value="value2"),
        }
        respx.get(ENDPOINT).mock(return_value=create_success_response(variants))

        self._flags.get_all_variants({"distinct_id": "user123"})

        self.mock_tracker.assert_not_called()

    @respx.mock
    def test_get_all_variants_handles_empty_response(self):
        respx.get(ENDPOINT).mock(return_value=create_success_response({}))

        result = self._flags.get_all_variants({"distinct_id": "user123"})

        assert result == {}

    @respx.mock
    def test_track_exposure_event_successfully_tracks(self):
        variant = SelectedVariant(variant_key="treatment", variant_value="treatment")

        self._flags.track_exposure_event(
            "test_flag", variant, {"distinct_id": "user123"}
        )

        self.mock_tracker.assert_called_once()


def test_remote_flags_with_service_account_credentials():
    """Test RemoteFeatureFlagsProvider uses service account credentials for auth."""
    config = RemoteFlagsConfig(
        api_host="api.mixpanel.com", request_timeout_in_seconds=10
    )

    # Create service account credentials
    credentials = ServiceAccountCredentials(
        username="test-service-account",
        secret="test-service-secret",
        project_id="12345",
    )

    tracker = Mock()
    provider = RemoteFeatureFlagsProvider(
        token="test-token",
        config=config,
        version="1.0.0",
        tracker=tracker,
        credentials=credentials,
    )

    # Verify the httpx clients were configured with httpx.BasicAuth
    assert provider._sync_client.auth is not None
    assert isinstance(provider._sync_client.auth, httpx.BasicAuth)
    assert provider._async_client.auth is not None
    assert isinstance(provider._async_client.auth, httpx.BasicAuth)
    # Verify project_id is stored
    assert provider._project_id == "12345"

    # Verify query params include both token and project_id
    assert "project_id" in provider._request_params_base
    assert provider._request_params_base["project_id"] == "12345"
    assert "token" in provider._request_params_base
    assert provider._request_params_base["token"] == "test-token"
    assert provider._request_params_base["mp_lib"] == "python"
    assert provider._request_params_base["lib_version"] == "1.0.0"

    provider.shutdown()


def test_remote_flags_fallback_to_token_without_credentials():
    """Test RemoteFeatureFlagsProvider works with token auth (no credentials)."""
    config = RemoteFlagsConfig(
        api_host="api.mixpanel.com", request_timeout_in_seconds=10
    )

    tracker = Mock()
    provider = RemoteFeatureFlagsProvider(
        token="test-token",
        config=config,
        version="1.0.0",
        tracker=tracker,
        credentials=None,
    )

    # Verify auth still configured (using token)
    assert provider._sync_client.auth is not None
    assert isinstance(provider._sync_client.auth, httpx.BasicAuth)
    assert provider._async_client.auth is not None
    assert isinstance(provider._async_client.auth, httpx.BasicAuth)
    # Verify no project_id when using token
    assert provider._project_id is None

    # Verify query params use token instead of project_id
    assert "token" in provider._request_params_base
    assert provider._request_params_base["token"] == "test-token"
    assert "project_id" not in provider._request_params_base
    assert provider._request_params_base["mp_lib"] == "python"
    assert provider._request_params_base["lib_version"] == "1.0.0"

    provider.shutdown()


# SDK-85: sync __exit__ and shutdown() historically only closed
# _sync_client, leaking _async_client's connection pool + background
# transport. The two tests below fail on the pre-fix code.


def test_sync_shutdown_closes_both_clients():
    config = RemoteFlagsConfig()
    provider = RemoteFeatureFlagsProvider("test-token", config, "1.0.0", Mock())

    assert not provider._sync_client.is_closed
    assert not provider._async_client.is_closed

    provider.shutdown()

    assert provider._sync_client.is_closed
    assert provider._async_client.is_closed


def test_sync_context_manager_exit_closes_both_clients():
    config = RemoteFlagsConfig()
    with RemoteFeatureFlagsProvider("test-token", config, "1.0.0", Mock()) as provider:
        assert not provider._sync_client.is_closed
        assert not provider._async_client.is_closed

    assert provider._sync_client.is_closed
    assert provider._async_client.is_closed


# Hierarchical groups: exposure attribution.

HG_CONTEXT = {"$user_id": "user-123", "$company_id": "acme"}
HG_IDENTITY = MixpanelIdentity(user_id="user-123", company_id="acme")


def mock_treatment_response():
    return respx.get(ENDPOINT).mock(
        return_value=create_success_response(
            {"test_flag": SelectedVariant(variant_key="treatment", variant_value="t")}
        )
    )


async def drain_pending_tasks():
    pending = [
        task
        for task in asyncio.all_tasks()
        if not task.done() and task != asyncio.current_task()
    ]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


class TestRemoteFlagsHierarchicalGroups:
    @pytest.fixture(autouse=True)
    async def setup_method(self):
        self.tracker = Mock()
        self._flags = RemoteFeatureFlagsProvider(
            "test-token",
            RemoteFlagsConfig(),
            "1.0.0",
            self.tracker,
            hierarchical_groups=True,
        )
        self._legacy = RemoteFeatureFlagsProvider(
            "test-token", RemoteFlagsConfig(), "1.0.0", self.tracker
        )
        yield
        await self._flags.__aexit__(None, None, None)
        await self._legacy.__aexit__(None, None, None)

    @respx.mock
    def test_context_is_forwarded_and_exposure_carries_user_and_company(self):
        route = mock_treatment_response()
        assert self._flags.get_variant_value("test_flag", "fallback", HG_CONTEXT) == "t"

        sent_context = json.loads(route.calls.last.request.url.params["context"])
        assert sent_context == HG_CONTEXT
        identity, event, properties = self.tracker.call_args.args
        assert identity == HG_IDENTITY
        assert event == "$experiment_started"
        assert properties["Flag evaluation mode"] == "remote"

    @respx.mock
    async def test_async_exposure_carries_user_and_company(self):
        mock_treatment_response()
        await self._flags.aget_variant_value("test_flag", "fallback", HG_CONTEXT)
        await drain_pending_tasks()
        assert self.tracker.call_args.args[0] == HG_IDENTITY

    @respx.mock
    def test_exposure_carries_distinct_id_when_sent(self):
        mock_treatment_response()
        self._flags.get_variant_value(
            "test_flag", "fallback", {**HG_CONTEXT, "distinct_id": "d1"}
        )
        assert self.tracker.call_args.args[0] == MixpanelIdentity(
            distinct_id="d1", user_id="user-123", company_id="acme"
        )

    @respx.mock
    def test_exposure_drops_user_id_without_company(self):
        mock_treatment_response()
        self._flags.get_variant_value(
            "test_flag", "fallback", {"distinct_id": "d1", "$user_id": "user-123"}
        )
        assert self.tracker.call_args.args[0] == MixpanelIdentity(distinct_id="d1")

    @respx.mock
    def test_exposure_without_company_or_distinct_id_is_not_tracked(self):
        mock_treatment_response()
        result = self._flags.get_variant_value(
            "test_flag", "fallback", {"$user_id": "user-123"}
        )
        assert result == "t"
        self.tracker.assert_not_called()

    @respx.mock
    @pytest.mark.parametrize(
        ("ids", "expected"),
        [
            (
                {"$user_id": "u1", "$company_id": 42},
                MixpanelIdentity(distinct_id="d1"),
            ),
            (
                {"$user_id": 7, "$company_id": "acme"},
                MixpanelIdentity(distinct_id="d1", company_id="acme"),
            ),
            (
                {"$user_id": "u1", "$company_id": "acme"},
                MixpanelIdentity(distinct_id="d1", user_id="u1", company_id="acme"),
            ),
        ],
    )
    async def test_exposure_attaches_only_string_ids(self, ids, expected):
        mock_treatment_response()
        context = {"distinct_id": "d1", **ids}
        variant = SelectedVariant(variant_key="treatment", variant_value="t")
        self._flags.get_variant_value("test_flag", "fallback", context)
        await self._flags.aget_variant_value("test_flag", "fallback", context)
        await drain_pending_tasks()
        self._flags.track_exposure_event("test_flag", variant, context)
        await self._flags.atrack_exposure_event("test_flag", variant, context)
        assert [c.args[0] for c in self.tracker.call_args_list] == [expected] * 4

    @respx.mock
    async def test_exposure_with_numeric_company_and_no_distinct_id_is_not_tracked(
        self, caplog
    ):
        mock_treatment_response()
        context = {"$user_id": "u1", "$company_id": 42}
        variant = SelectedVariant(variant_key="treatment", variant_value="t")
        assert self._flags.get_variant_value("test_flag", "fallback", context) == "t"
        assert (
            await self._flags.aget_variant_value("test_flag", "fallback", context)
            == "t"
        )
        await drain_pending_tasks()
        self._flags.track_exposure_event("test_flag", variant, context)
        await self._flags.atrack_exposure_event("test_flag", variant, context)
        self.tracker.assert_not_called()
        messages = [r.getMessage() for r in caplog.records]
        assert (
            messages.count(
                "Cannot track exposure event without a $company_id in the context"
            )
            == 2
        )

    def test_manual_exposure_uses_identity(self):
        variant = SelectedVariant(variant_key="treatment", variant_value="t")
        self._flags.track_exposure_event("test_flag", variant, HG_CONTEXT)
        assert self.tracker.call_args.args[0] == HG_IDENTITY

    async def test_async_manual_exposure_uses_identity(self):
        variant = SelectedVariant(variant_key="treatment", variant_value="t")
        await self._flags.atrack_exposure_event("test_flag", variant, HG_CONTEXT)
        assert self.tracker.call_args.args[0] == HG_IDENTITY

    async def test_manual_exposure_names_company_id_when_unattributable(self, caplog):
        variant = SelectedVariant(variant_key="treatment", variant_value="t")
        self._flags.track_exposure_event("test_flag", variant, {"$user_id": "u"})
        await self._flags.atrack_exposure_event("test_flag", variant, {})
        self.tracker.assert_not_called()
        messages = [r.getMessage() for r in caplog.records]
        assert (
            messages.count(
                "Cannot track exposure event without a $company_id in the context"
            )
            == 2
        )

    @respx.mock
    async def test_conflicting_combined_distinct_id_is_not_tracked(self, caplog):
        mock_treatment_response()
        context = {
            "distinct_id": "$company:acme|$user:user-123",
            "$user_id": "user-123",
            "$company_id": "other",
        }
        conflict = (
            "distinct_id '$company:acme|$user:user-123' names company 'acme', "
            "but $company_id is 'other'. Nothing sent"
        )
        assert self._flags.get_variant_value("test_flag", "fallback", context) == "t"
        assert (
            await self._flags.aget_variant_value("test_flag", "fallback", context)
            == "t"
        )
        await drain_pending_tasks()
        variant = SelectedVariant(variant_key="treatment", variant_value="t")
        self._flags.track_exposure_event("test_flag", variant, context)
        await self._flags.atrack_exposure_event(
            "test_flag",
            variant,
            {**context, "$company_id": "acme", "$user_id": "someone"},
        )
        self.tracker.assert_not_called()
        messages = [r.getMessage() for r in caplog.records]
        assert messages.count(conflict) == 3
        assert (
            "distinct_id '$company:acme|$user:user-123' names user 'user-123', "
            "but $user_id is 'someone'. Nothing sent"
        ) in messages

    @respx.mock
    @pytest.mark.parametrize(
        ("distinct_id", "part"),
        [
            ("$company:|$user:user-123", "company"),
            ("$company:acme|$user:", "user"),
            ("$company: |$user:user-123", "company"),
            ("$company:acme|$user:  ", "user"),
        ],
    )
    async def test_blank_combined_distinct_id_is_not_tracked(
        self, caplog, distinct_id, part
    ):
        mock_treatment_response()
        context = {"distinct_id": distinct_id, "$company_id": "acme"}
        assert self._flags.get_variant_value("test_flag", "fallback", context) == "t"
        assert (
            await self._flags.aget_variant_value("test_flag", "fallback", context)
            == "t"
        )
        await drain_pending_tasks()
        variant = SelectedVariant(variant_key="treatment", variant_value="t")
        self._flags.track_exposure_event("test_flag", variant, context)
        self.tracker.assert_not_called()
        messages = [r.getMessage() for r in caplog.records]
        assert (
            messages.count(
                f"distinct_id {distinct_id!r} names a blank {part}. Nothing sent"
            )
            == 3
        )

    @respx.mock
    def test_matching_combined_distinct_id_is_tracked(self):
        mock_treatment_response()
        context = {
            "distinct_id": "$company:acme|$user:user-123",
            "$user_id": "user-123",
            "$company_id": "acme",
        }
        assert self._flags.get_variant_value("test_flag", "fallback", context) == "t"
        assert self.tracker.call_args.args[0] == MixpanelIdentity(
            distinct_id="$company:acme|$user:user-123",
            user_id="user-123",
            company_id="acme",
        )

    @respx.mock
    def test_legacy_exposure_is_unchanged(self, caplog):
        mock_treatment_response()
        self._legacy.get_variant_value(
            "test_flag", "fallback", {**HG_CONTEXT, "distinct_id": "user-123"}
        )
        distinct_id, _, properties = self.tracker.call_args.args
        assert distinct_id == "user-123"
        assert "$company_id" not in properties
        assert "$user_id" not in properties

        self.tracker.reset_mock()
        variant = SelectedVariant(variant_key="treatment", variant_value="t")
        self._legacy.track_exposure_event("test_flag", variant, HG_CONTEXT)
        self.tracker.assert_not_called()
        assert any(
            r.getMessage()
            == "Cannot track exposure event without a distinct_id in the context"
            for r in caplog.records
        )
