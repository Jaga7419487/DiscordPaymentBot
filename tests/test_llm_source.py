from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from llm import (
    LLMConfigError,
    LLMError,
    ParsedPaymentEntry,
    PaymentParseExtraction,
    PaymentParseResult,
)
from payment.guild_runtime import GuildState
from payment.ledger import PaymentLedger
from payment.models import AcquireResult, PaymentDraft
from payment.parsing import MAX_AUDIO_BYTES
from payment.payment_ui import ConfirmBatchView, InputView
from payment.sources import LLMSource
from payment.sources.llm import (
    AudioDownloadError,
    SanitizedBatch,
    SanitizedEntry,
    download_audio_attachment,
    sanitize_parse_extraction,
)
from utils import B


class FakeMessage:
    def __init__(
        self,
        content: str = "",
        *,
        msg_id: int = 9001,
        return_self_on_edit: bool = True,
    ) -> None:
        self.id = msg_id
        self.content = content
        self._return_self_on_edit = return_self_on_edit
        self.edits: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []

    async def edit(self, **kwargs: Any):
        self.edits.append(kwargs)
        return self if self._return_self_on_edit else None

    async def reply(self, content: Any = None, **kwargs: Any):
        reply_msg = FakeMessage(content=str(content or ""))
        self.replies.append({"content": content, **kwargs, "message": reply_msg})
        return reply_msg


class FakeContext:
    def __init__(
        self,
        *,
        author_id: int = 100,
        author_name: str = "JagaDisplayName",
        content: str = "@bot alice owes me 50",
        msg_id: int = 5555,
    ) -> None:
        self.author = SimpleNamespace(
            id=author_id,
            name=author_name,
            display_name="SecretDiscordNick",
        )
        self.message = FakeMessage(content=content, msg_id=msg_id)
        self.replies: list[dict[str, Any]] = []

    async def reply(self, content: Any = None, **kwargs: Any) -> FakeMessage:
        msg = FakeMessage(content=str(content or ""))
        self.replies.append({"content": content, **kwargs, "message": msg})
        return msg


def _make_ledger(
    users: list[str],
    *,
    ledger_id: str = "main",
    name: str = "server",
    is_main: bool = True,
    base_currency: str = "HKD",
) -> PaymentLedger:
    return PaymentLedger(
        repo=SimpleNamespace(),
        initial_records={u: 0.0 for u in users},
        ledger_id=ledger_id,
        name=name,
        is_main=is_main,
        base_currency=base_currency,
    )


def _make_guild_state() -> GuildState:
    main_ledger = _make_ledger(
        ["jaga", "alice", "bob", "charlie"],
        ledger_id="main",
        name="server",
        is_main=True,
        base_currency="HKD",
    )
    japan_ledger = _make_ledger(
        ["jaga", "alice"],
        ledger_id="grp-japan",
        name="japan",
        is_main=False,
        base_currency="JPY",
    )
    secret_ledger = _make_ledger(
        ["alice", "bob"],
        ledger_id="grp-secret",
        name="secret",
        is_main=False,
        base_currency="USD",
    )
    return GuildState(
        guild_id="guild-1",
        active=True,
        setup_complete=True,
        users={"jaga": "100", "alice": "200", "bob": "300", "charlie": "400"},
        main_ledger=main_ledger,
        groups={
            "grp-japan": japan_ledger,
            "grp-secret": secret_ledger,
        },
    )


def _make_parse_result(
    payments: list[ParsedPaymentEntry],
    *,
    transcript: str = "",
    target_group: str | None = None,
    notes: str = "",
) -> PaymentParseResult:
    return PaymentParseResult(
        extraction=PaymentParseExtraction(
            transcript=transcript,
            target_group=target_group,
            payments=payments,
            notes=notes,
        ),
        provider="gemini",
        model="gemini-3.5-flash-lite",
        reasoning_effort=None,
        latency_ms=120,
    )


class FakeStreamResponse:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        delay_per_chunk: float = 0.0,
        on_chunk_yielded: list[int] | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks
        self._delay_per_chunk = delay_per_chunk
        self._on_chunk_yielded = on_chunk_yielded

    async def __aenter__(self) -> FakeStreamResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("GET", "https://cdn.discordapp.com/audio.ogg?hm=secret")
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError(
                f"Client error '{self.status_code}' for url '{req.url}'",
                request=req,
                response=resp,
            )

    async def aiter_bytes(self):
        for idx, chunk in enumerate(self._chunks):
            if self._delay_per_chunk > 0:
                await asyncio.sleep(self._delay_per_chunk)
            if self._on_chunk_yielded is not None:
                self._on_chunk_yielded.append(idx)
            yield chunk


class FakeAsyncClient:
    def __init__(self, response: FakeStreamResponse, *, calls: list[dict[str, Any]] | None = None) -> None:
        self._response = response
        self._calls = calls

    async def __aenter__(self) -> FakeAsyncClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, method: str, url: str) -> FakeStreamResponse:
        if self._calls is not None:
            self._calls.append({"method": method, "url": url})
        return self._response


def test_download_audio_attachment_enforces_size_before_and_during_stream() -> None:
    async def _run() -> None:
        # 1) attachment.size > MAX_AUDIO_BYTES raises AudioDownloadError without calling HTTP client
        factory_called = False

        def fail_if_called(**kwargs: Any):
            nonlocal factory_called
            factory_called = True
            raise AssertionError("HTTP client must not be constructed when size exceeds cap")

        oversized_att = SimpleNamespace(
            url="https://cdn.discordapp.com/attachments/1/2/huge.ogg",
            size=MAX_AUDIO_BYTES + 1,
            content_type="audio/ogg; codecs=opus",
            filename="huge.ogg",
        )
        with pytest.raises(AudioDownloadError, match=r"Audio file is too large \(max 15 MB\)\."):
            await download_audio_attachment(
                oversized_att,
                timeout_seconds=5.0,
                http_client_factory=fail_if_called,
            )
        assert factory_called is False

        # 2a) attachment.size is None, streamed chunks exceed default MAX_AUDIO_BYTES ->
        #     aborts mid-stream and raises exact "Audio file is too large (max 15 MB)."
        yielded_default: list[int] = []
        one_mb = b"a" * (1024 * 1024)
        resp_16mb = FakeStreamResponse(
            [one_mb] * 17,
            headers={"Content-Type": "audio/ogg; codecs=opus"},
            on_chunk_yielded=yielded_default,
        )
        none_size_att = SimpleNamespace(
            url="https://cdn.discordapp.com/attachments/1/2/voice.ogg",
            size=None,
            content_type="audio/ogg; codecs=opus",
            filename="voice.ogg",
        )
        with pytest.raises(AudioDownloadError, match=r"Audio file is too large \(max 15 MB\)\."):
            await download_audio_attachment(
                none_size_att,
                timeout_seconds=5.0,
                http_client_factory=lambda **kw: FakeAsyncClient(resp_16mb),
            )
        # Stopped on 16th chunk (index 15), never read 17th chunk (index 16)
        assert yielded_default == list(range(16))

        # 2b) attachment.size under-reported as 100, streamed chunks exceed custom max_bytes=200 -> aborts mid-stream
        yielded_small: list[int] = []
        resp_small_overflow = FakeStreamResponse(
            [b"x" * 90, b"y" * 90, b"z" * 90, b"w" * 90],
            headers={"Content-Type": "audio/ogg"},
            on_chunk_yielded=yielded_small,
        )
        underreported_att = SimpleNamespace(
            url="https://cdn.discordapp.com/attachments/1/2/sneaky.ogg",
            size=100,
            content_type="audio/ogg",
            filename="sneaky.ogg",
        )
        with pytest.raises(AudioDownloadError, match="too large"):
            await download_audio_attachment(
                underreported_att,
                timeout_seconds=5.0,
                max_bytes=200,
                http_client_factory=lambda **kw: FakeAsyncClient(resp_small_overflow),
            )
        assert yielded_small == [0, 1, 2]

        # 2c) Content-Length header exceeds max_bytes -> aborts before streaming chunks
        yielded_hdr: list[int] = []
        resp_hdr_overflow = FakeStreamResponse(
            [b"x" * 10],
            headers={"Content-Length": str(MAX_AUDIO_BYTES + 100), "Content-Type": "audio/ogg"},
            on_chunk_yielded=yielded_hdr,
        )
        with pytest.raises(AudioDownloadError, match=r"Audio file is too large \(max 15 MB\)\."):
            await download_audio_attachment(
                none_size_att,
                timeout_seconds=5.0,
                http_client_factory=lambda **kw: FakeAsyncClient(resp_hdr_overflow),
            )
        assert yielded_hdr == []

        # 3) 0-byte download raises AudioDownloadError
        resp_empty = FakeStreamResponse([], headers={"Content-Type": "audio/ogg"})
        with pytest.raises(AudioDownloadError, match="empty"):
            await download_audio_attachment(
                none_size_att,
                timeout_seconds=5.0,
                http_client_factory=lambda **kw: FakeAsyncClient(resp_empty),
            )

        # 4) HTTP error raises AudioDownloadError without leaking signed query string
        resp_403 = FakeStreamResponse([], status_code=403)
        with pytest.raises(AudioDownloadError) as exc_info:
            await download_audio_attachment(
                none_size_att,
                timeout_seconds=5.0,
                http_client_factory=lambda **kw: FakeAsyncClient(resp_403),
            )
        assert "403" in str(exc_info.value)
        assert "hm=secret" not in str(exc_info.value)

        # 5) Successful download normalizes MIME type and returns (bytes, mime_type, filename)
        calls: list[dict[str, Any]] = []
        resp_ok = FakeStreamResponse(
            [b"OggS", b"payload"],
            headers={"Content-Type": "audio/ogg; codecs=opus"},
        )
        audio_bytes, mime_type, filename = await download_audio_attachment(
            SimpleNamespace(
                url="https://cdn.discordapp.com/attachments/1/2/voice-message.ogg",
                size=11,
                content_type="application/octet-stream",
                filename="voice-message.ogg",
            ),
            timeout_seconds=5.0,
            http_client_factory=lambda **kw: FakeAsyncClient(resp_ok, calls=calls),
        )
        assert audio_bytes == b"OggSpayload"
        assert mime_type == "audio/ogg"
        assert filename == "voice-message.ogg"
        assert calls == [
            {
                "method": "GET",
                "url": "https://cdn.discordapp.com/attachments/1/2/voice-message.ogg",
            }
        ]

        # 6) Timeout during stream raises AudioDownloadError / TimeoutError cleanly
        resp_slow = FakeStreamResponse(
            [b"a", b"b"],
            headers={"Content-Type": "audio/ogg"},
            delay_per_chunk=0.1,
        )
        with pytest.raises((AudioDownloadError, TimeoutError)):
            await download_audio_attachment(
                none_size_att,
                timeout_seconds=0.03,
                http_client_factory=lambda **kw: FakeAsyncClient(resp_slow),
            )

    asyncio.run(_run())


def test_sanitize_parse_extraction_filters_unknown_users_self_owe_and_groups() -> None:
    guild_state = _make_guild_state()
    main_ledger = guild_state.main_ledger
    assert main_ledger is not None
    japan_ledger = guild_state.groups["grp-japan"]
    scopes = guild_state.build_scopes_for_discord_user(100)  # jaga: [main, japan]

    # 1) Unknown username dropped + warning emitted; multi-payer split strips payee;
    #    single self-owe clears ppl_to_pay; unsupported currency falls back to base_currency;
    #    amount rounded to 3 d.p. & reason collapsed/capped at 120 chars.
    extraction = PaymentParseExtraction(
        transcript="raw audio",
        target_group=None,
        payments=[
            ParsedPaymentEntry(
                ppl_to_pay=["jaga", "alice", "bob", "ghost"],
                operation="owe",
                ppl_get_paid="jaga",
                amount=33.3336,
                service_charge=True,
                currency="FAKECUR",
                reason="  dinner   " + ("x" * 150),
            ),
            ParsedPaymentEntry(
                ppl_to_pay=["jaga"],
                operation="owe",
                ppl_get_paid="jaga",
                amount=50.0,
                currency="JPY",
                reason="self owe",
            ),
            ParsedPaymentEntry(
                ppl_to_pay=["alice"],
                operation="payback",
                ppl_get_paid="unknown_payee",
                amount=0.0001,
                reason="tiny",
            ),
        ],
    )
    batch = sanitize_parse_extraction(
        extraction,
        guild_state=guild_state,
        default_ledger=main_ledger,
        scopes=scopes,
        explicit_locked=False,
    )
    assert isinstance(batch, SanitizedBatch)
    assert batch.target_ledger is main_ledger
    assert batch.unmatched_group_name is None
    assert len(batch.entries) == 3

    e0, e1, e2 = batch.entries
    assert isinstance(e0, SanitizedEntry)
    # "ghost" dropped and "jaga" stripped from multi-payer split
    assert e0.ppl_to_pay == ["alice", "bob"]
    assert e0.ppl_get_paid == "jaga"
    assert e0.amount == 33.334
    assert e0.currency == "HKD"
    assert e0.service_charge is True
    assert len(e0.reason) == 120
    assert "  " not in e0.reason
    assert e0.ledger_id == "main"
    assert e0.is_complete is True
    assert any("ghost" in w for w in e0.warnings)
    assert any("FAKECUR" in w for w in e0.warnings)
    assert any("ghost" in w for w in batch.warnings)

    # Single self-owe clears ppl_to_pay -> [] (incomplete for InputView)
    assert e1.ppl_to_pay == []
    assert e1.ppl_get_paid == "jaga"
    assert e1.currency == "JPY"
    assert e1.is_complete is False
    draft1 = e1.to_payment_draft()
    assert draft1.ppl_to_pay == "???"
    assert draft1.ppl_get_paid == "jaga"
    assert draft1.ledger_id == "main"

    # Unknown payee dropped -> None, tiny amount rounding to 0 -> None
    assert e2.ppl_to_pay == ["alice"]
    assert e2.operation_owe is False
    assert e2.ppl_get_paid is None
    assert e2.amount is None
    assert e2.is_complete is False
    assert any("unknown_payee" in w for w in e2.warnings)
    draft2 = e2.to_payment_draft()
    assert draft2.ppl_get_paid == "???"
    assert draft2.amount == 0.0

    # 2) Matched target_group switches target_ledger to authorized group, defaults currency to JPY,
    #    and distinguishes server user not in group ("charlie") vs unknown user ("stranger").
    group_extraction = PaymentParseExtraction(
        target_group="Japan",
        payments=[
            ParsedPaymentEntry(
                ppl_to_pay=["alice", "charlie", "stranger"],
                operation="owe",
                ppl_get_paid="jaga",
                amount=1200,
                currency=None,
                reason="ramen",
            )
        ],
    )
    group_batch = sanitize_parse_extraction(
        group_extraction,
        guild_state=guild_state,
        default_ledger=main_ledger,
        scopes=scopes,
        explicit_locked=False,
    )
    assert group_batch.target_ledger is japan_ledger
    assert group_batch.unmatched_group_name is None
    assert group_batch.entries[0].ppl_to_pay == ["alice"]
    assert group_batch.entries[0].currency == "JPY"
    assert group_batch.entries[0].ledger_id == "grp-japan"
    assert group_batch.entries[0].is_complete is True
    assert any("charlie" in w and "japan" in w.lower() for w in group_batch.entries[0].warnings)
    assert any("stranger" in w and "unknown" in w.lower() for w in group_batch.entries[0].warnings)

    # 3) target_group="server" switches back to main_ledger when default_ledger is japan
    server_batch = sanitize_parse_extraction(
        PaymentParseExtraction(
            target_group="server",
            payments=[
                ParsedPaymentEntry(
                    ppl_to_pay=["charlie"],
                    operation="owe",
                    ppl_get_paid="jaga",
                    amount=40,
                )
            ],
        ),
        guild_state=guild_state,
        default_ledger=japan_ledger,
        scopes=scopes,
        explicit_locked=False,
    )
    assert server_batch.target_ledger is main_ledger
    assert server_batch.entries[0].ledger_id == "main"
    assert server_batch.entries[0].currency == "HKD"
    assert server_batch.entries[0].ppl_to_pay == ["charlie"]

    # 4) Unauthorized group ("secret", exists in guild_state but caller is not a member / not in scopes)
    #    sets unmatched_group_name and falls back to default_ledger.
    unauth_batch = sanitize_parse_extraction(
        PaymentParseExtraction(
            target_group="secret",
            payments=[
                ParsedPaymentEntry(
                    ppl_to_pay=["alice"],
                    operation="owe",
                    ppl_get_paid="jaga",
                    amount=50,
                )
            ],
        ),
        guild_state=guild_state,
        default_ledger=main_ledger,
        scopes=scopes,
        explicit_locked=False,
    )
    assert unauth_batch.target_ledger is main_ledger
    assert unauth_batch.unmatched_group_name == "secret"
    assert any("secret" in w for w in unauth_batch.warnings)

    # 5) explicit_locked=True ignores target_group and stays on default_ledger
    locked_batch = sanitize_parse_extraction(
        PaymentParseExtraction(
            target_group="server",
            payments=[
                ParsedPaymentEntry(
                    ppl_to_pay=["alice"],
                    operation="owe",
                    ppl_get_paid="jaga",
                    amount=500,
                )
            ],
        ),
        guild_state=guild_state,
        default_ledger=japan_ledger,
        scopes=scopes,
        explicit_locked=True,
    )
    assert locked_batch.target_ledger is japan_ledger
    assert locked_batch.unmatched_group_name is None
    assert locked_batch.entries[0].ledger_id == "grp-japan"
    assert locked_batch.entries[0].currency == "JPY"

    # 6) target_group="server" with guild_state=None resolves main scope from scopes
    scope_only_server_batch = sanitize_parse_extraction(
        PaymentParseExtraction(
            target_group="server",
            payments=[
                ParsedPaymentEntry(
                    ppl_to_pay=["charlie"],
                    operation="owe",
                    ppl_get_paid="jaga",
                    amount=40,
                )
            ],
        ),
        guild_state=None,
        default_ledger=japan_ledger,
        scopes=scopes,
        explicit_locked=False,
    )
    assert scope_only_server_batch.target_ledger.ledger_id == "main"
    assert scope_only_server_batch.entries[0].ledger_id == "main"
    assert scope_only_server_batch.entries[0].currency == "HKD"
    assert scope_only_server_batch.entries[0].ppl_to_pay == ["charlie"]


def test_llm_source_zero_single_partial_and_batch_flows() -> None:
    async def _run() -> None:
        guild_state = _make_guild_state()
        main_ledger = guild_state.main_ledger
        assert main_ledger is not None
        scopes = guild_state.build_scopes_for_discord_user(100)

        def make_audio_client(payload: bytes = b"OggSaudio") -> Any:
            return lambda **kw: FakeAsyncClient(
                FakeStreamResponse(
                    [payload],
                    headers={"Content-Type": "audio/ogg; codecs=opus"},
                )
            )

        audio_att = SimpleNamespace(
            url="https://cdn.discordapp.com/attachments/1/2/voice.ogg",
            size=9,
            content_type="audio/ogg; codecs=opus",
            filename="voice.ogg",
        )

        # 0) Empty ledger guard before calling parser
        empty_ledger = _make_ledger([])
        parser_called = False

        async def should_not_run(**kwargs: Any) -> PaymentParseResult:
            nonlocal parser_called
            parser_called = True
            raise AssertionError("Parser must not be called for empty ledger")

        empty_ctx = FakeContext(author_id=100, content="@bot hi")
        empty_source = LLMSource(empty_ledger, parser=should_not_run)
        empty_res = await empty_source.acquire(empty_ctx, text="hi")
        assert parser_called is False
        assert empty_res.drafts == []
        assert empty_res.handled is True
        assert len(empty_ctx.replies) == 1
        assert "No registered users" in empty_ctx.replies[0]["content"]

        # 1) 0 payments (audio): edits status_msg with "Heard: ..." + "Couldn't find a payment..."
        async def zero_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result([], transcript="喂你好啊")

        ctx0 = FakeContext(author_id=100, content="")
        src0 = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            parser=zero_parser,
            http_client_factory=make_audio_client(),
        )
        res0 = await src0.acquire(ctx0, audio_attachment=audio_att, trigger_kind="voice")
        assert res0.drafts == []
        assert res0.handled is True
        assert res0.allows_edit is False
        assert len(ctx0.replies) == 1
        assert ctx0.replies[0]["content"] == B("🎙️ Listening and parsing payment...")
        status0 = ctx0.replies[0]["message"]
        assert len(status0.edits) == 1
        edit0 = status0.edits[0]["content"]
        assert 'Heard: "喂你好啊"' in edit0
        assert "Couldn't find a payment" in edit0

        # 1b) 0 payments (text-only): never shows "Heard:" even if LLM returned a transcript
        ctx0_text = FakeContext(author_id=100, content="@bot hello")
        src0_text = LLMSource(
            main_ledger,
            guild_state=guild_state,
            parser=zero_parser,  # scopes=None -> auto-builds from guild_state
        )
        res0_text = await src0_text.acquire(ctx0_text, text="hello", trigger_kind="mention")
        assert res0_text.handled is True
        assert ctx0_text.replies[0]["content"] == B("🤖 Parsing payment...")
        edit0_text = ctx0_text.replies[0]["message"].edits[0]["content"]
        assert "Heard:" not in edit0_text
        assert "Couldn't find a payment" in edit0_text

        # 2) 1 complete payment (audio): edits status_msg -> pre-filled InputView (Enter enabled, Heard shown);
        #    on Enter returns AcquireResult(drafts=[draft], allows_edit=True, command_text_override=...)
        recorded_views: list[InputView] = []

        class AutoEnterInputView(InputView):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                recorded_views.append(self)

            async def wait(self) -> bool:
                self.finished = True
                return False

        async def single_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice", "bob"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=100.0,
                        service_charge=True,
                        currency=None,
                        reason="食飯",
                    )
                ],
                transcript="我同alice同bob食飯300蚊加一我俾先",
            )

        ctx1 = FakeContext(author_id=100, content="!pm")
        src1 = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            input_view_cls=AutoEnterInputView,
            parser=single_parser,
            http_client_factory=make_audio_client(),
        )
        res1 = await src1.acquire(ctx1, audio_attachment=audio_att, trigger_kind="pm_audio")
        assert len(recorded_views) == 1
        v1 = recorded_views[0]
        assert v1.enter_btn.disabled is False
        assert 'Heard: "我同alice同bob食飯300蚊加一我俾先"' in (v1.embed_text.description or "")
        assert res1.allows_edit is True
        assert res1.handled is False
        assert res1.command_text_override == "!pm (audio) 我同alice同bob食飯300蚊加一我俾先"
        assert res1.drafts == [
            PaymentDraft(
                ppl_to_pay="alice,bob",
                operation_owe=True,
                ppl_get_paid="jaga",
                amount=100.0,
                service_charge=True,
                currency="HKD",
                reason="食飯",
                ledger_id="main",
            )
        ]

        # 2b) 1 complete payment with matched target_group ("japan")
        recorded_views.clear()

        async def group_single_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=1500.0,
                        reason="ramen",
                    )
                ],
                target_group="japan",
            )

        ctx_grp = FakeContext(author_id=100, content="@bot alice owes me 1500 ramen in japan")
        src_grp = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            input_view_cls=AutoEnterInputView,
            parser=group_single_parser,
        )
        res_grp = await src_grp.acquire(
            ctx_grp, text="alice owes me 1500 ramen in japan", trigger_kind="mention"
        )
        assert ctx_grp.replies[0]["content"] == B("🤖 Parsing payment...")
        assert len(recorded_views) == 1
        assert recorded_views[0].ledger_id == "grp-japan"
        assert recorded_views[0].base_currency == "JPY"
        assert res_grp.drafts[0].ledger_id == "grp-japan"
        assert res_grp.drafts[0].currency == "JPY"
        assert res_grp.command_text_override == "@bot alice owes me 1500 ramen in japan"

        # 2b-row4) Row-4 ledger switch inside InputView propagates switched ledger_id onto PaymentDraft
        japan_scope = next(s for s in scopes if s["ledgerId"] == "grp-japan")

        class Row4SwitchInputView(InputView):
            async def wait(self) -> bool:
                self.switch_ledger(japan_scope)
                self.finished = True
                return False

        async def main_single_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=200.0,
                        reason="sushi",
                    )
                ]
            )

        ctx_r4 = FakeContext(author_id=100, content="@bot alice owes me 200 sushi")
        src_r4 = LLMSource(
            main_ledger,
            guild_state=guild_state,
            input_view_cls=Row4SwitchInputView,
            parser=main_single_parser,
        )
        res_r4 = await src_r4.acquire(ctx_r4, text="alice owes me 200 sushi", trigger_kind="mention")
        assert len(res_r4.drafts) == 1
        assert res_r4.drafts[0].ledger_id == "grp-japan"
        assert res_r4.drafts[0].currency == "JPY"

        # 2c) 1 payment with unmatched explicit target_group opens InputView on default_ledger with warning
        recorded_views.clear()

        async def unmatched_single_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=50.0,
                        reason="tea",
                    )
                ],
                target_group="korea",
            )

        ctx_unmatched1 = FakeContext(author_id=100, content="@bot alice owes me 50 in korea")
        src_unmatched1 = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            input_view_cls=AutoEnterInputView,
            parser=unmatched_single_parser,
        )
        res_unmatched1 = await src_unmatched1.acquire(
            ctx_unmatched1, text="alice owes me 50 in korea", trigger_kind="mention"
        )
        assert len(recorded_views) == 1
        assert recorded_views[0].ledger_id == "main"
        assert "korea" in (recorded_views[0].embed_text.description or "")
        assert "defaulted to server" in (recorded_views[0].embed_text.description or "")
        assert res_unmatched1.drafts[0].ledger_id == "main"

        # 3) 1 partial payment (missing amount & unknown user): opens InputView with "0"/"???" and Enter disabled
        partial_init_state: dict[str, Any] = {}

        class PartialCaptureInputView(InputView):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                partial_init_state["pay_text"] = self.pay_text
                partial_init_state["paid_text"] = self.paid_text
                partial_init_state["amount_text"] = self.amount_text
                partial_init_state["enter_disabled"] = self.enter_btn.disabled
                partial_init_state["desc"] = self.embed_text.description

            async def wait(self) -> bool:
                self.cancelled = True
                return False

        async def partial_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["mystery_person"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=None,
                        reason="snacks",
                    )
                ]
            )

        ctx_part = FakeContext(author_id=100, content="@bot mystery owes me for snacks")
        src_part = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            input_view_cls=PartialCaptureInputView,
            parser=partial_parser,
        )
        res_part = await src_part.acquire(ctx_part, text="mystery owes me for snacks")
        assert partial_init_state["pay_text"] == "???"
        assert partial_init_state["paid_text"] == "jaga"
        assert partial_init_state["amount_text"] == "0"
        assert partial_init_state["enter_disabled"] is True
        assert "mystery_person" in partial_init_state["desc"]
        assert res_part.cancelled is True
        assert res_part.drafts == []

        # 4) 2+ valid payments -> ConfirmBatchView; Confirm All returns drafts with allows_edit=False
        captured_batch_views: list[ConfirmBatchView] = []

        class AutoConfirmBatchView(ConfirmBatchView):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                captured_batch_views.append(self)

            async def wait(self) -> bool:
                self.confirmed = True
                return False

        async def batch_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=50.0,
                        reason="coffee",
                    ),
                    ParsedPaymentEntry(
                        ppl_to_pay=["bob"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=80.0,
                        service_charge=True,
                        currency="JPY",
                        reason="lunch",
                    ),
                ],
                transcript="alice owes me 50 coffee, bob owes me 80 yen lunch plus 10%",
            )

        ctx_batch = FakeContext(author_id=100, content="")
        src_batch = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            confirm_batch_view_cls=AutoConfirmBatchView,
            parser=batch_parser,
            http_client_factory=make_audio_client(),
        )
        res_batch = await src_batch.acquire(
            ctx_batch, audio_attachment=audio_att, trigger_kind="voice"
        )
        assert len(captured_batch_views) == 1
        bv = captured_batch_views[0]
        assert "1. alice owe jaga $50 (coffee)" in (bv.embed_text.description or "")
        assert "2. bob owe jaga $80 (lunch) [+10%] [JPY]" in (bv.embed_text.description or "")
        assert "Heard:" in (bv.embed_text.description or "")
        assert res_batch.allows_edit is False
        assert res_batch.handled is False
        assert len(res_batch.drafts) == 2
        assert all(d.ledger_id == "main" for d in res_batch.drafts)
        assert res_batch.command_text_override == (
            "[voice] alice owes me 50 coffee, bob owes me 80 yen lunch plus 10%"
        )

        # 4a) 2+ valid payments targeting matched group ("japan") sets draft.ledger_id="grp-japan" on all drafts
        captured_batch_views.clear()

        async def group_batch_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=1000.0,
                        reason="ramen",
                    ),
                    ParsedPaymentEntry(
                        ppl_to_pay=["jaga"],
                        operation="payback",
                        ppl_get_paid="alice",
                        amount=500.0,
                        reason="ticket",
                    ),
                ],
                target_group="japan",
            )

        ctx_gb = FakeContext(author_id=100, content="@bot in japan ramen and ticket")
        src_gb = LLMSource(
            main_ledger,
            guild_state=guild_state,
            confirm_batch_view_cls=AutoConfirmBatchView,
            parser=group_batch_parser,
        )
        res_gb = await src_gb.acquire(ctx_gb, text="in japan ramen and ticket")
        assert len(captured_batch_views) == 1
        assert captured_batch_views[0].embed_text.title == "Confirm parsed payments [japan · JPY]"
        assert len(res_gb.drafts) == 2
        assert all(d.ledger_id == "grp-japan" for d in res_gb.drafts)
        assert all(d.currency == "JPY" for d in res_gb.drafts)

        # 4b) ConfirmBatchView Cancel and Timeout paths
        class AutoCancelBatchView(ConfirmBatchView):
            async def wait(self) -> bool:
                self.cancelled = True
                return False

        ctx_bcancel = FakeContext(author_id=100, content="@bot two payments")
        src_bcancel = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            confirm_batch_view_cls=AutoCancelBatchView,
            parser=batch_parser,
        )
        res_bcancel = await src_bcancel.acquire(ctx_bcancel, text="two payments")
        assert res_bcancel.cancelled is True
        assert res_bcancel.drafts == []

        class AutoTimeoutBatchView(ConfirmBatchView):
            async def wait(self) -> bool:
                return True

        ctx_btimeout = FakeContext(author_id=100, content="@bot two payments")
        src_btimeout = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            confirm_batch_view_cls=AutoTimeoutBatchView,
            parser=batch_parser,
        )
        res_btimeout = await src_btimeout.acquire(ctx_btimeout, text="two payments")
        assert res_btimeout.timed_out is True
        assert res_btimeout.drafts == []
        timeout_status = ctx_btimeout.replies[0]["message"]
        assert len(timeout_status.replies) == 1
        assert "Input closed." in timeout_status.replies[0]["content"]

        # 5) 2+ payments with unmatched explicit target_group -> edits status_msg with group error,
        #    returns AcquireResult(drafts=[], handled=True), NEVER opens ConfirmBatchView.
        batch_view_opened = False

        class FailIfOpenedBatchView(ConfirmBatchView):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                nonlocal batch_view_opened
                batch_view_opened = True
                super().__init__(*args, **kwargs)

        async def unmatched_batch_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=50.0,
                        reason="coffee",
                    ),
                    ParsedPaymentEntry(
                        ppl_to_pay=["bob"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=80.0,
                        reason="lunch",
                    ),
                ],
                transcript="in korea alice 50 bob 80",
                target_group="korea",
            )

        ctx_ub = FakeContext(author_id=100, content="")
        src_ub = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            confirm_batch_view_cls=FailIfOpenedBatchView,
            parser=unmatched_batch_parser,
            http_client_factory=make_audio_client(),
        )
        res_ub = await src_ub.acquire(ctx_ub, audio_attachment=audio_att, trigger_kind="voice")
        assert batch_view_opened is False
        assert res_ub.drafts == []
        assert res_ub.handled is True
        ub_edit = ctx_ub.replies[0]["message"].edits[0]["content"]
        assert 'Heard: "in korea alice 50 bob 80"' in ub_edit
        assert "Group 'korea' was not found or you are not a member." in ub_edit

        # 6) 2+ payments with 1 valid + 1 incomplete -> opens ConfirmBatchView with skipped warning
        captured_batch_views.clear()

        async def mixed_batch_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=50.0,
                        reason="coffee",
                    ),
                    ParsedPaymentEntry(
                        ppl_to_pay=["bob"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=None,
                        reason="lunch",
                    ),
                ]
            )

        ctx_mixed = FakeContext(author_id=100, content="@bot alice 50 coffee and bob lunch")
        src_mixed = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            confirm_batch_view_cls=AutoConfirmBatchView,
            parser=mixed_batch_parser,
        )
        res_mixed = await src_mixed.acquire(ctx_mixed, text="alice 50 coffee and bob lunch")
        assert len(captured_batch_views) == 1
        mixed_bv = captured_batch_views[0]
        assert len(mixed_bv.drafts) == 1
        assert any(
            "skipped parsed item #2" in w.lower() and "amount" in w.lower()
            for w in mixed_bv.warnings
        )
        assert "⚠️" in (mixed_bv.embed_text.description or "")
        assert len(res_mixed.drafts) == 1
        assert res_mixed.allows_edit is False

        # 7) 2+ payments with 0 valid + 3 partial -> falls back to InputView for first partial entry with note
        recorded_views.clear()

        async def all_partial_batch_parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=None,
                        reason="coffee",
                    ),
                    ParsedPaymentEntry(
                        ppl_to_pay=[],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=80.0,
                        reason="lunch",
                    ),
                    ParsedPaymentEntry(
                        ppl_to_pay=["bob"],
                        operation="owe",
                        ppl_get_paid=None,
                        amount=20.0,
                        reason="tea",
                    ),
                ]
            )

        class CancelCaptureInputView(InputView):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                recorded_views.append(self)

            async def wait(self) -> bool:
                self.cancelled = True
                return False

        ctx_allp = FakeContext(author_id=100, content="@bot coffee and lunch")
        src_allp = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            input_view_cls=CancelCaptureInputView,
            confirm_batch_view_cls=FailIfOpenedBatchView,
            parser=all_partial_batch_parser,
        )
        res_allp = await src_allp.acquire(ctx_allp, text="coffee and lunch")
        assert batch_view_opened is False
        assert len(recorded_views) == 1
        assert recorded_views[0].pay_text == "alice"
        assert recorded_views[0].paid_text == "jaga"
        assert recorded_views[0].amount_text == "0"
        assert recorded_views[0].enter_btn.disabled is True
        assert (
            "2 other parsed entries could not be completed and were skipped."
            in (recorded_views[0].embed_text.description or "")
        )
        assert res_allp.cancelled is True

    asyncio.run(_run())


def test_llm_source_command_text_overrides_and_parser_arguments() -> None:
    async def _run() -> None:
        guild_state = _make_guild_state()
        main_ledger = guild_state.main_ledger
        assert main_ledger is not None
        japan_ledger = guild_state.groups["grp-japan"]
        scopes = guild_state.build_scopes_for_discord_user(100)

        captured_calls: list[dict[str, Any]] = []

        async def recording_parser(**kwargs: Any) -> PaymentParseResult:
            captured_calls.append(kwargs)
            return _make_parse_result(
                [
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=50.0,
                        reason="coffee",
                    )
                ],
                transcript="長" * 250,
            )

        class QuickEnterView(InputView):
            async def wait(self) -> bool:
                self.finished = True
                return False

        audio_att = SimpleNamespace(
            url="https://cdn.discordapp.com/attachments/1/2/clip.ogg",
            size=8,
            content_type="audio/ogg",
            filename="clip.ogg",
        )
        audio_factory = lambda **kw: FakeAsyncClient(
            FakeStreamResponse([b"OggS1234"], headers={"Content-Type": "audio/ogg"})
        )

        # 1) Mention + audio with audio_speaker="" (unlinked audio author) forwarded verbatim
        src = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            input_view_cls=QuickEnterView,
            parser=recording_parser,
            http_client_factory=audio_factory,
        )
        ctx_mention_audio = FakeContext(author_id=100, content="<@999> in japan")
        res_ma = await src.acquire(
            ctx_mention_audio,
            text="in japan",
            audio_attachment=audio_att,
            audio_speaker="",
            referenced_text="earlier msg",
            referenced_speaker=None,
            trigger_kind="mention",
        )
        assert len(captured_calls) == 1
        call = captured_calls[0]
        # Payment usernames only — no Discord display name or ID
        assert call["valid_users"] == ["alice", "bob", "charlie", "jaga"]
        assert "SecretDiscordNick" not in call["valid_users"]
        assert call["speaker"] == "jaga"
        assert call["audio_speaker"] == ""  # MUST NOT coerce "" to None or speaker!
        assert call["referenced_text"] == "earlier msg"
        assert call["referenced_speaker"] is None
        assert call["base_currency"] == "HKD"
        assert call["default_ledger_name"] == "server"
        assert call["available_groups"] == [
            {"name": "japan", "base_currency": "JPY", "members": ["jaga", "alice"]}
        ]
        # command_text_override capped at 200 chars
        assert res_ma.command_text_override is not None
        assert res_ma.command_text_override.startswith("@bot (audio) ")
        assert len(res_ma.command_text_override) == 200

        # 2) explicit_locked=True passes only target_ledger.users and available_groups=None
        captured_calls.clear()
        src_locked = LLMSource(
            japan_ledger,
            guild_state=guild_state,
            scopes=scopes,
            explicit_locked=True,
            input_view_cls=QuickEnterView,
            parser=recording_parser,
            http_client_factory=audio_factory,
        )
        res_pm = await src_locked.acquire(
            FakeContext(author_id=100, content="!pm -g japan"),
            audio_attachment=audio_att,
            trigger_kind="pm_audio",
        )
        assert captured_calls[0]["valid_users"] == ["alice", "jaga"]
        assert captured_calls[0]["available_groups"] is None
        assert captured_calls[0]["base_currency"] == "JPY"
        assert captured_calls[0]["default_ledger_name"] == "japan"
        assert res_pm.command_text_override is not None
        assert res_pm.command_text_override.startswith("!pm (audio) ")
        assert len(res_pm.command_text_override) == 200

        # 3) trigger_kind="voice"
        res_voice = await src.acquire(
            FakeContext(author_id=100, content=""),
            audio_attachment=audio_att,
            trigger_kind="voice",
        )
        assert res_voice.command_text_override is not None
        assert res_voice.command_text_override.startswith("[voice] ")
        assert len(res_voice.command_text_override) == 200

        # 4) trigger_kind="mention" without audio uses ctx.message.content verbatim
        res_text = await src.acquire(
            FakeContext(author_id=100, content="<@999> alice owes me 50"),
            text="alice owes me 50",
            trigger_kind="mention",
        )
        assert res_text.command_text_override == "<@999> alice owes me 50"

    asyncio.run(_run())


def test_llm_source_errors_timeout_budget_and_secret_redaction(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_gemini = "AIzaSySecretKeyForTest1234567890"
    secret_openai = "sk-proj-SecretOpenAIKey9876543210"
    monkeypatch.setenv("GEMINI_API_KEY", secret_gemini)
    monkeypatch.setenv("OPENAI_API_KEY", secret_openai)

    async def _run() -> None:
        ledger = _make_ledger(["jaga", "alice"])
        audio_att = SimpleNamespace(
            url="https://cdn.discordapp.com/attachments/1/2/voice.ogg",
            size=10,
            content_type="audio/ogg",
            filename="voice.ogg",
        )

        # 1) DeepSeek LLMConfigError preserves actionable message cleanly
        deepseek_msg = (
            "Audio payment parsing is not supported by provider 'deepseek'. "
            "Set LLM_AUDIO_PROVIDER=gemini or openai in .env."
        )

        async def deepseek_cfg_parser(**kwargs: Any) -> PaymentParseResult:
            raise LLMConfigError(deepseek_msg)

        ctx_ds = FakeContext(author_id=100, content="!pm")
        src_ds = LLMSource(
            ledger,
            parser=deepseek_cfg_parser,
            http_client_factory=lambda **kw: FakeAsyncClient(
                FakeStreamResponse([b"OggS123456"], headers={"Content-Type": "audio/ogg"})
            ),
        )
        res_ds = await src_ds.acquire(ctx_ds, audio_attachment=audio_att, trigger_kind="pm_audio")
        assert res_ds.drafts == []
        assert res_ds.handled is True
        ds_edit = ctx_ds.replies[0]["message"].edits[0]["content"]
        assert "deepseek" in ds_edit.lower()
        assert "LLM_AUDIO_PROVIDER=gemini or openai" in ds_edit

        # 2) LLMError containing API keys must NOT leak secrets into Discord or logs
        async def leaky_error_parser(**kwargs: Any) -> PaymentParseResult:
            raise LLMError(
                f"Upstream error with key={secret_gemini} and Bearer {secret_openai}"
            )

        ctx_leak = FakeContext(author_id=100, content="@bot alice owes me 50")
        src_leak = LLMSource(ledger, parser=leaky_error_parser)
        with caplog.at_level(logging.ERROR, logger="DiscordPaymentBot"):
            res_leak = await src_leak.acquire(ctx_leak, text="alice owes me 50")
        assert res_leak.drafts == []
        assert res_leak.handled is True
        leak_edit = ctx_leak.replies[0]["message"].edits[0]["content"]
        assert secret_gemini not in leak_edit
        assert secret_openai not in leak_edit
        assert secret_gemini not in caplog.text
        assert secret_openai not in caplog.text

        # 2b) LLMConfigError accidentally carrying a secret redacts it in Discord and logs
        async def leaky_cfg_parser(**kwargs: Any) -> PaymentParseResult:
            raise LLMConfigError(f"Invalid api_key={secret_gemini} for provider")

        ctx_cfg_leak = FakeContext(author_id=100, content="@bot alice owes me 50")
        src_cfg_leak = LLMSource(ledger, parser=leaky_cfg_parser)
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="DiscordPaymentBot"):
            res_cfg_leak = await src_cfg_leak.acquire(ctx_cfg_leak, text="alice owes me 50")
        assert res_cfg_leak.handled is True
        cfg_leak_edit = ctx_cfg_leak.replies[0]["message"].edits[0]["content"]
        assert secret_gemini not in cfg_leak_edit
        assert "[REDACTED]" in cfg_leak_edit
        assert secret_gemini not in caplog.text

        # 2c) Missing-env LLMConfigError and normal words ending in 'key' are preserved intact
        missing_env_msg = (
            "Missing required environment variable GEMINI_API_KEY for provider 'gemini'."
        )

        async def missing_env_parser(**kwargs: Any) -> PaymentParseResult:
            raise LLMConfigError(missing_env_msg)

        ctx_missing = FakeContext(author_id=100, content="@bot alice owes me 50")
        src_missing = LLMSource(ledger, parser=missing_env_parser)
        res_missing = await src_missing.acquire(ctx_missing, text="alice owes me 50")
        assert res_missing.handled is True
        assert missing_env_msg in ctx_missing.replies[0]["message"].edits[0]["content"]

        # 3) AudioDownloadError (> 15 MB) edits status_msg cleanly without calling parser
        parser_invoked = False

        async def never_called_parser(**kwargs: Any) -> PaymentParseResult:
            nonlocal parser_invoked
            parser_invoked = True
            raise AssertionError("Parser must not run after download error")

        big_att = SimpleNamespace(
            url="https://cdn.discordapp.com/attachments/1/2/huge.ogg",
            size=MAX_AUDIO_BYTES + 1,
            content_type="audio/ogg",
            filename="huge.ogg",
        )
        ctx_big = FakeContext(author_id=100, content="!pm")
        src_big = LLMSource(ledger, parser=never_called_parser)
        res_big = await src_big.acquire(ctx_big, audio_attachment=big_att, trigger_kind="pm_audio")
        assert parser_invoked is False
        assert res_big.drafts == []
        assert res_big.handled is True
        assert "15 MB" in ctx_big.replies[0]["message"].edits[0]["content"]

        # 4) Shared timeout budget across audio download + LLM parsing
        seen_remaining: list[float] = []

        async def slow_parser(**kwargs: Any) -> PaymentParseResult:
            seen_remaining.append(float(kwargs["timeout_seconds"]))
            await asyncio.sleep(0.5)
            return _make_parse_result([])

        ctx_to = FakeContext(author_id=100, content="!pm")
        src_to = LLMSource(
            ledger,
            parser=slow_parser,
            timeout_seconds=0.25,
            http_client_factory=lambda **kw: FakeAsyncClient(
                FakeStreamResponse(
                    [b"OggS", b"data"],
                    headers={"Content-Type": "audio/ogg"},
                    delay_per_chunk=0.05,
                )
            ),
        )
        res_to = await src_to.acquire(ctx_to, audio_attachment=audio_att, trigger_kind="pm_audio")
        assert res_to.drafts == []
        assert res_to.handled is True
        assert len(seen_remaining) == 1
        # Download took ~0.10s, so parser received strictly less than full 0.25s budget
        assert 0 < seen_remaining[0] < 0.20
        to_edit = ctx_to.replies[0]["message"].edits[0]["content"]
        assert "timed out" in to_edit.lower()

    asyncio.run(_run())


def test_llm_source_export_and_import_isolation() -> None:
    res = AcquireResult(drafts=[], errors=[], allows_edit=False)
    assert res.handled is False
    assert res.command_text_override is None

    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PAYMENT_CHANNEL_ID", "LOG_CHANNEL_ID", "BOT_OWNER_ID")
    }
    env["PYTHONPATH"] = src_dir
    script = (
        "import sys; "
        "import payment.models; "
        "import payment.sources.llm; "
        "import payment.sources; "
        "from payment.sources import LLMSource; "
        "assert LLMSource is payment.sources.llm.LLMSource; "
        "assert 'firebase_manager' not in sys.modules, 'firebase_manager imported'; "
        "assert 'payment.payment_logic' not in sys.modules, 'payment_logic imported'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "OK"


def test_llm_source_mixed_batch_warning_indices_match_displayed_payments() -> None:
    async def _run() -> None:
        guild_state = _make_guild_state()
        main_ledger = guild_state.main_ledger
        assert main_ledger is not None
        scopes = guild_state.build_scopes_for_discord_user(100)

        captured_views: list[ConfirmBatchView] = []

        class AutoConfirmBatchView(ConfirmBatchView):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                captured_views.append(self)

            async def wait(self) -> bool:
                self.confirmed = True
                return False

        async def parser(**kwargs: Any) -> PaymentParseResult:
            return _make_parse_result(
                [
                    # Raw item #1: incomplete (missing amount) -> skipped
                    ParsedPaymentEntry(
                        ppl_to_pay=["charlie"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=None,
                        reason="drinks",
                    ),
                    # Raw item #2: valid with warning (unknown user 'ghost' dropped) -> displayed as Payment #1
                    ParsedPaymentEntry(
                        ppl_to_pay=["alice", "ghost"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=50.0,
                        reason="coffee",
                    ),
                    # Raw item #3: valid without warning -> displayed as Payment #2
                    ParsedPaymentEntry(
                        ppl_to_pay=["bob"],
                        operation="owe",
                        ppl_get_paid="jaga",
                        amount=80.0,
                        reason="lunch",
                    ),
                ]
            )

        ctx = FakeContext(
            author_id=100,
            content="@bot charlie drinks, alice and ghost 50 coffee, bob 80 lunch",
        )
        source = LLMSource(
            main_ledger,
            guild_state=guild_state,
            scopes=scopes,
            confirm_batch_view_cls=AutoConfirmBatchView,
            parser=parser,
        )
        res = await source.acquire(
            ctx,
            text="charlie drinks, alice and ghost 50 coffee, bob 80 lunch",
        )

        assert len(res.drafts) == 2
        assert len(captured_views) == 1
        bv = captured_views[0]
        desc = bv.embed_text.description or ""
        assert "1. alice owe jaga $50 (coffee)" in desc
        assert "2. bob owe jaga $80 (lunch)" in desc

        assert any(
            w.startswith("Payment #1:") and "ghost" in w for w in bv.warnings
        ), f"Expected Payment #1 warning for 'ghost', got: {bv.warnings!r}"
        assert not any(
            w.startswith("Entry 2:") or w.startswith("Payment #2:")
            for w in bv.warnings
        ), f"Warning misidentified displayed payment #2: {bv.warnings!r}"
        assert any(
            w.startswith("Skipped parsed item #1:") and "missing amount" in w
            for w in bv.warnings
        ), f"Expected Skipped parsed item #1 warning, got: {bv.warnings!r}"
        assert "⚠️ Payment #1:" in desc
        assert "⚠️ Skipped parsed item #1:" in desc

    asyncio.run(_run())
