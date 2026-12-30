#!/usr/bin/env python3
import argparse
import asyncio
import mimetypes
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = str(REPO_ROOT / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from llm import LLMError, extract_receipt  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Test and compare receipt Vision LLM extraction across providers."
    )
    parser.add_argument("image", help="Path to a local receipt image file.")
    parser.add_argument(
        "--provider",
        action="append",
        dest="provider",
        help=(
            "Provider to test (gemini, openai, deepseek). Repeatable. "
            "Defaults to LLM_IMAGE_PROVIDER, LLM_PROVIDER env var, or 'gemini'."
        ),
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model ID override applied to the requested provider(s).",
    )
    parser.add_argument(
        "--reasoning-effort",
        dest="reasoning_effort",
        default=None,
        help=(
            "Optional reasoning effort (none/off, minimal, low, medium, high, xhigh, max). "
            "Defaults to LLM_REASONING_EFFORT env var or provider default."
        ),
    )
    args = parser.parse_args(argv)
    if not args.provider:
        default_provider = (
            (os.getenv("LLM_IMAGE_PROVIDER") or "").strip()
            or (os.getenv("LLM_PROVIDER") or "").strip()
            or "gemini"
        )
        args.provider = [default_provider]
    return args


async def _run_providers(
    image_bytes: bytes,
    mime_type: str,
    providers: list[str],
    model: str | None,
    reasoning_effort: str | None,
) -> int:
    succeeded = 0
    for idx, provider in enumerate(providers):
        if idx > 0:
            print()
        print(f"=== Provider: {provider} ===")
        try:
            result = await extract_receipt(
                image_bytes=image_bytes,
                mime_type=mime_type,
                provider=provider,
                model=model,
                reasoning_effort=reasoning_effort,
            )
        except LLMError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            continue
        except Exception as exc:
            print(f"ERROR ({type(exc).__name__}): {exc}", file=sys.stderr)
            continue

        succeeded += 1
        item_sum = sum(item.price for item in result.extraction.items)
        print(f"provider:         {result.provider}")
        print(f"model:            {result.model}")
        print(f"reasoning_effort: {result.reasoning_effort}")
        print(f"latency_ms:       {result.latency_ms}")
        print("extraction:")
        print(result.extraction.model_dump_json(indent=2))
        print(f"item_sum:         {item_sum:.2f} {result.extraction.currency}")

    return 0 if succeeded > 0 else 1


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = parse_args(argv)
    image_path = Path(args.image)
    if not image_path.is_file():
        print(f"ERROR: Image file not found: {image_path}", file=sys.stderr)
        return 1

    mime_type, _ = mimetypes.guess_type(str(image_path))
    mime_type = mime_type or "image/jpeg"
    image_bytes = image_path.read_bytes()

    return asyncio.run(
        _run_providers(
            image_bytes=image_bytes,
            mime_type=mime_type,
            providers=args.provider,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
