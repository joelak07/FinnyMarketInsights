"""Run against the real containers: docker compose up -d kafka schema-registry"""

import json
import uuid
from datetime import date

import pytest
from confluent_kafka import Consumer
from confluent_kafka.schema_registry.avro import AvroDeserializer
from confluent_kafka.serialization import MessageField, SerializationContext

from finny import kafka, live
from finny.contracts import Contract

pytestmark = pytest.mark.kafka


@pytest.fixture
def contract(loaded) -> Contract:
    """The sales contract under a new name, so tests never touch the real topics."""
    spec = json.loads(json.dumps(loaded["sales_line"].spec))
    spec["schema"][0]["name"] = f"test_{uuid.uuid4().hex[:8]}"
    return Contract(spec)


def test_breaking_schema_is_refused_and_optional_field_is_accepted(contract):
    client = kafka.registry()
    first = kafka.register(client, contract)
    assert kafka.register(kafka.registry(), contract) == first
    with pytest.raises(kafka.IncompatibleSchema):
        kafka.register(client, contract, live.breaking_schema(contract))
    contract.fields.append({"name": "coupon", "logicalType": "string"})
    assert kafka.register(client, Contract(contract.spec)) != first


def test_records_survive_the_trip_through_kafka(contract, market):
    kafka.create_topics([contract])
    kafka.create_topics([contract])  # Running setup twice must be harmless.
    kafka.register(kafka.registry(), contract)
    sent = market.day(date(2026, 10, 1)).sales.slice(0, 50).to_pylist()
    publisher = kafka.Publisher({contract.name: contract})
    for record in sent:
        publisher.send(contract.name, record["store_id"], record)
    publisher.flush()

    consumer = Consumer(
        {
            "bootstrap.servers": kafka.BOOTSTRAP,
            "group.id": contract.name,
            "auto.offset.reset": "earliest",
        }
    )
    consumer.subscribe([contract.name])
    read = AvroDeserializer(kafka.registry())
    received = []
    while len(received) < len(sent):
        message = consumer.poll(20)
        assert message is not None, "Kafka returned nothing for 20 seconds"
        assert not message.error()
        received.append(
            read(message.value(), SerializationContext(contract.name, MessageField.VALUE))
        )
    consumer.close()
    by_id = {r["event_id"]: r for r in received}
    assert by_id == {r["event_id"]: r for r in sent}
