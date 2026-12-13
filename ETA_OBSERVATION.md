# ETA observation — 2026-12-13

At approximately 19:14 on Sunday, a `live` query reported ETA coverage for only
12 of 16 boarding-point/route combinations. In particular, the planner did not
match a usable ETA for route **基隆路幹線** at **消防局(松仁)**, while Google Maps
showed a vehicle for that route at the stop.

This is an unresolved data-matching discrepancy. Check the TDX records for the
route UID, stop UID, direction, `StopStatus`, `DataTime`, and estimate time, and
compare those fields with the records accepted by the planner. Do not treat the
missing planner ETA as evidence that no bus was operating.
