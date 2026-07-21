"""Resilient read-only client for the Monday.com GraphQL API."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any

import requests


MONDAY_API_URL = "https://api.monday.com/v2"


class MondayAPIError(RuntimeError):
    """A safe, user-displayable error returned by Monday.com."""


@dataclass(frozen=True)
class MondayClientConfig:
    token: str
    timeout_seconds: int = 30
    max_retries: int = 3
    api_version: str = "2025-10"


class MondayClient:
    """Small GraphQL client with retries, pagination, and response validation."""

    def __init__(self, config: MondayClientConfig | None = None) -> None:
        if config is None:
            token = os.getenv("MONDAY_API_TOKEN", "").strip()
            if not token:
                raise MondayAPIError(
                    "MONDAY_API_TOKEN is not configured. Add it to your environment, never to source code."
                )
            config = MondayClientConfig(token=token)
        self.config = config
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": self.config.token,
                "Content-Type": "application/json",
                "API-Version": self.config.api_version,
            }
        )

    def execute(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a GraphQL query and return its validated ``data`` object.

        Monday can return HTTP 200 alongside GraphQL ``errors``; both paths are
        handled explicitly. Only idempotent read queries are used by this app.
        """
        payload = {"query": query, "variables": variables or {}}
        last_error: Exception | None = None

        for attempt in range(self.config.max_retries):
            try:
                response = self.session.post(
                    MONDAY_API_URL, json=payload, timeout=self.config.timeout_seconds
                )
                if response.status_code == 429 or response.status_code >= 500:
                    retry_after = response.headers.get("Retry-After")
                    wait = min(float(retry_after or 2**attempt), 12.0)
                    time.sleep(wait)
                    continue
                response.raise_for_status()
                try:
                    body = response.json()
                except ValueError as exc:
                    raise MondayAPIError("Monday returned a non-JSON response.") from exc

                if not isinstance(body, dict):
                    raise MondayAPIError("Monday returned a malformed response object.")
                errors = body.get("errors")
                if errors:
                    messages = [str(error.get("message", error)) for error in errors if isinstance(error, dict)]
                    raise MondayAPIError("Monday GraphQL error: " + "; ".join(messages[:3]))
                data = body.get("data")
                if not isinstance(data, dict):
                    raise MondayAPIError("Monday response did not contain a valid data object.")
                return data
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = exc
                if attempt < self.config.max_retries - 1:
                    time.sleep(min(2**attempt, 8))
                    continue
            except requests.HTTPError as exc:
                detail = exc.response.text[:300] if exc.response is not None else str(exc)
                raise MondayAPIError(f"Monday HTTP error: {detail}") from exc

        raise MondayAPIError(
            "Could not reach Monday after retries. Check the network and token permissions."
        ) from last_error

    def list_boards(self, limit: int = 500) -> list[dict[str, Any]]:
        query = """
        query ($limit: Int!) {
          boards(limit: $limit) { id name description state board_kind }
        }
        """
        return self.execute(query, {"limit": limit}).get("boards", [])

    def get_board_structure(self, board_id: str) -> dict[str, Any]:
        query = """
        query ($boardIds: [ID!]!) {
          boards(ids: $boardIds) {
            id name description state board_kind
            columns { id title type settings_str }
            groups { id title color position }
          }
        }
        """
        boards = self.execute(query, {"boardIds": [str(board_id)]}).get("boards", [])
        if not boards:
            raise MondayAPIError(f"Board {board_id} was not found or is inaccessible.")
        return boards[0]

    def get_items_page(
        self, board_id: str, limit: int = 100, cursor: str | None = None
    ) -> dict[str, Any]:
        """Fetch one page. Cursor must be the cursor returned by the previous call."""
        safe_limit = max(1, min(limit, 500))
        if cursor:
            query = """
            query ($cursor: String!, $limit: Int!) {
              next_items_page(cursor: $cursor, limit: $limit) {
                cursor
                items { id name created_at updated_at group { id title }
                  column_values { id text value type column { id title type } }
                }
              }
            }
            """
            page = self.execute(query, {"cursor": cursor, "limit": safe_limit}).get("next_items_page")
        else:
            query = """
            query ($boardIds: [ID!]!, $limit: Int!) {
              boards(ids: $boardIds) {
                items_page(limit: $limit) {
                  cursor
                  items { id name created_at updated_at group { id title }
                    column_values { id text value type column { id title type } }
                  }
                }
              }
            }
            """
            boards = self.execute(query, {"boardIds": [str(board_id)], "limit": safe_limit}).get("boards", [])
            page = boards[0].get("items_page") if boards else None
        if not isinstance(page, dict):
            raise MondayAPIError("Monday returned an invalid items page.")
        return page
