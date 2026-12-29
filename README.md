# Brazil · Sugar ethanol production

Compare fortnightly crushing volumes with the split between sugar and ethanol. Align the dates with the Centre-South crop year.

**Energy and biofuels** · Python 3.11 · [Portfolio index](https://github.com/pedronipalhares/br-slaughter-ibge-extractor/tree/portfolio)

> **Download verified** · The live run produced 3 local file(s) and passed the runner’s output checks. This confirms retrieval at test time. It does not establish that every historical period is complete.

## Data and method

**Source** — `app.powerbi.com`, `unicadata.com.br`, `wabi-brazil-south-api.analysis.windows.net`

1. [br_sugar_ethanol_production](extractors/br_sugar_ethanol_production.py) → `BR_CRUSHING_VOLUMES_FORTNIGHTLY.csv`, `BR_ETHANOL_PRODUCTION_FORTNIGHTLY.csv`, `BR_SUGAR_PRODUCTION_FORTNIGHTLY.csv`.

**Implementation guide** — [`extract_id()`](extractors/br_sugar_ethanol_production.py#L254) · [`_fetch_data()`](extractors/br_sugar_ethanol_production.py#L275) · [`_process_crushing_data()`](extractors/br_sugar_ethanol_production.py#L322) · [`_process_sugar_data()`](extractors/br_sugar_ethanol_production.py#L370) · [`_process_ethanol_data()`](extractors/br_sugar_ethanol_production.py#L418) · [`extract()`](extractors/br_sugar_ethanol_production.py#L491) · [`run()`](extractors/br_sugar_ethanol_production.py#L532)

## Installation

Use an isolated environment. The commands below use macOS or Linux.

```sh
git clone https://github.com/pedronipalhares/br-sugar-ethanol-production-extractor.git
cd br-sugar-ethanol-production-extractor
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## Access and configuration

Use your own authorized account or API key. You can export environment variables directly or create a local file with blank fields.

```sh
cp -n .env.example .env
chmod 600 .env
```

Open `.env` in a text editor. Existing environment variables take precedence. Never share the file, request headers or unredacted tracebacks.

- `UNICA_REPORT_KEY` — Optional public report identifier for Power BI discovery. HTML discovery is the fallback.

## Run and verify

```sh
python -m unittest -v
python run.py --check
python run.py
```

The tests load the source modules with outbound connections disabled and check local file writes, empty results, path containment and log redaction. The second command prints the [execution plan](source.json) without downloading data. The final command runs the pipeline.

## Outputs

Look under `datasets/`. The runner checks for populated files and reports how many were written during this run. A prior file can remain available when the source has no update. Check observation dates before using it.

| File or pattern | Fields and units |
| --- | --- |
| `BR_CRUSHING_VOLUMES_FORTNIGHTLY.csv` | `Reference_Date`, `Fortnight`, `Harvest`, `Crushing_tons` |
| `BR_ETHANOL_PRODUCTION_FORTNIGHTLY.csv` | `Reference_Date`, `Fortnight`, `Input`, `Product`, `Harvest`, `Production_m3` |
| `BR_SUGAR_PRODUCTION_FORTNIGHTLY.csv` | `Reference_Date`, `Fortnight`, `Harvest`, `Production_tons` |

## Inspect a result

Run this from the repository root after a successful refresh.

```python
from pathlib import Path

import pandas as pd

files = sorted(Path("datasets").glob("BR_CRUSHING_VOLUMES_FORTNIGHTLY.csv"))
if not files:
    raise FileNotFoundError("Check the download summary and available products.")
frame = pd.read_csv(files[0], low_memory=False)
print(files[0].name, frame.shape)
print(frame.columns.tolist())
print(frame.tail(5).to_string(index=False))
```

## Troubleshooting and reproducibility

- **Access error** — Check the provider’s availability and your access rights. For HTTP 429, wait before retrying. Keep certificate verification enabled.
- **Empty or changed output** — Compare the source release with the expected fields above. Review the parser before filling gaps or treating missing values as zero.
- **Revision history** — Archive dated copies outside Git and record the retrieval date and source release. Re-running the same query can revise prior periods.

The repository tracks code and declared reference files. Credentials, local inputs, downloaded data, logs and virtual environments stay out of Git. Review the original provider’s terms before sharing derived data.
