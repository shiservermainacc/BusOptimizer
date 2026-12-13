# ETA observation — 2026-12-13

At approximately 19:14 on Sunday, a `live` query reported ETA coverage for only
12 of 16 boarding-point/route combinations. In particular, the planner did not
match a usable ETA for route **基隆路幹線** at **消防局(松仁)**, while Google Maps
showed a vehicle for that route at the stop.

This is an unresolved data-matching discrepancy. Check the TDX records for the
route UID, stop UID, direction, `StopStatus`, `DataTime`, and estimate time, and
compare those fields with the records accepted by the planner. Do not treat the
missing planner ETA as evidence that no bus was operating.

## Follow-up

The local route pattern shows that the return direction starts at 消防局(松仁),
while the opposite direction ends at 捷運市政府站. The old upstream search only
walked backward within the selected direction, so it stopped immediately at
this terminal boundary and never checked the preceding direction's ETA. The
search now walks the paired directions as one vehicle cycle and checks the ETA
using each stop's own direction. A targeted live query subsequently projected
a usable transfer bus from 世貿中心 after checking the first three upstream
stops in that cycle. The exact ETA row/status at 捷運市政府站 still needs
inspection to distinguish absent TDX data from a rejected or stale row.
