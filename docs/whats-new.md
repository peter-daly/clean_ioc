# What’s new in Clean IoC 2.0

Clean IoC 2 compiles registrations into an immutable runtime. You can check wiring and architecture rules in CI
without starting the application.

## Upgrading from 1.x

Version 2 requires Python 3.11 or newer and removes the mutable 1.x container API. Pin `clean_ioc<2` if you
still need Python 3.10 or have yet to migrate. Follow the
[1.x to 2.0 migration guide](https://github.com/peter-daly/clean_ioc/blob/main/V1_TO_V2_UPGRADE.md)
for API replacements and examples.

1. Move registrations to a function that returns a fresh `ContainerBuilder`.
2. In tests or CI, call `verify()` on a fresh builder and check `report.assert_valid()`.
   A successful production build alone does not run custom validation rules.
3. At startup, call `build()` once and resolve services from the resulting container or a request scope.
4. Declare [slots](slots.md) for values supplied at startup or per request. Close each scope when its work ends.

## Checking changes before deployment

Use [boundaries](boundaries.md) to control which services a feature exposes. Use
[build matrices](build-matrices.md) to verify multiple configurations and
[graph change policies](graph-change-policies.md) to catch unexpected changes in wiring.
Tooling JSON is unversioned in 2.0. Regenerate saved baselines when the format changes.

## Upgrading from RC8

The runtime is unchanged. Replace the RC8 pin with `clean_ioc==2.0.0` and refresh your lockfile.
