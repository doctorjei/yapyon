# Findings that are correct as written, not debt.
#
# The claims registry reads a bare span of 7-12 lowercase hex characters as a
# commit citation. SPEC §3.1 shows `badf00d0` as a padded bytes value, and that
# is what it is; kinemata confirmed the rule stays and offered this mechanism
# for the one data line (2026-10-21 letter; kinemata 1.0.0).
attestations:
  - registry: "claims"
    entry: "claim:commit"
    antipattern: "badf00d0"
    path: "docs/SPEC.md"
    text: "`badf00d0`, the bytes `ba df 00 d0`; `bin'0101'` is `0x50`; `dna'GAC'` is"
    correct: "It is the padded byte output of hex'badf00d' (the final hex symbol completed with zero bits), shown as stream data. It would be wrong if the text did not describe padding at the end of a byte stream."
