# Reporting a security issue

Use [GitHub private vulnerability reporting](https://github.com/zcofl/LuoShift/security/advisories/new) for suspected vulnerabilities. If the form is unavailable, ask for a private contact method in a public issue without sharing details of the vulnerability.

Please include your OS version, LuoShift version and build source, expected behavior, observed impact, and minimal steps in a disposable environment. Describe whether the issue involves system permissions, profile loading, proxy controllers, network routing or recovery. A sanitized example is enough.

**Keep credentials and private infrastructure out of all reports.** Never attach VPN profiles, private keys, controller secrets, raw network captures, recovery archives or complete system logs. Replace names and addresses with synthetic examples such as `portal.example.test` and `192.0.2.12`. If you have exposed a credential, contact its issuer to revoke it.

Use only authorized test devices and destinations. Do not interrupt a production connection or modify another user's network to reproduce a bug. For routine compatibility questions use the [contribution guide](CONTRIBUTING.md).

## Safe installation and recovery

- Download the Mac release from the [project releases](https://github.com/zcofl/LuoShift/releases). Keep macOS security checks enabled. Stop if the checksum differs or the developer cannot be verified.
- Check the preview before approving protected changes. A VPN client may separately request its own authentication.
- If a switch fails, keep your recovery records private. Avoid editing live routes or repeating a pending switch. Use the app's recovery view or the standalone recovery tool, then verify connectivity.
- Keep local data protected. Profiles, snapshots and reports may expose service addresses or proxy credentials. DNS and service checks can send requests to the configured endpoints.
