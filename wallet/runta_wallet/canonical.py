"""Canonical action encoding and digests.

An approval is bound to the digest of the exact action the owner saw. Any
material change (recipient, subject, body, attachment bytes, or task) produces a
different digest, so the approval no longer applies.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any


class ActionError(ValueError):
    """The submitted action is malformed."""


MAX_BODY_BYTES = 64 * 1024
MAX_ATTACHMENT_BYTES = 512 * 1024
MAX_ATTACHMENTS = 4


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def normalize_mail_send(params: Any) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Validate a mail.send request.

    Returns the canonical action (attachments reduced to name/sha256/size) and a
    map of attachment digests to bytes.
    """
    if not isinstance(params, dict):
        raise ActionError("params must be an object")
    to = params.get("to")
    subject = params.get("subject", "")
    body = params.get("body", "")
    if not isinstance(to, str) or "@" not in to:
        raise ActionError("'to' must be a mailbox address")
    if not isinstance(subject, str) or not isinstance(body, str):
        raise ActionError("'subject' and 'body' must be strings")
    if len(body.encode()) > MAX_BODY_BYTES:
        raise ActionError("body is too large")
    raw_attachments = params.get("attachments") or []
    if not isinstance(raw_attachments, list) or len(raw_attachments) > MAX_ATTACHMENTS:
        raise ActionError(f"'attachments' must be a list of at most {MAX_ATTACHMENTS}")
    attachments: list[dict[str, Any]] = []
    blobs: dict[str, bytes] = {}
    for item in raw_attachments:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("content_base64"), str):
            raise ActionError("each attachment needs 'name' and 'content_base64'")
        try:
            content = base64.b64decode(item["content_base64"], validate=True)
        except ValueError as exc:
            raise ActionError("attachment content is not valid base64") from exc
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise ActionError("attachment is too large")
        digest = sha256_hex(content)
        blobs[digest] = content
        attachments.append({"name": item["name"], "sha256": digest, "size": len(content)})
    attachments.sort(key=lambda a: (a["name"], a["sha256"]))
    action = {"to": to.strip().lower(), "subject": subject, "body": body, "attachments": attachments}
    return action, blobs


def action_digest(agent_id: str, task_id: str, action_type: str, action: dict[str, Any]) -> str:
    return sha256_hex(canonical_json({"agent": agent_id, "task": task_id, "type": action_type, "action": action}))
