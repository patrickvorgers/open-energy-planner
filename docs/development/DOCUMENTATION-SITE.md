# Documentation site

The static guide uses MkDocs and the existing Courtyard identity. Markdown under
`docs/users`, `docs/development` and `design` stays canonical. The build includes
only those maintained guides, existing developer-page assets, documentation assets
and selected root contribution/legal files. Application source and local data
are not published. Code references link to their GitHub source instead.

## Local build and preview

Create a separate environment at the repository root:

```console
python -m venv .local/docs-venv
```

Activate `.local/docs-venv/Scripts/Activate.ps1` on Windows PowerShell, or
`. .local/docs-venv/bin/activate` on Linux/macOS. Install the separate pinned
documentation requirements and build:

```console
python -m pip install -r docs/site/requirements.txt
python -m mkdocs build --strict --config-file docs/site/mkdocs.yml
python -m http.server 18766 --bind 127.0.0.1 --directory .local/documentation
```

Open `http://127.0.0.1:18766/open-energy-planner/`. This serves the production
build beneath the actual project prefix, including direct article URLs,
local fonts and the search worker. The root forwards to the guide. Ctrl+C stops
the server. The server binds only to loopback and requires no GitHub hosting.
Changes need a rebuild. The build is generated under `.local` and is not committed.

Search uses MkDocs' bundled local index and worker. It sends no search text to an
external service. Without JavaScript, articles and the complete navigation remain
readable. Search itself needs JavaScript and browser worker support.

## Maintain one source

The repository README is a short product introduction and route selector. It links
to the wiki instead of maintaining another installation manual or API reference.
The wiki separates **Use OEP** from **Develop OEP**:

| Location | Audience and purpose |
|---|---|
| `docs/users/` | User concepts, ordered setup, daily actions, interpretation and recovery |
| `docs/development/README.md` | A contributor's environment, source and verification entry point |
| `docs/development/REFERENCE-INDEX.md` | The complete catalogue of developer contracts and domain references |
| Other `docs/development/` guides | Implementation ownership, API/storage contracts and verification boundaries |
| `design/` | Requirements, design decisions, independent scenarios and explicitly marked proposals |

Write user steps in the actual screen order with visible labels and expected
results. Keep developer interfaces and detailed numerical policies in their
responsible reference. Link between the two where a reader needs deeper detail.
Do not make a user traverse an implementation catalogue to configure a feature.
Adding a technical guide also requires adding its task to the reference index.

`docs/assets/courtyard.css` owns the shared Courtyard site palette, local Outfit and Space Grotesk
font loading, logo presentation, buttons, fields and focus states. Both the wiki
template and provisioning page load it. Reuse the existing app logo and font files
through the site build. Keep reading/navigation layout in `documentation.css` and
the installation-entry layout in `docs/site/provisioning/style.css`. Do not copy
the shared brand definitions into those page styles or load the app's behavior.

Update the user route when a feature changes setup, visible names, defaults,
supported platforms, everyday behavior, limitations or recovery. Update the
responsible detailed guide when its contracts change. Do not copy a detailed
reference into a second maintained page. Add navigation in `docs/site/mkdocs.yml`
when a new subject needs a visible destination. Search also indexes guides not
listed in the short navigation.

Every functional PR must assess documentation-site impact and either update the
affected guides in the same change or explain why no update is needed. Reviewers
must check this decision. Keep temporary screenshots, Taste review notes and test
receipts outside maintained guides. An explanatory product screenshot may remain
when it helps users understand the current interface.

## Maintain useful screenshots

Guide images live under `docs/assets/` and are published from that same source.
Place them beside the instruction they explain, with descriptive alt text and a
caption explaining what to notice. Keep the instruction usable without the image.
Use actual app pages and synthetic examples with meaningful values. A chart needs
visible variation, not empty axes. A configuration example needs coherent filled
values. A saved configuration is not proof of usable live measurements or physical
execution. Never present a generated mockup as the implemented interface.

Include a named solar source and a plausible daytime production profile in
general installation and Planning examples. Show detected solar and its
recorded measurement in the Home Assistant connection check. Include non-zero
solar production in the solved Planning chart. If an example has both
standalone AC and hybrid DC solar, show `Solar production: AC` and
`Solar production: DC` separately in the legend and with non-zero production
in the plotted intervals. Use a no-solar example only when the guide
specifically explains that setup.

The reproducible examples use the existing isolated browser harness:

```console
docker compose --profile test build ui-tests
docker compose run --rm ui-tests -m pytest tests/frontend/browser/test_documentation_examples.py -q
```

For the calculation-history figure, run the existing `tests/frontend/browser/test_planning_performance.py` browser tests. Their synthetic captures are written under `results/ci/planning-performance/`. They illustrate the interface, not benchmark timings.

The guide cases write to `results/ci/documentation-examples/` without modifying tracked
assets. The planning example is calculated by the real solver and independently
validated before archiving. Forecast-quality and cycle examples are explicitly
synthetic response fixtures rendered by the actual page. They illustrate reading
the interface, not measured model performance or physical task execution.

Inspect the captures and choose the relevant desktop figures for the guide.
Keep a mobile counterpart where responsive layout affects the task. Copy the
selected image to its maintained asset name only after checking the labels,
data, framing and absence of credentials or personal information. Existing guide
captions identify the examples as synthetic. Refresh affected images when a UI
change makes the prose or screenshot disagree. Do not copy a CI delivery receipt
or private installation capture into the site.

For a full desktop app screenshot, fit the browser viewport to the content and
the entire fixed sidebar before capturing. Check that the selected menu item,
the destinations below it and the footer are visible. A component-only crop
can omit the menu completely.

Rebuild the site after copying images. Open the actual rendered article and
verify the images load and remain readable. Keep their original aspect ratio.
The publication boundary and browser checks protect inclusion and rendering,
but semantic correctness still requires inspecting the instruction and image.

Run the strict build and documentation link tests after guide changes. Check the
production build on desktop, tablet and phone after navigation or theme changes.
Verify search, keyboard operation and a direct nested URL under the project prefix.
Site-tooling changes retain whatever suites the immutable CI ownership policy
actually selects. Do not weaken the selector to classify new build code as prose.

Run the focused publication-boundary tests with
`python -m unittest discover -s docs/site -p test_site.py -v` in the documentation
environment. MkDocs and Lunr notices accompany the static search assets in
`docs/assets/SITE-LICENSES.txt`. The bundled OEP fonts retain their original
license files and source/hash metadata in the generated `assets/fonts` directory.

### Use representative prices in Planning screenshots

For **Price inputs**, use a full installation-local day or the intended planning
horizon. Use a varied native quarter-hour spot profile for the market shown.
Avoid repeated hourly prices in screenshots that teach quarter-hour planning.
Use a redistributable public market extract or a clearly labelled representative
synthetic profile. Credit real data with the market, dates, source, licence and
any adaptations. Keep the fixture local and reproducible without a network call.
Supplier and market examples can use synthetic installations and schedules.

Apply the supplier terms for the period shown. If the example names a supplier,
use its published base export and bonus formulas with their applicable windows,
eligibility and volume limits. Show the spot rate and ordinary import and export
alongside **Export rate incl. bonus** in an eligible quarter. For ERE, select an
eligible planned charging quarter and show **Import rate incl. ERE** separately.
Use the charge point's example booking rate and distinguish it from the supplier
tariff. Where the guide explains both features, show both on the same eligible
quarter. Check the tooltip, the plotted series and their legend on desktop and
mobile. Explain any period shown as a forecast stand-in.

The Zonneplan and ERE example in [Read your plan](../users/read-your-plan.md#read-the-energy-balance)
uses `test_price_inputs_show_bonus_and_ere_together` in
`tests/frontend/browser/test_ere_planning.py`. It writes desktop and mobile
captures under `results/ci/connection-check/`. Open the final built guide to
check the screenshot alongside its source attribution.

Use the same solved example for `planning-example.png` and
`planning-mobile.png`. The fixture writes `optimizer-1280.png` and
`optimizer-390.png` with the tooltip closed so the costs, energy chart, Price
inputs and both conditional rates remain visible. Use one home battery
in these introductory figures so the state-of-charge lines remain easy to
follow. Use the same desktop image in the repository README and on the
documentation homepage. Use a 90.0%
departure target for the example EV and leave enough charging time for the
solver to reach it. Keep the tooltip capture in the Planning guide.

For the README contract card, use `contract-zonneplan-1280.png` from
`test_documentation_zonneplan_contract_shows_daylight_bonus`. It reads and
saves the dated Zonneplan example from the worked contract guide. The chart
example uses the terms in effect for its November 2026 intervals.

## Static flowcharts

The canonical guides keep fenced Mermaid source so GitHub can render it. The wiki
build replaces each block with a local SVG and an expandable text source. Images
are bound to the normalized source with a SHA-256-derived filename. A missing or
changed diagram fails the build instead of publishing a stale figure. No external
rendering service, CDN script or browser JavaScript is required to read diagrams.

To refresh them, install the pinned authoring tool outside tracked sources:

```console
npm install --prefix .local/diagram-tools --no-audit --no-fund @mermaid-js/mermaid-cli@12.2.0
python docs/site/render_diagrams.py --cli .local/diagram-tools/node_modules/@mermaid-js/mermaid-cli/src/cli.js
```

The renderer refreshes every figure from the published Markdown inventory with
the supplied configuration. It batches ordinary Mermaid blocks into one Chromium
session and uses the CLI's direct input for blocks that need it. Existing SVGs
are replaced only after the renderer has produced the complete batch.

Mermaid CLI requires Node.js 22.13 or newer and a compatible Chromium. If using
an existing browser, pass a Puppeteer JSON file through `--puppeteer-config`.
Keep machine-specific paths in that local file. Inspect every refreshed SVG for
readable labels and correct relationships. Commit the images under
`docs/assets/diagrams/` alongside their source changes. Remove unused images when
a diagram changes. CI builds from committed images and does not need Node.js or
Chromium to generate them. Run the publication tests, strict build and diagram
browser checks after changes. Generated diagrams contain no Mermaid runtime.

### When a sequence diagram helps

When writing or updating a workflow guide, consider a sequence diagram if the
order of interactions explains an important outcome. For example, show which
component commits data before acknowledging a save, which check authorizes a
physical action, or how a client recovers after a lost response. Show the main
path and the failure or retry branches that change the outcome. Keep detailed
conditions in the surrounding text.

Use the guide that owns the workflow and link to it from related guides. A
flowchart is usually sufficient for a module map or a high-level data flow.
Use fenced Mermaid source and commit the matching SVG as described above.

## GitHub Pages publishing

The public guide is hosted at `https://patrickvorgers.github.io/open-energy-planner/`.
Its root forwards to `docs/`. The provisioning entry is at `provisioning/`, built
from the static sources in `docs/site/provisioning/`.

The `pages.yaml` workflow is the only Pages publisher. It builds
the wiki and developer entry into one `_site` artifact. Relevant pull requests
run the strict build, publication-boundary tests and focused desktop/tablet/mobile
browser checks without deploying. Main updates and manual main dispatch publish
only when `DEVELOPER_PAGES_ENABLED=true`. The `github-pages` environment allows
only `main`, and the deploy job has the only Pages write and identity permissions.
Runs share workflow-level concurrency per Git ref. A newer run cancels the older build and publication together. Never add a second publisher that replaces this artifact with a partial site.

Only the generated `_site` directory is uploaded. Source, local databases,
credentials and build hooks remain outside the site. Before pushing, review new
guides and screenshots for a public audience. Publishing documentation is not
proof of an app release or a successfully provisioned Home Assistant installation.
After deployment, verify the root, a direct article, search, local fonts, mobile
navigation and `/provisioning/` on the public URL.
