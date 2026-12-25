"""Regression coverage for creating, editing and tracking ads through the panel."""

import json

from sqlalchemy import select

from app.db.session import session_scope
from app.integrations.telegram_ads import TelegramAdsClient, TelegramAdsError
from app.models import Job
from app.services import sync
from tests.conftest import make_account
from tests.test_v21 import A, _drain, _id, _items, _setup

TEXT = "آگهی جدید با متن فارسی"
FORM = {"kind": "channel", "username": "@newchannel", "text": TEXT, "budget": 1, "cpm": 0.45, "title": "campaign"}


async def test_new_draft_can_repeat_a_campaign_but_retry_cannot_charge_twice(api, tg_mock):
    await _setup(api, tg_mock)

    async def send(draft):
        r = await api.post(f"{A}/ads", data={"payload": json.dumps({**FORM, "request_id": draft})})
        assert r.status_code == 201, r.text
        return r.json()["ad_id"]

    first = await send("draft-0001")
    await api.patch(f"{A}/ads/{first}", json={"note": "saved"})
    assert await send("draft-0001") == first
    assert (await api.get(f"{A}/ads/{first}")).json()["ad"]["note"] == "saved"
    assert await send("draft-0002") != first
    assert tg_mock.accounts["a"]["account"]["remaining_budget"] == 8


async def test_bad_form_is_a_validation_error(api):
    await make_account(api)
    r = await api.post(f"{A}/ads", data={"payload": json.dumps({**FORM, "title": "x" * 121})})
    assert r.status_code == 422 and "عنوان" in r.json()["detail"]


async def test_probe_does_not_lock_other_ads_or_accounts(api, tg_mock):
    await _setup(api, tg_mock)
    tg_mock.ignores_edits = True
    body = {"ad_id": 3, "text": TEXT, "confirm": True}
    assert (await api.post(f"{A}/bulk/edit-probe", json=body)).json()["result"] == "none"
    tg_mock.ignores_edits = False
    revised = await api.patch(f"{A}/ads/3", json={"text": TEXT + " اصلاح‌شده"})
    assert revised.status_code == 200, revised.text
    await make_account(api, slug="other", token="mocktoken-b", bot_key=None)
    caps = (await api.get("/api/v1/accounts/other/bulk/capabilities")).json()
    assert caps["edit_format"] == "unknown" and caps["edit_probe"] is None
    r = await api.patch(f"{A}/ads/4", json={"text": TEXT})
    assert r.status_code == 200 and tg_mock.accounts["a"]["ads"][4]["text"] == TEXT


async def test_ignored_json_is_retried_as_form_without_a_manual_probe(api, tg_mock):
    await _setup(api, tg_mock)
    tg_mock.ignored_formats = {"json"}
    r = await api.patch(f"{A}/ads/3", json={"text": TEXT})
    assert r.status_code == 200, r.text
    assert tg_mock.accounts["a"]["ads"][3]["text"] == TEXT
    assert tg_mock.accounts["a"]["ads"][3]["status"] == "in_review"


async def test_probe_sends_pending_budgetless_edit_and_preserves_format(api, tg_mock):
    await _setup(api, tg_mock)
    tg_mock.edits_wait_for_review = True
    body = {"ad_id": 11, "text": TEXT, "confirm": True}
    assert (await api.post(f"{A}/bulk/edit-probe", json=body)).json()["result"] == "pending"
    assert tg_mock.accounts["a"]["ads"][11]["status"] == "in_review"
    tg_mock.edits_wait_for_review = False
    tg_mock.ignored_formats = {"json"}
    await api.post(f"{A}/bulk/edit-probe", json={**body, "ad_id": 3})
    assert (await api.post(f"{A}/bulk/capabilities/probe")).json()["edit_format"] == "form"


async def test_review_refusal_on_create_is_visible_and_keeps_old_ad(api, tg_mock, monkeypatch):
    await _setup(api, tg_mock)
    create = TelegramAdsClient.create_ad

    async def ready(self, *args, **kwargs):
        raw = await create(self, *args, **kwargs)
        return {**raw, "status": "ready_for_review", "remaining_budget": 0}

    async def refused(self, ad_id):
        raise TelegramAdsError("submitAdForReview", "REVIEW_REFUSED")

    monkeypatch.setattr(TelegramAdsClient, "create_ad", ready)
    monkeypatch.setattr(TelegramAdsClient, "submit_for_review", refused)
    r = await api.post(f"{A}/ads", data={"payload": json.dumps({**FORM, "replace_ad_id": 3})})
    assert r.status_code == 201 and "REVIEW_REFUSED" in r.json()["warning"]
    ad = (await api.get(f"{A}/ads/{r.json()['ad_id']}")).json()["ad"]
    assert ad["status"] == "ready_for_review" and ad["remaining"] == 0
    async with session_scope() as s:
        assert not (await s.execute(select(Job).where(Job.ad_id == 3))).scalars().all()


async def test_review_still_ready_after_success_is_not_reported_done(api, tg_mock, monkeypatch):
    await _setup(api, tg_mock)
    tg_mock.set_ad("a", 11, status="ready_for_review")
    await sync.run(await _id(), "fast")

    async def ignored(self, ad_id):
        return tg_mock.accounts["a"]["ads"][ad_id]

    monkeypatch.setattr(TelegramAdsClient, "submit_for_review", ignored)
    for _ in range(2):
        await api.post(f"{A}/ads/11/actions", json={"action": "submit_review"})
    await _drain()
    jobs = (await api.get(f"{A}/ads/11")).json()["jobs"]
    assert len(jobs) == 1 and jobs[0]["status"] == "failed"


async def test_bulk_review_refusal_does_not_leave_item_waiting_forever(api, tg_mock, monkeypatch):
    await _setup(api, tg_mock)

    async def refused(self, ad_id):
        raise TelegramAdsError("submitAdForReview", "REVIEW_REFUSED")

    monkeypatch.setattr(TelegramAdsClient, "submit_for_review", refused)
    body = {"kind": "content", "ad_ids": [11], "mode": "inplace", "text": TEXT, "confirm": True}
    op = (await api.post(f"{A}/bulk", json=body)).json()
    await _drain()
    (item,) = await _items(op["id"])
    assert item.status == "failed" and "REVIEW_REFUSED" in item.error


async def test_dashboard_separates_ready_review_and_declined_and_clears_stale_reason(api, tg_mock):
    await _setup(api, tg_mock)
    tg_mock.set_ad("a", 3, status="ready_for_review")
    tg_mock.set_ad("a", 4, status="declined", decline_reason="Needs changes")
    tg_mock.set_ad("a", 5, status="in_review", decline_reason={"text": "obsolete"})
    await sync.run(await _id(), "fast")
    counts = (await api.get(f"{A}/dashboard")).json()["summary"]["counts"]
    for name, status in (("ready", "ready_for_review"), ("review", "in_review"), ("declined", "declined")):
        assert counts[name] == sum(a["status"] == status for a in tg_mock.accounts["a"]["ads"].values())
    assert (await api.get(f"{A}/ads/4")).json()["ad"]["decline_reason"] == "Needs changes"
    assert not (await api.get(f"{A}/ads/5")).json()["ad"]["decline_reason"]
    await api.patch(f"{A}/ads/4", json={"text": TEXT})
    assert not (await api.get(f"{A}/ads/4")).json()["ad"]["decline_reason"]


async def test_direct_replacement_waits_for_review(api, tg_mock):
    await _setup(api, tg_mock)
    original = tg_mock.accounts["a"]["ads"][3]
    for decision in ("decline", "approve"):
        form = {**FORM, "title": decision, "replace_ad_id": 3}
        r = await api.post(f"{A}/ads", data={"payload": json.dumps(form)})
        assert r.status_code == 201, r.text
        await _drain()
        assert not original.get("is_paused")
        tg_mock.review("a", r.json()["ad_id"], decision)
        await sync.run(await _id(), "fast")
        await _drain()
        assert bool(original.get("is_paused")) == (decision == "approve")


async def test_interrupted_review_resumes_without_replaying_payment(api, tg_mock):
    from app.services import actions

    await _setup(api, tg_mock)
    tg_mock.set_ad("a", 11, status="ready_for_review")
    await sync.run(await _id(), "fast")
    await api.post(f"{A}/ads/11/actions", json={"action": "submit_review"})
    await api.post(f"{A}/ads/3/actions", json={"action": "topup", "amount": 1})
    async with session_scope() as s:
        for job in (await s.execute(select(Job))).scalars():
            job.status = "running"
    await actions.recover_interrupted()
    await _drain()
    assert tg_mock.accounts["a"]["ads"][11]["status"] == "in_review"
    assert not any(method == "increaseAdBudget" for _, method in tg_mock.calls)
    assert (await api.get(f"{A}/ads/3")).json()["jobs"][0]["status"] == "failed"


def test_malformed_link_does_not_interrupt_rule_checks():
    from app.services import guidelines

    check = guidelines.check("نمونه https://[invalid", promote_url="https://t.me/testbot")
    assert "link_mismatch" in [i["code"] for i in check["issues"]]


async def test_direct_edit_is_checked_again_when_moderation_ends(api, tg_mock):
    await _setup(api, tg_mock)
    tg_mock.edits_wait_for_review = True
    tg_mock.drops_pending = True
    r = await api.patch(f"{A}/ads/3", json={"text": TEXT})
    assert r.json()["status"] == "in_review"
    tg_mock.review("a")
    await sync.run(await _id(), "fast")
    job = (await api.get(f"{A}/ads/3")).json()["jobs"][0]
    assert job["status"] == "failed" and "اعمال نکرد" in job["result"]


async def test_photo_retry_after_spending_last_unit_returns_same_ad(api, tg_mock):
    await _setup(api, tg_mock, balance=1)
    form = {**FORM, "request_id": "retry-photo"}
    ids = []
    for _ in range(2):
        response = await api.post(
            f"{A}/ads", data={"payload": json.dumps(form)}, files={"photo": ("p.jpg", b"\xff\xd8fake", "image/jpeg")}
        )
        assert response.status_code == 201, response.text
        ids.append(response.json()["ad_id"])
    assert ids[0] == ids[1]
    assert sum(method == "createAd" for _, method in tg_mock.calls) == 1


async def test_stale_list_does_not_undo_a_concurrent_edit_or_hide_a_new_ad(api, tg_mock, monkeypatch):
    from copy import deepcopy

    await _setup(api, tg_mock)
    fetch = TelegramAdsClient.ads
    created = []

    async def stale(self):
        before = deepcopy(await fetch(self))
        assert (await api.patch(f"{A}/ads/3", json={"text": TEXT})).status_code == 200
        new = await api.post(f"{A}/ads", data={"payload": json.dumps(FORM)})
        created.append(new.json()["ad_id"])
        return before

    monkeypatch.setattr(TelegramAdsClient, "ads", stale)
    await sync.run(await _id(), "fast")
    for ad_id in (3, created[0]):
        ad = (await api.get(f"{A}/ads/{ad_id}")).json()["ad"]
        assert ad["text"] == TEXT and ad["status"] == "in_review"


async def test_lost_paid_creation_is_replayed_even_when_balance_is_empty(api, tg_mock, monkeypatch):
    await _setup(api, tg_mock, balance=1)
    body = {"kind": "content", "ad_ids": [3], "mode": "replace", "text": TEXT, "confirm": True}
    op = (await api.post(f"{A}/bulk", json=body)).json()
    create = TelegramAdsClient.create_ad
    keys = []

    async def lost_once(self, key, **params):
        keys.append(key)
        result = await create(self, key, **params)
        if len(keys) == 1:
            raise TelegramAdsError("createAd", "network: response lost")
        return result

    monkeypatch.setattr(TelegramAdsClient, "create_ad", lost_once)
    await _drain()
    assert len(keys) == 2 and keys[0] == keys[1]
    assert (await _items(op["id"]))[0].new_ad_id


async def test_review_retries_show_unsent_until_telegram_accepts(api, tg_mock, monkeypatch):
    from app.services import actions

    await _setup(api, tg_mock)
    original = TelegramAdsClient.submit_for_review

    async def refused(self, ad_id):
        raise TelegramAdsError("submitAdForReview", "REVIEW_REFUSED")

    monkeypatch.setattr(TelegramAdsClient, "submit_for_review", refused)
    body = {"kind": "content", "ad_ids": [11], "mode": "inplace", "text": TEXT, "confirm": True}
    op = (await api.post(f"{A}/bulk", json=body)).json()
    await actions.process_due()
    (item,) = await _items(op["id"])
    assert item.status == "ready_for_review"
    monkeypatch.setattr(TelegramAdsClient, "submit_for_review", original)
    await _drain()
    (item,) = await _items(op["id"])
    assert item.status == "in_review" and not item.error


async def test_limits_cannot_freeze_the_bulk_queue(api):
    await make_account(api)
    for field in ("bulk_batch_size", "bulk_max_in_review"):
        assert (await api.patch(A, json={"settings": {field: 0}})).status_code == 400
    assert (await api.patch(A, json={"settings": {"bulk_batch_interval_seconds": 0}})).status_code == 200


async def test_first_wave_uses_the_balance_seen_at_confirmation(api, tg_mock):
    await _setup(api, tg_mock, balance=0)
    tg_mock.set_balance("a", 3)
    body = {"kind": "content", "ad_ids": [3, 4], "mode": "replace", "text": TEXT, "confirm": True}
    response = await api.post(f"{A}/bulk", json=body)
    assert response.status_code == 201, response.text
    assert response.json()["counts"] == {"submitted": 2}
