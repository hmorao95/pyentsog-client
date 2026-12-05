# Test fixtures

These files are synthetic. They copy the shape of ENTSOG Transparency Platform
API answers (field names, nesting, `meta` block, date and gas-day layout), but
every operator key, point key, EIC code, operator and point name, website,
booking platform, map position and flow value is made up. Country codes,
balancing-zone keys, indicator names, units and dates follow the API's scheme
so that the client's filters and date handling can be tested.

They replace short extracts of live answers (committed in c653d9c, 3 November
2026). The ENTSOG TP Terms and Conditions of Use allow downloading, storing and
using the data, not redistributing it, so no live answer is kept here.

The MIT License of this repository covers these synthetic files.
