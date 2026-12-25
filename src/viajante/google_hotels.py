"""Google Hotels search over public pages or the compact RPC transport."""

from __future__ import annotations

from dataclasses import replace
from typing import Optional

from viajante.control import SearchDeadline, checkpoint, note_cut
from viajante.google_flights import (
    COOLDOWN_UNCHECKED,
    NOT_SENT,
    SWEEP_TRANSPORT_STATUS,
    SweepHttpClient,
    SweepHttpResponse,
    SweepPost,
    SweepTransportError,
    _is_consent_interstitial,
    cooldown_client,
    dispatch_posts,
    is_rate_limited_response,
    reset_shared_chrome_sweep_client,
    shared_chrome_sweep_client,
)
from viajante.google_hotels_rpc import (
    HOTELS_POST_HEADERS,
    HOTELS_SEARCH_URL,
    SORT_LOWEST_PRICE,
    SORT_RELEVANCE,
    EmptyHotelResults,
    HotelsBlocked,
    HotelsParseMiss,
    HotelsRejected,
    _looks_blocked,
    build_hotels_request,
    parse_hotels_page,
    parse_public_stay,
)
from viajante.google_hotels_url import hotel_navigation_params, navigation_omits
from viajante.models import (
    FETCH_LANGUAGE,
    AppliedHotelFilters,
    HotelPage,
    HotelQuery,
    SearchError,
    SearchErrorCode,
)
from viajante.models_hotels import guest_rating_filter
from viajante.ratelimit import PAUSE_MESSAGE

HTTP_TIMEOUT_SECONDS = 30


def build_applied_filters(
    query: HotelQuery,
    *,
    html_lang: str = FETCH_LANGUAGE,
    currency: str,
) -> AppliedHotelFilters:
    chips: list[str] = []
    if query.free_cancellation:
        chips.append("free_cancellation=1")
    if query.entire_home:
        chips.append("property_type=vacation_rentals")
    if query.child_ages:
        chips.append("child_ages=" + ",".join(str(age) for age in query.child_ages))

    if query.property_types:
        # No proven server slot: checked locally on observed place_types.
        chips.append("property_types_local=" + ",".join(query.property_types))
    if query.amenities:
        chips.append("amenities=" + ",".join(query.amenities))
    if query.star_classes:
        chips.append("star_class=" + ",".join(str(star) for star in query.star_classes))
    rating = guest_rating_filter(query.min_rating)
    if rating is not None:
        chips.append(f"guest_rating>={rating[0]:g}")
    if query.min_rating is not None and (rating is None or rating[0] != query.min_rating):
        chips.append(f"min_rating_local={query.min_rating:g}")
    if query.min_nightly_price is not None and query.max_nightly_price is not None:
        chips.append(f"nightly_price={query.min_nightly_price:g}-{query.max_nightly_price:g}")
    elif query.min_nightly_price is not None:
        chips.append(f"nightly_price>={query.min_nightly_price:g}")
    elif query.max_nightly_price is not None:
        chips.append(f"nightly_price<={query.max_nightly_price:g}")
    omits = navigation_omits(query)
    if omits:
        chips.append("url_omits=" + ",".join(omits))
    params = hotel_navigation_params(query, currency=currency, html_lang=html_lang)
    return AppliedHotelFilters(
        chips=tuple(chips), url=f"{HOTELS_SEARCH_URL}?{params}", url_context="stay"
    )


def _server_error(status: int) -> bool:
    # 503 is a challenge page in practice and is classified as a block before this check.
    return 500 <= status < 600 and status != 503


def _transient(response: SweepHttpResponse) -> bool:
    return response.status == SWEEP_TRANSPORT_STATUS or _server_error(response.status)


def _widening_block(exc: HotelsBlocked) -> SearchError:
    return SearchError(
        code=SearchErrorCode.BLOCKED,
        message=str(exc),
        rate_limited=exc.rate_limited,
        retry_until=exc.retry_until,
    )


class GoogleHotelsSource:
    """Public search and compact transport share one card decoder."""

    def __init__(
        self,
        *,
        html_lang: str = FETCH_LANGUAGE,
        currency: str,
        client: Optional[SweepHttpClient] = None,
        timeout: float = HTTP_TIMEOUT_SECONDS,
        widen: bool = False,
        public_page: bool = False,
    ) -> None:
        self._html_lang = html_lang
        self._currency = currency
        self._injected_client = client
        self._timeout = timeout
        self._widen = widen
        self._public_page = public_page
        self._cooldown = COOLDOWN_UNCHECKED

    def fetch(
        self,
        query: HotelQuery,
        applied: AppliedHotelFilters,
        limit: int,
    ) -> HotelPage:
        del applied
        client = self._ensure_client()
        # A price-sorted page alone omits many properties relevant to local filters.
        sorts: list[Optional[int]] = [SORT_LOWEST_PRICE]
        if (
            self._widen
            or query.min_rating is not None
            or query.adults > 2
            or query.rooms > 1
            or query.child_ages
        ):
            sorts.append(SORT_RELEVANCE)
        posts: list[SweepPost] = []
        urls: list[str] = []
        for sort in sorts:
            if self._public_page:
                params = hotel_navigation_params(
                    query, currency=self._currency, html_lang=self._html_lang, sort=sort
                )
                urls.append(f"{HOTELS_SEARCH_URL}?{params}")
                continue
            url, body = build_hotels_request(
                query, html_lang=self._html_lang, currency=self._currency, sort=sort
            )
            posts.append(SweepPost(url, body, HOTELS_POST_HEADERS))
            urls.append(url)

        def decode(response: SweepHttpResponse, url: str) -> HotelPage:
            return self._page(response, url, (query, self._currency) if self._public_page else None)

        def send(indices: list[int]) -> list[SweepHttpResponse]:
            if not self._public_page:
                return dispatch_posts(client, [posts[i] for i in indices], timeout=self._timeout)
            # Public pages are always sequential, including a rating threshold.
            (index,) = indices
            try:
                return [client.get(urls[index], timeout=self._timeout)]
            except SearchDeadline:
                raise
            except Exception as exc:
                return [SweepHttpResponse(SWEEP_TRANSPORT_STATUS, type(exc).__name__, urls[index])]

        # For optional widening, establish the price page before spending
        # another request. A rejected or blocked first page stops here.
        deferred = len(urls) == 2 and (self._public_page or query.min_rating is None)
        responses = send([0] if deferred else list(range(len(urls))))
        lost = [i for i, r in enumerate(responses) if _transient(r)]
        blocked = any(is_rate_limited_response(response) for response in responses)
        if lost and not blocked:
            # One replay on a fresh session; a second transport failure is final (the
            # hotel loop does not retry it).
            self.reset()
            client = self._ensure_client()
            for i, again in zip(
                lost,
                send(lost),
                strict=True,
            ):
                responses[i] = again
        blocked_response = next(
            (r for r in responses if r.request_sent and is_rate_limited_response(r)), None
        ) or next((r for r in responses if is_rate_limited_response(r)), None)
        if blocked_response is not None and responses[0].stopped and not responses[0].request_sent:
            responses[0] = replace(responses[0], status=0, retry_until=blocked_response.retry_until)
        if blocked_response is not None and (
            _transient(responses[0])
            or (responses[0].status in {403, 503} and not is_rate_limited_response(responses[0]))
        ):
            decode(blocked_response, blocked_response.url)
        try:
            first = decode(responses[0], urls[0])
        except EmptyHotelResults:
            if deferred:
                checkpoint()
                responses.extend(send([1]))
            if len(responses) < 2:
                raise
            # A price-page miss cannot prove the relevance page empty.
            first = decode(responses[1], urls[1])
            responses = responses[:1]
            urls = urls[:1]
        else:
            if deferred:
                try:
                    checkpoint()
                    responses.extend(send([1]))
                except SearchDeadline:
                    note_cut()
                    urls = urls[:1]
                except Exception as exc:
                    responses.append(
                        SweepHttpResponse(SWEEP_TRANSPORT_STATUS, type(exc).__name__, urls[1])
                    )
        cards = list(first.cards[:limit])
        page_errors = []
        for extra_url, response in zip(urls[1:], responses[1:], strict=True):
            try:
                extra = decode(response, extra_url)
                if (
                    first.resolved_place
                    and extra.resolved_place
                    and first.resolved_place != extra.resolved_place
                ):
                    raise HotelsParseMiss("Google resolved the second page to a different place.")
                cards.extend(extra.cards[:limit])
            except SearchDeadline:
                note_cut()
                continue
            except SweepTransportError as exc:
                page_errors.append(
                    SearchError(
                        code=SearchErrorCode.FETCH_FAILED, message=str(exc), timeout=exc.timeout
                    )
                )
            except HotelsBlocked as exc:
                page_errors.append(_widening_block(exc))
            except HotelsParseMiss as exc:
                page_errors.append(SearchError(code=SearchErrorCode.MARKUP_DRIFT, message=str(exc)))
            except HotelsRejected as exc:
                page_errors.append(SearchError(code=SearchErrorCode.REJECTED, message=str(exc)))
            except EmptyHotelResults:
                continue
        params = hotel_navigation_params(query, currency=self._currency, html_lang=self._html_lang)
        return HotelPage(
            cards=tuple(
                replace(card, link=f"{card.link}?{params}", link_context="stay")
                if card.link
                else card
                for card in cards
            ),
            page_errors=tuple(page_errors),
            resolved_place=first.resolved_place,
            place_bounds=first.place_bounds,
        )

    @staticmethod
    def _page(
        response: SweepHttpResponse, url: str, stay: tuple[HotelQuery, str] | None = None
    ) -> HotelPage:
        if response.deadline:
            raise SearchDeadline()
        advice = response.rate_limit
        if response.stopped and response.status == 0:
            raise HotelsBlocked(
                response.rate_limit or response.text,
                rate_limited=True,
                retry_until=response.retry_until,
            )
        if response.status < 400 and is_rate_limited_response(response):
            raise HotelsBlocked(
                advice or PAUSE_MESSAGE,
                rate_limited=True,
                retry_until=response.retry_until,
            )
        if advice and response.status < 400:
            # A data-less RPC status 13 envelope: the cooldown is already recorded.
            raise HotelsBlocked(advice, rate_limited=True, retry_until=response.retry_until)
        if response.status == SWEEP_TRANSPORT_STATUS:
            raise SweepTransportError(
                f"Google Hotels request failed before any response: {response.text}",
                timeout="timeout" in response.text.partition(":")[0].casefold(),
            )
        if response.status == 429 and advice:
            message = advice if advice.startswith(NOT_SENT) else f"Google Hotels HTTP 429. {advice}"
            raise HotelsBlocked(message, rate_limited=True, retry_until=response.retry_until)
        if _is_consent_interstitial(response.url):
            # The cookie page answers 200 and holds no hotels. It is not a layout change.
            raise HotelsBlocked("Google asked to accept or reject cookies before searching.")
        if response.status in {403, 429, 503} or _looks_blocked(f"{response.text} {response.url}"):
            # A multiplexed job never sent because a sibling was 429'd carries the
            # status but no advice; it is still a rate limit, not a content block.
            raise HotelsBlocked(
                f"Google Hotels HTTP {response.status} from {url}",
                rate_limited=response.status == 429,
                retry_until=response.retry_until if response.status == 429 else None,
            )
        if _server_error(response.status):
            raise SweepTransportError(f"Google Hotels HTTP {response.status} from {url}")
        if response.status >= 400:
            raise HotelsParseMiss(f"hotel HTTP {response.status}")
        if stay is not None:
            return parse_public_stay(response.text, *stay)
        return parse_hotels_page(response.text)

    def reset(self) -> None:
        if self._injected_client is None:
            reset_shared_chrome_sweep_client()

    def close(self) -> None:
        return None

    def _ensure_client(self) -> SweepHttpClient:
        if self._injected_client is not None:
            return self._injected_client
        self._cooldown, paused = cooldown_client(self._cooldown)
        return paused or shared_chrome_sweep_client()
