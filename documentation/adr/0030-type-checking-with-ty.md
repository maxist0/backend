---
status: accepted
date: 2026-12-11
decision-makers: project owner
---

# Type checking with ty as the only gate

Supersedes [ADR 0011](0011-type-checking-mypy-and-pyright-strict.md). Revises open decision D6.

## Context and Problem Statement

ADR 0011 made mypy strict and pyright strict the type gates. pyright was there because the owner's editor ran Pylance, which is pyright, and the command line had to report what the editor reported. `ty` stayed informational because it was a pre-release tool (0.0.x). ADR 0011 said it could be promoted once it was stable.

ty 1.0, its first stable release, came out on 2026-12-01; 1.4.0 is current (2026-12-10). On this codebase, measured on 2026-12-11 on the owner's machine: `ty check` 0.7 s, `pyright` 9.6 s, `mypy` 1.4 s with a warm cache. ty 1.4.0 reported nothing in `src` and 18 findings at five places in `tests`, each a construct mypy and pyright already had a suppression for.

Can ty replace both gates, and how do the editor and the command line stay in agreement?

## Decision Drivers

* The command line and the editor must agree.
* A gate must be stable and pinned.
* A suppression must name its rule and give its reason.
* The gates run on every change, so their speed matters.

## Considered Options

* ty as the only gate; the editor uses the ty extension.
* ty replaces mypy; pyright stays for Pylance.
* Keep ADR 0011.

## Decision Outcome

Chosen option: "ty as the only gate; the editor uses the ty extension", because one checker in the editor and on the command line keeps them in agreement, and it removes the slowest gate.

* `uv run ty check` is the type gate. ty is pinned exactly (`ty==1.4.0`, like ruff), so a new release is an explicit change.
* Configuration in `[tool.ty]` in `pyproject.toml`:
  * scope `src`, `tests`, `run.py`, `alembic/env.py` (as pyright had it);
  * `terminal.error-on-warning = true`: warnings fail the gate too, among them `deprecated` (PEP 702), `redundant-cast` and unused suppressions;
  * the opt-in rules `possibly-unresolved-reference`, `possibly-missing-attribute`, `possibly-missing-import`, `missing-type-argument` and `blanket-ignore-comment` are errors;
  * `analysis.respect-type-ignore-comments = false`: only `# ty: ignore[rule]` suppresses a finding.
* A suppression is `# ty: ignore[rule]  # reason`. The mypy and pyright suppressions were removed: ty did not need them.
* mypy and pyright are removed from the `lint` group, and `[tool.mypy]` and `[tool.pyright]` from `pyproject.toml`.
* The editor uses the ty extension (`astral-sh.ty`), which reads the same `[tool.ty]` section.

### Consequences

* Good, because the editor and `uv run ty check` run the same checker with the same configuration.
* Good, because the gate takes under a second instead of about eleven.
* Good, because one suppression syntax replaces two.
* Bad, because ty has no strict mode like pyright's. pyright strict's reports on unknown types (`reportUnknownMemberType` and the like) have no counterpart; ruff's `ANN` rules still require every parameter and return value to be annotated.
* Bad, because one checker catches less than two did. A finding mypy or pyright would have reported can now pass.
* Neutral, because ty is young: new releases add checks, and an upgrade may need fixes. The exact pin makes that a deliberate step.

## Pros and Cons of the Options

### ty replaces mypy; pyright stays for Pylance

* Good, because Pylance keeps working unchanged.
* Bad, because pyright is the slowest gate, so most of the time saved is lost.
* Bad, because there are still two checkers and two suppression syntaxes.

### Keep ADR 0011

* Good, because two mature checkers catch the most.
* Bad, because the gates take about eleven seconds and every change satisfies two checkers.

## More Information

* ty 1.0 release notes: <https://newreleases.io/project/pypi/ty/release/1.0.0>
* ty configuration reference: <https://docs.astral.sh/ty/reference/configuration/>
* Suppression comments: <https://docs.astral.sh/ty/suppression/>
