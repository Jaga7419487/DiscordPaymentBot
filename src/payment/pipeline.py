from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any

import discord

from config_logger import get_logger
from constants import LOG_CHANNEL_ID, TIMEZONE
from payment.currency import exchange_currency, process_amount
from payment.formatting import (
    build_currency_text as _default_build_currency_text,
    build_reason_text as _default_build_reason_text,
    format_confirmation,
)
from payment.models import (
    AppliedPayment,
    BatchMetadata,
    ExecutionResult,
    PaymentDraft,
    PreparedPayment,
)
from payment.parsing import find_first_image_attachment
from payment.payment_ui import InputView, UndoView
from payment.router import classify, extract_title_hint
from payment.sources import TextSource, UISource
from utils import B, channel_to_text

logger = get_logger(__name__)


def _get_attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


async def _get_or_fetch_channel(bot: Any, channel_id: int) -> Any:
    if bot is None:
        return None
    channel = bot.get_channel(channel_id)
    if channel is None and hasattr(bot, "fetch_channel"):
        channel = await bot.fetch_channel(channel_id)
    return channel


class _PaymentOpsLedgerAdapter:
    """Adapt a legacy payment_ops dict/namespace into the PaymentLedger interface."""

    def __init__(self, payment_ops: Any) -> None:
        self._ops = payment_ops

    @property
    def users(self) -> list[str]:
        raw = _get_attr_or_key(self._ops, "user_list")
        return list(raw or ())

    def apply_transfer(
        self,
        ppl_to_pay: str,
        ppl_get_paid: str,
        amount: float,
        timestamp: datetime,
    ) -> str:
        payment_handling = _get_attr_or_key(self._ops, "payment_handling")
        return payment_handling(ppl_to_pay, ppl_get_paid, amount, timestamp)


class _PaymentOpsLogStoreAdapter:
    """Adapt a legacy payment_ops dict/namespace into the log store interface."""

    def __init__(self, payment_ops: Any) -> None:
        self._ops = payment_ops

    def write_log(
        self,
        log_type: str,
        channel: str,
        entered_by: str,
        cmd: str,
        timestamp: datetime,
        **kwargs: Any,
    ) -> Any:
        fn = _get_attr_or_key(self._ops, "write_log")
        return fn(log_type, channel, entered_by, cmd, timestamp, **kwargs)

    def update_log(self, doc_ref: Any, **kwargs: Any) -> Any:
        fn = _get_attr_or_key(self._ops, "update_log")
        return fn(doc_ref, **kwargs)


class PaymentPipeline:
    """Unified payment execution pipeline shared by Discord !pm and web receipt splits."""

    def __init__(
        self,
        ledger: Any,
        log_store: Any,
        *,
        exchange_fn: Callable[[str, float], tuple[float, float]] = exchange_currency,
        undo_view_cls: type = UndoView,
        input_view_cls: type = InputView,
        task_tracker: Callable[[Any], asyncio.Task] | None = None,
        build_reason_text: Callable[[str], str] = _default_build_reason_text,
        build_currency_text: Callable[[str, float], str] = _default_build_currency_text,
    ) -> None:
        self.ledger = ledger
        self.log_store = log_store
        self.exchange_fn = exchange_fn
        self.undo_view_cls = undo_view_cls
        self.input_view_cls = input_view_cls
        self._task_tracker = task_tracker
        self.build_reason_text = build_reason_text
        self.build_currency_text = build_currency_text

    @classmethod
    def from_payment_ops(
        cls,
        payment_ops: Any,
        *,
        task_tracker: Callable[[Any], asyncio.Task] | None = None,
    ) -> PaymentPipeline:
        """Adapt a dict or attribute-based payment_ops bundle into a PaymentPipeline."""
        if isinstance(payment_ops, cls):
            if task_tracker is None:
                return payment_ops
            return cls(
                ledger=payment_ops.ledger,
                log_store=payment_ops.log_store,
                exchange_fn=payment_ops.exchange_fn,
                undo_view_cls=payment_ops.undo_view_cls,
                input_view_cls=payment_ops.input_view_cls,
                task_tracker=task_tracker,
                build_reason_text=payment_ops.build_reason_text,
                build_currency_text=payment_ops.build_currency_text,
            )

        exchange_fn = _get_attr_or_key(payment_ops, "exchange_currency")
        if exchange_fn is None:
            exchange_fn = exchange_currency

        undo_view_cls = _get_attr_or_key(payment_ops, "undo_view_cls")
        if undo_view_cls is None:
            undo_view_cls = UndoView

        reason_fn = _get_attr_or_key(payment_ops, "build_reason_text")
        if reason_fn is None:
            reason_fn = _default_build_reason_text

        currency_fn = _get_attr_or_key(payment_ops, "build_currency_text")
        if currency_fn is None:
            currency_fn = _default_build_currency_text

        return cls(
            ledger=_PaymentOpsLedgerAdapter(payment_ops),
            log_store=_PaymentOpsLogStoreAdapter(payment_ops),
            exchange_fn=exchange_fn,
            undo_view_cls=undo_view_cls,
            task_tracker=task_tracker,
            build_reason_text=reason_fn,
            build_currency_text=currency_fn,
        )

    @property
    def users(self) -> list[str]:
        """Return the current list of valid usernames from the backing ledger."""
        return list(self.ledger.users)

    def _get_task_tracker(self) -> Callable[[Any], asyncio.Task]:
        if self._task_tracker is not None:
            return self._task_tracker
        from session_service import track_background_task

        return track_background_task

    async def prepare_drafts(
        self,
        drafts: Sequence[PaymentDraft],
        *,
        author_name: str,
    ) -> list[PreparedPayment]:
        """Convert user-entered drafts into PreparedPayments ready for ledger mutation."""
        prepared: list[PreparedPayment] = []
        for draft in drafts:
            actual_amount, exchange_rate = await asyncio.to_thread(
                process_amount,
                draft.amount,
                draft.currency,
                draft.service_charge,
                exchange_fn=self.exchange_fn,
            )
            reason_text = self.build_reason_text(draft.reason)
            operation_text = "owe" if draft.operation_owe else "pay back"
            currency_text = self.build_currency_text(draft.currency, exchange_rate)
            log_content = (
                f"{author_name}: {draft.ppl_to_pay} {operation_text} "
                f"{draft.ppl_get_paid} ${actual_amount}{reason_text}{currency_text}"
            )

            if draft.operation_owe:
                payers, payees = draft.ppl_to_pay, draft.ppl_get_paid
            else:
                payers, payees = draft.ppl_get_paid, draft.ppl_to_pay

            prepared.append(
                PreparedPayment(
                    draft=draft,
                    payers=payers,
                    payees=payees,
                    operation_text=operation_text,
                    actual_amount=actual_amount,
                    reason_text=reason_text,
                    log_content=log_content,
                )
            )
        return prepared

    async def _record_undo_item(
        self,
        item: AppliedPayment,
        *,
        undo_user: str,
        cancelled_at: datetime,
        channel_label: str,
        undo_log_channel: Any,
    ) -> None:
        if item.log_ref is not None:
            try:
                await asyncio.to_thread(
                    self.log_store.update_log, item.log_ref, cancelled=True
                )
            except Exception:
                logger.exception(
                    "Failed to mark Firestore log %r cancelled during undo",
                    item.log_ref,
                )

        undo_log = f"{undo_user}: __UNDO__ **[**{item.log_content}**]**"
        if undo_log_channel is not None:
            try:
                await undo_log_channel.send(undo_log)
            except Exception:
                logger.exception(
                    "Failed to post undo log to Discord log channel %s",
                    LOG_CHANNEL_ID,
                )

        try:
            await asyncio.to_thread(
                self.log_store.write_log,
                "manage",
                channel_label,
                undo_user,
                "undo",
                cancelled_at,
                cancelledRecord=item.log_content,
            )
        except Exception:
            logger.exception(
                "Failed to write Firestore manage undo log for %r",
                item.log_content,
            )

    async def execute_batch(
        self,
        prepared: Sequence[PreparedPayment],
        meta: BatchMetadata,
        *,
        bot: Any,
        edit_message: Any = None,
        reply_to: tuple[int, int | None] | None = None,
        wait_for_undo: bool = True,
        on_edit: Callable[[PaymentDraft | None], Awaitable[None]] | None = None,
        on_applied: Callable[[], None] | None = None,
        on_warnings: Callable[[list[str]], Awaitable[None]] | None = None,
    ) -> ExecutionResult:
        """Apply a batch of prepared payments, log them, post confirmation, and watch UndoView."""
        if edit_message is None and reply_to is None:
            raise ValueError("Either edit_message or reply_to must be provided.")

        # Step 1: Apply all balance mutations contiguously with no await between transfers.
        applied: list[AppliedPayment] = []
        try:
            for item in prepared:
                update = self.ledger.apply_transfer(
                    item.payers, item.payees, item.actual_amount, meta.timestamp
                )
                applied.append(
                    AppliedPayment(
                        draft=item.draft,
                        payers=item.payers,
                        payees=item.payees,
                        operation_text=item.operation_text,
                        actual_amount=item.actual_amount,
                        reason_text=item.reason_text,
                        log_content=item.log_content,
                        update=update,
                        log_ref=None,
                    )
                )
        finally:
            if applied and on_applied is not None:
                on_applied()

        # Step 2: Write Firestore payment logs (non-blocking & fault-isolated).
        warnings: list[str] = []
        for item in applied:
            log_kwargs: dict[str, Any] = {
                "payers": item.payers,
                "operation": item.operation_text,
                "payees": item.payees,
                "amount": item.actual_amount,
                "reason": item.reason_text,
                "cancelled": False,
            }
            log_kwargs.update(meta.extra_log_fields)
            if meta.source_message_id is not None:
                log_kwargs["source_message_id"] = meta.source_message_id

            try:
                item.log_ref = await asyncio.to_thread(
                    self.log_store.write_log,
                    "payment",
                    meta.channel_label,
                    meta.author_name,
                    meta.command_text,
                    meta.timestamp,
                    **log_kwargs,
                )
            except Exception:
                logger.exception(
                    "Failed to write Firestore payment log for payers=%r payees=%r",
                    item.payers,
                    item.payees,
                )
                warnings.append("Failed to write one or more Firestore payment logs.")

        # Step 3: Build confirmation text and UndoView.
        confirmation_text = format_confirmation(applied)
        undo_view = self.undo_view_cls(
            meta.author_id, meta.allows_edit, confirmation_text
        )
        if (
            meta.embed_image_url
            and getattr(undo_view, "embed_text", None) is not None
        ):
            undo_view.embed_text.set_image(url=meta.embed_image_url)

        # Step 4: Deliver confirmation message.
        if edit_message is not None:
            undo_view.message = await edit_message.edit(
                content=None, view=undo_view, embed=undo_view.embed_text
            )
            effective_channel_label = meta.channel_label
        else:
            assert reply_to is not None
            try:
                if bot is None:
                    raise RuntimeError("Discord bot instance is not attached.")
                channel_id, message_id = reply_to
                channel = await _get_or_fetch_channel(bot, channel_id)
                if channel is None:
                    raise RuntimeError(f"Discord channel {channel_id} not found.")

                sent_msg = None
                if message_id is not None:
                    try:
                        orig_msg = await channel.fetch_message(message_id)
                        sent_msg = await orig_msg.reply(
                            view=undo_view, embed=undo_view.embed_text
                        )
                    except (discord.NotFound, discord.HTTPException):
                        sent_msg = None

                if sent_msg is None:
                    sent_msg = await channel.send(
                        view=undo_view, embed=undo_view.embed_text
                    )

                undo_view.message = sent_msg
                effective_channel_label = channel_to_text(channel)
            except Exception:
                logger.exception(
                    "Failed to post Discord confirmation after balances were updated"
                )
                warnings.append(
                    "Balances were recorded, but posting the Discord confirmation failed."
                )
                return ExecutionResult(
                    applied=applied,
                    warnings=list(dict.fromkeys(warnings)),
                    undo_task=None,
                )

        # Step 5: Post audit lines to LOG_CHANNEL_ID (fault-isolated) and notify warnings.
        log_channel = None
        try:
            log_channel = await _get_or_fetch_channel(bot, LOG_CHANNEL_ID)
            if log_channel is not None:
                for item in applied:
                    await log_channel.send(item.log_content)
        except Exception:
            logger.exception(
                "Failed to post audit logs to Discord log channel %s", LOG_CHANNEL_ID
            )
            warnings.append(
                "Balances were recorded, but sending audit logs to the Discord log channel failed."
            )

        deduped_warnings = list(dict.fromkeys(warnings))
        if deduped_warnings and on_warnings is not None:
            try:
                await on_warnings(deduped_warnings)
            except Exception:
                logger.exception("Failed to deliver pipeline warnings")

        # Step 6: Watch UndoView (inline or background task).
        async def _watch_undo_view() -> None:
            await undo_view.wait()
            if not getattr(undo_view, "undo", False):
                return

            cancelled_at = getattr(undo_view, "cancelled_at", None) or datetime.now(
                TIMEZONE
            )
            if hasattr(cancelled_at, "astimezone"):
                cancelled_at = cancelled_at.astimezone(TIMEZONE)
            undo_user = getattr(undo_view, "undo_user", None) or meta.author_name

            is_edit = (
                bool(getattr(undo_view, "edit", False))
                and meta.allows_edit
                and on_edit is not None
                and len(applied) == 1
            )

            async def _resolve_undo_log_channel(context: str) -> Any:
                if log_channel is not None:
                    return log_channel
                try:
                    return await _get_or_fetch_channel(bot, LOG_CHANNEL_ID)
                except Exception:
                    logger.exception(
                        "Failed to resolve Discord log channel %s during %s",
                        LOG_CHANNEL_ID,
                        context,
                    )
                    return None

            if is_edit:
                item = applied[0]
                self.ledger.apply_transfer(
                    item.payees, item.payers, item.actual_amount, cancelled_at
                )
                if undo_view.message is not None:
                    try:
                        await undo_view.message.reply(
                            B(
                                "Undo has been executed for editing!\n"
                                "-# Loading new UI panel for editing..."
                            )
                        )
                    except Exception:
                        logger.exception(
                            "Failed to post edit-undo reply for %r", item.log_content
                        )

                undo_log_channel = await _resolve_undo_log_channel("edit undo")
                await self._record_undo_item(
                    item,
                    undo_user=undo_user,
                    cancelled_at=cancelled_at,
                    channel_label=effective_channel_label,
                    undo_log_channel=undo_log_channel,
                )
                await on_edit(item.draft)
                return

            reversed_applied = list(reversed(applied))
            # Reverse all in-memory balances contiguously before yielding to async I/O.
            for item in reversed_applied:
                self.ledger.apply_transfer(
                    item.payees, item.payers, item.actual_amount, cancelled_at
                )

            undo_log_channel = await _resolve_undo_log_channel("undo")
            for item in reversed_applied:
                await self._record_undo_item(
                    item,
                    undo_user=undo_user,
                    cancelled_at=cancelled_at,
                    channel_label=effective_channel_label,
                    undo_log_channel=undo_log_channel,
                )

            reply_text = (
                "Undo has been executed!"
                if len(applied) == 1
                else "All records have been undone!"
            )
            if undo_view.message is not None:
                try:
                    await undo_view.message.reply(B(reply_text))
                except Exception:
                    logger.exception("Failed to post undo confirmation reply")

        if wait_for_undo:
            await _watch_undo_view()
            return ExecutionResult(
                applied=applied, warnings=deduped_warnings, undo_task=None
            )

        task = self._get_task_tracker()(_watch_undo_view())
        return ExecutionResult(
            applied=applied, warnings=deduped_warnings, undo_task=task
        )

    async def run_pm_command(
        self,
        bot: Any,
        ctx: Any,
        *,
        prev_draft: PaymentDraft | None = None,
        receipt_starter: Callable[[Any, Any, str], Awaitable[None]] | None = None,
    ) -> None:
        """Route a Discord !pm invocation through acquisition, preparation, and batch execution."""
        attachments = getattr(ctx.message, "attachments", None)
        image_att = (
            None if prev_draft is not None else find_first_image_attachment(attachments)
        )
        kind = classify(
            ctx.message.content,
            has_image=(image_att is not None),
            prev_draft=prev_draft,
        )

        if kind == "image":
            title_hint = extract_title_hint(ctx.message.content)
            starter = receipt_starter
            if starter is None:
                from payment.payment_logic import start_receipt_image_flow

                starter = start_receipt_image_flow
            await starter(ctx, image_att, title_hint)
            return

        source = (
            TextSource(self.ledger)
            if kind == "text"
            else UISource(self.ledger, input_view_cls=self.input_view_cls)
        )
        result = await source.acquire(ctx, prev_draft=prev_draft)

        if result.cancelled:
            await ctx.reply(B("Process cancelled!"))
            return
        if result.timed_out:
            return
        if not result.drafts:
            error_text = (
                "\n".join(result.errors)
                if result.errors
                else "No valid payment records found."
            )
            await ctx.reply(B(error_text))
            return
        if result.errors:
            await ctx.reply(
                B("Some lines could not be parsed:\n" + "\n".join(result.errors))
            )

        response_msg = await ctx.reply(B("Processing payment... Please wait."))
        msg_time = ctx.message.created_at.astimezone(TIMEZONE)
        prepared = await self.prepare_drafts(result.drafts, author_name=str(ctx.author))
        meta = BatchMetadata(
            author_id=ctx.author.id,
            author_name=ctx.author.name,
            channel_label=channel_to_text(ctx.channel),
            command_text=ctx.message.content,
            timestamp=msg_time,
            source_message_id=ctx.message.id,
            allows_edit=result.allows_edit,
        )

        async def _handle_edit(draft: PaymentDraft | None) -> None:
            await self.run_pm_command(
                bot,
                ctx,
                prev_draft=draft,
                receipt_starter=receipt_starter,
            )

        async def _handle_warnings(warnings: list[str]) -> None:
            await ctx.reply(B(f"⚠️ {' '.join(warnings)}"))

        await self.execute_batch(
            prepared,
            meta,
            bot=bot,
            edit_message=response_msg,
            wait_for_undo=True,
            on_edit=_handle_edit,
            on_warnings=_handle_warnings,
        )
