"""Bounded HTTP response decoding. The caller owns the original stream."""

from collections.abc import AsyncIterator
from zlib import MAX_WBITS, decompressobj
from zlib import error as ZlibError

import httpx

_BLOCK = 64 * 1024


class BodyTooLarge(httpx.HTTPError):
    """A buffered response exceeded its wire or decoded byte budget."""


async def decoded_chunks(response: httpx.Response, limit: int) -> AsyncIterator[bytes]:
    """Inflate at most one block or the remaining budget plus a sentinel.

    HTTPX's aiter_bytes splits *after* decompression. Bound the compressed
    input too, allowing framing overhead for incompressible content.
    """
    if response.is_stream_consumed:
        # A transport may supply an already decoded, buffered response.
        yield response.content
        return
    if response.status_code in (204, 304) or response.request.method == "HEAD":
        # Content-Encoding can describe a representation without a body.
        return
    encodings = [item.strip().lower() for item in response.headers.get_list("content-encoding", split_commas=True)]
    encodings = [item for item in encodings if item not in ("", "identity")]
    # Bound simultaneous windows and per-layer deflate lookahead buffers.
    if len(encodings) > 8 or any(item not in ("gzip", "deflate") for item in encodings):
        raise httpx.DecodingError("Unsupported response content encoding")
    chunks = response.aiter_raw()
    for index in reversed(range(len(encodings))):
        output_limit = limit if index == 0 else limit + _BLOCK
        chunks = _inflate(chunks, encodings[index], limit + _BLOCK, output_limit)
    async for chunk in chunks:
        yield chunk


async def _deflate_start(source: AsyncIterator[bytes], wire_limit: int, limit: int) -> tuple[int, bytes]:
    """Select a format before publishing bytes, including on fragmented input."""
    prefix = bytearray()
    probe = None
    wbits = MAX_WBITS
    remaining = limit
    async for data in source:
        if len(prefix) + len(data) > wire_limit:
            raise BodyTooLarge("Compressed response too large")
        prefix.extend(data)
        if probe is None:
            if len(prefix) < 2:
                continue
            if prefix[0] & 15 != 8 or prefix[0] > 0x78 or int.from_bytes(prefix[:2], "big") % 31:
                return -MAX_WBITS, bytes(prefix)
            # Every zlib CMF looks like a non-final stored block to a raw
            # decoder. Only a matching LEN/NLEN makes both readings possible.
            if len(prefix) < 5:
                continue
            if prefix[1] ^ prefix[3] != 255 or prefix[2] ^ prefix[4] != 255:
                return MAX_WBITS, bytes(prefix)
            probe = decompressobj(wbits)
            data = bytes(prefix)
        # Only ambiguous streams need lookahead. A wrapped stream can
        # emit plausible bytes before failing, so discard tentative output.
        try:
            while data:
                remaining -= len(probe.decompress(data, min(_BLOCK, remaining + 1)))
                if remaining < 0:
                    # A tentative zlib expansion says nothing about the raw
                    # size. Require a complete raw stream within the same cap.
                    if wbits < 0:
                        raise BodyTooLarge("Decoded response too large")
                    wbits = -MAX_WBITS
                    probe = decompressobj(wbits)
                    remaining = limit
                    data = bytes(prefix)
                    continue
                if probe.eof:
                    return wbits, bytes(prefix)
                data = probe.unconsumed_tail
        except ZlibError:
            break
    if wbits < 0:
        raise BodyTooLarge("Decoded response too large")
    return -MAX_WBITS, bytes(prefix)


async def _prepend(prefix: bytes, source: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    yield prefix
    async for data in source:
        yield data


async def _inflate(source: AsyncIterator[bytes], encoding: str, wire_left: int, remaining: int) -> AsyncIterator[bytes]:
    wbits = MAX_WBITS + 16
    if encoding == "deflate":
        wbits, prefix = await _deflate_start(source, wire_left, remaining)
        source = _prepend(prefix, source)
    decoder = decompressobj(wbits)
    try:
        async for data in source:
            wire_left -= len(data)
            if wire_left < 0:
                raise BodyTooLarge("Compressed response too large")
            while data:
                if decoder.eof:
                    if encoding != "gzip":
                        raise httpx.DecodingError("Trailing deflate data")
                    decoder = decompressobj(MAX_WBITS + 16)
                chunk = decoder.decompress(data, min(_BLOCK, remaining + 1))
                data = decoder.unused_data if decoder.eof else decoder.unconsumed_tail
                if len(chunk) > remaining:
                    # A diagnostic reader can stop at the prefix. A receipt
                    # or negative classification must consume through EOF.
                    if remaining:
                        yield chunk[:remaining]
                    raise BodyTooLarge("Decoded response too large")
                if chunk:
                    remaining -= len(chunk)
                    yield chunk
    except ZlibError as exc:
        raise httpx.DecodingError("Invalid compressed response") from exc
    if not decoder.eof:
        raise httpx.DecodingError("Incomplete compressed response")


async def read_body(response: httpx.Response, limit: int) -> bytes:
    body = bytearray()
    async for chunk in decoded_chunks(response, limit):
        if len(body) + len(chunk) > limit:
            raise BodyTooLarge("Decoded response too large")
        body.extend(chunk)
    return bytes(body)
