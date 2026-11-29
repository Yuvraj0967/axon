# AXON engineering discipline

AXON follows the Ponytail idea for development: read the existing flow first,
reuse what is already present, prefer the platform and standard library, and
only then add the smallest implementation that solves the actual problem.

For every non-trivial change:

1. Trace all callers and the persistence/transport boundary before editing.
2. Keep safety boundaries intact: validate input, preserve durable evidence,
   require owner or technician confirmation, and never add machine control.
3. Leave one focused test for new logic.
4. Record deliberate omissions and the condition that would justify expanding
   them.

Ponytail is a coding-agent ruleset, not an AXON runtime dependency. The
official project is available at https://github.com/DietrichGebert/ponytail.
