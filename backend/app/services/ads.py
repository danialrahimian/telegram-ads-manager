"""Creating ads and editing a live ad's text or tracking link."""

import hashlib
import json
import math
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, NotFound, UpstreamError
from app.db.base import now_ts
from app.integrations.telegram_ads import TelegramAdsError, clip_bytes
from app.models import Account, Ad, BulkItem, BulkOperation, Job, ReferralTag, TextVariant
from app.services import accounts, actions, events
from app.services import placement as placement_rules
from app.services.accounts import settings_of
from app.services.sync import decline_reason, start_code_of, target_summary

USER_RE = re.compile(r"^@?[A-Za-z0-9_]{4,32}$")
PLACEHOLDER_RE = re.compile(r"\[[^\]]+\]")


def validate_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise AppError("متن آگهی خالی است.")
    if len(text) > 160:
        raise AppError(f"متن {len(text)} کاراکتر است؛ سقف تلگرام ۱۶۰ کاراکتر است.")
    if PLACEHOLDER_RE.search(text):
        raise AppError("متن هنوز جای خالی مثل [مدت] دارد. اول آن را با مقدار واقعی پر کنید.")
    return text


def promote_url(acc: Account, tag: ReferralTag | None) -> str:
    if not acc.bot_username:
        raise AppError("نام کاربری ربات را در اتصال ربات (تنظیمات حساب) وارد کنید.")
    base = f"https://t.me/{acc.bot_username}"
    return f"{base}?start={tag.start_code}" if tag else base


async def _tag(s: AsyncSession, acc: Account, tag_id: int | None) -> ReferralTag | None:
    if not tag_id:
        return None
    tag = await s.get(ReferralTag, tag_id)
    if tag is None or tag.account_id != acc.id:
        raise AppError("برچسب معرف انتخاب‌شده پیدا نشد.")
    return tag


async def create(
    s: AsyncSession, acc: Account, data: dict[str, Any], photo: tuple[str, bytes, str] | None = None
) -> tuple[Ad, str]:
    if acc.automation_paused:
        raise AppError("اقدام‌های این حساب متوقف است.", code="automation_paused")
    replace = data.get("replace_ad_id")
    if replace and not await s.scalar(
        select(Ad.id).where(Ad.account_id == acc.id, Ad.ad_id == replace, Ad.gone.is_(False))
    ):
        raise NotFound("آگهی قبلی پیدا نشد.")
    st = settings_of(acc)
    kind = data.get("kind")
    if kind not in ("channel", "bot"):
        raise AppError("نوع جایگاه را انتخاب کنید.")
    username = str(data.get("username") or "").strip()
    if not USER_RE.match(username):
        raise AppError("نام کاربری کانال یا ربات معتبر نیست (مثل @examplechannel).")
    username = "@" + username.lstrip("@")
    text = validate_text(str(data.get("text") or ""))
    try:
        cpm = float(data.get("cpm") or 0)
        budget = float(data.get("budget") or 0)
    except (TypeError, ValueError):
        raise AppError("CPM و بودجه باید عدد باشند.") from None
    if not math.isfinite(cpm) or not math.isfinite(budget):
        raise AppError("CPM و بودجه باید عدد معتبر باشند.")
    if cpm <= 0:
        raise AppError("CPM باید بیشتر از صفر باشد.")
    min_budget = float(st["min_initial_budget"])
    if budget + 1e-9 < min_budget:
        raise AppError(
            f"بودجه‌ی اولیه دست‌کم {min_budget:g} {acc.currency or 'TON'} است؛ تلگرام آگهی با بودجه‌ی کمتر نمی‌سازد."
        )
    if budget > st["topup_max_per_ad"] * 5:
        raise AppError(f"بودجه‌ی اولیه بیشتر از {st['topup_max_per_ad'] * 5} مجاز نیست (پنج برابر سقف شارژ).")
    tag = await _tag(s, acc, data.get("tag_id"))
    url = promote_url(acc, tag)
    draft = data.get("request_id")
    suffix = draft[:8] if draft else str(now_ts() % 100000)
    title = clip_bytes(str(data.get("title") or "").strip() or f"{username.lstrip('@')}-{suffix}")

    # Backend retries and repeated submissions of one draft must have the same payload and key.
    # Include the image bytes rather than Telegram's per-upload identifier in the fingerprint.
    target = (
        {"type": "channels", "channel_ids": [username]}
        if kind == "channel"
        else {"type": "bots", "bot_ids": [username]}
    )
    placement = "channel_post" if kind == "channel" else "bot_banner"
    async with accounts.tg_client(acc) as c:
        budget = c.budget(budget)
        if budget <= 0 or budget + 1e-9 < min_budget:
            raise AppError("بودجه پس از گرد کردن به دقت ارز حساب کمتر از حد مجاز است.")
        params: dict[str, Any] = {
            "title": title,
            "text": text,
            "promote_url": url,
            "cpm": cpm,
            "placement": placement,
            "target": target,
            "initial_budget": budget,
            "return_target": True,
        }
        if kind == "bot" and data.get("show_userpic"):
            params["show_userpic"] = True
        image = photo if placement_rules.kind_supports_photo(kind) else None
        digest = hashlib.sha256(image[1]).hexdigest() if image else None
        fp = json.dumps([acc.id, draft, params, digest], ensure_ascii=False, sort_keys=True)
        key = "create-" + hashlib.sha256(fp.encode()).hexdigest()[:32]
        if draft:
            previous = await s.scalar(
                select(Ad)
                .join(Job, (Ad.account_id == Job.account_id) & (Ad.ad_id == Job.ad_id))
                .where(Job.account_id == acc.id, Job.kind == "check_review", Job.idem_key == key)
            )
            if previous:
                return previous, "این آگهی قبلاً ساخته شده است. وضعیت آن را در صفحه‌ی آگهی ببینید."
        try:
            info = await c.account()
            if float(info.get("remaining_budget") or 0) + 1e-9 < budget:
                raise AppError(f"موجودی حساب ({info.get('remaining_budget')}) برای این بودجه کافی نیست.")
            if kind == "channel":
                await c.target_channel(username)
            else:
                await c.target_bot(username)
        except TelegramAdsError as e:
            raise AppError(f"تلگرام این جایگاه را نپذیرفت: {e.friendly}") from None
        try:
            if image:
                up = await c.upload_photo(*image)
                params["photo_id"] = up["photo_id"]
            raw = await c.create_ad(key, **params)
            if not isinstance(raw, dict) or not raw.get("ad_id"):
                raise UpstreamError("تلگرام شناسه‌ی آگهی را برنگرداند. قبل از تلاش مجدد آگهی‌ها را همگام کنید.")
            ad_id = int(raw["ad_id"])
            existing = await s.scalar(select(Ad).where(Ad.account_id == acc.id, Ad.ad_id == ad_id))
            if existing and existing.created_by_app:
                return existing, "این آگهی قبلاً ساخته شده است. وضعیت آن را در صفحه‌ی آگهی ببینید."
            raw, note = await actions.submit_if_ready(c, ad_id, raw)
        except TelegramAdsError as e:
            raise UpstreamError(f"تلگرام آگهی را نساخت: {e.friendly}") from None

    variant_id = None
    if str(data.get("variant_id") or "").isdigit():
        v = await s.get(TextVariant, int(data["variant_id"]))
        if v and v.account_id == acc.id and v.text.strip() == text:  # only an unedited text counts for A/B
            variant_id = v.id
    typ, label = target_summary(raw.get("target"))
    # A concurrent sync may already have stored counters and budget history for this ad.
    ad = existing or Ad(account_id=acc.id, ad_id=ad_id)
    if existing is None:
        ad.title = str(raw.get("title") or title)
        ad.text = str(raw.get("text") or text)
        ad.promote_url = str(raw.get("promote_url") or url)
        ad.start_code = start_code_of(ad.promote_url)
        ad.cpm = float(raw.get("cpm") or cpm)
        ad.placement = placement
        ad.status = str(raw.get("status") or "")
        ad.decline_reason = decline_reason(raw)
        ad.is_paused = bool(raw.get("is_paused"))
        ad.remaining_budget = float(raw.get("remaining_budget", budget) or 0)
        ad.created_date = int(raw.get("created_date") or now_ts())
        ad.target_type, ad.target_label = typ or str(target["type"]), label or username
        ad.target = raw.get("target") or {}
        ad.has_photo = "photo_id" in params
        ad.synced_ts = now_ts()
        ad.funded_since_ts = now_ts() if ad.remaining_budget else 0
        s.add(ad)
    ad.tag_id = tag.id if tag else None
    ad.variant_id = variant_id
    ad.note = str(data.get("note") or "")[:500]
    ad.created_by_app = True
    events.log(
        s,
        "create_ad",
        account_id=acc.id,
        actor="user",
        ad_id=ad.ad_id,
        detail=f"{username} بودجه {budget}" + (f" برچسب {tag.name}" if tag else ""),
    )
    await actions.track_review(s, ad, {}, note, key=key)
    if replace:
        # Reuse the review monitor: a refused or unsubmitted replacement must leave the old ad running.
        now = now_ts()
        op = BulkOperation(
            account_id=acc.id,
            kind="replace",
            mode="replace",
            total=1,
            params={"retire": "archive", "budget_source": "account", "text": text},
            created_ts=now,
            updated_ts=now,
        )
        s.add(op)
        await s.flush()
        s.add(
            BulkItem(
                account_id=acc.id,
                op_id=op.id,
                ad_id=replace,
                new_ad_id=ad_id,
                status="in_review",
                params={"text": text},
                error=note,
                created_ts=now,
                updated_ts=now,
            )
        )
    return ad, note


async def edit(s: AsyncSession, acc: Account, ad_id: int, data: dict[str, Any]) -> tuple[Ad, bool, str]:
    """Change note/variant locally, or text/tracking link on Telegram (which sends the ad back to review).

    Returns the ad, whether Telegram was changed, and a warning when Telegram kept the ad out of review.
    """
    review_note = ""
    ad = (await s.execute(select(Ad).where(Ad.account_id == acc.id, Ad.ad_id == ad_id))).scalar_one_or_none()
    if ad is None:
        raise NotFound("این آگهی پیدا نشد.")
    remote: dict[str, Any] = {}
    if "note" in data and data["note"] is not None:
        ad.note = str(data["note"])[:500]
    if "variant_id" in data:
        vid = data["variant_id"]
        if vid:
            v = await s.get(TextVariant, int(vid))
            if v is None or v.account_id != acc.id:
                raise AppError("متن انتخاب‌شده پیدا نشد.")
        ad.variant_id = int(vid) if vid else None
    if data.get("text") is not None:
        text = validate_text(str(data["text"]))
        if text != ad.text:
            remote["text"] = text
    if "tag_id" in data:
        tag = await _tag(s, acc, data["tag_id"])
        url = promote_url(acc, tag)
        if url != ad.promote_url:
            remote["promote_url"] = url
    if remote:
        if acc.automation_paused:
            raise AppError("اقدام‌های این حساب متوقف است.", code="automation_paused")
        from app.services import bulk

        cap = await bulk.capabilities(s, acc.id)
        if bulk.edits_blocked(cap, ad_id, remote.get("text")):
            raise AppError(bulk.EDIT_NOT_APPLIED)
        try:
            async with accounts.tg_client(acc) as c:
                raw = await actions.edit_content(c, ad_id, cap, **remote)
                raw, review_note = await actions.submit_if_ready(c, ad_id, raw)
        except TelegramAdsError as e:
            raise UpstreamError(f"تلگرام تغییر را نپذیرفت: {e.friendly}") from None
        missing = actions.unapplied(remote, raw)
        if missing and raw.get("status") not in (*actions.IN_REVIEW, "declined"):
            raise UpstreamError(actions.not_applied_message(missing, raw))
        if missing and raw.get("status") in actions.IN_REVIEW:
            review_note = review_note or actions.pending_message(missing)
        ad.text = str(raw.get("text", ad.text) or "")
        ad.promote_url = str(raw.get("promote_url", ad.promote_url) or "")
        ad.start_code = start_code_of(ad.promote_url)
        tags = {
            t.start_code: t.id
            for t in (await s.execute(select(ReferralTag).where(ReferralTag.account_id == acc.id))).scalars()
        }
        ad.tag_id = tags.get(ad.start_code) if ad.start_code else None
        ad.status = str(raw.get("status") or ad.status)
        ad.decline_reason = decline_reason(raw)
        ad.is_paused = bool(raw.get("is_paused", ad.is_paused))
        if "text" in remote and ad.variant_id:
            v = await s.get(TextVariant, ad.variant_id)
            if v is None or v.text.strip() != ad.text:
                ad.variant_id = None
        await actions.track_review(s, ad, remote, review_note)
        events.log(s, "edit_ad", account_id=acc.id, actor="user", ad_id=ad_id, detail=", ".join(sorted(remote)))
    return ad, bool(remote), review_note
