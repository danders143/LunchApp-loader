# LunchApp loader

Loads places that serve food from [Overture Maps](https://overturemaps.org) into LunchApp's database, one fixed map
square at a time, on the 25th of every month. It then looks them up in OpenStreetMap and Oregon's public liquor
licenses, the food-business lists of Clark County WA, New York and Chicago, and the chains' own lists (most countries) to
spot places that have closed. Doubles are merged and places far from their own address are moved to it. In a very
crowded square only the 10,000 surest places are kept.

Tests: `python -m unittest`

No keys are stored here: the server only accepts writes signed by GitHub for this repository's main branch.

Data: © Overture Maps Foundation and its sources, © OpenStreetMap contributors (ODbL), data.oregon.gov, Clark County Public Health,
NYC Department of Health and Mental Hygiene, City of Chicago, AllThePlaces (CC0), Foursquare Open Source Places (Apache 2.0).

The Releases page also holds the download of LunchApp for Mac, which lunchapp.net links to.
