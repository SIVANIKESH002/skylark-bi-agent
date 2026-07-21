"""Agent tools, record normalization, and data-quality checks for Skylark BI."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from monday_client import MondayAPIError, MondayClient

MISSING = {"", "-", "n/a", "na", "none", "null", "not set"}


def clean_text(value: Any) -> str | None:
    if value is None:
        return None
    result = re.sub(r"\s+", " ", str(value)).strip()
    return None if result.lower() in MISSING else result


def parse_number(value: Any) -> float | None:
    """Parse common Monday text/number/money formats without inventing values."""
    text = clean_text(value)
    if text is None:
        return None
    negative = text.startswith("(") and text.endswith(")")
    normalized = re.sub(r"[^0-9.\-]", "", text.replace(",", ""))
    try:
        number = float(Decimal(normalized))
        return -abs(number) if negative else number
    except (InvalidOperation, ValueError):
        return None


def parse_date(value: Any) -> str | None:
    text = clean_text(value)
    if text is None:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(text[:10], fmt).date().isoformat()
        except ValueError:
            pass
    return None


def normalize_item(item: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Create an LLM-friendly record while retaining raw values for auditability."""
    issues: list[str] = []
    record: dict[str, Any] = {
        "item_id": str(item.get("id", "")),
        "item_name": clean_text(item.get("name")),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "group": clean_text((item.get("group") or {}).get("title")),
        "fields": {},
    }
    if not record["item_name"]:
        issues.append("missing item name")
    for column in item.get("column_values") or []:
        metadata = column.get("column") or {}
        title = clean_text(metadata.get("title")) or column.get("id", "unnamed_column")
        raw = clean_text(column.get("text"))
        field: dict[str, Any] = {"raw": raw, "type": column.get("type") or metadata.get("type")}
        if raw is None:
            field["quality"] = "missing"
        numeric = parse_number(raw)
        if numeric is not None:
            field["number"] = numeric
        elif raw and any(word in title.lower() for word in ("value", "revenue", "amount", "cost", "price", "budget")):
            issues.append(f"{title}: expected numeric value, received '{raw}'")
        parsed = parse_date(raw)
        if parsed:
            field["date"] = parsed
        elif raw and any(word in title.lower() for word in ("date", "close", "deadline", "due")):
            issues.append(f"{title}: unrecognized date '{raw}'")
        record["fields"][title] = field
    return record, issues


class SkylarkTools:
    def __init__(self, client: MondayClient, board_names: dict[str, str]) -> None:
        self.client = client
        self.board_names = board_names

    def _resolve_board(self, board_key: str) -> dict[str, Any]:
        requested_name = self.board_names.get(board_key, board_key).casefold()
        boards = self.client.list_boards()
        exact = [board for board in boards if str(board.get("name", "")).casefold() == requested_name]
        partial = [board for board in boards if requested_name in str(board.get("name", "")).casefold()]
        matches = exact or partial
        if len(matches) != 1:
            choices = [f"{b.get('name')} (id {b.get('id')})" for b in matches[:10]]
            raise MondayAPIError(
                f"Could not uniquely resolve board '{board_key}'. Matching boards: {choices or 'none'}"
            )
        return matches[0]

    def list_available_boards(self) -> dict[str, Any]:
        boards = self.client.list_boards()
        return {"boards": [{"id": b.get("id"), "name": b.get("name"), "state": b.get("state")} for b in boards]}

    def get_board_structure(self, board_key: str) -> dict[str, Any]:
        board = self._resolve_board(board_key)
        structure = self.client.get_board_structure(str(board["id"]))
        return {
            "board": {key: structure.get(key) for key in ("id", "name", "description", "state", "board_kind")},
            "columns": [
                {key: column.get(key) for key in ("id", "title", "type", "settings_str")}
                for column in structure.get("columns", [])
            ],
            "groups": structure.get("groups", []),
        }

    def get_board_items(self, board_key: str, limit: int = 25, cursor: str | None = None) -> dict[str, Any]:
        """Return a deliberately small page for record-level investigation.

        Large raw Monday boards cannot safely be placed into an LLM context. Use
        ``analyze_board_data`` or ``summarize_by_dimension`` for founder-level
        questions; use this only when the agent needs a few concrete examples.
        """
        board = self._resolve_board(board_key)
        page = self.client.get_items_page(str(board["id"]), limit=min(limit, 25), cursor=cursor)
        records, issues = [], []
        for item in page.get("items", []):
            record, item_issues = normalize_item(item)
            records.append(record)
            issues.extend(f"{record['item_name'] or record['item_id']}: {issue}" for issue in item_issues)
        return {"board": {"id": board["id"], "name": board["name"]}, "records": records, "next_cursor": page.get("cursor"), "data_quality_issues": issues}

    def _load_records(self, board_key: str, max_records: int) -> tuple[dict[str, Any], list[dict[str, Any]], list[str], bool]:
        """Load live records internally; never return the whole dataset to the model."""
        board = self._resolve_board(board_key)
        records: list[dict[str, Any]] = []
        quality_issues: list[str] = []
        cursor: str | None = None
        while len(records) < max_records:
            page = self.get_board_items(board_key, limit=min(500, max_records - len(records)), cursor=cursor)
            records.extend(page["records"])
            quality_issues.extend(page["data_quality_issues"])
            cursor = page["next_cursor"]
            if not cursor or not page["records"]:
                break
        return board, records, quality_issues, bool(cursor)

    def analyze_board_data(self, board_key: str, max_records: int = 1000) -> dict[str, Any]:
        """Load pages live from Monday and return a compact, token-safe data profile."""
        board, records, quality_issues, truncated = self._load_records(board_key, max_records)

        fields: dict[str, dict[str, Any]] = {}
        for record in records:
            for name, field in record["fields"].items():
                profile = fields.setdefault(name, {"non_null_count": 0, "numeric_count": 0, "sum": 0.0, "values": {}})
                raw = field.get("raw")
                if raw is not None:
                    profile["non_null_count"] += 1
                    profile["values"][raw] = profile["values"].get(raw, 0) + 1
                if field.get("number") is not None:
                    profile["numeric_count"] += 1
                    profile["sum"] += field["number"]
        for profile in fields.values():
            top_values = sorted(profile.pop("values").items(), key=lambda entry: (-entry[1], entry[0]))[:10]
            profile["top_values"] = [(str(value)[:100], count) for value, count in top_values]
        return {
            "board": {"id": board["id"], "name": board["name"]},
            "record_count": len(records),
            "truncated": truncated,
            "field_profile": fields,
            "data_quality_issues": quality_issues[:25],
            "data_quality_issue_count": len(quality_issues),
            "as_of": date.today().isoformat(),
        }

    def summarize_by_dimension(
        self, board_key: str, dimension: str, metric_column: str | None = None, max_records: int = 1000
    ) -> dict[str, Any]:
        """Calculate a compact live grouped summary without exposing all records."""
        board, records, quality_issues, truncated = self._load_records(board_key, max_records)
        groups: dict[str, dict[str, Any]] = {}
        metric_found = False
        for record in records:
            field = record["fields"].get(dimension)
            group_name = (field or {}).get("raw") or "(Missing)"
            summary = groups.setdefault(group_name, {"record_count": 0, "metric_count": 0, "metric_total": 0.0})
            summary["record_count"] += 1
            if metric_column:
                metric = record["fields"].get(metric_column, {})
                number = metric.get("number")
                if number is not None:
                    metric_found = True
                    summary["metric_count"] += 1
                    summary["metric_total"] += number
        sorted_groups = sorted(
            groups.items(), key=lambda entry: (-entry[1]["metric_total"], -entry[1]["record_count"], entry[0])
        )
        # A free-text field could create thousands of distinct groups. Keep the
        # tool result bounded even in that case.
        ordered_groups = dict(sorted_groups[:50])
        return {
            "board": {"id": board["id"], "name": board["name"]},
            "dimension": dimension,
            "metric_column": metric_column,
            "metric_column_has_numeric_values": metric_found if metric_column else None,
            "groups": ordered_groups,
            "groups_truncated": len(sorted_groups) > len(ordered_groups),
            "record_count": len(records),
            "truncated": truncated,
            "data_quality_issues": quality_issues[:25],
            "data_quality_issue_count": len(quality_issues),
        }


TOOL_DEFINITIONS = [
    {"type": "function", "name": "list_available_boards", "description": "List Monday boards available to this token. Use when board naming is uncertain.", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}, "strict": True},
    {"type": "function", "name": "get_board_structure", "description": "Fetch the live column and group structure for a board. Use before interpreting unfamiliar columns.", "parameters": {"type": "object", "properties": {"board_key": {"type": "string", "description": "Usually 'work_orders' or 'deals'; a board name also works."}}, "required": ["board_key"], "additionalProperties": False}, "strict": True},
    {"type": "function", "name": "get_board_items", "description": "Fetch at most 25 live normalized records for a small, record-level investigation. Do not use for aggregate analysis.", "parameters": {"type": "object", "properties": {"board_key": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 25}, "cursor": {"type": ["string", "null"]}}, "required": ["board_key", "limit", "cursor"], "additionalProperties": False}, "strict": True},
    {"type": "function", "name": "analyze_board_data", "description": "Load live board data and return a compact field profile, numeric totals, categorical counts, and data-quality issues. It never returns all records. Use first to discover the exact field names.", "parameters": {"type": "object", "properties": {"board_key": {"type": "string"}, "max_records": {"type": "integer", "minimum": 1, "maximum": 2000}}, "required": ["board_key", "max_records"], "additionalProperties": False}, "strict": True},
    {"type": "function", "name": "summarize_by_dimension", "description": "Calculate a compact live grouped summary, such as pipeline count/value by Stage or deal value by Sector. Use exact field names learned from the schema/profile. No raw records are returned.", "parameters": {"type": "object", "properties": {"board_key": {"type": "string"}, "dimension": {"type": "string"}, "metric_column": {"type": ["string", "null"]}, "max_records": {"type": "integer", "minimum": 1, "maximum": 2000}}, "required": ["board_key", "dimension", "metric_column", "max_records"], "additionalProperties": False}, "strict": True},
]


def dispatch_tool(tools: SkylarkTools, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handlers: dict[str, Callable[..., dict[str, Any]]] = {
        "list_available_boards": tools.list_available_boards,
        "get_board_structure": tools.get_board_structure,
        "get_board_items": tools.get_board_items,
        "analyze_board_data": tools.analyze_board_data,
        "summarize_by_dimension": tools.summarize_by_dimension,
    }
    if name not in handlers:
        return {"error": f"Unknown tool requested: {name}"}
    try:
        return handlers[name](**arguments)
    except MondayAPIError as exc:
        return {"error": str(exc), "retryable": "network" in str(exc).lower()}
    except (TypeError, ValueError) as exc:
        return {"error": f"Invalid tool arguments: {exc}"}


def json_tool_output(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)
