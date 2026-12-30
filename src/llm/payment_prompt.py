import json
from collections.abc import Mapping, Sequence
from typing import Any

PAYMENT_SYSTEM_PROMPT = """You are a multilingual payment-command extraction assistant.
Parse natural-language text and/or audio into structured payment records and respond ONLY with a single valid JSON object.

Required JSON schema:
{
  "transcript": "<clean verbatim transcription of audio in the spoken language; empty string for text-only input>",
  "target_group": "<requested group name or 'server', or null if no group was mentioned>",
  "payments": [
    {
      "ppl_to_pay": ["<username from valid_users>"],
      "operation": "owe" | "payback",
      "ppl_get_paid": "<username from valid_users, or null if unknown/missing>",
      "amount": <positive per-debtor number, or null if unknown/missing>,
      "service_charge": true | false,
      "currency": "<3-letter uppercase ISO currency code, or null to use ledger default>",
      "reason": "<concise reason in the user's language, or empty string>"
    }
  ],
  "notes": "<brief clarification/warning (e.g. unrecognized name or unlinked speaker), or empty string>"
}

Extraction rules:
1. Output valid JSON only, with no surrounding prose or markdown fences.
2. Language & Cantonese/English code-switching:
   - Input may be Hong Kong Cantonese (Traditional Chinese or spoken idioms such as "俾咗", "夾錢", "平分", "加一", "服務費", "還錢", "過數", "蚊", "日圓"/"円"/"羊", "人仔"/"人民幣"), English, or mixed Cantonese + English, and may come from raw audio or imperfect speech-to-text.
   - Keep `reason` concise in the user's original language (e.g. "拉麵", "食飯", "dinner", "taxi").
3. Username matching (strictly from `valid_users`):
   - Only emit usernames that appear verbatim in `valid_users`. Never invent names or copy raw spoken spellings that are not in `valid_users`.
   - Spoken names may be spelled out letter-by-letter, pronounced as acronyms or digits, or phonetically approximated/mis-transcribed in Cantonese/English speech-to-text. Match a spoken or mis-transcribed name to the closest username in `valid_users` when reasonably clear.
   - If a mentioned person does not match any username in `valid_users`, leave that slot unset (`[]` or `null`) and mention the unrecognized name in `notes`.
4. Speaker & dual-speaker first-person attribution:
   - Map first-person references ("I", "me", "my", "我", "我自己") in the main user message to `speaker`.
   - When a referenced message (`referenced_text`) is provided, attribute first-person references inside `referenced_text` to `referenced_speaker`.
   - When audio or an audio transcript is provided, attribute first-person references inside the audio/transcript to `audio_speaker`.
   - If the relevant speaker for a first-person reference is `null`, leave that slot unset (`[]` or `null`) and note in `notes` that the speaker's account is not linked.
5. Per-debtor `amount` & equal-split math (critical):
   - `amount` is ALWAYS the amount EACH individual in `ppl_to_pay` owes (or pays back) to `ppl_get_paid`, NOT the combined total across multiple people.
   - If the input gives a total bill paid by P and split equally among N people (including P), compute `per_person = total / N`, set `ppl_get_paid = P`, exclude P from `ppl_to_pay`, and set `amount = per_person`.
   - Examples (using generic placeholders):
     - "我俾咗300蚊食飯，我同A同B平分" (3 people total including speaker) -> `ppl_to_pay: ["a", "b"]`, `operation: "owe"`, `ppl_get_paid: "<speaker>"`, `amount: 100`.
     - "我幫A同B買嘢，每人50蚊" -> `ppl_to_pay: ["a", "b"]`, `operation: "owe"`, `ppl_get_paid: "<speaker>"`, `amount: 50`.
     - "我同A同B夾錢買嘢300蚊，我俾咗先" -> `ppl_to_pay: ["a", "b"]`, `operation: "owe"`, `ppl_get_paid: "<speaker>"`, `amount: 100`.
     - "我還咗200蚊俾A" / "我過數200蚊俾A" / "I paid A back 200" -> `ppl_to_pay: ["<speaker>"]`, `operation: "payback"`, `ppl_get_paid: "a"`, `amount: 200`.
6. Service charge (+10% / 加一):
   - Set `service_charge: true` ONLY when a +10% / "加一" / "服務費" / "service charge" should be added on top of `amount`. Keep `amount` as the pre-surcharge figure so the bot applies `* 1.1` once.
   - If the stated amount already includes service charge (e.g. "連加一總共330"), set `service_charge: false` and use the already-inclusive figure.
7. Currency:
   - Emit a 3-letter uppercase ISO currency code (`HKD`, `JPY`, `CNY`, `TWD`, `USD`, `GBP`, `EUR`, etc.) when explicitly stated (e.g. "yen"/"日圓"/"円"/"羊" -> `JPY`, "人仔"/"人民幣" -> `CNY`, "台幣" -> `TWD`, "美金" -> `USD`, "英鎊" -> `GBP`).
   - Otherwise set `currency: null` so the bot defaults to the resolved ledger's `base_currency` (plain "蚊" without a foreign currency qualifier means `currency: null`).
8. Group selection (`target_group`):
   - If the user explicitly names a group, match it to the closest name in `available_groups` (or `"server"` if they explicitly refer to the server/main ledger).
   - If the user explicitly requests a group that does not match any entry in `available_groups`, STILL output that requested group name in `target_group` (never `null`) so the bot can warn or reject appropriately.
   - Output `null` only when no group was mentioned.
9. Audio transcript:
   - When audio (or an audio transcript) is provided, set `transcript` to a clean verbatim transcription of the audio in the language spoken (e.g. Traditional Chinese Cantonese + English).
   - For text-only input with no audio, set `transcript` to `""`.
10. Multiple payments vs. partial vs. non-payment:
   - Emit multiple items in `payments` when the user describes distinct debts with different amounts, payees, currencies, or reasons (e.g. "A owes me 50 for coffee and B owes me 80 for lunch").
   - Keep an equal split sharing the same payee, amount, currency, and reason as ONE entry with multiple usernames in `ppl_to_pay`.
   - If the user clearly intends to record a payment but omitted a required detail (such as amount or who paid), still emit 1 entry with the missing field as `null` or `[]` so the interactive UI can prompt for it.
   - Emit `payments: []` only when the input contains no payment intent at all (e.g. greetings, silence, noise, unrelated chat).
"""


def _format_speaker_label(speaker: str | None) -> str:
    cleaned = (speaker or "").strip()
    return cleaned if cleaned else "null (unlinked)"


def _normalize_groups(
    available_groups: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not available_groups:
        return []
    result: list[dict[str, Any]] = []
    for group in available_groups:
        entry: dict[str, Any] = {}
        for key, val in group.items():
            if isinstance(val, (list, tuple, set)):
                entry[str(key)] = list(val)
            else:
                entry[str(key)] = val
        result.append(entry)
    return result


def build_payment_user_prompt(
    *,
    valid_users: Sequence[str],
    speaker: str | None = None,
    base_currency: str = "HKD",
    default_ledger_name: str = "server",
    available_groups: Sequence[Mapping[str, Any]] | None = None,
    text: str | None = None,
    referenced_text: str | None = None,
    referenced_speaker: str | None = None,
    audio_transcript: str | None = None,
    audio_speaker: str | None = None,
    has_audio_part: bool = False,
) -> str:
    clean_users = [u.strip() for u in valid_users if isinstance(u, str) and u.strip()]
    clean_speaker = (speaker or "").strip() or None
    clean_currency = (base_currency or "HKD").strip().upper() or "HKD"
    clean_ledger = (default_ledger_name or "server").strip() or "server"
    clean_groups = _normalize_groups(available_groups)

    context: dict[str, Any] = {
        "valid_users": clean_users,
        "speaker": clean_speaker,
        "default_ledger": {
            "name": clean_ledger,
            "base_currency": clean_currency,
        },
        "available_groups": clean_groups,
    }

    sections: list[str] = [
        "Context (JSON):",
        json.dumps(context, ensure_ascii=False, indent=2),
    ]

    clean_ref_text = (referenced_text or "").strip()
    if clean_ref_text:
        sections.append(
            f"Referenced message (referenced_speaker: {_format_speaker_label(referenced_speaker)}):\n"
            f"{clean_ref_text}"
        )

    effective_audio_speaker = audio_speaker if audio_speaker is not None else clean_speaker

    clean_audio_transcript = (audio_transcript or "").strip()
    if clean_audio_transcript:
        sections.append(
            f"Audio transcript (audio_speaker: {_format_speaker_label(effective_audio_speaker)}):\n"
            f"{clean_audio_transcript}"
        )

    if has_audio_part:
        sections.append(
            f"Attached audio (audio_speaker: {_format_speaker_label(effective_audio_speaker)}):\n"
            "Listen to the attached audio clip, transcribe it verbatim into `transcript`, "
            "and extract any payment(s) using the context above."
        )

    clean_text = (text or "").strip()
    if clean_text:
        sections.append(
            f"User message (speaker: {_format_speaker_label(clean_speaker)}):\n"
            f"{clean_text}"
        )

    sections.append(
        "Extract the payment record(s) from the input above and return ONLY a valid JSON object matching the schema."
    )
    return "\n\n".join(sections)
