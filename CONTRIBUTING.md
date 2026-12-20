# Contributing to Rokio

Start from a current `main` branch. For vulnerabilities follow [SECURITY.md](SECURITY.md).
For a bug report give the commit, compiler revision, manifest, platform,
expected result and a small Rattle example using synthetic data.

1. Follow the [installation guide](https://github.com/KiwiPopLLC/raxum/tree/v0.1.0-preview.1/docs) and [repository conventions](AGENTS.md).
   Keep adapters optional and put executable examples and tests in Rattle.
2. Cover the successful path, a boundary and a failure. Preserve typed errors
   and document capacity, ownership and any new unsafe assumptions.
3. From this directory run the default tests with the pinned precompiled compiler.

```bash
mapfile -t inputs < <(sed 's/ /=/; s/ /,/g' crates)
rattle build --unproved --library-crates core,os --crate-name app --output ./test-app "${inputs[@]}"
./test-app </dev/null
```

Open a focused pull request against `main`. Include exact checks, fixture
requirements and known gaps. [CI](.github/workflows/verify.yml) checks
the compiled tests and AnTT proofs separately. Preserve contracts and
extend the proof scope when adding decisions. Do not use proof holes.
Keep generated artifacts and credentials out of commits.
