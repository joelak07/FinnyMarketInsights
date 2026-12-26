# FinnyMarketInsights

FinnyMarketInsights shows a Consumer Market Insights analyst which products, brands and prices
are winning in a market, and why. It processes live sales and customer reviews from a simulated
US personal care market, runs offline on one PC, and uses only free tools.

Phase 1 is in place: the market generator, data contracts, Kafka and a schema registry. The
[design](docs/architecture.md) covers the full platform, including the parts not built yet.

## Run it

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/). On Windows, limit
its memory by saving these lines as `.wslconfig` in your user folder, then run `wsl --shutdown`
and restart Docker Desktop:

```
[wsl2]
memory=10GB
```

Then, in this folder:

```
docker compose build
docker compose run --rm finny history
docker compose up -d
docker compose logs -f generator
```

The second command writes 21 months of sales, reviews and prices to `data/`, about 330 MB. The
third starts Kafka and the live stream. One simulated hour passes each minute, so the log shows
a finished day every 24 minutes. To go faster, set `SPEED=3600` in a file named `.env` and run
`docker compose up -d` again, and a day takes 24 seconds.

To read events as they arrive (the text is readable, but the Avro format adds odd characters):

```
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh --bootstrap-server localhost:19092 --topic product_review
```

Stop with `docker compose stop`. The stream continues from the same place next time. To start
again from the first live day, run `docker compose down -v` and delete `data/state`.

## Cause a problem on purpose

Run these while the stack is up:

| Command | What it does |
| --- | --- |
| `docker compose run --rm finny inject breaking-schema` | Tries to add a required field. The registry refuses it |
| `docker compose run --rm finny inject broken` | Sends 20 records that break the sales contract |
| `docker compose run --rm finny inject late` | Sends 20 sales from three days earlier |
| `docker compose run --rm finny inject unknown-product` | Sends 20 sales of a product that isn't on the list |
| `docker compose run --rm finny inject repeated-day` | Sends one retailer's previous day again |

Until phase 2 is built, broken, late and repeated records simply arrive in Kafka. Spark will
handle them.

## Develop

Install [uv](https://docs.astral.sh/uv/), then:

```
uv sync
uv run pytest -m "not kafka"
docker compose up -d --wait kafka schema-registry
uv run pytest -m kafka
```
