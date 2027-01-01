# FinnyMarketInsights: design

Design as of 26 December 2026.

FinnyMarketInsights tells a Consumer Market Insights analyst which products, brands and prices are winning in a market, and why. It processes live sales and customer reviews from a simulated market, runs offline on one 16GB PC, and uses only free tools.

## Questions the platform answers

The analyst works for one brand owner and compares its brands with competitors across every retailer in the market. Each question has one agreed metric and one table that answers it.

| Question | Metric | Table |
| --- | --- | --- |
| Which products sold better this year than last? | Revenue and units, same calendar dates in both years | `mart_product_yoy` |
| Which brands are losing market share? | Brand revenue ÷ category revenue, change in percentage points | `mart_brand_share` |
| Which brands are doing better overall? | Share, growth, price level, rating and return rate, side by side | `mart_brand_scorecard` |
| Did a price change help or hurt? | Units and revenue before and after, against the rest of the category | `mart_price_impact` |
| What do customers praise or complain about? | Reviews and average rating by theme | `mart_review_themes` |
| Which countries and regions are doing better, and which brands win there? | Revenue, growth and brand share by place | `mart_country_scorecard`, `mart_region_scorecard`, `mart_country_brands`, `mart_country_months` |

The scorecard shows each measure separately. A single “best brand” score would hide the trade-offs an analyst has to explain.

## Architecture

Live events and daily files go through the same contract check and end up in the same clean tables. Live events are first saved in the raw layer. Files are not copied there, because the landing folder already keeps them exactly as received.

```mermaid
flowchart TB
  subgraph market["Simulated market, in Python"]
    live["Live events<br/>Sales, reviews and price changes"]
    files["Files<br/>21 months of history, daily product list"]
  end
  live --> kafka["Kafka and schema registry<br/>One topic per event type"]
  files --> airflow["Airflow<br/>Loads files, starts dbt, rebuilds past days"]
  subgraph lake["Spark and Delta Lake"]
    raw["Raw<br/>Exactly as received"]
    clean["Clean<br/>Passed the contract, duplicates removed"]
    duplicates["Duplicates<br/>Repeats of a clean record"]
    quarantine["Quarantine<br/>Broken records and the reason"]
    raw -->|pass| clean
    raw -->|repeat| duplicates
    raw -->|fail| quarantine
  end
  kafka --> raw
  airflow -->|same checks| clean
  subgraph postgres["Postgres, built and tested by dbt"]
    marts["Star schema and answer tables"]
    vectors["Review search index, pgvector"]
    marts --> vectors
  end
  clean --> marts
  marts --> dashboard["Analyst dashboard, Streamlit"]
  marts --> assistant["Assistant, local model through Ollama"]
  vectors --> assistant
```

Grafana watches the whole pipeline: delay, freshness, failed records and row counts.

## Data

A Python generator simulates a personal care market: shampoo, body wash, face cream and sunscreen. Brand names are invented, all money is in USD, and a fixed random seed makes every run repeatable.

| Source | Arrives as | Rough volume |
| --- | --- | --- |
| Sales and returns, one row per product on a receipt | Live, through Kafka | 10,000 a day |
| Customer reviews: rating and text | Live, through Kafka | 100 a day |
| Price and promotion changes | Live, through Kafka | 20 a day |
| Product list: brand, category, pack size, owner | One file a day | 200 products |
| Sales, reviews and prices for January 2025 to September 2026 | Files, loaded once | 6.6 million sales rows |

The market has 12 brands from 4 owners, sold by 5 retailers in 160 stores. A store list file, loaded once and with its own contract, gives each store’s retailer, country and region. The full generated history has 6.6 million sales rows and takes 330 MB on disk.

**Countries and regions.** The stores are in 16 countries: the United States and Canada (North America), Mexico and Brazil (Latin America), the United Kingdom and Sweden (North Europe), Germany and France (West Europe), Italy and Spain (South Europe), the United Arab Emirates and South Africa (Middle East and Africa), and Japan, India, South Korea and Australia (Asia Pacific). Each country has its own size, growth and favourite brands, and sunscreen sells in the local summer. To keep the model simple, a retailer charges the same USD price in every country, so there are no exchange rates. All these figures are invented.

**A faster clock.** Live data continues from 1 October 2026, and one simulated hour passes each real minute. A full trading day therefore takes 24 minutes to demo. Every report uses the latest finished simulated day as “today”, never the PC’s clock.

**Planted events.** The generator hides known events in the data and writes them to an answer key. Automated tests then check that the reports find them:

1. A brand raises prices by 12% in March 2026 and loses share.
2. A shampoo recipe changes, then ratings fall and complaints about scent rise.
3. A competitor launches a sunscreen in May 2026 and takes share.
4. A product moves from face cream to sunscreen in July 2026, which would create false growth in a careless report.
5. A retailer sends the same day of sales twice.
6. A brand is pushed in Asia Pacific from April 2026, and takes share there and nowhere else.

## Data contracts

Each source has one contract file, written in the Open Data Contract Standard and kept in Git. The Kafka schemas, Spark checks and column descriptions are generated from it, so a rule is written only once.

| Contract | Unique key | Main rules | Data is due |
| --- | --- | --- | --- |
| `sales_line` | `event_id` | Quantity is at least 1, type is sale or return, price is above zero in USD | Within 5 minutes |
| `product_review` | `review_id` | Rating is 1 to 5, text is not empty, reviewer ID is random | Within 5 minutes |
| `price_change` | `event_id` | New price is above zero, start time is present | Within 5 minutes |
| `product_list` | `product_id` + `file_date` | Every product has a brand, category and owner | Once per simulated day |

This is part of the sales contract:

```yaml
apiVersion: v3.1.0
kind: DataContract
id: sales-line
name: Sales lines
version: 1.0.0
status: active
schema:
  - name: sales_line
    logicalType: object
    physicalType: topic
    properties:
      - name: event_id
        logicalType: string
        required: true
        primaryKey: true
        primaryKeyPosition: 1
        description: Unique per event. Used to remove duplicates.
      - name: event_time
        logicalType: timestamp
        required: true
        description: When the sale happened, in UTC.
      - name: product_id
        logicalType: string
        required: true
        quality:
          - id: product_id_format
            metric: invalidValues
            arguments:
              pattern: '^P[0-9]{5}$'
            mustBe: 0
            severity: error
      - name: line_type
        logicalType: string
        required: true
        quality:
          - id: line_type_known
            metric: invalidValues
            arguments:
              validValues: [sale, return]
            mustBe: 0
            severity: error
slaProperties:
  - property: latency
    value: 5
    unit: m
```

What happens when a contract is broken depends on the problem:

- **Incompatible schema change:** the schema registry refuses to register it, and the build fails.
- **Unreadable record or broken rule:** the record goes to quarantine with its original content, the reason and its Kafka position. It can be replayed after a fix.
- **Unknown product:** the sale is kept and marked “unknown product”, because the product list may simply be late. The next build fills it in.
- **Unknown store:** the sale counts for the whole market, but for no country until its store is on the list. The next build fills it in.
- **Impossible date:** a sale dated after the latest product list is kept, but no report counts it or takes its date as “today”.
- **Late source:** an alert shows in Grafana, and reports show the date they are complete up to.

## Data model

The business layer is a star schema: sales and reviews in the middle, described by product, store, price and date. dbt builds it in Postgres, along with the answer tables.

| Table | One row per |
| --- | --- |
| `fct_sales` | Product on a receipt, including returns |
| `fct_reviews` | Review, with rating and themes |
| `dim_product` | Product and period in which its details were unchanged |
| `dim_price` | Product, retailer and period in which the price was unchanged |
| `dim_store` | Store, with its retailer, country and region |
| `dim_date` | Calendar day |

Four definitions keep every report consistent:

- **Revenue** is sales minus returns, after promotions.
- **Market share** is a brand’s revenue divided by all revenue in the category. Share by units is shown next to it.
- **This year against last year** compares the same calendar dates and leaves out the unfinished day. Products launched during either year are labelled new, not shown as growth.
- **Category history** can be read two ways. Reports use today’s categories for both years, so moving a product doesn’t look like growth. The category at the time of sale is also kept.

## Keeping the numbers correct

Every day must satisfy one check: raw records = clean records + duplicates + quarantined records. If it doesn’t, that day’s reports are not published. Each part is its own table, so the check compares real rows. Here a day is the day Kafka received the record, because an unreadable record has no sale date.

| Problem | How it is handled |
| --- | --- |
| The same event arrives twice | Spark merges on `event_id`, looking only in that event’s date, so the check stays fast |
| Spark stops mid-batch | It resumes from its checkpoint. Raw writes carry a batch number, so Delta Lake skips a repeated batch |
| A sale arrives days late | It is filed under the day it happened, and Airflow rebuilds that day |
| One past day must be redone | Airflow deletes and rebuilds that day in a single transaction, so running it twice gives the same result |
| A product list is corrected later | dbt finds the days whose sales now match a different product row, and rebuilds those days |
| Product details change | History is built from the dated product files, so any past day can be rebuilt |

Two details are easy to get wrong:

- **Spark’s `foreachBatch` can repeat a batch after a failure.** The batch number and the merge are what prevent duplicates, not Spark alone.
- **Kafka deletes old messages by timestamp.** Messages carry the real publishing time, and the simulated sale time is a separate field. Otherwise Kafka could treat simulated past sales as expired.

## Running on a 16GB PC

The platform runs in three modes, one at a time, and the largest is limited to 7.5 GB. Docker is capped at 10 GB, which leaves the rest for Windows.

| Memory limit (GB) | Streaming | Batch | Assistant |
| --- | --- | --- | --- |
| Generator | 0.5 | – | – |
| Kafka and schema registry | 1.5 | – | – |
| Spark | 3.0 | – | – |
| Postgres | – | 1.5 | 1.5 |
| Airflow, with Spark and dbt | – | 5.0 | – |
| Dashboard | – | 0.5 | 0.5 |
| Prometheus and Grafana | 0.75 | 0.5 | – |
| Ollama | – | – | 3.0 |
| **Total** | **5.75** | **7.5** | **5.0** |

These are the limits set in `docker-compose.yml`. The batch mode runs Grafana without Prometheus. Airflow is the tightest: its standard Docker setup asks for at least 4 GB, so this design uses the lighter LocalExecutor without Celery or Redis. Airflow, Spark and dbt share one container with a 5 GB limit, and used 3.4 GB at most in tests. The history is loaded in parts of 500,000 rows, because loading all 6.6 million sales at once ran out of memory. A container per task would need access to Docker itself, which means control of the whole PC.

The internet is needed once, to download the Docker images and models. After that, everything works offline.

## Assistant

The assistant is a thin layer over the answer tables and the review search index. It picks a route for each question, by comparing it with example questions:

- **SQL:** “Which shampoo brands lost share this year?” Code writes the query if it understands every word of the question, and the model writes the rest. The answer shows both the query and the result.
- **Review search:** “What do people dislike about this shampoo?” It finds matching reviews and summarises them with the number of each one.
- **Both:** “Why did this brand decline?” SQL finds when and where, then reviews from that period help explain it.

The model can read only the answer tables. Its query runs as a Postgres cursor, which accepts nothing but a single `SELECT`, and it has a time limit and a row limit. Figures on screen come from the query’s result, never from the model’s own words.

Ollama runs in a container, so nothing has to be installed on the PC. The question model, Qwen2.5-Coder 1.5B, has an Apache 2.0 license and fits a 2 GB GPU. The search model, all-MiniLM, is tiny and runs on the processor. Many reviews share the same words, so 65,650 reviews need only 1,674 entries in the index, and an exact search is fast enough.

**Measured result: 25 of 30 right.** Two earlier versions got 18 and 21 of 30 in their own exams. Each time, the old questions became practice, and a new exam was written before the tuning. The version before the last tuning got 19 of 30 on the current exam. What helped most was giving the small model less to do:

- It sees one table at a time instead of all of them.
- Brand and product names are looked up in lists, not guessed.
- Rankings, counts and price changes follow fixed patterns, so code writes those queries (`rankings.py`). If one word isn't understood, the model gets the question instead.
- Code catches queries that are valid but wrong, such as a brand copied from an example.

In the exam, code answered 14 of the 18 questions about figures alone, all of them right. The model got the other four wrong, so the dashboard never depends on the assistant.

## Interview demos

Each demo is one command, followed by a result on screen.

| Demo | What the interviewer sees | What it proves |
| --- | --- | --- |
| Break a contract | Bad records land in quarantine with reasons, and the reports don’t change | Data contracts |
| Stop Spark mid-stream | After a restart, the daily check still balances | Fault tolerance |
| Send a retailer’s day twice | Revenue stays the same, and the duplicate count rises | Safe reprocessing |
| Send sales three days late | Only the affected day is rebuilt, and its total rises | Late data |
| Move a product to another category | Growth stays honest under today’s categories | Data modeling |
| Ask why a brand lost share | The price rise planted in March appears, checked against the answer key | Business value |

## Build order

Each phase ends with something that runs, so the project can be shown before it is finished. Automated tests run on GitHub from phase 1.

1. **Data and contracts.** The generator, contract files, Kafka and the schema registry. Done when live events flow and an incompatible schema is refused.
2. **Streaming.** Spark builds the raw, clean and quarantine tables. Done when stopping Spark loses and duplicates nothing.
3. **Reports.** Airflow and dbt load the history and build the star schema and answer tables. Done when tests find all the planted events.
4. **Dashboards.** Streamlit for the analyst and Grafana for pipeline health. Done when all five questions can be answered by clicking.
5. **Assistant.** SQL and review search. Done when the 30-question score is measured.
6. **Presentation.** A README with the diagram, design reasons, measured results and a short demo recording.

## Tool choices and limits

| Choice | Reason | What it costs |
| --- | --- | --- |
| Kafka, not Google Pub/Sub | It already does publish and subscribe, and runs offline | One broker, so no protection if it fails |
| Delta Lake on local disk, not MinIO | MinIO’s open-source repository was [archived in April 2026](https://github.com/minio/minio) | Cloud storage is described, not demonstrated |
| Avro with a schema registry | Compatibility is checked before a schema is used | Spark can’t read the registry’s format directly, so the job must remove a 5-byte header and look up each schema |
| Postgres for reports and review search | One database instead of two | Not built for billions of rows |
| Qwen2.5-Coder 1.5B, not 3B | The 3B model has a [more restrictive research license](https://qwenlm.github.io/blog/qwen2.5-coder-family) and needs more memory | Weaker SQL |

The data is simulated, so its findings say nothing about real brands. Review text is built from templates and will sound repetitive. The simulation also covers every sale in the market, while real market data is usually estimated from a sample of stores.

### Versions

The newest releases on 26 December 2026 were PySpark 4.3.0, Delta Lake 4.5.0, Airflow 3.4.1 and dbt-postgres 1.11.0. Delta Lake 4.5.0 accepts PySpark 4.1 to 4.3. These are the versions the project uses.

### Sources

- [Airflow: running in Docker](https://airflow.apache.org/docs/apache-airflow/3.4.0/howto/docker-compose/index.html)
- [Microsoft: foreachBatch guarantees and Delta Lake batch numbers](https://learn.microsoft.com/azure/databricks/structured-streaming/foreach)
- [Open Data Contract Standard: data quality rules](https://github.com/bitol-io/open-data-contract-standard/blob/main/docs/data-quality.md)
- [Spark issue on the schema registry format](https://www.mail-archive.com/issues@spark.apache.org/msg266281.html)
- [Qwen2.5-Coder licenses](https://qwenlm.github.io/blog/qwen2.5-coder-family)
- [MinIO repository status](https://github.com/minio/minio)
- PyPI: [pyspark](https://pypi.org/project/pyspark/), [delta-spark](https://pypi.org/project/delta-spark/), [apache-airflow](https://pypi.org/project/apache-airflow/), [dbt-postgres](https://pypi.org/project/dbt-postgres/)
