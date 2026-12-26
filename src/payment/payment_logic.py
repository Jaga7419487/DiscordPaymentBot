from __future__ import annotations

from constants import (
    APP_PUBLIC_URL,
    LOG_CHANNEL_ID,
    LOG_SHOW_NUMBER,
    TIMEZONE,
)
from firebase_manager import get_firebase_manager
from payment.currency import exchange_currency
from payment.formatting import record_to_text
from payment.ledger import PaymentLedger
from payment.models import PaymentDraft
from payment.parsing import IMAGE_EXTENSIONS, find_first_image_attachment
from payment.pipeline import PaymentPipeline
from session_service import (
    create_receipt_session,
    default_event_bus,
    get_default_store,
    process_receipt_session,
    track_background_task,
)
from utils import B, get_mapped_name

__all__ = [
    "IMAGE_EXTENSIONS",
    "find_first_image_attachment",
    "exchange_currency",
    "init_payment_runtime",
    "set_default_runtime",
    "get_default_ledger",
    "get_default_pipeline",
    "start_receipt_image_flow",
    "payment_system",
    "show_payment_record",
    "refetch_payment_record",
    "show_logs",
    "create_user",
    "delete_user",
]

_default_ledger: PaymentLedger | None = None
_default_pipeline: PaymentPipeline | None = None


def set_default_runtime(
    ledger: PaymentLedger | None,
    pipeline: PaymentPipeline | None,
) -> None:
    """Register (or clear) the process-wide default PaymentLedger and PaymentPipeline."""
    global _default_ledger, _default_pipeline
    _default_ledger = ledger
    _default_pipeline = pipeline


def init_payment_runtime() -> tuple[PaymentLedger, PaymentPipeline]:
    """Initialize Firestore-backed PaymentLedger + PaymentPipeline and start the sync worker."""
    firebase_mgr = get_firebase_manager()
    ledger = PaymentLedger(firebase_mgr)
    ledger.load()
    ledger.start_worker()
    pipeline = PaymentPipeline(
        ledger,
        firebase_mgr,
        task_tracker=track_background_task,
    )
    set_default_runtime(ledger, pipeline)
    return ledger, pipeline


def get_default_ledger() -> PaymentLedger:
    """Return the configured default PaymentLedger or fail fast if uninitialized."""
    if _default_ledger is None:
        raise RuntimeError(
            "Payment ledger runtime is not initialized. "
            "Call init_payment_runtime() or set_default_runtime() first."
        )
    return _default_ledger


def get_default_pipeline() -> PaymentPipeline:
    """Return the configured default PaymentPipeline or fail fast if uninitialized."""
    if _default_pipeline is None:
        raise RuntimeError(
            "Payment pipeline runtime is not initialized. "
            "Call init_payment_runtime() or set_default_runtime() first."
        )
    return _default_pipeline


def show_payment_record(author_id=None) -> str:
    """
    Shows the payment records in a formatted string.

    Args:
        author_id (int, optional): The Discord user id of the command sender. Defaults to None.

    Returns:
        str: A formatted string of payment records, or an error message.
    """
    return get_default_ledger().format_records(author_id)


def refetch_payment_record() -> None:
    """Re-fetch payment records from Firebase into the default ledger."""
    get_default_ledger().refetch()


def show_logs(message: list[str]) -> str:
    """
    Show command history with optional filters.

    Args:
        message: A split command message.

    Returns:
        str: The formatted log history.
    """
    # TODO: command/ui for showing all logs
    # no filter checking for now
    try:
        command_type: str | None = "payment"
        n = LOG_SHOW_NUMBER  # Default value

        if len(message) > 1:
            # Case 1: !history command_type number
            if len(message) > 2 and message[1].isalpha() and message[2].isdigit():
                command_type = message[1]
                n = int(message[2]) if 0 < int(message[2]) < 50 else LOG_SHOW_NUMBER

            # Case 2: !history command_type
            elif message[1].isalpha():
                command_type = message[1]

            # Case 3: !history number
            elif message[1].isdigit():
                n = int(message[1]) if 0 < int(message[1]) < 50 else LOG_SHOW_NUMBER

        # Case 4: !history (default, handled by initial values)
    except ValueError:
        return B(
            "Please enter a valid number between 1 and 50. Syntax: !history [command_type] [number]"
        )

    if command_type == "all":
        command_type = None

    logs = get_firebase_manager().get_logs(n, command_type)
    log_list = []
    for log in logs:
        if command_type == "payment":
            log_list.append(
                record_to_text(
                    log["enteredBy"],
                    log["payers"],
                    log["operation"],
                    log["payees"],
                    log["amount"],
                    log["reason"],
                    timestamp=log["timestamp"],
                    cancelled=log["cancelled"],
                )
            )
        else:
            log_list.append(
                f"[{log['timestamp'].strftime('%Y-%m-%d %H:%M:%S')}] {B(log['channel'])} {log['enteredBy']}: {log['command']}"
            )
    return "\n".join(reversed(log_list)) or B("No logs found")


async def create_user(bot, message) -> str:
    """
    Create a new user.

    Args:
        bot: The Discord bot instance.
        message: The command message from the user.

    Returns:
        str: The result of the user creation.
    """
    msg = message.message.content.lower().split()
    if len(msg) < 2:
        return B("Please enter a name for the new user")

    name = msg[1]
    ok, response = get_default_ledger().create_user(
        name, message.message.created_at.astimezone(TIMEZONE)
    )
    if ok:
        await bot.get_channel(LOG_CHANNEL_ID).send(
            f"{message.author.name}: Created new person: {name}"
        )
    return response


async def delete_user(bot, message) -> str:
    """
    Delete a user if they have no debts.

    Args:
        bot: The Discord bot instance.
        message: The command message from the user.

    Returns:
        str: The result of the user deletion.
    """
    msg = message.message.content.lower().split()
    if len(msg) < 2:
        return B("Please enter a name for the user to delete")

    name = msg[1]
    ok, response = get_default_ledger().delete_user(name)
    if ok:
        await bot.get_channel(LOG_CHANNEL_ID).send(
            f"{message.author.name}: Deleted person: {name}"
        )
    return response


async def start_receipt_image_flow(
    message,
    attachment,
    title_hint: str,
    *,
    users: list[str] | None = None,
) -> None:
    """Create a receipt splitting session, reply with its web URL, and schedule extraction."""
    public_url = (APP_PUBLIC_URL or "").strip().rstrip("/")
    if not public_url:
        await message.reply(
            B("Receipt image splitting is not configured: APP_PUBLIC_URL is not set.")
        )
        return

    valid_users = list(users) if users is not None else get_default_ledger().users
    mapped_name = get_mapped_name(message.author.id)
    default_payer = mapped_name if mapped_name in valid_users else None

    discord_info = {
        "userId": str(message.author.id),
        "userName": message.author.name,
        "channelId": str(message.channel.id),
        "messageId": str(message.message.id),
    }

    store = get_default_store()
    doc = await create_receipt_session(
        store,
        default_event_bus,
        discord_info=discord_info,
        image_url=attachment.url,
        users=valid_users,
        default_payer=default_payer,
        title_hint=title_hint,
    )
    session_id = doc["sessionId"]
    session_url = f"{public_url}/session/{session_id}"

    await message.reply(
        f"🧾 Receipt received! Open this link to review and split:\n"
        f"{session_url}\n"
        f"-# This link expires in 2 hours."
    )

    track_background_task(
        process_receipt_session(
            session_id=session_id,
            image_url=attachment.url,
            attachment_content_type=getattr(attachment, "content_type", None),
            title_hint=title_hint,
            store=store,
            event_bus=default_event_bus,
        )
    )


async def payment_system(bot, message, prev_input=None) -> None:
    """
    Process a payment command and update the payment records.

    Args:
        bot: The Discord bot instance.
        message: The command message from the user.
        prev_input: Previous parsed input (PaymentDraft or legacy dict) for edit flow.

    Returns:
        None.
    """
    prev_draft: PaymentDraft | None
    if prev_input is None or isinstance(prev_input, PaymentDraft):
        prev_draft = prev_input
    else:
        prev_draft = PaymentDraft(
            ppl_to_pay=prev_input["ppl_to_pay"],
            operation_owe=prev_input["operation_owe"],
            ppl_get_paid=prev_input["ppl_get_paid"],
            amount=float(prev_input["amount"]),
            service_charge=prev_input["service_charge"],
            currency=prev_input["currency"],
            reason=prev_input["reason"],
        )

    await get_default_pipeline().run_pm_command(
        bot,
        message,
        prev_draft=prev_draft,
        receipt_starter=start_receipt_image_flow,
    )
