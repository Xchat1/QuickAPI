"""Release one Quick turn only after its upstream model identity is confirmed."""

import json
import re
from contextlib import aclosing
from tempfile import SpooledTemporaryFile

from .admin_metrics import current_call
from .errors import UpstreamError
from .model_ids import public_model_id

_MEMORY_LIMIT = 1 << 20
_TURN_LIMIT = 64 << 20
_DISPLAY_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_:/@.+-]{0,191}")


def _display_id(value):
    """Keep error messages free of URLs, free-form text, and recognizable credential formats."""
    if (
        isinstance(value, str)
        and _DISPLAY_ID.fullmatch(value)
        and "//" not in value
        and not value.lower().startswith(("eyj", "q2k_", "sk-", "akia", "asia"))
    ):
        return value
    return None


async def verified_turn(events, expected_model: str, *, prior_usage=None):
    """Buffer exact-model requests until normal completion; never replay a failed turn."""
    matched = completed = mismatched = False
    reported = None
    call = current_call.get()
    if call is not None and prior_usage is not None:
        # Earlier rounds are confirmed, but this round has not yet identified its model.
        call.resolved_model_id = ""
    # The spill file is private, unnamed where supported, and closed on every exit.
    # Cap disk use as well as memory use for many concurrent pinned-model requests.
    try:
        with SpooledTemporaryFile(max_size=_MEMORY_LIMIT, mode="w+b") as stream:
            async with aclosing(events):
                async for kind, value in events:
                    if completed:
                        raise UpstreamError("Quick sent another event after completing the turn")
                    if kind == "usage":
                        if not isinstance(value, dict):
                            raise UpstreamError("Quick returned invalid model usage")
                        if call is not None:
                            # Each frame is a cumulative snapshot of this turn only.
                            # Keep the bill for completed tool rounds even when verification
                            # fails before this turn can yield its usage to the HTTP adapter.
                            snapshot = dict(value)
                            for key, prior in (prior_usage or {}).items():
                                amount = value.get(key)
                                if type(amount) is int and amount >= 0 and type(prior) is int:
                                    snapshot[key] = prior + amount
                            call.update(snapshot)
                        actual = value.get("resolved_model_id")
                        if isinstance(actual, str) and actual:
                            # expected_model is the public ID chosen from the catalog.
                            if public_model_id(actual) == expected_model:
                                matched = True
                            else:
                                mismatched = True
                                reported = actual
                    elif kind == "done":
                        completed = True

                    # Records are JSON from the wire. Encoding one record at a time
                    # preserves chunk boundaries, Unicode and embedded line breaks.
                    record = json.dumps(
                        (kind, value), ensure_ascii=False, allow_nan=False, separators=(",", ":")
                    ).encode("utf-8")
                    size = stream.tell() + len(record) + 1
                    if size > _TURN_LIMIT:
                        raise UpstreamError(
                            "Quick output exceeded the exact-model verification limit",
                            code="model_verification_limit",
                        )
                    if size > _MEMORY_LIMIT:
                        stream.rollover()
                    stream.write(record)
                    stream.write(b"\n")

            if not completed:
                raise UpstreamError("Quick ended the turn before confirming completion")
            requested = _display_id(expected_model)
            name = f"Requested model {requested}" if requested else "Requested model"
            if mismatched:
                display = _display_id(public_model_id(reported))
                if call is not None:
                    call.update({"resolved_model_id": reported if display else ""})
                detail = (
                    f"Quick reported {display}." if display else "Quick reported a different model."
                )
                raise UpstreamError(
                    f"{name} was not used for the complete turn. {detail}",
                    status=409,
                    code="model_mismatch",
                )
            if not matched:
                raise UpstreamError(
                    f"{name} could not be verified from Quick's usage report.",
                    status=409,
                    code="model_unverified",
                )

            stream.seek(0)
            for record in stream:
                kind, value = json.loads(record)
                yield kind, value
    except OSError:
        raise UpstreamError(
            "Could not buffer the Quick turn for model verification",
            code="model_verification_failed",
        ) from None
