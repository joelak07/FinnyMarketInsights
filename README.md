# FinnyMarketInsights

[![CI](https://github.com/joelak07/FinnyMarketInsights/actions/workflows/ci.yml/badge.svg)](https://github.com/joelak07/FinnyMarketInsights/actions/workflows/ci.yml)

FinnyMarketInsights shows a Consumer Market Insights analyst which products, brands and prices
are winning in a market, and why. It is a complete data platform that runs offline on one 16 GB PC
with free tools: live sales through Kafka and Spark, tested reports with Airflow and dbt,
dashboards, monitoring, and an assistant that answers questions in plain English.

The market is simulated: personal care products from 12 brands, sold in 16 countries. Because the
generator writes down the true figures, every report can be checked against the right answer.

![The market share page of the dashboard](docs/images/market-share.png)

## How it works

```mermaid
flowchart LR
  generator["Market generator<br/>Python"] -->|live events| kafka["Kafka and<br/>schema registry"]
  generator -->|21 months of files| landing["Landing folder"]
  contracts["Data contracts<br/>YAML"] -.->|schemas and rules| kafka
  contracts -.-> lake
  kafka -->|Spark streaming| lake["Delta Lake<br/>raw, clean, duplicates, quarantine"]
  landing -->|Spark, started by Airflow| lake
  lake -->|changed days only| postgres["Postgres<br/>star schema and answer tables, by dbt"]
  postgres --> dashboard["Analyst dashboard<br/>Streamlit"]
  postgres --> assistant["Ask Finny<br/>local model and pgvector"]
  lake -.-> monitoring["Prometheus and Grafana"]
  postgres -.-> monitoring
```

1. The generator sends sales, reviews and price changes, with late, repeated and broken records
   mixed in on purpose.
2. Spark checks each record against its data contract. Good records go to the clean table, repeats
   to duplicates, and broken ones to quarantine with the reason.
3. Airflow loads the files, checks that nothing was lost, copies the days that changed to Postgres,
   and has dbt rebuild and test the reports.
4. The analyst uses the dashboard, or asks Finny.

## Results

| What was tested | Result |
| --- | --- |
| History, 6.6 million sales lines over 638 days | Every day matches the answer key, for each brand |
| Live stream, with Spark killed in the middle of its work | Every complete day matches the answer key |
| Six events hidden in the data, such as a price rise that costs a brand market share | The reports show all six |
| A schema change that would break existing readers | The registry refuses it |
| A sale that arrives three days late | Only its own day is rebuilt |
| Assistant, on 30 questions it was not tuned on | 25 right |
| Memory | The largest mode is limited to 7.5 GB |

## Design choices

- **Contracts are the only place where fields and rules are defined.** The Kafka schemas, the Spark
  checks, the Postgres columns and the descriptions in dbt are generated from them.
- **Nothing is lost or counted twice.** Spark can repeat a batch after a crash, so every write is safe
  to repeat. For every day, raw records must equal clean, duplicate and quarantined records together.
- **The same day always gives the same events.** This makes restarts, rebuilds and the answer key
  possible.
- **Problems are kept and explained.** A broken record keeps its original content and the reason. A
  sale of an unknown product or store is kept, and filled in once the product or store is on its list.
- **The assistant is the last layer, and nothing depends on it.** Its model is small enough for a
  2 GB GPU and got 5 of 30 test questions wrong, so it always shows its query or its reviews.

The [design document](docs/architecture.md) has the data model, the trade-offs and the limits. All
brands and figures are invented, so the findings say nothing about real products.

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
third starts Kafka, the live stream and Spark. One simulated hour passes each minute, so the log shows
a finished day every 24 minutes. To go faster, set `SPEED=3600` in a file named `.env` and run
`docker compose up -d` again, and a day takes 24 seconds.

To read events as they arrive (the text is readable, but the Avro format adds odd characters):

```
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh --bootstrap-server localhost:19092 --topic product_review
```

Stop with `docker compose stop`. The stream continues from the same place next time. To start
again from the first live day, run `docker compose down -v` and delete `data/state` and
`data/answer_key/injected.jsonl`.

## Watch the stream

Open http://127.0.0.1:3000 while the stack is up. Grafana shows the records per table, the delay
from Kafka to the clean table, the reasons for broken records, and any alerts. The figure to
watch is "Records not accounted for", which must be 0.

Prometheus raises an alert when Spark stops, records don't balance, data arrives later than its
contract allows, nothing arrives, or more than 2% of new records are broken. To see one, run
`docker compose stop spark` and wait two minutes.

## Cause a problem on purpose

Run these while the stack is up:

| Command | What it does |
| --- | --- |
| `docker compose run --rm finny inject breaking-schema` | Tries to add a required field. The registry refuses it |
| `docker compose run --rm finny inject broken` | Sends 20 records that break the sales contract |
| `docker compose run --rm finny inject late` | Sends 20 sales from three days earlier |
| `docker compose run --rm finny inject unknown-product` | Sends 20 sales of a product that isn't on the list |
| `docker compose run --rm finny inject repeated-day` | Sends one retailer's previous day again |

Spark checks every message against its contract. Good records go to the clean table, repeats to
duplicates, and broken ones to quarantine with the reason. To see the counts and confirm that
nothing was lost or counted twice:

```
docker compose run --rm check
```

## Stop Spark in the middle of its work

This makes Spark die just after it writes the clean table, before the batch is finished:

```
docker compose stop spark
docker compose run --rm --no-deps spark stream --once --crash-after clean
docker compose up -d spark
docker compose run --rm check
```

Spark repeats the unfinished batch, and the check still balances. `--crash-after` also accepts
`raw`, `duplicates` and `quarantine`. The crash needs new messages to work on, so let the
generator run for a while first.

## Build the reports

Streaming and reporting take turns, so that both fit in memory. Stop the stream, then start
Airflow, which needs about 7 GB for its containers:

```
docker compose stop
docker compose --profile batch build
docker compose up -d airflow dashboard grafana
```

Open http://127.0.0.1:8080 to watch the `market_reports` pipeline. It starts by itself the first
time, and loads the 21 months of history. Later runs only copy the days that changed:

1. `load_files` loads new and changed files into the lake, with the same contract checks.
2. `check_balance` stops the run if any record was lost or counted twice.
3. `copy_to_postgres` copies the days whose sales changed.
4. `build_and_test_reports` rebuilds those days with dbt and tests the result.

To redo a past day, trigger the pipeline with the dates in `rebuild_from` and `rebuild_to`. The
state of the last run is in Grafana, under Reports.

## Use the dashboard

Open http://127.0.0.1:8501. Each page answers one of the analyst's questions:

| Page | Question |
| --- | --- |
| Products | Which products sold better this year than last? |
| Market share | Which brands are losing market share? |
| Countries and regions | Which places are doing better, and which brands win there? |
| Brand scorecard | Which brands are doing better overall? |
| Price changes | Did a price change help or hurt? |
| Reviews | What do customers praise or complain about? |

You are an analyst at Castellan Brands, and its brands are shown in blue. The dashboard only needs
Postgres, so Airflow can be stopped. Its database account can read the answer tables and nothing
else. The same tables can be queried directly, in the `marts` schema:

```
docker compose exec postgres psql -U finny -c "select brand, market_share, share_change_points, revenue_growth, rating from marts.mart_brand_scorecard order by share_change_points"
```

## Ask Finny

![A question to Finny, with its answer](docs/images/ask-finny.png)

The dashboard's last page, **Ask Finny!**, answers questions such as "How much market share did Avelisse lose, and
what do its customers complain about?" Start it once the reports are built, with Airflow stopped:

```
docker compose stop airflow
docker compose up -d dashboard review-index
```

The first start downloads the models, about 5 GB in all. After that it works offline, with no account
and no costs. `docker compose logs review-index` says when the assistant is ready.

With an NVIDIA GPU, save this line in a file named `.env`. On Linux and macOS, use `:` instead of `;`:

```
COMPOSE_FILE=docker-compose.yml;docker-compose.gpu.yml
```

On a laptop with a 2 GB GPU, answers take 2 to 5 seconds. Without the GPU, the first took 46 seconds
and the next one 7.

**It got 25 of 30 test questions right:** 14 of 18 on figures, 6 of 7 on reviews, and 5 of 5 on both
together. Before the last round of tuning, it got 19 of the same 30. The gain came from code, not from
the model: rankings, counts and price changes follow fixed patterns, so code now writes those queries.
It answered 14 of the 18 figure questions that way, all of them right. The model wrote the queries for
the other four and got all four wrong, because a model that fits a 2 GB GPU makes mistakes. That is
why the page always shows the query, and why the other pages don't use the assistant.

The questions were written before the tuning and not used for it, but by the same developer as the
code, so questions from other people may score lower. [Every question and
result](assistant/SCORE.md) is listed. To repeat the test, run `uv run finny score`.

How it works:

1. The question is sorted by the example questions that mean nearly the same.
2. For figures, code writes the query if it understands every word of the question. Otherwise the
   model writes a query for one table. If Postgres refuses it, the model gets the
   reason and tries again.
3. For reviews, pgvector finds the closest ones, and the model sums them up. Every statement names
   its reviews, and statements that share no words with them are dropped.

The model can't do any harm. Its database account can only read the answer tables, for at most
five seconds, and Postgres accepts nothing but a single `SELECT` from it.

To go back to streaming, run `docker compose --profile batch --profile assistant stop` and then `docker compose up -d`.

## Develop

Install [uv](https://docs.astral.sh/uv/), then:

```
uv sync
uv run pytest
docker compose up -d --wait kafka schema-registry
uv run pytest -m kafka
```

The Spark tests run in a container, because Spark needs extra files to run on Windows. The second
command compares the real tables with the generator's answer key. Before running it, stop the
generator and give Spark a minute to catch up.

```
docker compose build spark
docker compose run --rm spark-test -m spark
docker compose run --rm spark-test -m lake
```

To check the finished reports against the answer key, including the six planted events, and to
open every dashboard page:

```
uv run pytest -m reports
```

And to test the assistant, with the models running:

```
uv run pytest -m assistant
```
