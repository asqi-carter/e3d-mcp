# P&ID fixtures

Offline fixtures for the P&ID graph builder tests (`service/pid_graph.py`).

The input is the JSON knowledge graph written by Scott Duncan's open-source P&ID to Knowledge Graph skill (pid-to-kg),
https://github.com/ScottDuncanAI/PID-to-Knowledge-Graph (MIT).

- `synthetic_unit.graph.json`: a knowledge graph produced by the MIT-licensed pid-to-kg builder, run on an invented
  extraction of a two-sheet process unit. Nothing in it comes from a real plant or drawing. The file is unedited builder
  output.
- `synthetic_unit.plc_tags.csv`: an invented controller tag list (`name`, `data_type`, `description`).
- `synthetic_unit.tagmap.csv`: two explicit tag-map rows (one override, one with an engineering range).

Edge cases covered on purpose: untagged valve and strainer (sheet-scoped ids such as `P01.V1`), a mounted agitator
(`PART_OF` its tank), an instrument with no bbox, a line number containing a double quote (`3"-PF-102`), an off-page
connector pair across the two sheets, source and sink boundaries, a manual valve with no signal, controllers living in
the PLC (logic only), and in the tag list an exact match, suffix matches, a tag-map override, an ambiguous pair, a
missing tag, a type mismatch and unused PLC tags.
