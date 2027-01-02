from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
import inspect
import io
from typing import Any, Literal

import discord

from config_logger import get_logger
from constants import TIMEZONE, UNIFIED_CURRENCY
from payment.currency import exchange_currency, process_amount
from payment.formatting import (
    build_currency_text as _default_build_currency_text,
    build_reason_text as _default_build_reason_text,
    format_confirmation,
)
from payment.models import (
    AcquireResult,
    AppliedPayment,
    BatchMetadata,
    ExecutionResult,
    PaymentDraft,
    PreparedPayment,
)
from payment.parsing import find_first_audio_attachment, find_first_image_attachment
from payment.payment_ui import ConfirmBatchView, InputView, UndoView
from payment.router import classify, extract_group_flag, extract_title_hint
from payment.sources import LLMSource, TextSource, UISource
from utils import B, channel_to_text

logger = get_logger(__name__)


def _get_attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _supports_kwarg(callable_obj: Any, kwarg_name: str) -> bool:
    try:
        params = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return False
    return kwarg_name in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _filter_supported_kwargs(
    callable_obj: Any, candidate_kwargs: dict[str, Any]
) -> dict[str, Any]:
    try:
        params = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidate_kwargs)
    return {k: v for k, v in candidate_kwargs.items() if k in params}


async def _get_or_fetch_channel(bot: Any, channel_id: int) -> Any:
    if bot is None:
        return None
    channel = bot.get_channel(channel_id)
    if channel is None and hasattr(bot, "fetch_channel"):
        channel = await bot.fetch_channel(channel_id)
    return channel


def _build_discord_files(
    embed_files: Sequence[tuple[str, bytes]],
) -> list[discord.File]:
    """Build fresh discord.File instances with reset BytesIO buffers for each send attempt."""
    return [
        discord.File(io.BytesIO(data), filename=name) for name, data in embed_files
    ]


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
        confirm_batch_view_cls: type = ConfirmBatchView,
        task_tracker: Callable[[Any], asyncio.Task] | None = None,
        build_reason_text: Callable[[str], str] = _default_build_reason_text,
        build_currency_text: Callable[[str, float], str] = _default_build_currency_text,
    ) -> None:
        self.ledger = ledger
        self.log_store = log_store
        self.exchange_fn = exchange_fn
        self.undo_view_cls = undo_view_cls
        self.input_view_cls = input_view_cls
        self.confirm_batch_view_cls = confirm_batch_view_cls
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
                confirm_batch_view_cls=payment_ops.confirm_batch_view_cls,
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
        base_currency: str = UNIFIED_CURRENCY,
        ledger_name: str = "server",
        is_main: bool = True,
    ) -> list[PreparedPayment]:
        """Convert user-entered drafts into PreparedPayments ready for ledger mutation."""
        resolved_base = (base_currency or UNIFIED_CURRENCY).upper()
        scope_prefix = "" if is_main else f"[{ledger_name}] "
        base_cur_suffix = (
            f" {resolved_base}" if (not is_main or resolved_base != "HKD") else ""
        )

        prepared: list[PreparedPayment] = []
        for draft in drafts:
            actual_amount, exchange_rate = await asyncio.to_thread(
                process_amount,
                draft.amount,
                draft.currency,
                draft.service_charge,
                exchange_fn=self.exchange_fn,
                base_currency=resolved_base,
            )
            reason_text = self.build_reason_text(draft.reason)
            operation_text = "owe" if draft.operation_owe else "pay back"
            if _supports_kwarg(self.build_currency_text, "base_currency"):
                currency_text = self.build_currency_text(
                    draft.currency, exchange_rate, base_currency=resolved_base
                )
            else:
                currency_text = self.build_currency_text(draft.currency, exchange_rate)
            log_content = (
                f"{scope_prefix}{author_name}: {draft.ppl_to_pay} {operation_text} "
                f"{draft.ppl_get_paid} ${actual_amount}{base_cur_suffix}"
                f"{reason_text}{currency_text}"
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
        meta: BatchMetadata,
        effective_channel_id: int,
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
                    meta.log_channel_id,
                )

        try:
            if meta.guild_id is not None and hasattr(self.log_store, "write_guild_log"):
                await asyncio.to_thread(
                    self.log_store.write_guild_log,
                    meta.guild_id,
                    "manage",
                    channel_label,
                    effective_channel_id,
                    undo_user,
                    "undo",
                    cancelled_at,
                    ledger_id=meta.ledger_id,
                    ledger_name=meta.ledger_name,
                    cancelledRecord=item.log_content,
                )
            else:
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
        undo_validator: Callable[[str | None, str, Sequence[str]], Any] | None = None,
        background_audit_log: bool = False,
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
        effective_channel_id = (
            meta.channel_id
            if meta.channel_id is not None
            else (reply_to[0] if reply_to is not None else 0)
        )
        use_guild_log = meta.guild_id is not None and hasattr(
            self.log_store, "write_guild_log"
        )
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
            if use_guild_log:
                log_kwargs["currency"] = meta.base_currency
            log_kwargs.update(meta.extra_log_fields)
            if meta.source_message_id is not None:
                log_kwargs["source_message_id"] = meta.source_message_id

            try:
                if use_guild_log:
                    item.log_ref = await asyncio.to_thread(
                        self.log_store.write_guild_log,
                        meta.guild_id,
                        "payment",
                        meta.channel_label,
                        effective_channel_id,
                        meta.author_name,
                        meta.command_text,
                        meta.timestamp,
                        ledger_id=meta.ledger_id,
                        ledger_name=meta.ledger_name,
                        **log_kwargs,
                    )
                else:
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
        confirmation_text = format_confirmation(
            applied, user_discord_map=meta.user_discord_map
        )
        scope_display = "Server" if meta.is_main else meta.ledger_name
        undo_title = (
            f"Payment record successfully updated! [{scope_display} · {meta.base_currency}]"
        )
        if _supports_kwarg(self.undo_view_cls, "title"):
            undo_view = self.undo_view_cls(
                meta.author_id, meta.allows_edit, confirmation_text, title=undo_title
            )
        else:
            undo_view = self.undo_view_cls(
                meta.author_id, meta.allows_edit, confirmation_text
            )
            if getattr(undo_view, "embed_text", None) is not None:
                undo_view.embed_text.title = undo_title
        embed_text = getattr(undo_view, "embed_text", None)
        if embed_text is not None:
            if meta.embed_image_url:
                embed_text.set_image(url=meta.embed_image_url)
            elif meta.embed_files:
                embed_text.set_image(url=f"attachment://{meta.embed_files[0][0]}")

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

                orig_msg = None
                if message_id is not None:
                    try:
                        orig_msg = await channel.fetch_message(message_id)
                    except (discord.NotFound, discord.HTTPException):
                        orig_msg = None

                async def _deliver_reply_or_send(*, attach_files: bool) -> Any:
                    sent = None
                    if orig_msg is not None:
                        try:
                            if attach_files:
                                sent = await orig_msg.reply(
                                    view=undo_view,
                                    embed=undo_view.embed_text,
                                    files=_build_discord_files(meta.embed_files),
                                )
                            else:
                                sent = await orig_msg.reply(
                                    view=undo_view, embed=undo_view.embed_text
                                )
                        except (discord.NotFound, discord.HTTPException):
                            sent = None

                    if sent is None:
                        if attach_files:
                            sent = await channel.send(
                                view=undo_view,
                                embed=undo_view.embed_text,
                                files=_build_discord_files(meta.embed_files),
                            )
                        else:
                            sent = await channel.send(
                                view=undo_view, embed=undo_view.embed_text
                            )
                    return sent

                if meta.embed_files:
                    try:
                        sent_msg = await _deliver_reply_or_send(attach_files=True)
                    except discord.HTTPException:
                        logger.warning(
                            "Failed to attach receipt photo(s) to Discord confirmation; retrying without files",
                            exc_info=True,
                        )
                        if embed_text is not None and not meta.embed_image_url:
                            embed_text.set_image(url=None)
                        sent_msg = await _deliver_reply_or_send(attach_files=False)
                        warnings.append(
                            "Balances were recorded, but attaching receipt photo(s) to Discord failed."
                        )
                else:
                    sent_msg = await _deliver_reply_or_send(attach_files=False)

                undo_view.message = sent_msg
                effective_channel_label = channel_to_text(
                    channel,
                    main_payment_channel_id=meta.main_payment_channel_id,
                    group_payment_channel_ids=meta.group_payment_channel_ids,
                )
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

        # Step 5: Post audit lines to meta.log_channel_id (fault-isolated) and notify warnings.
        log_channel = None
        if meta.log_channel_id is not None:
            if background_audit_log:
                audit_items = tuple(applied)

                async def _post_background_audit_logs() -> None:
                    nonlocal log_channel
                    try:
                        resolved_channel = await _get_or_fetch_channel(
                            bot, meta.log_channel_id
                        )
                        log_channel = resolved_channel
                        if resolved_channel is not None:
                            for item in audit_items:
                                await resolved_channel.send(item.log_content)
                    except Exception:
                        logger.exception(
                            "Failed to post audit logs to Discord log channel %s",
                            meta.log_channel_id,
                        )

                self._get_task_tracker()(_post_background_audit_logs())
            else:
                try:
                    log_channel = await _get_or_fetch_channel(bot, meta.log_channel_id)
                    if log_channel is not None:
                        for item in applied:
                            await log_channel.send(item.log_content)
                except Exception:
                    logger.exception(
                        "Failed to post audit logs to Discord log channel %s",
                        meta.log_channel_id,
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

            if undo_validator is not None:
                involved_users = list(
                    dict.fromkeys(
                        user
                        for item in applied
                        for user in (*item.payers.split(","), *item.payees.split(","))
                        if user
                    )
                )
                validated_ledger = undo_validator(
                    meta.guild_id, meta.ledger_id, involved_users
                )
                if validated_ledger is None:
                    if undo_view.message is not None:
                        try:
                            await undo_view.message.reply(
                                B(
                                    "Cannot undo: the group or one of the users no longer exists."
                                )
                            )
                        except Exception:
                            logger.exception("Failed to post undo guard refusal reply")
                    return
                reverse_ledger = (
                    validated_ledger
                    if hasattr(validated_ledger, "apply_transfer")
                    else self.ledger
                )
            else:
                reverse_ledger = self.ledger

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
                if meta.log_channel_id is None:
                    return None
                try:
                    return await _get_or_fetch_channel(bot, meta.log_channel_id)
                except Exception:
                    logger.exception(
                        "Failed to resolve Discord log channel %s during %s",
                        meta.log_channel_id,
                        context,
                    )
                    return None

            if is_edit:
                item = applied[0]
                reverse_ledger.apply_transfer(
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
                    meta=meta,
                    effective_channel_id=effective_channel_id,
                )
                await on_edit(item.draft)
                return

            reversed_applied = list(reversed(applied))
            # Reverse all in-memory balances contiguously before yielding to async I/O.
            for item in reversed_applied:
                reverse_ledger.apply_transfer(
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
                    meta=meta,
                    effective_channel_id=effective_channel_id,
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

    def _build_llm_source(
        self,
        target_ledger: Any,
        *,
        guild_state: Any,
        scopes: list[dict] | None,
        explicit_locked: bool,
        llm_source_factory: Callable[..., Any] | None = None,
        llm_parser: Any = None,
    ) -> Any:
        factory = llm_source_factory if llm_source_factory is not None else LLMSource
        kwargs: dict[str, Any] = {
            "guild_state": guild_state,
            "scopes": scopes,
            "explicit_locked": explicit_locked,
            "input_view_cls": self.input_view_cls,
            "confirm_batch_view_cls": self.confirm_batch_view_cls,
        }
        if llm_parser is not None:
            kwargs["parser"] = llm_parser
        if llm_source_factory is not None:
            kwargs = _filter_supported_kwargs(factory, kwargs)
        return factory(target_ledger, **kwargs)

    async def _finalize_acquired_result(
        self,
        bot: Any,
        ctx: Any,
        result: AcquireResult,
        *,
        kind: str,
        target_ledger: Any,
        guild_state: Any = None,
        available_scopes: list[dict] | None = None,
        runtime_manager: Any = None,
        receipt_starter: Callable[..., Awaitable[None]] | None = None,
        command_text_override: str | None = None,
    ) -> None:
        """Validate acquired drafts against live guild/ledger state and execute the batch."""
        if result.handled:
            return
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

        live_guild_state = guild_state
        if (
            live_guild_state is not None
            and runtime_manager is not None
            and hasattr(runtime_manager, "get_guild")
            and kind in ("ui", "audio", "nl")
        ):
            live_guild_state = await asyncio.to_thread(
                runtime_manager.get_guild, live_guild_state.guild_id
            )

        # Re-check guild active state after interactive preview/acquisition (TOCTOU guard).
        if live_guild_state is not None and kind in ("ui", "audio", "nl"):
            if not getattr(live_guild_state, "setup_complete", True) or (
                getattr(live_guild_state, "main_ledger", None) is None
            ):
                await ctx.reply(
                    B(
                        "This server is not set up yet. A server admin "
                        "(Manage Server or Administrator) should run !setup first."
                    )
                )
                return
            if not getattr(live_guild_state, "active", True):
                await ctx.reply(
                    B(
                        "Bot is currently paused in this server! "
                        "A server admin can run !switch to start it."
                    )
                )
                return

        # Re-validate target ledger after interactive UI/LLM preview (handles Row-4 switch,
        # LLM target_group routing, and concurrent edits/deletions).
        chosen_ledger_id = result.drafts[0].ledger_id
        current_ledger_id = getattr(target_ledger, "ledger_id", "main")
        if live_guild_state is not None and (
            kind in ("ui", "audio", "nl") or chosen_ledger_id != current_ledger_id
        ):
            live_ledger = live_guild_state.get_ledger(chosen_ledger_id)
            if live_ledger is None:
                await ctx.reply(B("Selected group no longer exists."))
                return
            if not live_ledger.is_main:
                caller_name = live_guild_state.get_username_by_discord_id(ctx.author.id)
                if caller_name is None or not live_ledger.has_member(caller_name):
                    await ctx.reply(
                        B(f"You are not a member of group '{live_ledger.name}'.")
                    )
                    return
            for draft in result.drafts:
                involved = [*draft.ppl_to_pay.split(","), draft.ppl_get_paid]
                invalid_members = list(
                    dict.fromkeys(u for u in involved if not live_ledger.has_member(u))
                )
                if invalid_members:
                    await ctx.reply(
                        B(
                            f"Selected user(s) {', '.join(invalid_members)} are not members of "
                            f"'{live_ledger.name}'."
                        )
                    )
                    return
            target_ledger = live_ledger

        exec_pipeline = (
            self
            if target_ledger is self.ledger
            else PaymentPipeline(
                target_ledger,
                self.log_store,
                exchange_fn=self.exchange_fn,
                undo_view_cls=self.undo_view_cls,
                input_view_cls=self.input_view_cls,
                confirm_batch_view_cls=self.confirm_batch_view_cls,
                task_tracker=self._task_tracker,
                build_reason_text=self.build_reason_text,
                build_currency_text=self.build_currency_text,
            )
        )

        target_ledger_id = getattr(target_ledger, "ledger_id", "main")
        target_ledger_name = getattr(target_ledger, "name", "server")
        target_is_main = getattr(target_ledger, "is_main", target_ledger_id == "main")
        target_base_currency = getattr(target_ledger, "base_currency", UNIFIED_CURRENCY)
        target_guild_id = (
            live_guild_state.guild_id
            if live_guild_state is not None
            else getattr(target_ledger, "guild_id", None)
        )

        if live_guild_state is not None:
            scope = live_guild_state.make_scope(target_ledger_id)
            if scope is not None:
                log_channel_id = scope.log_channel_id
                main_payment_channel_id = scope.main_payment_channel_id
                group_payment_channel_ids = scope.group_payment_channel_ids
                meta_user_map = scope.user_discord_map
            else:
                log_channel_id = live_guild_state.get_log_channel_id(target_ledger_id)
                main_payment_channel_id = (
                    live_guild_state.main_ledger.payment_channel_id
                    if live_guild_state.main_ledger is not None
                    else None
                )
                group_payment_channel_ids = tuple(
                    dict.fromkeys(
                        g.payment_channel_id
                        for g in live_guild_state.groups.values()
                        if g.payment_channel_id is not None
                    )
                )
                meta_user_map = dict(live_guild_state.users)
        else:
            log_channel_id = getattr(target_ledger, "log_channel_id", None)
            main_payment_channel_id = getattr(target_ledger, "payment_channel_id", None)
            group_payment_channel_ids = ()
            meta_user_map = None

        response_msg = await ctx.reply(B("Processing payment... Please wait."))
        msg_time = ctx.message.created_at.astimezone(TIMEZONE)
        prepared = await exec_pipeline.prepare_drafts(
            result.drafts,
            author_name=str(ctx.author),
            base_currency=target_base_currency,
            ledger_name=target_ledger_name,
            is_main=target_is_main,
        )
        effective_override = result.command_text_override or command_text_override
        command_text = effective_override or ctx.message.content
        meta = BatchMetadata(
            author_id=ctx.author.id,
            author_name=ctx.author.name,
            channel_label=channel_to_text(
                ctx.channel,
                main_payment_channel_id=main_payment_channel_id,
                group_payment_channel_ids=group_payment_channel_ids,
            ),
            command_text=command_text,
            timestamp=msg_time,
            source_message_id=ctx.message.id,
            allows_edit=result.allows_edit,
            guild_id=target_guild_id,
            ledger_id=target_ledger_id,
            ledger_name=target_ledger_name,
            is_main=target_is_main,
            base_currency=target_base_currency,
            log_channel_id=log_channel_id,
            channel_id=getattr(ctx.channel, "id", None),
            user_discord_map=meta_user_map,
            main_payment_channel_id=main_payment_channel_id,
            group_payment_channel_ids=group_payment_channel_ids,
        )

        async def _handle_edit(draft: PaymentDraft | None) -> None:
            await self.run_pm_command(
                bot,
                ctx,
                prev_draft=draft,
                receipt_starter=receipt_starter,
                guild_state=live_guild_state,
                default_ledger=target_ledger,
                available_scopes=(
                    None if live_guild_state is not None else available_scopes
                ),
                runtime_manager=runtime_manager,
                command_text_override=effective_override,
            )

        async def _handle_warnings(warnings: list[str]) -> None:
            await ctx.reply(B(f"⚠️ {' '.join(warnings)}"))

        undo_validator = (
            runtime_manager.validate_undo_target
            if runtime_manager is not None and target_guild_id is not None
            else None
        )

        await exec_pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            edit_message=response_msg,
            wait_for_undo=True,
            on_edit=_handle_edit,
            on_warnings=_handle_warnings,
            undo_validator=undo_validator,
        )

    async def run_pm_command(
        self,
        bot: Any,
        ctx: Any,
        *,
        prev_draft: PaymentDraft | None = None,
        receipt_starter: Callable[..., Awaitable[None]] | None = None,
        guild_state: Any = None,
        default_ledger: Any = None,
        available_scopes: list[dict] | None = None,
        runtime_manager: Any = None,
        llm_source_factory: Callable[..., Any] | None = None,
        llm_parser: Any = None,
        command_text_override: str | None = None,
    ) -> None:
        """Route a Discord !pm invocation through acquisition, preparation, and batch execution."""
        explicit_target: str | None = None
        if prev_draft is not None:
            effective_content = ctx.message.content
            if guild_state is not None:
                target_ledger = guild_state.get_ledger(prev_draft.ledger_id)
                if target_ledger is None:
                    await ctx.reply(B("Selected group no longer exists."))
                    return
            else:
                target_ledger = (
                    default_ledger if default_ledger is not None else self.ledger
                )
        else:
            explicit_target, stripped_content, flag_err = extract_group_flag(
                ctx.message.content
            )
            if flag_err is not None:
                await ctx.reply(B(flag_err))
                return
            effective_content = stripped_content

            if guild_state is not None:
                if explicit_target is not None:
                    resolved_ledger, resolve_err, _ = guild_state.resolve_target_ledger(
                        ctx.channel.id,
                        ctx.author.id,
                        explicit_target=explicit_target,
                    )
                    if resolve_err is not None or resolved_ledger is None:
                        await ctx.reply(
                            B(resolve_err or "Target ledger could not be resolved.")
                        )
                        return
                    target_ledger = resolved_ledger
                elif default_ledger is not None:
                    target_ledger = default_ledger
                else:
                    resolved_ledger, resolve_err, _ = guild_state.resolve_target_ledger(
                        ctx.channel.id,
                        ctx.author.id,
                    )
                    if resolve_err is not None or resolved_ledger is None:
                        await ctx.reply(
                            B(resolve_err or "Target ledger could not be resolved.")
                        )
                        return
                    target_ledger = resolved_ledger
            else:
                target_ledger = (
                    default_ledger if default_ledger is not None else self.ledger
                )

        attachments = getattr(ctx.message, "attachments", None)
        image_att = (
            None if prev_draft is not None else find_first_image_attachment(attachments)
        )
        audio_att = (
            None if prev_draft is not None else find_first_audio_attachment(attachments)
        )
        kind = classify(
            effective_content,
            has_image=(image_att is not None),
            has_audio=(audio_att is not None),
            prev_draft=prev_draft,
        )

        if kind == "image":
            title_hint = extract_title_hint(effective_content)
            starter = receipt_starter
            if starter is None:
                from payment.payment_logic import start_receipt_image_flow

                starter = start_receipt_image_flow
            starter_kwargs = _filter_supported_kwargs(
                starter,
                {
                    "guild_state": guild_state,
                    "default_ledger": target_ledger,
                    "explicit_target": explicit_target,
                },
            )
            await starter(ctx, image_att, title_hint, **starter_kwargs)
            return

        user_discord_map = (
            dict(guild_state.users) if guild_state is not None else None
        )
        scopes = available_scopes
        if scopes is None and guild_state is not None:
            scopes = guild_state.build_scopes_for_discord_user(ctx.author.id)

        if kind == "text":
            source = TextSource(
                target_ledger,
                base_currency=getattr(target_ledger, "base_currency", UNIFIED_CURRENCY),
            )
            result = await source.acquire(
                ctx, prev_draft=prev_draft, content_override=effective_content
            )
        elif kind == "audio":
            source = self._build_llm_source(
                target_ledger,
                guild_state=guild_state,
                scopes=scopes,
                explicit_locked=(explicit_target is not None),
                llm_source_factory=llm_source_factory,
                llm_parser=llm_parser,
            )
            result = await source.acquire(
                ctx,
                text=extract_title_hint(effective_content) or None,
                audio_attachment=audio_att,
                trigger_kind="pm_audio",
            )
        else:
            source = UISource(
                target_ledger,
                input_view_cls=self.input_view_cls,
                user_discord_map=user_discord_map,
                scopes=scopes,
            )
            result = await source.acquire(ctx, prev_draft=prev_draft)

        await self._finalize_acquired_result(
            bot,
            ctx,
            result,
            kind=kind,
            target_ledger=target_ledger,
            guild_state=guild_state,
            available_scopes=available_scopes,
            runtime_manager=runtime_manager,
            receipt_starter=receipt_starter,
            command_text_override=command_text_override,
        )

    async def run_nl_payment(
        self,
        bot: Any,
        ctx: Any,
        *,
        text: str | None = None,
        audio_attachment: Any = None,
        audio_speaker: str | None = None,
        referenced_text: str | None = None,
        referenced_speaker: str | None = None,
        trigger_kind: Literal["mention", "voice"] = "mention",
        guild_state: Any = None,
        default_ledger: Any = None,
        available_scopes: list[dict] | None = None,
        runtime_manager: Any = None,
        llm_source_factory: Callable[..., Any] | None = None,
        llm_parser: Any = None,
    ) -> None:
        """Run a natural-language mention or voice payment through LLMSource and batch execution."""
        if guild_state is not None:
            if default_ledger is not None:
                target_ledger = default_ledger
            else:
                resolved_ledger, resolve_err, _ = guild_state.resolve_target_ledger(
                    ctx.channel.id,
                    ctx.author.id,
                )
                if resolve_err is not None or resolved_ledger is None:
                    await ctx.reply(
                        B(resolve_err or "Target ledger could not be resolved.")
                    )
                    return
                target_ledger = resolved_ledger
        else:
            target_ledger = (
                default_ledger if default_ledger is not None else self.ledger
            )

        scopes = available_scopes
        if scopes is None and guild_state is not None:
            scopes = guild_state.build_scopes_for_discord_user(ctx.author.id)

        source = self._build_llm_source(
            target_ledger,
            guild_state=guild_state,
            scopes=scopes,
            explicit_locked=False,
            llm_source_factory=llm_source_factory,
            llm_parser=llm_parser,
        )
        result = await source.acquire(
            ctx,
            text=text,
            audio_attachment=audio_attachment,
            audio_speaker=audio_speaker,
            referenced_text=referenced_text,
            referenced_speaker=referenced_speaker,
            trigger_kind=trigger_kind,
        )

        await self._finalize_acquired_result(
            bot,
            ctx,
            result,
            kind="nl",
            target_ledger=target_ledger,
            guild_state=guild_state,
            available_scopes=available_scopes,
            runtime_manager=runtime_manager,
        )
