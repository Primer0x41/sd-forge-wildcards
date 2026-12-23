![SD Forge Wildcards](resources/banner.svg)

# SD Forge Wildcards

**SD Forge Wildcards** is an extension for **SD WebUI Forge (Neo)** that adds a visual **Wildcards** Extra Networks browser and a deterministic dynamic prompt expansion engine. Browse your wildcards as thumbnail cards, combine weighted variants, ranges, folder globs, and bound variables, and manage card previews directly in the WebUI.

---

## Key Features

- **Visual Card Browser:** Adds a **Wildcards** tab under Extra Networks with folder and tree views, entry summaries on cards, click-to-insert tags, and built-in metadata and thumbnail editing.
- **Dynamic Prompt Engine:** Expands `__wildcard__` tags, `{a|b}` variants, weighted options, multi-pick and range sampling, folder globs (`__folder/*__`), and reusable `${var=...}` variables across positive, negative, and Hires Fix prompts.
- **Consistent & Reproducible:** Ties prompt rolls to your seed, keeps Hires Fix prompts in sync, and saves the original wildcard template in image metadata.
- **Flexible Wildcard Library:** Loads `.txt` and `.yaml` / `.yml` files, picks up edits automatically without restarting, and supports extra wildcard directories in **Settings → SD Forge Wildcards**.
- **Preview Manager & Syntax Tester:** Batch-generate and optimize 512px card thumbnails, collect or delete previews, and test wildcard templates before running a generation.

---

## Installation

### Option 1: Install via WebUI
1. Open **SD WebUI Forge (Neo)**.
2. Go to **Extensions** → **Install from URL**.
3. Paste the repository URL:
   ```text
   https://github.com/Primer0x41/sd-forge-wildcards.git
   ```
4. Click **Install**, then restart the WebUI.

### Option 2: Manual Clone
```bash
cd extensions
git clone https://github.com/Primer0x41/sd-forge-wildcards.git
```

---

## Usage & Prompt Syntax

### 1. Browse & Insert Cards
Open the **Wildcards** tab in Extra Networks (`txt2img` or `img2img`) and click any card to insert its `__wildcard__` tag into your prompt. Click the edit icon on any card or tree item to inspect source details/samples, edit notes, or replace the card thumbnail from the current gallery image.

### 2. Dynamic Syntax Reference
| Syntax | Behavior | Example |
| :--- | :--- | :--- |
| `{a\|b\|c}` | Pick one option at random (escape literals with `\|`, `\{`, `\}`, `\\`) | `{red\|blue\|green}` |
| `{5::a\|1::b}` | Weighted random choice (`a` is 5× more likely than `b`; `0::` disables an option) | `{5::cat\|1::dog}` |
| `{N$$sep$$a\|b\|c}` | Pick `N` (or `min-max`) unique options from a variant (`+N` allows repeats) | `{1-2$$ / $$red\|blue\|gold}` |
| `__name__` | Pick one random entry from a wildcard file or YAML key | `__lighting/cinematic__` |
| `__N$$name__` | Pick `N` unique items separated by `, ` | `__3$$colors__` |
| `__min-max$$name__` | Pick a random count between `min` and `max` unique items | `__1-3$$accessories__` |
| `__+N$$name__` | Pick `N` items with replacement (repeats allowed) | `__+3$$colors__` |
| `__N$$sep$$name__` | Pick `N` items using a custom separator (underscores supported) | `__2$$ / $$colors__` |
| `__folder/*__` | Sample across all concrete wildcards matching a glob pattern | `__roles/*__` |
| `${var=expr}` | Evaluate `expr`, store in `var`, and emit the result | `${c=__colors__} coat, ${c} hat` |
| `${!var=expr}` | Evaluate and store `var` silently, then reuse with `${var}` | `${!c=__colors__}${c} eyes, ${c} scarf` |

- Wildcard entries inside `.txt` and `.yaml` files also support `weight::entry` syntax (for example, `5::golden hour`).
- Nested wildcards, variants, and variables expand recursively up to `max_depth=20`.
- Variables set in the positive prompt remain available in the negative and custom Hires Fix prompts for the same image.

---

## Adding Your Own Wildcards

Place `.txt`, `.yaml`, or `.yml` files inside:
```text
extensions/sd-forge-wildcards/wildcards/
```
You can also add external shared folders under **Settings → SD Forge Wildcards → Additional wildcard directories** (one path per line or semicolon-separated), then click **Refresh**.

### Text Files (`.txt`)
One entry per line (blank lines and `#` comments are ignored; optional `weight::` prefix supported):
```text
# wildcards/lighting/cinematic.txt
3::dramatic volumetric lighting
soft rim light, moody glow
neon reflections on wet pavement
```
Reference it with `__lighting/cinematic__`, or `__cinematic__` if the leaf name is unique across your wildcards.

### YAML Files (`.yaml` / `.yml`)
Group multiple categories in a single file (root lists and scalar leaves are also supported):
```yaml
roles:
  fantasy:
    - 3::brave knight in plate armor
    - mysterious elven mage
  scifi:
    - cybernetic bounty hunter
```
- Use `__roles/fantasy__` or `__roles/scifi__` for a specific group.
- Use `__roles__` or `__roles/*__` to pick across all entries under `roles`.

---

## Preview Manager (`txt2img` → Scripts)

To generate or manage card thumbnails, open **Scripts** in `txt2img` and select **SD Forge Wildcards Preview Manager**:

- **Selection:** Pick individual wildcards from **Wildcards**, or enable **Use Wildcard Branch Selector** to target an entire folder branch.
- **Insertion Method:**
  - `AFTER` — Appends `, __wildcard__` to your prompt.
  - `BEFORE` — Prepends `__wildcard__, ` to your prompt.
  - `SEARCH & REPLACE` — Replaces every occurrence of **Search & Replace Text** with each `__wildcard__` (aborts safely if the placeholder is missing).
- **Generation Toggles:**
  - **Override Existing Previews** — Regenerate thumbnails and clean up older competing preview formats (such as `.png` shadowing `.jpeg`).
  - **Skip Saving Full-Res Outputs** — Prevents preview batches from cluttering your normal `outputs/txt2img-images/` folder.
  - **Keep Fixed Seed** — Reuses your fixed seed across all generated previews for apples-to-apples comparisons (still increments sequentially when Seed is `-1`).
- **Actions Accordion:**
  - `🔄 Refresh List` — Reloads wildcard files, settings directories, and Extra Networks while preserving valid selections.
  - `📊 Count Selected` — Shows how many selected wildcards have or are missing previews.
  - `📥 Collect Previews` — Copies matching thumbnails into `extensions/sd-forge-wildcards/COLLECTED_PREVIEWS/`.
  - `⚡ Optimize Previews` — Downscales previews larger than 512px (`.jpeg`, `.jpg`, `.png`, `.webp`) while preserving PNG/EXIF/ICC metadata and WebP transparency.
  - `🗑️ Delete Previews` — Removes thumbnails for the selected wildcards (requires checking **Confirm Delete** first).
- **Syntax Tester Accordion:** Expand any template with a fixed or random seed before launching a batch.

---

## Custom Card Images

- Cards without a thumbnail display the default placeholder (`resources/no-preview.jpg`).
- To use a custom image, place it under `extensions/sd-forge-wildcards/cards/` matching the wildcard's relative path and name (for example, `cards/lighting/cinematic.png`), or use Forge's **Edit metadata → Replace preview** dialog directly on any card.
- Supported formats (priority order): `.png`, `.webp`, `.jpeg`, `.jpg`, `.gif`.

---

## Credits

- **[navimixu/wildcard-gallery](https://github.com/navimixu/wildcard-gallery)** — Original visual gallery concept.
- **[adieyal/sd-dynamic-prompts](https://github.com/adieyal/sd-dynamic-prompts)** — Inspiration for dynamic prompt syntax.
