"""Replay a caller's submitted document inside the owning business transaction."""

import json
from uuid import uuid4

from src.models.repositories import find_business_request, insert_business_request
from src.services.exceptions import DataConflictError, ValidationError


def validate_key(key):
    if not isinstance(key, str) or not key.strip():
        raise ValidationError("请求标识不能为空")
    return key


def document_id(key):
    # Earlier programmatic callers create a new document on each invocation.
    return uuid4().hex if key is None else validate_key(key)


class BusinessRequest:
    def __init__(self, conn, operation, key, **fields):
        self.conn = conn
        self.key = key
        self.operation = operation
        self.previous = None
        if key is None:
            return
        validate_key(key)
        self.input_json = json.dumps(fields, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False)
        self.previous = find_business_request(conn, operation, key)
        if self.previous and self.previous["input_json"] != self.input_json:
            raise DataConflictError("此请求已提交，内容与原单不同")

    def save(self, **result):
        if self.key is not None:
            insert_business_request(self.conn, operation=self.operation, request_key=self.key,
                                    input_json=self.input_json, **result)
