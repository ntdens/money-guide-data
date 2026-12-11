# Money Guide data

Guide updates for the Money Guide RuneScape plugin. The plugin ships with the RuneScape Wiki's money making guides built in. When it starts, if the player has allowed HTTP access, it reads `updates/<its version>.jsonl` from this repository. That file holds whatever the wiki has changed since that version shipped, so players get guide changes between plugin releases.

The files are plain data (JSON lines). The plugin only reads them; nothing here is run in the game.

## What's here

| Path | What it is |
|---|---|
| `bases/<version>.json` | The guides each released version shipped with, as JSON. |
| `updates/<version>.jsonl` | What a fresh build changes for that version: new and changed guides, removed guides, invention components, buy limits, equipment slots. This is what the plugin fetches. |
| `tools/build_data.py` | Builds the guides from the wiki. It's a copy of Money Guide's generator. |
| `tools/build_updates.py` | Compares a fresh build with each base and writes `updates/`. |
| `.github/workflows/update-guides.yml` | Runs both every Tuesday, and on demand from the Actions tab, then commits `updates/` if anything changed. |

## Releasing a new plugin version

1. Build the version's data with the generator, writing the JSON in the same run:
   `python tools/build_data.py --json-out bases/<version>.json`
   Ship the `guides_data.lua` from that run in the plugin.
2. Add `bases/<version>.json` here.
3. Run the workflow once, or wait for Tuesday, to create `updates/<version>.jsonl`.

A version's base can be deleted once nobody runs that version.

If the generator changes, copy the new `build_data.py` and `build_updates.py` into `tools/`. If the update format changes (`FORMAT` in `build_updates.py` and in the plugin's `src/updates.lua`), older plugin versions ignore the new files and keep their built-in guides.

## Safety

- A build with under 80% of a base's guides counts as a failed download, so no update is published.
- If the wiki can't be reached, the build fails and nothing is published.
- A plugin version only applies an update whose `base` is its own version and whose `format` it knows.

## Credits

The guide data comes from the [RuneScape Wiki's money making guides](https://runescape.wiki/w/Money_making_guide), under [CC BY-NC-SA 3.0](https://creativecommons.org/licenses/by-nc-sa/3.0/).
