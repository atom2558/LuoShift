# Shared client contracts

[macOS](locales/macos) loads four native string tables. [Windows](locales/windows) embeds the translated JSON dictionary. Keep stable profile keys and existing saved values independent of the selected display language.

The [decision schema](schemas/decisions.schema.json) describes the normalized inputs and expected outputs used by both test runners. The [probe array](fixtures/probes.json) uses synthetic addresses. An explicit dependency wins over a wired route and an automatic loopback check can run offline. The [recovery array](fixtures/recovery.json) covers every combination of automatic/manual, original and current state. Only managed VPNs enter the decision after platform-specific ownership checks.

Keep platform-specific credential references and device identifiers in their original stores. These cases are deliberately portable and must not contain real endpoints, secrets or exported user profiles.

The [profile schema](schemas/profile.schema.json) documents a common policy subset for contributor examples and contract tests. [Office](fixtures/profile.json) illustrates a managed tunnel alongside an observed client. An observed client only accepts keep. A managed action maps to 0 (keep), 1 (off) or 2 (on) at the Rust boundary. The aliases refer to platform bindings. Do not import this example as a native settings file or replace an existing configuration with it.
