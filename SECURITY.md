# Security Policy

## Reporting a Vulnerability

If you discover a security or privacy issue in `starpilot-homeassistant`, please **do not** post sensitive details (passwords, Firestar Link slugs, session cookies, or personal coordinates) in a public GitHub issue.

Instead:
1. Open a private GitHub Security Advisory at `https://github.com/rapmarz16/starpilot-homeassistant/security/advisories/new`, **or**
2. Open a minimal issue asking to coordinate privately without including sensitive data.

## Supported Versions

During the `0.1.x` public beta, security fixes are released on the latest `0.1.x` version on `master`.

## Security & Privacy Model

- **No driving-control mutations**: This integration only reads telemetry and exposes safe non-driving actions.
- **Credential redaction**: Diagnostics (`diagnostics.py`) and logs redact Galaxy passwords, Firestar Link slugs/URLs, session cookies, and GPS coordinates.
- **Network boundaries**:
  - Firestar Link uses HTTPS with TLS certificate verification and `allow_redirects=False`.
  - Local LAN mode enforces private RFC1918 IPv4 addresses or local hostnames (e.g., `galaxy.local`) and uses unencrypted HTTP on your home network.
  - Tailscale mode enforces literal IPv4 addresses in `100.64.0.0/10`.
  - Optional OpenStreetMap Nominatim geocoding is rate-limited, cached, uses coarsened ~11 km regional bias, and can be disabled or self-hosted in **Configure**.
