# LunchApp loader

Loads places that serve food from [Overture Maps](https://overturemaps.org) into LunchApp's database, one fixed map
square at a time, on the 25th of every month, and works out how likely each one is still open.

1. **The list** is Overture's. Doubles are merged, and places far from their own address are moved to it (`tidy.py`).
   Grocery stores come along under one category, `grocery_store`; what Overture has under something wider only counts
   when OpenStreetMap has it as a supermarket. Shops whose name says they make food ("Corner Store and Deli") count as
   places to eat. Gas stations and convenience stores come along as `gas_station` and `convenience_store`; the app only shows
   them to people who turn them on. Places that sit miles from their own address are put back first.
   What somebody reports as missing is looked up in the same sources (`lookup.py`) and taken along from then on.
2. **The evidence** (`evidence.py`), free and worldwide: which companies stand behind a place and how lately, whether it was
   in the release before, OpenStreetMap and when somebody last looked, Foursquare's closing
   dates and flags, and another restaurant at the same address.
3. **The score** (`score.py`, `weights.json`) adds it up to one number. A source that lacks a place counts by how
   complete it is around there. Where a government publishes who serves food (`lists.py`), that list has its say too, and
   the last word on places it names exactly, unless something else says they closed or the list is known to be slow.
4. **The verdict** is made on the server, after adding what people reported: shown, faded, hidden, or removed.

`calibrate.py` fits the weights to official lists of 20 cities in 7 countries, always tests them on countries they weren't
fitted on, and measures every month how good the list is (`.github/workflows/calibrate.yml`). New weights are never
taken over by themselves.

Tests: `python -m unittest`

No keys are stored here: the server only accepts writes signed by GitHub for this repository's main branch.

## Data

© Overture Maps Foundation and its sources; Foursquare Open Source Places (Apache 2.0); © OpenStreetMap contributors
(ODbL; only compared with, never copied in), through OpenStreetMap US's Layercake; AllThePlaces (CC0).

Official lists, only compared with: Food Standards Agency (Open Government Licence v3.0); INSEE Sirene and Alim'confiance
(Licence Ouverte 2.0); Ayuntamiento de Madrid (CC BY 4.0); Ville de Montréal (CC BY 4.0); contains information licensed under
the Open Government Licence – Toronto and the Open Government Licence – Vancouver; City of Calgary; City of Edmonton; Food and
Environmental Hygiene Department, Hong Kong (via CSDI); State of Victoria (CC BY 4.0); New York City; New York State; Los Angeles
County; City of Chicago; DataSF; City of Austin; City of Boston; Colorado; Delaware; Clark County Public Health; data.oregon.gov.

The Releases page also holds the download of LunchApp for Mac, which lunchapp.net links to.
