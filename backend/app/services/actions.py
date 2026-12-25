"""Every change on Telegram goes through this queue: logged, retried safely (idempotency keys)
and checked against the account's spending caps."""

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import crypto
from app.core.config import get_settings
from app.core.errors import AppError, NotFound
from app.core.logging import get_logger
from app.db.base import now_ts
from app.db.session import session_scope
from app.integrations.telegram_ads import TelegramAdsClient, TelegramAdsError
from app.models import Account, Ad, BulkItem, Job, Proposal
from app.services import budget, events
from app.services.accounts import settings_of
from app.services.sync import decline_reason, start_code_of

log = get_logger("actions")
MAX_ATTEMPTS = 4
JOB_LABEL = {
    "pause": "توقف",
    "resume": "فعال‌سازی",
    "withdraw": "برداشت بودجه",
    "topup": "شارژ",
    "transfer": "انتقال بودجه",
    "create_ad": "ساخت آگهی جایگزین",
    "edit_ad": "ویرایش آگهی",
    "delete_ad": "حذف آگهی",
    "submit_review": "ارسال برای بررسی",
    "check_review": "نتیجه‌ی بررسی تلگرام",
}
# Errors that will not change on a retry: the item fails at once instead of four attempts.
FINAL_ERRORS = (
    "NOT_ENOUGH_BUDGET",
    "BUDGET_TOO_LOW",
    "AD_TEXT_TOO_LONG",
    "CHANNEL_INVALID",
    "BOT_INVALID",
    "AD_ID_INVALID",
)


def enqueue(
    s: AsyncSession,
    acc: Account,
    kind: str,
    ad_id: int,
    amount: float | None = None,
    *,
    delay: int = 0,
    proposal_id: int | None = None,
    actor: str = "user",
    params: dict[str, Any] | None = None,
    bulk_item_id: int | None = None,
) -> Job:
    now = now_ts()
    job = Job(
        account_id=acc.id,
        kind=kind,
        ad_id=ad_id,
        amount=amount,
        run_at=now + delay,
        proposal_id=proposal_id,
        created_ts=now,
        idem_key=str(uuid.uuid4()),
        params=params or {},
        bulk_item_id=bulk_item_id,
    )
    s.add(job)
    events.log(
        s,
        f"queue_{kind}",
        account_id=acc.id,
        actor=actor,
        ad_id=ad_id,
        detail=f"{amount}" if amount is not None else "",
    )
    return job


def stop_and_withdraw(
    s: AsyncSession,
    acc: Account,
    ad_id: int,
    *,
    proposal_id: int | None = None,
    actor: str = "user",
    bulk_item_id: int | None = None,
) -> None:
    enqueue(s, acc, "pause", ad_id, proposal_id=proposal_id, actor=actor, bulk_item_id=bulk_item_id)
    enqueue(
        s,
        acc,
        "withdraw",
        ad_id,
        delay=get_settings().withdraw_delay_seconds,
        proposal_id=proposal_id,
        actor=actor,
        bulk_item_id=bulk_item_id,
    )


async def topups_last_24h(s: AsyncSession, acc: Account) -> float:
    r = (
        await s.execute(
            select(func.sum(Job.amount)).where(
                Job.account_id == acc.id,
                # Only new money put on ads. Moving a withdrawn budget to a replacement ("transfer") adds
                # nothing; initial budgets of replacements have their own cap (new_budget_last_24h).
                Job.kind == "topup",
                Job.status.in_(("queued", "running", "done")),
                Job.created_ts >= now_ts() - 86400,
            )
        )
    ).scalar_one()
    return float(r or 0)


async def new_budget_last_24h(s: AsyncSession, acc: Account) -> float:
    """Initial budgets of ads created by bulk replacements in the last 24 h (bulk_daily_new_budget_cap)."""
    r = (
        await s.execute(
            select(func.sum(Job.amount)).where(
                Job.account_id == acc.id,
                Job.kind == "create_ad",
                Job.status.in_(("queued", "running", "done")),
                Job.created_ts >= now_ts() - 86400,
            )
        )
    ).scalar_one()
    return float(r or 0)


async def reserved_new_budget(s: AsyncSession, acc: Account) -> float:
    """Initial budgets of replacements queued but not created yet: already spoken for in the balance."""
    r = (
        await s.execute(
            select(func.sum(Job.amount)).where(
                Job.account_id == acc.id, Job.kind == "create_ad", Job.status.in_(("queued", "running"))
            )
        )
    ).scalar_one()
    return float(r or 0)


async def check_topup(s: AsyncSession, acc: Account, amount: float) -> None:
    st = settings_of(acc)
    if amount <= 0:
        raise AppError("مبلغ شارژ باید بیشتر از صفر باشد.")
    if amount > st["topup_max_per_ad"] + 1e-9:
        raise AppError(f"سقف شارژ هر آگهی {st['topup_max_per_ad']} است.")
    used = await topups_last_24h(s, acc)
    if used + amount > st["topup_daily_cap"] + 1e-9:
        raise AppError(f"سقف شارژ روزانه {st['topup_daily_cap']} است و {used:.2f} در ۲۴ ساعت اخیر استفاده شده.")


async def ad_action(s: AsyncSession, acc: Account, ad_id: int, action: str, amount: float | None) -> str:
    ad = (await s.execute(select(Ad).where(Ad.account_id == acc.id, Ad.ad_id == ad_id))).scalar_one_or_none()
    if ad is None:
        raise NotFound("این آگهی پیدا نشد.")
    if acc.automation_paused and action != "pause":
        raise AppError("اقدام‌های این حساب متوقف است؛ فقط «توقف» اجرا می‌شود.", code="automation_paused")
    if action == "pause":
        enqueue(s, acc, "pause", ad_id)
        return "توقف در صف رفت."
    if action == "resume":
        enqueue(s, acc, "resume", ad_id)
        return "فعال‌سازی در صف رفت."
    if action == "withdraw":
        stop_and_withdraw(s, acc, ad_id)
        return (
            f"آگهی متوقف می‌شود و حدود {max(1, get_settings().withdraw_delay_seconds // 60)} دقیقه بعد بودجه‌اش برمی‌گردد."
        )
    if action == "submit_review":
        if ad.gone or ad.status != READY:
            raise AppError("این آگهی منتظر ارسال برای بررسی نیست.")
        if await s.scalar(
            select(Job.id).where(
                Job.account_id == acc.id,
                Job.ad_id == ad_id,
                Job.kind == "submit_review",
                Job.status.in_(("queued", "running")),
            )
        ):
            return "ارسال برای بررسی از قبل در صف است."
        enqueue(s, acc, "submit_review", ad_id)
        return "ارسال برای بررسی در صف رفت."
    if action == "topup":
        amt = round(float(amount or 0), 2)
        await check_topup(s, acc, amt)
        enqueue(s, acc, "topup", ad_id, amt)
        return f"شارژ {amt} در صف رفت."
    raise AppError("اقدام ناشناخته.")


async def submit_all_ready(s: AsyncSession, acc: Account) -> int:
    """Queue submitAdForReview for every ad Telegram keeps as "ready_for_review" (saved, never reviewed)."""
    if acc.automation_paused:
        raise AppError("اقدام‌های این حساب متوقف است.", code="automation_paused")
    ids = list(
        (
            await s.execute(
                select(Ad.ad_id).where(
                    Ad.account_id == acc.id, Ad.status == READY, Ad.archived.is_(False), Ad.gone.is_(False)
                )
            )
        ).scalars()
    )
    waiting = set(
        (
            await s.execute(
                select(Job.ad_id).where(
                    Job.account_id == acc.id, Job.kind == "submit_review", Job.status.in_(("queued", "running"))
                )
            )
        ).scalars()
    )
    for ad_id in ids:
        if ad_id not in waiting:
            enqueue(s, acc, "submit_review", ad_id)
    return len(ids)


async def approve(s: AsyncSession, acc: Account, proposal_id: int, actor: str = "user") -> str | None:
    p = await s.get(Proposal, proposal_id)
    if p is None or p.account_id != acc.id:
        raise NotFound("این پیشنهاد پیدا نشد.")
    if p.status != "pending":
        raise AppError("این پیشنهاد دیگر در انتظار نیست.")
    if acc.automation_paused:
        raise AppError("اقدام‌های این حساب متوقف است.", code="automation_paused")
    if p.kind in ("stop", "withdraw"):
        stop_and_withdraw(s, acc, p.ad_id, proposal_id=p.id, actor=actor)
        p.status = "approved"
    elif p.kind in ("topup", "refill"):
        await check_topup(s, acc, p.amount)
        enqueue(s, acc, "topup", p.ad_id, p.amount, proposal_id=p.id, actor=actor)
        p.status = "approved"
    elif p.kind == "replace":
        raise AppError("جایگزینی با پنجره‌ی «ساخت آگهی جایگزین» (متن تازه و تأیید پیش‌نمایش) انجام می‌شود.")
    else:  # refresh: done by creating a new ad in the same placement
        p.status = "done"
    p.decided_ts = now_ts()
    events.log(s, f"approve_{p.kind}", account_id=acc.id, actor=actor, ad_id=p.ad_id, detail=f"پیشنهاد {p.id}")
    return p.kind


async def reject(s: AsyncSession, acc: Account, proposal_id: int, actor: str = "user") -> None:
    p = await s.get(Proposal, proposal_id)
    if p is None or p.account_id != acc.id:
        raise NotFound("این پیشنهاد پیدا نشد.")
    if p.status == "pending":
        p.status, p.decided_ts = "rejected", now_ts()
        events.log(s, "reject", account_id=acc.id, actor=actor, ad_id=p.ad_id, detail=f"پیشنهاد {p.id}")


async def kill_switch(s: AsyncSession, acc: Account) -> int:
    ads = list(
        (
            await s.execute(
                select(Ad).where(
                    Ad.account_id == acc.id, Ad.gone.is_(False), Ad.status == "active", Ad.is_paused.is_(False)
                )
            )
        ).scalars()
    )
    for ad in ads:
        enqueue(s, acc, "pause", ad.ad_id)
    for p in (
        await s.execute(select(Proposal).where(Proposal.account_id == acc.id, Proposal.status == "pending"))
    ).scalars():
        p.status, p.decided_ts, p.result = "rejected", now_ts(), "توقف کامل"
    acc.automation_paused = True
    events.log(s, "kill_switch", account_id=acc.id, actor="user", level="warn", detail=f"{len(ads)} آگهی برای توقف")
    return len(ads)


# ---------------------------------------------------------------- worker


async def _bulk_failed(s: AsyncSession, job: Job, msg: str) -> None:
    """A failed create/edit ends its bulk item; failures of later steps are judged by bulk.advance()."""
    if not job.bulk_item_id or job.kind not in ("create_ad", "edit_ad"):
        return
    it = await s.get(BulkItem, job.bulk_item_id)
    if it is not None and it.status == "submitted":
        it.status, it.error, it.updated_ts = "failed", msg[:500], now_ts()


async def _finish(job_id: int, status: str, result: str, extra: dict[str, Any] | None = None) -> None:
    async with session_scope() as s:
        job = await s.get(Job, job_id)
        if job is None:
            return
        job.status, job.result = status, result[:500]
        if extra:
            job.params = {**(job.params or {}), **extra}
        if status == "failed":
            await _bulk_failed(s, job, result)
        if job.proposal_id:
            await s.flush()
            left = (
                await s.execute(
                    select(func.count(Job.id)).where(
                        Job.proposal_id == job.proposal_id, Job.status.in_(("queued", "running"))
                    )
                )
            ).scalar_one()
            failed = (
                await s.execute(
                    select(func.count(Job.id)).where(Job.proposal_id == job.proposal_id, Job.status == "failed")
                )
            ).scalar_one()
            if left == 0:
                p = await s.get(Proposal, job.proposal_id)
                if p is not None:
                    p.status, p.result = ("failed" if failed else "done"), result[:500]
        events.log(
            s,
            f"{job.kind}_{status}",
            account_id=job.account_id,
            actor="worker",
            ad_id=job.ad_id,
            detail=result,
            level="error" if status == "failed" else "info",
        )


def answered_error(e: TelegramAdsError) -> bool:
    """Telegram answered ok=false, so nothing was done: the retry needs a new idempotency key.

    Telegram stores the answer of a key once the method started executing and replays it for 24 hours, so
    reusing the key after e.g. AD_ACTIVE_RECENTLY would replay that refusal forever. After a network error
    or a non-JSON answer the first try may have gone through, and only the same key keeps it from running
    twice; a key still being processed is retried as it is.
    """
    err = e.error
    return not (err.startswith("network") or err.startswith("HTTP ") or err == "IDEMPOTENT_REQUEST_IN_PROGRESS")


async def _requeue(job_id: int, msg: str, delay: int, *, count_attempt: bool = True, new_key: bool = False) -> None:
    async with session_scope() as s:
        job = await s.get(Job, job_id)
        if job is None:
            return
        if count_attempt and job.attempts + 1 >= MAX_ATTEMPTS:
            job.status, job.result = "failed", msg[:500]
            events.log(
                s,
                f"{job.kind}_failed",
                account_id=job.account_id,
                actor="worker",
                ad_id=job.ad_id,
                detail=msg,
                level="error",
            )
            if job.proposal_id:
                p = await s.get(Proposal, job.proposal_id)
                if p is not None:
                    p.status, p.result = "failed", msg[:500]
            await _bulk_failed(s, job, msg)
            return
        job.status = "queued"
        job.attempts += 1 if count_attempt else 0
        job.run_at = now_ts() + delay
        job.result = msg[:500]
        if new_key:
            job.idem_key = str(uuid.uuid4())


READY = "ready_for_review"
PHOTO_NOT_CONFIRMED = "تلگرام تغییر عکس را تأیید نکرد؛ عکس آگهی را در ads.telegram.org بررسی کنید."
REVIEW_NOT_SENT = "آگهی ذخیره شد اما تلگرام ارسال برای بررسی را تأیید نکرد. وضعیت آگهی را دوباره بررسی کنید."


async def edit_content(c: TelegramAdsClient, ad_id: int, cap: dict[str, Any], **params: Any) -> Any:
    """editAd for text/link/photo, the way the edit probe found Telegram applies it (format; pause first)."""
    from app.services import bulk

    fmt = bulk.edit_format(cap)
    if cap.get("edit_pause") != "yes":
        raw = await c.edit_ad(ad_id, fmt=fmt, **params)
        # A successful write can echo the previous revision. Verify it before trying a different
        # encoding. Never resubmit an edit already in moderation or automatically pause an ad.
        if (
            not isinstance(raw, dict)
            or not raw.get("status")
            or (raw["status"] not in IN_REVIEW and unapplied(params, raw))
        ):
            current = (await c.ads_by_id([ad_id])).get(ad_id)
            if not current:
                raise TelegramAdsError("getAdsById", "AD_ID_INVALID")
            raw = current
            if (
                fmt == "json"
                and raw.get("status") == "active"
                and "photo_id" not in params
                and len(unapplied(params, raw)) == len(params)
                and params
            ):
                raw = await c.edit_ad(ad_id, fmt="form", **params)
        return raw
    cur = (await c.ads_by_id([ad_id])).get(ad_id) or {}
    running = cur.get("status") == "active" and not cur.get("is_paused")
    if running:
        await c.set_paused(ad_id, True)
    try:
        raw = await c.edit_ad(ad_id, fmt=fmt, **params)
    finally:
        if running:
            await c.set_paused(ad_id, False)
    return (await c.ads_by_id([ad_id])).get(ad_id) or raw


FIELD_LABEL = {"text": "متن", "promote_url": "لینک", "photo_id": "عکس"}


async def submit_if_ready(c: TelegramAdsClient, ad_id: int, raw: Any) -> tuple[Any, str]:
    """Send an ad Telegram left as "ready_for_review" to its moderators.

    Telegram submits a created or edited ad for review by itself only when the ad has budget; otherwise the
    change is saved but nobody reviews it and it never shows. Returns (ad, error message or "").
    """
    if not isinstance(raw, dict) or raw.get("status") != READY:
        return raw, ""
    try:
        sent: dict[str, Any] | None = await c.submit_for_review(ad_id)
        if not isinstance(sent, dict) or not sent.get("status") or sent["status"] == READY:
            sent = (await c.ads_by_id([ad_id])).get(ad_id)
        if not sent or not sent.get("status") or sent["status"] == READY:
            return raw, REVIEW_NOT_SENT
        return {**raw, **sent}, ""
    except TelegramAdsError as e:
        return raw, (
            f"تلگرام تغییر را ذخیره کرد ولی آگهی را برای بررسی نفرستاد ({e.friendly}). "
            "آگهی بی‌بودجه خودکار بررسی نمی‌شود؛ بعد از شارژ، «ارسال برای بررسی» را بزنید."
        )


def unapplied(sent: dict[str, Any], raw: Any) -> list[str]:
    """Fields Telegram answered "ok" to but did not store (compared with the Ad it returned)."""
    if not isinstance(raw, dict):
        return []
    out: list[str] = []
    for k in ("text", "promote_url"):
        if k in sent and str(raw.get(k) or "").strip() != str(sent[k] or "").strip():
            out.append(k)
    pic = raw.get("photo")
    if sent.get("photo_id") and isinstance(pic, dict) and str(pic.get("photo_id") or "") != str(sent["photo_id"]):
        out.append("photo_id")
    return out


IN_REVIEW = ("in_review", READY)


def _snippet(v: Any, n: int = 70) -> str:
    t = " ".join(str(v or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


def not_applied_message(fields: list[str], raw: Any = None, *, after_review: bool = False) -> str:
    """Says what Telegram kept, so a failure can be told apart from a normalised text."""
    names = "، ".join(FIELD_LABEL.get(f, f) for f in fields)
    got = raw if isinstance(raw, dict) else {}
    seen = []
    if "text" in fields and "text" in got:
        seen.append(f"متن فعلی در تلگرام: «{_snippet(got['text'])}»")
    if "promote_url" in fields and "promote_url" in got:
        seen.append(f"لینک فعلی: {got['promote_url']}")
    if got.get("status"):
        seen.append(f"وضعیت: {got['status']}")
    head = (
        f"تلگرام آگهی را تأیید کرد ولی {names} جدید را اعمال نکرد."
        if after_review
        else f"تلگرام درخواست را پذیرفت ولی {names} آگهی عوض نشد."
    )
    return head + (f" ({'؛ '.join(seen)})" if seen else "") + " دوباره امتحان کنید یا در ads.telegram.org ویرایش کنید."


def pending_message(fields: list[str]) -> str:
    names = "، ".join(FIELD_LABEL.get(f, f) for f in fields)
    return (
        f"آگهی به بررسی تلگرام رفت؛ تلگرام تا تأیید، {names} قبلی را نشان می‌دهد. "
        "بعد از تأیید دوباره چک می‌شود که تغییر اعمال شده باشد."
    )


async def track_review(s: AsyncSession, ad: Ad, expected: dict[str, Any], note: str, *, key: str = "") -> None:
    """Keep direct writes visible in the ad's history. Only fast sync resolves these read-only checks."""
    for old in await s.scalars(
        select(Job).where(
            Job.account_id == ad.account_id,
            Job.ad_id == ad.ad_id,
            Job.kind == "check_review",
            Job.status.in_(IN_REVIEW),
        )
    ):
        old.status, old.result = "cancelled", "ویرایش تازه‌تری ثبت شد."
    job = Job(
        account_id=ad.account_id,
        ad_id=ad.ad_id,
        kind="check_review",
        params=expected,
        created_ts=now_ts(),
        run_at=0,
        idem_key=key,
        result=note,
    )
    resolve_review(job, ad)
    s.add(job)


def resolve_review(job: Job, ad: Ad) -> None:
    if ad.gone:
        job.status, job.result = "failed", "آگهی در تلگرام پیدا نشد."
    elif ad.status in IN_REVIEW:
        if job.status == READY and ad.status == "in_review":
            job.result = ""
        job.status = ad.status
    elif ad.status == "declined":
        job.status, job.result = "declined", ad.decline_reason or "تلگرام دلیلی برای رد آگهی اعلام نکرد."
    elif ad.status == "active":
        raw = {"text": ad.text, "promote_url": ad.promote_url, "status": ad.status}
        missing = unapplied(job.params, raw)
        if missing:
            job.status, job.result = "failed", not_applied_message(missing, raw, after_review=True)
        else:
            job.status, job.result = "approved", "تلگرام آگهی را تأیید کرد."
    else:
        job.status, job.result = "done", f"وضعیت آگهی در تلگرام: {ad.status or 'نامشخص'}"


async def _refresh_ad(c: TelegramAdsClient, account_id: int, ad_id: int, kind: str | None = None) -> dict | None:
    ad = (await c.ads_by_id([ad_id])).get(ad_id)
    if ad:
        async with session_scope() as s:
            row = (
                await s.execute(select(Ad).where(Ad.account_id == account_id, Ad.ad_id == ad_id))
            ).scalar_one_or_none()
            if row is not None:
                row.status = str(ad.get("status") or row.status)
                row.decline_reason = decline_reason(ad)
                row.is_paused = bool(ad.get("is_paused"))
                budget.observe(s, row, float(ad.get("remaining_budget") or 0), now_ts(), actor="app", kind=kind)
                row.spent_budget = float(ad.get("spent_budget") or 0)
    return ad


async def _store_balance(c: TelegramAdsClient, account_id: int) -> None:
    """Keep the stored account balance current after a job moved money (bulk waves plan with it)."""
    acct = await c.account()
    async with session_scope() as s:
        a = await s.get(Account, account_id)
        if a is not None:
            a.remaining_budget = float(acct.get("remaining_budget") or 0)
            a.ads_budget = float(acct.get("ads_budget", a.ads_budget) or 0)


async def run_job(job: Job, c: TelegramAdsClient) -> None:
    kind, aid = job.kind, job.ad_id
    if kind in ("pause", "resume"):
        await c.set_paused(aid, kind == "pause")
        await _refresh_ad(c, job.account_id, aid)
        return await _finish(job.id, "done", "متوقف شد" if kind == "pause" else "دوباره فعال شد")
    if kind == "withdraw":
        ad = await _refresh_ad(c, job.account_id, aid)
        if not ad:
            return await _finish(job.id, "failed", "آگهی پیدا نشد")
        if not ad.get("is_paused") and ad.get("status") == "active":
            await c.set_paused(aid, True)
            return await _requeue(
                job.id, "آگهی هنوز فعال بود؛ متوقف شد و برداشت بعداً انجام می‌شود", get_settings().withdraw_delay_seconds
            )
        amount = c.amount(float(ad.get("remaining_budget") or 0))
        if amount <= 0:
            return await _finish(job.id, "done", "بودجه‌ای برای برداشت نبود", {"done_amount": 0})
        await c.withdraw(aid, amount, key=job.idem_key)
        await _refresh_ad(c, job.account_id, aid, "withdraw")
        await _store_balance(c, job.account_id)
        return await _finish(job.id, "done", f"{amount} به حساب برگشت", {"done_amount": amount})
    if kind in ("topup", "transfer"):
        acct = await c.account()
        amount = float(job.amount or 0)
        if not job.attempts and float(acct.get("remaining_budget") or 0) + 1e-9 < amount:
            async with session_scope() as s:
                waiting = (
                    await s.execute(
                        select(func.count(Job.id)).where(
                            Job.account_id == job.account_id,
                            Job.kind == "withdraw",
                            Job.status.in_(("queued", "running")),
                        )
                    )
                ).scalar_one()
            if waiting and job.created_ts > now_ts() - 3 * 3600:
                return await _requeue(
                    job.id,
                    "منتظر برگشت بودجه از آگهی‌های متوقف‌شده",
                    get_settings().withdraw_delay_seconds + 30,
                    count_attempt=False,
                )
            return await _finish(job.id, "failed", f"موجودی حساب ({acct.get('remaining_budget')}) کافی نیست")
        await c.topup(aid, amount, key=job.idem_key)
        ad = await _refresh_ad(c, job.account_id, aid, "topup")
        note = ""
        if isinstance(ad, dict) and ad.get("status") == READY:
            _, note = await submit_if_ready(c, aid, ad)
            await _refresh_ad(c, job.account_id, aid)
        await _store_balance(c, job.account_id)
        return await _finish(job.id, "done", f"{amount} شارژ شد. {note}".strip())
    if kind == "create_ad":
        return await _run_create(job, c)
    if kind == "edit_ad":
        return await _run_edit(job, c)
    if kind == "submit_review":
        ad = await _refresh_ad(c, job.account_id, aid)
        if not ad:
            return await _finish(job.id, "failed", "آگهی پیدا نشد")
        if ad.get("status") != READY:
            return await _finish(job.id, "done", f"آگهی دیگر منتظر ارسال نیست ({ad.get('status')})")
        await c.submit_for_review(aid)
        current = await _refresh_ad(c, job.account_id, aid)
        if not current or current.get("status") not in ("in_review", "active", "declined", "on_hold", "stopped"):
            return await _requeue(job.id, REVIEW_NOT_SENT, 60)
        return await _finish(job.id, "done", f"وضعیت آگهی در تلگرام: {current['status']}")
    if kind == "delete_ad":
        await c.delete_ad(aid)
        async with session_scope() as s:
            row = (
                await s.execute(select(Ad).where(Ad.account_id == job.account_id, Ad.ad_id == aid))
            ).scalar_one_or_none()
            if row is not None:
                row.archived, row.archived_ts = True, now_ts()
        return await _finish(job.id, "done", "آگهی قدیمی حذف شد")
    return await _finish(job.id, "failed", f"نوع ناشناخته: {kind}")


async def _run_create(job: Job, c: TelegramAdsClient) -> None:
    from app.services import bulk

    params = dict(job.params or {})
    if not params.pop("_copied", False) and job.ad_id:
        # The old ad's photo/video and settings, read once and saved on the job before createAd: a retry then
        # sends the very same parameters under its idempotency key (anything else is IDEMPOTENT_PARAM_MISMATCH).
        old = (await c.ads_by_id([job.ad_id])).get(job.ad_id) or {}
        params.update(bulk.copy_from_old(old, params, now_ts()))
        async with session_scope() as s:
            row = await s.get(Job, job.id)
            if row is not None:
                row.params = {**params, "_copied": True}
    acct = await c.account()
    # A lost response can mean Telegram already deducted this budget. Replay the same key
    # even with a depleted balance rather than putting the item in a new wave with a fresh key.
    if not job.attempts and float(acct.get("remaining_budget") or 0) + 1e-9 < float(params.get("initial_budget") or 0):
        # Not this ad's fault: it goes back to the queue and is sent with the next wave.
        async with session_scope() as s:
            it = await s.get(BulkItem, job.bulk_item_id) if job.bulk_item_id else None
            if it is not None and it.status == "submitted":
                it.status, it.updated_ts = "pending", now_ts()
            a = await s.get(Account, job.account_id)
            if a is not None:
                a.remaining_budget = float(acct.get("remaining_budget") or 0)
        return await _finish(
            job.id, "cancelled", f"موجودی حساب ({acct.get('remaining_budget')}) کافی نبود؛ آگهی به موج بعد رفت"
        )
    raw = await c.create_ad(job.idem_key, **params)
    raw, submit_error = await submit_if_ready(c, int(raw.get("ad_id") or 0), raw)
    # A failure reading the balance must never retry an already successful paid creation.
    try:
        await _store_balance(c, job.account_id)
    except TelegramAdsError:
        log.warning("Balance refresh deferred after createAd job %s", job.id)
    async with session_scope() as s:
        it = await s.get(BulkItem, job.bulk_item_id) if job.bulk_item_id else None
        if it is not None:
            ad = await bulk.store_created_ad(s, job.account_id, raw, params, it)
            it.new_ad_id = ad.ad_id
            it.status, it.updated_ts = "in_review", now_ts()
            if submit_error:
                it.error = submit_error
            events.log(
                s, "create_ad", account_id=job.account_id, actor="bulk", ad_id=ad.ad_id, detail=f"جایگزین {job.ad_id}"
            )
    return await _finish(job.id, "done", submit_error or f"آگهی {raw.get('ad_id')} ساخته شد ({raw.get('status')})")


async def _run_edit(job: Job, c: TelegramAdsClient) -> None:
    from app.services import bulk

    params = {k: v for k, v in (job.params or {}).items() if k in ("text", "promote_url", "photo_id")}
    photo = params.get("photo_id")
    async with session_scope() as s:
        cap = await bulk.capabilities(s, job.account_id)
    try:
        raw = await edit_content(c, job.ad_id, cap, **params)
    except TelegramAdsError as e:
        if photo and "PHOTO" in e.error.upper():
            async with session_scope() as s:
                await bulk.set_capability(s, job.account_id, "edit_photo", "no", f"editAd: {e.error}")
        raise
    raw, submit_error = await submit_if_ready(c, job.ad_id, raw)
    missing = unapplied({k: v for k, v in params.items() if k != "photo_id"}, raw)
    got: dict[str, Any] = raw if isinstance(raw, dict) else {}
    # Telegram may keep returning the approved version while the edit waits for review: checked again after
    # approval (bulk.py) instead of failing now. Only an ad that did not go to review failed for sure.
    pending = bool(missing) and got.get("status") in IN_REVIEW
    async with session_scope() as s:
        row = (
            await s.execute(select(Ad).where(Ad.account_id == job.account_id, Ad.ad_id == job.ad_id))
        ).scalar_one_or_none()
        it = await s.get(BulkItem, job.bulk_item_id) if job.bulk_item_id else None
        confirmed = False
        if photo:
            pic = got.get("photo")
            confirmed = isinstance(pic, dict) and str(pic.get("photo_id") or "") == str(photo)
            await bulk.set_capability(
                s, job.account_id, "edit_photo", "yes" if confirmed else "unknown", f"editAd on ad {job.ad_id}"
            )
            if it is not None:
                it.params = {**it.params, "photo_unconfirmed": not confirmed}
                if not confirmed:
                    it.error = PHOTO_NOT_CONFIRMED
        if row is not None:
            # What Telegram answered is the truth; our own values only when the answer leaves a field out.
            row.text = str(got.get("text", row.text) or "")
            row.promote_url = str(got.get("promote_url", row.promote_url) or "")
            row.start_code = start_code_of(row.promote_url)
            row.status = str(got.get("status") or "in_review")
            row.decline_reason = decline_reason(got)
            if photo and isinstance(got.get("photo"), dict):
                row.has_photo = True
        fail_msg = not_applied_message(missing, got) if missing and not pending else ""
        if photo and not confirmed and got.get("status") == "active":
            fail_msg = PHOTO_NOT_CONFIRMED
        if fail_msg:
            if it is not None:
                it.status, it.error, it.updated_ts = "failed", fail_msg, now_ts()
            events.log(
                s,
                "edit_ad_failed",
                account_id=job.account_id,
                actor="worker",
                ad_id=job.ad_id,
                detail=fail_msg,
                level="error",
            )
        elif it is not None:
            if row is not None:
                if it.params.get("tag_id"):
                    row.tag_id = it.params["tag_id"]
                if it.params.get("variant_id") and "text" in params:
                    row.variant_id = it.params["variant_id"]
            it.status, it.updated_ts = "in_review", now_ts()
            it.params = {**(it.params or {}), "expect": {k: params[k] for k in ("text", "promote_url") if k in params}}
            if submit_error:
                it.error = submit_error
            elif pending:
                it.error = pending_message(missing)
        if not fail_msg:
            events.log(
                s, "edit_ad", account_id=job.account_id, actor="bulk", ad_id=job.ad_id, detail=", ".join(sorted(params))
            )
    if fail_msg:
        return await _finish(job.id, "failed", fail_msg)
    if submit_error:
        return await _finish(job.id, "done", submit_error)
    if pending:
        return await _finish(job.id, "done", pending_message(missing))
    return await _finish(job.id, "done", "تغییر فرستاده شد؛ آگهی دوباره بررسی می‌شود")


async def recover_interrupted() -> None:
    """Single-worker startup: never leave a crashed job permanently 'running'.

    Review submission checks the current status before writing. Other interrupted jobs, including
    purchases, may already have succeeded and their idempotency keys may have expired.
    """
    async with session_scope() as s:
        interrupted = list((await s.execute(select(Job).where(Job.status == "running"))).scalars())
        failed = []
        for job in interrupted:
            if job.kind == "submit_review":
                job.status, job.run_at = "queued", now_ts()
            else:
                failed.append(job.id)
    for job_id in failed:
        await _finish(job_id, "failed", "اجرای کار قطع شد. پیش از تکرار، وضعیت آگهی و بودجه را در تلگرام بررسی کنید.")


async def process_due() -> int:
    now = now_ts()
    async with session_scope() as s:
        ids = list(await s.scalars(select(Job.id).where(Job.status == "queued", Job.run_at <= now).order_by(Job.id)))
    bulk_accounts: set[int] = set()
    claimed = 0
    for job_id in ids:
        # Claim just before dispatch. A stop or account pause during an earlier request must
        # still cancel the rest of the batch, and a restart only interrupts one request.
        async with session_scope() as s:
            job = await s.get(Job, job_id)
            if job is None or job.status != "queued":
                continue
            acc = await s.get(Account, job.account_id)
            if not acc or (acc.automation_paused and job.kind != "pause"):
                continue
            token = crypto.decrypt(acc.tg_token_enc) if acc.tg_token_enc else None
            currency = acc.currency or ""
            job.status = "running"
            claimed += 1
            await s.flush()
            s.expunge(job)
        if job.bulk_item_id:
            bulk_accounts.add(job.account_id)
        if not token:
            await _finish(job.id, "failed", "توکن Telegram Ads وارد نشده است")
            continue
        try:
            async with TelegramAdsClient(token, currency=currency) as c:
                await run_job(job, c)
        except TelegramAdsError as e:
            if job.bulk_item_id and job.kind in ("create_ad", "edit_ad", "delete_ad") and e.error in FINAL_ERRORS:
                await _finish(job.id, "failed", f"خطای تلگرام: {e.friendly}")
                continue
            delay = get_settings().withdraw_delay_seconds if job.kind == "withdraw" else 60
            # A read after a successful purchase can fail too. The key belongs to the write alone.
            write = {
                "create_ad": "createAd",
                "withdraw": "decreaseAdBudget",
                "topup": "increaseAdBudget",
                "transfer": "increaseAdBudget",
            }.get(job.kind)
            if e.error == "IDEMPOTENT_PARAM_MISMATCH":
                await _finish(
                    job.id, "failed", "پارامترهای درخواست قبلی تغییر کرده است. وضعیت و بودجه را در تلگرام بررسی کنید."
                )
                continue
            await _requeue(job.id, f"خطای تلگرام: {e.friendly}", delay, new_key=e.method == write and answered_error(e))
        except Exception as e:  # keep the worker alive whatever happens to one job
            log.exception("job %s failed", job.id)
            await _requeue(job.id, f"خطا: {e}", 60)
    if bulk_accounts:
        from app.services import bulk

        for account_id in bulk_accounts:
            try:
                await bulk.advance(account_id)
            except Exception:
                log.exception("bulk advance for account %s failed", account_id)
    return claimed
