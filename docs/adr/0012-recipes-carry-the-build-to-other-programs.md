# Recipes carry a job's build to other programs

What the pipeline knows about a state (its endpoints, field maps and cleanup rules) can leave it as a **Recipe**: one
JSON file of the reads and the SQL that build one Package's Records, with no agency data in it. The ArcGIS Pro add-in
runs a Recipe on the user's machine, straight from the Source agencies' endpoints, so a jurisdiction we have worked
out can have its NENA geodatabase before any Package is published (Ryan, 2026-12-22). A Source whose licence is
unknown is covered too: nothing of it is redistributed, and the Recipe carries its licence status for the user to see.

A Recipe is recorded, not written: `recipe.py` runs the build's own functions against a stand-in for the connection
that notes each step. That keeps one pipeline. The two alternatives were bundling Python with the add-in, which means
shipping and updating an interpreter inside ArcGIS Pro, and porting the conform and cleanup rules to C#, which would
be a second pipeline that drifts from this one. The cost is that every build step up to the NENA layers has to be SQL
with no decision taken in Python from the data, and has to run on the add-in's DuckDB (1.5) as well as ours (2.0).
CI holds each job's Recipe, run on DuckDB 1.5, to the Package the same CI run built.

A Recipe leaves out Overture: no Gap-fill candidates and no GERS IDs, which NENA's geodatabase has no place for
either. NGUIDs keep the placeholder domain (ADR 0003). A Recipe is SQL that gets executed, so a program should run
only Recipes that ship with it.
