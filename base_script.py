import html
import json
import re
import requests
import sys
import time
from datetime import datetime, timezone
import os
from jinja2 import Template
from collections import defaultdict
import csv

def load_supplementary_metadata():
    """Loads supplementary metadata from supplementary.json."""
    supplementary_file = "supplementary.json"
    if os.path.exists(supplementary_file):
        try:
            with open(supplementary_file, "r", encoding="utf-8") as file:
                return json.load(file)
        except json.JSONDecodeError:
            sys.stderr.write("ERROR: Failed to parse supplementary.json. Using default values.\n")
            return {}
    return {}

SUPPLEMENTARY_METADATA = load_supplementary_metadata()

def load_crossref_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError:
            sys.stderr.write("WARNING: Failed to parse crossref_cache.json. Starting with empty cache.\n")
    return {}

def save_crossref_cache(cache, quiet=False):
    # write to a temporary file first, so an interrupted run can't leave a broken cache
    tmp_file = CACHE_FILE + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, ensure_ascii=False)
    os.replace(tmp_file, CACHE_FILE)
    if not quiet:
        print(f"Saved CrossRef cache to {CACHE_FILE}")

CACHE_FILE = "crossref_cache.json"
CROSSREF_CACHE = load_crossref_cache()

def fetch_crossref_work(doi):
    url = f"https://api.crossref.org/works/{doi}"
    try:
        response = requests.get(url, timeout=(10, 120))
        response.raise_for_status()
        return response.json().get("message", {})
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"CrossRef request failed for {doi}: {e}") from e
    except ValueError as e:
        raise RuntimeError(f"CrossRef returned invalid JSON for {doi}: {e}") from e

ABSTRACT_HEADINGS = {"abstract", "summary", "graphical abstract", "one sentence summary"}

def clean_abstract(raw):
    """Turns a JATS (CrossRef) or HTML (Europe PMC) abstract into plain text,
    with paragraphs separated by blank lines."""
    if not raw:
        return ""
    text = re.sub(r"<(jats:)?title[^>]*>(.*?)</(jats:)?title>",
                  lambda m: "" if m.group(2).strip().lower() in ABSTRACT_HEADINGS else f"\n\n{m.group(2)}: ",
                  raw, flags=re.S | re.I)
    text = re.sub(r"<h[1-6][^>]*>(.*?)</h[1-6]>",
                  lambda m: "" if m.group(1).strip().lower() in ABSTRACT_HEADINGS else f"\n\n{m.group(1)}: ",
                  text, flags=re.S | re.I)
    text = re.sub(r"</?(jats:)?(p|sec|br)\b[^>]*>", "\n\n", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    paragraphs = [" ".join(p.split()) for p in text.split("\n\n")]
    paragraphs = [p for p in paragraphs if p]
    # merge section headings like "Objectives:" into the following paragraph
    merged = []
    for p in paragraphs:
        if merged and merged[-1].endswith(":") and len(merged[-1]) <= 60:
            merged[-1] = f"{merged[-1]} {p}"
        else:
            merged.append(p)
    paragraphs = merged
    if paragraphs and paragraphs[0].lower().rstrip(":.") in ABSTRACT_HEADINGS:
        paragraphs = paragraphs[1:]
    if paragraphs:
        first_word = paragraphs[0].split(" ", 1)
        if first_word[0] in ("Abstract", "Summary") and len(first_word) > 1 and first_word[1][:1].isupper():
            paragraphs[0] = first_word[1]
    return "\n\n".join(paragraphs)

def fetch_europepmc_abstract(doi, attempts=5):
    """Returns the abstract, "" if Europe PMC has none, or None if the request failed."""
    url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
    params = {"query": f'DOI:"{doi}"', "resultType": "core", "format": "json"}
    for attempt in range(attempts):
        try:
            response = requests.get(url, params=params, timeout=(10, 120))
            response.raise_for_status()
            results = response.json().get("resultList", {}).get("result", [])
            break
        except (requests.exceptions.RequestException, ValueError) as e:
            if attempt == attempts - 1:
                sys.stderr.write(f"WARNING: Europe PMC request failed for {doi}, will retry on the next run: {e}\n")
                return None
            time.sleep(2 ** attempt)
    for result in results:
        if result.get("doi", "").lower() == doi and result.get("abstractText"):
            return clean_abstract(result["abstractText"])
    return ""

def get_abstract(doi, crossref_data):
    """Abstract from supplementary.json, CrossRef, or Europe PMC, in that order.
    None means the lookup failed and should be retried."""
    supplementary = SUPPLEMENTARY_METADATA.get(doi, {}).get("abstract")
    if supplementary:
        return supplementary
    abstract = clean_abstract(crossref_data.get("abstract"))
    if len(abstract) >= 300:
        return abstract
    # missing, or only a one-sentence teaser (e.g. Science Advances): try Europe PMC
    europepmc_abstract = fetch_europepmc_abstract(doi)
    if europepmc_abstract is None:
        return abstract or None
    return europepmc_abstract if len(europepmc_abstract) > len(abstract) else abstract

def get_crossref_metadata(doi, index, total):

    # Return cached metadata if available
    if doi in CROSSREF_CACHE:
        metadata = CROSSREF_CACHE[doi]
        if "abstract" not in metadata:
            # cache entries without an abstract lookup yet: fill in only the abstract
            print(f"({index + 1} / {total}) Gathering abstract for {doi}")
            abstract = get_abstract(doi, fetch_crossref_work(doi))
            if abstract is not None:
                metadata["abstract"] = abstract
                save_crossref_cache(CROSSREF_CACHE, quiet=True)
        else:
            print(f"({index + 1} / {total}) Using cached metadata for {doi}")
        return metadata

    print(f"({index + 1} / {total}) Gathering metadata for {doi}")

    #Initialize with supplementary.json
    metadata = SUPPLEMENTARY_METADATA.get(doi, {})
    metadata = {
        "title": metadata.get("title"),
        "year": metadata.get("year"),
        "journal": metadata.get("journal"),
        "date": metadata.get("date"),
        "first_author": metadata.get("first author"),
        "doi_link": f"https://doi.org/{doi}",
    }

    #Query CrossRef to fill missing values
    data = fetch_crossref_work(doi)

    if metadata["title"] is None:
        metadata["title"] = data.get("title", [None])[0]

    if metadata["year"] is None:
        year_data = data.get("published-print", data.get("published-online", {})).get("date-parts", [[None]])
        metadata["year"] = year_data[0][0] if isinstance(year_data[0][0], int) else None

    if metadata["journal"] is None:
        container_titles = data.get("container-title", [])
        metadata["journal"] = container_titles[0] if container_titles else None

    if metadata["date"] is None:
        raw_date = data.get("created", {}).get("date-time", None)
        if raw_date:
            try:
                metadata["date"] = datetime.strptime(raw_date, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y-%m-%d")
            except ValueError:
                pass

    if metadata["first_author"] is None:
        first_author_field = data.get("author", [{}])[0]
        first = first_author_field.get("given") or ""
        last = first_author_field.get("family") or ""
        metadata["first_author"] = first + " " + last

    metadata = {k: (v if v else get_default_value(k)) for k, v in metadata.items()}

    # "" when no abstract is available, so that it is not requested again;
    # left out when the lookup failed, so that the next run retries it
    abstract = get_abstract(doi, data)
    if abstract is not None:
        metadata["abstract"] = abstract

    CROSSREF_CACHE[doi] = metadata
    save_crossref_cache(CROSSREF_CACHE, quiet=True)

    return metadata

def get_default_value(field):
    """Returns default values for missing metadata fields."""
    defaults = {
        "title": "No Title Available",
        "year": 0,
        "journal": "No Journal",
        "date": "0000-00-00",
        "first_author": "N/A",
    }
    return defaults.get(field, "N/A")

# Fetch bibliography from Poseidon
def fetch_poseidon_bibliography(archive_name):
    print(f"Fetching DOI data from {archive_name}...")
    url = f"https://server.poseidon-adna.org/bibliography?archive={archive_name}"
    try:
        response = requests.get(url, timeout=(10, 120))
        response.raise_for_status()
        return response.json().get("serverResponse", {}).get("bibEntries", [])
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"Poseidon request failed for {archive_name}: {e}") from e
    except ValueError as e:
        raise RuntimeError(f"Poseidon returned invalid JSON for {archive_name}: {e}") from e

# Load all Poseidon bibliography data into a dictionary
def load_poseidon_doi_map():
    archives = ["community-archive", "minotaur-archive", "aadr-archive"]
    poseidon_doi_map = defaultdict(set)
    for archive in archives:
        entries = fetch_poseidon_bibliography(archive)
        for entry in entries:
            doi = entry.get("bibDoi")
            if doi:
                poseidon_doi_map[doi.lower()].add(archive)
    return poseidon_doi_map

# Preprocess DOIs
def preprocess_doi(doi):
    return doi.replace("https://doi.org/", "").strip().lower()

# Check for duplicate DOIs
def check_for_duplicates(dois):
    seen = set()
    unique_dois_data = []
    duplicates = []

    for entry in dois:
        doi = entry["doi"]
        if doi in seen:
            duplicates.append(doi)  # Store duplicate for logging
        else:
            seen.add(doi)
            unique_dois_data.append(entry)  # Keep only unique DOIs

    if duplicates:
        print("\n WARNING: Duplicate DOIs found and removed:")
        for duplicate in duplicates:
            print(f"- {duplicate}")
        print("\nProceeding with a cleaned DOI list.\n")

    return unique_dois_data  # Return unique dois

LIST_CSV_HEADER = ["doi", "nr_adna_samples"]
DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")

def validate_list_csv(csv_file):
    with open(csv_file, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if header != LIST_CSV_HEADER:
            sys.exit(f"ERROR: unexpected {csv_file} header {header!r}, expected {LIST_CSV_HEADER!r}")

        errors = []
        for line_no, row in enumerate(reader, start=2):
            if len(row) != len(LIST_CSV_HEADER):
                errors.append(f"line {line_no}: expected {len(LIST_CSV_HEADER)} columns, got {len(row)}: {row!r}")
                continue
            doi, nr_samples = row
            if not DOI_RE.match(preprocess_doi(doi)):
                errors.append(f"line {line_no}: doi {doi!r} doesn't look like a valid DOI")
            if not nr_samples.strip().isdigit():
                errors.append(f"line {line_no}: nr_adna_samples {nr_samples!r} is not a non-negative integer")

    if errors:
        sys.exit(f"ERROR: {csv_file} failed validation:\n" + "\n".join(f"  - {e}" for e in errors))

# timestamp when the page was last generated
last_updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

# Generate docs/index.html
def generate_html(papers, last_updated):
    print("Updating docs/index.html...")
    output_file = "docs/index.html"
    csv_file = "docs/paper_directory.csv"
    stylesheet_file = "docs/pico.classless.blue.min.css"

    html_template = """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Paper Directory</title>
        <link rel="stylesheet" href="{{ stylesheet_filename }}">
        <style>
            #paperList details.paper {
                margin: 0;
                padding: 0.5rem 0;
            }
            #paperList details.paper summary {
                line-height: 1.35;
            }
            #paperList .paper-title {
                font-weight: 600;
            }
            #paperList .paper-meta {
                display: block;
                font-size: 0.8em;
                color: var(--pico-muted-color);
                margin-top: 0.2rem;
            }
            #paperList .badge {
                display: inline-block;
                font-size: 0.85em;
                padding: 0 0.4em;
                margin-left: 0.3em;
                border: 1px solid var(--pico-primary);
                border-radius: 0.25rem;
                color: var(--pico-primary);
            }
            #paperList .paper-body {
                font-size: 0.85em;
                padding: 0.5rem 0 0.5rem 1rem;
                border-left: 2px solid var(--pico-muted-border-color);
            }
            #paperList .paper-body p {
                margin-bottom: 0.6rem;
            }
            #paperList .no-abstract {
                color: var(--pico-muted-color);
                font-style: italic;
            }
            .last-updated {
                font-size: 0.75em;
                margin-top: -0.7rem;
            }
        </style>
        <script>
            function filterTable() {
                let input = document.getElementById("searchInput").value.toLowerCase();
                let communityFilter = document.getElementById("communityFilter").value;
                let aadrFilter = document.getElementById("aadrFilter").value;
                let minotaurFilter = document.getElementById("minotaurFilter").value;

                let papers = document.querySelectorAll("#paperList details.paper");

                let nrRows = 0;
                papers.forEach(paper => {
                    let titleText = paper.querySelector(".paper-title").textContent.toLowerCase();
                    let authorText = paper.dataset.author.toLowerCase();
                    let abstractElement = paper.querySelector(".paper-abstract");
                    let abstractText = abstractElement ? abstractElement.textContent.toLowerCase() : "";

                    // Apply search filter (title, author or abstract must match)
                    let matchesSearch = titleText.includes(input) || authorText.includes(input) || abstractText.includes(input);

                    // Apply archive filters using logical AND
                    let matchesFilters =
                        (communityFilter === "all" || communityFilter === paper.dataset.community) &&
                        (aadrFilter === "all" || aadrFilter === paper.dataset.aadr) &&
                        (minotaurFilter === "all" || minotaurFilter === paper.dataset.minotaur);

                    // Show or hide paper based on both search and filter conditions
                    let visible = matchesSearch && matchesFilters;
                    paper.style.display = visible ? "" : "none";
                    nrRows += visible;
                });
                document.getElementById("nrRows").innerText = nrRows;
            }

            function resetFilters() {
                document.getElementById('searchInput').value = "";
                document.getElementById('communityFilter').value = 'all';
                document.getElementById('aadrFilter').value = 'all';
                document.getElementById('minotaurFilter').value = 'all';
                filterTable();
            }

            window.addEventListener('load', function() {
                resetFilters();
            });
        </script>
    </head>
    <body>
      <main>

        <nav>
          <ul><li><strong>Poseidon paper directory</strong></li></ul>
          <ul>
            <li><a href="paper_directory.csv">⬇ Download as .csv</a></li>
            <li><a href="https://github.com/poseidon-framework/paper-directory">Edit this list</a></li>
            <li><a href="https://www.poseidon-adna.org">Poseidon?</a></li>
          </ul>
        </nav>

        <h1>aDNA Paper Directory</h1>
        <p>A list of ancient DNA papers, and their availability in the Poseidon archives.</p>
        <p class="last-updated"> Last updated: <time datetime="{{ last_updated }}">{{ last_updated }}</time></p>

        <!-- charts begin -->
        <hr>
        <script src="https://d3js.org/d3.v7.min.js"></script>
        <style>
        #chart, #barChart {
          width: 100%;
          height: 500px;
          display: block;
          margin-bottom: 25px;
          border: 1px solid #ddd;
        }
        .tooltip {
          position: absolute;
          background: white;
          border: 1px solid #13171f;
          padding: 6px;
          font-size: 12px;
          pointer-events: none;
          color: #13171f;
        }
        </style>
        <select id="chartMode">
          <option value="bubble">Packed circle chart: aDNA papers through time</option>
          <option value="bars">Bar chart: Published ancient genomes per year</option>
        </select>
        <select id="colorMode">
          <option value="none">No archive selected</option>
          <option value="community_archive">&#128992 in Community Archive</option>
          <option value="aadr_archive">&#128992 in AADR Archive</option>
          <option value="minotaur_archive">&#128992 in Minotaur Archive</option>
        </select>
        <svg id="chart"></svg>
        <svg id="barChart" style="display: none;"></svg>
        <div class="tooltip" style="opacity:0"></div>
        <script src="chart.js"></script>
        <!-- charts end -->

        <hr>
        <h6>Searchable list</h6>

        <div>
            <details>
              <summary role="button">Filter by archive</summary>
                <label for="communityFilter">Community Archive:</label>
                <select id="communityFilter" onchange="filterTable()">
                    <option value="all">All</option>
                    <option value="✔">✔</option>
                    <option value="✘">✘</option>
                </select>
                <label for="aadrFilter">AADR Archive:</label>
                <select id="aadrFilter" onchange="filterTable()">
                    <option value="all">All</option>
                    <option value="✔">✔</option>
                    <option value="✘">✘</option>
                </select>
                <label for="minotaurFilter">Minotaur Archive:</label>
                <select id="minotaurFilter" onchange="filterTable()">
                    <option value="all">All</option>
                    <option value="✔">✔</option>
                    <option value="✘">✘</option>
                </select>
                <button onclick="resetFilters()">Reset Filters</button>
            </details>
            <input type="text" id="searchInput" onkeyup="filterTable()" placeholder="Type to search by title, author or abstract...">
        </div>

        <p><span id="nrRows">?</span> papers selected</p>

        <div id="paperList">
            {% for paper in papers %}
            <details class="paper"
                     data-author="{{ paper.first_author|e }}"
                     data-community="{{ '✔' if 'community-archive' in paper.archives else '✘' }}"
                     data-aadr="{{ '✔' if 'aadr-archive' in paper.archives else '✘' }}"
                     data-minotaur="{{ '✔' if 'minotaur-archive' in paper.archives else '✘' }}">
                <summary>
                    <span class="paper-title">{{ paper.title }}</span>
                    <span class="paper-meta">
                        {{ paper.first_author }} · {{ paper.journal }} · {{ paper.year }} · {{ paper.nr_adna_samples }} aDNA samples
                        {%- if 'community-archive' in paper.archives %}<span class="badge">Community</span>{% endif %}
                        {%- if 'aadr-archive' in paper.archives %}<span class="badge">AADR</span>{% endif %}
                        {%- if 'minotaur-archive' in paper.archives %}<span class="badge">Minotaur</span>{% endif %}
                    </span>
                </summary>
                <div class="paper-body">
                    <p>
                        <a href="{{ paper.doi_link }}" target="_blank">{{ paper.doi }}</a> · published {{ paper.date }}<br>
                        <em data-tooltip="Human WGS aDNA samples. May be inaccurate." data-placement="right">aDNA samples</em>: {{ paper.nr_adna_samples }}
                        · Community Archive {{ '✔' if 'community-archive' in paper.archives else '✘' }}
                        · AADR Archive {{ '✔' if 'aadr-archive' in paper.archives else '✘' }}
                        · Minotaur Archive {{ '✔' if 'minotaur-archive' in paper.archives else '✘' }}
                    </p>
                    {% if paper.abstract %}
                    <div class="paper-abstract">
                    {% for paragraph in paper.abstract.split("\\n\\n") %}<p>{{ paragraph|e }}</p>
                    {% endfor %}
                    </div>
                    {% else %}
                    <p class="no-abstract">No abstract available.</p>
                    {% endif %}
                </div>
            </details>
            {% endfor %}
        </div>

        <footer style="border-top: 1px solid; padding: 1em; border-color: #727B8A;">
          <div style="float: right; font-size: 0.7em;">
            Built with <a href="https://picocss.com">pico CSS</a>
          </div>
        </footer>

      </main>
    </body>
    </html>
    """

    template = Template(html_template)
    rendered_html = template.render(
        papers = papers,
        last_updated = last_updated,
        csv_filename = os.path.basename(csv_file),
        stylesheet_filename = os.path.basename(stylesheet_file)
    )
    with open(output_file, "w", encoding="utf-8") as file:
        file.write(rendered_html)
    print("docs/index.html successfully updated!")

    # Save CSV file
    with open(csv_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow([
            "doi", "title", "year", "journal",
            "first_author", "publication_date",
            "community_archive", "aadr_archive", "minotaur_archive",
            "nr_adna_samples"
        ])
        for paper in papers:
            writer.writerow([
                paper["doi"],
                " ".join(str(paper["title"]).split()),
                paper["year"],
                paper["journal"],
                paper["first_author"],
                paper["date"],
                "community-archive" in paper["archives"],
                "aadr-archive" in paper["archives"],
                "minotaur-archive" in paper["archives"],
                paper["nr_adna_samples"]
            ])
    print(f"{csv_file} successfully created!")

# Main Execution
validate_list_csv("list.csv")

dois_data = []
with open("list.csv", newline="", encoding="utf-8") as f:
    reader = csv.DictReader(f)
    for row in reader:
        doi = preprocess_doi(row["doi"])
        nr_samples = row.get("nr_adna_samples", "").strip()
        dois_data.append({"doi": doi, "nr_adna_samples": nr_samples})

print(f"Processing {len(dois_data)} DOIs...")

# Check for duplicates and get a unique list
unique_dois_data = check_for_duplicates(dois_data)

# Get CrossRef metadata
metadata_map = {entry["doi"]: get_crossref_metadata(entry["doi"], index, len(unique_dois_data))
                for index, entry in enumerate(unique_dois_data)}

save_crossref_cache(CROSSREF_CACHE)

# Get Poseidon DOI availability
poseidon_doi_map = load_poseidon_doi_map()

# Create structured paper data
papers = [{
    "doi": entry["doi"],
    "nr_adna_samples": entry["nr_adna_samples"],
    **metadata_map[entry["doi"]],
    "archives": poseidon_doi_map.get(entry["doi"], set())
} for entry in unique_dois_data]

# Sort papers by publication date (YYYY-MM-DD)
papers.sort(key=lambda x: x["date"], reverse=True)

# Generate HTML report
generate_html(papers, last_updated)
