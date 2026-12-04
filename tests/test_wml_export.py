"""Orders -> WML CRM export: payload building, batch picking, sending, API client."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests

from app.services import wml_export
from app.services.notion import NotionModel, NotionOrder
from app.services.wml_api import WmlApi, WmlApiError

MODEL = NotionModel(page_id="m-1", title="ТВИКСИ", project="КИЕВ")
TANGO = NotionModel(page_id="m-2", title="Танго 8", project="TANGO")
TANGO_NO_PROJECT = NotionModel(page_id="m-3", title="ТАНГО 75", project=None)


def _order(**kw):
    base = dict(page_id="o1", title="ТВИКСИ | custom 1/1", model_id="m1", order_type="custom",
                in_date="2026-09-18", status="Open", count=1)
    base.update(kw)
    return NotionOrder(**base)


# ---------- payload ----------

def test_payload_open_order_has_no_out():
    payload, reason = wml_export.order_payload(_order(), MODEL)
    assert reason is None
    assert payload == {"profile": "ТВИКСИ", "title": "ТВИКСИ | custom 1/1", "in": "2026-09-18", "type": "custom", "count": 1}


def test_payload_closed_by_out_even_if_status_open():
    payload, _ = wml_export.order_payload(
        _order(order_type="short", count=3, out_date="2026-09-25", received=3, status="Open"), MODEL)
    assert payload["type"] == "short" and payload["out"] == "2026-09-25" and payload["received"] == 3


@pytest.mark.parametrize("order,model,reason", [
    (_order(), None, "нет модели"),
    (_order(), TANGO, "Tango"),
    (_order(), TANGO_NO_PROJECT, "Tango"),
    (_order(status="Canceled"), MODEL, "отменён"),
    (_order(order_type="mystery"), MODEL, "тип «mystery»"),
    (_order(in_date=None), MODEL, "нет даты in"),
])
def test_payload_skips(order, model, reason):
    assert wml_export.order_payload(order, model) == (None, reason)


def test_all_order_types_sent_by_name():
    for t in ("ad request", "custom", "short", "call", "verif reddit"):
        assert wml_export.order_payload(_order(order_type=t), MODEL)[0]["type"] == t


# ---------- picking ----------

@pytest.mark.asyncio
async def test_pick_latest_unsent_exportable_orders():
    notion = AsyncMock()
    notion.query_all_models.return_value = [MODEL, TANGO]
    notion.query_orders_in_month.return_value = [
        _order(page_id="old", in_date="2026-09-01"),
        _order(page_id="new", in_date="2026-09-25"),
        _order(page_id="mid", in_date="2026-09-10"),
        _order(page_id="sent", in_date="2026-09-26", wml_id=7),
        _order(page_id="tango", in_date="2026-09-26", model_id="m2"),
    ]
    batch = await wml_export.pick_month_orders(SimpleNamespace(db_orders="o", db_models="m"), notion, "2026-09", 2)
    assert [o.page_id for o, _ in batch.items] == ["new", "mid"]   # latest first, limit 2
    assert batch.already_sent == 1
    assert batch.skipped == {"Tango": 1}


# ---------- sending ----------

@pytest.mark.asyncio
async def test_send_stores_crm_id_and_continues_after_error(monkeypatch):
    monkeypatch.setattr(wml_export, "_SEND_INTERVAL_SECONDS", 0)
    api = MagicMock()
    api.create_order.side_effect = [{"id": 11}, WmlApiError("profile not found"), {"id": 13}]
    notion = AsyncMock()
    items = [(_order(page_id=p), {"title": p}) for p in ("a", "b", "c")]

    sent, errors = await wml_export.send_orders(api, notion, items)

    assert sent == 2 and len(errors) == 1 and "profile not found" in errors[0]
    notion.set_order_wml_id.assert_any_await("a", 11)
    notion.set_order_wml_id.assert_any_await("c", 13)
    assert notion.set_order_wml_id.await_count == 2


# ---------- API client ----------

def _resp(status, data):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = data
    return r


def test_api_logs_in_once_and_retries_on_401():
    session = MagicMock()
    session.post.side_effect = [_resp(200, {"success": True, "token": "t1"}),
                                _resp(200, {"success": True, "token": "t2"})]
    session.request.side_effect = [_resp(401, {"success": False}),
                                   _resp(200, {"success": True, "id": 5})]
    api = WmlApi("u", "p", session=session)

    assert api.create_order({"title": "x"})["id"] == 5
    assert session.post.call_count == 2  # initial login + re-login after 401
    assert session.request.call_args.kwargs["headers"]["Authorization"] == "Bearer t2"


def test_api_raises_on_business_error():
    session = MagicMock()
    session.post.return_value = _resp(200, {"success": True, "token": "t"})
    session.request.return_value = _resp(422, {"success": False, "error": "bad type"})
    with pytest.raises(WmlApiError, match="bad type"):
        WmlApi("u", "p", session=session).upsert_files({"profile": "X"})


def _timeouting_session(*results):
    session = MagicMock()
    session.post.return_value = _resp(200, {"success": True, "token": "t"})
    session.request.side_effect = list(results)
    return session


def test_idempotent_calls_retry_once_on_timeout():
    session = _timeouting_session(requests.ReadTimeout(), _resp(200, {"success": True}))
    assert WmlApi("u", "p", session=session).upsert_files({"profile": "X"})["success"]
    assert session.request.call_count == 2

    session = _timeouting_session(requests.ConnectionError(), _resp(200, {"success": True}))
    assert WmlApi("u", "p", session=session).update_order(5, {"status": "active"})["success"]
    assert session.request.call_count == 2


def test_timeout_raised_after_second_attempt():
    session = _timeouting_session(requests.ReadTimeout(), requests.ReadTimeout())
    with pytest.raises(requests.ReadTimeout):
        WmlApi("u", "p", session=session).upsert_files({"profile": "X"})
    assert session.request.call_count == 2


def test_create_order_never_retried_on_timeout():
    """A timed-out create may already have been applied — a retry would duplicate the order."""
    session = _timeouting_session(requests.ReadTimeout(), _resp(200, {"success": True, "id": 1}))
    with pytest.raises(requests.ReadTimeout):
        WmlApi("u", "p", session=session).create_order({"title": "x"})
    assert session.request.call_count == 1


def test_second_401_is_an_error():
    session = _timeouting_session(_resp(401, {}), _resp(401, {}))
    with pytest.raises(WmlApiError, match="unauthorized"):
        WmlApi("u", "p", session=session).update_order(5, {})
    assert session.request.call_count == 2


def test_call_uses_long_timeout():
    session = _timeouting_session(_resp(200, {"success": True}))
    WmlApi("u", "p", session=session).upsert_files({"profile": "X"})
    assert session.request.call_args.kwargs["timeout"] == 60


def test_login_retries_once_on_timeout_then_succeeds():
    session = MagicMock()
    session.post.side_effect = [requests.ReadTimeout(), _resp(200, {"success": True, "token": "t"})]
    session.request.return_value = _resp(200, {"success": True, "id": 7})
    api = WmlApi("u", "p", session=session)

    assert api.create_order({"title": "x"})["id"] == 7  # the order itself was sent once, after the login retry
    assert session.post.call_count == 2 and session.request.call_count == 1
    assert session.post.call_args.kwargs["timeout"] == 60


def test_login_gives_up_after_two_timeouts_without_sending_the_order():
    session = MagicMock()
    session.post.side_effect = [requests.ReadTimeout(), requests.ReadTimeout()]
    with pytest.raises(requests.ReadTimeout):
        WmlApi("u", "p", session=session).create_order({"title": "x"})
    session.request.assert_not_called()  # nothing reached the CRM, so no duplicate is possible


# ---------- monthly file counts ----------

from app.services.notion import NotionAccounting  # noqa: E402


def _acc(**kw):
    base = dict(page_id="a1", title="ТВИКСИ сентябрь 2026", model_id="m1", status="work",
                of_files=29, reddit_files=60, twitter_files=11, fansly_files=10, request_files=2, social_files=3)
    base.update(kw)
    return NotionAccounting(**base)


def test_files_month_majority_whole_words_and_fallback():
    records = [
        _acc(title="МАЙЯ сентябрь 2026"),          # "май" inside a name must not count as May
        _acc(title="X сентябрь 2026"),
        _acc(title="Y октябрь 2026"),
        _acc(title="Z апрель 2026", status="stop"),  # non-work pages don't vote
        _acc(title="W август 2026", status="new"),
        _acc(title=""),
    ]
    assert wml_export.files_month(records, "2026-10") == "2026-09"
    assert wml_export.files_month([_acc(title="")], "2026-10") == "2026-10"


def test_files_payload_folds_social_into_request_and_uses_formula_total():
    payload, reason = wml_export.files_payload(_acc(total=115.0), MODEL, "2026-09")
    assert reason is None
    assert payload == {"profile": "ТВИКСИ", "month": "2026-09", "of": 29, "reddit": 60, "twitter": 11,
                       "fansly": 10, "request": 5, "total": 115}


def test_files_payload_total_falls_back_to_sum():
    payload, _ = wml_export.files_payload(_acc(total=None), MODEL, "2026-09")
    assert payload["total"] == 29 + 60 + 11 + 10 + 5


@pytest.mark.parametrize("record,model,reason", [
    (_acc(), None, "нет модели"),
    (_acc(), TANGO, "Tango"),
    (_acc(), TANGO_NO_PROJECT, "Tango"),
    (_acc(content=["Tango"]), MODEL, "Tango"),
    (_acc(status="stop"), MODEL, "не work"),
    (_acc(status="new"), MODEL, "не work"),
    (_acc(status="inactive"), MODEL, "не work"),
    (_acc(status=None), MODEL, "не work"),
])
def test_files_payload_skips(record, model, reason):
    assert wml_export.files_payload(record, model, "2026-09") == (None, reason)


@pytest.mark.asyncio
async def test_pick_files_one_row_per_model_for_records_month():
    notion = AsyncMock()
    notion.query_all_models.return_value = [MODEL, TANGO]
    notion.query_all_accounting.return_value = [
        _acc(page_id="a1", title="ТВИКСИ сентябрь 2026"),
        _acc(page_id="a2", title="", model_id="m2", content=["Tango"]),
    ]
    batch = await wml_export.pick_files(SimpleNamespace(db_accounting="a", db_models="m"), notion, "2026-10")
    assert batch.month == "2026-09"
    assert [p["profile"] for _, p in batch.items] == ["ТВИКСИ"]
    assert batch.skipped == {"Tango": 1}


@pytest.mark.asyncio
async def test_pick_files_skips_record_left_in_the_previous_month_after_close():
    """A `work` record not yet renamed/zeroed keeps last month's title and numbers: not sent as the new month."""
    other = NotionModel(page_id="m-3", title="ГРАНАДА", project="КИЕВ")
    notion = AsyncMock()
    notion.query_all_models.return_value = [MODEL, other]
    notion.query_all_accounting.return_value = [
        _acc(page_id="a1", title="ТВИКСИ октябрь 2026", of_files=0, reddit_files=0, twitter_files=0,
             fansly_files=0, request_files=0, social_files=0),
        _acc(page_id="a3", title="ГРАНАДА сентябрь 2026", model_id="m-3", status="work"),
    ]
    batch = await wml_export.pick_files(SimpleNamespace(db_accounting="a", db_models="m"), notion, "2026-10")
    assert batch.month == "2026-10"
    assert [p["profile"] for _, p in batch.items] == ["ТВИКСИ"]  # ГРАНАДА's September numbers are not sent as October
    assert batch.skipped == {"другой месяц": 1}


def test_title_month():
    assert wml_export.title_month("ГРАНАДА сентябрь 2026") == "2026-09"
    assert wml_export.title_month("МАЙЯ") is None
    assert wml_export.title_month("ФЕВРАЛЬ октябрь 2026") == "2026-10"
    assert wml_export.title_month("") is None and wml_export.title_month(None) is None


@pytest.mark.asyncio
async def test_send_files_continues_after_error(monkeypatch):
    monkeypatch.setattr(wml_export, "_SEND_INTERVAL_SECONDS", 0)
    api = MagicMock()
    api.upsert_files.side_effect = [{"success": True}, WmlApiError("unknown profile")]
    sent, errors = await wml_export.send_files(api, [(None, {"profile": "A"}), (None, {"profile": "B"})])
    assert sent == 1 and errors == ["B: unknown profile"]


def test_top_keeps_biggest_by_total():
    from app.handlers.wml_export_cmd import _top
    batch = wml_export.FilesBatch(month="2026-09", items=[(None, {"total": t}) for t in (5, 50, 20, 0)])
    assert [p["total"] for _, p in _top(batch, 2).items] == [50, 20]
    assert len(_top(wml_export.FilesBatch(items=[(None, {"total": 1})]), 0).items) == 1


def test_crm_in_date_shifts_customs_one_day_never_past_out():
    """Owner pays customs by whole days: same/next day = $2, 2 days = $1. CRM pays same day = $2,
    next day = $1, so a custom's `in` goes to the CRM one day later (capped at `out`)."""
    f = wml_export.crm_in_date
    assert f("custom", "2026-10-05", "2026-10-05") == "2026-10-05"   # same day stays (capped)
    assert f("custom", "2026-10-05", "2026-10-06") == "2026-10-06"   # next day -> CRM sees same day ($2)
    assert f("custom", "2026-10-05", "2026-10-07") == "2026-10-06"   # 2 days -> CRM sees next day ($1)
    assert f("custom", "2026-10-31", "2026-11-02") == "2026-11-01"   # month boundary
    assert f("custom", "2026-10-05", "2026-10-08") == "2026-10-05"   # 3 days = $0 either way: real `in`
    assert f("custom", "2026-11-30", "2026-12-10") == "2026-11-30"   # long one stays in its month
    assert f("short", "2026-10-05", "2026-10-06") == "2026-10-05"    # only customs
    assert f("custom", "2026-10-05", None) == "2026-10-05"           # open order: nothing to shift
    assert f("custom", "2026-09-20", "2026-09-30") == "2026-09-20"   # September (already paid) untouched
