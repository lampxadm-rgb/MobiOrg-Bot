"""
Per-guild configuration dataclass.

Represents all routing + config data for a single Discord guild (org).
Built from the portal Registry API routing table entry.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlparse
import logging


@dataclass
class GuildConfig:
    """Configuration for a single guild (org), derived from the registry routing table."""

    guild_id: int
    slug: str
    site_url: str
    bot_secret: str
    internal_host: str | None = None  # Container IP on dsc-net (for inbound IP validation)
    config: dict = field(default_factory=dict)

    @classmethod
    def from_registry_entry(cls, guild_id_str: str, entry: dict) -> 'GuildConfig':
        """Build a GuildConfig from a routing table entry.

        Entry format (from GET /api/registry/routing):
            {
                "slug": "org1",
                "site_url": "https://org1.dsc.mywire.org",
                "bot_secret": "abc123...",
                "internal_host": "172.18.0.5",
                "config": { ... }
            }
        """
        return cls(
            guild_id=int(guild_id_str),
            slug=entry.get('slug', ''),
            site_url=entry.get('site_url', ''),
            bot_secret=entry.get('bot_secret', ''),
            internal_host=entry.get('internal_host'),
            config=entry.get('config') or {},
        )

    # ── Derived properties: portal endpoint ──────────────────────────

    @property
    def public_site_url(self) -> str:
        """The public site URL for user-facing messages (DMs, links).

        In production: same as site_url (the public HTTPS url).
        In dev fallback: stored separately in config['_public_site_url'] since
        site_url is overridden to the local endpoint for API calls.
        """
        return self.config.get('_public_site_url') or self.site_url

    @property
    def portal_host(self) -> str:
        """Extract host from site_url for API calls to the org container."""
        if not self.site_url:
            return '127.0.0.1'
        parsed = urlparse(self.site_url)
        return parsed.hostname or '127.0.0.1'

    @property
    def portal_port(self) -> int:
        """Extract port from site_url, defaulting to scheme-standard ports."""
        if not self.site_url:
            return 80
        parsed = urlparse(self.site_url)
        if parsed.port:
            return parsed.port
        # In container setup, site_url is https://slug.domain → bot calls port 81 internally
        # In dev setup, site_url is http://host:port → port is explicit
        # For production containers, the bot reaches the org container on port 81 (internal)
        # via Docker DNS, not through the public HTTPS reverse proxy.
        # The site_url from the registry is the PUBLIC url; for internal calls
        # we need to use the container's internal_host:internal_port.
        # However, in dev mode (APP_ENV=development), site_url is http://host:port directly.
        if parsed.scheme == 'http':
            return 80
        return 443  # https → but bot should use internal routing, see portal_host_internal

    @property
    def portal_host_internal(self) -> str:
        """Internal Docker hostname for direct container-to-container calls.

        Falls back to portal_host (from site_url) when internal_host is not set (dev mode).
        """
        return self.internal_host or self.portal_host

    @property
    def portal_port_internal(self) -> int:
        """Internal port for direct container-to-container calls.

        In container setup: org containers listen on port 81 for bot API (PORTAL_PORT=81).
        In dev setup: the site_url port is used directly.
        """
        if self.internal_host:
            # Container setup: bot API is on port 81 (internal vhost)
            return 81
        # Dev setup: use the port from site_url
        return self.portal_port

    # ── Derived properties: config values ────────────────────────────

    @property
    def org_tag(self) -> str:
        """Org tag for API User-Agent identification."""
        return str(self.config.get('org_tag', 'DSC'))

    @property
    def verification_role_id(self) -> str | None:
        """Discord role ID for verification, as a string."""
        val = self.config.get('verification_role_id')
        return str(val) if val else None

    @property
    def presence_voice_channels(self) -> list[str]:
        """List of voice channel IDs for presence monitoring.

        [] = monitor all voice channels
        ["123", "456"] = monitor only those channels
        """
        channels = self.config.get('presence_voice_channels')
        if channels is not None and isinstance(channels, list):
            return [str(ch) for ch in channels]
        return []  # Empty = all channels (backward compatible)

    @property
    def event_presence(self) -> float:
        """Presence threshold percentage for event finalization."""
        try:
            return float(self.config.get('event_presence', 50.0))
        except (TypeError, ValueError):
            return 50.0

    @property
    def event_check_interval(self) -> int:
        """Presence check interval in seconds."""
        try:
            return int(self.config.get('event_check_interval', 60))
        except (TypeError, ValueError):
            return 60

    @property
    def events_cleanup_interval(self) -> int:
        """Event cleanup task interval in seconds."""
        try:
            return int(self.config.get('events_cleanup_interval', 300))
        except (TypeError, ValueError):
            return 300

    @property
    def event_cleanup_delay_hours(self) -> float:
        """Hours after event end to delete the announcement message."""
        try:
            return float(self.config.get('event_cleanup_delay_hours', 24.0))
        except (TypeError, ValueError):
            return 24.0

    @property
    def starcomms_presence_source(self) -> str:
        """Presence source: 'discord' (bot monitors voice) or 'starcomms'
        (site cron monitors Star Comms roster).

        When 'starcomms', the bot skips voice-channel presence monitoring
        for this guild but still finalizes events and updates embeds.
        """
        src = str(self.config.get('starcomms_presence_source', 'discord'))
        return src if src in ('discord', 'starcomms') else 'discord'

    def __repr__(self) -> str:
        return f"GuildConfig(guild_id={self.guild_id}, slug='{self.slug}', site_url='{self.site_url}')"