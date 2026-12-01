# 0001. Record architecture decisions as ADRs

- **Status:** Accepted
- **Date:** 2026-11-27
- **Deciders:** Harshit, Claude

## Context

We are building this system mostly to learn. A decision that isn't written down with its
alternatives is half-learned: six weeks later we will remember *what* we chose but not *why*,
or what we gave up.

## Options considered

### Option A: Lightweight ADRs in the repo (Nygard style)
- **Pros:** live next to the code, reviewed in the same commits, cheap to write
- **Cons:** need discipline to keep them up to date

### Option B: One long design doc
- **Pros:** reads as a single narrative
- **Cons:** decisions get rewritten in place, so the history of *why we changed our mind* is lost

### Option C: Nothing; rely on commit messages
- **Pros:** zero overhead
- **Cons:** commit messages describe changes, not the alternatives that were rejected

## Decision

Option A. Every significant decision gets a numbered file in `docs/adr/`, written from
`0000-template.md`. ADRs are immutable once accepted. To change our mind, we write a new ADR
that supersedes the old one, so the reasoning trail survives.

## Consequences

- **Good:** the repo doubles as a study guide; the trade-off reasoning is reviewable.
- **Bad:** some overhead per decision. We accept it, because the reasoning is the point of this project.
