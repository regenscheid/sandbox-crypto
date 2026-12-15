<!-- SPDX-License-Identifier: MIT -->
# OpenShell: deleting a gateway-managed refresh leaves its grant valid at the issuer

**Status.** Kept here, not filed upstream: filing is the user's call. Found on 2026-12-15 while
building lane M7 of [managed connectors and skills](../../docs/specs/managed-connectors-and-skills.md#m7-as-built),
by reading the OpenShell source at tag v0.1.12; not observed in a lab. A feature request more
than a bug: the documentation does not promise revocation. It no longer stands in lane M7's
way: since the owner's decision of the same day, its registrar refreshes the token itself,
holding the refresh token sealed, and revokes the grant at a disconnect (MC-57's option C),
so it uses no gateway-managed refresh. It is kept because a revocation on `provider refresh
delete` would still let a client that leaves refresh to the gateway, as lane M7 first did,
end the grant it hands over.

**Affects.** OpenShell v0.1.12. Paths below are relative to the OpenShell repository at that tag.

## Summary

With gateway-managed refresh (`oauth2_refresh_token`), the gateway alone holds the refresh
token, stores each rotated one through its credential driver, and offers no way to read it
back, which is what makes it a good custodian. But `openshell provider refresh delete` (and
`provider delete`) only drop the gateway's refresh state: nothing asks the issuer to revoke
the grant (RFC 7009), and no other command does. A client that leaves refresh to the gateway
therefore cannot revoke the grant when it disconnects: the refresh token stays valid at the
issuer until it expires or its owner revokes it there by hand, while no copy of it exists
anywhere the client could use to ask.

## Steps to reproduce

1. Configure a provider's refresh with `provider refresh configure … --strategy
   oauth2-refresh-token --secret-material-env refresh_token=…`, against an issuer whose
   metadata names a `revocation_endpoint`.
2. Run `openshell provider refresh delete PROVIDER --credential-key KEY`, then `openshell
   provider delete PROVIDER`.
3. Present the last refresh token the gateway was issued at the issuer's token endpoint.

**Expected.** The deletion revokes the grant at the issuer (RFC 7009, `token_type_hint:
refresh_token`), when the profile or the configuration names a revocation endpoint, or
offers a flag or a command that does, reporting the outcome as `provider refresh status`
reports a mint's.

**Actual.** The refresh token is still accepted: the gateway forgets it without telling the
issuer.

## Where it happens

- `crates/openshell-cli/src/commands/provider.rs`, `provider_refresh_delete`: sends
  `DeleteProviderRefreshRequest` with `allow_missing: true` and prints whether a
  configuration was deleted; no revocation is asked.
- The source tree has no RFC 7009 client: no `revocation_endpoint`, `revoke_token` or
  `token_type_hint` in `crates/` at the tag.
- `docs/how-it-works/providers/profiles.mdx`, "Configure Credential Refresh": describes
  deleting refresh state and its effect on the credential's expiry, and nothing upstream.

## Suggested fix

Let a refresh-capable profile, or `refresh configure`'s material, name a `revocation_url`
(profile-owned, as `token_url` is), and have `provider refresh delete` (and `provider delete`
of a provider with refresh state) revoke the stored refresh token there first, with the
same client authentication as a mint, reporting `revoked`, `not_configured` or a failure with
a recovery action. A `--no-revoke` flag would keep today's behaviour.
