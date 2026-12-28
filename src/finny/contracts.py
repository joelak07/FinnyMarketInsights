"""Read the data contracts and derive everything else from them.

The YAML files in contracts/ are the only place a field or rule is defined. This
module turns them into Avro schemas for Kafka, Arrow schemas for files, row-level
checks, and the columns and checks that Spark, Postgres and dbt use.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import Any

import pyarrow as pa
import yaml

CONTRACT_DIR = Path(os.environ.get("FINNY_CONTRACTS", "contracts"))
NAMESPACE = "finny"

_DECIMAL = re.compile(r"decimal\((\d+),\s*(\d+)\)")
_PYTHON_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (Decimal, int, float),
    "boolean": bool,
    "timestamp": datetime,
    "date": date,
}


@dataclass(frozen=True)
class Contract:
    spec: dict[str, Any]

    @property
    def object(self) -> dict[str, Any]:
        return self.spec["schema"][0]

    @property
    def name(self) -> str:
        return self.object["name"]

    @property
    def is_topic(self) -> bool:
        return self.object["physicalType"] == "topic"

    @property
    def fields(self) -> list[dict[str, Any]]:
        return self.object["properties"]

    @property
    def key(self) -> list[str]:
        keys = [f for f in self.fields if f.get("primaryKey")]
        return [f["name"] for f in sorted(keys, key=lambda f: f["primaryKeyPosition"])]

    @property
    def latency_seconds(self) -> float:
        """How long a record may take to arrive, from the contract's service level."""
        units = {"s": 1, "m": 60, "h": 3600, "d": 86_400}
        for rule in self.spec.get("slaProperties", []):
            if rule["property"] == "latency":
                return rule["value"] * units[rule["unit"]]
        raise ValueError(f"{self.name}: the contract gives no latency")

    @property
    def reasons(self) -> list[str]:
        """Every reason for which a readable record can be refused."""
        return [reason for f in self.fields for _, reason in _spark_rules(f, f["name"])]

    @cached_property
    def avro_schema(self) -> dict[str, Any]:
        fields = []
        for field in self.fields:
            avro_type = _avro_type(field)
            entry: dict[str, Any] = {"name": field["name"], "doc": field.get("description", "")}
            if field.get("required"):
                entry["type"] = avro_type
            else:
                entry["type"] = ["null", avro_type]
                entry["default"] = None
            fields.append(entry)
        return {"type": "record", "name": self.name, "namespace": NAMESPACE, "fields": fields}

    @property
    def avro_json(self) -> str:
        return json.dumps(self.avro_schema)

    @cached_property
    def arrow_schema(self) -> pa.Schema:
        return pa.schema(
            pa.field(f["name"], _arrow_type(f), nullable=not f.get("required")) for f in self.fields
        )

    @property
    def spark_columns(self) -> str:
        """The contract's fields as column definitions for a Spark table."""
        return ", ".join(
            f"{f['name']} {_spark_type(f)}{' NOT NULL' if f.get('required') else ''}"
            f" COMMENT {_sql_text(f.get('description', ''))}"
            for f in self.fields
        )

    @property
    def spark_key_columns(self) -> str:
        return ", ".join(
            f"{f['name']} {_spark_type(f)}" for f in self.fields if f["name"] in self.key
        )

    @property
    def postgres_columns(self) -> dict[str, str]:
        return {f["name"]: _postgres_type(f) for f in self.fields}

    def spark_violations(self, record: str) -> str:
        """The same checks as violations(), as Spark SQL that returns an array of reasons.

        Avro has already enforced the types and refused unknown fields.
        """
        checks = [check for f in self.fields for check in _spark_checks(f, f"{record}.{f['name']}")]
        return f"filter(array({', '.join(checks)}), reason -> reason IS NOT NULL)"

    def violations(self, record: dict[str, Any]) -> list[str]:
        """Return the reasons a record breaks the contract. An empty list means it passes."""
        reasons = []
        known = {f["name"] for f in self.fields}
        reasons += [f"{name}: not in the contract" for name in record.keys() - known]
        for field in self.fields:
            reasons += _field_violations(field, record.get(field["name"]))
        return reasons


def _decimal_args(field: dict[str, Any]) -> tuple[int, int]:
    match = _DECIMAL.fullmatch(field.get("physicalType", ""))
    if not match:
        raise ValueError(f"{field['name']}: a number needs physicalType decimal(precision,scale)")
    return int(match[1]), int(match[2])


def _avro_type(field: dict[str, Any]) -> Any:
    kind = field["logicalType"]
    if kind == "number":
        precision, scale = _decimal_args(field)
        return {"type": "bytes", "logicalType": "decimal", "precision": precision, "scale": scale}
    return {
        "string": "string",
        "integer": "long",
        "boolean": "boolean",
        "timestamp": {"type": "long", "logicalType": "timestamp-millis"},
        "date": {"type": "int", "logicalType": "date"},
    }[kind]


def _arrow_type(field: dict[str, Any]) -> pa.DataType:
    kind = field["logicalType"]
    if kind == "number":
        return pa.decimal128(*_decimal_args(field))
    return {
        "string": pa.string(),
        "integer": pa.int64(),
        "boolean": pa.bool_(),
        "timestamp": pa.timestamp("ms", tz="UTC"),
        "date": pa.date32(),
    }[kind]


def _spark_type(field: dict[str, Any]) -> str:
    kind = field["logicalType"]
    if kind == "number":
        return "DECIMAL({},{})".format(*_decimal_args(field))
    return {
        "string": "STRING",
        "integer": "BIGINT",
        "boolean": "BOOLEAN",
        "timestamp": "TIMESTAMP",
        "date": "DATE",
    }[kind]


def _postgres_type(field: dict[str, Any]) -> str:
    kind = field["logicalType"]
    if kind == "number":
        return "numeric({},{})".format(*_decimal_args(field))
    return {
        "string": "text",
        "integer": "bigint",
        "boolean": "boolean",
        "timestamp": "timestamptz",
        "date": "date",
    }[kind]


def _sql_text(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
    return f"'{escaped}'"


def _spark_checks(field: dict[str, Any], column: str) -> list[str]:
    """One SQL expression per rule: the reason if the rule is broken, otherwise null."""
    rules = _spark_rules(field, column)
    return [f"CASE WHEN {test} THEN {_sql_text(reason)} END" for test, reason in rules]


def _spark_rules(field: dict[str, Any], column: str) -> list[tuple[str, str]]:
    """Each rule as the SQL test that finds a broken record, and the reason to give."""
    name = field["name"]
    limits = field.get("logicalTypeOptions", {})
    trimmed = f"regexp_replace({column}, {_sql_text(r'(?U)^\s+|\s+$')}, '')"
    rules = []
    if field.get("required"):
        rules.append((f"{column} IS NULL", "missing"))
    if "minimum" in limits:
        rules.append((f"{column} < {limits['minimum']}", f"below {limits['minimum']}"))
    if "maximum" in limits:
        rules.append((f"{column} > {limits['maximum']}", f"above {limits['maximum']}"))
    if "exclusiveMinimum" in limits:
        low = limits["exclusiveMinimum"]
        rules.append((f"{column} <= {low}", f"must be above {low}"))
    if "minLength" in limits:
        rules.append((f"length({trimmed}) < {limits['minLength']}", "too short"))
    if "maxLength" in limits:
        rules.append((f"length({column}) > {limits['maxLength']}", "too long"))
    for rule_id, allowed, pattern in _quality_rules(field):
        broken = []
        if allowed:
            values = ", ".join(_sql_text(v) if isinstance(v, str) else str(v) for v in allowed)
            broken.append(f"{column} NOT IN ({values})")
        if pattern:
            broken.append(f"NOT {column} RLIKE {_sql_text(pattern)}")
        rules.append((" OR ".join(broken), f"breaks {rule_id}"))
    return [(test, f"{name}: {why}") for test, why in rules]


def _quality_rules(field: dict[str, Any]) -> list[tuple[str, list | None, str | None]]:
    """Each quality rule as its ID, allowed values and pattern."""
    rules = []
    for rule in field.get("quality", []):
        if rule.get("metric") != "invalidValues" or rule.get("mustBe") != 0:
            raise ValueError(f"{field['name']}: rule {rule.get('id')} is not supported")
        arguments = rule["arguments"]
        rules.append((rule["id"], arguments.get("validValues"), arguments.get("pattern")))
    return rules


def _field_violations(field: dict[str, Any], value: Any) -> list[str]:
    name = field["name"]
    if value is None:
        return [f"{name}: missing"] if field.get("required") else []

    kind = field["logicalType"]
    # bool is a subclass of int, and datetime is a subclass of date.
    wrong_type = not isinstance(value, _PYTHON_TYPES[kind])
    wrong_type |= isinstance(value, bool) and kind != "boolean"
    wrong_type |= isinstance(value, datetime) and kind == "date"
    if wrong_type:
        return [f"{name}: expected {kind}"]

    reasons = []
    limits = field.get("logicalTypeOptions", {})
    if "minimum" in limits and value < limits["minimum"]:
        reasons.append(f"{name}: below {limits['minimum']}")
    if "maximum" in limits and value > limits["maximum"]:
        reasons.append(f"{name}: above {limits['maximum']}")
    if "exclusiveMinimum" in limits and value <= limits["exclusiveMinimum"]:
        reasons.append(f"{name}: must be above {limits['exclusiveMinimum']}")
    if "minLength" in limits and len(value.strip()) < limits["minLength"]:
        reasons.append(f"{name}: too short")
    if "maxLength" in limits and len(value) > limits["maxLength"]:
        reasons.append(f"{name}: too long")

    for rule_id, allowed, pattern in _quality_rules(field):
        if (allowed and value not in allowed) or (pattern and not re.search(pattern, value)):
            reasons.append(f"{name}: breaks {rule_id}")
    return reasons


def load(name: str) -> Contract:
    return Contract(yaml.safe_load((CONTRACT_DIR / f"{name}.yaml").read_text(encoding="utf-8")))


def load_all() -> dict[str, Contract]:
    return {path.stem: load(path.stem) for path in sorted(CONTRACT_DIR.glob("*.yaml"))}


def dbt_sources(loaded: dict[str, Contract]) -> str:
    """The dbt file that describes the source tables, with descriptions and key tests."""
    tables = []
    for contract in loaded.values():
        columns = []
        for field in contract.fields:
            column = {"name": field["name"], "description": field.get("description", "")}
            if contract.key == [field["name"]]:
                column["data_tests"] = ["unique", "not_null"]
            columns.append(column)
        purpose = contract.spec.get("description", {}).get("purpose", "")
        tables.append({"name": contract.name, "description": purpose, "columns": columns})
    # Written by finny publish, so it has no contract.
    about = "One row per source and day that was copied. load_id rises each time a day is copied."
    tables.append({"name": "day_load", "description": about})
    source = {
        "name": "lake",
        "schema": "lake",
        "description": "Clean records, copied from the lake by finny publish.",
        "tables": tables,
    }
    text = yaml.safe_dump({"version": 2, "sources": [source]}, sort_keys=False, width=1000)
    return "# Generated from contracts/ by: finny dbt-sources. Don't edit it by hand.\n" + text
