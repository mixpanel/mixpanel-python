from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Callable

import httpx
from asgiref.sync import sync_to_async

from mixpanel.credentials import ServiceAccountCredentials
from mixpanel.identity import MixpanelIdentity

from .types import (
    FallbackReason,
    RemoteFlagsConfig,
    RemoteFlagsResponse,
    SelectedVariant,
    VariantSource,
)
from .utils import (
    EXPOSURE_EVENT,
    REQUEST_HEADERS,
    build_experiment_properties,
    close_async_client_from_sync,
    dispatch_exposure,
    exposure_conflict_message,
    exposure_identity,
    generate_traceparent,
    mark_openfeature_exposure,
    missing_exposure_identity_message,
    prepare_common_query_params,
)

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.ERROR)


class RemoteFeatureFlagsProvider:
    FLAGS_URL_PATH = "/flags"

    def __init__(
        self,
        token: str,
        config: RemoteFlagsConfig,
        version: str,
        tracker: Callable,
        credentials: ServiceAccountCredentials | None = None,
        hierarchical_groups: bool = False,
    ) -> None:
        """Initialize the RemoteFeatureFlagsProvider.

        :param str token: your project's Mixpanel token
        :param RemoteFlagsConfig config: configuration options for the remote feature flags provider
        :param str version: the version of the Mixpanel library being used, just for tracking
        :param Callable tracker: A function used to track flags exposure events to mixpanel
        :param ServiceAccountCredentials credentials: Optional service account credentials for authentication.
        :param bool hierarchical_groups: True if the project uses hierarchical groups (default False).
            Exposure events are then attributed by the context's ``$company_id`` (with ``$user_id``)
            as well as ``distinct_id``, and the tracker receives a :class:`~mixpanel.identity.MixpanelIdentity`
            instead of a distinct id string.
        """
        self._token: str = token
        self._config: RemoteFlagsConfig = config
        self._version: str = version
        self._tracker: Callable = tracker
        self._credentials = credentials
        self._hierarchical_groups = hierarchical_groups
        self._project_id: str | None = credentials.project_id if credentials else None

        # Build httpx client parameters
        if credentials:
            auth = httpx.BasicAuth(credentials.username, credentials.secret)
        else:
            auth = httpx.BasicAuth(token, "")

        httpx_client_parameters: dict[str, Any] = {
            "base_url": f"https://{config.api_host}",
            "headers": REQUEST_HEADERS,
            "auth": auth,
            "timeout": httpx.Timeout(config.request_timeout_in_seconds),
        }

        self._async_client: httpx.AsyncClient = httpx.AsyncClient(
            **httpx_client_parameters
        )
        self._sync_client: httpx.Client = httpx.Client(**httpx_client_parameters)

        # Build request params - use service account (no token) or token auth
        self._request_params_base = prepare_common_query_params(
            self._token, version, self._project_id
        )

    async def aget_all_variants(
        self, context: dict[str, Any]
    ) -> dict[str, SelectedVariant] | None:
        """Asynchronously get all feature flag variants for the current user context from remote server.

        :param Dict[str, Any] context: Context dictionary containing user attributes and rollout context
        :return: A dictionary mapping flag keys to their selected variants, or None if the call fails
        """
        flags: dict[str, SelectedVariant] | None = None
        try:
            params = self._prepare_query_params(context)
            start_time = datetime.now()  # noqa: DTZ005
            headers = {"traceparent": generate_traceparent()}
            response = await self._async_client.get(
                self.FLAGS_URL_PATH, params=params, headers=headers
            )
            end_time = datetime.now()  # noqa: DTZ005
            self._instrument_call(start_time, end_time)
            flags = self._handle_response(response)
        except Exception:
            logger.exception("Failed to get remote variants")

        if flags is not None:
            flags = {k: v.with_source(VariantSource.REMOTE) for k, v in flags.items()}
        return flags

    async def aget_variant_value(
        self, flag_key: str, fallback_value: Any, context: dict[str, Any]
    ) -> Any:
        """Get the selected variant value of a feature flag variant for the current user context from remote server.

        :param str flag_key: The key of the feature flag to evaluate
        :param Any fallback_value: The default value to return if the flag is not found or evaluation fails
        :param Dict[str, Any] context: Context dictionary containing user attributes and rollout context
        """
        variant = await self.aget_variant(
            flag_key, SelectedVariant(variant_value=fallback_value), context
        )
        return variant.variant_value

    async def aget_variant(
        self,
        flag_key: str,
        fallback_value: SelectedVariant,
        context: dict[str, Any],
        reportExposure: bool = True,  # noqa: N803 - matches public API convention
    ) -> SelectedVariant:
        """Asynchronously get the selected variant of a feature flag variant for the current user context from remote server.

        :param str flag_key: The key of the feature flag to evaluate
        :param SelectedVariant fallback_value: The default variant to return if evaluation fails
        :param Dict[str, Any] context: Context dictionary containing user attributes and rollout context
        :param bool reportExposure: Whether to report an exposure event if a variant is successfully retrieved
        """
        try:
            params = self._prepare_query_params(context, flag_key)
            start_time = datetime.now()  # noqa: DTZ005
            headers = {"traceparent": generate_traceparent()}
            response = await self._async_client.get(
                self.FLAGS_URL_PATH, params=params, headers=headers
            )
            end_time = datetime.now()  # noqa: DTZ005
            self._instrument_call(start_time, end_time)
            flags = self._handle_response(response)
            selected_variant, is_fallback = self._lookup_flag_in_response(
                flag_key, flags, fallback_value
            )

            if (
                not is_fallback
                and reportExposure
                and (identity := exposure_identity(context, self._hierarchical_groups))
                is not None
            ):
                properties = self._build_tracking_properties(
                    flag_key, selected_variant, start_time, end_time
                )
                mark_openfeature_exposure(properties, context)
                asyncio.create_task(  # noqa: RUF006 - intentional fire-and-forget for exposure tracking
                    sync_to_async(self._tracker, thread_sensitive=False)(
                        identity, EXPOSURE_EVENT, properties
                    )
                )
            elif (
                not is_fallback
                and reportExposure
                and (
                    conflict := exposure_conflict_message(
                        context, self._hierarchical_groups
                    )
                )
            ):
                logger.error(conflict)
        except Exception as exc:
            logger.exception("Failed to get remote variant for flag '%s'", flag_key)
            # SDK-83: attach the exception message so the OpenFeature wrapper
            # can forward it as error_message. Without this the caller sees
            # a bare GENERAL error and has to dig through logs to find out
            # the backend rejected the request.
            return fallback_value.as_fallback(
                FallbackReason.backend_error(self._describe_backend_error(exc))
            )
        else:
            return selected_variant

    async def ais_enabled(self, flag_key: str, context: dict[str, Any]) -> bool:
        """Asynchronously check if a feature flag is enabled for the given context.

        :param str flag_key: The key of the feature flag to check
        :param Dict[str, Any] context: Context dictionary containing user attributes and rollout context
        """
        variant_value = await self.aget_variant_value(flag_key, False, context)
        return variant_value is True

    async def atrack_exposure_event(
        self, flag_key: str, variant: SelectedVariant, context: dict[str, Any]
    ):
        """Manually track a feature flagging exposure event asynchronously to Mixpanel.

        This is intended to provide flexibility for when individual exposure events are reported when using `get_all_variants` for the user at once with exposure event reporting.

        :param str flag_key: The key of the feature flag
        :param SelectedVariant variant: The selected variant for the feature flag
        :param Dict[str, Any] context: The user context used to evaluate the feature flag
        """
        if (
            identity := exposure_identity(context, self._hierarchical_groups)
        ) is not None:
            properties = self._build_tracking_properties(flag_key, variant)
            mark_openfeature_exposure(properties, context)

            await sync_to_async(self._tracker, thread_sensitive=False)(
                identity, EXPOSURE_EVENT, properties
            )
        else:
            logger.error(
                missing_exposure_identity_message(self._hierarchical_groups, context)
            )

    def get_all_variants(
        self, context: dict[str, Any]
    ) -> dict[str, SelectedVariant] | None:
        """Synchronously get all feature flag variants for the current user context from remote server.

        :param Dict[str, Any] context: Context dictionary containing user attributes and rollout context
        :return: A dictionary mapping flag keys to their selected variants, or None if the call fails
        """
        flags: dict[str, SelectedVariant] | None = None
        try:
            params = self._prepare_query_params(context)
            start_time = datetime.now()  # noqa: DTZ005
            headers = {"traceparent": generate_traceparent()}
            response = self._sync_client.get(
                self.FLAGS_URL_PATH, params=params, headers=headers
            )
            end_time = datetime.now()  # noqa: DTZ005
            self._instrument_call(start_time, end_time)
            flags = self._handle_response(response)
        except Exception:
            logger.exception("Failed to get remote variants")

        if flags is not None:
            flags = {k: v.with_source(VariantSource.REMOTE) for k, v in flags.items()}
        return flags

    def get_variant_value(
        self, flag_key: str, fallback_value: Any, context: dict[str, Any]
    ) -> Any:
        """Synchronously get the value of a feature flag variant from remote server.

        :param str flag_key: The key of the feature flag to evaluate
        :param Any fallback_value: The default value to return if the flag is not found or evaluation fails
        :param Dict[str, Any] context: Context dictionary containing user attributes and rollout context
        """
        variant = self.get_variant(
            flag_key, SelectedVariant(variant_value=fallback_value), context
        )
        return variant.variant_value

    def get_variant(
        self,
        flag_key: str,
        fallback_value: SelectedVariant,
        context: dict[str, Any],
        reportExposure: bool = True,  # noqa: N803 - matches public API convention
    ) -> SelectedVariant:
        """Synchronously get the selected variant for a feature flag from remote server.

        :param str flag_key: The key of the feature flag to evaluate
        :param SelectedVariant fallback_value: The default variant to return if evaluation fails
        :param Dict[str, Any] context: Context dictionary containing user attributes and rollout context
        :param bool reportExposure: Whether to report an exposure event if a variant is successfully retrieved
        """
        try:
            params = self._prepare_query_params(context, flag_key)
            start_time = datetime.now()  # noqa: DTZ005
            headers = {"traceparent": generate_traceparent()}
            response = self._sync_client.get(
                self.FLAGS_URL_PATH, params=params, headers=headers
            )
            end_time = datetime.now()  # noqa: DTZ005
            self._instrument_call(start_time, end_time)

            flags = self._handle_response(response)
            selected_variant, is_fallback = self._lookup_flag_in_response(
                flag_key, flags, fallback_value
            )

            if (
                not is_fallback
                and reportExposure
                and (identity := exposure_identity(context, self._hierarchical_groups))
                is not None
            ):
                properties = self._build_tracking_properties(
                    flag_key, selected_variant, start_time, end_time
                )
                mark_openfeature_exposure(properties, context)
                self._dispatch_exposure(identity, properties)
            elif (
                not is_fallback
                and reportExposure
                and (
                    conflict := exposure_conflict_message(
                        context, self._hierarchical_groups
                    )
                )
            ):
                logger.error(conflict)

        except Exception as exc:
            logger.exception("Failed to get remote variant for flag '%s'", flag_key)
            # SDK-83: attach the exception message so the OpenFeature wrapper
            # can forward it as error_message.
            return fallback_value.as_fallback(
                FallbackReason.backend_error(self._describe_backend_error(exc))
            )
        else:
            return selected_variant

    def is_enabled(self, flag_key: str, context: dict[str, Any]) -> bool:
        """Synchronously check if a feature flag is enabled for the given context.

        :param str flag_key: The key of the feature flag to check
        :param Dict[str, Any] context: Context dictionary containing user attributes and rollout context
        """
        variant_value = self.get_variant_value(flag_key, False, context)
        return variant_value is True

    def track_exposure_event(
        self, flag_key: str, variant: SelectedVariant, context: dict[str, Any]
    ):
        """Manually track a feature flagging exposure event synchronously to Mixpanel.

        This is intended to provide flexibility for when individual exposure events are reported when using `get_all_variants` for the user at once with exposure event reporting.

        :param str flag_key: The key of the feature flag
        :param SelectedVariant variant: The selected variant for the feature flag
        :param Dict[str, Any] context: The user context used to evaluate the feature flag
        """
        if (
            identity := exposure_identity(context, self._hierarchical_groups)
        ) is not None:
            properties = self._build_tracking_properties(flag_key, variant)
            mark_openfeature_exposure(properties, context)
            self._dispatch_exposure(identity, properties)
        else:
            logger.error(
                missing_exposure_identity_message(self._hierarchical_groups, context)
            )

    def _dispatch_exposure(
        self, distinct_id: str | MixpanelIdentity, properties: dict[str, Any]
    ) -> None:
        dispatch_exposure(
            self._tracker, self._config.exposure_executor, distinct_id, properties
        )

    def _prepare_query_params(
        self, context: dict[str, Any], flag_key: str | None = None
    ) -> dict[str, str]:
        params = self._request_params_base.copy()
        # Let httpx handle URL encoding - don't double-encode
        context_json = json.dumps(context)
        params["context"] = context_json
        if flag_key is not None:
            params["flag_key"] = flag_key
        # Note: project_id already set in _request_params_base by prepare_common_query_params
        return params

    def _instrument_call(self, start_time: datetime, end_time: datetime) -> None:
        request_duration = end_time - start_time
        logger.debug(
            "Request started at '%s', completed at '%s', duration: '%.3fs'",
            start_time.isoformat(),
            end_time.isoformat(),
            request_duration.total_seconds(),
        )

    def _build_tracking_properties(
        self,
        flag_key: str,
        variant: SelectedVariant,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> dict[str, Any]:
        tracking_properties: dict[str, Any] = {
            "Experiment name": flag_key,
            "Variant name": variant.variant_key,
            "$experiment_type": "feature_flag",
            "Flag evaluation mode": "remote",
        }
        tracking_properties.update(build_experiment_properties(variant))

        if start_time is not None and end_time is not None:
            request_duration = end_time - start_time
            formatted_start_time = start_time.isoformat()
            formatted_end_time = end_time.isoformat()

            tracking_properties.update(
                {
                    "Variant fetch start time": formatted_start_time,
                    "Variant fetch complete time": formatted_end_time,
                    "Variant fetch latency (ms)": request_duration.total_seconds()
                    * 1000,
                }
            )

        return tracking_properties

    def _handle_response(self, response: httpx.Response) -> dict[str, SelectedVariant]:
        response.raise_for_status()
        flags_response = RemoteFlagsResponse.from_dict(response.json())
        return flags_response.flags

    @staticmethod
    def _describe_backend_error(exc: Exception) -> str:
        """Best-effort backend message for FallbackReason.backend_error.

        For HTTP errors the response body usually contains the actionable
        detail (e.g. "distinct_id must be provided in evalContext as a
        string") — httpx's default str(exc) only carries the status line,
        so reach into exc.response.text when available.

        Never fall back to ``str(exc)`` for HTTPStatusError: httpx's default
        formatting includes the full request URL, which carries the project
        token and distinct_id in the query string. Since this message is
        forwarded verbatim into ``FlagResolutionDetails.error_message`` by
        the OpenFeature wrapper, leaking those into user-visible output
        would be a real regression (SDK-83 security review).
        """
        if isinstance(exc, httpx.HTTPStatusError):
            body = exc.response.text.strip() if exc.response is not None else ""
            status = exc.response.status_code if exc.response is not None else "?"
            return f"HTTP {status}: {body}" if body else f"HTTP {status}"
        return str(exc)

    def _lookup_flag_in_response(
        self,
        flag_key: str,
        flags: dict[str, SelectedVariant],
        fallback_value: SelectedVariant,
    ) -> tuple[SelectedVariant, bool]:
        if flag_key in flags:
            return flags[flag_key].with_source(VariantSource.REMOTE), False
        logger.debug(
            "Flag '%s' not found in remote response. Returning fallback, '%s'",
            flag_key,
            fallback_value,
        )
        # The /flags endpoint only returns variants the user is enrolled in,
        # so a missing key could mean the flag doesn't exist OR the user
        # isn't in any rollout. The remote SDK can't tell them apart without
        # server-side help — surface as FLAG_NOT_FOUND for now.
        return fallback_value.as_fallback(FallbackReason.flag_not_found()), True

    def shutdown(self):
        # SDK-85: close both clients. close_async_client_from_sync raises
        # if a loop is already running — async callers should use __aexit__.
        self._sync_client.close()
        close_async_client_from_sync(self._async_client)

    def __enter__(self):
        return self

    async def __aenter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        logger.info("Exiting the RemoteFeatureFlagsProvider and cleaning up resources")
        self.shutdown()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        logger.info("Exiting the RemoteFeatureFlagsProvider and cleaning up resources")
        await self._async_client.aclose()
        self._sync_client.close()
