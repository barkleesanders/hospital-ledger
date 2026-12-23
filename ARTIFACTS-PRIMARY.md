Branches, reviews, and merges happen in Cloudflare Artifacts. GitHub receives merged main as a mirror.
Round-trip verified 2026-12-18 (migration finish sweep): branch -> review -> merge -> mirror read-back passed.
Mirror re-sync 2026-12-23 (holiday-w2-artifacts-deps): GitHub GH007 checks the pushed tip commit's author; this record commit uses a non-private author so the mirror accepts merged main.
