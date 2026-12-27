"""Everything that talks to Kafka or the schema registry."""

from __future__ import annotations

import json
import os
from typing import Any

from confluent_kafka import KafkaError, Message, Producer
from confluent_kafka.admin import AdminClient, NewTopic
from confluent_kafka.schema_registry import Schema, SchemaRegistryClient
from confluent_kafka.schema_registry.avro import AvroSerializer
from confluent_kafka.schema_registry.error import SchemaRegistryError
from confluent_kafka.serialization import MessageField, SerializationContext

from finny.contracts import Contract

# Not "localhost": Windows tries IPv6 first, but Docker publishes these ports on IPv4 only.
BOOTSTRAP = os.environ.get("FINNY_KAFKA", "127.0.0.1:9092")
REGISTRY = os.environ.get("FINNY_REGISTRY", "http://127.0.0.1:8081")
PARTITIONS = 3
RETENTION_MS = 7 * 86_400_000


class IncompatibleSchema(Exception):
    """The schema registry refused a schema that would break existing readers."""


def registry() -> SchemaRegistryClient:
    return SchemaRegistryClient({"url": REGISTRY})


def subject(contract: Contract) -> str:
    return f"{contract.name}-value"


def create_topics(contracts: list[Contract]) -> None:
    admin = AdminClient({"bootstrap.servers": BOOTSTRAP})
    topics = [
        NewTopic(
            c.name,
            num_partitions=PARTITIONS,
            replication_factor=1,
            config={"retention.ms": str(RETENTION_MS)},
        )
        for c in contracts
    ]
    for future in admin.create_topics(topics).values():
        try:
            future.result()
        except Exception as error:
            code = error.args[0].code() if error.args else None
            if code != KafkaError.TOPIC_ALREADY_EXISTS:
                raise


def register(client: SchemaRegistryClient, contract: Contract, avro_json: str | None = None) -> int:
    """Register a contract's schema and return its ID. Unchanged schemas keep their ID."""
    name = subject(contract)
    client.set_compatibility(subject_name=name, level="BACKWARD")
    try:
        return client.register_schema(name, Schema(avro_json or contract.avro_json, "AVRO"))
    except SchemaRegistryError as error:
        if error.http_status_code == 409:
            raise IncompatibleSchema(f"{name}: {error.error_message}") from error
        raise


def writer_schema(client: SchemaRegistryClient, schema_id: int, name: str) -> tuple[str, str]:
    """Return the schema a message was written with, or an empty string and the reason.

    If the registry can't be reached this raises. Good records must wait, not be rejected.
    """
    try:
        schema = client.get_schema(schema_id)
    except SchemaRegistryError as error:
        if error.http_status_code == 404:
            return "", f"unreadable: schema {schema_id} is not registered"
        raise
    parsed = json.loads(schema.schema_str) if schema.schema_type == "AVRO" else None
    if not isinstance(parsed, dict) or parsed.get("name") != name:
        return "", f"unreadable: schema {schema_id} is not for {name}"
    return schema.schema_str, ""


class Publisher:
    """Sends records as Avro. A failed delivery stops the program instead of being skipped."""

    def __init__(self, contracts: dict[str, Contract]):
        self._producer = Producer(
            {
                "bootstrap.servers": BOOTSTRAP,
                "enable.idempotence": True,
                "linger.ms": 50,
                "compression.type": "zstd",
            }
        )
        client = registry()
        # The setup step registers schemas. A producer must never add one by accident.
        options = {"auto.register.schemas": False}
        self._serializers = {
            name: AvroSerializer(client, contract.avro_json, conf=options)
            for name, contract in contracts.items()
            if contract.is_topic
        }
        self._error: KafkaError | None = None

    def send(self, topic: str, key: str, value: dict[str, Any] | bytes) -> None:
        if isinstance(value, dict):
            context = SerializationContext(topic, MessageField.VALUE)
            value = self._serializers[topic](value, context)
        while True:
            try:
                self._producer.produce(topic, value, key.encode(), on_delivery=self._delivered)
                break
            except BufferError:
                self._producer.poll(0.5)
        self._producer.poll(0)

    def flush(self) -> None:
        """Wait until Kafka has confirmed every message sent so far."""
        waiting = self._producer.flush(60)
        if self._error:
            raise RuntimeError(f"Kafka refused a message: {self._error}")
        if waiting:
            raise RuntimeError(f"Kafka did not confirm {waiting} messages within 60 seconds")

    def _delivered(self, error: KafkaError | None, _: Message) -> None:
        self._error = self._error or error
