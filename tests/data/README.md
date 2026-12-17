# Example models

All models here are public test feeders or synthetic networks. None describes a real utility's system.

| Folder | Models | Origin |
|---|---|---|
| `cyme_models/4_node`, `13_node`, `ieee_123_node` | IEEE test feeders as CYME ASCII exports | [DiTTo](https://github.com/NLR-Distribution-Suite/ditto) |
| `cyme_models/SFO_P*` | Synthetic San Francisco Bay Area networks, 70 to 12,000 buses | [NREL SMART-DS](https://data.openei.org/submissions/2981) |
| `opendss_circuit_models/ieee13`, `ieee34`, `ieee37`, `ieee123` | IEEE test feeders | IEEE PES test feeders, as distributed with OpenDSS and DiTTo |
| `opendss_circuit_models/ckt7`, `ckt24` | EPRI test circuits | EPRI, as distributed with OpenDSS and DiTTo |
| `opendss_circuit_models/P4U`, `SFO` | Synthetic networks | NREL SMART-DS, via DiTTo |
| `cim_iec_61968_13` | IEEE 13-bus feeder as CIM XML | DiTTo |
| `converted_fixtures` | IEEE 123-bus feeder already converted from CYME | This project |

The SMART-DS networks are licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Cite them as:

> Palmintier, B., Mateo Domingo, C., Postigo Marcos, F., Gomez San Roman, T., de Cuadra, F., Gensollen, N., Elgindy, T., & Duenas, P. (2020). SMART-DS Synthetic Electrical Network Data OpenDSS Models for SFO, GSO, and AUS. Open Energy Data Initiative (OEDI), National Renewable Energy Laboratory. https://data.openei.org/submissions/2981

The `cyme_models/SFO_P*` files are CYME-format versions of those networks, generated in June 2021 and included unmodified.

These models remain under the terms of their original publishers, not this repository's license.

Changes made here: `ieee34`, `ieee37` and `ieee123` gained a small `Master.dss` that loads the original file. One extra `Line.test` was removed from `ieee123`, and the line-code file name in `ieee34` was corrected for case-sensitive systems.
