"""A client for United Energy's myEnergy portal.

Used only as a fallback source: when Origin has no data for a day, the same
meter's interval data is read from the distributor (United Energy) instead.

The portal has no public API. The sign-in, Aura, NEM12 and TLS code in this
package is adapted from ha-citipower-myenergy
(https://github.com/markesss/ha-citipower-myenergy, MIT License,
Copyright (c) 2026 ha-citipower-myenergy contributors, Copyright (c) 2026
Gordon Heydon), which in turn adapted its Aura helpers from gheydon/ha-yvw
(MIT). CitiPower, Powercor and United Energy share the same portal software;
only the host name and username suffix differ.
"""
