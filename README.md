# LunchApp loader

Loads places that serve food from [Overture Maps](https://overturemaps.org) into LunchApp's database, one fixed map
square at a time, on the 25th of every month. It then looks them up in OpenStreetMap and Oregon's public liquor
licenses to spot places that may have closed.

No keys are stored here: the server only accepts writes signed by GitHub for this repository's main branch.

Data: © Overture Maps Foundation and its sources, © OpenStreetMap contributors (ODbL), data.oregon.gov.
