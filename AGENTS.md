# Rattle library conventions

- Keep all executable code in this port, including tests, examples and tooling, in Rattle (`.rt`). Keep the plain whitespace-separated crate manifests as build inputs. Keep host automation and generated artifacts outside the repository.
- Use snake_case for functions, fields, modules and crate names. Use PascalCase for types and variants and SCREAMING_SNAKE_CASE for constants. Map a hyphenated repository name to an underscored crate name.
- For Rokio ports, follow Tokio's public module paths, type names and function names. Prefer the same async call shape. Use the upstream names in examples and exercise them in compiled tests. Document Rattle-specific signatures or behavior and preserve existing callers. Reserve new names for distinct operations.
- Keep the public entry point in `src/lib.rt`. Expose the smallest interface that serves the examples. Document ownership, cancellation, capacity and input limits. Use explicit borrowed buffers and lengths where the bootstrap core lacks slices.
- Return `Result` for fallible operations. Preserve machine-readable causes, including byte offsets for invalid input and signed Linux error codes at the OS boundary. Never parse formatted messages to recover a cause.
- Keep Rokio, Ravel, Rift, Rastro and Rally independent. Confine integrations to separate adapters, examples or tests. Protocol codecs and routing must remain testable without a live transport. Keep tracing, custom error reporting and HTTP JSON integration optional.
- Use Rattle pinning and explicit `Drop` bounds where cancellation can release resources. Keep unsafe calls small and explain pointer validity. State precise contracts for pure decisions and bounds. Check AnTT proofs without holes and identify their scope. An unproved build does not verify source contracts. Do not weaken a contract to pass a check.
- Exercise success, boundary and failure cases on the compiled Rattle program. Use temporary loopback services and synthetic fixtures. Report the compiler path, checks run, and gaps. Exclude credentials, machine-specific paths, build output and generated compiler files from commits.

## Building with Rattle

Use the [self-hosted Rattle compiler at 3237c1496](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle#building-from-source) first. Reuse an existing `rattle` on `PATH` or bootstrap it once outside this repo and add its `rattle/build` directory to `PATH`. Follow the README for sibling checkouts, test fixtures and expected results.

From the repo root in Bash, select the test or example manifest and pass its crates in dependency order.

```bash
manifest=crates
mapfile -t inputs < <(sed 's/ /=/; s/ /,/g' "$manifest")
rattle build --unproved --crate-name app --output ./test-app \
    --library-crates core,os "${inputs[@]}" && ./test-app
```

For repeated edits, add `--watch` after `build` and run `./test-app` separately after each successful rebuild. For scripted rebuilds, use `--incremental` and send a newline after each edit.

If a legacy bootstrap core fails on `ref_slice`, check the manifest's `core` path, including any sibling checkout. The self-hosted compiler expects a `NonNull<T>` data field. If the pinned sources still require Stage 0, use the README's Stage 0 steps and report the blocker. Keep proof checks separate from `--unproved` builds.
