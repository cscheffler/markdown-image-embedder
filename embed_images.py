#!/usr/bin/env python3
"""
Embed local image assets into Markdown files as data URIs.

The script accepts the path to a Markdown file, creates a ``.bak`` backup copy,
then replaces any image references that point at local files with inline
``data:`` URIs. Optional ``--max-width``/``--max-height`` flags can downsample
oversized images before embedding so the resulting document stays manageable.
Use ``--max-bytes`` to set an upper bound on the Base64 payload size for every
embedded image (including existing inline ``data:`` URIs); the script will
iteratively resample until the limit is met.
"""
from __future__ import annotations

import argparse
import binascii
import base64
import mimetypes
import math
import shutil
import sys
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple


@dataclass
class ImageMatch:
    start: int
    end: int
    alt_text: str
    destination_raw: str
    original: str


def iter_image_matches(markdown: str) -> Iterable[ImageMatch]:
    """
    Yield Markdown image references found in *markdown* text.

    This performs a light-weight parse that handles nested parentheses and
    returns the raw destination block (URL + optional title) for downstream
    processing. Image references using reference-style links are ignored.
    """
    index = 0
    length = len(markdown)

    while True:
        start = markdown.find("![", index)
        if start == -1:
            return

        alt_start = start + 2
        alt_end = markdown.find("]", alt_start)
        if alt_end == -1:
            return

        if alt_end + 1 >= length or markdown[alt_end + 1] != "(":
            index = alt_end + 1
            continue

        dest_start = alt_end + 2
        depth = 1
        pos = dest_start
        while pos < length and depth:
            char = markdown[pos]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            pos += 1

        if depth != 0:
            # Unbalanced parentheses; no further valid matches expected.
            return

        destination_raw = markdown[dest_start : pos - 1]
        original = markdown[start:pos]
        yield ImageMatch(
            start=start,
            end=pos,
            alt_text=markdown[alt_start:alt_end],
            destination_raw=destination_raw,
            original=original,
        )

        index = pos


def split_destination(destination_block: str) -> Tuple[str, Optional[str]]:
    """
    Split a destination block into (url, title).

    The destination block may contain an optional quoted title. URLs wrapped in
    angle brackets ``<...>`` are unwrapped, as per Basic Markdown rules.
    """
    block = destination_block.strip()
    if not block:
        return "", None

    title: Optional[str] = None

    if block.startswith("<"):
        closing = block.find(">")
        if closing != -1:
            url = block[1:closing]
            remainder = block[closing + 1 :].strip()
        else:
            url = block
            remainder = ""
    else:
        parts = block.split(None, 1)
        url = parts[0]
        remainder = parts[1].strip() if len(parts) > 1 else ""

    if remainder:
        first = remainder[0]
        last = remainder[-1]
        if (first == last and first in {'"', "'"}) or (first == "(" and last == ")"):
            title = remainder[1:-1]
        else:
            title = remainder

    return url.strip(), title


def _positive_int(value: str) -> int:
    try:
        parsed = int(value, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected integer, got '{value}'") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be positive")
    return parsed


def build_data_uri(
    image_path: Path,
    cache: Dict[Tuple[Path, Optional[int], Optional[int], Optional[int]], str],
    max_width: Optional[int],
    max_height: Optional[int],
    max_bytes: Optional[int],
) -> str:
    """
    Return a data URI for *image_path*, optionally resizing before encoding.
    """
    cache_key = (image_path, max_width, max_height, max_bytes)
    if cache_key in cache:
        return cache[cache_key]

    mime, _ = mimetypes.guess_type(str(image_path))
    if not mime:
        mime = "application/octet-stream"

    format_hint = _format_from_mime(mime)

    try:
        binary = image_path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"Failed to read image '{image_path}': {exc}") from exc

    encoded = base64.b64encode(binary).decode("ascii")

    if not (max_width or max_height or max_bytes):
        data_uri = f"data:{mime};base64,{encoded}"
        cache[cache_key] = data_uri
        return data_uri

    if max_bytes and len(encoded) <= max_bytes and not (max_width or max_height):
        data_uri = f"data:{mime};base64,{encoded}"
        cache[cache_key] = data_uri
        return data_uri

    encoded = _load_and_encode_image(
        image_path=image_path,
        image_bytes=None,
        format_hint=format_hint,
        max_width=max_width,
        max_height=max_height,
        max_bytes=max_bytes,
    )

    data_uri = f"data:{mime};base64,{encoded}"
    cache[cache_key] = data_uri
    return data_uri


def _guess_pillow_format(image_path: Path) -> str:
    suffix = image_path.suffix.lower().lstrip(".")
    if not suffix:
        return "PNG"
    mapping = {
        "jpg": "JPEG",
        "jpeg": "JPEG",
        "png": "PNG",
        "gif": "GIF",
        "bmp": "BMP",
        "tif": "TIFF",
        "tiff": "TIFF",
        "webp": "WEBP",
    }
    return mapping.get(suffix, suffix.upper())


def _format_from_mime(mime: Optional[str]) -> Optional[str]:
    if not mime:
        return None
    major, _, minor = mime.partition("/")
    if major != "image" or not minor:
        return None
    mapping = {
        "jpeg": "JPEG",
        "jpg": "JPEG",
        "png": "PNG",
        "gif": "GIF",
        "bmp": "BMP",
        "webp": "WEBP",
        "tiff": "TIFF",
        "tif": "TIFF",
    }
    return mapping.get(minor.lower(), minor.upper())


def _image_to_bytes(image, format_for_save: str) -> bytes:
    buffer = BytesIO()
    save_kwargs = {"format": format_for_save}
    if format_for_save.upper() == "JPEG" and image.mode not in {"L", "RGB", "CMYK"}:
        image = image.convert("RGB")
    image.save(buffer, **save_kwargs)
    return buffer.getvalue()


def _split_data_uri(data_uri: str) -> Optional[Tuple[str, str]]:
    if not data_uri.lower().startswith("data:"):
        return None

    header_and_params, sep, payload = data_uri[5:].partition(",")
    if not sep:
        return None

    if not payload:
        return None

    parts = header_and_params.split(";") if header_and_params else []
    mime = parts[0] if parts and "/" in parts[0] else ""
    params = [p.lower() for p in parts[1:]] if parts else []
    if "base64" not in params:
        return None

    if not mime:
        mime = "application/octet-stream"

    return mime, payload


def _process_inline_data_uri(
    data_uri: str,
    max_width: Optional[int],
    max_height: Optional[int],
    max_bytes: Optional[int],
) -> Tuple[str, bool]:
    constraints = bool(max_width or max_height or max_bytes)
    if not constraints:
        return data_uri, False

    parsed = _split_data_uri(data_uri)
    if parsed is None:
        raise RuntimeError("Inline data URI is not in a supported base64 format")

    mime, b64_payload = parsed
    if max_bytes and len(b64_payload) <= max_bytes and not (max_width or max_height):
        return data_uri, False

    try:
        binary = base64.b64decode(b64_payload, validate=True)
    except (ValueError, binascii.Error):
        raise RuntimeError("Inline data URI payload is not valid base64 data") from None

    format_hint = _format_from_mime(mime)

    encoded = _load_and_encode_image(
        image_path=None,
        image_bytes=binary,
        format_hint=format_hint,
        max_width=max_width,
        max_height=max_height,
        max_bytes=max_bytes,
    )

    new_uri = f"data:{mime};base64,{encoded}"
    return new_uri, new_uri != data_uri


def _load_and_encode_image(
    *,
    image_path: Optional[Path],
    image_bytes: Optional[bytes],
    format_hint: Optional[str],
    max_width: Optional[int],
    max_height: Optional[int],
    max_bytes: Optional[int],
) -> str:
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(
            "Image resizing requested but Pillow is not installed. "
            "Install the 'Pillow' package to enable resizing."
        ) from exc

    if image_path is None and image_bytes is None:
        raise RuntimeError("No image data provided for processing.")

    try:
        source = image_path if image_path is not None else BytesIO(image_bytes)
        with Image.open(source) as img:
            img_format = img.format
            if not img_format:
                if image_path is not None:
                    img_format = _guess_pillow_format(image_path)
                elif format_hint:
                    img_format = format_hint
            if not img_format:
                img_format = "PNG"

            base_width, base_height = img.size
            if base_width <= 0 or base_height <= 0:
                raise RuntimeError(
                    f"Image has invalid dimensions: {img.size}"
                )

            scale = 1.0
            if max_width and base_width > max_width:
                scale = min(scale, max_width / base_width)
            if max_height and base_height > max_height:
                scale = min(scale, max_height / base_height)
            scale = min(scale, 1.0)

            min_scale = 1.0 / max(base_width, base_height)

            def encode_at(scale_value: float) -> Tuple[str, int, int]:
                width = max(1, int(math.floor(base_width * scale_value)))
                height = max(1, int(math.floor(base_height * scale_value)))
                if width == base_width and height == base_height and scale_value >= 1.0:
                    working = img
                else:
                    working = img.resize((width, height), Image.LANCZOS)
                binary = _image_to_bytes(working, img_format)
                encoded_local = base64.b64encode(binary).decode("ascii")
                return encoded_local, width, height

            attempts = 0

            while True:
                encoded, cur_width, cur_height = encode_at(scale)

                if not max_bytes or len(encoded) <= max_bytes:
                    return encoded

                if cur_width == 1 and cur_height == 1:
                    break

                if attempts >= 20:
                    break
                attempts += 1

                ratio = math.sqrt(max_bytes / len(encoded)) * 0.98
                ratio = min(ratio, 0.95)
                if ratio >= 1.0:
                    ratio = 0.95
                ratio = max(ratio, 0.1)

                next_scale = max(min_scale, scale * ratio)

                if next_scale >= scale:
                    if cur_width > 1:
                        next_scale = max(min_scale, (cur_width - 1) / base_width)
                    elif cur_height > 1:
                        next_scale = max(min_scale, (cur_height - 1) / base_height)
                    else:
                        break

                if next_scale == scale:
                    next_scale = max(min_scale, scale * 0.85)
                    if next_scale == scale:
                        break

                scale = next_scale

            source_label = str(image_path) if image_path is not None else "inline image"
            raise RuntimeError(
                f"Image '{source_label}' exceeds the --max-bytes limit even after "
                "downsampling."
            )
    except OSError as exc:
        source_label = str(image_path) if image_path is not None else "inline image"
        raise RuntimeError(f"Failed to process image '{source_label}': {exc}") from exc


def has_remote_scheme(url: str) -> bool:
    lowered = url.lower()
    return (
        lowered.startswith("http://")
        or lowered.startswith("https://")
        or lowered.startswith("mailto:")
        or lowered.startswith("ftp://")
        or lowered.startswith("#")
    )


def embed_images(
    markdown_path: Path,
    max_width: Optional[int],
    max_height: Optional[int],
    max_bytes: Optional[int],
) -> int:
    """
    Embed local image references in-place. Returns number of replacements.
    """
    try:
        original_text = markdown_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read Markdown file '{markdown_path}': {exc}"
        ) from exc

    cache: Dict[Tuple[Path, Optional[int], Optional[int], Optional[int]], str] = {}
    replacements = 0
    new_fragments = []
    cursor = 0

    for match in iter_image_matches(original_text):
        new_fragments.append(original_text[cursor : match.start])
        url, title = split_destination(match.destination_raw)
        if not url:
            new_fragments.append(match.original)
            cursor = match.end
            continue

        cleaned_url = url.strip()

        if cleaned_url.startswith("data:"):
            try:
                updated_uri, changed = _process_inline_data_uri(
                    cleaned_url,
                    max_width=max_width,
                    max_height=max_height,
                    max_bytes=max_bytes,
                )
            except RuntimeError as exc:
                print(exc, file=sys.stderr)
                new_fragments.append(match.original)
                cursor = match.end
                continue

            if not changed:
                new_fragments.append(match.original)
            else:
                title_fragment = f' "{title}"' if title is not None else ""
                new_fragments.append(f"![{match.alt_text}]({updated_uri}{title_fragment})")
                replacements += 1
            cursor = match.end
            continue

        if has_remote_scheme(cleaned_url):
            new_fragments.append(match.original)
            cursor = match.end
            continue

        if cleaned_url.startswith("~"):
            candidate = Path(cleaned_url).expanduser()
        else:
            candidate = Path(cleaned_url)

        if not candidate.is_absolute():
            candidate = (markdown_path.parent / candidate).resolve()

        if not candidate.exists():
            print(
                f"Warning: image path '{url}' not found; leaving as-is.",
                file=sys.stderr,
            )
            new_fragments.append(match.original)
            cursor = match.end
            continue

        if not candidate.is_file():
            print(
                f"Warning: image path '{url}' is not a file; leaving as-is.",
                file=sys.stderr,
            )
            new_fragments.append(match.original)
            cursor = match.end
            continue

        try:
            data_uri = build_data_uri(
                candidate,
                cache,
                max_width,
                max_height,
                max_bytes,
            )
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            new_fragments.append(match.original)
            cursor = match.end
            continue

        title_fragment = f' "{title}"' if title is not None else ""
        new_fragments.append(f"![{match.alt_text}]({data_uri}{title_fragment})")
        replacements += 1
        cursor = match.end

    new_fragments.append(original_text[cursor:])
    updated_text = "".join(new_fragments)

    if replacements == 0:
        print("No local image references were replaced.", file=sys.stderr)
        return 0

    backup_path = markdown_path.with_suffix(markdown_path.suffix + ".bak")
    try:
        shutil.copy2(markdown_path, backup_path)
    except OSError as exc:
        raise RuntimeError(f"Failed to create backup '{backup_path}': {exc}") from exc

    try:
        markdown_path.write_text(updated_text, encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"Failed to write updated Markdown to '{markdown_path}': {exc}"
        ) from exc

    return replacements


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "markdown_path",
        type=Path,
        help="Path to the Markdown file to process",
    )
    parser.add_argument(
        "--max-width",
        type=_positive_int,
        help="Downsample images wider than this pixel width before embedding",
    )
    parser.add_argument(
        "--max-height",
        type=_positive_int,
        help="Downsample images taller than this pixel height before embedding",
    )
    parser.add_argument(
        "--max-bytes",
        type=_positive_int,
        help=(
            "Best-effort upper bound (in bytes) for the Base64 payload of each "
            "embedded image"
        ),
    )
    return parser.parse_args(argv)


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = parse_args(argv)
    markdown_path: Path = args.markdown_path

    if not markdown_path.exists():
        print(
            f"Error: Markdown file '{markdown_path}' does not exist.", file=sys.stderr
        )
        return 1
    if not markdown_path.is_file():
        print(f"Error: '{markdown_path}' is not a file.", file=sys.stderr)
        return 1

    try:
        replacements = embed_images(
            markdown_path.resolve(),
            max_width=args.max_width,
            max_height=args.max_height,
            max_bytes=args.max_bytes,
        )
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1

    if replacements:
        print(f"Embedded {replacements} image(s) into '{markdown_path}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
