# LunchApp loader

Loads places that serve food from [Overture Maps](https://overturemaps.org) into LunchApp's database, one fixed map
square at a time, on the 25th of every month. It then looks them up in OpenStreetMap and Oregon's public liquor
licenses, Clark County WA's list of food businesses and the chains' own lists to spot places that may have closed. Doubles are
merged and places far from their own address are moved to it.

Tests: `python -m unittest`

No keys are stored here: the server only accepts writes signed by GitHub for this repository's main branch.

Data: © Overture Maps Foundation and its sources, © OpenStreetMap contributors (ODbL), data.oregon.gov, Clark County Public Health,
AllThePlaces (CC0).
