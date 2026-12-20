# SPDX-License-Identifier: Apache-2.0
"""Counts response hooks without copying payloads, headers or credentials."""
from threading import Lock

from avalon_plugin_sdk import GatewayPlugin


class ResponseCounter(GatewayPlugin):
    name = "response_counter"

    def __init__(self):
        self._calls = 0
        self._lock = Lock()

    def after_response(self, ctx, result):
        with self._lock:
            self._calls += 1
        return result

    def status(self):
        with self._lock:
            return {"name": self.name, "after_response_calls": self._calls}


def create_plugin(options):
    return ResponseCounter()
